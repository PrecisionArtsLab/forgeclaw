"""Policy fuzz + gate-reason coverage.

The policy engine is ForgeClaw's safety-critical core: every actuation goes
through it and it must fail closed. These tests exhaustively sweep
action x phase and prove:

  - every action is classified deterministically (allowed / recovery-gated / blocked)
  - no combination raises anything other than PolicyViolation
  - each extended gate reason is reachable and blocks by default (fail-closed)
  - the native-surface gate blocks unless explicitly approved
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from forgeclaw.policy import ClawPolicy, PolicyChecker, PolicyViolation
from forgeclaw.state import ActionKind, ClawSession, SessionStatus, StepPhase


def _session(**overrides):
    base = dict(
        session_id="fuzz",
        created_utc="2026-01-01T00:00:00Z",
        status=SessionStatus.ACTIVE,
        workspace_root=str(ROOT),
        owner_window="Owner",
    )
    base.update(overrides)
    return ClawSession(**base)


# --------------------------------------------------------------------------
# Property: action x phase is always deterministic and fail-closed
# --------------------------------------------------------------------------

def test_action_phase_sweep_is_fail_closed():
    checker = PolicyChecker(ClawPolicy.default())
    allowed = checker.policy.allowed_actions
    recovery = checker.policy.recovery_only_actions

    for action in ActionKind:
        for phase in StepPhase:
            try:
                checker.assert_action_allowed(action, phase)
                raised = None
            except PolicyViolation as exc:
                raised = exc.reason
            except Exception as exc:  # nothing but PolicyViolation may escape
                pytest.fail(f"{action}/{phase} raised non-policy error: {type(exc).__name__}: {exc}")

            if action in recovery:
                # recovery-only actions pass ONLY in RECOVER, else blocked with the right reason
                if phase == StepPhase.RECOVER:
                    assert raised is None
                else:
                    assert raised == "recovery_action_outside_recover_phase"
            elif action in allowed:
                assert raised is None, f"{action}/{phase} unexpectedly blocked: {raised}"
            else:
                # anything outside both sets (e.g. CDP_EVAL) must be blocked in every phase
                assert raised == "action_not_allowed", f"{action}/{phase} should be blocked, got {raised}"


def test_cdp_eval_is_not_in_default_allowlist():
    checker = PolicyChecker(ClawPolicy.default())
    with pytest.raises(PolicyViolation) as ei:
        checker.assert_action_allowed(ActionKind.CDP_EVAL, StepPhase.ACT)
    assert ei.value.reason == "action_not_allowed"


# --------------------------------------------------------------------------
# Fail-closed by default: a fresh session grants no extended capability
# --------------------------------------------------------------------------

def test_navigate_blocked_without_approved_origin():
    checker = PolicyChecker()
    with pytest.raises(PolicyViolation) as ei:
        checker.assert_approved_url(_session(), "https://example.com/")
    assert ei.value.reason == "no_approved_url_origins"


def test_navigate_blocked_when_origin_not_matched():
    checker = PolicyChecker()
    s = _session(approved_url_origins=["http://localhost:8080"])
    with pytest.raises(PolicyViolation) as ei:
        checker.assert_approved_url(s, "https://evil.example.com/")
    assert ei.value.reason == "url_not_approved"


def test_navigate_allowed_for_approved_origin():
    checker = PolicyChecker()
    s = _session(approved_url_origins=["http://localhost:8080"])
    checker.assert_approved_url(s, "http://localhost:8080/page")  # no raise


def test_terminal_command_blocked_without_allowlist():
    checker = PolicyChecker()
    with pytest.raises(PolicyViolation) as ei:
        checker.assert_approved_command(_session(), "rm -rf /")
    assert ei.value.reason == "no_terminal_command_allowlist"


def test_terminal_command_prefix_match_and_block():
    checker = PolicyChecker()
    s = _session(terminal_command_allowlist=["git "])
    checker.assert_approved_command(s, "git status")  # prefix ok
    with pytest.raises(PolicyViolation) as ei:
        checker.assert_approved_command(s, "gitx nope")
    assert ei.value.reason == "command_not_allowed"


def test_terminal_not_bound_blocks():
    checker = PolicyChecker()
    with pytest.raises(PolicyViolation) as ei:
        checker.assert_terminal_bound(_session(terminal_window=None))
    assert ei.value.reason == "terminal_not_bound"


def test_app_switch_blocked_for_unapproved_window():
    checker = PolicyChecker()
    s = _session(owner_window="Owner", approved_windows=["Owner"])
    with pytest.raises(PolicyViolation) as ei:
        checker.assert_approved_window(s, "Some Other Window")
    assert ei.value.reason == "window_not_approved"


def test_invalid_menu_path_blocks():
    checker = PolicyChecker()
    for bad in (None, [], ["File", ""], "File>Save"):
        with pytest.raises(PolicyViolation) as ei:
            checker.assert_menu_path_valid(bad)
        assert ei.value.reason == "invalid_menu_path"


def test_clipboard_paste_requires_declared_content():
    checker = PolicyChecker()
    with pytest.raises(PolicyViolation) as ei:
        checker.assert_paste_content_declared(None)
    assert ei.value.reason == "clipboard_paste_content_missing"


def test_web_agent_task_requires_task_or_url():
    checker = PolicyChecker()
    with pytest.raises(PolicyViolation) as ei:
        checker.assert_web_task_declared("", url="")
    assert ei.value.reason == "web_agent_task_missing"
    checker.assert_web_task_declared("open the invoice page")  # no raise


def test_workspace_pin_required_by_default():
    checker = PolicyChecker()
    with pytest.raises(PolicyViolation) as ei:
        checker.assert_workspace_pinned(_session(owner_window=None))
    assert ei.value.reason == "workspace_not_pinned"


def test_inactive_session_cannot_act():
    checker = PolicyChecker()
    with pytest.raises(PolicyViolation) as ei:
        checker.assert_session_active(_session(status=SessionStatus.FAILED))
    assert ei.value.reason == "session_not_active"


# --------------------------------------------------------------------------
# assert_may_act is the compound gate: it must fail closed end-to-end
# --------------------------------------------------------------------------

def test_may_act_fails_closed_on_navigate_without_lock_or_origin():
    checker = PolicyChecker()
    s = _session()  # active, pinned, but no lock held and no approved origins
    s.acquire_lock("step-1")
    with pytest.raises(PolicyViolation):
        checker.assert_may_act(
            s, "step-1", ActionKind.BROWSER_NAVIGATE, StepPhase.ACT,
            url="https://example.com/",
        )


# --------------------------------------------------------------------------
# Surface dimension: the native-action guard is fail-closed on sensitive intent
# --------------------------------------------------------------------------

def test_native_guard_blocks_credential_intent(monkeypatch):
    from forgeclaw import act as fc_act
    from forgeclaw.contracts import StepPlan
    monkeypatch.delenv("FORGECLAW_NATIVE_REVIEW_APPROVED", raising=False)
    plan = StepPlan(step_id="s", session_id="x", action=ActionKind.TYPE_SLOW, value="my account password")
    reason, _ = fc_act._native_action_guard(plan)
    assert reason == "credential_prompt_detected"


def test_native_guard_blocks_risky_action_until_reviewed(monkeypatch):
    from forgeclaw import act as fc_act
    from forgeclaw.contracts import StepPlan
    monkeypatch.delenv("FORGECLAW_NATIVE_REVIEW_APPROVED", raising=False)
    plan = StepPlan(step_id="s", session_id="x", action=ActionKind.CLICK, value="delete the record")
    reason, _ = fc_act._native_action_guard(plan)
    assert reason == "risky_action_requires_review"
    # explicit operator review lifts only the risky-action gate
    monkeypatch.setenv("FORGECLAW_NATIVE_REVIEW_APPROVED", "1")
    reason2, _ = fc_act._native_action_guard(plan)
    assert reason2 == ""
