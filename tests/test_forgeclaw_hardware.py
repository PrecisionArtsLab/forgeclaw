from __future__ import annotations

import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from forgeclaw.hardware import HardwareSnapshot
from forgeclaw.vision.config import VisionConfig
from forgeclaw.vision.router import VisionRouter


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


def test_vision_preflight_allows_unknown_context_for_reachable_qwen(monkeypatch):
    snapshot = HardwareSnapshot(
        profile="local_gpu_large",
        has_gpu=True,
        gpu_name="GB10 Test",
        vram_mb=96000,
        ollama_available=True,
        ollama_primary_url="http://127.0.0.1:11434",
        ollama_urls=["http://127.0.0.1:11434"],
        available_models=["qwen3-vl:32b"],
        qwen_candidates=["qwen3-vl:32b"],
        minicpm_candidates=[],
        paddle_available=True,
        pytesseract_available=True,
        ocr97_available=True,
        use_paddle_gpu=True,
        runtime_profile="max_quality",
        primary_pipeline="qwen",
        force_ocr_only_mode=False,
        reasons=["large_local_gpu_detected"],
    )
    monkeypatch.setattr("forgeclaw.vision.config.detect_hardware_snapshot", lambda force_refresh=False: snapshot)
    monkeypatch.setattr("forgeclaw.vision.router.detect_hardware_snapshot", lambda force_refresh=False: snapshot)

    class FakeResponse:
        def __init__(self, status_code=200, payload=None):
            self.status_code = status_code
            self._payload = payload or {}

        def json(self):
            return self._payload

    def fake_get(url, timeout=0):
        assert url.endswith("/api/tags")
        time.sleep(0.002)
        return FakeResponse(payload={"models": [{"name": "qwen3-vl:32b"}]})

    def fake_post(url, json=None, timeout=0):
        assert url.endswith("/api/show")
        return FakeResponse(payload={"model_info": {}})

    import requests

    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr(requests, "post", fake_post)
    router = VisionRouter()
    router._cfg = VisionConfig()

    result = router.run_preflight(force_refresh=True)

    assert result["ok"] is True
    assert result["context_window"] == 0
    assert result["context_ok"] is True
    assert result["reason"] == "context_unknown_allowed"
    assert result["degrade_recommended"] is False
