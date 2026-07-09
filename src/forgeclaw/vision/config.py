"""Vision pipeline configuration persisted to JSON and swappable at runtime."""
from __future__ import annotations

import json
import threading
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Dict

from ..hardware import detect_hardware_snapshot

_CONFIG_PATH = Path(__file__).parent / "_vision_config.json"
_lock = threading.Lock()


_PROFILE_DEFS: Dict[str, Dict[str, Any]] = {
    "dev": {
        "label": "Dev",
        "description": "Fast local iteration with aggressive degradation when runtime is unhealthy.",
        "patch": {
            "runtime_profile": "dev",
            "primary": "paddle_minicpm",
            "fallback_enabled": True,
            "confidence_threshold": 0.40,
            "max_retries_before_fallback": 1,
            "qwen_timeout": 45,
            "minicpm_timeout": 30,
            "preflight_enabled": True,
            "preflight_context_floor": 8192,
            "preflight_max_latency_ms": 2500,
            "auto_degrade_on_preflight_fail": True,
            "force_ocr_only_on_degrade": True,
        },
    },
    "balanced": {
        "label": "Balanced",
        "description": "Default mix of quality and speed for daily ForgeClaw operation.",
        "patch": {
            "runtime_profile": "balanced",
            "primary": "qwen",
            "fallback_enabled": True,
            "confidence_threshold": 0.45,
            "max_retries_before_fallback": 2,
            "qwen_timeout": 90,
            "minicpm_timeout": 60,
            "preflight_enabled": True,
            "preflight_context_floor": 16384,
            "preflight_max_latency_ms": 4500,
            "auto_degrade_on_preflight_fail": True,
            "force_ocr_only_on_degrade": True,
        },
    },
    "max_quality": {
        "label": "Max Quality",
        "description": "Highest local quality target with larger context requirements.",
        "patch": {
            "runtime_profile": "max_quality",
            "primary": "qwen",
            "fallback_enabled": True,
            "confidence_threshold": 0.50,
            "max_retries_before_fallback": 3,
            "qwen_timeout": 120,
            "minicpm_timeout": 90,
            "preflight_enabled": True,
            "preflight_context_floor": 32768,
            "preflight_max_latency_ms": 7000,
            "auto_degrade_on_preflight_fail": True,
            "force_ocr_only_on_degrade": False,
        },
    },
    "ocr_extract": {
        "label": "OCR Extract",
        "description": "OCR97-first text extraction profile for document-heavy screens and OCR benchmarks.",
        "patch": {
            "runtime_profile": "ocr_extract",
            "primary": "ocr97",
            "preferred_pipeline": "ocr97",
            "fallback_enabled": True,
            "confidence_threshold": 0.25,
            "max_retries_before_fallback": 1,
            "min_actionable_elements": 0,
            "qwen_timeout": 120,
            "minicpm_timeout": 90,
            "preflight_enabled": True,
            "auto_degrade_on_preflight_fail": False,
            "force_ocr_only_on_degrade": False,
            "force_ocr_only_mode": True,
        },
    },
}


def get_profile_patch(name: str) -> Dict[str, Any]:
    key = str(name or "").strip().lower()
    entry = _PROFILE_DEFS.get(key)
    if not entry:
        return {}
    return dict(entry.get("patch") or {})


def list_profiles() -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for key, entry in _PROFILE_DEFS.items():
        out[key] = {
            "name": key,
            "label": str(entry.get("label") or key),
            "description": str(entry.get("description") or ""),
            "patch": dict(entry.get("patch") or {}),
        }
    return out


