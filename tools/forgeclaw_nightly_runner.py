"""Nightly ForgeClaw benchmark + local-model edge-case runner.

Writes reports outside the repo by default, updates a bounded README block with
the latest status, and keeps the public repo free of generated artifacts.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from urllib.parse import urlparse


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
OCR97_SRC = ROOT.parent / "ocr97" / "src"
for source_root in (OCR97_SRC, SRC):
    if source_root.exists() and str(source_root) not in sys.path:
        sys.path.insert(0, str(source_root))

README_PATHS = [
    ROOT / "README.md",
    ROOT / "src" / "forgeclaw" / "PUBLIC_README.md",
]
README_START = "<!-- FORGECLAW_NIGHTLY_STATUS:START -->"
README_END = "<!-- FORGECLAW_NIGHTLY_STATUS:END -->"
DEFAULT_OUTPUT_ROOT = Path(
    os.getenv("FORGECLAW_NIGHTLY_ROOT") or (Path.home() / ".forgeclaw" / "nightly")
)
DEFAULT_REPORT_ROOT = Path(
    os.getenv("FORGECLAW_REPORT_ROOT") or (Path.home() / ".forgeclaw" / "reports")
)
DEFAULT_TESTS = [
    "tests/test_forgeclaw_vm_guest_act.py",
    "tests/test_forgeclaw_controller.py",
    "tests/test_forgeclaw_browser_workflow.py",
    "tests/test_forgeclaw_competitive_capability.py",
    "tests/test_forgeclaw_hardware.py",
    "tests/test_forgeclaw_public_release_audit.py",
]
LOCAL_ENV_CANDIDATES = [
    ROOT / ".env",
    ROOT.parent / ".env",
    ROOT.parent / "Aegis" / ".env",
    ROOT.parent / "Sky" / ".env",
]
TOKEN_ENV_KEYS = ("FORGECLAW_LOCAL_TOKEN", "AEGIS_LOCAL_TOKEN", "SKY_LOCAL_TOKEN")


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _local_label() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %I:%M %p %Z")


def _python_cmd() -> list[str]:
    if os.name == "nt":
        return ["py", "-3"]
    return [sys.executable]


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _control_base_url() -> str:
    return str(
        os.getenv("FORGECLAW_CONTROL_BASE_URL")
        or os.getenv("AEGIS_BASE_URL")
        or "http://127.0.0.1:5221"
    ).rstrip("/")


def _load_local_token() -> tuple[str, str]:
    for key in TOKEN_ENV_KEYS:
        value = str(os.getenv(key) or "").strip()
        if value:
            return value, f"env:{key}"

    candidates: list[Path] = []
    env_path = str(os.getenv("FORGECLAW_LOCAL_ENV_PATH") or "").strip()
    if env_path:
        candidates.append(Path(env_path))
    candidates.extend(LOCAL_ENV_CANDIDATES)
    seen: set[str] = set()
    for path in candidates:
        clean = str(path.resolve()) if path.exists() else str(path)
        if clean in seen:
            continue
        seen.add(clean)
        if not path.exists() or not path.is_file():
            continue
        try:
            for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = str(raw or "").strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                if key not in TOKEN_ENV_KEYS:
                    continue
                token = value.strip().strip('"').strip("'")
                if token:
                    os.environ.setdefault("FORGECLAW_LOCAL_TOKEN", token)
                    os.environ.setdefault("AEGIS_LOCAL_TOKEN", token)
                    return token, f"dotenv:{path.name}"
        except Exception:
            continue
    return "", "missing"


def _vm_headers() -> dict[str, str]:
    token, _source = _load_local_token()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Aegis-Token"] = token
        headers["X-ForgeClaw-Token"] = token
    return headers


def _truncate(text: str, limit: int = 600) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return value[:limit] + "..."


def _nightly_vision_override_model() -> str:
    return str(os.getenv("FORGECLAW_NIGHTLY_VISION_MODEL") or "").strip()


def _nightly_vision_override_url() -> str:
    return str(os.getenv("FORGECLAW_NIGHTLY_OLLAMA_URL") or "").strip()


def _nightly_vision_override_profile() -> str:
    return str(os.getenv("FORGECLAW_NIGHTLY_RUNTIME_PROFILE") or "").strip()


def _apply_nightly_vision_overrides(cfg: Any) -> Any:
    profile = _nightly_vision_override_profile()
    if profile:
        cfg.runtime_profile = profile
    model = _nightly_vision_override_model()
    if model:
        cfg.primary = "qwen"
        cfg.preferred_pipeline = "qwen"
        cfg.qwen_model = model
        cfg.qwen_model_chain = []
    url = _nightly_vision_override_url()
    if url:
        cfg.qwen_ollama_url = url
        cfg.qwen_ollama_url_chain = []
        cfg.minicpm_ollama_url = url
        cfg.minicpm_ollama_url_chain = []
    return cfg


def _retry_after_seconds(payload: dict[str, Any], *, ceiling_s: int = 180) -> int:
    try:
        raw = int(payload.get("retry_after_s") or 0)
    except Exception:
        raw = 0
    if raw <= 0:
        return 0
    return max(5, min(raw, ceiling_s))


def _vm_post(path: str, payload: dict[str, Any], *, timeout_s: int = 30) -> dict[str, Any]:
    url = f"{_control_base_url()}{path}"
    last_error: dict[str, Any] | None = None
    for attempt in range(3):
        try:
            resp = requests.post(url, json=payload, headers=_vm_headers(), timeout=timeout_s)
            body = resp.json() if resp.content else {}
            if not isinstance(body, dict):
                body = {"ok": False, "error_class": "non_json", "error_detail": _truncate(resp.text or "")}
            body.setdefault("http_status", int(resp.status_code))
            body.setdefault("attempt", attempt + 1)
            return body
        except Exception as exc:
            last_error = {
                "ok": False,
                "http_status": 0,
                "error_class": type(exc).__name__,
                "error_detail": str(exc),
                "attempt": attempt + 1,
            }
            if attempt >= 2:
                break
            time.sleep(1.0 + attempt)
    return last_error or {
        "ok": False,
        "http_status": 0,
        "error_class": "unknown",
        "error_detail": "vm_post_failed_without_exception",
        "attempt": 0,
    }


def _run_command(args: list[str], *, cwd: Path, timeout_s: int = 1800) -> dict[str, Any]:
    t0 = time.time()
    try:
        proc = subprocess.run(
            args,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "returncode": 124,
            "duration_s": round(time.time() - t0, 3),
            "stdout": str(exc.stdout or ""),
            "stderr": str(exc.stderr or ""),
            "command": args,
            "failure_class": "stage_timeout",
        }
    dt = round(time.time() - t0, 3)
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "duration_s": dt,
        "stdout": str(proc.stdout or ""),
        "stderr": str(proc.stderr or ""),
        "command": args,
    }


def _parse_pytest_stdout(text: str) -> dict[str, Any]:
    summary = {
        "passed": 0,
        "failed": 0,
        "skipped": 0,
        "errors": 0,
    }
    lowered = str(text or "").lower()
    for key in ("passed", "failed", "skipped", "errors"):
        match = re.search(rf"(\d+)\s+{key}", lowered)
        if match:
            summary[key] = int(match.group(1))
    return summary


def run_pytest_suite(py_cmd: list[str], *, output_dir: Path) -> dict[str, Any]:
    result = _run_command(py_cmd + ["-m", "pytest", *DEFAULT_TESTS, "-q"], cwd=ROOT, timeout_s=2400)
    summary = _parse_pytest_stdout(result["stdout"])
    payload = {
        "ok": result["ok"],
        "duration_s": result["duration_s"],
        "summary": summary,
        "stdout_tail": str(result["stdout"])[-4000:],
        "stderr_tail": str(result["stderr"])[-4000:],
        "tests": DEFAULT_TESTS,
        "command": result["command"],
    }
    _write_json(output_dir / "pytest_suite.json", payload)
    return payload


def run_capability_benchmark(py_cmd: list[str], *, output_dir: Path) -> dict[str, Any]:
    bench_dir = output_dir / "capability"
    cmd = py_cmd + ["tools/forgeclaw_capability_benchmark.py", "--output-dir", str(bench_dir)]
    result = _run_command(cmd, cwd=ROOT, timeout_s=900)
    score_payload: dict[str, Any] = {}
    score_path = bench_dir / "capability_score.json"
    if score_path.exists():
        score_payload = json.loads(score_path.read_text(encoding="utf-8"))
    payload = {
        "ok": result["ok"] and bool(score_payload),
        "duration_s": result["duration_s"],
        "score": score_payload.get("score"),
        "earned": score_payload.get("earned"),
        "possible": score_payload.get("possible"),
        "cases": score_payload.get("cases", []),
        "stdout_tail": str(result["stdout"])[-4000:],
        "stderr_tail": str(result["stderr"])[-4000:],
        "command": result["command"],
    }
    _write_json(output_dir / "capability_summary.json", payload)
    return payload


def _load_probe_fonts():
    from PIL import ImageFont

    font_candidates = [
        Path(os.getenv("WINDIR") or "C:/Windows") / "Fonts" / "segoeui.ttf",
        Path(os.getenv("WINDIR") or "C:/Windows") / "Fonts" / "arial.ttf",
    ]

    def _font(size: int):
        for candidate in font_candidates:
            if candidate.exists():
                try:
                    return ImageFont.truetype(str(candidate), size=size)
                except Exception:
                    continue
        return ImageFont.load_default()

    return _font(40), _font(28), _font(30)


def _make_probe_image(output_dir: Path) -> tuple[str | None, str | None]:
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None, "pillow_unavailable"

    output_dir.mkdir(parents=True, exist_ok=True)
    image_path = output_dir / "synthetic_probe.png"
    image = Image.new("RGB", (1280, 720), (246, 247, 249))
    draw = ImageDraw.Draw(image)
    title_font, body_font, button_font = _load_probe_fonts()
    draw.rounded_rectangle((90, 90, 1180, 620), radius=22, fill=(255, 255, 255), outline=(210, 214, 220), width=3)
    draw.text((140, 140), "ForgeClaw nightly probe", fill=(25, 28, 33), font=title_font)
    draw.text((140, 215), "Status: Ready", fill=(30, 98, 56), font=body_font)
    draw.text((140, 265), "Action: Continue to verification", fill=(35, 38, 44), font=body_font)
    draw.text((140, 470), "Visible labels: Continue, Cancel", fill=(55, 65, 81), font=body_font)
    draw.rounded_rectangle((140, 330, 430, 410), radius=14, fill=(37, 99, 235))
    draw.text((205, 352), "Continue", fill=(255, 255, 255), font=button_font)
    draw.rounded_rectangle((470, 330, 760, 410), radius=14, fill=(229, 231, 235))
    draw.text((573, 352), "Cancel", fill=(31, 41, 55), font=button_font)
    image.save(image_path)
    return str(image_path), None


def _make_document_probe_image(output_dir: Path) -> tuple[str | None, str | None]:
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None, "pillow_unavailable"

    output_dir.mkdir(parents=True, exist_ok=True)
    image_path = output_dir / "synthetic_document_probe.png"
    image = Image.new("RGB", (1400, 900), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    title_font, body_font, _ = _load_probe_fonts()
    draw.text((110, 95), "ForgeClaw OCR97 nightly document probe", fill=(0, 0, 0), font=title_font)
    draw.text((110, 190), "Status: READY", fill=(0, 0, 0), font=body_font)
    draw.text((110, 255), "Primary action label: CONTINUE", fill=(0, 0, 0), font=body_font)
    draw.text((110, 320), "Secondary action label: CANCEL", fill=(0, 0, 0), font=body_font)
    draw.text((110, 385), "This page exists to verify text extraction on a document-style input.", fill=(0, 0, 0), font=body_font)
    draw.text((110, 450), "Expected keywords: ForgeClaw, READY, CONTINUE, CANCEL", fill=(0, 0, 0), font=body_font)
    image.save(image_path)
    return str(image_path), None


def _summarize_analysis(result: Any) -> dict[str, Any]:
    elements = getattr(result, "elements", None) or []
    labels = []
    for item in elements[:5]:
        label = str(getattr(item, "label", "") or "").strip()
        if label:
            labels.append(label)
    return {
        "ok": bool(getattr(result, "ok", False)),
        "source_pipeline": str(getattr(result, "source_pipeline", "") or ""),
        "screen_summary": str(getattr(result, "screen_summary", "") or "").strip(),
        "elements": len(elements),
        "actionable_count": int(getattr(result, "actionable_count", 0) or 0),
        "max_confidence": float(getattr(result, "max_confidence", 0.0) or 0.0),
        "fallback_used": bool(getattr(result, "fallback_used", False)),
        "error": str(getattr(result, "error", "") or ""),
        "labels": labels,
        "runtime_meta": dict(getattr(result, "runtime_meta", {}) or {}),
    }


def _summarize_act_record(record: Any) -> dict[str, Any]:
    return {
        "ok": bool(getattr(record, "success", False)),
        "error": str(getattr(record, "error", "") or ""),
        "error_class": str(getattr(record, "error_class", "") or ""),
        "duration_ms": int(getattr(record, "duration_ms", 0) or 0),
        "transport_retry_count": int(getattr(record, "transport_retry_count", 0) or 0),
        "reconnect_attempts": int(getattr(record, "reconnect_attempts", 0) or 0),
        "reconnect_ok": bool(getattr(record, "reconnect_ok", False)),
        "raw_result": dict(getattr(record, "raw_result", {}) or {}),
    }


def _summarize_cdp_payload(raw_result: dict[str, Any]) -> dict[str, Any]:
    candidates = [
        raw_result.get("result"),
        raw_result.get("value"),
        raw_result.get("response"),
        raw_result.get("data"),
    ]
    payload = None
    for item in candidates:
        if isinstance(item, dict):
            payload = item
            break
        if isinstance(item, str) and item.strip():
            try:
                parsed = json.loads(item)
                if isinstance(parsed, dict):
                    payload = parsed
                    break
            except Exception:
                continue
    if not isinstance(payload, dict):
        return {}
    return {
        "url": str(payload.get("url") or ""),
        "title": str(payload.get("title") or ""),
        "text": _truncate(str(payload.get("text") or ""), 240),
    }


def _host_matches_target(*, observed_url: str, target_url: str) -> bool:
    observed_host = str(urlparse(str(observed_url or "")).hostname or "").strip().lower()
    target_host = str(urlparse(str(target_url or "")).hostname or "").strip().lower()
    return bool(observed_host) and bool(target_host) and observed_host == target_host


def _observation_has_visible_signal(summary: dict[str, Any]) -> bool:
    if not isinstance(summary, dict):
        return False
    if str(summary.get("screen_summary") or "").strip():
        return True
    if summary.get("labels"):
        return True
    return int(summary.get("elements") or 0) > 0


def _pytesseract_observation(image_path: str) -> dict[str, Any]:
    try:
        import pytesseract
        from PIL import Image
    except Exception as exc:
        return {
            "ok": False,
            "source_pipeline": "pytesseract",
            "screen_summary": "",
            "elements": 0,
            "actionable_count": 0,
            "max_confidence": 0.0,
            "fallback_used": True,
            "error": f"pytesseract_unavailable:{exc}",
            "labels": [],
            "runtime_meta": {},
        }
    try:
        raw_text = str(pytesseract.image_to_string(Image.open(image_path)) or "").strip()
    except Exception as exc:
        return {
            "ok": False,
            "source_pipeline": "pytesseract",
            "screen_summary": "",
            "elements": 0,
            "actionable_count": 0,
            "max_confidence": 0.0,
            "fallback_used": True,
            "error": str(exc),
            "labels": [],
            "runtime_meta": {},
        }
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    labels = lines[:5]
    summary = " | ".join(lines[:3])[:240]
    return {
        "ok": bool(lines),
        "source_pipeline": "pytesseract",
        "screen_summary": summary,
        "elements": len(lines),
        "actionable_count": 0,
        "max_confidence": 0.0,
        "fallback_used": True,
        "error": "" if lines else "no_text_extracted",
        "labels": labels,
        "runtime_meta": {"ocr_text_len": len(raw_text)},
    }


def run_live_vision_probes(*, output_dir: Path) -> dict[str, Any]:
    from forgeclaw.hardware import detect_hardware_snapshot
    from forgeclaw.vision.config import VisionConfig
    from forgeclaw.vision import ocr97_pipeline
    from forgeclaw.vision.router import VisionRouter

    snapshot = detect_hardware_snapshot(force_refresh=True)
    router = VisionRouter()
    cfg = VisionConfig.load()
    cfg.apply_profile("max_quality")
    cfg.apply_hardware_autotune(force_refresh=True)
    cfg = _apply_nightly_vision_overrides(cfg)
    router._cfg = cfg

    preflight = router.run_preflight(force_refresh=True)
    screenshot_path, screenshot_error = _make_probe_image(output_dir)
    doc_path, doc_error = _make_document_probe_image(output_dir)
    qwen_probe: dict[str, Any] = {
        "status": "skipped",
        "model": str(getattr(cfg, "qwen_model", "") or ""),
        "reason": "",
    }
    fallback_probe: dict[str, Any] = {
        "status": "skipped",
        "model": str(getattr(cfg, "minicpm_model", "") or ""),
        "reason": "",
    }

    if screenshot_error:
        qwen_probe["reason"] = screenshot_error
        fallback_probe["reason"] = screenshot_error
    else:
        explicit_qwen_model = _nightly_vision_override_model()
        if (explicit_qwen_model and snapshot.ollama_available) or (snapshot.qwen_candidates and snapshot.ollama_available):
            qwen_allowed = bool(preflight.get("ok")) or (
                bool(preflight.get("tags_ok")) and bool(preflight.get("model_ready"))
            )
            if qwen_allowed:
                t0 = time.time()
                analysis = router.analyze(str(screenshot_path), intent="Identify the Continue button", force_pipeline="qwen")
                qwen_probe = _summarize_analysis(analysis)
                qwen_probe["model"] = str(getattr(cfg, "qwen_model", "") or "")
                qwen_probe["duration_s"] = round(time.time() - t0, 3)
                labels_blob = " ".join(qwen_probe.get("labels", [])) + " " + str(qwen_probe.get("screen_summary", ""))
                qwen_probe["status"] = "passed" if qwen_probe["ok"] and "continue" in labels_blob.lower() else "failed"
                qwen_probe["preflight_reason"] = str(preflight.get("reason") or "")
                if qwen_probe["status"] != "passed" and not qwen_probe.get("reason"):
                    qwen_probe["reason"] = qwen_probe.get("error") or "continue_not_found"
            else:
                qwen_probe["status"] = "failed"
                qwen_probe["reason"] = str(preflight.get("reason") or "preflight_failed")
        else:
            qwen_probe["reason"] = "no_qwen_model_detected" if not explicit_qwen_model else "nightly_qwen_model_unavailable"

        if snapshot.ocr97_available and doc_path:
            t0 = time.time()
            analysis = ocr97_pipeline.run(str(doc_path), intent="Read visible text", cfg=cfg)
            fallback_probe = _summarize_analysis(analysis)
            fallback_probe["duration_s"] = round(time.time() - t0, 3)
            labels_blob = " ".join(fallback_probe.get("labels", [])) + " " + str(fallback_probe.get("screen_summary", ""))
            fallback_probe["status"] = "passed" if fallback_probe["ok"] and "continue" in labels_blob.lower() else "failed"
            if fallback_probe["status"] != "passed" and not fallback_probe.get("reason"):
                fallback_probe["reason"] = fallback_probe.get("error") or "continue_not_found"
        elif snapshot.ocr97_available and doc_error:
            fallback_probe["reason"] = doc_error
        else:
            fallback_ready = bool(snapshot.paddle_available or snapshot.minicpm_candidates or snapshot.pytesseract_available)
            if fallback_ready:
                t0 = time.time()
                analysis = router.analyze(str(screenshot_path), intent="Identify the Continue button", force_pipeline="paddle_minicpm")
                fallback_probe = _summarize_analysis(analysis)
                fallback_probe["duration_s"] = round(time.time() - t0, 3)
                labels_blob = " ".join(fallback_probe.get("labels", [])) + " " + str(fallback_probe.get("screen_summary", ""))
                fallback_probe["status"] = "passed" if fallback_probe["ok"] and "continue" in labels_blob.lower() else "failed"
                if fallback_probe["status"] != "passed" and not fallback_probe.get("reason"):
                    fallback_probe["reason"] = fallback_probe.get("error") or "continue_not_found"
            else:
                fallback_probe["reason"] = "no_fallback_vision_stack_detected"

    payload = {
        "ok": preflight.get("ok", False) and qwen_probe.get("status") in {"passed", "skipped"},
        "hardware": snapshot.to_dict(),
        "config": cfg.to_dict(),
        "preflight": preflight,
        "qwen_probe": qwen_probe,
        "fallback_probe": fallback_probe,
        "screenshot_file": Path(str(screenshot_path)).name if screenshot_path else "",
        "document_probe_file": Path(str(doc_path)).name if doc_path else "",
    }
    _write_json(output_dir / "live_vision_probes.json", payload)
    return payload


def _capture_vm_screenshot() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Try noVNC first, then the guest X11 capture route once."""
    attempts: list[dict[str, Any]] = []
    screenshot = _vm_post(
        "/forgeclaw/vm/screenshot",
        {"target": "direct_console", "wait_ms": 2500, "timeout_s": 22},
        timeout_s=40,
    )
    attempts.append({"method": "novnc", **dict(screenshot)})
    path = Path(str(screenshot.get("screenshot_path") or "").strip())
    if bool(screenshot.get("ok")) and path.exists():
        return screenshot, attempts
    time.sleep(2.0)
    fallback = _vm_post(
        "/forgeclaw/vm/screenshot",
        {"target": "direct_console", "prefer_x11": True, "wait_ms": 1200, "timeout_s": 25},
        timeout_s=45,
    )
    attempts.append({"method": "x11", **dict(fallback)})
    fallback_path = Path(str(fallback.get("screenshot_path") or "").strip())
    if bool(fallback.get("ok")) and fallback_path.exists():
        return fallback, attempts
    return screenshot, attempts


