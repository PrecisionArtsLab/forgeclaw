"""Screen parsing helpers for ForgeClaw visual runs.

This is an internal OmniParser-style normalization layer. It does not depend on
OmniParser weights; it enriches existing Qwen/OCR/UI elements so planner and
reports can reason over stable clickable and destructive-risk scores.
"""
from __future__ import annotations

import re
from typing import Any

from .contracts import PerceiveResult
from .vision.schema import ActionTarget, ScreenAnalysis, VisionElement

_CLICKABLE_TYPES = {"button", "input", "tab", "link", "menu", "menu_item", "checkbox", "text_field"}
_DESTRUCTIVE_LABELS = {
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


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except Exception:
        return float(default)


def _norm_label(label: str) -> str:
    return re.sub(r"\s+", " ", str(label or "").strip().lower())


def clickable_score(kind: str, confidence: float, label: str = "") -> float:
    base = 0.25
    if str(kind or "").strip().lower() in _CLICKABLE_TYPES:
        base = 0.72
    if label:
        base += 0.08
    return max(0.0, min(1.0, (base * 0.55) + (_safe_float(confidence) * 0.45)))


def destructive_risk_score(label: str, kind: str = "") -> float:
    normalized = _norm_label(label)
    if not normalized:
        return 0.0
    if normalized in _DESTRUCTIVE_LABELS:
        return 1.0
    if any(token in normalized for token in ("delete", "remove", "discard", "shutdown", "sign out", "log out")):
        return 0.86
    if normalized == "close" or (normalized.endswith(" close") and str(kind or "").lower() == "button"):
        return 0.78
    return 0.0


def stability_score(
    label: str,
    bbox: Any,
    *,
    previous_label: str = "",
    previous_bbox: Any = None,
) -> float:
    normalized = _norm_label(label)
    previous = _norm_label(previous_label)
    if not normalized:
        return 0.0
    score = 0.55
    if previous and previous == normalized:
        score += 0.25
    if _bbox_iou(_bbox_list(bbox), _bbox_list(previous_bbox)) >= 0.75:
        score += 0.2
    return round(max(0.0, min(1.0, score)), 4)


def _bbox_list(raw: Any) -> list[int]:
    if isinstance(raw, dict):
        return [
            int(raw.get("x") or 0),
            int(raw.get("y") or 0),
            int(raw.get("w") or raw.get("width") or 0),
            int(raw.get("h") or raw.get("height") or 0),
        ]
    if isinstance(raw, (list, tuple)) and len(raw) >= 4:
        try:
            return [int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3])]
        except Exception:
            return [0, 0, 0, 0]
    return [0, 0, 0, 0]


def _bbox_iou(a: list[int], b: list[int]) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return 0.0
    ax2, ay2 = ax + aw, ay + ah
    bx2, by2 = bx + bw, by + bh
    ix1, iy1 = max(ax, bx), max(ay, by)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    union = (aw * ah) + (bw * bh) - inter
    return inter / union if union else 0.0


def parse_perceive_result(perceive_result: PerceiveResult) -> dict[str, Any]:
    state_keys = dict(getattr(perceive_result, "state_keys", {}) or {})
    source = str(getattr(getattr(perceive_result, "adapter_used", ""), "value", getattr(perceive_result, "adapter_used", "")) or "")
    elements = []
    for idx, el in enumerate(list(getattr(perceive_result, "elements", []) or [])):
        kind = str(getattr(el, "kind", "") or "").strip().lower()
        label = str(getattr(el, "label", "") or "").strip()
        bounds = dict(getattr(el, "bounds", {}) or {})
        confidence = _safe_float((getattr(el, "extra", {}) or {}).get("confidence"), _safe_float(getattr(perceive_result, "confidence", 0.0)))
        role = str(getattr(el, "aria_role", "") or getattr(el, "control_type", "") or kind).strip().lower()
        elements.append(
            {
                "key": str(getattr(el, "key", "") or f"el_{idx}"),
                "role": role,
                "type": kind,
                "label": label,
                "bbox": bounds,
                "confidence": round(confidence, 4),
                "source": source or str((getattr(el, "extra", {}) or {}).get("source_model") or ""),
                "clickable_score": round(clickable_score(kind, confidence, label), 4),
                "destructive_risk_score": round(destructive_risk_score(label, kind), 4),
                "stability_score": round(stability_score(label, bounds), 4),
                "before_after_match_state": "unproven",
            }
        )
    elements.sort(key=lambda row: (row["clickable_score"], row["confidence"]), reverse=True)
    return {
        "ok": True,
        "source_pipeline": source or "unknown",
        "screen_summary": str(state_keys.get("screen_summary") or "").strip(),
        "active_window_title": str(getattr(perceive_result, "active_window_title", "") or state_keys.get("window_title") or "").strip(),
        "screenshot_path": str(getattr(perceive_result, "screenshot_path", "") or "").strip(),
        "elements": elements,
        "element_count": len(elements),
    }


