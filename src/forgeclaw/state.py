"""ForgeClaw session and step state model.

FC0 — schema + serialization only.  No actuation logic here.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------

class SessionStatus(Enum):
    """Lifecycle states for a ForgeClaw session."""
    PENDING   = "PENDING"
    ACTIVE    = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    COMPLETED = "COMPLETED"
    ABORTED   = "ABORTED"
    FAILED    = "FAILED"


class StepPhase(Enum):
    """Phase of a single forgeclaw step."""
    PENDING  = "PENDING"
    PERCEIVE = "PERCEIVE"
    PLAN     = "PLAN"
    ACT      = "ACT"
    VERIFY   = "VERIFY"
    RECOVER  = "RECOVER"
    DONE     = "DONE"
    FAILED   = "FAILED"


class StepVerdict(Enum):
    """Outcome of a verify phase."""
    PASS    = "PASS"
    FAIL    = "FAIL"
    TIMEOUT = "TIMEOUT"
    SKIPPED = "SKIPPED"


class ActionKind(Enum):
    """All allowed actuation primitives.

    Grouped by tier:
      Core mouse        — single-click actions and cursor movement
      Context menus     — right-click flow
      Keyboard          — text input, hotkeys
      Viewport          — selection and scroll
      Clipboard         — paste pre-approved content only
      Composite helpers — higher-level primitives built from core ones
      App context       — approved window and browser management
      Timing            — explicit waits
      Recovery-only     — only valid during StepPhase.RECOVER
    """

    # Core mouse
    FOCUS          = "focus"           # bring target window to foreground
    CLICK          = "click"           # single left-click at element key or (x, y)
    DOUBLE_CLICK   = "double_click"    # double left-click (file open, item activation)
    RIGHT_CLICK    = "right_click"     # right-click to open context menu
    HOVER          = "hover"           # move cursor to element (non-mutating, reveals UI)

    # Context menus
    SELECT_MENU_ITEM = "select_menu_item"  # select item from open menu by path list

    # Keyboard
    TYPE_SLOW  = "type_slow"   # keystroke-by-keystroke text input
    KEYPRESS   = "keypress"    # single key or chord (e.g. "ctrl+s")

    # Viewport
    SELECT            = "select"             # select option in dropdown / listbox
    SCROLL            = "scroll"             # scroll viewport by delta
    SCROLL_TO_ELEMENT = "scroll_to_element"  # scroll until element key is in viewport

    # Clipboard (write-only; policy forbids reading the clipboard)
    CLIPBOARD_PASTE = "clipboard_paste"  # paste pre-approved content from plan payload

    # Composite helpers
    FIND_AND_CLICK = "find_and_click"   # OCR-locate element by text label, then click

    # App context (session-approved targets only)
    APP_SWITCH       = "app_switch"        # switch focus to another approved window
    TERMINAL_COMMAND = "terminal_command"  # type command in the session's bound terminal
    BROWSER_NAVIGATE = "browser_navigate"  # Playwright goto an approved URL origin
    MCP_TOOL         = "mcp_tool"          # dispatch a registered Aegis MCP tool by name
    WEB_AGENT_TASK   = "web_agent_task"    # governed multi-step browser workflow

    # Timing
    WAIT = "wait"  # pause for N ms (bounded by policy)

    # Browser CDP (Chrome DevTools Protocol — requires VM Chrome running with CDP port)
    CDP_EVAL = "cdp_eval"  # evaluate JavaScript in VM browser via CDP

    # Recovery-only (only permitted during StepPhase.RECOVER)
    DISMISS  = "dismiss"   # close dialog / notification
    REFOCUS  = "refocus"   # re-focus owner window after drift


# ---------------------------------------------------------------------------
# Step evidence record
# ---------------------------------------------------------------------------

@dataclass
class StepEvidence:
    """Artifact paths produced during a step — populated incrementally."""
    perceive_path:     Optional[str] = None
    act_path:          Optional[str] = None
    verify_path:       Optional[str] = None
    recover_path:      Optional[str] = None
    screenshot_before: Optional[str] = None
    screenshot_after:  Optional[str] = None


# ---------------------------------------------------------------------------
# Step state
# ---------------------------------------------------------------------------

@dataclass
class ClawStep:
    """One perceive → plan → act → verify → recover cycle."""
    step_id:     str
    session_id:  str
    index:       int
    goal:        str
    phase:       StepPhase   = StepPhase.PENDING
    verdict:     StepVerdict = StepVerdict.SKIPPED

    proposed_action:  Optional[ActionKind] = None
    proposed_target:  Optional[str]        = None
    proposed_value:   Optional[str]        = None
    expected_state:   Dict[str, Any]       = field(default_factory=dict)
    verify_predicate: Optional[str]        = None

    retry_count:  int           = 0
    last_error:   Optional[str] = None

    started_utc:  Optional[str] = None
    finished_utc: Optional[str] = None

    evidence: StepEvidence = field(default_factory=StepEvidence)

    def start(self) -> None:
        self.started_utc = _iso_now()
        self.phase = StepPhase.PERCEIVE

    def finish(self, verdict: StepVerdict) -> None:
        self.verdict = verdict
        self.phase = StepPhase.DONE if verdict == StepVerdict.PASS else StepPhase.FAILED
        self.finished_utc = _iso_now()

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["phase"]   = self.phase.value
        d["verdict"] = self.verdict.value
        if self.proposed_action is not None:
            d["proposed_action"] = self.proposed_action.value
        d["evidence"] = asdict(self.evidence)
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ClawStep":
        data = dict(data)
        data["phase"]   = StepPhase(data.get("phase",   StepPhase.PENDING.value))
        data["verdict"] = StepVerdict(data.get("verdict", StepVerdict.SKIPPED.value))
        pa = data.get("proposed_action")
        data["proposed_action"] = ActionKind(pa) if pa else None
        ev = data.get("evidence") or {}
        data["evidence"] = StepEvidence(**ev)
        return cls(**data)


# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------

@dataclass
class ClawSession:
    """Top-level ForgeClaw session — owns the UI lock and all steps."""
    session_id:   str
    created_utc:  str
    status:       SessionStatus

    # Primary workspace binding
    workspace_root: str
    owner_window:   Optional[str] = None  # window title / process fingerprint
    owner_pid:      Optional[int] = None

    # Goal
    goal:        str              = ""
    constraints: Dict[str, Any]   = field(default_factory=dict)

    # Steps
    steps:        List[ClawStep] = field(default_factory=list)
    current_step: int            = 0

    # UI lock
    lock_holder:       Optional[str] = None
    lock_acquired_utc: Optional[str] = None

    # Retry counters
    total_retries:    int           = 0
    hard_stop_reason: Optional[str] = None

    # Timeline
    timeline: List[Dict[str, Any]] = field(default_factory=list)

    # Artifact root
    artifact_dir: Optional[str] = None

    # ── Extended session policy bindings (FC0 ext) ────────────────────────
    # Additional approved windows for app_switch actions.
    # The primary owner_window is always approved implicitly.
    approved_windows: List[str] = field(default_factory=list)

    # URL origins approved for browser_navigate (e.g. "http://localhost:8080").
    # Actions whose URL does not start with any entry are blocked.
    approved_url_origins: List[str] = field(default_factory=list)

    # Commands approved for terminal_command.
    # Supports exact match ("git status") or prefix match ("git " allows "git commit -m …").
    terminal_command_allowlist: List[str] = field(default_factory=list)

    # Fingerprint of the terminal window bound at session_start.
    # Required before any terminal_command action is dispatched.
    terminal_window: Optional[str] = None

    # ── Helpers ───────────────────────────────────────────────────────────

    def log(self, event: str, detail: Optional[str] = None, **extra: Any) -> None:
        entry: Dict[str, Any] = {"ts": _iso_now(), "event": event}
        if detail:
            entry["detail"] = detail
        entry.update(extra)
        self.timeline.append(entry)

    def acquire_lock(self, step_id: str) -> None:
        self.lock_holder = step_id
        self.lock_acquired_utc = _iso_now()

    def release_lock(self) -> None:
        self.lock_holder = None
        self.lock_acquired_utc = None

    def all_approved_windows(self) -> List[str]:
        """Primary owner_window plus any extras registered at session start."""
        base = [self.owner_window] if self.owner_window else []
        return base + [w for w in self.approved_windows if w not in base]

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        d["steps"]  = [s.to_dict() for s in self.steps]
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ClawSession":
        data = dict(data)
        data["status"] = SessionStatus(data.get("status", SessionStatus.PENDING.value))
        data["steps"]  = [ClawStep.from_dict(s) for s in data.get("steps", [])]
        # Graceful defaults for fields added in FC0 ext
        data.setdefault("approved_windows", [])
        data.setdefault("approved_url_origins", [])
        data.setdefault("terminal_command_allowlist", [])
        data.setdefault("terminal_window", None)
        return cls(**data)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "ClawSession":
        return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))