def run_vm_acceptance_pack(*, output_dir: Path) -> dict[str, Any]:
    from forgeclaw.act import _default_vm_browser_container, act
    from forgeclaw.contracts import StepPlan
    from forgeclaw.state import ActionKind
    from forgeclaw.vision.config import VisionConfig
    from forgeclaw.vision.router import VisionRouter
    from forgeclaw.vision.qwen_pipeline import run as qwen_run

    output_dir.mkdir(parents=True, exist_ok=True)
    token, token_source = _load_local_token()
    payload: dict[str, Any] = {
        "status": "failed",
        "ok": False,
        "auth_available": bool(token),
        "auth_source": token_source,
        "connect": {},
        "screenshot": {},
        "observation": {},
        "exec_probe": {},
        "browser_navigation": {},
        "cdp_proof": {},
        "plain_english": "",
    }
    if not token:
        payload["plain_english"] = "VM acceptance could not run because no local auth token was available for the ForgeClaw VM routes."
        _write_json(output_dir / "vm_acceptance.json", payload)
        return payload

    connect = _vm_post("/forgeclaw/vm/connect", {"timeout_s": 12}, timeout_s=20)
    payload["connect"] = {
        "ok": bool(connect.get("ok")),
        "ready": bool(connect.get("ready")),
        "mode": str(connect.get("mode") or ""),
        "mode_label": str(connect.get("mode_label") or ""),
        "error_class": str(connect.get("error_class") or ""),
        "error_detail": _truncate(str(connect.get("error_detail") or connect.get("error") or "")),
        "console_url": str(connect.get("console_url") or ""),
    }
    if not bool(connect.get("ok")):
        payload["plain_english"] = (
            "VM acceptance failed before any real task ran because the VM connect route did not come back ready."
        )
        _write_json(output_dir / "vm_acceptance.json", payload)
        return payload

    screenshot, screenshot_attempts = _capture_vm_screenshot()
    screenshot_path = Path(str(screenshot.get("screenshot_path") or "").strip())
    payload["screenshot"] = {
        "ok": bool(screenshot.get("ok")) and screenshot_path.exists(),
        "path": str(screenshot_path) if screenshot_path else "",
        "status_text": str(screenshot.get("status_text") or ""),
        "transport_ready": bool(screenshot.get("transport_ready")),
        "frame_selected": bool(screenshot.get("frame_selected")),
        "canvas_count": int(screenshot.get("canvas_count") or 0),
        "error_class": str(screenshot.get("error_class") or ""),
        "error_detail": _truncate(str(screenshot.get("error_detail") or screenshot.get("error") or "")),
        "method": str(screenshot.get("capture_backend") or screenshot.get("backend") or screenshot_attempts[-1].get("method") or ""),
        "attempts": [
            {
                "method": str(item.get("method") or ""),
                "ok": bool(item.get("ok")),
                "error_class": str(item.get("error_class") or ""),
                "error_detail": _truncate(str(item.get("error_detail") or item.get("error") or "")),
                "path": str(item.get("screenshot_path") or ""),
            }
            for item in screenshot_attempts
        ],
    }
    if not payload["screenshot"]["ok"]:
        payload["plain_english"] = (
            "VM acceptance reached the screenshot route, but it did not return a usable live screenshot file."
        )
        _write_json(output_dir / "vm_acceptance.json", payload)
        return payload

    cfg = VisionConfig.load()
    cfg.apply_profile("max_quality")
    cfg.apply_hardware_autotune(force_refresh=True)
    cfg = _apply_nightly_vision_overrides(cfg)
    t0 = time.time()
    qwen_obs = qwen_run(str(screenshot_path), "Describe what is visible in the VM and identify any obvious browser or desktop state.", cfg)
    observation = _summarize_analysis(qwen_obs)
    observation["model"] = str(getattr(cfg, "qwen_model", "") or "")
    observation["duration_s"] = round(time.time() - t0, 3)
    if observation["ok"] and not _observation_has_visible_signal(observation):
        router = VisionRouter()
        router._cfg = cfg
        t1 = time.time()
        fallback_obs = router.analyze(
            str(screenshot_path),
            intent="Describe what is visible in the VM and identify any obvious browser or desktop state.",
            force_pipeline="paddle_minicpm",
        )
        fallback_summary = _summarize_analysis(fallback_obs)
        fallback_summary["duration_s"] = round(time.time() - t1, 3)
        if fallback_summary.get("ok") and _observation_has_visible_signal(fallback_summary):
            observation = fallback_summary
            observation["model"] = str(getattr(cfg, "minicpm_model", "") or "")
            observation["fallback_used"] = True
            observation["source_pipeline"] = str(observation.get("source_pipeline") or "paddle_minicpm")
        else:
            pytesseract_summary = _pytesseract_observation(str(screenshot_path))
            if pytesseract_summary.get("ok") and _observation_has_visible_signal(pytesseract_summary):
                observation = pytesseract_summary
                observation["model"] = ""
            else:
                observation["fallback_attempt"] = {
                    "ok": bool(fallback_summary.get("ok")),
                    "source_pipeline": str(fallback_summary.get("source_pipeline") or ""),
                    "screen_summary": str(fallback_summary.get("screen_summary") or ""),
                    "labels": list(fallback_summary.get("labels") or []),
                    "error": str(fallback_summary.get("error") or ""),
                    "duration_s": float(fallback_summary.get("duration_s") or 0.0),
                }
                observation["ocr_fallback"] = {
                    "ok": bool(pytesseract_summary.get("ok")),
                    "source_pipeline": "pytesseract",
                    "screen_summary": str(pytesseract_summary.get("screen_summary") or ""),
                    "labels": list(pytesseract_summary.get("labels") or []),
                    "error": str(pytesseract_summary.get("error") or ""),
                }
    observation["status"] = "passed" if observation["ok"] and _observation_has_visible_signal(observation) else "failed"
    if observation["status"] != "passed" and not observation.get("error"):
        observation["error"] = "vm_observation_empty"
    payload["observation"] = observation

    vm_container = _default_vm_browser_container()
    vm_display = str(os.getenv("FORGECLAW_VM_BROWSER_DISPLAY") or os.getenv("AEGIS_VM_BROWSER_DISPLAY") or ":1").strip() or ":1"
    exec_probe = _vm_post(
        "/forgeclaw/vm/exec",
        {"command": "echo forgeclaw-vm-exec-ok", "container": vm_container, "display": vm_display},
        timeout_s=40,
    )
    if not bool(exec_probe.get("ok")) and str(exec_probe.get("error_class") or "") == "memory_pressure_backoff":
        wait_s = _retry_after_seconds(exec_probe)
        if wait_s > 0:
            time.sleep(wait_s)
            exec_probe = _vm_post(
                "/forgeclaw/vm/exec",
                {"command": "echo forgeclaw-vm-exec-ok", "container": vm_container, "display": vm_display},
                timeout_s=40,
            )
    exec_summary = {
        "ok": bool(exec_probe.get("ok")),
        "container": vm_container,
        "display": vm_display,
        "exit_code": int(exec_probe.get("exit_code") or 0),
        "error_class": str(exec_probe.get("error_class") or ""),
        "error_detail": _truncate(str(exec_probe.get("error_detail") or exec_probe.get("error") or "")),
        "stderr": _truncate(str(exec_probe.get("stderr") or "")),
        "stdout": _truncate(str(exec_probe.get("stdout") or "")),
        "retry_after_s": int(exec_probe.get("retry_after_s") or 0),
    }
    if "No such container" in exec_summary["stderr"]:
        exec_summary["failure_class"] = "vm_exec_container_missing"
    elif not exec_summary["ok"]:
        exec_summary["failure_class"] = exec_summary["error_class"] or "vm_exec_failed"
    else:
        exec_summary["failure_class"] = ""
    payload["exec_probe"] = exec_summary

    browser_nav: dict[str, Any] = {
        "ok": False,
        "status": "blocked",
        "reason": "",
    }
    cdp_summary: dict[str, Any] = {
        "ok": False,
        "status": "blocked",
        "reason": "",
    }
    if exec_summary["ok"]:
        target_url = str(os.getenv("FORGECLAW_VM_NIGHTLY_URL") or "https://example.com")
        nav_record = act(
            StepPlan(
                step_id="vm_nav",
                session_id="nightly_vm",
                action=ActionKind.BROWSER_NAVIGATE,
                url=target_url,
            ),
            execution_surface="vm_guest",
        )
        browser_nav = _summarize_act_record(nav_record)
        browser_nav["status"] = "passed" if browser_nav["ok"] else "failed"
        if browser_nav["ok"]:
            time.sleep(6.0)
            cdp_record = act(
                StepPlan(
                    step_id="vm_cdp",
                    session_id="nightly_vm",
                    action=ActionKind.CDP_EVAL,
                    url=target_url,
                    value='JSON.stringify({url: location.href, title: document.title, text: document.body.innerText.slice(0,200)})',
                ),
                execution_surface="vm_guest",
            )
            cdp_summary = _summarize_act_record(cdp_record)
            cdp_summary["result"] = _summarize_cdp_payload(cdp_summary["raw_result"])
            cdp_summary["target_url"] = target_url
            cdp_summary["status"] = (
                "passed"
                if cdp_summary["ok"]
                and _host_matches_target(
                    observed_url=str((cdp_summary.get("result") or {}).get("url") or ""),
                    target_url=target_url,
                )
                and bool((cdp_summary.get("result") or {}).get("title") or (cdp_summary.get("result") or {}).get("text"))
                else "failed"
            )
            if cdp_summary["status"] != "passed" and not cdp_summary.get("reason"):
                cdp_summary["reason"] = "cdp_target_mismatch_or_empty"
        else:
            cdp_summary["reason"] = "browser_navigation_failed"
    else:
        browser_nav["reason"] = exec_summary.get("failure_class") or "vm_exec_unavailable"
        cdp_summary["reason"] = browser_nav["reason"]
    payload["browser_navigation"] = browser_nav
    payload["cdp_proof"] = cdp_summary

    if payload["connect"]["ok"] and payload["screenshot"]["ok"] and observation.get("status") == "passed":
        if exec_summary["ok"] and browser_nav.get("status") == "passed" and cdp_summary.get("status") == "passed":
            payload["status"] = "passed"
            payload["ok"] = True
            payload["plain_english"] = (
                "The VM lane worked end to end: ForgeClaw connected to the VM, captured a live frame, described it with the large local model, launched a browser task inside the guest, and proved the page state through CDP."
            )
        else:
            payload["status"] = "degraded"
            payload["ok"] = True
            payload["plain_english"] = (
                "The VM lane is partly healthy: ForgeClaw connected to the VM, captured a live screenshot, and the large local model described the frame. The guest exec/browser lane is still blocked, so interactive browser acceptance could not finish."
            )
    else:
        payload["status"] = "failed"
        payload["ok"] = False
        payload["plain_english"] = (
            "The VM lane did not reach a trustworthy live-observation state, so the nightly run could not claim real-world VM acceptance."
        )

    _write_json(output_dir / "vm_acceptance.json", payload)
    return payload


