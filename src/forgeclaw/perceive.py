"""ForgeClaw FC1 — Perceive phase.

Captures a desktop screenshot then routes it through the dual-model vision
pipeline (Qwen2.5-VL primary / PaddleOCR+MiniCPM-V fallback) via the
VisionRouter.  Falls back to legacy Tesseract OCR if neither vision model is
available, preserving full backwards compatibility.

Returns a PerceiveResult whose elements and state_keys are populated from
whichever pipeline succeeded.
"""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from typing import Optional
import requests

from .auth import forgeclaw_auth_headers
from .contracts import PerceiveResult, UIElement, PerceptionAdapter
from .state import ClawStep


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Screen capture
# ---------------------------------------------------------------------------

def _capture_pil():
    try:
        import mss
        from PIL import Image
        with mss.mss() as sct:
            raw = sct.grab(sct.monitors[0])
            return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    except Exception:
        return None


def _control_base_url() -> str:
    return str(
        os.getenv("FORGECLAW_CONTROL_BASE_URL")
        or os.getenv("AEGIS_BASE_URL")
        or "http://127.0.0.1:5221"
    ).rstrip("/")


def _capture_vm_guest_pil():
    """Capture the isolated VM framebuffer via Aegis, never the host desktop."""
    try:
        from PIL import Image
        base = _control_base_url()

        # Ensure guest transport is healthy before capture; this keeps VM runs from
        # degrading into host-screen OCR when noVNC briefly flaps.
        try:
            _ = requests.post(
                f"{base}/forgeclaw/vm/connect",
                json={"timeout_s": 12},
                headers=forgeclaw_auth_headers(include_json=True),
                timeout=14,
            )
        except Exception:
            pass

        waits = (1200, 2200, 3400)
        last_body: dict = {"ok": False, "error": "vm_screenshot_unavailable"}
        for wait_ms in waits:
            resp = requests.post(
                f"{base}/forgeclaw/vm/screenshot",
                json={"target": "direct_console", "wait_ms": wait_ms, "timeout_s": 18},
                headers=forgeclaw_auth_headers(include_json=True),
                timeout=25,
            )
            body = resp.json() if resp.content else {}
            last_body = body if isinstance(body, dict) else {"ok": False, "error": "vm_screenshot_invalid_response"}
            if resp.status_code >= 400 or not last_body.get("ok"):
                time.sleep(0.2)
                continue
            path = str(last_body.get("screenshot_path") or "").strip()
            if path and os.path.exists(path):
                status_text = str(last_body.get("status_text") or "")
                canvas_count = int(last_body.get("canvas_count") or 0)
                overlay_hint = _vm_overlay_only_text(status_text) or _vm_has_disconnect_markers(status_text)
                frame_freshness = "unknown"
                if overlay_hint and canvas_count > 0:
                    try:
                        # Degraded-mode quick re-sample: detect stale frame vs progressing frame.
                        time.sleep(0.22)
                        resp2 = requests.post(
                            f"{base}/forgeclaw/vm/screenshot",
                            json={"target": "direct_console", "wait_ms": 250, "timeout_s": 10},
                            headers=forgeclaw_auth_headers(include_json=True),
                            timeout=14,
                        )
                        body2 = resp2.json() if resp2.content else {}
                        if isinstance(body2, dict) and bool(body2.get("ok")):
                            path2 = str(body2.get("screenshot_path") or "").strip()
                            hash1 = _vm_frame_hash(path)
                            hash2 = _vm_frame_hash(path2)
                            status2 = str(body2.get("status_text") or "")
                            if hash1 and hash2 and hash1 == hash2 and status_text.strip().lower() == status2.strip().lower():
                                frame_freshness = "stale"
                            else:
                                frame_freshness = "fresh"
                    except Exception:
                        frame_freshness = "unknown"
                last_body["vm_frame_freshness"] = frame_freshness
                return Image.open(path).convert("RGB"), path, last_body
            last_body["error"] = last_body.get("error") or "vm_screenshot_path_missing"
            time.sleep(0.2)
        last_body["vm_frame_freshness"] = str(last_body.get("vm_frame_freshness") or "unknown")
        return None, str(last_body.get("screenshot_path") or "").strip(), last_body
    except Exception as exc:
        return None, "", {"ok": False, "error": f"vm_screenshot_error:{exc}"}


def _vm_overlay_only_text(raw_text: str) -> bool:
    text = re.sub(r"\s+", " ", str(raw_text or "").strip().lower())
    if not text:
        return True
    overlay_markers = (
        "live",
        "port 6080",
        "connecting",
        "disconnected",
        "retrying",
        "auth failed",
    )
    if not any(tok in text for tok in overlay_markers):
        return False
    productive_markers = (
        "explorer",
        "terminal",
        "walkthrough",
        "search",
        "sessions",
        "welcome",
        "start",
        "file",
    )
    return not any(tok in text for tok in productive_markers)


