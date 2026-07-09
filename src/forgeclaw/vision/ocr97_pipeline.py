"""OCR97 document-text extraction pipeline for ForgeClaw.

Bridges ocr97.dual_tool.ocr_dual() into the VisionRouter's ScreenAnalysis
contract.  Primary use-case: extracting text from document images visible on
the VM desktop (PDFs open in a browser, scanned reports, etc.).

Action-targeting is NOT provided — OCR97 is a text-extraction pipeline, not
a UI-element detector.  Callers that need click targets should use qwen or
paddle_minicpm instead.
"""
from __future__ import annotations

import sys
import time
import importlib
import os
from pathlib import Path
from typing import Any, Dict, List

from .config import VisionConfig
from .schema import ActionTarget, ScreenAnalysis, VisionElement

_ENGINEERING_ROOT = Path(__file__).resolve().parents[5]


def _import_ocr_dual():
    try:
        module = importlib.import_module("ocr97.dual_tool")
        return getattr(module, "ocr_dual")
    except Exception:
        pass
    env_src = str(os.getenv("FORGECLAW_OCR97_SRC") or "").strip()
    if env_src and Path(env_src).exists() and env_src not in sys.path:
        sys.path.insert(0, env_src)
        module = importlib.import_module("ocr97.dual_tool")
        return getattr(module, "ocr_dual")
    ocr97_src = _ENGINEERING_ROOT / "ocr97" / "src"
    if ocr97_src.exists() and str(ocr97_src) not in sys.path:
        sys.path.insert(0, str(ocr97_src))
    module = importlib.import_module("ocr97.dual_tool")
    return getattr(module, "ocr_dual")


def _bbox_from_block(block: Dict[str, Any]) -> List[int]:
    """Convert an OCR97 block bbox to [x, y, w, h].  Returns [0,0,0,0] on failure."""
    raw = block.get("bbox") or block.get("bounding_box") or block.get("bounds")
    if not raw:
        return [0, 0, 0, 0]
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        if all(isinstance(v, (int, float)) for v in raw):
            x, y, w, h = [int(v) for v in raw]
            return [x, y, w, h]
        # 4-corner format [[x1,y1],[x2,y2],[x3,y3],[x4,y4]]
        try:
            pts = [list(p) for p in raw]
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            x1, y1 = int(min(xs)), int(min(ys))
            x2, y2 = int(max(xs)), int(max(ys))
            return [x1, y1, x2 - x1, y2 - y1]
        except Exception:
            return [0, 0, 0, 0]
    return [0, 0, 0, 0]


def _blocks_to_elements(raw_result: Dict[str, Any]) -> List[VisionElement]:
    elements: List[VisionElement] = []
    blocks = raw_result.get("blocks") or []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        text = str(block.get("text") or block.get("content") or "").strip()
        if not text:
            continue
        conf_raw = block.get("confidence") or block.get("conf") or 0.0
        try:
            conf = float(conf_raw)
        except (TypeError, ValueError):
            conf = 0.8
        elements.append(
            VisionElement(
                type="text",
                label=text,
                bbox=_bbox_from_block(block),
                confidence=min(1.0, max(0.0, conf)),
                source_model="ocr97",
            )
        )
    if not elements:
        text = str(raw_result.get("text") or raw_result.get("markdown") or "").strip()
        if text:
            elements.append(
                VisionElement(
                    type="text",
                    label=text[:2000],
                    bbox=[0, 0, 0, 0],
                    confidence=0.9,
                    source_model="ocr97",
                )
            )
    return elements


def run(screenshot_path: str, intent: str, cfg: VisionConfig) -> ScreenAnalysis:
    t0 = time.time()
    path = Path(screenshot_path)
    if not path.exists():
        return ScreenAnalysis.failed(f"screenshot not found: {path}", "ocr97")
    try:
        ocr_dual = _import_ocr_dual()
    except Exception as exc:
        return ScreenAnalysis.failed(f"ocr97 import failed: {exc}", "ocr97")
    try:
        raw = ocr_dual(
            {
                "path": str(path),
                "source_path": str(path),
                "gb10_enabled": False if bool(getattr(cfg, "force_ocr_only_mode", False)) else True,
                "use_gateway": False,
                "consensus": False if bool(getattr(cfg, "force_ocr_only_mode", False)) else None,
                "route_mode": "quality_first",
            }
        )
    except Exception as exc:
        return ScreenAnalysis.failed(f"ocr97 extraction failed: {exc}", "ocr97")
    if not bool(raw.get("ok", False)) and not (raw.get("text") or raw.get("markdown") or raw.get("blocks")):
        return ScreenAnalysis.failed(f"ocr97 extraction failed: {raw.get('error') or 'empty_result'}", "ocr97")

    elements = _blocks_to_elements(raw)
    summary = str(raw.get("text") or raw.get("markdown") or "").strip()[:4000]
    inference_ms = int((time.time() - t0) * 1000)
    return ScreenAnalysis(
        elements=elements,
        screen_summary=summary,
        recommended_action_targets=[],
        source_pipeline="ocr97",
        fallback_used=False,
        inference_ms=inference_ms,
        ok=bool(summary or elements),
        error=None if (summary or elements) else "no text extracted",
        runtime_meta={
            "latency_ms": raw.get("latency_ms"),
            "latency_breakdown": dict(raw.get("latency_breakdown") or {}),
            "timing_meta": dict(raw.get("timing_meta") or {}),
            "attempts": list(raw.get("attempts") or []),
            "engine_chain": list(raw.get("engine_chain") or []),
            "fallback_reason": str(raw.get("fallback_reason") or ""),
            "selected_preprocess": str(raw.get("selected_preprocess") or ""),
            "fast_accept_applied": bool((raw.get("timing_meta") or {}).get("fast_accept_applied")),
            "fast_accept_reason": str((raw.get("timing_meta") or {}).get("fast_accept_reason") or ""),
            "second_local_engine_skipped": bool((raw.get("timing_meta") or {}).get("second_local_engine_skipped")),
            "quality": dict(raw.get("quality") or {}),
            "phase2": dict(raw.get("phase2") or {}),
        },
    )
