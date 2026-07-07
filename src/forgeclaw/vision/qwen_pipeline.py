"""Qwen2.5-VL primary pipeline.

Sends a screenshot to Qwen2.5-VL via Ollama and parses the structured JSON
response into a ScreenAnalysis.

The model is asked to:
  - detect all visible UI elements with types, labels, and bounding boxes
  - summarise what is on screen
  - identify the best targets for the current user intent

Qwen2.5-VL returns native bounding boxes in the form [x1, y1, x2, y2]
normalised 0-1000 (per its training schema).  We denormalise to screen pixels.
"""
from __future__ import annotations

import base64
import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .schema import ActionTarget, ScreenAnalysis, VisionElement
from .config import VisionConfig


# ---------------------------------------------------------------------------
# Prompt template
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = (
    "You are a desktop automation assistant. Analyse the screenshot and "
    "return ONLY valid JSON with no markdown fences or extra prose."
)

def _build_prompt(intent: str, img_w: int, img_h: int) -> str:
    intent_line = f"{intent}" if intent else ""
    return f"""Analyse this {img_w}x{img_h} desktop screenshot and return JSON only.
{{
  "elements": [
    {{"type":"button|input|text|icon|checkbox|menu|link","label":"<label>","bbox":[x,y,width,height],"confidence":0.0}}
  ],
  "screen_summary":"<short description>",
  "recommended_action_targets":[{{
    "intent":"{intent_line}",
    "element_label":"<label>",
    "bbox":[x,y,width,height],
    "confidence":0.0
  }}]
}}
Rules: coordinates are screen pixels (integers), no markdown, no prose."""


# ---------------------------------------------------------------------------
# Ollama helpers
# ---------------------------------------------------------------------------

def _check_model(ollama_url: str, model: str) -> bool:
    if not str(model or "").strip():
        return False
    try:
        import requests
        resp = requests.get(f"{ollama_url}/api/tags", timeout=5)
        if resp.status_code != 200:
            return False
        names = [m.get("name", "") for m in resp.json().get("models", [])]
        base = model.split(":")[0]
        return any(base in n for n in names)
    except Exception:
        return False


def _call_ollama(ollama_url: str, model: str, prompt: str, image_b64: str, timeout: int) -> Optional[str]:
    try:
        import requests
        payload = {
            "model": model,
            "prompt": prompt,
            "system": _SYSTEM_PROMPT,
            "images": [image_b64],
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.0},
        }
        resp = requests.post(
            f"{ollama_url}/api/generate",
            json=payload,
            timeout=timeout,
        )
        if resp.status_code != 200:
            return None
        payload = resp.json()
        response = payload.get("response")
        if isinstance(response, str) and response.strip():
            return response
        thinking = payload.get("thinking")
        if isinstance(thinking, str) and thinking.strip():
            return thinking
        return ""
    except Exception:
        return None


# ---------------------------------------------------------------------------
# JSON parsing
# ---------------------------------------------------------------------------

_JSON_DECODER = json.JSONDecoder()


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    """Extract the first {...} block from model output."""
    if not isinstance(text, str):
        return None
    text = re.sub(r"```(?:json)?", "", text).strip()
    if not text:
        return None

    # Try full-text parse first.
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        pass

    # Attempt tolerant parse by scanning likely JSON object starts.
    for idx in [m.start() for m in re.finditer(r"\{", text)]:
        try:
            parsed, _ = _JSON_DECODER.raw_decode(text[idx:])
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            continue
    return None


def _to_numbers(raw: Any) -> List[int]:
    vals: List[int] = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            try:
                vals.append(int(float(item)))
            except Exception:
                continue
    return vals


def _coerce_bbox(raw: Any) -> List[int]:
    if isinstance(raw, dict):
        if {"position", "size"}.issubset(set(raw.keys())) and isinstance(raw.get("position"), dict) and isinstance(raw.get("size"), dict):
            position = raw["position"]
            size = raw["size"]
            if isinstance(position, dict) and isinstance(size, dict):
                x = position.get("x")
                y = position.get("y")
                w = size.get("width")
                h = size.get("height")
                vals = _to_numbers([x, y, w, h])
                if len(vals) == 4:
                    return vals
        x = raw.get("x")
        y = raw.get("y")
        w = raw.get("w") if "w" in raw else raw.get("width")
        h = raw.get("h") if "h" in raw else raw.get("height")
        vals = _to_numbers([x, y, w, h])
        if len(vals) == 4:
            return vals

    return _to_numbers(raw)


def _detect_coord_space(parsed: Dict[str, Any], img_w: int, img_h: int) -> bool:
    """Return True if bbox values across the whole response are 0-1000 normalised.

    Decision is made once for the entire model response, not per-element.
    If ANY bbox value exceeds 1000, the model used pixel coordinates.
    If all values stay ≤ 1000 and the screen is larger than 1000px, assume normalised.
    """
    if img_w <= 1000 or img_h <= 1000:
        return False
    all_vals: List[int] = []
    for section in ("elements", "recommended_action_targets"):
        for item in (parsed.get(section) or []):
            bbox = item.get("bbox") if isinstance(item, dict) else None
            if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
                all_vals.extend(int(v) for v in bbox[:4])
    if not all_vals:
        return False
    return max(all_vals) <= 1000 and max(all_vals) > 10