_VM_DISCONNECT_MARKERS = (
    "disconnected",
    "retrying",
    "unable to connect",
    "connection lost",
    "no route to host",
    "auth failed",
)


def _vm_has_disconnect_markers(text: str) -> bool:
    lower = re.sub(r"\s+", " ", str(text or "").strip().lower())
    return any(marker in lower for marker in _VM_DISCONNECT_MARKERS)


def _vm_frame_hash(path: str) -> str:
    try:
        p = str(path or "").strip()
        if not p or not os.path.exists(p):
            return ""
        with open(p, "rb") as fh:
            return hashlib.sha1(fh.read()).hexdigest()[:16]
    except Exception:
        return ""


_CAPTCHA_TOKENS = frozenset({
    "captcha", "verify you are human", "i'm not a robot", "not a robot",
    "recaptcha", "hcaptcha", "prove you're human", "security check", "challenge",
    "select all images", "select all squares",
})
_CAPTCHA_GRID_TOKENS = frozenset({"traffic light", "crosswalk", "fire hydrant", "bus", "bicycle", "motorcycle", "car", "stair"})
_CAPTCHA_TEXT_TOKENS = frozenset({"type the", "enter the characters", "enter the text", "distorted"})


def _detect_captcha_in_result(result) -> None:
    """Set captcha_* state_keys if a CAPTCHA challenge is detected on screen."""
    text = " ".join([
        str(result.state_keys.get("screen_summary") or ""),
        str(result.ocr_text or ""),
        " ".join(str(getattr(el, "label", "") or "") for el in (result.elements or [])),
    ]).lower()
    if not any(tok in text for tok in _CAPTCHA_TOKENS):
        return
    kind = "captcha_gate"
    if any(t in text for t in _CAPTCHA_GRID_TOKENS):
        kind = "captcha_escalated"
    elif "checkbox" in text or "not a robot" in text:
        kind = "captcha_checkbox"
    elif any(t in text for t in _CAPTCHA_TEXT_TOKENS):
        kind = "captcha_text"
    provider = "unknown"
    if "recaptcha" in text:
        provider = "google_recaptcha"
    elif "hcaptcha" in text:
        provider = "hcaptcha"
    elif "cloudflare" in text or "turnstile" in text:
        provider = "cloudflare_turnstile"
    result.state_keys["captcha_detected"] = "true"
    result.state_keys["captcha_kind"] = kind
    result.state_keys["captcha_provider"] = provider


def _classify_vm_transport_state(*, vm_state: dict, overlay_only: bool) -> tuple[str, str, str]:
    """Return (transport_state, degrade_reason, frame_freshness)."""
    state = vm_state if isinstance(vm_state, dict) else {}
    status_text = str(state.get("status_text") or "")
    frame_freshness = str(state.get("vm_frame_freshness") or "").strip().lower() or "unknown"
    has_canvas = int(state.get("canvas_count") or 0) > 0
    has_disconnect = _vm_has_disconnect_markers(status_text)
    if has_disconnect and not has_canvas:
        return "degraded_disconnected", "disconnect_markers_no_canvas", frame_freshness
    if has_disconnect:
        return "degraded_disconnected", "disconnect_markers", frame_freshness
    if overlay_only and frame_freshness == "stale":
        return "degraded_overlay", "overlay_frame_stale", frame_freshness
    if overlay_only:
        return "degraded_overlay", "overlay_detected", frame_freshness
    return "healthy", "", frame_freshness


def _save_screenshot(pil_img, save_dir: Optional[str], step_id: str) -> str:
    if save_dir:
        os.makedirs(save_dir, exist_ok=True)
        path = os.path.join(save_dir, f"{step_id}_perceive.jpg")
    else:
        fd, path = tempfile.mkstemp(suffix=".jpg", prefix="fc_p_")
        os.close(fd)
    pil_img.save(path, "JPEG", quality=75)
    return path


# ---------------------------------------------------------------------------
# Active window helper
# ---------------------------------------------------------------------------

def _active_window() -> str:
    try:
        import ctypes
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        n = ctypes.windll.user32.GetWindowTextLengthW(hwnd) + 1
        buf = ctypes.create_unicode_buffer(n)
        ctypes.windll.user32.GetWindowTextW(hwnd, buf, n)
        return buf.value
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Legacy Tesseract fallback (used when both vision pipelines are unavailable)
# ---------------------------------------------------------------------------

