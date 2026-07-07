"""ForgeClaw stuck detection helpers.

These checks are intentionally deterministic. They classify repeated or stale
state in the session record so runners can recover or fail with a useful class.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict

from .state import ClawSession, StepVerdict


def _parse_ts(value: str | None) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return None


def detect_stuck(session: ClawSession, *, max_lock_age_s: int = 300) -> Dict[str, Any]:
    classes: list[str] = []
    reasons: list[str] = []
    steps = list(session.steps or [])

    if session.lock_holder and session.lock_acquired_utc:
        acquired = _parse_ts(session.lock_acquired_utc)
        if acquired:
            age_s = (datetime.now(timezone.utc) - acquired).total_seconds()
            if age_s > max_lock_age_s:
                classes.append("stale_ui_lock")
                reasons.append(f"UI lock held by {session.lock_holder} for {int(age_s)}s.")

    if len(steps) >= 3:
        recent = steps[-3:]
        signatures = [
            (
                step.proposed_action.value if step.proposed_action else "",
                str(step.proposed_target or ""),
                str(step.proposed_value or ""),
            )
            for step in recent
        ]
        if signatures[0] and signatures.count(signatures[0]) == len(signatures):
            classes.append("repeated_same_action")
            reasons.append("Last three steps proposed the same action, target, and value.")

    failed_verifies = [step for step in steps[-3:] if step.verdict == StepVerdict.FAIL and step.evidence.verify_path]
    if len(failed_verifies) >= 2:
        recent_failed = failed_verifies[-2:]
        if all(not step.evidence.act_path for step in recent_failed):
            classes.append("repeated_failed_verification_no_new_act")
            reasons.append("Verification failed repeatedly without new act evidence.")
        else:
            classes.append("repeated_failed_verification")
            reasons.append("Verification failed repeatedly in recent steps.")

    if steps:
        last = steps[-1]
        evidence = last.evidence
        if not any(
            [
                evidence.perceive_path,
                evidence.act_path,
                evidence.verify_path,
                evidence.recover_path,
                evidence.screenshot_before,
                evidence.screenshot_after,
            ]
        ):
            classes.append("no_new_evidence")
            reasons.append("Latest step has no evidence artifacts.")

    return {
        "stuck": bool(classes),
        "classes": classes,
        "reason": " ".join(reasons),
        "recommended_recovery": _recommended_recovery(classes),
    }


def _recommended_recovery(classes: list[str]) -> str:
    if "stale_ui_lock" in classes:
        return "abort_or_release_lock_then_reopen_surface"
    if "repeated_same_action" in classes:
        return "change_strategy_broaden_perception_or_use_structured_route"
    if "repeated_failed_verification_no_new_act" in classes:
        return "perform_new_action_before_reverify_or_fail_honestly"
    if "repeated_failed_verification" in classes:
        return "inspect_evidence_and_replan"
    if "no_new_evidence" in classes:
        return "capture_perception_or_write_failure_evidence"
    return ""

