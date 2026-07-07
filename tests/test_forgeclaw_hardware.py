from __future__ import annotations

import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from forgeclaw.hardware import HardwareSnapshot
from forgeclaw.vision.config import VisionConfig


def test_hardware_autotune_prefers_cpu_portable_when_no_gpu_or_models(monkeypatch):
    snapshot = HardwareSnapshot(
        profile="cpu_portable",
        has_gpu=False,
        runtime_profile="dev",
        primary_pipeline="paddle_minicpm",
        qwen_candidates=[],
        minicpm_candidates=[],
        paddle_available=False,
        pytesseract_available=True,
        ocr97_available=False,
        use_paddle_gpu=False,
        force_ocr_only_mode=True,
        reasons=["cpu_only_portable_mode"],
    )
    monkeypatch.setattr("forgeclaw.vision.config.detect_hardware_snapshot", lambda force_refresh=False: snapshot)
    cfg = VisionConfig()

    result = cfg.apply_hardware_autotune()

    assert result["applied"] is True
    assert cfg.hardware_profile == "cpu_portable"
    assert cfg.primary == "paddle_minicpm"
    assert cfg.force_ocr_only_mode is True
    assert cfg.runtime_profile == "dev"


def test_hardware_autotune_prefers_available_qwen_on_local_gpu(monkeypatch):
    snapshot = HardwareSnapshot(
        profile="local_gpu",
        has_gpu=True,
        gpu_name="RTX Test",
        vram_mb=16384,
        ollama_available=True,
        ollama_primary_url="http://127.0.0.1:11434",
        ollama_urls=["http://127.0.0.1:11434"],
        available_models=["qwen2.5-vl:7b", "qwen3-vl:8b", "minicpm-v:latest"],
        qwen_candidates=["qwen2.5-vl:7b", "qwen3-vl:8b"],
        minicpm_candidates=["minicpm-v:latest"],
        paddle_available=True,
        pytesseract_available=True,
        ocr97_available=True,
        use_paddle_gpu=True,
        runtime_profile="balanced",
        primary_pipeline="qwen",
        force_ocr_only_mode=False,
        reasons=["local_gpu_detected"],
    )
    monkeypatch.setattr("forgeclaw.vision.config.detect_hardware_snapshot", lambda force_refresh=False: snapshot)
    cfg = VisionConfig()

    result = cfg.apply_hardware_autotune()

    assert result["applied"] is True
    assert cfg.hardware_profile == "local_gpu"
    assert cfg.primary == "qwen"
    assert cfg.qwen_model == "qwen2.5-vl:7b"
    assert cfg.qwen_model_chain == ["qwen3-vl:8b"]
    assert cfg.minicpm_model == "minicpm-v:latest"
    assert cfg.paddle_gpu is True