def _overall_status(capability: dict[str, Any], tests: dict[str, Any], live: dict[str, Any], vm: dict[str, Any]) -> str:
    if not capability.get("ok") or not tests.get("ok"):
        return "failed"
    qwen_status = str((live.get("qwen_probe") or {}).get("status") or "")
    fallback_status = str((live.get("fallback_probe") or {}).get("status") or "")
    vm_status = str(vm.get("status") or "")
    if vm_status == "failed":
        return "failed"
    if qwen_status == "failed" or fallback_status == "failed" or vm_status == "degraded":
        return "degraded"
    return "passed"


def _update_reliability_gate(output_root: Path, summary: dict[str, Any]) -> dict[str, Any]:
    path = output_root / "acceptance_history.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except Exception:
        payload = {}
    rows = list(payload.get("runs") or [])
    passed = str(summary.get("overall_status") or "") == "passed" and str((summary.get("vm_acceptance") or {}).get("status") or "") == "passed"
    rows.append({
        "run_id": str(summary.get("run_id") or ""), "local_time": str(summary.get("local_time") or ""),
        "overall_status": str(summary.get("overall_status") or ""),
        "vm_status": str((summary.get("vm_acceptance") or {}).get("status") or ""), "passed": passed,
    })
    rows = rows[-30:]
    consecutive = 0
    for row in reversed(rows):
        if not row.get("passed"):
            break
        consecutive += 1
    gate = {"required": 3, "consecutive_passes": consecutive, "passed": consecutive >= 3, "history_path": str(path)}
    _write_json(path, {"schema_version": 1, "updated_at": _utc_stamp(), "gate": gate, "runs": rows})
    return gate


