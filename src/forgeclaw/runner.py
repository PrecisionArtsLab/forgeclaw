"""ForgeClaw runner - drives the perceive -> plan -> act -> verify loop.

Usage:
    runner = ForgeClawRunner(run_id, goal, max_steps=12)
    runner.start()
    for event in runner.events():
        print(event)
"""
from __future__ import annotations

import queue
import os
import threading
import time
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

_SESSIONS_DIR = Path(__file__).parent.parent.parent / "logs" / "forgeclaw_sessions"
_RUN_SUMMARY_LOG = _SESSIONS_DIR / "run_summary.jsonl"

import json

from .contracts import ClawEvent, StateDiff, VerifyResult, StepPlan, StepTrace
from .policy import ClawPolicy
from .state import (
    ActionKind, ClawStep, StepPhase, StepVerdict,
)
from . import perceive as _perceive
from . import plan as _plan
from . import act as _act
from .mcp_bridge import capability_snapshot as _mcp_capability_snapshot
from .screen_parser import parse_perceive_result
from .vm_strategy import (
    VMStrategyState,
    build_vm_operator_context,
    classify_observation,
    deterministic_pre_plan,
    recovery_after_failure,
)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _guided_explore_min_stable_streak() -> int:
    """Configure how many consecutive identical guided candidates are needed before click."""
    try:
        value = int(os.getenv("FORGECLAW_GUIDED_EXPLORE_MIN_STABLE_STREAK", "2"))
    except ValueError:
        value = 2
    return max(1, min(10, value))


def _verify_step(before, after, step_plan) -> VerifyResult:
    diff = StateDiff.compute(before.state_keys, after.state_keys)
    verdict = StepVerdict.PASS if diff.has_changes else StepVerdict.FAIL
    screenshot = str(after.screenshot_path or "") or None
    return VerifyResult(
        step_id=before.step_id,
        session_id=before.session_id,
        verdict=verdict,
        observed_state=after.state_keys,
        expected_state=step_plan.expected_state,
        state_diff=diff.to_dict(),
        notes=diff.summary,
        screenshot_path=screenshot,
    )


def _goal_met(perceive_result) -> bool:
    vlm = getattr(perceive_result, "_vlm_suggestion", None)
    return bool(vlm and vlm.get("goal_achievable") is True)


_VM_DISCONNECT_MARKERS = (
    "disconnected",
    "retrying",
    "reconnect",
    "unable to connect",
    "connection lost",
    "no route to host",
)

_VM_TRANSPORT_UNHEALTHY_STREAK_TRIGGER = 2
_VM_OVERLAY_ONLY_STREAK_TRIGGER = 3
_VM_RECOVERY_MAX_FAILURES = 2
_VM_WAIT_RECOVERY_TRIGGER = 2
_VM_WAIT_RECOVERY_MAX_FAILURES = 2
_VM_WAIT_STALL_LIMIT = 6
_VISUAL_ALLOWED_TYPES = {"button", "input", "tab", "link", "menu_item"}
_VISUAL_CONFIDENCE_MIN = 0.72
_VISUAL_SINGLE_FRAME_PROBE_CONFIDENCE_MIN = 0.86
_VISUAL_DESTRUCTIVE_LABELS = {
    "close",
    "delete",
    "remove",
    "discard",
    "cancel",
    "sign out",
    "logout",
    "log out",
    "shutdown",
    "power off",
}


def _guided_explore_probe_confidence_min() -> float:
    try:
        value = float(os.getenv("FORGECLAW_GUIDED_EXPLORE_PROBE_CONFIDENCE_MIN", str(_VISUAL_SINGLE_FRAME_PROBE_CONFIDENCE_MIN)))
    except ValueError:
        value = _VISUAL_SINGLE_FRAME_PROBE_CONFIDENCE_MIN
    return max(_VISUAL_CONFIDENCE_MIN, min(0.99, value))


def _is_vm_overlay_only(perceive_result) -> bool:
    try:
        return str((perceive_result.state_keys or {}).get("vm_overlay_only") or "").strip().lower() == "true"
    except Exception:
        return False


def _is_vm_transport_unhealthy(perceive_result) -> bool:
    if not _is_vm_overlay_only(perceive_result):
        return False
    text = " ".join(
        [
            str((perceive_result.state_keys or {}).get("vm_status_text") or ""),
            str(perceive_result.ocr_text or ""),
        ]
    ).lower()
    return any(marker in text for marker in _VM_DISCONNECT_MARKERS)


def _is_ctrl_shift_p(plan) -> bool:
    if not plan or plan.action != ActionKind.KEYPRESS:
        return False
    return str(plan.value or "").strip().lower() == "ctrl+shift+p"


def _observation_text(perceive_result) -> str:
    parts: list[str] = []
    try:
        parts.append(str(perceive_result.ocr_text or ""))
    except Exception:
        pass
    try:
        parts.extend(str(v) for v in (perceive_result.state_keys or {}).values())
    except Exception:
        pass
    return "\n".join(parts).lower()


def _url_navigation_observed(perceive_result, goal: str) -> bool:
    observed = _observation_text(perceive_result)
    if not observed:
        return False
    url_match = re.search(r"(https?://[^\s]+)", str(goal or ""), flags=re.I)
    if url_match:
        target = str(url_match.group(1) or "").strip().lower()
        condensed_target = target.replace("https://", "").replace("http://", "").rstrip("/")
        if target in observed or condensed_target in observed:
            return True
    proof_keywords = [
        item.strip().lower()
        for item in str(os.getenv("FORGECLAW_VM_URL_PROOF_KEYWORDS", "") or "").split(",")
        if item.strip()
    ]
    if proof_keywords and any(tok in observed for tok in proof_keywords):
        return True
    lowered_goal = str(goal or "").lower()
    if "stock" in lowered_goal and any(tok in observed for tok in ("aapl", "apple inc", "yahoo finance", "nasdaq")):
        return True
    return False


def _goal_extract_url(goal: str) -> str:
    try:
        match = re.search(r"(https?://[^\s\]\)>'\"]+)", str(goal or ""), flags=re.I)
        return str(match.group(1) if match else "").strip().rstrip(".,")
    except Exception:
        return ""


def _web_agent_enabled() -> bool:
    return str(os.getenv("FORGECLAW_WEB_AGENT_ENABLED", "0")).strip().lower() in {"1", "true", "yes", "on"}


def _goal_is_ambiguous_web_workflow(goal: str) -> bool:
    text = str(goal or "").lower()
    if not _goal_extract_url(text):
        return False
    workflow_tokens = (
        "find ",
        "search ",
        "summarize",
        "extract",
        "review",
        "compare",
        "fill ",
        "submit",
        "download",
        "tell me",
        "what is",
        "what's",
        "report",
    )
    simple_tokens = ("open ", "go to ", "navigate to ", "load ")
    return any(tok in text for tok in workflow_tokens) and not (
        any(tok in text for tok in simple_tokens) and not any(tok in text for tok in workflow_tokens[:8])
    )


def _web_agent_plan_from_goal(step: ClawStep, goal: str) -> StepPlan:
    url = _goal_extract_url(goal)
    return StepPlan(
        step_id=step.step_id,
        session_id=step.session_id,
        planned_utc=_iso_now(),
        action=ActionKind.WEB_AGENT_TASK,
        value=url or None,
        url=url or None,
        web_task=str(goal or "").strip(),
        success_criteria="",
        rationale="web_agent_task: ambiguous multi-step browser workflow routed through governed web executor.",
    )


def _first_web_screenshot(raw_result: dict[str, Any] | None, fallback: str | None = None) -> str | None:
    screenshots = (raw_result or {}).get("screenshots")
    if isinstance(screenshots, list):
        for item in screenshots:
            if str(item or "").strip():
                return str(item)
    elif str(screenshots or "").strip():
        return str(screenshots)
    return str(fallback or "").strip() or None


def _extract_terminal_expected_signal(goal: str) -> str:
    text = str(goal or "").strip()
    if not text:
        return ""
    cmd_match = re.search(r"\btype\s+(.+?)\s+and\s+press\s+enter\b", text, flags=re.I | re.S)
    command = str(cmd_match.group(1) if cmd_match else "").strip()
    if not command:
        m = re.search(r"\b(echo\s+[A-Za-z0-9_:\\.-]+)\b", text, flags=re.I)
        command = str(m.group(1) if m else "").strip()
    if not command:
        return ""
    m = re.search(r"^\s*echo\s+(.+?)\s*$", command, flags=re.I)
    if m:
        token = str(m.group(1) or "").strip().strip("\"'`")
        return token[:120]
    return ""


def _safe_float(raw: Any, default: float = 0.0) -> float:
    try:
        return float(raw)
    except Exception:
        return float(default)


def _goal_tokens(goal: str) -> set[str]:
    tokens = re.findall(r"[a-z0-9]{3,}", str(goal or "").lower())
    return {tok for tok in tokens if tok not in {"open", "click", "please", "with", "from", "into", "that", "this"}}