def _parse_bbox(raw: Any, img_w: int = 0, img_h: int = 0, is_normalised: bool = False) -> List[int]:
    """Normalise bbox to [x, y, w, h] in screen pixels."""
    vals = _coerce_bbox(raw)
    if len(vals) < 4:
        return [0, 0, 0, 0]
    x, y, w_or_x2, h_or_y2 = vals

    if w_or_x2 > x and h_or_y2 > y and (w_or_x2 - x) > 5:
        # Format [x1, y1, x2, y2]
        x1, y1, x2, y2 = x, y, w_or_x2, h_or_y2
        if is_normalised and img_w and img_h:
            x1 = int(x1 * img_w / 1000)
            y1 = int(y1 * img_h / 1000)
            x2 = int(x2 * img_w / 1000)
            y2 = int(y2 * img_h / 1000)
        return [x1, y1, max(1, x2 - x1), max(1, y2 - y1)]

    # Format [x, y, w, h]
    if is_normalised and img_w and img_h:
        x = int(x * img_w / 1000)
        y = int(y * img_h / 1000)
        w_or_x2 = int(w_or_x2 * img_w / 1000)
        h_or_y2 = int(h_or_y2 * img_h / 1000)
    return [x, y, max(1, w_or_x2), max(1, h_or_y2)]


def _parse_elements(raw: List[Any], img_w: int, img_h: int, is_normalised: bool) -> List[VisionElement]:
    out = []
    for item in (raw or []):
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or item.get("name") or "").strip()
        if not label:
            continue
        el_type = str(item.get("type") or item.get("kind") or "text").lower()
        out.append(VisionElement(
            type=el_type,
            label=label,
            bbox=_parse_bbox(item.get("bbox"), img_w, img_h, is_normalised),
            confidence=float(item.get("confidence") or 0.5),
            source_model="qwen2.5-vl",
        ))
    return out


def _parse_targets(raw: List[Any], intent: str, img_w: int, img_h: int, is_normalised: bool) -> List[ActionTarget]:
    out = []
    for item in (raw or []):
        if not isinstance(item, dict):
            continue
        label = str(item.get("element_label") or item.get("label") or "").strip()
        out.append(ActionTarget(
            intent=str(item.get("intent") or intent),
            element_label=label,
            bbox=_parse_bbox(item.get("bbox"), img_w, img_h, is_normalised),
            confidence=float(item.get("confidence") or 0.5),
        ))
    return out


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def _try_model(
    ollama_url: str,
    model: str,
    prompt: str,
    image_b64: str,
    timeout: int,
    intent: str,
    img_w: int,
    img_h: int,
    t0: float,
) -> Optional[ScreenAnalysis]:
    """Try one (url, model) pair. Returns ScreenAnalysis on success, None on any failure."""
    if not _check_model(ollama_url, model):
        return None
    raw_text = _call_ollama(ollama_url, model, prompt, image_b64, timeout)
    if raw_text is None:
        return None
    parsed = _extract_json(raw_text)
    if parsed is None:
        return None
    is_normalised = _detect_coord_space(parsed, img_w, img_h)
    elements = _parse_elements(parsed.get("elements", []), img_w, img_h, is_normalised)
    targets = _parse_targets(parsed.get("recommended_action_targets", []), intent, img_w, img_h, is_normalised)
    summary = str(parsed.get("screen_summary") or "").strip()
    return ScreenAnalysis(
        elements=elements,
        screen_summary=summary,
        recommended_action_targets=targets,
        source_pipeline="qwen",
        fallback_used=False,
        inference_ms=int((time.time() - t0) * 1000),
        ok=True,
    )


def run(screenshot_path: str, intent: str, cfg: VisionConfig) -> ScreenAnalysis:
    """Run the Qwen2.5-VL pipeline on a screenshot.

    Tries models in order:
      1. cfg.qwen_model at cfg.qwen_ollama_url  (primary)
      2. each model in cfg.qwen_model_chain at cfg.qwen_ollama_url
      3. each model in cfg.qwen_model_chain at each url in cfg.qwen_ollama_url_chain

    First successful inference wins. Falls back to an error ScreenAnalysis only
    when all candidates are exhausted.
    """
    t0 = time.time()

    path = Path(screenshot_path)
    if not path.exists():
        return ScreenAnalysis.failed(f"screenshot not found: {path}", "qwen")

    # Get image dimensions for the prompt
    try:
        from PIL import Image as _PIL
        with _PIL.open(path) as im:
            img_w, img_h = im.size
    except Exception:
        img_w, img_h = 1920, 1080

    image_b64 = base64.b64encode(path.read_bytes()).decode("utf-8")
    prompt = _build_prompt(intent, img_w, img_h)

    # Build the ordered candidate list: (url, model)
    primary_url = cfg.qwen_ollama_url
    chain_models = list(cfg.qwen_model_chain or [])
    chain_urls = list(cfg.qwen_ollama_url_chain or [])

    candidates: List[tuple] = [(primary_url, cfg.qwen_model)]
    for m in chain_models:
        candidates.append((primary_url, m))
    for url in chain_urls:
        for m in ([cfg.qwen_model] + chain_models):
            candidates.append((url, m))

    last_error = "all candidates exhausted"
    for url, model in candidates:
        result = _try_model(url, model, prompt, image_b64, cfg.qwen_timeout, intent, img_w, img_h, t0)
        if result is not None:
            if (url, model) != (primary_url, cfg.qwen_model):
                result.fallback_used = True
            return result
        last_error = f"model '{model}' at {url} unavailable or returned no JSON"

    return ScreenAnalysis.failed(f"Qwen pipeline: {last_error}", "qwen")