_TESS_CFG = "--psm 11"  # sparse text — best for UI screens with scattered labels/buttons

def _tesseract_fallback(pil_img, ss_path: str, step: ClawStep) -> PerceiveResult:
    try:
        import pytesseract
        text = pytesseract.image_to_string(pil_img, config=_TESS_CFG)
        data = pytesseract.image_to_data(pil_img, output_type=pytesseract.Output.DICT, config=_TESS_CFG)
    except Exception:
        text, data = "", {}

    lines = [l.strip() for l in text.splitlines() if l.strip()]
    state_keys: dict = {f"ocr_{i}": ln for i, ln in enumerate(lines[:80])}

    elements = []
    if data.get("text"):
        seen: set = set()
        for i, word in enumerate(data["text"]):
            if not word.strip() or word in seen:
                continue
            conf = data.get("conf", [])[i] if i < len(data.get("conf", [])) else -1
            if int(conf) > 60:
                seen.add(word)
                elements.append(UIElement(
                    key=f"ocr_{i}", kind="label", label=word,
                    bounds={
                        "x": data["left"][i], "y": data["top"][i],
                        "w": data["width"][i], "h": data["height"][i],
                    },
                ))

    window_title = _active_window()
    if window_title:
        state_keys["window_title"] = window_title

    return PerceiveResult(
        step_id=step.step_id, session_id=step.session_id,
        captured_utc=_iso_now(),
        active_window_title=window_title,
        elements=elements[:200],
        ocr_text=text,
        state_keys=state_keys,
        adapter_used=PerceptionAdapter.OCR,
        confidence=0.5,
        screenshot_path=ss_path,
    )


# ---------------------------------------------------------------------------
# Vision pipeline perception
# ---------------------------------------------------------------------------