def parse_screen_analysis(analysis: ScreenAnalysis, previous: ScreenAnalysis | None = None) -> dict[str, Any]:
    previous_by_label = {
        _norm_label(item.label): item
        for item in list(getattr(previous, "elements", []) or [])
        if _norm_label(item.label)
    }
    elements = []
    for idx, el in enumerate(list(getattr(analysis, "elements", []) or [])):
        label = str(getattr(el, "label", "") or "").strip()
        kind = str(getattr(el, "type", "") or "").strip().lower()
        confidence = _safe_float(getattr(el, "confidence", 0.0))
        prior = previous_by_label.get(_norm_label(label))
        stable = stability_score(label, getattr(el, "bbox", None), previous_label=getattr(prior, "label", ""), previous_bbox=getattr(prior, "bbox", None))
        elements.append(
            {
                "key": f"vision_{idx}",
                "role": str((getattr(el, "extra", {}) or {}).get("role") or kind),
                "type": kind,
                "label": label,
                "bbox": _bbox_list(getattr(el, "bbox", None)),
                "confidence": round(confidence, 4),
                "source": str(getattr(el, "source_model", "") or getattr(analysis, "source_pipeline", "") or ""),
                "clickable_score": round(clickable_score(kind, confidence, label), 4),
                "destructive_risk_score": round(destructive_risk_score(label, kind), 4),
                "stability_score": stable,
                "before_after_match_state": "matched" if prior else "new",
            }
        )
    elements.sort(key=lambda row: (row["clickable_score"], row["stability_score"], row["confidence"]), reverse=True)
    return {
        "ok": bool(getattr(analysis, "ok", False)),
        "source_pipeline": str(getattr(analysis, "source_pipeline", "") or "unknown"),
        "screen_summary": str(getattr(analysis, "screen_summary", "") or "").strip(),
        "elements": elements,
        "element_count": len(elements),
        "fallback_used": bool(getattr(analysis, "fallback_used", False)),
        "runtime_meta": dict(getattr(analysis, "runtime_meta", {}) or {}),
    }


def layout_blocks_to_screen_analysis(
    blocks: list[dict[str, Any]],
    *,
    source: str = "layout_adapter",
    summary: str = "",
) -> ScreenAnalysis:
    elements: list[VisionElement] = []
    targets: list[ActionTarget] = []
    for idx, block in enumerate(blocks or []):
        label = str(block.get("label") or block.get("text") or "").strip()
        kind = str(block.get("type") or block.get("role") or "text").strip().lower()
        confidence = _safe_float(block.get("confidence"), 0.65)
        bbox = _bbox_list(block.get("bbox") or block.get("bounds"))
        element = VisionElement(
            type=kind,
            label=label,
            bbox=bbox,
            confidence=confidence,
            source_model=source,
            extra={"role": str(block.get("role") or kind), "adapter_index": idx},
        )
        elements.append(element)
        if clickable_score(kind, confidence, label) >= 0.65:
            targets.append(ActionTarget(intent="", element_label=label, bbox=bbox, confidence=confidence))
    return ScreenAnalysis(
        elements=elements,
        screen_summary=summary or "Layout adapter produced normalized elements.",
        recommended_action_targets=targets,
        source_pipeline=source,
        fallback_used=False,
        inference_ms=0,
        ok=bool(elements),
    )