def _render_readme_block(summary: dict[str, Any]) -> str:
    qwen = summary["live"]["qwen_probe"]
    fallback = summary["live"]["fallback_probe"]
    vm = summary["vm_acceptance"]
    tests = summary["tests"]["summary"]
    capability = summary["capability"]
    hardware = summary["live"]["hardware"]
    lines = [
        README_START,
        "## Latest Nightly Status",
        "",
        f"- Last run: `{summary['local_time']}`",
        f"- Overall: `{summary['overall_status']}`",
        f"- Hardware profile: `{hardware.get('profile', 'unknown')}`",
        f"- Strongest local-model lane: `{qwen.get('status')}` via `{qwen.get('model') or 'none'}`",
        f"- Fallback vision lane: `{fallback.get('status')}` via `{fallback.get('source_pipeline') or fallback.get('model') or 'none'}`",
        f"- VM real-world lane: `{vm.get('status')}`",
        f"- Consecutive unattended acceptance: `{(summary.get('reliability_gate') or {}).get('consecutive_passes', 0)}/3`",
        f"- Capability benchmark: `{capability.get('score', 0)}/100`",
        f"- Contract and edge-case suite: `{tests.get('passed', 0)} passed`, `{tests.get('failed', 0)} failed`, `{tests.get('skipped', 0)} skipped`",
        f"- Local report id: `{summary['run_id']}`",
        "",
        "Nightly artifacts are written outside the repo to the configured `FORGECLAW_NIGHTLY_ROOT`.",
        README_END,
    ]
    return "\n".join(lines)


