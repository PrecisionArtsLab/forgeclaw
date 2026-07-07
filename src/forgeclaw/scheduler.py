"""ForgeClaw goal scheduler.

Supports interval-based recurrence (every N seconds).  Schedules are
persisted atomically to logs/forgeclaw_scheduler.json so they survive
process restarts.

Usage:
    from forgeclaw.scheduler import get_scheduler

    sched = get_scheduler()
    sched.start()
    sid = sched.add("open Notepad and type hello", interval_s=3600)
    sched.disable(sid)
    sched.remove(sid)
    sched.stop()
"""
from __future__ import annotations

import json
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

_SCHEDULES_PATH = Path(__file__).parent.parent.parent / "logs" / "forgeclaw_scheduler.json"
_TICK_INTERVAL_S = 30


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


# ---------------------------------------------------------------------------
# ScheduledGoal
# ---------------------------------------------------------------------------

@dataclass
class ScheduledGoal:
    """A recurring ForgeClaw goal that fires on an interval."""
    schedule_id: str
    goal: str
    interval_s: int               # seconds between runs
    max_steps: int = 12
    policy_preset: str = "default"       # default | strict | relaxed
    execution_surface: str = "vm_guest"
    enabled: bool = True

    next_run_utc: Optional[str] = None
    last_run_utc: Optional[str] = None
    last_run_id:  Optional[str] = None
    created_utc:  str = field(default_factory=_iso_now)

    # ── Queries ──────────────────────────────────────────────────────────────

    def is_due(self, now: Optional[datetime] = None) -> bool:
        """Return True if enabled and next_run_utc has passed."""
        if not self.enabled or not self.next_run_utc:
            return False
        t = now or _utc_now()
        return t >= _parse_iso(self.next_run_utc)

    def seconds_until_due(self, now: Optional[datetime] = None) -> Optional[float]:
        """Seconds until next fire, or None if no next_run_utc."""
        if not self.next_run_utc:
            return None
        t = now or _utc_now()
        return max(0.0, (_parse_iso(self.next_run_utc) - t).total_seconds())

    # ── Mutations ────────────────────────────────────────────────────────────

    def arm(self) -> None:
        """Set next_run_utc to now + interval_s (idempotent if already set)."""
        if not self.next_run_utc:
            self.next_run_utc = (
                _utc_now() + timedelta(seconds=self.interval_s)
            ).isoformat().replace("+00:00", "Z")

    def advance(self, run_id: str) -> None:
        """Record completed run and schedule the next one."""
        now = _utc_now()
        self.last_run_utc = now.isoformat().replace("+00:00", "Z")
        self.last_run_id = run_id
        self.next_run_utc = (
            now + timedelta(seconds=self.interval_s)
        ).isoformat().replace("+00:00", "Z")

    # ── Serialization ────────────────────────────────────────────────────────

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ScheduledGoal":
        data = dict(data)
        data.setdefault("policy_preset", "default")
        data.setdefault("execution_surface", "vm_guest")
        data.setdefault("last_run_utc", None)
        data.setdefault("last_run_id", None)
        data.setdefault("next_run_utc", None)
        return cls(**data)


# ---------------------------------------------------------------------------
# ClawScheduler
# ---------------------------------------------------------------------------

