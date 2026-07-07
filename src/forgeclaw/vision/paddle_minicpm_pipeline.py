"""PaddleOCR + MiniCPM-V fallback pipeline.

Stage 1 — PaddleOCR: fast GPU-accelerated text extraction with bounding boxes.
Stage 2 — MiniCPM-V: receives the screenshot + OCR text and returns semantic
           interpretation, element classification, and action target reasoning.

The two models are complementary:
  - PaddleOCR is precise for text/bounding-box extraction but has no semantics
  - MiniCPM-V reasons over OCR output to assign element types and pick targets

PaddleOCR is initialised once per process and reused across calls.
"""
from __future__ import annotations

import base64
import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .schema import ActionTarget, ScreenAnalysis, VisionElement
from .config import VisionConfig


# ---------------------------------------------------------------------------
# PaddleOCR singleton
# ---------------------------------------------------------------------------

_paddle_lock = threading.Lock()
_paddle_instance: Any = None
_paddle_cfg_key: str = ""  # "gpu-en" etc. — rebuild if cfg changes


def _get_paddle(cfg: VisionConfig):
    global _paddle_instance, _paddle_cfg_key
    key = f"{cfg.paddle_gpu}-{cfg.paddle_lang}"
    with _paddle_lock:
        if _paddle_instance is None or _paddle_cfg_key != key:
            from paddleocr import PaddleOCR
            _paddle_instance = PaddleOCR(
                use_angle_cls=True,
                lang=cfg.paddle_lang,
                use_gpu=cfg.paddle_gpu,
                show_log=False,
            )
            _paddle_cfg_key = key
        return _paddle_instance


# ---------------------------------------------------------------------------
# Stage 1: PaddleOCR
# ---------------------------------------------------------------------------

def _bbox_to_xywh(pts: List[List[float]]) -> List[int]:
    """Convert PaddleOCR 4-corner bbox [[x1,y1],...] to [x,y,w,h]."""
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    x1, y1 = int(min(xs)), int(min(ys))
    x2, y2 = int(max(xs)), int(max(ys))
    return [x1, y1, max(1, x2 - x1), max(1, y2 - y1)]


def _run_paddle(screenshot_path: str, cfg: VisionConfig) -> List[Tuple[List[int], str, float]]:
    """Return list of (bbox_xywh, text, confidence) from PaddleOCR."""
    try:
        ocr = _get_paddle(cfg)
        result = ocr.ocr(screenshot_path, cls=True)
        if not result or result[0] is None:
            return []
        out = []
        for line in result[0]:
            pts, (text, conf) = line
            if not text.strip():
                continue
            out.append((_bbox_to_xywh(pts), text.strip(), float(conf)))
        return out
    except ImportError:
        return []
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Stage 2: MiniCPM-V semantic layer
# ---------------------------------------------------------------------------

def _check_minicpm(ollama_url: str, model: str) -> bool:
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


def _build_minicpm_prompt(intent: str, ocr_lines: List[str]) -> str:
    ocr_block = "\n".join(f"  - {ln}" for ln in ocr_lines[:80]) if ocr_lines else "  (none detected)"
    intent_line = f"Current intent: {intent}" if intent else "No specific intent."
    return f"""You are analysing a desktop screenshot for UI automation.

OCR extracted the following text (top to bottom, left to right):
{ocr_block}

{intent_line}

Based on what you can see in the screenshot AND the OCR text, return JSON:
{{
  "elements": [
    {{
      "type": "button|input|text|icon|checkbox|menu|link",
      "label": "<text label>",
      "bbox": [x, y, width, height],
      "confidence": 0.0
    }}
  ],
  "screen_summary": "<one-sentence description>",
  "recommended_action_targets": [
    {{
      "intent": "<what this target is for>",
      "element_label": "<label>",
      "bbox": [x, y, width, height],
      "confidence": 0.0
    }}
  ]
}}

Rules:
- Use the OCR bounding boxes to set bbox values when a label matches OCR text
- Classify each OCR item as button/input/text/link/menu/icon based on visual context
- recommended_action_targets: up to 3 best elements for the current intent
- output ONLY JSON, no explanation"""


def _call_minicpm(
    ollama_url: str, model: str, prompt: str, image_b64: str, timeout: int
) -> Optional[str]:
    try:
        import requests
        payload = {
            "model": model,
            "prompt": prompt,
            "images": [image_b64],
            "stream": False,
            "options": {"temperature": 0.0},
        }
        resp = requests.post(f"{ollama_url}/api/generate", json=payload, timeout=timeout)
        if resp.status_code != 200:
            return None
        return resp.json().get("response", "")
    except Exception:
        return None


# ---------------------------------------------------------------------------
# JSON parsing (shared with qwen pipeline logic)
# ---------------------------------------------------------------------------

def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    text = re.sub(r"```(?:json)?", "", text).strip()
    start = text.find("{")
    end = text.rfind("}") + 1
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(text[start:end])
    except json.JSONDecodeError:
        return None


def _parse_bbox(raw: Any) -> List[int]:
    if not isinstance(raw, (list, tuple)) or len(raw) < 4:
        return [0, 0, 0, 0]
    vals = [int(v) for v in raw[:4]]
    x, y, w_or_x2, h_or_y2 = vals
    if w_or_x2 > x and h_or_y2 > y and (w_or_x2 - x) > 5:
        return [x, y, w_or_x2 - x, h_or_y2 - y]
    return vals


