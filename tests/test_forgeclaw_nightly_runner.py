from __future__ import annotations

import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import forgeclaw_nightly_runner as mod


def test_render_readme_block_contains_core_fields():
    block = mod._render_readme_block(
        {
            "run_id": "forgeclaw-nightly-20260708T000000Z",
            "local_time": "2026-07-08 08:00 PM CDT",
            "overall_status": "passed",
            "capability": {"score": 100},
            "tests": {"summary": {"passed": 29, "failed": 0, "skipped": 0}},
            "live": {
                "hardware": {"profile": "local_gpu_large"},
                "qwen_probe": {"status": "passed", "model": "qwen3-vl:8b"},
                "fallback_probe": {"status": "passed", "source_pipeline": "paddle_minicpm"},
            },
            "vm_acceptance": {"status": "passed"},
        }
    )
    assert mod.README_START in block
    assert mod.README_END in block
    assert "Strongest local-model lane" in block
    assert "VM real-world lane" in block
    assert "`100/100`" in block


def test_update_readme_files_replaces_existing_block(tmp_path, monkeypatch):
    readme = tmp_path / "README.md"
    public_readme = tmp_path / "PUBLIC_README.md"
    original = (
        "# ForgeClaw\n\n"
        f"{mod.README_START}\nold\n{mod.README_END}\n"
    )
    readme.write_text(original, encoding="utf-8")
    public_readme.write_text(original, encoding="utf-8")
    monkeypatch.setattr(mod, "README_PATHS", [readme, public_readme])
    updated = mod.update_readme_files(
        {
            "run_id": "forgeclaw-nightly-20260708T000000Z",
            "local_time": "2026-07-08 08:00 PM CDT",
            "overall_status": "degraded",
            "capability": {"score": 100},
            "tests": {"summary": {"passed": 29, "failed": 0, "skipped": 0}},
            "live": {
                "hardware": {"profile": "local_gpu_large"},
                "qwen_probe": {"status": "failed", "model": "qwen3-vl:8b"},
                "fallback_probe": {"status": "passed", "source_pipeline": "paddle_minicpm"},
            },
            "vm_acceptance": {"status": "degraded"},
        }
    )
    assert len(updated) == 2
    text = readme.read_text(encoding="utf-8")
    assert "old" not in text
    assert "degraded" in text


def test_apply_nightly_vision_overrides_honors_explicit_model(monkeypatch):
    class DummyCfg:
        def __init__(self):
            self.primary = "paddle_minicpm"
            self.preferred_pipeline = "auto"
            self.qwen_model = "qwen3-vl:32b"
            self.qwen_model_chain = ["other"]
            self.qwen_ollama_url = "http://old"
            self.qwen_ollama_url_chain = ["http://old2"]
            self.minicpm_ollama_url = "http://old"
            self.minicpm_ollama_url_chain = ["http://old2"]
            self.runtime_profile = "max_quality"

    monkeypatch.setenv("FORGECLAW_NIGHTLY_VISION_MODEL", "gemma3:12b")
    monkeypatch.setenv("FORGECLAW_NIGHTLY_OLLAMA_URL", "http://127.0.0.1:11434")
    monkeypatch.setenv("FORGECLAW_NIGHTLY_RUNTIME_PROFILE", "balanced")

    cfg = mod._apply_nightly_vision_overrides(DummyCfg())

    assert cfg.primary == "qwen"
    assert cfg.preferred_pipeline == "qwen"
    assert cfg.qwen_model == "gemma3:12b"
    assert cfg.qwen_model_chain == []
    assert cfg.qwen_ollama_url == "http://127.0.0.1:11434"
    assert cfg.qwen_ollama_url_chain == []
    assert cfg.minicpm_ollama_url == "http://127.0.0.1:11434"
    assert cfg.runtime_profile == "balanced"


def test_host_matches_target_requires_same_hostname():
    assert mod._host_matches_target(
        observed_url="https://example.com/",
        target_url="https://example.com",
    ) is True
    assert mod._host_matches_target(
        observed_url="chrome://new-tab-page/",
        target_url="https://example.com",
    ) is False


def test_observation_has_visible_signal_accepts_summary_or_labels():
    assert mod._observation_has_visible_signal({"screen_summary": "Chrome on Example Domain"}) is True
    assert mod._observation_has_visible_signal({"labels": ["Search"]}) is True
    assert mod._observation_has_visible_signal({"elements": 2}) is True
    assert mod._observation_has_visible_signal({"screen_summary": "", "labels": [], "elements": 0}) is False


def test_vm_screenshot_falls_back_to_x11(tmp_path, monkeypatch):
    shot = tmp_path / "x11.png"
    shot.write_bytes(b"png")
    calls = []

    def fake_post(path, payload, timeout_s):
        calls.append(dict(payload))
        if payload.get("prefer_x11"):
            return {"ok": True, "screenshot_path": str(shot), "capture_backend": "x11"}
        return {"ok": False, "error_class": "vm_console_not_live", "screenshot_path": ""}

    monkeypatch.setattr(mod, "_vm_post", fake_post)
    monkeypatch.setattr(mod.time, "sleep", lambda _seconds: None)
    result, attempts = mod._capture_vm_screenshot()

    assert result["ok"] is True
    assert result["screenshot_path"] == str(shot)
    assert [row["method"] for row in attempts] == ["novnc", "x11"]
    assert calls[1]["prefer_x11"] is True


def test_isolated_stage_crash_becomes_terminal_payload(tmp_path, monkeypatch):
    monkeypatch.setattr(
        mod,
        "_run_command",
        lambda *args, **kwargs: {"ok": False, "returncode": 3221226505, "duration_s": 1.0, "stderr": "native crash", "stdout": ""},
    )

    result = mod._run_isolated_stage("live", run_dir=tmp_path)

    assert result["ok"] is False
    assert result["failure_class"] == "native_stage_crash"
    assert result["qwen_probe"]["status"] == "failed"


def test_reliability_gate_requires_three_consecutive_passes(tmp_path):
    for index in range(3):
        gate = mod._update_reliability_gate(
            tmp_path,
            {"run_id": f"run_{index}", "local_time": "now", "overall_status": "passed", "vm_acceptance": {"status": "passed"}},
        )
    assert gate["consecutive_passes"] == 3
    assert gate["passed"] is True

    reset = mod._update_reliability_gate(
        tmp_path,
        {"run_id": "failed", "local_time": "now", "overall_status": "failed", "vm_acceptance": {"status": "failed"}},
    )
    assert reset["consecutive_passes"] == 0
