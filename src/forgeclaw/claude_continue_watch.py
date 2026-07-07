"""Claude IDE continuation watcher helpers.

This module stays deliberately small and deterministic. The app route owns
desktop control; this module decides whether a screenshot contains a bounded
Claude/VS Code continuation affordance and writes readable run reports.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image


ALLOWED_PHRASES: tuple[str, ...] = (
    "yes continue anyway",
    "yes continue",
    "continue anyway",
    "continue",
    "accept all",
    "accept changes",
    "accept",
    "yes",
)

BARE_YES_CONTEXT_ACTIONS: tuple[str, ...] = (
    "allow",
    "continue",
    "accept",
    "permission",
    "approve",
)

BARE_YES_CONTEXT_TARGETS: tuple[str, ...] = (
    "bash",
    "command",
    "powershell",
    "terminal",
    "tool",
    "file",
    "edit",
    "read",
    "write",
    "claude",
    "codex",
    "vscode",
    "visual studio code",
)


VISUAL_APPROVAL_CONTEXT_ACTIONS: tuple[str, ...] = (
    "do you want to proceed",
    "allow this",
    "approve",
    "permission",
    "tell claude what to do instead",
    "esc to cancel",
    "bash command",
    "powershell",
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except Exception:
        return default


def _clean_word(value: Any) -> str:
    return "".join(ch for ch in str(value or "").strip().lower() if ch.isalnum())


def ocr_visible_text(ocr_data: dict[str, Any], *, max_chars: int = 1800) -> str:
    words = [str(item or "").strip() for item in ocr_data.get("text", []) if str(item or "").strip()]
    return " ".join(words)[:max_chars]


def summarize_belief(visible_text: str, detection: dict[str, Any]) -> str:
    text = str(visible_text or "").lower()
    if detection.get("found"):
        label = detection.get("label") or "continuation button"
        return f"Claude/VS Code appears paused on a blue {label!r} control awaiting operator continuation."
    if "claude" in text and ("continue" in text or "accept" in text):
        return "Claude/VS Code text mentions continuation or acceptance, but no allowed blue button was detected."
    if "claude" in text:
        return "Claude/VS Code appears visible, but not paused on a recognized continuation button."
    return "Native VS Code was observed, but the visible text did not clearly identify Claude state."


def _bare_yes_context_ok(visible_text: str) -> bool:
    text = str(visible_text or "").lower()
    has_action = any(term in text for term in BARE_YES_CONTEXT_ACTIONS)
    has_target = any(term in text for term in BARE_YES_CONTEXT_TARGETS)
    return has_action and has_target


def _visual_approval_context_ok(visible_text: str) -> bool:
    text = str(visible_text or "").lower()
    has_action = any(term in text for term in VISUAL_APPROVAL_CONTEXT_ACTIONS)
    has_target = any(term in text for term in BARE_YES_CONTEXT_TARGETS)
    return has_action and has_target


def _approval_prompt_context_ok(visible_text: str) -> bool:
    text = str(visible_text or "").lower()
    strong_prompt = (
        "do you want to proceed" in text
        or "allow this" in text
        or "tell claude what to do instead" in text
        or "esc to cancel" in text
        or "bash command" in text
        or "powershell" in text
        or "permission" in text
    )
    if not strong_prompt:
        return False
    return any(term in text for term in BARE_YES_CONTEXT_TARGETS)


def _nearby_text_for_bbox(lines: list[list[dict[str, Any]]], bbox: dict[str, int], *, radius_y: int = 180) -> str:
    center_y = (int(bbox["top"]) + int(bbox["bottom"])) // 2
    words: list[str] = []
    for line in lines:
        if not line:
            continue
        line_box = _span_bbox(line)
        line_center_y = (int(line_box["top"]) + int(line_box["bottom"])) // 2
        if abs(line_center_y - center_y) <= radius_y:
            words.extend(str(item.get("text") or "") for item in line if str(item.get("text") or "").strip())
    return " ".join(words)


def _line_words(ocr_data: dict[str, Any]) -> list[list[dict[str, Any]]]:
    grouped: dict[tuple[int, int, int], list[dict[str, Any]]] = {}
    texts = list(ocr_data.get("text", []) or [])
    for idx, raw_word in enumerate(texts):
        clean = _clean_word(raw_word)
        if not clean:
            continue
        key = (
            _as_int((ocr_data.get("block_num") or [0])[idx] if idx < len(ocr_data.get("block_num") or []) else 0),
            _as_int((ocr_data.get("par_num") or [0])[idx] if idx < len(ocr_data.get("par_num") or []) else 0),
            _as_int((ocr_data.get("line_num") or [idx])[idx] if idx < len(ocr_data.get("line_num") or []) else idx),
        )
        grouped.setdefault(key, []).append(
            {
                "text": str(raw_word or "").strip(),
                "clean": clean,
                "left": _as_int((ocr_data.get("left") or [0])[idx] if idx < len(ocr_data.get("left") or []) else 0),
                "top": _as_int((ocr_data.get("top") or [0])[idx] if idx < len(ocr_data.get("top") or []) else 0),
                "width": _as_int((ocr_data.get("width") or [0])[idx] if idx < len(ocr_data.get("width") or []) else 0),
                "height": _as_int((ocr_data.get("height") or [0])[idx] if idx < len(ocr_data.get("height") or []) else 0),
                "conf": _as_int((ocr_data.get("conf") or [0])[idx] if idx < len(ocr_data.get("conf") or []) else 0),
            }
        )
    return [items for _, items in sorted(grouped.items(), key=lambda pair: pair[0])]


def _blue_score(image: Image.Image, bbox: dict[str, int], *, pad_x: int = 42, pad_y: int = 18) -> float:
    rgb = image.convert("RGB")
    left = max(0, int(bbox["left"]) - pad_x)
    top = max(0, int(bbox["top"]) - pad_y)
    right = min(rgb.width, int(bbox["right"]) + pad_x)
    bottom = min(rgb.height, int(bbox["bottom"]) + pad_y)
    if right <= left or bottom <= top:
        return 0.0
    crop = rgb.crop((left, top, right, bottom))
    pixels = list(crop.getdata())
    if not pixels:
        return 0.0
    blue = 0
    for red, green, blue_chan in pixels:
        if blue_chan >= 115 and blue_chan >= red + 35 and blue_chan >= green + 8:
            blue += 1
    return blue / max(1, len(pixels))


def _blue_button_region_for_bbox(image: Image.Image, bbox: dict[str, int], *, pad_x: int = 180, pad_y: int = 32) -> dict[str, Any]:
    rgb = image.convert("RGB")
    left = max(0, int(bbox["left"]) - pad_x)
    top = max(0, int(bbox["top"]) - pad_y)
    right = min(rgb.width, int(bbox["right"]) + pad_x)
    bottom = min(rgb.height, int(bbox["bottom"]) + pad_y)
    center_x = (int(bbox["left"]) + int(bbox["right"])) // 2
    center_y = (int(bbox["top"]) + int(bbox["bottom"])) // 2
    if right <= left or bottom <= top:
        return {"ok": False, "reason": "empty_region"}
    crop = rgb.crop((left, top, right, bottom))
    pixels = crop.load()
    mask: set[tuple[int, int]] = set()
    for y in range(crop.height):
        for x in range(crop.width):
            red, green, blue = pixels[x, y]
            if blue >= 110 and green >= 55 and red <= 95 and blue >= red + 35 and blue >= green + 2:
                mask.add((x, y))

    best: dict[str, Any] | None = None
    while mask:
        seed = mask.pop()
        stack = [seed]
        c_left = c_right = seed[0]
        c_top = c_bottom = seed[1]
        area = 1
        while stack:
            cx, cy = stack.pop()
            c_left = min(c_left, cx)
            c_right = max(c_right, cx)
            c_top = min(c_top, cy)
            c_bottom = max(c_bottom, cy)
            for nxt in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                if nxt in mask:
                    mask.remove(nxt)
                    stack.append(nxt)
                    area += 1
        width = c_right - c_left + 1
        height = c_bottom - c_top + 1
        abs_left = left + c_left
        abs_right = left + c_right
        abs_top = top + c_top
        abs_bottom = top + c_bottom
        contains_center = abs_left - 8 <= center_x <= abs_right + 8 and abs_top - 8 <= center_y <= abs_bottom + 8
        fill_ratio = area / max(1, width * height)
        if not contains_center:
            continue
        if width < 64 or height < 18 or width / max(1, height) < 1.8 or fill_ratio < 0.35:
            continue
        candidate = {
            "ok": True,
            "left": abs_left,
            "top": abs_top,
            "right": abs_right,
            "bottom": abs_bottom,
            "width": width,
            "height": height,
            "area": area,
            "fill_ratio": round(fill_ratio, 4),
        }
        if best is None or int(candidate["area"]) > int(best.get("area") or 0):
            best = candidate
    return best or {"ok": False, "reason": "button_like_blue_region_not_found"}


def _span_bbox(words: list[dict[str, Any]]) -> dict[str, int]:
    left = min(int(word["left"]) for word in words)
    top = min(int(word["top"]) for word in words)
    right = max(int(word["left"]) + int(word["width"]) for word in words)
    bottom = max(int(word["top"]) + int(word["height"]) for word in words)
    return {"left": left, "top": top, "right": right, "bottom": bottom, "width": right - left, "height": bottom - top}


def _visual_blue_button_candidates(
    image: Image.Image,
    *,
    offset: dict[str, int],
    min_screen_y: int | None = None,
    max_screen_x: int | None = None,
) -> list[dict[str, Any]]:
    rgb = image.convert("RGB")
    pixels = rgb.load()
    mask: set[tuple[int, int]] = set()
    for y in range(rgb.height):
        for x in range(rgb.width):
            red, green, blue = pixels[x, y]
            if blue >= 115 and green >= 65 and red <= 80 and blue >= red + 45 and blue >= green + 5:
                mask.add((x, y))

    components: list[dict[str, int]] = []
    while mask:
        seed = mask.pop()
        stack = [seed]
        left = right = seed[0]
        top = bottom = seed[1]
        area = 1
        while stack:
            cx, cy = stack.pop()
            if cx < left:
                left = cx
            if cx > right:
                right = cx
            if cy < top:
                top = cy
            if cy > bottom:
                bottom = cy
            for nxt in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                if nxt in mask:
                    mask.remove(nxt)
                    stack.append(nxt)
                    area += 1
        width = right - left + 1
        height = bottom - top + 1
        if area >= 250:
            components.append({"left": left, "top": top, "right": right, "bottom": bottom, "width": width, "height": height, "area": area})

    candidates: list[dict[str, Any]] = []
    for comp in components:
        width = int(comp["width"])
        height = int(comp["height"])
        area = int(comp["area"])
        fill_ratio = area / max(1, width * height)
        if width < 42 or height < 18 or height > 82 or width / max(1, height) < 1.8 or fill_ratio < 0.35:
            continue
        left = int(offset.get("left", 0)) + int(comp["left"])
        top = int(offset.get("top", 0)) + int(comp["top"])
        right = int(offset.get("left", 0)) + int(comp["right"])
        bottom = int(offset.get("top", 0)) + int(comp["bottom"])
        x = (left + right) // 2
        y = (top + bottom) // 2
        region_allowed = min_screen_y is None or y >= int(min_screen_y)
        pane_allowed = max_screen_x is None or x <= int(max_screen_x)
        candidates.append(
            {
                "label": "visual_blue_approval",
                "x": x,
                "y": y,
                "bbox": {
                    "left": left,
                    "top": top,
                    "right": right,
                    "bottom": bottom,
                    "width": width,
                    "height": height,
                },
                "blue_score": round(fill_ratio, 4),
                "required_blue_score": 0.35,
                "ocr_confidence": -1,
                "context_allowed": True,
                "region_allowed": region_allowed,
                "pane_allowed": pane_allowed,
                "allowed": region_allowed and pane_allowed,
                "area": area,
            }
        )
    candidates.sort(key=lambda item: (bool(item["allowed"]), int((item.get("bbox") or {}).get("top") or 0), int(item.get("area") or 0)), reverse=True)
    return candidates


def detect_continue_button(
    image: Image.Image,
    ocr_data: dict[str, Any],
    *,
    offset: dict[str, int] | None = None,
    min_blue_score: float = 0.025,
    min_screen_y: int | None = None,
    max_screen_x: int | None = None,
) -> dict[str, Any]:
    """Return the best continuation-button candidate in screen coordinates."""
    offset = offset or {"left": 0, "top": 0}
    visible_text = ocr_visible_text(ocr_data)
    bare_yes_context_ok = _bare_yes_context_ok(visible_text)
    visual_approval_context_ok = _visual_approval_context_ok(visible_text)
    lines = _line_words(ocr_data)
    phrase_tokens = [(phrase, [_clean_word(part) for part in phrase.split()]) for phrase in ALLOWED_PHRASES]
    candidates: list[dict[str, Any]] = []
    for line in lines:
        tokens = [word["clean"] for word in line]
        if not tokens:
            continue
        for phrase, parts in phrase_tokens:
            n = len(parts)
            for idx in range(0, len(tokens) - n + 1):
                if tokens[idx : idx + n] != parts:
                    continue
                span = line[idx : idx + n]
                bbox = _span_bbox(span)
                score = _blue_score(image, bbox)
                blue_region = _blue_button_region_for_bbox(image, bbox)
                nearby_text = _nearby_text_for_bbox(lines, bbox)
                local_prompt_context_ok = _approval_prompt_context_ok(nearby_text)
                local_bare_yes_context_ok = _bare_yes_context_ok(nearby_text) and local_prompt_context_ok
                context_allowed = local_bare_yes_context_ok if phrase == "yes" else local_prompt_context_ok
                required_blue_score = min_blue_score
                if phrase == "yes":
                    required_blue_score = min(required_blue_score, 0.015)
                conf_values = [int(item.get("conf") or 0) for item in span if int(item.get("conf") or 0) > 0]
                confidence = max(conf_values) if conf_values else -1
                cx = int(offset.get("left", 0)) + (bbox["left"] + bbox["right"]) // 2
                cy = int(offset.get("top", 0)) + (bbox["top"] + bbox["bottom"]) // 2
                region_allowed = min_screen_y is None or cy >= int(min_screen_y)
                pane_allowed = max_screen_x is None or cx <= int(max_screen_x)
                candidates.append(
                    {
                        "label": phrase,
                        "x": cx,
                        "y": cy,
                        "bbox": {
                            "left": int(offset.get("left", 0)) + bbox["left"],
                            "top": int(offset.get("top", 0)) + bbox["top"],
                            "right": int(offset.get("left", 0)) + bbox["right"],
                            "bottom": int(offset.get("top", 0)) + bbox["bottom"],
                            "width": bbox["width"],
                            "height": bbox["height"],
                        },
                        "blue_score": round(score, 4),
                        "button_region": blue_region,
                        "required_blue_score": round(required_blue_score, 4),
                        "ocr_confidence": confidence,
                        "context_allowed": context_allowed,
                        "context_excerpt": nearby_text[:260],
                        "region_allowed": region_allowed,
                        "pane_allowed": pane_allowed,
                        "button_region_allowed": bool(blue_region.get("ok")),
                        "allowed": context_allowed and region_allowed and pane_allowed and bool(blue_region.get("ok")) and score >= required_blue_score,
                    }
                )
    if visual_approval_context_ok and not any(bool(item.get("allowed")) for item in candidates):
        candidates.extend(
            _visual_blue_button_candidates(
                image,
                offset=offset,
                min_screen_y=min_screen_y,
                max_screen_x=max_screen_x,
            )
        )
    candidates.sort(key=lambda item: (bool(item["allowed"]), float(item["blue_score"]), int(item["ocr_confidence"])), reverse=True)
    if not candidates:
        return {"found": False, "candidates": []}
    best = candidates[0]
    return {"found": bool(best.get("allowed")), "best": best, "candidates": candidates[:8]}


def append_jsonl(path: Path, event: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=True, sort_keys=True) + "\n")


def load_jsonl_tail(path: Path, *, limit: int = 80) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    events = []
    for line in lines[-limit:]:
        try:
            parsed = json.loads(line)
            if isinstance(parsed, dict):
                events.append(parsed)
        except Exception:
            continue
    return events


def write_markdown_report(path: Path, state: dict[str, Any], events: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    latest = events[-1] if events else {}
    lines = [
        "# Claude IDE Continue Watch Report",
        "",
        f"- Run id: `{state.get('run_id') or ''}`",
        f"- Status: `{state.get('status') or 'unknown'}`",
        f"- Started: `{state.get('started_at') or ''}`",
        f"- Stopped: `{state.get('stopped_at') or ''}`",
        f"- Last update: `{latest.get('ts') or state.get('updated_at') or ''}`",
        f"- Clicks performed: `{state.get('click_count', 0)}`",
        f"- Sleep mode: `{state.get('sleep_mode') or latest.get('sleep_mode') or 'unknown'}`",
        f"- Next check: `{state.get('next_interval_s') or latest.get('next_interval_s') or ''}` seconds",
        f"- Idle for: `{state.get('idle_for_s') if state.get('idle_for_s') is not None else latest.get('idle_for_s', '')}` seconds",
        f"- Sleep tiers: active `{state.get('active_interval_s') or ''}`s; idle `{state.get('idle_interval_s') or ''}`s after `{state.get('idle_after_s') or ''}`s; deep idle `{state.get('deep_idle_interval_s') or ''}`s after `{state.get('deep_idle_after_s') or ''}`s; long deep idle `{state.get('long_deep_idle_interval_s') or ''}`s after `{state.get('long_deep_idle_after_s') or ''}`s; dormant `{state.get('dormant_interval_s') or ''}`s after `{state.get('dormant_after_s') or ''}`s.",
        f"- Last belief: {state.get('last_belief') or '(none yet)'}",
        "",
        "## Latest Observation",
        "",
        f"- Window: `{(latest.get('window') or {}).get('title') or ''}`",
        f"- Detection: `{latest.get('detection_summary') or ''}`",
        f"- Reported action: `{latest.get('action') or ''}`",
        "",
        "## Recent Events",
        "",
        "| Time | Action | Belief | Detection |",
        "| --- | --- | --- | --- |",
    ]
    for event in events[-40:]:
        belief = str(event.get("belief") or "").replace("|", "/")[:180]
        detection = str(event.get("detection_summary") or "").replace("|", "/")[:120]
        lines.append(f"| `{event.get('ts') or ''}` | `{event.get('action') or ''}` | {belief} | {detection} |")
    lines.extend(["", "## Visible Text Excerpts", ""])
    for event in events[-10:]:
        excerpt = str(event.get("visible_text_excerpt") or "").strip()
        if not excerpt:
            continue
        lines.append(f"### `{event.get('ts') or ''}`")
        lines.append("")
        lines.append("```text")
        lines.append(excerpt[:1800])
        lines.append("```")
        lines.append("")
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
