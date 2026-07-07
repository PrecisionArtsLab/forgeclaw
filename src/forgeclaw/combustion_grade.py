from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CombustionGrade:
    score: int
    breakdown: dict[str, int]


def compute_combustion_grade(summary: dict[str, Any]) -> CombustionGrade:
    """Fixed rubric used for ForgeClaw VM reliability grade comparisons."""
    terminal_state = str(summary.get("terminal_state") or "").strip().lower()
    blocked_reason = str(summary.get("blocked_reason") or "").strip()
    last_error_class = str(summary.get("last_error_class") or "").strip()
    successful_actions = int(summary.get("successful_actions") or 0)
    act_failures = int(summary.get("act_failures") or 0)
    transport_retry_count = int(summary.get("transport_retry_count") or 0)
    reconnect_attempts = int(summary.get("reconnect_attempts") or 0)
    reconnect_failures = int(summary.get("reconnect_failures") or 0)

    # 25: terminal-state clarity
    terminal_score = 25 if terminal_state in {"completed", "done", "max_reached", "blocked", "failed"} else 0

    # 25: transport stability (penalize retries and reconnect failures)
    transport_penalty = min(25, (transport_retry_count * 2) + (reconnect_failures * 8) + max(0, reconnect_attempts - 1))
    transport_score = max(0, 25 - transport_penalty)

    # 25: action effectiveness
    total_acts = max(0, successful_actions + act_failures)
    action_score = 0
    if total_acts > 0:
        action_score = int(round(25.0 * (float(successful_actions) / float(total_acts))))

    # 15: blocked/failure explainability
    explainability_score = 15
    if terminal_state == "blocked":
        explainability_score = 15 if blocked_reason else 0
    elif terminal_state == "failed":
        explainability_score = 15 if last_error_class else 0

    # 10: useful progress evidence
    progress_score = 10 if successful_actions > 0 else 0

    total = int(terminal_score + transport_score + action_score + explainability_score + progress_score)
    return CombustionGrade(
        score=max(0, min(100, total)),
        breakdown={
            "terminal_state": int(terminal_score),
            "transport_stability": int(transport_score),
            "action_effectiveness": int(action_score),
            "explainability": int(explainability_score),
            "progress_evidence": int(progress_score),
        },
    )