def update_readme_files(summary: dict[str, Any]) -> list[str]:
    block = _render_readme_block(summary)
    updated: list[str] = []
    pattern = re.compile(
        rf"{re.escape(README_START)}.*?{re.escape(README_END)}",
        flags=re.DOTALL,
    )
    for path in README_PATHS:
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        if README_START in text and README_END in text:
            text = pattern.sub(block, text, count=1)
        else:
            text = text.rstrip() + "\n\n" + block + "\n"
        path.write_text(text, encoding="utf-8")
        updated.append(str(path))
    return updated


def write_markdown_report(path: Path, payload: dict[str, Any]) -> None:
    cap = payload["capability"]
    tests = payload["tests"]
    live = payload["live"]
    vm = payload["vm_acceptance"]
    qwen = live["qwen_probe"]
    fallback = live["fallback_probe"]
    lines = [
        "# ForgeClaw Nightly Report",
        "",
        f"- Run id: `{payload['run_id']}`",
        f"- Local time: `{payload['local_time']}`",
        f"- Overall: `{payload['overall_status']}`",
        "",
        "## Hardware",
        "",
        f"- Profile: `{live['hardware'].get('profile', 'unknown')}`",
        f"- GPU: `{live['hardware'].get('gpu_name', '') or 'none'}`",
        f"- VRAM MB: `{live['hardware'].get('vram_mb', 0)}`",
        f"- Ollama available: `{live['hardware'].get('ollama_available', False)}`",
        "",
        "## Capability Benchmark",
        "",
        f"- Score: `{cap.get('score', 0)}/100`",
        f"- Cases passed: `{sum(1 for row in cap.get('cases', []) if row.get('earned') == row.get('points'))}/{len(cap.get('cases', []))}`",
        "",
        "## Contract And Edge-Case Suite",
        "",
        f"- Passed: `{tests['summary'].get('passed', 0)}`",
        f"- Failed: `{tests['summary'].get('failed', 0)}`",
        f"- Skipped: `{tests['summary'].get('skipped', 0)}`",
        f"- Duration: `{tests.get('duration_s', 0)}s`",
        "",
        "## Live Vision Probes",
        "",
        f"- Preflight: `{live['preflight'].get('reason', 'unknown')}`",
        f"- Strongest local-model lane: `{qwen.get('status')}` ({qwen.get('model') or 'none'})",
        f"- Fallback lane: `{fallback.get('status')}` ({fallback.get('source_pipeline') or fallback.get('model') or 'none'})",
        "",
        "## VM Acceptance",
        "",
        f"- Status: `{vm.get('status', 'unknown')}`",
        f"- Auth source: `{vm.get('auth_source', 'unknown')}`",
        f"- Connect: `{(vm.get('connect') or {}).get('ok', False)}`",
        f"- Screenshot: `{(vm.get('screenshot') or {}).get('ok', False)}`",
        f"- Observation: `{(vm.get('observation') or {}).get('status', 'unknown')}`",
        f"- Guest exec: `{(vm.get('exec_probe') or {}).get('ok', False)}`",
        f"- Browser navigation: `{(vm.get('browser_navigation') or {}).get('status', 'unknown')}`",
        f"- CDP proof: `{(vm.get('cdp_proof') or {}).get('status', 'unknown')}`",
        "",
        "## Plain-English Result",
        "",
        (
            f"ForgeClaw nightly finished `{payload['overall_status']}`. "
            f"The public capability benchmark scored {cap.get('score', 0)}/100. "
            f"The repo test suite reported {tests['summary'].get('passed', 0)} passing tests and "
            f"{tests['summary'].get('failed', 0)} failures. "
            f"The strongest local-model lane was `{qwen.get('status')}` and the fallback lane was "
            f"`{fallback.get('status')}`. "
            f"The VM real-world lane was `{vm.get('status')}`."
        ),
        "",
        str(vm.get("plain_english") or ""),
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


def _failed_live_stage(result: dict[str, Any]) -> dict[str, Any]:
    detail = _truncate(str(result.get("stderr") or result.get("stdout") or "stage process terminated"), 1000)
    return {
        "ok": False,
        "hardware": {"profile": "unknown"},
        "config": {},
        "preflight": {"ok": False, "reason": "isolated_stage_failed"},
        "qwen_probe": {"status": "failed", "model": "", "reason": "isolated_stage_failed"},
        "fallback_probe": {"status": "failed", "model": "", "reason": "isolated_stage_failed"},
        "failure_class": "native_stage_crash" if int(result.get("returncode") or 0) not in {0, 1, 124} else "stage_failed",
        "returncode": int(result.get("returncode") or 0),
        "error_detail": detail,
    }


def _failed_vm_stage(result: dict[str, Any]) -> dict[str, Any]:
    detail = _truncate(str(result.get("stderr") or result.get("stdout") or "stage process terminated"), 1000)
    return {
        "status": "failed", "ok": False, "connect": {}, "screenshot": {}, "observation": {},
        "exec_probe": {}, "browser_navigation": {}, "cdp_proof": {},
        "failure_class": "native_stage_crash" if int(result.get("returncode") or 0) not in {0, 1, 124} else "stage_failed",
        "returncode": int(result.get("returncode") or 0),
        "plain_english": f"The isolated VM stage failed, but the nightly controller remained alive and wrote this terminal report. {detail}",
    }


def _run_isolated_stage(stage: str, *, run_dir: Path) -> dict[str, Any]:
    filename = "live_vision_probes.json" if stage == "live" else "vm_acceptance.json"
    result = _run_command(
        _python_cmd() + [str(Path(__file__).resolve()), "--stage", stage, "--stage-output-dir", str(run_dir)],
        cwd=ROOT,
        timeout_s=1800 if stage == "live" else 1200,
    )
    path = run_dir / filename
    if path.exists():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                payload["isolated_process"] = {
                    "returncode": int(result.get("returncode") or 0),
                    "duration_s": float(result.get("duration_s") or 0.0),
                }
                return payload
        except Exception:
            pass
    return _failed_live_stage(result) if stage == "live" else _failed_vm_stage(result)


def run_nightly(*, output_root: Path, update_readme: bool) -> dict[str, Any]:
    run_id = f"forgeclaw-nightly-{_utc_stamp()}"
    run_dir = output_root / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    py_cmd = _python_cmd()
    capability = run_capability_benchmark(py_cmd, output_dir=run_dir)
    tests = run_pytest_suite(py_cmd, output_dir=run_dir)
    live = _run_isolated_stage("live", run_dir=run_dir)
    vm_acceptance = _run_isolated_stage("vm", run_dir=run_dir)
    summary = {
        "ok": True,
        "run_id": run_id,
        "local_time": _local_label(),
        "overall_status": _overall_status(capability, tests, live, vm_acceptance),
        "capability": capability,
        "tests": tests,
        "live": live,
        "vm_acceptance": vm_acceptance,
        "readme_updated": [],
    }
    summary["reliability_gate"] = _update_reliability_gate(output_root, summary)
    if update_readme:
        summary["readme_updated"] = update_readme_files(summary)
    write_markdown_report(run_dir / "nightly_report.md", summary)
    _write_json(run_dir / "nightly_summary.json", summary)
    _write_json(output_root / "latest_status.json", summary)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Run ForgeClaw nightly edge-case and local-model checks")
    parser.add_argument("--output-root", default=str(DEFAULT_OUTPUT_ROOT), help="directory for nightly reports")
    parser.add_argument("--update-readme", action="store_true", help="refresh the latest nightly block in README files")
    parser.add_argument("--stage", choices=["live", "vm"], default="", help=argparse.SUPPRESS)
    parser.add_argument("--stage-output-dir", default="", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.stage:
        output_dir = Path(args.stage_output_dir or DEFAULT_OUTPUT_ROOT)
        result = run_live_vision_probes(output_dir=output_dir) if args.stage == "live" else run_vm_acceptance_pack(output_dir=output_dir)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result.get("ok") else 1
    result = run_nightly(output_root=Path(args.output_root), update_readme=bool(args.update_readme))
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["overall_status"] in {"passed", "degraded"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