@dataclass
class VisionConfig:
    # Pipeline selection.
    primary: str = "qwen"  # "qwen" | "paddle_minicpm" | "ocr97"
    fallback_enabled: bool = True
    hardware_profile: str = "auto"
    preferred_pipeline: str = "auto"

    # Runtime profile + preflight.
    runtime_profile: str = "balanced"
    preflight_enabled: bool = True
    preflight_timeout_s: float = 3.5
    preflight_max_latency_ms: int = 4500
    preflight_context_floor: int = 16384
    auto_degrade_on_preflight_fail: bool = True
    force_ocr_only_on_degrade: bool = True
    force_ocr_only_mode: bool = False

    # Quality thresholds.
    confidence_threshold: float = 0.45
    max_retries_before_fallback: int = 2
    min_actionable_elements: int = 1

    # Capture strategy.
    region_first: bool = False
    capture_scale: float = 1.0

    # Logging.
    log_verbosity: str = "normal"  # "quiet" | "normal" | "verbose"

    # Qwen2.5-VL.
    qwen_model: str = "qwen2.5-vl:7b"
    qwen_timeout: int = 90
    qwen_ollama_url: str = "http://127.0.0.1:11434"
    qwen_model_chain: list = field(default_factory=lambda: ["qwen2.5-vl:3b", "qwen3-vl:8b"])
    qwen_ollama_url_chain: list = field(default_factory=list)

    # MiniCPM-V (fallback semantic layer).
    minicpm_model: str = "minicpm-v:latest"
    minicpm_timeout: int = 60
    minicpm_ollama_url: str = "http://127.0.0.1:11434"
    minicpm_model_chain: list = field(default_factory=list)
    minicpm_ollama_url_chain: list = field(default_factory=list)

    # PaddleOCR (fallback text layer).
    paddle_gpu: bool = True
    paddle_lang: str = "en"

    @property
    def fallback(self) -> str:
        if self.primary == "qwen":
            return "paddle_minicpm"
        if self.primary == "ocr97":
            return "qwen"
        return "qwen"

    @property
    def primary_label(self) -> str:
        if self.primary == "qwen":
            return "Qwen2.5-VL"
        if self.primary == "ocr97":
            return "OCR97"
        return "PaddleOCR + MiniCPM-V"

    @property
    def fallback_label(self) -> str:
        if self.primary == "qwen":
            return "PaddleOCR + MiniCPM-V"
        if self.primary == "ocr97":
            return "Qwen2.5-VL"
        return "Qwen2.5-VL"

    def swap(self) -> None:
        self.primary = self.fallback

    def apply_profile(self, name: str) -> bool:
        patch = get_profile_patch(name)
        if not patch:
            return False
        known = {f.name for f in fields(self.__class__)}
        for key, value in patch.items():
            if key in known:
                setattr(self, key, value)
        return True

    def apply_hardware_autotune(self, *, force_refresh: bool = False) -> Dict[str, Any]:
        if str(self.hardware_profile or "").strip().lower() not in {"auto", "detect"}:
            return {"applied": False, "reason": "hardware_profile_explicit"}
        snapshot = detect_hardware_snapshot(force_refresh=force_refresh)
        self.hardware_profile = str(snapshot.profile or self.hardware_profile)
        self.runtime_profile = str(snapshot.runtime_profile or self.runtime_profile)
        self.primary = "qwen" if str(snapshot.primary_pipeline or "") == "qwen" else "paddle_minicpm"
        self.force_ocr_only_mode = bool(snapshot.force_ocr_only_mode)
        self.paddle_gpu = bool(snapshot.use_paddle_gpu)
        if snapshot.ollama_primary_url:
            self.qwen_ollama_url = snapshot.ollama_primary_url
            self.minicpm_ollama_url = snapshot.ollama_primary_url
        if snapshot.ollama_urls:
            chain_urls = [url for url in snapshot.ollama_urls if url != snapshot.ollama_primary_url]
            self.qwen_ollama_url_chain = chain_urls
            self.minicpm_ollama_url_chain = chain_urls
        if snapshot.qwen_candidates:
            self.qwen_model = snapshot.qwen_candidates[0]
            self.qwen_model_chain = snapshot.qwen_candidates[1:]
        if snapshot.minicpm_candidates:
            self.minicpm_model = snapshot.minicpm_candidates[0]
            self.minicpm_model_chain = snapshot.minicpm_candidates[1:]

        if snapshot.profile == "local_gpu_large":
            self.confidence_threshold = 0.5
            self.qwen_timeout = 120
            self.minicpm_timeout = 90
            self.preflight_context_floor = 16384
            self.preflight_max_latency_ms = 7000
            self.fallback_enabled = True
        elif snapshot.profile == "local_gpu":
            self.confidence_threshold = 0.45
            self.qwen_timeout = 90
            self.minicpm_timeout = 60
            self.preflight_context_floor = 8192
            self.preflight_max_latency_ms = 5000
            self.fallback_enabled = True
        elif snapshot.profile == "cpu_ollama":
            self.confidence_threshold = 0.42
            self.qwen_timeout = 60
            self.minicpm_timeout = 45
            self.preflight_context_floor = 4096
            self.preflight_max_latency_ms = 6500
            self.fallback_enabled = True
        else:
            self.confidence_threshold = 0.4
            self.qwen_timeout = 45
            self.minicpm_timeout = 30
            self.preflight_context_floor = 2048
            self.preflight_max_latency_ms = 2500
            self.fallback_enabled = bool(snapshot.paddle_available or snapshot.qwen_candidates)

        if self.preferred_pipeline in {"qwen", "paddle_minicpm", "ocr97"}:
            self.primary = self.preferred_pipeline
        return {"applied": True, "snapshot": snapshot.to_dict()}

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "VisionConfig":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})

    def save(self) -> None:
        with _lock:
            _CONFIG_PATH.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")

    @classmethod
    def load(cls) -> "VisionConfig":
        with _lock:
            if _CONFIG_PATH.exists():
                try:
                    cfg = cls.from_dict(json.loads(_CONFIG_PATH.read_text(encoding="utf-8")))
                    cfg.apply_hardware_autotune()
                    return cfg
                except Exception:
                    pass
        cfg = cls()
        cfg.apply_hardware_autotune()
        return cfg
