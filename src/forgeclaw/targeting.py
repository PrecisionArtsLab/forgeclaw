"""DOM + visual target ranking and selector-healing helpers."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


def _norm(value: str) -> str:
    return " ".join(str(value or "").strip().lower().split())


@dataclass
class TargetCandidate:
    selector: str = ""
    text: str = ""
    role: str = ""
    bbox: dict[str, int] | None = None
    confidence: float = 0.0
    visibility: float = 1.0
    source: str = ""
    stability: float = 0.0
    selector_exact: bool = False
    prior_success_count: int = 0
    destructive_risk: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def rank_target_candidates(
    candidates: list[TargetCandidate],
    *,
    desired_text: str = "",
    desired_role: str = "",
    preferred_selector: str = "",
) -> list[TargetCandidate]:
    want_text = _norm(desired_text)
    want_role = _norm(desired_role)
    want_selector = str(preferred_selector or "").strip()

    def _score(item: TargetCandidate) -> float:
        score = float(item.confidence) * 0.35
        score += float(item.visibility) * 0.15
        score += float(item.stability) * 0.15
        score += min(float(item.prior_success_count), 5.0) * 0.05
        if want_selector and item.selector == want_selector:
            score += 0.35
        if want_text and want_text == _norm(item.text):
            score += 0.28
        elif want_text and want_text in _norm(item.text):
            score += 0.18
        if want_role and want_role == _norm(item.role):
            score += 0.12
        score -= float(item.destructive_risk) * 0.2
        return round(score, 6)

    return sorted(candidates, key=_score, reverse=True)


def heal_selector(
    failed_selector: str,
    candidates: list[TargetCandidate],
    *,
    desired_text: str = "",
    desired_role: str = "",
) -> dict[str, Any]:
    ranked = rank_target_candidates(
        candidates,
        desired_text=desired_text,
        desired_role=desired_role,
        preferred_selector=failed_selector,
    )
    if not ranked:
        return {
            "ok": False,
            "error_class": "selector_drift",
            "reason": "no_candidates_available",
            "healed_selector": "",
            "candidate": None,
        }
    top = ranked[0]
    if top.selector == failed_selector:
        return {
            "ok": True,
            "error_class": "",
            "reason": "selector_still_matches",
            "healed_selector": top.selector,
            "candidate": top.to_dict(),
        }
    if len(ranked) > 1:
        second = ranked[1]
        top_value = (
            float(top.confidence) * 0.35
            + float(top.visibility) * 0.15
            + float(top.stability) * 0.15
            + min(float(top.prior_success_count), 5.0) * 0.05
        )
        second_value = (
            float(second.confidence) * 0.35
            + float(second.visibility) * 0.15
            + float(second.stability) * 0.15
            + min(float(second.prior_success_count), 5.0) * 0.05
        )
        if abs(top_value - second_value) <= 0.08 and _norm(top.text) != _norm(second.text):
            return {
                "ok": False,
                "error_class": "target_ambiguous",
                "reason": "multiple_similar_candidates",
                "healed_selector": "",
                "candidate": top.to_dict(),
                "alternatives": [item.to_dict() for item in ranked[:3]],
            }
    return {
        "ok": True,
        "error_class": "",
        "reason": "healed_with_fallback_candidate",
        "healed_selector": top.selector,
        "candidate": top.to_dict(),
    }


def merge_dom_and_screen_candidates(
    *,
    dom_elements: list[dict[str, Any]] | None = None,
    screen_elements: list[dict[str, Any]] | None = None,
    memory_candidates: list[dict[str, Any]] | None = None,
) -> list[TargetCandidate]:
    rows: list[TargetCandidate] = []
    for item in dom_elements or []:
        rows.append(
            TargetCandidate(
                selector=str(item.get("selector") or ""),
                text=str(item.get("text") or item.get("label") or ""),
                role=str(item.get("role") or ""),
                bbox=item.get("bbox") if isinstance(item.get("bbox"), dict) else None,
                confidence=float(item.get("confidence") or 0.85),
                visibility=float(item.get("visibility") or 1.0),
                source="dom",
                stability=float(item.get("stability") or 0.7),
                selector_exact=bool(item.get("selector_exact")),
                destructive_risk=float(item.get("destructive_risk") or 0.0),
                metadata=dict(item),
            )
        )
    for item in screen_elements or []:
        rows.append(
            TargetCandidate(
                selector=str(item.get("selector") or ""),
                text=str(item.get("label") or item.get("text") or ""),
                role=str(item.get("role") or item.get("type") or ""),
                bbox=item.get("bbox") if isinstance(item.get("bbox"), dict) else None,
                confidence=float(item.get("confidence") or 0.65),
                visibility=float(item.get("visibility") or 1.0),
                source="screen",
                stability=float(item.get("stability_score") or item.get("stability") or 0.5),
                destructive_risk=float(item.get("destructive_risk_score") or item.get("destructive_risk") or 0.0),
                metadata=dict(item),
            )
        )
    for item in memory_candidates or []:
        rows.append(
            TargetCandidate(
                selector=str(item.get("selector") or ""),
                text=str(item.get("label") or ""),
                role=str(item.get("role") or ""),
                bbox=item.get("bbox") if isinstance(item.get("bbox"), dict) else None,
                confidence=0.6,
                visibility=0.75,
                source="memory",
                stability=0.8,
                prior_success_count=int(item.get("successful_runs") or 0),
                metadata=dict(item),
            )
        )
    return rows