def _center_from_bounds(bounds: dict[str, Any]) -> dict[str, int]:
    x = int(bounds.get("x") or 0)
    y = int(bounds.get("y") or 0)
    w = max(0, int(bounds.get("w") or 0))
    h = max(0, int(bounds.get("h") or 0))
    return {"x": x + max(1, w // 2), "y": y + max(1, h // 2)}


def _visual_candidate_signature(label: str, kind: str, bounds: dict[str, Any]) -> str:
    x = int(bounds.get("x") or 0) // 20
    y = int(bounds.get("y") or 0) // 20
    w = int(bounds.get("w") or 0) // 20
    h = int(bounds.get("h") or 0) // 20
    return f"{str(label or '').strip().lower()}|{str(kind or '').strip().lower()}|{x}:{y}:{w}:{h}"


def _lexical_match_score(goal_tokens: set[str], label: str) -> float:
    lbl = str(label or "").strip().lower()
    if not lbl:
        return 0.0
    if not goal_tokens:
        return 0.35
    hits = sum(1 for tok in goal_tokens if tok in lbl)
    return min(1.0, 0.25 + (0.35 * hits))


def _build_visual_candidates(goal: str, perceive_result) -> list[dict[str, Any]]:
    goal_toks = _goal_tokens(goal)
    candidates: list[dict[str, Any]] = []
    for el in list(getattr(perceive_result, "elements", []) or []):
        kind = str(getattr(el, "kind", "") or "").strip().lower()
        if kind not in _VISUAL_ALLOWED_TYPES:
            continue
        label = str(getattr(el, "label", "") or "").strip()
        if not label:
            continue
        bounds = dict(getattr(el, "bounds", {}) or {})
        conf = _safe_float((getattr(el, "extra", {}) or {}).get("confidence"), 0.0)
        if conf < _VISUAL_CONFIDENCE_MIN:
            continue
        lexical = _lexical_match_score(goal_toks, label)
        if lexical < 0.25:
            continue
        candidates.append(
            {
                "label": label,
                "kind": kind,
                "confidence": round(conf, 4),
                "lexical_score": round(lexical, 4),
                "bounds": bounds,
                "center": _center_from_bounds(bounds),
                "signature": _visual_candidate_signature(label, kind, bounds),
                "rationale": f"type={kind}; conf={conf:.2f}; lexical={lexical:.2f}",
            }
        )
    candidates.sort(key=lambda c: (float(c["confidence"]) * 0.7) + (float(c["lexical_score"]) * 0.3), reverse=True)
    return candidates


def _visual_candidate_label_is_destructive(label: str) -> bool:
    normalized = re.sub(r"\s+", " ", str(label or "").strip().lower())
    if not normalized:
        return False
    return normalized in _VISUAL_DESTRUCTIVE_LABELS


def _guided_visual_probe_plan(
    *,
    step_id: str,
    session_id: str,
    selected: dict[str, Any],
    reason: str,
) -> StepPlan:
    label = str(selected.get("label") or "")
    return StepPlan(
        step_id=step_id,
        session_id=session_id,
        planned_utc=_iso_now(),
        action=ActionKind.HOVER,
        target_key=label,
        target_coords=dict(selected.get("center") or {}),
        rationale=(
            "guided_explore safe visual probe; "
            f"reason={reason}; "
            + str(selected.get("rationale") or "")
        ),
    )


class ForgeClawRunner:
    """Runs a ForgeClaw goal loop and streams ClawEvent dicts via a queue."""

    def __init__(
        self,
        run_id: str,
        goal: str,
        max_steps: int = 12,
        save_dir: Optional[str] = None,
        policy: Optional[ClawPolicy] = None,
        execution_surface: str = "vm_guest",
        work_order: Optional[dict[str, Any]] = None,
        manifest_path: Optional[str] = None,
    ) -> None:
        self.run_id = run_id
        self.goal = goal
        self.max_steps = max_steps
        self.save_dir = save_dir
        self.policy = policy or ClawPolicy.default()
        self.execution_surface = str(execution_surface or "vm_guest").strip().lower()
        if self.execution_surface not in {"desktop_host", "vm_guest"}:
            self.execution_surface = "vm_guest"
        self.work_order = dict(work_order or {}) if isinstance(work_order, dict) else {}
        self.work_order_id = str(self.work_order.get("work_order_id") or "").strip()
        self.manifest_path = self._resolve_manifest_path(manifest_path)
        self._q: queue.Queue = queue.Queue()
        self.done = False
        self._thread: Optional[threading.Thread] = None
        self._vm_strategy_state = VMStrategyState()
        _SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        self._session_log: Path = _SESSIONS_DIR / f"{run_id}.jsonl"
        self._session_ckpt: Path = _SESSIONS_DIR / f"{run_id}.ckpt.json"
        self._artifact_root: Optional[Path] = Path(save_dir).resolve() if save_dir else None
        self._timeline_path: Optional[Path] = Path(self._artifact_root / "timeline.jsonl") if self._artifact_root else None
        self._session_path: Optional[Path] = Path(self._artifact_root / "session.json") if self._artifact_root else None
        self._steps: list[ClawStep] = []
        if self._artifact_root:
            self._artifact_root.mkdir(parents=True, exist_ok=True)
        self._started_utc: Optional[str] = None
        self.phase: str = "idle"
        self.last_event_kind: str = ""
        self.last_error_class: str = ""
        self.blocked_reason: str = ""
        self.successful_actions: int = 0
        self.act_failures: int = 0
        self.transport_retry_count: int = 0
        self.reconnect_attempts: int = 0
        self.reconnect_failures: int = 0
        self.overlay_only_streak: int = 0
        self.transport_unhealthy_streak: int = 0
        self.transport_state: str = "healthy"
        self.degrade_reason: str = ""
        self.recovery_stage: str = ""
        self.frame_freshness: str = "unknown"
        self.terminal_state: str = "running"
        self.task_profile: str = "generic"
        self.terminal_expected_signal: str = ""
        self.terminal_signal_seen: bool = False
        self.visual_candidate_label: str = ""
        self.visual_candidate_confidence: float = 0.0
        self.visual_candidate_stable: bool = False
        self.recommended_next_actions: list[dict[str, Any]] = []
        self._last_visual_signature: str = ""
        self._last_visual_streak: int = 0
        self._active_visual_candidate: dict[str, Any] = {}
        self.mcp_capabilities: dict[str, Any] = _mcp_capability_snapshot()
        self.observation_digest: dict[str, Any] = {}
        self.visible_state: dict[str, Any] = {}
        self.task_result: dict[str, Any] = {}
        self.blockers: list[dict[str, Any]] = []
        self.verification_profile: str = str((self.work_order.get("verification") or {}).get("profile") or self.work_order.get("verification_profile") or "")
        self.executor_profile: str = ""
        self.web_evidence: dict[str, Any] = {}
        self.screen_parse: dict[str, Any] = {}

    def _resolve_manifest_path(self, manifest_path: Optional[str] = None) -> str:
        raw = str(manifest_path or "").strip()
        if raw:
            return raw
        if not self.save_dir:
            return str(_SESSIONS_DIR / f"{self.run_id}.manifest.json")
        return str(Path(self.save_dir) / f"{self.run_id}.manifest.json")

    def _step_artifact_path(self, step_index: int, phase: str) -> Optional[Path]:
        if not self._artifact_root:
            return None
        return self._artifact_root / f"step_{step_index:03d}_{phase}.json"

    def _append_timeline_artifact(self, payload: dict[str, Any]) -> None:
        if not self._timeline_path:
            return
        try:
            with self._timeline_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=True) + "\n")
        except Exception:
            pass

    def _timeline_events(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        path = self._timeline_path or self._session_log
        if not path.exists():
            return events
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    events.append(json.loads(line))
                except Exception:
                    pass
        except Exception:
            pass
        return events

    def _session_status_value(self) -> str:
        phase_status = str(self.terminal_state or self.phase or "running").strip().lower()
        status_map = {
            "running": "active",
            "max_reached": "active",
            "completed": "completed",
            "blocked": "blocked",
            "failed": "failed",
            "done": "completed",
            "terminal": "completed",
            "completed_step": "completed",
        }
        return status_map.get(phase_status, phase_status or "active").upper()

    def _write_session_artifact(self) -> None:
        if not self._session_path:
            return
        try:
            constraint_surface = str(self.execution_surface or "vm_guest")
            constraints = {
                "execution_surface": constraint_surface,
                "policy_preset": "default",
                "host_input": False if constraint_surface == "vm_guest" else True,
                "guest_only": True if constraint_surface == "vm_guest" else False,
            }
            payload = {
                "session_id": self.run_id,
                "goal": self.goal,
                "status": self._session_status_value(),
                "created_utc": self._started_utc,
                "updated_utc": _iso_now(),
                "workspace_root": str(Path(__file__).resolve().parents[2]),
                "owner_window": "ForgeClaw VM guest" if constraint_surface == "vm_guest" else "ForgeClaw desktop",
                "constraints": constraints,
                "steps": [step.to_dict() for step in self._steps],
                "current_step": int(self._steps[-1].index if self._steps else 0),
                "current_phase": str(self.phase or ""),
                "terminal_state": str(self.terminal_state or ""),
                "blocked_reason": self.blocked_reason,
                "executor_profile": self.executor_profile,
                "web_evidence": dict(self.web_evidence or {}),
                "screen_parse": dict(self.screen_parse or {}),
                "timeline": self._timeline_events(),
                "artifacts": self._manifest_artifacts(),
            }
            tmp = self._session_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=True, indent=2), encoding="utf-8")
            tmp.replace(self._session_path)
        except Exception:
            pass

    def _manifest_artifacts(self) -> list[dict[str, Any]]:
        artifacts: list[dict[str, Any]] = []
        if self._session_log.exists():
            artifacts.append({"type": "event_log", "path": str(self._session_log), "size_bytes": self._session_log.stat().st_size})
        if self._session_ckpt.exists():
            artifacts.append({"type": "checkpoint", "path": str(self._session_ckpt), "size_bytes": self._session_ckpt.stat().st_size})
        if self.save_dir:
            root = Path(self.save_dir)
            try:
                for path in sorted(root.glob(f"{self.run_id}*"))[:40]:
                    if path.is_file() and str(path) not in {self._session_log.as_posix(), self.manifest_path}:
                        artifacts.append({"type": "run_file", "path": str(path), "size_bytes": path.stat().st_size})
            except Exception:
                pass
        return artifacts[:60]

    def _record_observation(self, perceive_result) -> None:
        state_keys = dict(getattr(perceive_result, "state_keys", {}) or {})
        try:
            self.screen_parse = parse_perceive_result(perceive_result)
        except Exception as exc:
            self.screen_parse = {"ok": False, "error": str(exc)}
        ocr_text = str(getattr(perceive_result, "ocr_text", "") or "")
        screen_summary = str(state_keys.get("screen_summary") or "").strip()
        active_window = str(getattr(perceive_result, "active_window_title", "") or state_keys.get("window_title") or "").strip()
        screenshot_path = str(getattr(perceive_result, "screenshot_path", "") or "").strip()
        ocr_preview = " ".join(ocr_text.split())[:700]
        summary = screen_summary or ocr_preview or active_window
        self.observation_digest = {
            "summary": summary[:700],
            "active_window": active_window[:240],
            "screenshot_path": screenshot_path[:700],
            "ocr_preview": ocr_preview[:700],
            "adapter": str(getattr(getattr(perceive_result, "adapter_used", ""), "value", getattr(perceive_result, "adapter_used", "")) or ""),
            "confidence": float(getattr(perceive_result, "confidence", 0.0) or 0.0),
            "captured_utc": str(getattr(perceive_result, "captured_utc", "") or ""),
            "screen_parse": dict(self.screen_parse or {}),
        }
        self.visible_state = {
            "active_window_title": active_window[:240],
            "screen_summary": screen_summary[:700],
            "screenshot_path": screenshot_path[:700],
            "ocr_preview": ocr_preview[:700],
            "vm_status_text": str(state_keys.get("vm_status_text") or "")[:300],
            "vm_transport_state": str(state_keys.get("vm_transport_state") or "")[:80],
            "vm_overlay_only": str(state_keys.get("vm_overlay_only") or "")[:20],
            "frame_freshness": str(state_keys.get("vm_frame_freshness") or self.frame_freshness or "")[:80],
        }

    def _task_result_snapshot(self) -> dict[str, Any]:
        blocker = str(self.blocked_reason or self.last_error_class or self.degrade_reason or "").strip()
        status = str(self.terminal_state or self.phase or "running")
        evidence_summary = str((self.web_evidence or {}).get("summary") or (self.observation_digest or {}).get("summary") or "")[:700]
        result = {
            "status": status,
            "ok": bool(status in {"completed", "done"} and self.successful_actions > 0 and not blocker),
            "summary": evidence_summary,
            "successful_actions": int(self.successful_actions),
            "completion_confidence": int(self._completion_confidence()),
            "blocker": blocker[:500],
        }
        self.task_result = result
        self.blockers = [{"reason": blocker[:500], "class": str(self.last_error_class or "")[:120]}] if blocker else []
        return result

    def _write_manifest(self, *, status: str = "", snapshot: Optional[dict[str, Any]] = None) -> None:
        if not self.manifest_path:
            return
        try:
            snap = dict(snapshot or {})
            task_result = self._task_result_snapshot()
            payload = {
                "schema_version": "aegis_forgeclaw_run_manifest.v1",
                "run_id": self.run_id,
                "work_order_id": self.work_order_id,
                "goal": self.goal,
                "status": status or str(snap.get("terminal_state") or self.terminal_state or self.phase or "running"),
                "execution_surface": self.execution_surface,
                "max_steps": int(self.max_steps),
                "started_utc": self._started_utc,
                "updated_utc": _iso_now(),
                "done": bool(self.done),
                "save_dir": str(self.save_dir or ""),
                "session_log": str(self._session_log),
                "checkpoint": str(self._session_ckpt),
                "latest_status": snap,
                "work_order": self.work_order,
                "verification_profile": self.verification_profile,
                "executor_profile": self.executor_profile,
                "observation_digest": dict(self.observation_digest or {}),
                "visible_state": dict(self.visible_state or {}),
                "web_evidence": dict(self.web_evidence or {}),
                "screen_parse": dict(self.screen_parse or {}),
                "task_result": task_result,
                "blockers": list(self.blockers or []),
                "verified_by": "aegis_forgeclaw",
                "artifacts": self._manifest_artifacts(),
            }
            path = Path(self.manifest_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n", encoding="utf-8")
            tmp.replace(path)
        except Exception:
            pass

    def _classify_task_profile(self) -> str:
        goal_l = str(self.goal or "").lower()
        if any(token in goal_l for token in ("what do you see", "what's on screen", "describe", "explore", "navigate here", "inspect screen")):
            return "guided_explore"
        if (
            "http://" in goal_l
            or "https://" in goal_l
            or " url " in f" {goal_l} "
            or any(
                token in goal_l
                for token in (
                    "website",
                    "browser",
                    "firefox",
                    "chrome",
                    "yahoo finance",
                    "google finance",
                    "cnbc",
                    "nasdaq",
                    "stock quote",
                    "stock value",
                    "trading site",
                )
            )
        ):
            return "url_navigation"
        if any(token in goal_l for token in ("vs code", "vscode", "forge", "codex", "command palette")):
            return "vscode_panel"
        if any(token in goal_l for token in ("terminal", "echo ", "press enter", "run command")):
            return "terminal_action"
        return "generic"

    def _completion_confidence(self) -> int:
        score = 40
        score += min(30, self.successful_actions * 12)
        score -= min(20, self.act_failures * 5)
        score -= min(15, self.reconnect_failures * 6)
        score -= min(10, self.overlay_only_streak * 2)
        score -= min(10, self.transport_unhealthy_streak * 3)
        if self.task_profile == "terminal_action":
            if self.terminal_signal_seen:
                score += 15
            elif self.terminal_expected_signal:
                score -= 18
        if self.terminal_state == "completed":
            score += 20
        elif self.terminal_state == "max_reached":
            score += 8
        elif self.terminal_state in {"blocked", "failed"}:
            score -= 25
        return max(0, min(100, int(score)))

    def _task_completion_ready(self) -> bool:
        profile = self.task_profile
        if profile == "url_navigation":
            return self.successful_actions >= 1 and self.overlay_only_streak == 0 and self.transport_unhealthy_streak == 0
        if profile == "vscode_panel":
            return self.successful_actions >= 2 and self.transport_unhealthy_streak == 0
        if profile == "terminal_action":
            return self.successful_actions >= 1 and bool(self.terminal_signal_seen or not self.terminal_expected_signal)
        if profile == "guided_explore":
            return self.successful_actions >= 1 and self.transport_unhealthy_streak == 0 and not bool(self.blocked_reason)
        return self.successful_actions >= 1 and self.transport_unhealthy_streak == 0

    def start(self) -> None:
        self._write_manifest(status="starting")
        self._thread = threading.Thread(target=self._loop, daemon=True, name=f"fc-{self.run_id}")
        self._thread.start()

    def events(self, timeout_s: float = 30.0) -> Iterator[dict]:
        """Yield event dicts until the session ends or timeout."""
        while True:
            try:
                item = self._q.get(timeout=timeout_s)
            except queue.Empty:
                break
            if item is None:
                break
            yield item

    def _checkpoint(self, step_idx: int, status: str) -> None:
        """Atomically persist session state so crashed runs are recoverable."""
        data = {
            "run_id": self.run_id,
            "goal": self.goal,
            "status": status,
            "step_index": step_idx,
            "max_steps": self.max_steps,
            "execution_surface": self.execution_surface,
            "started_utc": self._started_utc,
            "updated_utc": _iso_now(),
        }
        tmp = self._session_ckpt.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self._session_ckpt)

    def _emit(self, kind: str, detail: str = "", **data) -> None:
        self.last_event_kind = str(kind or "")
        ev = ClawEvent(ts=_iso_now(), kind=kind, session_id=self.run_id, detail=detail, data=data)
        self._q.put(ev.to_dict())
        ev.append_to(self._session_log)
        self._append_timeline_artifact(ev.to_dict())

    def _refresh_transport_state(self, perceive_result) -> None:
        sk = dict(getattr(perceive_result, "state_keys", {}) or {})
        state = str(sk.get("vm_transport_state") or "").strip().lower()
        if state in {"healthy", "degraded_overlay", "degraded_disconnected"}:
            self.transport_state = state
            if state == "healthy" and self.phase != "reconnect":
                self.recovery_stage = ""
        elif self.phase == "reconnect":
            self.transport_state = "recovering"
        self.degrade_reason = str(sk.get("vm_degrade_reason") or self.degrade_reason or "")
        self.frame_freshness = str(sk.get("vm_frame_freshness") or self.frame_freshness or "unknown")

    def _guided_scene_digest(self, perceive_result) -> list[dict[str, Any]]:
        candidates = _build_visual_candidates(self.goal, perceive_result)
        digest = [
            {
                "label": str(c.get("label") or ""),
                "kind": str(c.get("kind") or ""),
                "confidence": float(c.get("confidence") or 0.0),
                "rationale": str(c.get("rationale") or ""),
            }
            for c in candidates[:3]
        ]
        self.recommended_next_actions = digest
        return candidates

    def _select_guided_visual_candidate(self, perceive_result) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        candidates = self._guided_scene_digest(perceive_result)
        candidate = dict(candidates[0]) if candidates else {}
        if not candidate:
            self.visual_candidate_label = ""
            self.visual_candidate_confidence = 0.0
            self.visual_candidate_stable = False
            return {}, candidates
        sig = str(candidate.get("signature") or "")
        if sig and sig == self._last_visual_signature:
            self._last_visual_streak += 1
        else:
            self._last_visual_signature = sig
            self._last_visual_streak = 1
        stable_threshold = _guided_explore_min_stable_streak()
        stable = self._last_visual_streak >= stable_threshold
        self.visual_candidate_label = str(candidate.get("label") or "")
        self.visual_candidate_confidence = float(candidate.get("confidence") or 0.0)
        self.visual_candidate_stable = bool(stable)
        candidate["stable"] = bool(stable)
        return candidate, candidates

    def _guided_keyboard_fallback(self, perceive_result, *, step_id: str) -> Optional[StepPlan]:
        classes = classify_observation(perceive_result)
        goal_l = str(self.goal or "").lower()
        if "vm_guest_surface" not in classes:
            return None
        if any(token in goal_l for token in ("browser", "url", "tab", "website")):
            return StepPlan(
                step_id=step_id,
                session_id=self.run_id,
                action=ActionKind.KEYPRESS,
                value="ctrl+l",
                rationale="guided_explore fallback: focus browser address bar after visual click no-change.",
            )
        if any(token in goal_l for token in ("vs code", "vscode", "command palette", "search")):
            return StepPlan(
                step_id=step_id,
                session_id=self.run_id,
                action=ActionKind.KEYPRESS,
                value="ctrl+shift+p",
                rationale="guided_explore fallback: open command palette after visual click no-change.",
            )
        return None

    def status_snapshot(self) -> dict[str, Any]:
        snapshot = {
            "ok": True,
            "run_id": self.run_id,
            "work_order_id": self.work_order_id,
            "manifest_path": self.manifest_path,
            "done": bool(self.done),
            "phase": str(self.phase or "idle"),
            "last_event_kind": str(self.last_event_kind or ""),
            "last_error_class": str(self.last_error_class or ""),
            "blocked_reason": str(self.blocked_reason or ""),
            "successful_actions": int(self.successful_actions),
            "act_failures": int(self.act_failures),
            "transport_retry_count": int(self.transport_retry_count),
            "reconnect_attempts": int(self.reconnect_attempts),
            "reconnect_failures": int(self.reconnect_failures),
            "overlay_only_streak": int(self.overlay_only_streak),
            "transport_unhealthy_streak": int(self.transport_unhealthy_streak),
            "transport_state": str(self.transport_state or "healthy"),
            "degrade_reason": str(self.degrade_reason or ""),
            "recovery_stage": str(self.recovery_stage or ""),
            "frame_freshness": str(self.frame_freshness or "unknown"),
            "task_profile": str(self.task_profile or "generic"),
            "completion_confidence": int(self._completion_confidence()),
            "verification_profile": self.verification_profile,
            "executor_profile": self.executor_profile,
            "observation_digest": dict(self.observation_digest or {}),
            "visible_state": dict(self.visible_state or {}),
            "web_evidence": dict(self.web_evidence or {}),
            "screen_parse": dict(self.screen_parse or {}),
            "task_result": self._task_result_snapshot(),
            "blockers": list(self.blockers or []),
            "verified_by": "aegis_forgeclaw",
            "artifacts": self._manifest_artifacts(),
            "terminal_expected_signal": str(self.terminal_expected_signal or ""),
            "terminal_signal_seen": bool(self.terminal_signal_seen),
            "visual_candidate_label": str(self.visual_candidate_label or ""),
            "visual_candidate_confidence": float(self.visual_candidate_confidence or 0.0),
            "visual_candidate_stable": bool(self.visual_candidate_stable),
            "recommended_next_actions": list(self.recommended_next_actions or []),
            "terminal_state": str(self.terminal_state or ("done" if self.done else "running")),
            "mcp_capabilities": dict(self.mcp_capabilities or {}),
            "step_traces": self.step_traces(),
        }
        self._write_manifest(snapshot=snapshot)
        return snapshot

    def _captcha_gate_should_halt(self, step, pr, step_id: str, idx: int) -> bool:
        """Phase helper (extracted from _loop): if a captcha is detected, surface it
        and halt for human review. ForgeClaw never attempts to defeat a captcha.

        Returns True when the run must stop (caller breaks the loop).
        """
        if self.execution_surface != "vm_guest":
            return False
        if str((pr.state_keys or {}).get("captcha_detected") or "").lower() != "true":
            return False
        captcha_kind = str((pr.state_keys or {}).get("captcha_kind") or "captcha_gate")
        captcha_provider = str((pr.state_keys or {}).get("captcha_provider") or "unknown")
        self._emit(
            "step_captcha_detected",
            captcha_kind,
            step_id=step_id,
            captcha_kind=captcha_kind,
            provider=captcha_provider,
            screenshot_path=str(pr.screenshot_path or ""),
        )
        step.last_error = "human_review_required"
        step.finish(StepVerdict.FAIL)
        self.last_error_class = "human_review_required"
        self.blocked_reason = f"captcha_gate:{captcha_kind}:{captcha_provider}"
        self.blockers.append({"class": "human_review_required", "detail": self.blocked_reason})
        self.phase = "blocked"
        self.terminal_state = "blocked"
        self._emit(
            "session_blocked",
            "captcha_requires_human_review",
            step_id=step_id,
            blocked_reason=self.blocked_reason,
            execution_surface=self.execution_surface,
        )
        self._checkpoint(idx, "FAILED")
        return True

    def step_traces(self) -> list[dict[str, Any]]:
        """Compact per-step diagnosis records derived from the finished steps.

        Answers, for each step: how far it got (phase_reached), what it tried
        (action/target), and why it stopped (verdict + failure_class). Built from
        the ClawStep records so it never depends on the loop's internal flow.
        """
        traces: list[dict[str, Any]] = []
        last_index = len(self._steps) - 1
        for i, step in enumerate(self._steps):
            target = step.proposed_target or (step.proposed_value or "")
            failure_class = ""
            if step.verdict == StepVerdict.FAIL:
                # per-step error if present, else the session-level class for the last step
                failure_class = str(step.last_error or "")
                if not failure_class and i == last_index:
                    failure_class = str(self.last_error_class or self.blocked_reason or "")
            traces.append(
                StepTrace(
                    step_index=int(step.index),
                    step_id=str(step.step_id),
                    phase_reached=step.phase.value,
                    verdict=step.verdict.value,
                    action=(step.proposed_action.value if step.proposed_action else ""),
                    target=str(target or ""),
                    act_ok=(step.verdict == StepVerdict.PASS) if step.verdict != StepVerdict.SKIPPED else None,
                    failure_class=failure_class,
                    note=str(step.last_error or ""),
                ).to_dict()
            )
        return traces

    def _write_step_traces_artifact(self) -> None:
        if not self._artifact_root:
            return
        try:
            path = self._artifact_root / "step_traces.jsonl"
            with path.open("w", encoding="utf-8") as fp:
                for trace in self.step_traces():
                    fp.write(json.dumps(trace, ensure_ascii=True) + "\n")
        except Exception:
            pass

    def _append_run_summary(self) -> None:
        self._write_step_traces_artifact()
        summary = {
            "ts": _iso_now(),
            "run_id": self.run_id,
            "goal": self.goal,
            "step_traces": self.step_traces(),
            "execution_surface": self.execution_surface,
            "max_steps": int(self.max_steps),
            "terminal_state": str(self.terminal_state or ""),
            "blocked_reason": str(self.blocked_reason or ""),
            "last_error_class": str(self.last_error_class or ""),
            "successful_actions": int(self.successful_actions),
            "act_failures": int(self.act_failures),
            "transport_retry_count": int(self.transport_retry_count),
            "reconnect_attempts": int(self.reconnect_attempts),
            "reconnect_failures": int(self.reconnect_failures),
            "overlay_only_streak": int(self.overlay_only_streak),
            "transport_unhealthy_streak": int(self.transport_unhealthy_streak),
            "transport_state": str(self.transport_state or "healthy"),
            "degrade_reason": str(self.degrade_reason or ""),
            "recovery_stage": str(self.recovery_stage or ""),
            "frame_freshness": str(self.frame_freshness or "unknown"),
            "task_profile": str(self.task_profile or "generic"),
            "completion_confidence": int(self._completion_confidence()),
            "verification_profile": self.verification_profile,
            "executor_profile": self.executor_profile,
            "observation_digest": dict(self.observation_digest or {}),
            "visible_state": dict(self.visible_state or {}),
            "web_evidence": dict(self.web_evidence or {}),
            "screen_parse": dict(self.screen_parse or {}),
            "task_result": self._task_result_snapshot(),
            "blockers": list(self.blockers or []),
            "verified_by": "aegis_forgeclaw",
            "artifacts": self._manifest_artifacts(),
            "terminal_expected_signal": str(self.terminal_expected_signal or ""),
            "terminal_signal_seen": bool(self.terminal_signal_seen),
            "visual_candidate_label": str(self.visual_candidate_label or ""),
            "visual_candidate_confidence": float(self.visual_candidate_confidence or 0.0),
            "visual_candidate_stable": bool(self.visual_candidate_stable),
            "recommended_next_actions": list(self.recommended_next_actions or []),
            "last_event_kind": str(self.last_event_kind or ""),
            "done": bool(self.done),
            "mcp_capabilities": dict(self.mcp_capabilities or {}),
        }
        try:
            _RUN_SUMMARY_LOG.parent.mkdir(parents=True, exist_ok=True)
            with _RUN_SUMMARY_LOG.open("a", encoding="utf-8") as fp:
                fp.write(json.dumps(summary, ensure_ascii=True) + "\n")
        except Exception:
            pass
        self._write_manifest(status=str(self.terminal_state or "done"), snapshot=summary)

    def _loop(self) -> None:
        self.phase = "starting"
        self.terminal_state = "running"
        self.last_error_class = ""
        self.blocked_reason = ""
        self._started_utc = _iso_now()
        self._checkpoint(-1, "ACTIVE")
        self._emit(
            "session_start",
            f"Goal: {self.goal}",
            goal=self.goal,
            execution_surface=self.execution_surface,
            mcp_tool_count=int((self.mcp_capabilities or {}).get("tool_count") or 0),
            mcp_visual_operator_tools=list((self.mcp_capabilities or {}).get("visual_operator_tools") or []),
        )
        try:
            from .vision.router import get_router as _get_vision_router
            _pf = _get_vision_router().run_preflight(force_refresh=True)
            if not bool(_pf.get("ok")):
                self._emit(
                    "vision_preflight_warn",
                    str(_pf.get("reason") or "vision_preflight_failed"),
                    preflight_ok=False,
                    required_model=str(_pf.get("required_model") or ""),
                    primary_pipeline=str(_pf.get("primary") or ""),
                    degrade_recommended=bool(_pf.get("degrade_recommended")),
                    error=str(_pf.get("error") or ""),
                )
        except Exception:
            pass
        self.task_profile = self._classify_task_profile()
        self.terminal_expected_signal = _extract_terminal_expected_signal(self.goal)
        self.terminal_signal_seen = False
        consecutive_wait_steps = 0
        self.successful_actions = 0
        self.act_failures = 0
        self.overlay_only_streak = 0
        self.transport_unhealthy_streak = 0
        self.transport_state = "healthy"
        self.degrade_reason = ""
        self.recovery_stage = ""
        self.frame_freshness = "unknown"
        self.visual_candidate_label = ""
        self.visual_candidate_confidence = 0.0
        self.visual_candidate_stable = False
        self.recommended_next_actions = []
        self._last_visual_signature = ""
        self._last_visual_streak = 0
        self._active_visual_candidate = {}
        vm_transport_reconnect_failures = 0
        vm_overlay_reconnect_failures = 0
        vm_wait_recovery_failures = 0
        last_recovery_step = ""
        command_palette_failures = 0
        try:
            for idx in range(self.max_steps):
                step_id = f"{self.run_id}_s{idx}"
                step = ClawStep(
                    step_id=step_id,
                    session_id=self.run_id,
                    index=idx,
                    goal=self.goal,
                    phase=StepPhase.PENDING,
                )
                step.start()
                self._steps.append(step)
                self.phase = "perceive"
                self._emit("step_start", f"Step {idx + 1}/{self.max_steps}", step_id=step_id, index=idx)

                # FC1 Perceive
                step.phase = StepPhase.PERCEIVE
                self._emit("step_perceive", "capturing screen...", step_id=step_id)
                pr = _perceive.perceive(
                    step,
                    goal=self.goal,
                    save_dir=self.save_dir,
                    execution_surface=self.execution_surface,
                )
                perceive_path = self._step_artifact_path(idx, "perceive")
                if perceive_path:
                    pr.save(perceive_path)
                    step.evidence.perceive_path = str(perceive_path)
                if pr.screenshot_path:
                    step.evidence.screenshot_before = str(pr.screenshot_path)
                self._record_observation(pr)
                self._emit(
                    "step_perceive",
                    (pr.ocr_text[:180].replace("\n", " ") if pr.ocr_text else "(no text)"),
                    step_id=step_id,
                    window=pr.active_window_title,
                    screenshot_path=str(pr.screenshot_path or ""),
                    ocr_preview=str(pr.ocr_text or "")[:500],
                    adapter=pr.adapter_used.value,
                    reasoning_context=build_vm_operator_context(goal=self.goal, perceive_result=pr)
                    if self.execution_surface == "vm_guest" else "",
                )
                if self.execution_surface == "vm_guest":
                    self._refresh_transport_state(pr)
                if self.task_profile == "guided_explore" and self.execution_surface == "vm_guest":
                    candidates = self._guided_scene_digest(pr)
                    self._emit(
                        "step_scene_digest",
                        "guided_explore_candidates",
                        step_id=step_id,
                        candidates=self.recommended_next_actions,
                        candidate_count=len(candidates),
                        execution_surface=self.execution_surface,
                    )
                if self.task_profile == "terminal_action" and self.terminal_expected_signal:
                    observed = _observation_text(pr)
                    if self.terminal_expected_signal.lower() in observed:
                        if not self.terminal_signal_seen:
                            self._emit(
                                "step_goal_probe",
                                "terminal signal detected in VM output",
                                step_id=step_id,
                                expected_signal=self.terminal_expected_signal,
                                execution_surface=self.execution_surface,
                            )
                        self.terminal_signal_seen = True
                if (
                    self.task_profile == "terminal_action"
                    and self.terminal_signal_seen
                    and self.successful_actions > 0
                    and not bool(self.blocked_reason or self.terminal_state in {"blocked", "failed"})
                ):
                    self._checkpoint(idx, "COMPLETED")
                    self.terminal_state = "completed"
                    self.phase = "completed"
                    self._emit(
                        "session_complete",
                        "terminal command signal observed",
                        goal=self.goal,
                        expected_signal=self.terminal_expected_signal,
                        completion_confidence=int(self._completion_confidence()),
                        task_profile=self.task_profile,
                    )
                    break

                vm_overlay_only = False
                vm_transport_unhealthy = False
                vm_transport_state = "healthy"
                if self.execution_surface == "vm_guest":
                    vm_overlay_only = _is_vm_overlay_only(pr)
                    vm_transport_state = str((pr.state_keys or {}).get("vm_transport_state") or "healthy").strip().lower()
                    self.overlay_only_streak = self.overlay_only_streak + 1 if vm_overlay_only else 0
                    vm_transport_unhealthy = vm_transport_state == "degraded_disconnected" or _is_vm_transport_unhealthy(pr)
                    self.transport_unhealthy_streak = self.transport_unhealthy_streak + 1 if vm_transport_unhealthy else 0

                if _goal_met(pr):
                    terminal_signal_active = bool(self.blocked_reason or self.terminal_state in {"blocked", "failed"})
                    if self.successful_actions > 0 and not vm_overlay_only and not terminal_signal_active:
                        self._checkpoint(idx, "COMPLETED")
                        self.terminal_state = "completed"
                        self.phase = "completed"
                        self._emit(
                            "session_complete",
                            "goal achieved",
                            goal=self.goal,
                            successful_actions=self.successful_actions,
                        )
                        break
                    self._emit(
                        "step_goal_probe",
                        "goal signal ignored: insufficient proof",
                        step_id=step_id,
                        successful_actions=self.successful_actions,
                        vm_overlay_only=vm_overlay_only,
                        execution_surface=self.execution_surface,
                    )

                if self.execution_surface == "vm_guest":
                    if vm_transport_unhealthy and self.transport_unhealthy_streak >= _VM_TRANSPORT_UNHEALTHY_STREAK_TRIGGER:
                        self.phase = "reconnect"
                        self.transport_state = "recovering"
                        self.recovery_stage = "A_connect"
                        last_recovery_step = "transport_unhealthy_reconnect"
                        self._emit(
                            "step_transport_unhealthy",
                            "vm overlay/disconnect markers persisted; attempting reconnect",
                            step_id=step_id,
                            unhealthy_streak=self.transport_unhealthy_streak,
                            execution_surface=self.execution_surface,
                        )
                        reconnect = _act.vm_guest_reconnect(timeout_s=12.0)
                        self.reconnect_attempts += 1
                        reconnect_ok = bool(reconnect.get("ok"))
                        reconnect_error_class = str(reconnect.get("error_class") or "")
                        if reconnect_ok:
                            self.transport_unhealthy_streak = 0
                            self.overlay_only_streak = 0
                            self.recovery_stage = "B_recapture"
                            self._emit(
                                "step_transport_recover",
                                "ok: vm transport reconnected",
                                step_id=step_id,
                                reconnect_attempts=self.reconnect_attempts,
                                execution_surface=self.execution_surface,
                            )
                            time.sleep(1.5)
                            self.recovery_stage = "C_reperceive"
                            self._checkpoint(idx, "ACTIVE")
                            continue
                        vm_transport_reconnect_failures += 1
                        self.reconnect_failures = vm_transport_reconnect_failures
                        self.last_error_class = reconnect_error_class or "handshake_io"
                        self._emit(
                            "step_transport_recover",
                            f"FAIL: {str(reconnect.get('error_detail') or reconnect.get('error') or 'vm reconnect failed')}",
                            step_id=step_id,
                            error_class=self.last_error_class,
                            reconnect_failures=vm_transport_reconnect_failures,
                            execution_surface=self.execution_surface,
                        )
                        if vm_transport_reconnect_failures >= _VM_RECOVERY_MAX_FAILURES:
                            self._checkpoint(idx, "FAILED")
                            self.phase = "blocked"
                            self.terminal_state = "blocked"
                            self.transport_state = "blocked"
                            self.recovery_stage = "blocked"
                            self.blocked_reason = "vm_transport_unstable"
                            self._emit(
                                "session_blocked",
                                "session_blocked: vm_transport_unstable",
                                step_id=step_id,
                                blocked_reason=self.blocked_reason,
                                error_class=self.last_error_class,
                                notes=[
                                    "VM transport remained unhealthy after reconnect attempts.",
                                    "Run /forgeclaw/vm/connect and confirm the VM console is Live before retrying.",
                                ],
                                execution_surface=self.execution_surface,
                            )
                            break
                        self._checkpoint(idx, "ACTIVE")
                        time.sleep(0.8)
                        continue
                    if vm_overlay_only and self.overlay_only_streak >= _VM_OVERLAY_ONLY_STREAK_TRIGGER:
                        self.phase = "reconnect"
                        self.transport_state = "recovering"
                        self.recovery_stage = "A_connect"
                        last_recovery_step = "overlay_only_reconnect"
                        self._emit(
                            "step_overlay_recover",
                            "overlay-only streak persisted; attempting reconnect before planning",
                            step_id=step_id,
                            overlay_only_streak=self.overlay_only_streak,
                            execution_surface=self.execution_surface,
                        )
                        reconnect = _act.vm_guest_reconnect(timeout_s=12.0)
                        self.reconnect_attempts += 1
                        reconnect_ok = bool(reconnect.get("ok"))
                        reconnect_error_class = str(reconnect.get("error_class") or "")
                        if reconnect_ok:
                            self.transport_unhealthy_streak = 0
                            self.overlay_only_streak = 0
                            self.recovery_stage = "B_recapture"
                            self._emit(
                                "step_overlay_recover",
                                "ok: overlay-only reconnect completed",
                                step_id=step_id,
                                reconnect_attempts=self.reconnect_attempts,
                                execution_surface=self.execution_surface,
                            )
                            time.sleep(1.5)
                            self.recovery_stage = "C_reperceive"
                            self._checkpoint(idx, "ACTIVE")
                            continue
                        vm_overlay_reconnect_failures += 1
                        vm_transport_reconnect_failures += 1
                        self.reconnect_failures = vm_transport_reconnect_failures
                        self.last_error_class = reconnect_error_class or "handshake_io"
                        self._emit(
                            "step_overlay_recover",
                            f"FAIL: {str(reconnect.get('error_detail') or reconnect.get('error') or 'vm reconnect failed')}",
                            step_id=step_id,
                            error_class=self.last_error_class,
                            overlay_reconnect_failures=vm_overlay_reconnect_failures,
                            execution_surface=self.execution_surface,
                        )
                        if vm_overlay_reconnect_failures >= _VM_RECOVERY_MAX_FAILURES:
                            self._checkpoint(idx, "FAILED")
                            self.phase = "blocked"
                            self.terminal_state = "blocked"
                            self.transport_state = "blocked"
                            self.recovery_stage = "blocked"
                            self.blocked_reason = "vm_frame_stale" if str(self.frame_freshness or "").lower() == "stale" else "vm_overlay_recovery_exhausted"
                            self._emit(
                                "session_blocked",
                                "session_blocked: vm_overlay_recovery_exhausted",
                                step_id=step_id,
                                blocked_reason=self.blocked_reason,
                                error_class=self.last_error_class,
                                notes=[
                                    "Overlay-only state persisted after bounded reconnect recovery attempts.",
                                    f"last_recovery_step={last_recovery_step or 'overlay_only_reconnect'}",
                                ],
                                execution_surface=self.execution_surface,
                            )
                            break
                        self._checkpoint(idx, "ACTIVE")
                        time.sleep(0.8)
                        continue

                # CAPTCHA gate: ForgeClaw pauses for a human rather than solving it.
                if self._captcha_gate_should_halt(step, pr, step_id, idx):
                    break

                # FC2 Plan
                step.phase = StepPhase.PLAN
                self.phase = "plan"
                self._emit("step_plan", "planning...", step_id=step_id)
                strategy_decision = None
                web_agent_preferred = (
                    self.task_profile == "url_navigation"
                    and _web_agent_enabled()
                    and _goal_is_ambiguous_web_workflow(self.goal)
                )
                if self.execution_surface == "vm_guest" and not web_agent_preferred:
                    strategy_decision = deterministic_pre_plan(
                        step=step,
                        perceive_result=pr,
                        goal=self.goal,
                        strategy_state=self._vm_strategy_state,
                    )
                    if strategy_decision.fail_closed:
                        self.blocked_reason = str(strategy_decision.reason or "strategy_fail_closed")
                        self.phase = "blocked"
                        self.terminal_state = "blocked"
                        self.transport_state = "blocked"
                        self.recovery_stage = "blocked"
                        self._checkpoint(idx, "FAILED")
                        self._emit(
                            "session_blocked",
                            strategy_decision.reason,
                            step_id=step_id,
                            blocked_reason=self.blocked_reason,
                            notes=strategy_decision.notes,
                            execution_surface=self.execution_surface,
                        )
                        break
                plan_source = "unknown"
                if strategy_decision and strategy_decision.has_plan:
                    sp = strategy_decision.plan
                    plan_source = "deterministic_rule"
                    self._emit(
                        "step_strategy",
                        strategy_decision.reason,
                        step_id=step_id,
                        notes=strategy_decision.notes,
                        execution_surface=self.execution_surface,
                    )
                else:
                    if web_agent_preferred:
                        sp = _web_agent_plan_from_goal(step, self.goal)
                        plan_source = "web_agent_task"
                        self.executor_profile = "browser_use"
                        self._emit(
                            "step_strategy",
                            "web_agent_task_selected",
                            step_id=step_id,
                            url=sp.url,
                            web_task=sp.web_task,
                            execution_surface=self.execution_surface,
                        )
                    elif self.task_profile == "guided_explore" and self.execution_surface == "vm_guest":
                        selected, all_candidates = self._select_guided_visual_candidate(pr)
                        self._active_visual_candidate = dict(selected or {})
                        if selected and bool(selected.get("stable")) and not _visual_candidate_label_is_destructive(str(selected.get("label") or "")):
                            sp = StepPlan(
                                step_id=step_id,
                                session_id=self.run_id,
                                planned_utc=_iso_now(),
                                action=ActionKind.CLICK,
                                target_key=str(selected.get("label") or ""),
                                target_coords=dict(selected.get("center") or {}),
                                rationale=(
                                    "guided_explore visual candidate click; "
                                    + str(selected.get("rationale") or "")
                                ),
                            )
                            plan_source = "guided_explore_visual"
                        elif selected:
                            candidate_confidence = float(selected.get("confidence") or 0.0)
                            destructive_label = _visual_candidate_label_is_destructive(str(selected.get("label") or ""))
                            if destructive_label or candidate_confidence >= _guided_explore_probe_confidence_min():
                                reason = "destructive_label" if destructive_label else "single_frame_high_confidence"
                                sp = _guided_visual_probe_plan(
                                    step_id=step_id,
                                    session_id=self.run_id,
                                    selected=selected,
                                    reason=reason,
                                )
                                plan_source = "guided_explore_visual_probe"
                                self._emit(
                                    "step_visual_stability_probe",
                                    "using safe hover probe before click",
                                    step_id=step_id,
                                    visual_candidate_label=str(selected.get("label") or ""),
                                    visual_candidate_confidence=candidate_confidence,
                                    visual_candidate_streak=int(self._last_visual_streak),
                                    visual_candidate_stable=bool(selected.get("stable")),
                                    reason=reason,
                                    execution_surface=self.execution_surface,
                                )
                            else:
                                self.blocked_reason = "visual_target_unstable"
                                self.phase = "blocked"
                                self.terminal_state = "blocked"
                                self.transport_state = "blocked"
                                self.recovery_stage = "blocked"
                                self._checkpoint(idx, "FAILED")
                                self._emit(
                                    "session_blocked",
                                    self.blocked_reason,
                                    step_id=step_id,
                                    blocked_reason=self.blocked_reason,
                                    visual_candidate_label=str(selected.get("label") or ""),
                                    visual_candidate_confidence=candidate_confidence,
                                    visual_candidate_streak=int(self._last_visual_streak),
                                    notes=["guided_explore candidate is not stable and confidence is below safe probe threshold."],
                                    execution_surface=self.execution_surface,
                                )
                                break
                        else:
                            sp = StepPlan(
                                step_id=step_id,
                                session_id=self.run_id,
                                planned_utc=_iso_now(),
                                action=ActionKind.KEYPRESS,
                                value="esc",
                                rationale="guided_explore safe keyboard probe: no confident visual target found.",
                            )
                            plan_source = "guided_explore_keyboard_probe"
                            self._emit(
                                "step_visual_stability_probe",
                                "using safe keyboard probe because no visual target was actionable",
                                step_id=step_id,
                                candidates=self.recommended_next_actions,
                                execution_surface=self.execution_surface,
                            )
                    else:
                        sp = _plan.plan(step, pr, self.goal, policy=self.policy)
                        plan_source = "llm_planner"
                action_name = sp.action.value if sp.action else "none"
                step.proposed_action = sp.action
                step.proposed_target = sp.target_key
                step.proposed_value = sp.value
                step.expected_state = dict(sp.expected_state)
                step.verify_predicate = str(sp.verify_predicate or "")
                if path := self._step_artifact_path(idx, "plan"):
                    sp.save(path)
                self._emit(
                    "step_plan",
                    f"{action_name} -> {sp.target_key or sp.value or '?'}",
                    step_id=step_id,
                    action=action_name,
                    target=sp.target_key,
                    rationale=sp.rationale,
                    plan_source=plan_source,
                    perception_adapter=pr.adapter_used.value,
                    execution_surface=self.execution_surface,
                )

                if sp.action in (None, ActionKind.WAIT):
                    consecutive_wait_steps += 1
                    self._emit("step_plan", "no clear action - waiting", step_id=step_id)
                    if self.execution_surface == "vm_guest" and consecutive_wait_steps >= _VM_WAIT_RECOVERY_TRIGGER:
                        self.phase = "reconnect"
                        self.transport_state = "recovering"
                        self.recovery_stage = "A_connect"
                        last_recovery_step = "wait_loop_reconnect"
                        self._emit(
                            "step_recover",
                            "wait_loop_reconnect_attempt",
                            step_id=step_id,
                            wait_streak=consecutive_wait_steps,
                            execution_surface=self.execution_surface,
                        )
                        reconnect = _act.vm_guest_reconnect(timeout_s=12.0)
                        self.reconnect_attempts += 1
                        reconnect_ok = bool(reconnect.get("ok"))
                        reconnect_error_class = str(reconnect.get("error_class") or "")
                        if reconnect_ok:
                            self.transport_unhealthy_streak = 0
                            self.overlay_only_streak = 0
                            vm_wait_recovery_failures = 0
                            consecutive_wait_steps = 0
                            self.recovery_stage = "B_recapture"
                            self._emit(
                                "step_recover",
                                "wait_loop_reconnect_ok",
                                step_id=step_id,
                                reconnect_attempts=self.reconnect_attempts,
                                execution_surface=self.execution_surface,
                            )
                            self._checkpoint(idx, "ACTIVE")
                            time.sleep(1.5)
                            self.recovery_stage = "C_reperceive"
                            continue
                        vm_wait_recovery_failures += 1
                        vm_transport_reconnect_failures += 1
                        self.reconnect_failures = vm_transport_reconnect_failures
                        self.last_error_class = reconnect_error_class or "handshake_io"
                        self._emit(
                            "step_recover",
                            "wait_loop_reconnect_failed",
                            step_id=step_id,
                            error_class=self.last_error_class,
                            wait_recovery_failures=vm_wait_recovery_failures,
                            execution_surface=self.execution_surface,
                        )
                        if (
                            vm_wait_recovery_failures >= _VM_WAIT_RECOVERY_MAX_FAILURES
                            or consecutive_wait_steps >= _VM_WAIT_STALL_LIMIT
                        ):
                            self._checkpoint(idx, "FAILED")
                            self.blocked_reason = "vm_wait_recovery_exhausted"
                            self.phase = "blocked"
                            self.terminal_state = "blocked"
                            self.transport_state = "blocked"
                            self.recovery_stage = "blocked"
                            self._emit(
                                "session_blocked",
                                "vm_wait_recovery_exhausted",
                                step_id=step_id,
                                blocked_reason=self.blocked_reason,
                                wait_streak=consecutive_wait_steps,
                                notes=[f"last_recovery_step={last_recovery_step or 'wait_loop_reconnect'}"],
                                execution_surface=self.execution_surface,
                            )
                            break
                        self._checkpoint(idx, "ACTIVE")
                        time.sleep(0.8)
                        continue
                    if self.execution_surface != "vm_guest" and consecutive_wait_steps >= 4:
                        self._checkpoint(idx, "FAILED")
                        self.blocked_reason = "wait_limit_reached"
                        self.phase = "blocked"
                        self.terminal_state = "blocked"
                        self.transport_state = "blocked"
                        self.recovery_stage = "blocked"
                        self._emit(
                            "session_blocked",
                            "wait_limit_reached",
                            step_id=step_id,
                            blocked_reason=self.blocked_reason,
                            wait_streak=consecutive_wait_steps,
                            execution_surface=self.execution_surface,
                        )
                        break
                    time.sleep(2.0)
                    continue
                consecutive_wait_steps = 0

                # FC3 Act
                step.phase = StepPhase.ACT
                self.phase = "act"
                self._emit("step_act", f"executing {action_name}...", step_id=step_id)
                ar = _act.act(sp, execution_surface=self.execution_surface)
                if sp.action == ActionKind.WEB_AGENT_TASK:
                    self.executor_profile = str((ar.raw_result or {}).get("executor_profile") or self.executor_profile or "browser_use")
                    self.web_evidence = dict(ar.raw_result or {})
                elif sp.action == ActionKind.BROWSER_NAVIGATE:
                    self.executor_profile = "playwright" if self.execution_surface == "desktop_host" else "vnc_guest"
                elif self.execution_surface == "vm_guest":
                    self.executor_profile = self.executor_profile or "vnc_visual"
                if path := self._step_artifact_path(idx, "act"):
                    ar.save(path)
                step.evidence.act_path = str(path) if path else None
                if ar.screenshot_before:
                    step.evidence.screenshot_before = ar.screenshot_before
                if ar.screenshot_after:
                    step.evidence.screenshot_after = ar.screenshot_after
                self.transport_retry_count += int(ar.transport_retry_count or 0)
                self.reconnect_attempts += int(ar.reconnect_attempts or 0)
                self._emit(
                    "step_act",
                    f"{'ok' if ar.success else 'FAIL'}: {ar.error or ''} ({ar.duration_ms}ms)",
                    step_id=step_id,
                    success=ar.success,
                    error=ar.error,
                    error_class=str(ar.error_class or ""),
                    ms=ar.duration_ms,
                    transport_retry_count=int(ar.transport_retry_count or 0),
                    reconnect_attempts=int(ar.reconnect_attempts or 0),
                    reconnect_ok=bool(ar.reconnect_ok),
                    execution_surface=self.execution_surface,
                )
                if ar.success:
                    self.successful_actions += 1
                    if _is_ctrl_shift_p(sp):
                        command_palette_failures = 0

                if not ar.success:
                    self.act_failures += 1
                    self.last_error_class = str(ar.error_class or self.last_error_class or "")
                    if sp.action == ActionKind.WEB_AGENT_TASK:
                        observed_web_state = {
                            "executor_profile": str((ar.raw_result or {}).get("executor_profile") or self.executor_profile or ""),
                            "final_url": str((ar.raw_result or {}).get("final_url") or ""),
                            "title": str((ar.raw_result or {}).get("title") or ""),
                            "summary": str((ar.raw_result or {}).get("summary") or "")[:700],
                            "error_class": str((ar.raw_result or {}).get("error_class") or ar.error_class or ""),
                        }
                        vr = VerifyResult(
                            step_id=pr.step_id,
                            session_id=pr.session_id,
                            verdict=StepVerdict.FAIL,
                            observed_state=observed_web_state,
                            expected_state={"success_criteria": str(sp.success_criteria or "")},
                            predicate_used="web_agent_evidence_ok",
                            predicate_met=False,
                            state_diff={"added": observed_web_state, "removed": {}, "changed": {}, "unchanged": {}},
                            notes=f"web agent failed: {ar.error or ar.error_class or 'unknown'}",
                        )
                        if path := self._step_artifact_path(idx, "verify"):
                            vr.save(path)
                            step.evidence.verify_path = str(path)
                        self._checkpoint(idx, "FAILED")
                        self.blocked_reason = str(ar.error_class or ar.error or "web_agent_failed")
                        self.phase = "blocked"
                        self.terminal_state = "blocked"
                        self._emit(
                            "session_blocked",
                            self.blocked_reason,
                            step_id=step_id,
                            blocked_reason=self.blocked_reason,
                            executor_profile=self.executor_profile,
                            web_evidence=self.web_evidence,
                            execution_surface=self.execution_surface,
                        )
                        break
                    if self.execution_surface == "vm_guest":
                        if _is_ctrl_shift_p(sp):
                            command_palette_failures += 1
                            if command_palette_failures == 2:
                                self.phase = "reconnect"
                                self.transport_state = "recovering"
                                self.recovery_stage = "A_connect"
                                reconnect = _act.vm_guest_reconnect(timeout_s=12.0)
                                self.reconnect_attempts += 1
                                reconnect_ok = bool(reconnect.get("ok"))
                                reconnect_error = str(reconnect.get("error_detail") or reconnect.get("error") or "")
                                reconnect_error_class = str(reconnect.get("error_class") or "")
                                if reconnect_ok:
                                    self.recovery_stage = "B_recapture"
                                    self._emit(
                                        "step_recover",
                                        "command_palette_reconnect_ok",
                                        step_id=step_id,
                                        action="vm_connect",
                                        execution_surface=self.execution_surface,
                                    )
                                    time.sleep(1.5)
                                    self.recovery_stage = "C_reperceive"
                                    continue
                                vm_transport_reconnect_failures += 1
                                self.reconnect_failures = vm_transport_reconnect_failures
                                self.last_error_class = reconnect_error_class or self.last_error_class or "handshake_io"
                                self._emit(
                                    "step_recover",
                                    "command_palette_reconnect_failed",
                                    step_id=step_id,
                                    action="vm_connect",
                                    error_class=self.last_error_class,
                                    notes=[
                                        f"last_transport_error={reconnect_error or (ar.error or '')}",
                                        "Manual step: use /forgeclaw/vm/connect and ensure VM console is Live, then retry command palette flow.",
                                    ],
                                    execution_surface=self.execution_surface,
                                )
                                if vm_transport_reconnect_failures >= 2:
                                    self._checkpoint(idx, "FAILED")
                                    self.phase = "blocked"
                                    self.terminal_state = "blocked"
                                    self.transport_state = "blocked"
                                    self.recovery_stage = "blocked"
                                    self.blocked_reason = "vm_transport_unstable"
                                    self._emit(
                                        "session_blocked",
                                        "session_blocked: vm_transport_unstable",
                                        step_id=step_id,
                                        blocked_reason=self.blocked_reason,
                                        error_class=self.last_error_class,
                                        execution_surface=self.execution_surface,
                                    )
                                    break
                                continue
                        recovery = recovery_after_failure(
                            step=step,
                            perceive_result=pr,
                            failed_plan=sp,
                            error=ar.error or "action_failed",
                            strategy_state=self._vm_strategy_state,
                        )
                        if recovery.has_plan:
                            self._emit(
                                "step_recover",
                                recovery.reason,
                                step_id=step_id,
                                action=recovery.plan.action.value if recovery.plan and recovery.plan.action else "none",
                                value=recovery.plan.value if recovery.plan else "",
                                execution_surface=self.execution_surface,
                            )
                            rr = _act.act(recovery.plan, execution_surface=self.execution_surface)
                            self._emit(
                                "step_recover",
                                f"{'ok' if rr.success else 'FAIL'}: {rr.error or ''} ({rr.duration_ms}ms)",
                                step_id=step_id,
                                success=rr.success,
                                error=rr.error,
                                execution_surface=self.execution_surface,
                            )
                            if rr.success:
                                self.successful_actions += 1
                            time.sleep(0.4)
                            continue
                        if recovery.fail_closed:
                            self.blocked_reason = str(recovery.reason or "recovery_fail_closed")
                            self.phase = "blocked"
                            self.terminal_state = "blocked"
                            self.transport_state = "blocked"
                            self.recovery_stage = "blocked"
                            self._checkpoint(idx, "FAILED")
                            self._emit(
                                "session_blocked",
                                recovery.reason,
                                step_id=step_id,
                                blocked_reason=self.blocked_reason,
                                error_class=self.last_error_class,
                                notes=recovery.notes,
                                execution_surface=self.execution_surface,
                            )
                            break
                    step.finish(StepVerdict.FAIL)
                    self._emit("step_failed", ar.error or "action failed", step_id=step_id)
                    time.sleep(1.0)
                    continue

                # FC4 Verify
                step.phase = StepPhase.VERIFY
                self.phase = "verify"
                forced_verify_perceive = None
                if self.execution_surface == "vm_guest" and strategy_decision and strategy_decision.reason == "vm_url_submit_navigation":
                    self._emit(
                        "step_strategy",
                        "vm_url_post_submit_verify_window",
                        step_id=step_id,
                        wait_s=2.0,
                        execution_surface=self.execution_surface,
                    )
                    time.sleep(2.0)
                    post_step = ClawStep(
                        step_id=f"{step_id}_post_url",
                        session_id=self.run_id,
                        index=idx,
                        goal=self.goal,
                    )
                    forced_verify_perceive = _perceive.perceive(
                        post_step,
                        goal=self.goal,
                        save_dir=self.save_dir,
                        execution_surface=self.execution_surface,
                    )
                    if _is_vm_transport_unhealthy(forced_verify_perceive):
                        self.phase = "reconnect"
                        self.transport_state = "recovering"
                        self.recovery_stage = "A_connect"
                        last_recovery_step = "url_post_submit_overlay_reconnect"
                        self._emit(
                            "step_transport_unhealthy",
                            "url submit verify saw overlay/disconnect; reconnecting once before block",
                            step_id=step_id,
                            execution_surface=self.execution_surface,
                        )
                        reconnect = _act.vm_guest_reconnect(timeout_s=12.0)
                        self.reconnect_attempts += 1
                        reconnect_ok = bool(reconnect.get("ok"))
                        reconnect_error_class = str(reconnect.get("error_class") or "")
                        if reconnect_ok:
                            self.transport_unhealthy_streak = 0
                            self.overlay_only_streak = 0
                            self.recovery_stage = "B_recapture"
                            time.sleep(1.5)
                            post_step_recover = ClawStep(
                                step_id=f"{step_id}_post_url_recover",
                                session_id=self.run_id,
                                index=idx,
                                goal=self.goal,
                            )
                            forced_verify_perceive = _perceive.perceive(
                                post_step_recover,
                                goal=self.goal,
                                save_dir=self.save_dir,
                                execution_surface=self.execution_surface,
                            )
                            self.recovery_stage = "C_reperceive"
                        else:
                            vm_transport_reconnect_failures += 1
                            self.reconnect_failures = vm_transport_reconnect_failures
                            self.last_error_class = reconnect_error_class or "handshake_io"
                        if _is_vm_transport_unhealthy(forced_verify_perceive):
                            self._emit(
                                "step_recover",
                                "url_overlay_reopen_browser_retry",
                                step_id=step_id,
                                action="ctrl+n + ctrl+l + url + enter",
                                execution_surface=self.execution_surface,
                            )
                            recovery_actions = [
                                StepPlan(
                                    step_id=step_id,
                                    session_id=self.run_id,
                                    action=ActionKind.KEYPRESS,
                                    value="ctrl+n",
                                    rationale="URL recovery: open new browser window before final bounded retry.",
                                ),
                                StepPlan(
                                    step_id=step_id,
                                    session_id=self.run_id,
                                    action=ActionKind.KEYPRESS,
                                    value="ctrl+l",
                                    rationale="URL recovery: focus location bar in fresh window.",
                                ),
                                StepPlan(
                                    step_id=step_id,
                                    session_id=self.run_id,
                                    action=ActionKind.TYPE_SLOW,
                                    value=_plan._extract_url_from_goal(self.goal) if hasattr(_plan, "_extract_url_from_goal") else "",
                                    rationale="URL recovery: type goal URL.",
                                ),
                                StepPlan(
                                    step_id=step_id,
                                    session_id=self.run_id,
                                    action=ActionKind.KEYPRESS,
                                    value="enter",
                                    rationale="URL recovery: submit URL.",
                                ),
                            ]
                            typed_url = ""
                            try:
                                import re as _re
                                _m = _re.search(r"(https?://[^\s\]\)>'\"]+)", str(self.goal or ""), flags=_re.I)
                                typed_url = str(_m.group(1) if _m else "")
                            except Exception:
                                typed_url = ""
                            if typed_url:
                                recovery_actions[2].value = typed_url
                            for rp in recovery_actions:
                                rr = _act.act(rp, execution_surface=self.execution_surface)
                                self.transport_retry_count += int(rr.transport_retry_count or 0)
                                self.reconnect_attempts += int(rr.reconnect_attempts or 0)
                                self._emit(
                                    "step_recover",
                                    f"{'ok' if rr.success else 'FAIL'}: {rr.error or ''} ({rr.duration_ms}ms)",
                                    step_id=step_id,
                                    success=rr.success,
                                    error=rr.error,
                                    error_class=str(rr.error_class or ""),
                                    execution_surface=self.execution_surface,
                                )
                                if rr.success:
                                    self.successful_actions += 1
                                else:
                                    self.act_failures += 1
                                    self.last_error_class = str(rr.error_class or self.last_error_class or "")
                                    break
                                time.sleep(0.25)
                            post_step_retry = ClawStep(
                                step_id=f"{step_id}_post_url_retry_window",
                                session_id=self.run_id,
                                index=idx,
                                goal=self.goal,
                            )
                            forced_verify_perceive = _perceive.perceive(
                                post_step_retry,
                                goal=self.goal,
                                save_dir=self.save_dir,
                                execution_surface=self.execution_surface,
                            )
                        if _is_vm_transport_unhealthy(forced_verify_perceive):
                            self._checkpoint(idx, "FAILED")
                            self.phase = "blocked"
                            self.terminal_state = "blocked"
                            self.transport_state = "blocked"
                            self.recovery_stage = "blocked"
                            self.blocked_reason = "vm_url_navigation_unverified_overlay_only"
                            self._emit(
                                "session_blocked",
                                self.blocked_reason,
                                step_id=step_id,
                                blocked_reason=self.blocked_reason,
                                error_class=self.last_error_class,
                                notes=[
                                    "URL submit completed, but VM still reports overlay/disconnected state after post-submit verification window.",
                                    f"last_recovery_step={last_recovery_step or 'url_post_submit_overlay_reconnect'}",
                                    "Bounded browser reopen retry was attempted before block.",
                                    "Stop before unsupported pixel fallback.",
                                ],
                                execution_surface=self.execution_surface,
                            )
                            break
                time.sleep(0.8)
                if forced_verify_perceive is None:
                    after_step = ClawStep(
                        step_id=f"{step_id}_v",
                        session_id=self.run_id,
                        index=idx,
                        goal=self.goal,
                    )
                    pr_after = _perceive.perceive(
                        after_step,
                        goal=self.goal,
                        save_dir=self.save_dir,
                        execution_surface=self.execution_surface,
                    )
                else:
                    pr_after = forced_verify_perceive
                if self.execution_surface == "vm_guest":
                    self._refresh_transport_state(pr_after)
                vr = _verify_step(pr, pr_after, sp)
                if sp.action == ActionKind.WEB_AGENT_TASK:
                    web_ok = bool((ar.raw_result or {}).get("ok"))
                    web_blockers = (ar.raw_result or {}).get("blockers") if isinstance((ar.raw_result or {}).get("blockers"), list) else []
                    observed_web_state = {
                        "executor_profile": str((ar.raw_result or {}).get("executor_profile") or self.executor_profile or ""),
                        "final_url": str((ar.raw_result or {}).get("final_url") or ""),
                        "title": str((ar.raw_result or {}).get("title") or ""),
                        "summary": str((ar.raw_result or {}).get("summary") or "")[:700],
                        "error_class": str((ar.raw_result or {}).get("error_class") or ""),
                    }
                    vr = VerifyResult(
                        step_id=pr.step_id,
                        session_id=pr.session_id,
                        verdict=StepVerdict.PASS if web_ok else StepVerdict.FAIL,
                        observed_state=observed_web_state,
                        expected_state={"success_criteria": str(sp.success_criteria or "")},
                        predicate_used="web_agent_evidence_ok",
                        predicate_met=web_ok,
                        state_diff={"added": observed_web_state, "removed": {}, "changed": {}, "unchanged": {}},
                        screenshot_path=_first_web_screenshot(ar.raw_result, pr_after.screenshot_path),
                        notes="web agent evidence verified" if web_ok else f"web agent failed: {web_blockers or ar.error or 'unknown'}",
                    )
                if path := self._step_artifact_path(idx, "verify"):
                    vr.save(path)
                step.evidence.verify_path = str(path) if path else None

                if vr.verdict == StepVerdict.PASS:
                    step.finish(StepVerdict.PASS)
                    self._checkpoint(idx, "ACTIVE")
                    self._emit("step_verify_pass", vr.notes, step_id=step_id, diff=vr.state_diff)
                    if sp.action == ActionKind.WEB_AGENT_TASK:
                        self._checkpoint(idx, "COMPLETED")
                        self.phase = "completed"
                        self.terminal_state = "completed"
                        self._emit(
                            "session_complete",
                            "web agent task verified",
                            max_reached=False,
                            completion_confidence=int(self._completion_confidence()),
                            task_profile=self.task_profile,
                            executor_profile=self.executor_profile,
                            web_evidence=self.web_evidence,
                        )
                        break
                    if (
                        self.task_profile == "url_navigation"
                        and sp.action == ActionKind.BROWSER_NAVIGATE
                        and self.execution_surface == "vm_guest"
                        and self.transport_unhealthy_streak == 0
                        and self.overlay_only_streak == 0
                        and _url_navigation_observed(pr_after, self.goal)
                    ):
                        self._checkpoint(idx, "COMPLETED")
                        self.phase = "completed"
                        self.terminal_state = "completed"
                        self._emit(
                            "session_complete",
                            "url navigation verified from VM page evidence",
                            max_reached=False,
                            completion_confidence=int(self._completion_confidence()),
                            task_profile=self.task_profile,
                        )
                        break
                    if self.task_profile == "guided_explore":
                        self._checkpoint(idx, "COMPLETED")
                        self.phase = "completed"
                        self.terminal_state = "completed"
                        self._emit(
                            "session_complete",
                            "guided_explore_single_action_complete",
                            max_reached=False,
                            completion_confidence=int(self._completion_confidence()),
                            task_profile=self.task_profile,
                            recommended_next_actions=self.recommended_next_actions,
                        )
                        break
                    if (
                        self.task_profile == "terminal_action"
                        and sp.action == ActionKind.TERMINAL_COMMAND
                        and not self.terminal_signal_seen
                    ):
                        # Fallback terminal proof: deterministic terminal command succeeded and
                        # verify observed state change, even if OCR did not extract echoed token.
                        self.terminal_signal_seen = True
                        self._emit(
                            "step_goal_probe",
                            "terminal command verify-pass accepted as proof signal",
                            step_id=step_id,
                            expected_signal=self.terminal_expected_signal,
                            execution_surface=self.execution_surface,
                        )
                else:
                    step.finish(StepVerdict.FAIL)
                    self._checkpoint(idx, "ACTIVE")
                    self._emit("step_verify_fail", "no screen change after action", step_id=step_id)
                    if (
                        self.task_profile == "guided_explore"
                        and self.execution_surface == "vm_guest"
                        and ar.success
                        and sp.action in {ActionKind.HOVER, ActionKind.KEYPRESS}
                    ):
                        self._checkpoint(idx, "COMPLETED")
                        self.phase = "completed"
                        self.terminal_state = "completed"
                        self._emit(
                            "session_complete",
                            "guided_explore_safe_probe_complete",
                            max_reached=False,
                            completion_confidence=int(self._completion_confidence()),
                            task_profile=self.task_profile,
                            action=sp.action.value if sp.action else "",
                            recommended_next_actions=self.recommended_next_actions,
                        )
                        break
                    if self.execution_surface == "vm_guest":
                        if (
                            self.task_profile == "guided_explore"
                            and sp.action == ActionKind.CLICK
                            and bool(self._active_visual_candidate)
                        ):
                            center = dict(sp.target_coords or {})
                            retry_plan = StepPlan(
                                step_id=step_id,
                                session_id=self.run_id,
                                action=ActionKind.CLICK,
                                target_key=str(sp.target_key or ""),
                                target_coords={
                                    "x": int(center.get("x") or 0) + 6,
                                    "y": int(center.get("y") or 0) + 4,
                                },
                                rationale="guided_explore bounded retry: micro-offset click after verify no-change.",
                            )
                            self._emit(
                                "step_recover",
                                "guided_visual_micro_retry",
                                step_id=step_id,
                                action=retry_plan.action.value,
                                execution_surface=self.execution_surface,
                            )
                            rr = _act.act(retry_plan, execution_surface=self.execution_surface)
                            self.transport_retry_count += int(rr.transport_retry_count or 0)
                            self.reconnect_attempts += int(rr.reconnect_attempts or 0)
                            self._emit(
                                "step_recover",
                                f"{'ok' if rr.success else 'FAIL'}: {rr.error or ''} ({rr.duration_ms}ms)",
                                step_id=step_id,
                                success=rr.success,
                                error=rr.error,
                                error_class=str(rr.error_class or ""),
                                execution_surface=self.execution_surface,
                            )
                            if rr.success:
                                self.successful_actions += 1
                                time.sleep(0.4)
                                continue
                            self.act_failures += 1
                            kb_fallback = self._guided_keyboard_fallback(pr_after, step_id=step_id)
                            if kb_fallback is None:
                                self._checkpoint(idx, "FAILED")
                                self.blocked_reason = "keyboard_fallback_unavailable"
                                self.phase = "blocked"
                                self.terminal_state = "blocked"
                                self.transport_state = "blocked"
                                self.recovery_stage = "blocked"
                                self._emit(
                                    "session_blocked",
                                    self.blocked_reason,
                                    step_id=step_id,
                                    blocked_reason=self.blocked_reason,
                                    notes=["guided_explore visual click had no effect and no deterministic keyboard fallback was available."],
                                    execution_surface=self.execution_surface,
                                )
                                break
                            self._emit(
                                "step_recover",
                                "guided_keyboard_fallback",
                                step_id=step_id,
                                action=kb_fallback.action.value if kb_fallback.action else "none",
                                value=kb_fallback.value,
                                execution_surface=self.execution_surface,
                            )
                            rb = _act.act(kb_fallback, execution_surface=self.execution_surface)
                            self.transport_retry_count += int(rb.transport_retry_count or 0)
                            self.reconnect_attempts += int(rb.reconnect_attempts or 0)
                            self._emit(
                                "step_recover",
                                f"{'ok' if rb.success else 'FAIL'}: {rb.error or ''} ({rb.duration_ms}ms)",
                                step_id=step_id,
                                success=rb.success,
                                error=rb.error,
                                error_class=str(rb.error_class or ""),
                                execution_surface=self.execution_surface,
                            )
                            if rb.success:
                                self.successful_actions += 1
                                time.sleep(0.4)
                                continue
                            self.act_failures += 1
                            self._checkpoint(idx, "FAILED")
                            self.blocked_reason = "visual_click_no_effect"
                            self.phase = "blocked"
                            self.terminal_state = "blocked"
                            self.transport_state = "blocked"
                            self.recovery_stage = "blocked"
                            self._emit(
                                "session_blocked",
                                self.blocked_reason,
                                step_id=step_id,
                                blocked_reason=self.blocked_reason,
                                notes=["guided_explore exhausted bounded visual click + keyboard fallback policy."],
                                execution_surface=self.execution_surface,
                            )
                            break
                        recovery = recovery_after_failure(
                            step=step,
                            perceive_result=pr_after,
                            failed_plan=sp,
                            error="verify_no_change",
                            strategy_state=self._vm_strategy_state,
                        )
                        if recovery.has_plan:
                            self._emit(
                                "step_recover",
                                recovery.reason,
                                step_id=step_id,
                                action=recovery.plan.action.value if recovery.plan and recovery.plan.action else "none",
                                value=recovery.plan.value if recovery.plan else "",
                                execution_surface=self.execution_surface,
                            )
                            rr = _act.act(recovery.plan, execution_surface=self.execution_surface)
                            self._emit(
                                "step_recover",
                                f"{'ok' if rr.success else 'FAIL'}: {rr.error or ''} ({rr.duration_ms}ms)",
                                step_id=step_id,
                                success=rr.success,
                                error=rr.error,
                                execution_surface=self.execution_surface,
                            )

                time.sleep(0.4)

            else:
                self._checkpoint(self.max_steps - 1, "COMPLETED")
                task_ready = self._task_completion_ready()
                self.phase = "completed" if task_ready else "max_reached"
                self.terminal_state = "completed" if task_ready else "max_reached"
                self._emit(
                    "session_complete",
                    "goal achieved at step budget boundary" if task_ready else f"reached max {self.max_steps} steps",
                    max_reached=not task_ready,
                    completion_confidence=int(self._completion_confidence()),
                    task_profile=self.task_profile,
                )

        except Exception as exc:
            self._checkpoint(-1, "FAILED")
            self.phase = "failed"
            self.terminal_state = "failed"
            self.last_error_class = "runner_exception"
            self._emit("session_failed", str(exc))
        finally:
            self.done = True
            if self.terminal_state == "running":
                self.terminal_state = "done"
                self.phase = "done"
            self._write_session_artifact()
            self._append_run_summary()
            self._q.put(None)


_runners: dict[str, ForgeClawRunner] = {}
_runners_lock = threading.Lock()


def start_goal(
    goal: str,
    max_steps: int = 12,
    save_dir: Optional[str] = None,
    policy: Optional[ClawPolicy] = None,
    execution_surface: str = "vm_guest",
    work_order: Optional[dict[str, Any]] = None,
    manifest_path: Optional[str] = None,
) -> str:
    """Start a new ForgeClaw run, return run_id."""
    import uuid

    run_id = f"fc-{uuid.uuid4().hex[:12]}"
    runner = ForgeClawRunner(
        run_id=run_id,
        goal=goal,
        max_steps=max_steps,
        save_dir=save_dir,
        policy=policy,
        execution_surface=execution_surface,
        work_order=work_order,
        manifest_path=manifest_path,
    )
    with _runners_lock:
        _runners[run_id] = runner
    runner.start()
    return run_id


def get_runner(run_id: str) -> Optional[ForgeClawRunner]:
    with _runners_lock:
        return _runners.get(run_id)


def prune_done(max_keep: int = 20) -> None:
    with _runners_lock:
        done = [k for k, v in _runners.items() if v.done]
        for k in done[:-max_keep]:
            del _runners[k]