def _vision_perceive(ss_path: str, step: ClawStep, goal: str) -> Optional[PerceiveResult]:
    """Run the dual-model vision pipeline.  Returns None on hard failure."""
    try:
        from .vision.router import get_router
        router = get_router()
        analysis = router.analyze(ss_path, intent=goal)

        if not analysis.ok and not analysis.elements:
            return None

        window_title = _active_window()
        state_keys: dict = {}

        # Populate state_keys from elements so the verifier can diff snapshots
        for i, el in enumerate(analysis.elements[:80]):
            state_keys[f"el_{i}_label"] = el.label
            state_keys[f"el_{i}_type"] = el.type

        if window_title:
            state_keys["window_title"] = window_title
        if analysis.screen_summary:
            state_keys["screen_summary"] = analysis.screen_summary[:200]

        # Map VisionElement → UIElement (contracts schema)
        ui_elements = []
        for i, el in enumerate(analysis.elements[:200]):
            x, y, w, h = el.bbox if len(el.bbox) >= 4 else [0, 0, 0, 0]
            ui_elements.append(UIElement(
                key=f"vis_{i}",
                kind=el.type,
                label=el.label,
                bounds={"x": x, "y": y, "w": w, "h": h},
                extra={"confidence": el.confidence, "source_model": el.source_model},
            ))

        # Adapter enum selection
        pipeline = analysis.source_pipeline
        if pipeline == "qwen":
            adapter = PerceptionAdapter.VLM
        elif pipeline == "paddle_minicpm":
            adapter = PerceptionAdapter.COMBINED
        else:
            adapter = PerceptionAdapter.OCR

        result = PerceiveResult(
            step_id=step.step_id, session_id=step.session_id,
            captured_utc=_iso_now(),
            active_window_title=window_title,
            elements=ui_elements,
            state_keys=state_keys,
            adapter_used=adapter,
            confidence=analysis.max_confidence,
            screenshot_path=ss_path,
        )

        # Attach vision analysis for plan.py to use
        result._vision_analysis = analysis  # type: ignore[attr-defined]

        # Build a VLM-style suggestion for backwards-compat with plan.py
        best = analysis.best_target()
        if best:
            result._vlm_suggestion = {  # type: ignore[attr-defined]
                "action_type": "click",
                "target": best.element_label,
                "suggested_action": f"click {best.element_label}",
                "current_state": analysis.screen_summary,
                "goal_achievable": bool(best.confidence > 0.6),
                "confidence": "high" if best.confidence > 0.7 else "medium",
            }
        else:
            result._vlm_suggestion = None  # type: ignore[attr-defined]

        return result

    except Exception:
        return None


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def perceive(
    step: ClawStep,
    goal: str = "",
    save_dir: Optional[str] = None,
    execution_surface: str = "vm_guest",
) -> PerceiveResult:
    """Run perception for one ForgeClaw step.

    Priority:
      1. Dual-model vision pipeline (Qwen2.5-VL / PaddleOCR+MiniCPM-V)
      2. Legacy Tesseract OCR (if vision pipeline unavailable)
      3. Empty result (if screenshot capture fails)
    """
    surface = str(execution_surface or "vm_guest").strip().lower()
    vm_state: dict = {}
    vm_screenshot_path = ""
    if surface == "vm_guest":
        pil, vm_screenshot_path, vm_state = _capture_vm_guest_pil()
    else:
        pil = _capture_pil()

    if pil is None:
        state_keys = {
            "execution_surface": surface,
        }
        if surface == "vm_guest":
            overlay_only = _vm_overlay_only_text(str(vm_state.get("status_text") or ""))
            transport_state, degrade_reason, frame_freshness = _classify_vm_transport_state(
                vm_state=vm_state,
                overlay_only=overlay_only,
            )
            state_keys.update({
                "guest_only": str(vm_state.get("guest_only", True)).lower(),
                "host_input": str(vm_state.get("host_input", False)).lower(),
                "vm_screenshot_error": str(
                    vm_state.get("error")
                    or vm_state.get("error_detail")
                    or "vm_screenshot_unavailable"
                ),
                "vm_overlay_only": str(overlay_only).lower(),
                "vm_transport_state": transport_state,
                "vm_degrade_reason": degrade_reason,
                "vm_frame_freshness": frame_freshness,
            })
        return PerceiveResult(
            step_id=step.step_id, session_id=step.session_id,
            captured_utc=_iso_now(), adapter_used=PerceptionAdapter.NONE,
            state_keys=state_keys,
            screenshot_path=vm_screenshot_path or None,
        )

    ss_path = vm_screenshot_path if surface == "vm_guest" and vm_screenshot_path else _save_screenshot(pil, save_dir, step.step_id)

    # Try vision pipeline first
    result = _vision_perceive(ss_path, step, goal)
    if result is not None:
        result.state_keys["execution_surface"] = surface
        if surface == "vm_guest":
            composite_text = " ".join(
                [
                    str(vm_state.get("status_text") or ""),
                    str(result.state_keys.get("screen_summary") or ""),
                    str(result.ocr_text or ""),
                ]
            )
            overlay_only = _vm_overlay_only_text(composite_text)
            transport_state, degrade_reason, frame_freshness = _classify_vm_transport_state(
                vm_state=vm_state,
                overlay_only=overlay_only,
            )
            result.state_keys["guest_only"] = str(vm_state.get("guest_only", True)).lower()
            result.state_keys["host_input"] = str(vm_state.get("host_input", False)).lower()
            result.state_keys["vm_status_text"] = str(vm_state.get("status_text") or "")
            result.state_keys["vm_canvas_count"] = str(vm_state.get("canvas_count") or "")
            result.state_keys["vm_overlay_only"] = str(overlay_only).lower()
            result.state_keys["vm_transport_state"] = transport_state
            result.state_keys["vm_degrade_reason"] = degrade_reason
            result.state_keys["vm_frame_freshness"] = frame_freshness
            result.active_window_title = "ForgeClaw VM guest framebuffer"
        if not str(result.state_keys.get("vm_overlay_only") or "").lower() == "true":
            _detect_captcha_in_result(result)
        return result

    # Degrade to Tesseract
    fallback = _tesseract_fallback(pil, ss_path, step)
    fallback.state_keys["execution_surface"] = surface
    if surface == "vm_guest":
        overlay_only = _vm_overlay_only_text(
            " ".join([str(vm_state.get("status_text") or ""), str(fallback.ocr_text or "")])
        )
        transport_state, degrade_reason, frame_freshness = _classify_vm_transport_state(
            vm_state=vm_state,
            overlay_only=overlay_only,
        )
        fallback.state_keys["guest_only"] = str(vm_state.get("guest_only", True)).lower()
        fallback.state_keys["host_input"] = str(vm_state.get("host_input", False)).lower()
        fallback.state_keys["vm_status_text"] = str(vm_state.get("status_text") or "")
        fallback.state_keys["vm_canvas_count"] = str(vm_state.get("canvas_count") or "")
        fallback.state_keys["vm_overlay_only"] = str(overlay_only).lower()
        fallback.state_keys["vm_transport_state"] = transport_state
        fallback.state_keys["vm_degrade_reason"] = degrade_reason
        fallback.state_keys["vm_frame_freshness"] = frame_freshness
        fallback.active_window_title = "ForgeClaw VM guest framebuffer"
    if not str(fallback.state_keys.get("vm_overlay_only") or "").lower() == "true":
        _detect_captcha_in_result(fallback)
    return fallback
