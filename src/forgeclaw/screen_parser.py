"""Screen parsing helpers for ForgeClaw visual runs.

This is an internal OmniParser-style normalization layer. It does not depend on
OmniParser weights; it enriches existing Qwen/OCR/UI elements so planner and
reports can reason over stable clickable and destructive-risk scores.
"""
from __future__ import annotations

import re
from typing import Any

from .contracts import PerceiveResult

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