# ---------------------------------------------------------------------------
# Merge: overlay MiniCPM element types onto OCR bboxes
# ---------------------------------------------------------------------------

def _merge(
    ocr_items: List[Tuple[List[int], str, float]],
    minicpm_data: Optional[Dict[str, Any]],
    intent: str,
) -> Tuple[List[VisionElement], List[ActionTarget], str]:
    """Combine PaddleOCR bboxes with MiniCPM semantic classification."""

    # Build OCR-only elements as baseline
    ocr_elements: Dict[str, VisionElement] = {}
    for bbox, text, conf in ocr_items:
        el = VisionElement(
            type="text",
            label=text,
            bbox=bbox,
            confidence=conf,
            source_model="paddleocr",
        )
        ocr_elements[text.lower()] = el

    elements: List[VisionElement] = []
    targets: List[ActionTarget] = []
    summary = ""

    if minicpm_data:
        summary = str(minicpm_data.get("screen_summary") or "").strip()

        # MiniCPM elements — try to match bbox from OCR when label matches
        for item in (minicpm_data.get("elements") or []):
            if not isinstance(item, dict):
                continue
            label = str(item.get("label") or "").strip()
            if not label:
                continue
            # Prefer OCR bbox when available (more accurate).
            # Try exact match first, then substring containment as fallback.
            label_lo = label.lower()
            ocr_match = ocr_elements.get(label_lo)
            if not ocr_match:
                for ocr_key, ocr_el in ocr_elements.items():
                    if label_lo in ocr_key or ocr_key in label_lo:
                        ocr_match = ocr_el
                        break
            bbox = ocr_match.bbox if ocr_match else _parse_bbox(item.get("bbox"))
            conf = float(item.get("confidence") or 0.5)
            source = "hybrid" if ocr_match else "minicpm-v"
            elements.append(VisionElement(
                type=str(item.get("type") or "text").lower(),
                label=label,
                bbox=bbox,
                confidence=conf,
                source_model=source,
            ))

        for item in (minicpm_data.get("recommended_action_targets") or []):
            if not isinstance(item, dict):
                continue
            targets.append(ActionTarget(
                intent=str(item.get("intent") or intent),
                element_label=str(item.get("element_label") or ""),
                bbox=_parse_bbox(item.get("bbox")),
                confidence=float(item.get("confidence") or 0.5),
            ))

    # If MiniCPM gave no elements, fall back to raw OCR items
    if not elements:
        for bbox, text, conf in ocr_items:
            elements.append(VisionElement(
                type="text",
                label=text,
                bbox=bbox,
                confidence=conf,
                source_model="paddleocr",
            ))

    return elements, targets, summary


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def run(screenshot_path: str, intent: str, cfg: VisionConfig) -> ScreenAnalysis:
    """Run PaddleOCR + MiniCPM-V pipeline.

    Stage 1 always runs (PaddleOCR is local/fast).
    Stage 2 (MiniCPM-V) runs if Ollama has the model; gracefully skips if not.
    """
    t0 = time.time()

    path = Path(screenshot_path)
    if not path.exists():
        return ScreenAnalysis.failed(f"screenshot not found: {path}", "paddle_minicpm")

    # Stage 1 — PaddleOCR
    ocr_items = _run_paddle(screenshot_path, cfg)

    # Stage 2 — MiniCPM-V (optional, degrades gracefully).
    if bool(getattr(cfg, "force_ocr_only_mode", False)):
        minicpm_data = None
        minicpm_fallback_used = False
    else:
        # Tries primary model, then each model in minicpm_model_chain, then chain URLs.
        minicpm_data = None
        minicpm_fallback_used = False

        primary_url = cfg.minicpm_ollama_url
        chain_models = list(cfg.minicpm_model_chain or [])
        chain_urls = list(cfg.minicpm_ollama_url_chain or [])

        minicpm_candidates: List[tuple] = [(primary_url, cfg.minicpm_model)]
        for m in chain_models:
            minicpm_candidates.append((primary_url, m))
        for url in chain_urls:
            for m in ([cfg.minicpm_model] + chain_models):
                minicpm_candidates.append((url, m))

        for cand_url, cand_model in minicpm_candidates:
            if not _check_minicpm(cand_url, cand_model):
                continue
            image_b64 = base64.b64encode(path.read_bytes()).decode("utf-8")
            ocr_lines = [text for _, text, _ in ocr_items]
            prompt = _build_minicpm_prompt(intent, ocr_lines)
            raw = _call_minicpm(cand_url, cand_model, prompt, image_b64, cfg.minicpm_timeout)
            if raw:
                minicpm_data = _extract_json(raw)
            if minicpm_data:
                if (cand_url, cand_model) != (primary_url, cfg.minicpm_model):
                    minicpm_fallback_used = True
                break

    # Merge
    elements, targets, summary = _merge(ocr_items, minicpm_data, intent)

    if not elements and not ocr_items:
        return ScreenAnalysis.failed("PaddleOCR found no text; MiniCPM-V unavailable", "paddle_minicpm")

    # Fallback summary if MiniCPM didn't run
    if not summary and ocr_items:
        sample = ", ".join(t for _, t, _ in ocr_items[:6])
        summary = f"OCR detected: {sample}"

    return ScreenAnalysis(
        elements=elements,
        screen_summary=summary,
        recommended_action_targets=targets,
        source_pipeline="paddle_minicpm",
        fallback_used=minicpm_fallback_used,
        inference_ms=int((time.time() - t0) * 1000),
        ok=True,
    )