class ClawScheduler:
    """Persisted goal scheduler with a background tick loop.

    Thread-safe.  All mutations hold self._lock before writing state and
    calling _save().  The tick loop fires due schedules and advances them.
    """

    def __init__(
        self,
        registry_path: Optional[Path] = None,
        tick_s: int = _TICK_INTERVAL_S,
    ) -> None:
        self._registry_path = registry_path or _SCHEDULES_PATH
        self._tick_s = tick_s
        self._schedules: Dict[str, ScheduledGoal] = {}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._load()

    # ── Public API ───────────────────────────────────────────────────────────

    def add(
        self,
        goal: str,
        interval_s: int,
        max_steps: int = 12,
        policy_preset: str = "default",
        execution_surface: str = "vm_guest",
        schedule_id: Optional[str] = None,
    ) -> str:
        """Register a new recurring goal. Returns schedule_id."""
        sid = schedule_id or f"sched-{uuid.uuid4().hex[:10]}"
        sg = ScheduledGoal(
            schedule_id=sid,
            goal=goal,
            interval_s=interval_s,
            max_steps=max_steps,
            policy_preset=policy_preset,
            execution_surface=execution_surface,
        )
        sg.arm()
        with self._lock:
            self._schedules[sid] = sg
            self._save()
        return sid

    def remove(self, schedule_id: str) -> bool:
        """Delete a schedule. Returns False if not found."""
        with self._lock:
            if schedule_id not in self._schedules:
                return False
            del self._schedules[schedule_id]
            self._save()
        return True

    def enable(self, schedule_id: str) -> bool:
        """Re-enable a disabled schedule (re-arms next_run_utc). Returns False if not found."""
        with self._lock:
            sg = self._schedules.get(schedule_id)
            if not sg:
                return False
            sg.enabled = True
            sg.next_run_utc = None
            sg.arm()
            self._save()
        return True

    def disable(self, schedule_id: str) -> bool:
        """Disable a schedule without removing it. Returns False if not found."""
        with self._lock:
            sg = self._schedules.get(schedule_id)
            if not sg:
                return False
            sg.enabled = False
            self._save()
        return True

    def list_schedules(self) -> List[ScheduledGoal]:
        """Return a snapshot of all registered schedules."""
        with self._lock:
            return list(self._schedules.values())

    def get(self, schedule_id: str) -> Optional[ScheduledGoal]:
        """Return a single schedule or None."""
        with self._lock:
            return self._schedules.get(schedule_id)

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def start(self) -> None:
        """Start the background tick thread (idempotent)."""
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="fc-scheduler"
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Signal the tick thread to stop and wait for it."""
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=timeout)

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    # ── Internal ─────────────────────────────────────────────────────────────

    def _loop(self) -> None:
        while not self._stop_event.wait(self._tick_s):
            self._tick()

    def _tick(self) -> None:
        """Fire all due schedules."""
        # Lazy import to avoid circular dependency with runner
        from .runner import start_goal
        from .policy import ClawPolicy

        now = _utc_now()
        with self._lock:
            due = [sg for sg in self._schedules.values() if sg.is_due(now)]

        _preset_map = {
            "strict": ClawPolicy.strict,
            "relaxed": ClawPolicy.relaxed,
        }

        for sg in due:
            policy = _preset_map.get(sg.policy_preset, ClawPolicy.default)()
            run_id = start_goal(
                goal=sg.goal,
                max_steps=sg.max_steps,
                policy=policy,
                execution_surface=sg.execution_surface,
            )
            with self._lock:
                live = self._schedules.get(sg.schedule_id)
                if live:
                    live.advance(run_id)
                    self._save()

    def _save(self) -> None:
        """Atomically persist registry to disk. Caller must hold self._lock."""
        self._registry_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._registry_path.with_suffix(".tmp")
        data = {sid: sg.to_dict() for sid, sg in self._schedules.items()}
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self._registry_path)

    def _load(self) -> None:
        """Load registry from disk. Missing or corrupt file starts fresh."""
        if not self._registry_path.exists():
            return
        try:
            raw = json.loads(self._registry_path.read_text(encoding="utf-8"))
            for sid, sg_dict in raw.items():
                self._schedules[sid] = ScheduledGoal.from_dict(sg_dict)
        except Exception:
            pass  # corrupt registry — start fresh


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_scheduler: Optional[ClawScheduler] = None
_singleton_lock = threading.Lock()


def get_scheduler() -> ClawScheduler:
    """Return the process-level ClawScheduler singleton."""
    global _scheduler
    with _singleton_lock:
        if _scheduler is None:
            _scheduler = ClawScheduler()
    return _scheduler
