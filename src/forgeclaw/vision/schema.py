"""Shared output schema for all ForgeClaw vision pipelines.

Both Qwen2.5-VL and PaddleOCR+MiniCPM-V normalize their output into
ScreenAnalysis so the rest of ForgeClaw is pipeline-agnostic.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional


@dataclass
class VisionElement:
    """A detected UI element from any vision pipeline."""
    type: str           # button|input|text|icon|checkbox|menu|link
    label: str          # visible text / aria-label
    bbox: List[int]     # [x, y, width, height] in screen pixels
    confidence: float   # 0.0–1.0
    source_model: str   # "qwen2.5-vl" | "paddleocr" | "minicpm-v" | "hybrid"
    extra: Dict[str, Any] = field(default_factory=dict)

    def center(self) -> tuple[int, int]:
        x, y, w, h = self.bbox
        return x + w // 2, y + h // 2

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ActionTarget:
    """A recommended target for the current intent."""
    intent: str
    element_label: str
    bbox: List[int]     # [x, y, width, height]
    confidence: float

    def center(self) -> tuple[int, int]:
        x, y, w, h = self.bbox
        return x + w // 2, y + h // 2

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ScreenAnalysis:
    """Normalized vision output shared across all pipelines."""
    elements: List[VisionElement]
    screen_summary: str
    recommended_action_targets: List[ActionTarget]
    source_pipeline: str   # "qwen" | "paddle_minicpm" | "failed"
    fallback_used: bool
    inference_ms: int
    ok: bool = True
    error: Optional[str] = None
    runtime_meta: Dict[str, Any] = field(default_factory=dict)

    # ── Convenience ──────────────────────────────────────────────────────────

    def best_target(self) -> Optional[ActionTarget]:
        if not self.recommended_action_targets:
            return None
        return max(self.recommended_action_targets, key=lambda t: t.confidence)

    def find_by_label(self, text: str, threshold: float = 0.4) -> Optional[VisionElement]:
        """Return the highest-confidence element whose label contains text."""
        text_lo = text.lower()
        candidates = [e for e in self.elements if text_lo in e.label.lower()]
        if not candidates:
            return None
        return max(candidates, key=lambda e: e.confidence)

    @property
    def max_confidence(self) -> float:
        if not self.elements:
            return 0.0
        return max(e.confidence for e in self.elements)

    @property
    def actionable_count(self) -> int:
        return sum(1 for e in self.elements if e.type in ("button", "input", "link", "menu", "checkbox"))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "elements": [e.to_dict() for e in self.elements],
            "screen_summary": self.screen_summary,
            "recommended_action_targets": [t.to_dict() for t in self.recommended_action_targets],
            "source_pipeline": self.source_pipeline,
            "fallback_used": self.fallback_used,
            "inference_ms": self.inference_ms,
            "ok": self.ok,
            "error": self.error,
            "runtime_meta": dict(self.runtime_meta or {}),
        }

    @classmethod
    def failed(cls, error: str, pipeline: str = "unknown", fallback_used: bool = False) -> "ScreenAnalysis":
        return cls(
            elements=[],
            screen_summary="",
            recommended_action_targets=[],
            source_pipeline=pipeline,
            fallback_used=fallback_used,
            inference_ms=0,
            ok=False,
            error=error,
            runtime_meta={},
        )
