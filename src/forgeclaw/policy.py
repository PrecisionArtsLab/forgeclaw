"""ForgeClaw safety policy.

FC0 — defines and enforces all non-negotiable constraints:
  - One-writer UI lock
  - Workspace pinning
  - Allowed action primitives (typed allowlist; unknown actions fail-closed)
  - Retry + timeout budgets per step and per session
  - Hard-stop trigger logic

FC0 ext — adds gated-access checks for extended primitives:
  - app_switch:       target must be in session.approved_windows
  - browser_navigate: URL must start with a session.approved_url_origins entry
  - terminal_command: command must match session.terminal_command_allowlist
  - terminal_command: session must have a bound terminal_window
  - select_menu_item: menu_path must be a non-empty list of strings
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional

from .state import ActionKind, ClawSession, SessionStatus, StepPhase


# ---------------------------------------------------------------------------
# Policy configuration
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ClawPolicy:
    """Immutable policy object. One instance per session; never mutated at runtime."""

    # Retry + timeout
    max_retries_per_step: int = 3
    max_retries_session:  int = 15
    step_timeout_ms:      int = 30_000
    act_timeout_ms:       int = 8_000
    wait_max_ms:          int = 5_000

    # Core allowed actions (normal phases)
    allowed_actions: FrozenSet[ActionKind] = field(
        default_factory=lambda: frozenset({
            ActionKind.FOCUS,
            ActionKind.CLICK,
            ActionKind.DOUBLE_CLICK,
            ActionKind.RIGHT_CLICK,
            ActionKind.HOVER,
            ActionKind.SELECT_MENU_ITEM,
            ActionKind.TYPE_SLOW,
            ActionKind.KEYPRESS,
            ActionKind.SELECT,
            ActionKind.SCROLL,
            ActionKind.SCROLL_TO_ELEMENT,
            ActionKind.CLIPBOARD_PASTE,
            ActionKind.FIND_AND_CLICK,
            ActionKind.APP_SWITCH,
            ActionKind.TERMINAL_COMMAND,
            ActionKind.BROWSER_NAVIGATE,
            ActionKind.CDP_EVAL,
            ActionKind.MCP_TOOL,
            ActionKind.WEB_AGENT_TASK,
            ActionKind.WAIT,
        })
    )

    # Recovery-only actions (only valid during StepPhase.RECOVER)
    recovery_only_actions: FrozenSet[ActionKind] = field(
        default_factory=lambda: frozenset({
            ActionKind.DISMISS,
            ActionKind.REFOCUS,
        })
    )

    # Workspace pinning
    require_workspace_pin: bool = True
    strict_window_check:   bool = False

    # Vision surface preference
    # When True, plan.py penalises small/compact vision targets so that the
    # planner prefers larger main-pane elements over sidebar icons and dense
    # chrome.  Only affects vision-guided FIND_AND_CLICK → CLICK resolution;
    # never applied to explicit target_coords or deterministic routes.
    prefer_main_surface:    bool  = True
    compact_target_penalty: float = 0.25   # subtracted from match score for small targets
    compact_target_area_px: int   = 2500   # elements with w*h < this are "compact"
    # Vision preparation defaults for browser/embed workflows. These are
    # declarative policy settings that deterministic Aegis browser helpers can
    # consult before OCR/VLM-driven work.
    maximize_window_for_vision: bool = True
    collapse_aux_panes_for_vision: bool = True
    select_main_workspace_tab_for_vision: bool = True

    @classmethod
    def default(cls) -> "ClawPolicy":
        return cls()

    @classmethod
    def strict(cls) -> "ClawPolicy":
        return cls(
            max_retries_per_step=2,
            max_retries_session=10,
            step_timeout_ms=20_000,
            act_timeout_ms=5_000,
            strict_window_check=True,
            prefer_main_surface=True,
            compact_target_penalty=0.35,  # stricter in strict mode
            compact_target_area_px=3600,
            maximize_window_for_vision=True,
            collapse_aux_panes_for_vision=True,
            select_main_workspace_tab_for_vision=True,
        )

    @classmethod
    def relaxed(cls) -> "ClawPolicy":
        return cls(
            max_retries_per_step=5,
            max_retries_session=30,
            step_timeout_ms=60_000,
            act_timeout_ms=15_000,
            require_workspace_pin=False,
            prefer_main_surface=False,  # relaxed allows sidebar targets
            maximize_window_for_vision=False,
            collapse_aux_panes_for_vision=False,
            select_main_workspace_tab_for_vision=False,
        )

    def all_allowed_actions(self) -> FrozenSet[ActionKind]:
        return self.allowed_actions | self.recovery_only_actions


# ---------------------------------------------------------------------------
# Policy violation
# ---------------------------------------------------------------------------

class PolicyViolation(Exception):
    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"PolicyViolation[{reason}]: {detail}" if detail else f"PolicyViolation[{reason}]")

    def to_dict(self) -> Dict[str, Any]:
        return {"ok": False, "policy_violation": True, "reason": self.reason, "detail": self.detail}


# ---------------------------------------------------------------------------
# Policy checker
# ---------------------------------------------------------------------------

class PolicyChecker:
    """Validates transitions and actions against a ClawPolicy.

    All methods are fail-closed: raise PolicyViolation on any breach.
    """

    def __init__(self, policy: Optional[ClawPolicy] = None) -> None:
        self.policy = policy or ClawPolicy.default()

    # -- Lock checks --------------------------------------------------------

    def assert_lock_free(self, session: ClawSession) -> None:
        if session.lock_holder is not None:
            raise PolicyViolation(
                "lock_conflict",
                f"UI lock held by step {session.lock_holder!r}; cannot acquire a second writer.",
            )

    def assert_lock_held_by(self, session: ClawSession, step_id: str) -> None:
        if session.lock_holder != step_id:
            raise PolicyViolation(
                "lock_not_held",
                f"Step {step_id!r} does not hold the UI lock (holder={session.lock_holder!r}).",
            )

    # -- Workspace pinning --------------------------------------------------

    def assert_workspace_pinned(self, session: ClawSession) -> None:
        if self.policy.require_workspace_pin and not session.owner_window:
            raise PolicyViolation(
                "workspace_not_pinned",
                "Session has no owner_window fingerprint. "
                "Call forgeclaw_session_start with a valid window target before actuation.",
            )

    def assert_workspace_path(self, session: ClawSession, path: str) -> None:
        session_root = Path(session.workspace_root).resolve()
        target = Path(path).resolve()
        try:
            target.relative_to(session_root)
        except ValueError:
            raise PolicyViolation(
                "workspace_escape",
                f"Path {path!r} is outside session workspace root {session.workspace_root!r}.",
            )

    # -- Action primitive checks --------------------------------------------

    def assert_action_allowed(self, action: ActionKind, phase: StepPhase) -> None:
        all_allowed = self.policy.all_allowed_actions()
        if action not in all_allowed:
            raise PolicyViolation(
                "action_not_allowed",
                f"Action {action.value!r} is not in the ForgeClaw allowed primitive set.",
            )
        if action in self.policy.recovery_only_actions and phase != StepPhase.RECOVER:
            raise PolicyViolation(
                "recovery_action_outside_recover_phase",
                f"Action {action.value!r} is only permitted during RECOVER phase "
                f"(current: {phase.value}).",
            )

    def assert_wait_duration(self, duration_ms: int) -> None:
        if duration_ms > self.policy.wait_max_ms:
            raise PolicyViolation(
                "wait_too_long",
                f"Requested wait of {duration_ms} ms exceeds policy maximum "
                f"of {self.policy.wait_max_ms} ms.",
            )

    # -- Retry budget checks ------------------------------------------------

    def assert_step_retries(self, retry_count: int, step_id: str) -> None:
        if retry_count >= self.policy.max_retries_per_step:
            raise PolicyViolation(
                "step_retry_budget_exhausted",
                f"Step {step_id!r} has reached {retry_count} retries "
                f"(limit: {self.policy.max_retries_per_step}). Hard stop.",
            )

    def assert_session_retries(self, session: ClawSession) -> None:
        if session.total_retries >= self.policy.max_retries_session:
            raise PolicyViolation(
                "session_retry_budget_exhausted",
                f"Session {session.session_id!r} has accumulated {session.total_retries} "
                f"retries (limit: {self.policy.max_retries_session}). Hard stop.",
            )

    # -- Session state checks -----------------------------------------------

    def assert_session_active(self, session: ClawSession) -> None:
        if session.status not in (SessionStatus.ACTIVE, SessionStatus.SUSPENDED):
            raise PolicyViolation(
                "session_not_active",
                f"Session {session.session_id!r} is in status {session.status.value!r}; "
                "cannot execute actions.",
            )

    # -- Extended action gates (FC0 ext) ------------------------------------

    def assert_approved_window(self, session: ClawSession, window_id: str) -> None:
        """app_switch: target must be in the session's approved window list."""
        approved = session.all_approved_windows()
        if not approved:
            raise PolicyViolation(
                "no_approved_windows",
                "Session has no approved windows. Register additional windows at session_start.",
            )
        if window_id not in approved:
            raise PolicyViolation(
                "window_not_approved",
                f"Window {window_id!r} is not in the approved windows list for this session "
                f"({approved}).",
            )

    def assert_approved_url(self, session: ClawSession, url: str) -> None:
        """browser_navigate: URL must start with an approved origin."""
        if not session.approved_url_origins:
            raise PolicyViolation(
                "no_approved_url_origins",
                "Session has no approved_url_origins. Register URL origins at session_start.",
            )
        if not any(url.startswith(origin) for origin in session.approved_url_origins):
            raise PolicyViolation(
                "url_not_approved",
                f"URL {url!r} does not start with any approved origin: "
                f"{session.approved_url_origins}.",
            )

    def assert_approved_command(self, session: ClawSession, command: str) -> None:
        """terminal_command: command must match the session's allowlist.

        Matching rules:
          - Exact match:  "git status" matches "git status"
          - Prefix match: "git "       matches "git commit -m 'msg'"
        """
        if not session.terminal_command_allowlist:
            raise PolicyViolation(
                "no_terminal_command_allowlist",
                "Session has no terminal_command_allowlist. "
                "Register allowed commands at session_start.",
            )
        approved = any(
            command == allowed or command.startswith(allowed if allowed.endswith(" ") else allowed + " ")
            for allowed in session.terminal_command_allowlist
        )
        if not approved:
            raise PolicyViolation(
                "command_not_allowed",
                f"Command {command!r} does not match any entry in "
                f"terminal_command_allowlist: {session.terminal_command_allowlist}.",
            )

    def assert_terminal_bound(self, session: ClawSession) -> None:
        """terminal_command: session must have a bound terminal window."""
        if not session.terminal_window:
            raise PolicyViolation(
                "terminal_not_bound",
                "Session has no terminal_window fingerprint. "
                "Bind a terminal window at session_start.",
            )

    def assert_menu_path_valid(self, menu_path: Any) -> None:
        """select_menu_item: path must be a non-empty list of non-empty strings."""
        if (
            not menu_path
            or not isinstance(menu_path, (list, tuple))
            or not all(isinstance(s, str) and s.strip() for s in menu_path)
        ):
            raise PolicyViolation(
                "invalid_menu_path",
                "menu_path must be a non-empty list of non-empty strings, "
                "e.g. ['File', 'Save As'].",
            )

    def assert_paste_content_declared(self, paste_content: Any) -> None:
        """clipboard_paste: content must be declared in the step plan (no silent reads)."""
        if paste_content is None:
            raise PolicyViolation(
                "clipboard_paste_content_missing",
                "clipboard_paste requires paste_content to be declared in the StepPlan. "
                "ForgeClaw never reads from the clipboard; only pre-approved content may be pasted.",
            )

    def assert_web_task_declared(self, web_task: Any, url: Optional[str] = None) -> None:
        """web_agent_task: task text or URL must be declared in the step plan."""
        if not str(web_task or "").strip() and not str(url or "").strip():
            raise PolicyViolation(
                "web_agent_task_missing",
                "web_agent_task requires web_task text or a URL in the StepPlan.",
            )

    # -- Compound pre-actuation check ---------------------------------------

    def assert_may_act(
        self,
        session: ClawSession,
        step_id: str,
        action: ActionKind,
        phase: StepPhase,
        *,
        wait_duration_ms: Optional[int] = None,
        target_window: Optional[str] = None,
        url: Optional[str] = None,
        command: Optional[str] = None,
        menu_path: Optional[List[str]] = None,
        paste_content: Optional[str] = None,
        web_task: Optional[str] = None,
    ) -> None:
        """Single call that runs all pre-actuation policy checks in order."""
        self.assert_session_active(session)
        self.assert_workspace_pinned(session)
        self.assert_lock_held_by(session, step_id)
        self.assert_action_allowed(action, phase)
        self.assert_step_retries(
            next((s.retry_count for s in session.steps if s.step_id == step_id), 0),
            step_id,
        )
        self.assert_session_retries(session)

        # Action-specific gates
        if action == ActionKind.WAIT and wait_duration_ms is not None:
            self.assert_wait_duration(wait_duration_ms)
        if action == ActionKind.APP_SWITCH:
            self.assert_approved_window(session, target_window or "")
        if action == ActionKind.BROWSER_NAVIGATE:
            self.assert_approved_url(session, url or "")
        if action == ActionKind.CDP_EVAL and url:
            self.assert_approved_url(session, url)
        if action == ActionKind.TERMINAL_COMMAND:
            self.assert_terminal_bound(session)
            self.assert_approved_command(session, command or "")
        if action == ActionKind.SELECT_MENU_ITEM:
            self.assert_menu_path_valid(menu_path)
        if action == ActionKind.CLIPBOARD_PASTE:
            self.assert_paste_content_declared(paste_content)
        if action == ActionKind.WEB_AGENT_TASK:
            self.assert_web_task_declared(web_task, url=url)
            if url:
                self.assert_approved_url(session, url)
