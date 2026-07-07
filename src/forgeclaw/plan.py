"""ForgeClaw FC2 — Plan phase.

Reads the VLM suggestion attached to a PerceiveResult and builds a StepPlan.
Falls back to a WAIT step when no clear action is available.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Dict, Optional

from .contracts import PerceiveResult, StepPlan
from .policy import ClawPolicy
from .state import ActionKind, ClawStep


def _best_vision_bbox(
    perceive_result: PerceiveResult,
    label: str,
    policy: Optional[ClawPolicy] = None,
) -> Optional[Dict[str, int]]:
    """Return screen-space {x, y} for label from attached vision analysis, or None.

    Avoids a second OCR inference pass when the vision model already located the element.
    Applies monitors[0] offset so coords are absolute screen coords (handles negative x).
    """
    va = getattr(perceive_result, "_vision_analysis", None)
    if not va:
        return None
    if str((perceive_result.state_keys or {}).get("execution_surface") or "").lower() == "vm_guest":
        ml, mt = 0, 0
    else:
        try:
            import mss as _mss
            with _mss.mss() as sct:
                ml = sct.monitors[0]["left"]
                mt = sct.monitors[0]["top"]
        except Exception:
            ml, mt = 0, 0

    pol = policy or ClawPolicy.default()
    lbl_lower = label.lower().strip()

    def _compact_penalty(bbox) -> float:
        """Return penalty if element is a small/compact target and policy prefers main surface."""
        if not pol.prefer_main_surface or len(bbox) < 4:
            return 0.0
        _, _, w, h = bbox[:4]
        area = max(int(w), 0) * max(int(h), 0)
        return pol.compact_target_penalty if area < pol.compact_target_area_px else 0.0

    # 1. recommended_action_targets — highest-confidence picks from the vision model
    best = va.best_target() if hasattr(va, "best_target") else None
    if best and len(best.bbox) >= 4:
        bl = best.element_label.lower().strip()
        if lbl_lower in bl or bl in lbl_lower or lbl_lower == bl:
            penalty = _compact_penalty(best.bbox)
            if (best.confidence - penalty) >= 0.4:
                x, y, w, h = best.bbox[:4]
                return {"x": ml + x + w // 2, "y": mt + y + h // 2}

    # 2. Score all elements by label similarity × confidence, with compact penalty
    scored = []
    for el in (va.elements if hasattr(va, "elements") else []):
        el_lower = el.label.lower().strip()
        if el_lower == lbl_lower:
            s = 1.0
        elif lbl_lower in el_lower or el_lower in lbl_lower:
            s = 0.85
        else:
            words_el = set(el_lower.split())
            words_lbl = set(lbl_lower.split())
            overlap = len(words_el & words_lbl) / max(len(words_lbl), 1)
            s = overlap * 0.7
        if s >= 0.6 and len(el.bbox) >= 4:
            penalty = _compact_penalty(el.bbox)
            scored.append((s * el.confidence - penalty, el))

    if scored:
        scored.sort(key=lambda c: c[0], reverse=True)
        el = scored[0][1]
        x, y, w, h = el.bbox[:4]
        return {"x": ml + x + w // 2, "y": mt + y + h // 2}

    return None

_VLM_TO_ACTION = {
    # click variants
    "click":           ActionKind.FIND_AND_CLICK,
    "find_and_click":  ActionKind.FIND_AND_CLICK,
    "click_on":        ActionKind.FIND_AND_CLICK,
    "tap":             ActionKind.FIND_AND_CLICK,
    "press":           ActionKind.FIND_AND_CLICK,
    # type variants
    "type":            ActionKind.TYPE_SLOW,
    "type_text":       ActionKind.TYPE_SLOW,
    "text_input":      ActionKind.TYPE_SLOW,
    "input":           ActionKind.TYPE_SLOW,
    "write":           ActionKind.TYPE_SLOW,
    "enter_text":      ActionKind.TYPE_SLOW,
    # key variants
    "key_press":       ActionKind.KEYPRESS,
    "keypress":        ActionKind.KEYPRESS,
    "key":             ActionKind.KEYPRESS,
    "hotkey":          ActionKind.KEYPRESS,
    "keyboard":        ActionKind.KEYPRESS,
    "press_key":       ActionKind.KEYPRESS,
    # scroll variants
    "scroll":          ActionKind.SCROLL,
    "scroll_down":     ActionKind.SCROLL,
    "scroll_up":       ActionKind.SCROLL,
    # hover
    "hover":           ActionKind.HOVER,
    "move_to":         ActionKind.HOVER,
    # wait / none
    "wait":            ActionKind.WAIT,
    "none":            ActionKind.WAIT,
    "no_action":       ActionKind.WAIT,
    "idle":            ActionKind.WAIT,
    # governed browser workflow
    "web_agent_task":  ActionKind.WEB_AGENT_TASK,
    "web_task":        ActionKind.WEB_AGENT_TASK,
    "browser_agent":   ActionKind.WEB_AGENT_TASK,
}


def _resolve(d: dict, *keys, default="") -> str:
    """Return the first non-empty value from d matching any of keys, else default.

    Normalises model output field naming differences across LLM families:
      - Anthropic returns 'input', OpenAI returns 'arguments', local models vary.
      - Rather than hardcoding one field name, try them all.
    """
    for k in keys:
        v = d.get(k)
        if v is not None and str(v).strip():
            return str(v).strip()
    return default


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def plan(step: ClawStep, perceive_result: PerceiveResult, goal: str, policy: Optional[ClawPolicy] = None) -> StepPlan:
    """Build a StepPlan from the VLM suggestion attached to perceive_result."""
    sp = StepPlan(step_id=step.step_id, session_id=step.session_id, planned_utc=_iso_now())
    vlm = getattr(perceive_result, "_vlm_suggestion", None)

    if not vlm:
        sp.action = ActionKind.WAIT
        sp.value = "1500"
        sp.rationale = "no VLM suggestion"
        return sp

    # Resolve fields with multi-alias fallback — handles output variance across
    # LLM families (Anthropic/OpenAI/local models all name fields differently).
    action_type = _resolve(
        vlm,
        "action_type", "action", "type", "act",
        default="none",
    ).lower()
    sp.action = _VLM_TO_ACTION.get(action_type, ActionKind.WAIT)

    sp.rationale = _resolve(
        vlm,
        "current_state", "state", "rationale", "reasoning",
        "observation", "context", "description",
    )
    raw_suggestion = _resolve(
        vlm,
        "suggested_action", "suggestion", "action_description",
        "description", "text", "details",
    )
    target = _resolve(
        vlm,
        "target", "target_key", "key", "element", "label",
        "element_label", "name", "selector",
    )

    # Scroll direction can be encoded in the action_type itself (scroll_up/scroll_down)
    _implicit_scroll_dir: str = ""
    if action_type == "scroll_up":
        _implicit_scroll_dir = "up"
    elif action_type == "scroll_down":
        _implicit_scroll_dir = "down"

    # goal_achievable — accept multiple names
    _goal_raw = _resolve(
        vlm,
        "goal_achievable", "goal_met", "done", "complete",
        "success", "finished", "achieved",
        default="",
    ).lower()
    if _goal_raw in ("true", "1", "yes"):
        vlm["goal_achievable"] = True  # normalise for _goal_met() in runner

    if sp.action == ActionKind.FIND_AND_CLICK:
        sp.target_key = target or raw_suggestion
        # Prefer vision bbox — skips a second OCR inference pass
        # compact_target_penalty applied when policy.prefer_main_surface is True
        bbox = _best_vision_bbox(perceive_result, sp.target_key, policy=policy)
        if bbox:
            sp.action = ActionKind.CLICK
            sp.target_coords = bbox

    elif sp.action == ActionKind.TYPE_SLOW:
        # 1. Quoted text in suggestion  2. explicit text/value/content field  3. target fallback
        m = re.search(r"['\"](.+?)['\"]", raw_suggestion)
        if m:
            sp.value = m.group(1)
        else:
            sp.value = _resolve(vlm, "text", "value", "content", "input", default="") or target

    elif sp.action == ActionKind.KEYPRESS:
        # 1. "press <key>" in suggestion  2. key/name/key_name field  3. suggestion text itself
        m = re.search(r"press\s+(\S+)", raw_suggestion, re.IGNORECASE)
        if m:
            sp.value = m.group(1).lower()
        else:
            sp.value = _resolve(vlm, "key", "key_name", "name", default="") or raw_suggestion.strip()

    elif sp.action == ActionKind.SCROLL:
        if _implicit_scroll_dir:
            direction = _implicit_scroll_dir
        else:
            m = re.search(r'\b(up|down)\b', raw_suggestion, re.IGNORECASE)
            direction = m.group(1).lower() if m else "down"
        sp.value = f"direction={direction},clicks=3"

    elif sp.action == ActionKind.WAIT:
        sp.value = "1500"

    elif sp.action == ActionKind.WEB_AGENT_TASK:
        sp.web_task = raw_suggestion or target or goal
        sp.url = _resolve(vlm, "url", "href", "website", default="")
        sp.value = sp.url or None
        sp.success_criteria = _resolve(vlm, "success_criteria", "verify", "expected_result", default="")

    return sp
