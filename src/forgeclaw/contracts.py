"""ForgeClaw step contracts and event schema.

FC0 — defines the structured data payloads that flow between phases.
FC0 ext — enriches perception with adapter typing, regional scans, UIA/DOM raw data,
          window metadata; enriches StepPlan with extended-action fields; adds StateDiff.

Phase data schemas:
  PerceiveResult   — what the world looks like right now (FC1 populates)
  StepPlan         — the single bounded action proposed (FC2 populates)
  ActRecord        — what was executed and its raw outcome (FC3 populates)
  VerifyResult     — pass/fail judgment against the expected state (FC4 populates)
  RecoverRecord    — what recovery action was taken (FC4 populates)
  StateDiff        — structural diff between two state_keys snapshots
  ClawEvent        — JSONL timeline event (all phases emit)
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from .state import ActionKind, StepVerdict


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Perception adapter enum
# ---------------------------------------------------------------------------

class PerceptionAdapter(Enum):
    """Source adapter used to produce a PerceiveResult."""
    NONE         = "none"
    OCR          = "ocr"           # Full-screen Tesseract OCR (legacy fallback)
    REGIONAL_OCR = "regional_ocr"  # Bounded-region Tesseract OCR
    VLM          = "vlm"           # Primary vision-language pipeline
    UIA          = "uia"           # Windows UI Automation (pywinauto)
    DOM          = "dom"           # Playwright / CDP DOM snapshot
    COMBINED     = "combined"      # OCR + semantic fusion pipeline
    QWEN_VL      = "qwen_vl"       # Explicit vision-language pipeline
    PADDLE_MINICPM = "paddle_minicpm"  # Explicit OCR + semantic pipeline


# ---------------------------------------------------------------------------
# FC1 — Perception contract
# ---------------------------------------------------------------------------

@dataclass
class UIElement:
    """A detected UI element from any perception adapter.

    Common fields are always populated.  Adapter-specific fields are optional
    and populated only when the relevant adapter was used:
      - UIA fields:  automation_id, control_type, handle, is_keyboard_focusable, value
      - DOM fields:  tag, html_id, css_classes, aria_role, href
    """
    key:     str   # stable identifier used by planner + actuation
    kind:    str   # "button" | "text_field" | "label" | "menu" | "list_item" | …
    label:   str   # visible text or aria-label
    bounds:  Optional[Dict[str, int]] = None  # {"x", "y", "w", "h"} in screen pixels
    enabled: bool  = True
    focused: bool  = False

    # UIA-specific (populated when adapter == UIA)
    automation_id:        str           = ""
    control_type:         str           = ""     # e.g. "Button", "Edit", "ListItem"
    handle:               Optional[int] = None   # Win32 HWND
    is_keyboard_focusable: bool         = False
    value:                Optional[str] = None   # current field value

    # DOM-specific (populated when adapter == DOM)
    tag:        str        = ""
    html_id:    str        = ""
    css_classes: List[str] = field(default_factory=list)
    aria_role:  str        = ""
    href:       Optional[str] = None

    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PerceiveResult:
    """Normalized UI state snapshot produced by forgeclaw_perceive.

    All state_keys values are deterministic strings so the planner and
    verifier can diff two snapshots without model re-inference.
    """
    step_id:      str
    session_id:   str
    captured_utc: str = field(default_factory=_iso_now)

    # Active window context
    active_window_title:  str                    = ""
    active_window_pid:    Optional[int]          = None
    active_window_bounds: Optional[Dict[str, int]] = None  # {x, y, w, h}
    active_window_class:  str                    = ""      # Windows class name

    # Detected elements (populated by FC1 adapters)
    elements: List[UIElement] = field(default_factory=list)

    # Raw text layer (full OCR output)
    ocr_text: str = ""

    # Structured state keys — deterministic dict for diffing and verify predicates
    # e.g. {"dialog_open": "false", "active_tab": "Editor", "error_banner": ""}
    state_keys: Dict[str, str] = field(default_factory=dict)

    # Perception source
    adapter_used: PerceptionAdapter = PerceptionAdapter.NONE
    confidence:   float             = 0.0

    # Regional scan spec (set when adapter == REGIONAL_OCR)
    region: Optional[Dict[str, int]] = None  # {x, y, w, h}

    # Screenshot
    screenshot_path: Optional[str] = None

    # Raw structured adapter data (populated by FC1; opaque to FC0)
    uia_tree_json:     Optional[str] = None  # pywinauto element tree as JSON
    dom_snapshot_json: Optional[str] = None  # Playwright DOM snapshot as JSON

    def element_by_key(self, key: str) -> Optional[UIElement]:
        """Look up a UIElement by its key."""
        return next((e for e in self.elements if e.key == key), None)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["elements"]     = [asdict(e) for e in self.elements]
        d["adapter_used"] = self.adapter_used.value
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PerceiveResult":
        data = dict(data)
        data["elements"] = [UIElement(**e) for e in data.get("elements", [])]
        raw = data.get("adapter_used", "none")
        if isinstance(raw, str):
            try:
                data["adapter_used"] = PerceptionAdapter(raw)
            except ValueError:
                data["adapter_used"] = PerceptionAdapter.NONE
        # Graceful defaults for fields added in FC0 ext
        data.setdefault("active_window_bounds", None)
        data.setdefault("active_window_class", "")
        data.setdefault("region", None)
        data.setdefault("uia_tree_json", None)
        data.setdefault("dom_snapshot_json", None)
        return cls(**data)

    def save(self, path) -> None:
        from pathlib import Path
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# FC2 — Step plan contract
# ---------------------------------------------------------------------------

@dataclass
class StepPlan:
    """Single bounded action proposed by forgeclaw_step_plan.

    Exactly one action per plan.  Extended fields support the new primitives
    added in FC0 ext:  select_menu_item, browser_navigate, terminal_command,
    clipboard_paste, app_switch, find_and_click.
    """
    step_id:    str
    session_id: str
    planned_utc: str = field(default_factory=_iso_now)

    # Core action fields
    action:         Optional[ActionKind]     = None
    target_key:     Optional[str]            = None   # UIElement.key
    target_coords:  Optional[Dict[str, int]] = None   # fallback {x, y}
    value:          Optional[str]            = None   # text for type_slow / key for keypress

    # Verification contract
    expected_state:   Dict[str, str] = field(default_factory=dict)
    verify_predicate: Optional[str]  = None

    # Rationale and context
    rationale:  str       = ""
    kb_context: List[str] = field(default_factory=list)

    # ── Extended-action fields (FC0 ext) ─────────────────────────────────

    # select_menu_item: ordered path from root, e.g. ["File", "Save As…"]
    menu_path: Optional[List[str]] = None

    # browser_navigate: the URL to navigate to (must match approved origin)
    url: Optional[str] = None

    # terminal_command: the exact command string to type in the bound terminal
    command: Optional[str] = None

    # clipboard_paste: the exact string to paste; policy requires this to be
    # declared here — ForgeClaw never reads what's already on the clipboard
    paste_content: Optional[str] = None

    # app_switch: window fingerprint to switch to (must be in approved_windows)
    target_window: Optional[str] = None

    # find_and_click: optional region to restrict OCR label search
    scan_region: Optional[Dict[str, int]] = None  # {x, y, w, h}

    # mcp_tool: registered Aegis MCP tool name and JSON-compatible payload.
    # target_key/value remain accepted as compact fallbacks for older callers.
    mcp_tool: Optional[str] = None
    mcp_payload: Optional[Dict[str, Any]] = None

    # web_agent_task: governed browser workflow executed under ForgeClaw.
    web_task: Optional[str] = None
    success_criteria: Optional[str] = None
    structured_success_criteria: Optional[Dict[str, Any]] = None
    allowed_hosts: Optional[List[str]] = None
    requires_login: bool = False
    artifact_policy: Optional[Dict[str, Any]] = None
    browser_session_id: Optional[str] = None
    resume_session: bool = False
    persist_session: bool = False
    workflow_id: Optional[str] = None
    workflow_definition: Optional[Dict[str, Any]] = None
    checkpoint_policy: Optional[Dict[str, Any]] = None
    artifact_inputs: Optional[List[Dict[str, Any]]] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["action"] = self.action.value if self.action else None
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "StepPlan":
        data = dict(data)
        a = data.get("action")
        data["action"] = ActionKind(a) if a else None
        # Graceful defaults for extended fields
        for key in (
            "menu_path", "url", "command", "paste_content", "target_window",
            "scan_region", "mcp_tool", "mcp_payload", "web_task",
            "success_criteria", "structured_success_criteria", "allowed_hosts",
            "artifact_policy", "browser_session_id", "workflow_id",
            "workflow_definition", "checkpoint_policy", "artifact_inputs",
        ):
            data.setdefault(key, None)
        data.setdefault("requires_login", False)
        data.setdefault("resume_session", False)
        data.setdefault("persist_session", False)
        return cls(**data)

    def save(self, path) -> None:
        from pathlib import Path
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# FC3 — Actuation record
# ---------------------------------------------------------------------------

@dataclass
class ActRecord:
    """What was executed by forgeclaw_step_act and its immediate outcome."""
    step_id:      str
    session_id:   str
    executed_utc: str = field(default_factory=_iso_now)

    action:         Optional[ActionKind]     = None
    target_key:     Optional[str]            = None
    target_coords:  Optional[Dict[str, int]] = None
    value:          Optional[str]            = None

    success:     bool          = False
    error:       Optional[str] = None
    error_class: str           = ""
    duration_ms: int           = 0
    transport_retry_count: int = 0
    reconnect_attempts: int    = 0
    reconnect_ok: bool         = False
    raw_result: Dict[str, Any] = field(default_factory=dict)

    # Actual cursor position read back via GetCursorPos after the action.
    # Populated for all cursor-moving actions (click, move, hover, scroll, etc.).
    # Differs from target_coords when the OS or another process moved the cursor.
    actual_cursor_pos: Optional[Dict[str, int]] = None

    screenshot_before: Optional[str] = None
    screenshot_after:  Optional[str] = None
    action_proof: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["action"] = self.action.value if self.action else None
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ActRecord":
        data = dict(data)
        a = data.get("action")
        data["action"] = ActionKind(a) if a else None
        return cls(**data)

    def save(self, path) -> None:
        from pathlib import Path
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# FC4 — Verification result
# ---------------------------------------------------------------------------

@dataclass
class VerifyResult:
    """Pass/fail judgment produced by forgeclaw_step_verify."""
    step_id:      str
    session_id:   str
    verified_utc: str = field(default_factory=_iso_now)

    verdict: StepVerdict = StepVerdict.SKIPPED

    observed_state: Dict[str, str] = field(default_factory=dict)
    expected_state: Dict[str, str] = field(default_factory=dict)
    predicate_used: Optional[str]  = None
    predicate_met:  bool           = False

    state_diff: Dict[str, Any] = field(default_factory=dict)

    screenshot_path: Optional[str] = None
    notes:           str           = ""

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["verdict"] = self.verdict.value
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "VerifyResult":
        data = dict(data)
        data["verdict"] = StepVerdict(data.get("verdict", StepVerdict.SKIPPED.value))
        return cls(**data)

    def save(self, path) -> None:
        from pathlib import Path
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# FC4 — Recovery record
# ---------------------------------------------------------------------------

@dataclass
class RecoverRecord:
    """What was attempted by forgeclaw_step_recover."""
    step_id:       str
    session_id:    str
    recovered_utc: str = field(default_factory=_iso_now)

    action:        Optional[ActionKind] = None
    reason:        str                  = ""
    success:       bool                 = False
    error:         Optional[str]        = None
    retry_number:  int                  = 0

    screenshot_before: Optional[str] = None
    screenshot_after:  Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["action"] = self.action.value if self.action else None
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RecoverRecord":
        data = dict(data)
        a = data.get("action")
        data["action"] = ActionKind(a) if a else None
        return cls(**data)

    def save(self, path) -> None:
        from pathlib import Path
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# State diff (FC0 ext)
# ---------------------------------------------------------------------------

@dataclass
class StateDiff:
    """Structural diff between two state_keys snapshots.

    Produced by the verifier when comparing before/after PerceiveResult.state_keys.
    Stored in VerifyResult.state_diff and on the timeline.
    """
    added:     Dict[str, str]             # present in after, absent in before
    removed:   Dict[str, str]             # present in before, absent in after
    changed:   Dict[str, Tuple[str, str]] # key: (before_value, after_value)
    unchanged: Dict[str, str]

    @property
    def has_changes(self) -> bool:
        return bool(self.added or self.removed or self.changed)

    @property
    def summary(self) -> str:
        parts = []
        if self.added:
            parts.append(f"+{len(self.added)} key(s)")
        if self.removed:
            parts.append(f"-{len(self.removed)} key(s)")
        if self.changed:
            parts.append(f"~{len(self.changed)} key(s)")
        return ", ".join(parts) if parts else "no changes"

    @classmethod
    def compute(cls, before: Dict[str, str], after: Dict[str, str]) -> "StateDiff":
        added     = {k: v for k, v in after.items()   if k not in before}
        removed   = {k: v for k, v in before.items()  if k not in after}
        changed   = {
            k: (before[k], after[k])
            for k in before
            if k in after and before[k] != after[k]
        }
        unchanged = {k: v for k, v in before.items() if k in after and before[k] == after[k]}
        return cls(added=added, removed=removed, changed=changed, unchanged=unchanged)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "added":     self.added,
            "removed":   self.removed,
            "changed":   {k: list(v) for k, v in self.changed.items()},
            "unchanged": self.unchanged,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "StateDiff":
        changed = {k: tuple(v) for k, v in data.get("changed", {}).items()}
        return cls(
            added     = data.get("added", {}),
            removed   = data.get("removed", {}),
            changed   = changed,  # type: ignore[arg-type]
            unchanged = data.get("unchanged", {}),
        )


# ---------------------------------------------------------------------------
# Per-step trace (observability)
# ---------------------------------------------------------------------------

@dataclass
class StepTrace:
    """One compact, human-readable record of a single step's journey.

    The point of this record is diagnosis: for any step (especially a failing
    nightly run) it answers "how far did this step get, what did it try, and
    why did it stop" without having to reconstruct that from the raw timeline.
    """
    step_index:    int
    step_id:       str
    phase_reached: str = ""          # StepPhase value the step ended in
    verdict:       str = ""          # StepVerdict value
    action:        str = ""          # planned ActionKind value ("" if none)
    target:        str = ""          # target_key / value / url the action aimed at
    plan_source:   str = ""          # which planner produced the plan
    act_ok:        Optional[bool] = None
    act_error_class: str = ""        # ActRecord.error_class
    failure_class: str = ""          # concrete failure class if the step failed
    note:          str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Event schema (timeline JSONL)
# ---------------------------------------------------------------------------

FC_EVENT_KINDS = frozenset({
    "session_start", "session_suspend", "session_resume",
    "session_complete", "session_abort", "session_failed",
    "lock_acquired", "lock_released",
    "step_start", "step_perceive", "step_plan",
    "step_act", "step_verify_pass", "step_verify_fail",
    "step_recover", "step_done", "step_failed",
    "policy_violation", "retry_increment", "hard_stop",
    # FC0 ext additions
    "app_switch", "browser_navigate", "terminal_command",
    "state_diff",
})


@dataclass
class ClawEvent:
    """One JSONL timeline entry."""
    ts:         str             = field(default_factory=_iso_now)
    kind:       str             = ""
    session_id: Optional[str]  = None
    step_id:    Optional[str]  = None
    detail:     Optional[str]  = None
    data:       Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def to_jsonl(self) -> str:
        return json.dumps(self.to_dict(), separators=(",", ":"))

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ClawEvent":
        return cls(**data)

    def append_to(self, path) -> None:
        from pathlib import Path
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(self.to_jsonl() + "\n")
