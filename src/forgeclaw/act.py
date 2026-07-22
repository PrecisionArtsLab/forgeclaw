"""ForgeClaw FC3 — Act phase.

Dispatches StepPlan.action to pyautogui / Playwright / Win32 and returns ActRecord.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
import time
import hashlib
from urllib.parse import urlparse
from datetime import datetime, timezone
from typing import Any, Optional, Tuple
import requests

from .auth import forgeclaw_auth_headers
from .contracts import ActRecord, StepPlan
from .mcp_bridge import dispatch_tool as _dispatch_mcp_tool
from .state import ActionKind
from .surface import NATIVE, VM_GUEST, resolve_surface_contract
from .web_agent import run_web_agent_task


_CURSOR_MOVING_ACTIONS = {
    ActionKind.CLICK,
    ActionKind.DOUBLE_CLICK,
    ActionKind.RIGHT_CLICK,
    ActionKind.FIND_AND_CLICK,
    ActionKind.HOVER,
    ActionKind.SCROLL,
    ActionKind.SCROLL_TO_ELEMENT,
    ActionKind.SELECT,
}

# Set DPI awareness once at import time so all coordinate calculations are
# in physical pixels on high-DPI / scaled displays.
try:
    import ctypes as _dpi_ct
    _dpi_ct.windll.user32.SetProcessDPIAware()
except Exception:
    pass


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _tmp_screenshot(label: str) -> str:
    fd, path = tempfile.mkstemp(suffix=".jpg", prefix=f"fc_{label}_")
    os.close(fd)
    return path


def _save_screenshot(path: str) -> None:
    try:
        import mss
        from PIL import Image
        with mss.mss() as sct:
            raw = sct.grab(sct.monitors[0])
            pil = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
            pil.save(path, "JPEG", quality=65)
    except Exception:
        pass


def _get_cursor_pos() -> Optional[Tuple[int, int]]:
    """Read the actual hardware cursor position via Win32 GetCursorPos."""
    try:
        import ctypes as _ct
        class _POINT(_ct.Structure):
            _fields_ = [("x", _ct.c_long), ("y", _ct.c_long)]
        pt = _POINT()
        if _ct.windll.user32.GetCursorPos(_ct.byref(pt)):
            return (pt.x, pt.y)
    except Exception:
        pass
    return None


def _file_sha256(path: Optional[str]) -> str:
    if not path:
        return ""
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except Exception:
        return ""


def _target_evidence(plan: StepPlan) -> dict[str, Any]:
    return {
        "target_key": plan.target_key,
        "target_coords": plan.target_coords,
        "target_window": plan.target_window,
        "scan_region": plan.scan_region,
        "url": plan.url,
        "command_present": bool(plan.command),
        "value_present": bool(plan.value),
        "paste_content_present": bool(plan.paste_content),
        "web_task_present": bool(plan.web_task),
    }


def _attach_action_proof(
    rec: ActRecord,
    plan: StepPlan,
    *,
    surface: dict[str, Any],
    cursor_before: Optional[Tuple[int, int]] = None,
    cursor_after: Optional[Tuple[int, int]] = None,
) -> ActRecord:
    before_hash = _file_sha256(rec.screenshot_before)
    after_hash = _file_sha256(rec.screenshot_after)
    rec.action_proof = {
        "schema_version": 1,
        "action": plan.action.value if plan.action else None,
        "surface": surface,
        "target": _target_evidence(plan),
        "screenshot_before": rec.screenshot_before,
        "screenshot_after": rec.screenshot_after,
        "screenshot_before_sha256": before_hash,
        "screenshot_after_sha256": after_hash,
        "before_after_match_state": (
            "changed" if before_hash and after_hash and before_hash != after_hash
            else "same" if before_hash and after_hash
            else "unproven"
        ),
        "cursor_before": {"x": cursor_before[0], "y": cursor_before[1]} if cursor_before else None,
        "cursor_after": {"x": cursor_after[0], "y": cursor_after[1]} if cursor_after else rec.actual_cursor_pos,
        "cursor_readback_available": bool(cursor_after or rec.actual_cursor_pos),
        "success": bool(rec.success),
        "failure_class": rec.error_class or "",
        "error": rec.error or "",
    }
    rec.raw_result.setdefault("action_proof", rec.action_proof)
    return rec


def _ctypes_click(x: int, y: int, double: bool = False, right: bool = False) -> None:
    """Click at absolute screen coords via Win32 — handles negative x (left monitor)."""
    import ctypes as _ct
    user32 = _ct.windll.user32
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.05)
    if right:
        user32.mouse_event(0x0008, 0, 0, 0, 0)  # RIGHTDOWN
        time.sleep(0.05)
        user32.mouse_event(0x0010, 0, 0, 0, 0)  # RIGHTUP
    else:
        n = 2 if double else 1
        for _ in range(n):
            user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
            time.sleep(0.05)
            user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
            time.sleep(0.04)


def _find_text(text: str, region: Optional[dict] = None) -> Optional[Tuple[int, int]]:
    """OCR screen and return (cx, cy) of target text, or None.

    Matches the exact phrase across consecutive OCR words so that multi-word
    labels like 'New Chat' hit the span center, not the whole-line center.
    Falls back to substring line match if no consecutive span is found.
    """
    try:
        import mss
        import pytesseract
        from PIL import Image

        with mss.mss() as sct:
            monitor = sct.monitors[0]
            if region:
                monitor = {
                    "left": region["x"], "top": region["y"],
                    "width": region["w"], "height": region["h"],
                    "mon": 1,
                }
            raw = sct.grab(monitor)
            pil = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

        data = pytesseract.image_to_data(pil, output_type=pytesseract.Output.DICT)
        ox = region["x"] if region else 0
        oy = region["y"] if region else 0
        target = text.strip().lower()
        target_words = target.split()

        # Build flat word list (non-empty words only)
        words = []
        for i, w in enumerate(data["text"]):
            if not w.strip():
                continue
            words.append({
                "lower": w.strip().lower(),
                "left": data["left"][i], "top": data["top"][i],
                "width": data["width"][i], "height": data["height"][i],
                "conf": int(data["conf"][i]),
            })

        # 1. Consecutive-word exact phrase match — uses span center, not line center
        n = len(target_words)
        for i in range(len(words) - n + 1):
            span = words[i:i + n]
            if " ".join(w["lower"] for w in span) == target:
                x0 = min(w["left"] for w in span)
                y0 = min(w["top"] for w in span)
                x1 = max(w["left"] + w["width"] for w in span)
                y1 = max(w["top"] + w["height"] for w in span)
                return (ox + (x0 + x1) // 2, oy + (y0 + y1) // 2)

        # 2. Fallback: line-group substring match (keeps backward compat)
        lines: dict = {}
        for i, w in enumerate(data["text"]):
            if not w.strip():
                continue
            key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
            lines.setdefault(key, []).append(i)

        best = None
        for idxs in lines.values():
            line_text = " ".join(data["text"][j] for j in idxs).lower()
            if target in line_text:
                xs = [data["left"][j] for j in idxs]
                ys = [data["top"][j] for j in idxs]
                ws = [data["width"][j] for j in idxs]
                hs = [data["height"][j] for j in idxs]
                cx = ox + (min(xs) + max(x + w for x, w in zip(xs, ws))) // 2
                cy = oy + (min(ys) + max(y + h for y, h in zip(ys, hs))) // 2
                confs = [data["conf"][j] for j in idxs if data["conf"][j] > 0]
                conf = max(confs) if confs else -1
                if best is None or conf > best[2]:
                    best = (cx, cy, conf)

        return (best[0], best[1]) if best else None
    except Exception:
        return None


def _vm_guest_base_url() -> str:
    return str(
        os.getenv("FORGECLAW_CONTROL_BASE_URL")
        or os.getenv("AEGIS_BASE_URL")
        or "http://127.0.0.1:5221"
    ).rstrip("/")


def _default_vm_browser_container() -> str:
    for env_name in (
        "FORGECLAW_VM_BROWSER_CONTAINER",
        "AEGIS_VM_BROWSER_CONTAINER",
        "AEGIS_VM_CONTAINER_NAME",
        "AEGIS_VM_CONTAINER",
    ):
        raw = str(os.getenv(env_name) or "").strip()
        if raw:
            return raw
    try:
        proc = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        if proc.returncode == 0:
            names = {str(line or "").strip() for line in str(proc.stdout or "").splitlines() if str(line or "").strip()}
            for candidate in ("aegis-vm", "forgeclaw-vm"):
                if candidate in names:
                    return candidate
    except Exception:
        pass
    return "aegis-vm"


def _env_truthy(name: str) -> bool:
    return str(os.getenv(name, "")).strip().lower() in {"1", "true", "yes", "on"}


_NATIVE_CREDENTIAL_TOKENS = (
    "password",
    "passcode",
    "credential",
    "login code",
    "2fa",
    "mfa",
    "secret",
    "api key",
    "token",
)

_NATIVE_RISKY_ACTION_TOKENS = (
    "submit",
    "post",
    "pay",
    "send",
    "delete",
    "purchase",
    "confirm",
    "approve",
    "sign",
)


def _native_action_guard(plan: StepPlan) -> tuple[str, str]:
    haystack = " ".join(
        str(value or "")
        for value in (
            plan.target_key,
            plan.value,
            plan.command,
            plan.paste_content,
            plan.web_task,
            plan.success_criteria,
        )
    ).lower()
    if any(token in haystack for token in _NATIVE_CREDENTIAL_TOKENS):
        return (
            "credential_prompt_detected",
            "Native desktop action appears to involve credential entry; human review is required.",
        )
    if any(token in haystack for token in _NATIVE_RISKY_ACTION_TOKENS) and not _env_truthy("FORGECLAW_NATIVE_REVIEW_APPROVED"):
        return (
            "risky_action_requires_review",
            "Native desktop action appears to submit, send, pay, post, delete, or approve; set FORGECLAW_NATIVE_REVIEW_APPROVED=1 only after operator review.",
        )
    return "", ""


def _vm_guest_browser_target(url: str) -> dict[str, str]:
    lower_url = str(url or "").strip().lower()
    profile_match = str(os.getenv("FORGECLAW_VM_BROWSER_PROFILE_URL_MATCH", "") or "").strip().lower()
    profile_cdp_port = str(os.getenv("FORGECLAW_VM_BROWSER_PROFILE_CDP_PORT", "9222") or "9222").strip() or "9222"
    vm_cdp_port = str(os.getenv("FORGECLAW_VM_BROWSER_CDP_PORT") or os.getenv("AEGIS_VM_BROWSER_CDP_PORT") or "9222").strip() or "9222"
    if profile_match and profile_match in lower_url:
        return {
            "container": str(os.getenv("FORGECLAW_VM_BROWSER_PROFILE_CONTAINER") or _default_vm_browser_container()).strip() or _default_vm_browser_container(),
            "display": str(os.getenv("FORGECLAW_VM_BROWSER_PROFILE_DISPLAY", ":1") or ":1").strip() or ":1",
            "profile_dir": str(os.getenv("FORGECLAW_VM_BROWSER_PROFILE_DIR", "/root/.config/google-chrome") or "/root/.config/google-chrome").strip() or "/root/.config/google-chrome",
            "cdp_port": profile_cdp_port,
        }
    return {
        "container": _default_vm_browser_container(),
        "display": str(os.getenv("FORGECLAW_VM_BROWSER_DISPLAY") or os.getenv("AEGIS_VM_BROWSER_DISPLAY") or ":1").strip() or ":1",
        "profile_dir": "",
        "cdp_port": vm_cdp_port,
    }


def _vm_guest_browser_launch_command(url: str) -> str:
    safe_url = shlex.quote(str(url or "").strip())
    target = _vm_guest_browser_target(url)
    profile_dir = shlex.quote(str(target.get("profile_dir") or "").strip())
    profile_cdp_port = int(str(os.getenv("FORGECLAW_VM_BROWSER_PROFILE_CDP_PORT", "9222") or "9222").strip() or "9222")
    vm_cdp_port = int(str(os.getenv("FORGECLAW_VM_BROWSER_CDP_PORT") or os.getenv("AEGIS_VM_BROWSER_CDP_PORT") or "9222").strip() or "9222")
    chrome_profile_dir = shlex.quote(
        str(os.getenv("FORGECLAW_VM_BROWSER_PROFILE_DIR") or os.getenv("AEGIS_VM_BROWSER_PROFILE_DIR") or "/root/.config/google-chrome").strip()
        or "/root/.config/google-chrome"
    )
    chromium_profile_dir = shlex.quote(
        str(os.getenv("FORGECLAW_VM_CHROMIUM_PROFILE_DIR") or os.getenv("AEGIS_VM_CHROMIUM_PROFILE_DIR") or "/root/.config/chromium").strip()
        or "/root/.config/chromium"
    )
    profile_match = str(os.getenv("FORGECLAW_VM_BROWSER_PROFILE_URL_MATCH", "") or "").strip().lower()
    if profile_match and profile_match in str(url or "").strip().lower():
        return (
            "sh -lc "
            f"\"pkill google-chrome-stable >/dev/null 2>&1 || true; "
            f"pkill google-chrome >/dev/null 2>&1 || true; "
            f"pkill chromium >/dev/null 2>&1 || true; "
            f"pkill chromium-browser >/dev/null 2>&1 || true; "
            f"sleep 1; "
            f"if command -v aegis-vm-chrome >/dev/null 2>&1; then setsid aegis-vm-chrome --no-sandbox --disable-dev-shm-usage --no-first-run --no-default-browser-check --remote-debugging-address=127.0.0.1 --remote-debugging-port={profile_cdp_port} --user-data-dir={profile_dir} --new-window {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & "
            f"elif command -v google-chrome >/dev/null 2>&1; then setsid google-chrome --no-sandbox --disable-dev-shm-usage --no-first-run --no-default-browser-check --remote-debugging-address=127.0.0.1 --remote-debugging-port={profile_cdp_port} --user-data-dir={profile_dir} --new-window {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & "
            f"elif command -v chromium-browser >/dev/null 2>&1; then setsid chromium-browser --no-sandbox --disable-dev-shm-usage --no-first-run --no-default-browser-check --remote-debugging-address=127.0.0.1 --remote-debugging-port={profile_cdp_port} --user-data-dir={profile_dir} --new-window {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & "
            f"elif command -v chromium >/dev/null 2>&1; then setsid chromium --no-sandbox --disable-dev-shm-usage --no-first-run --no-default-browser-check --remote-debugging-address=127.0.0.1 --remote-debugging-port={profile_cdp_port} --user-data-dir={profile_dir} --new-window {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & "
            f"else xdg-open {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & fi; "
            f"sleep 4; exit 0\""
        )
    return (
        "sh -lc "
        f"\"pkill google-chrome-stable >/dev/null 2>&1 || true; "
        f"pkill google-chrome >/dev/null 2>&1 || true; "
        f"pkill chromium-browser >/dev/null 2>&1 || true; "
        f"pkill chromium >/dev/null 2>&1 || true; "
        f"pkill firefox >/dev/null 2>&1 || true; "
        f"sleep 1; "
        f"if command -v aegis-vm-chrome >/dev/null 2>&1; then setsid aegis-vm-chrome --no-sandbox --disable-dev-shm-usage --no-first-run --no-default-browser-check --remote-debugging-address=127.0.0.1 --remote-debugging-port={vm_cdp_port} --user-data-dir={chrome_profile_dir} --new-window {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & "
        f"elif command -v google-chrome >/dev/null 2>&1; then setsid google-chrome --no-sandbox --disable-dev-shm-usage --no-first-run --no-default-browser-check --remote-debugging-address=127.0.0.1 --remote-debugging-port={vm_cdp_port} --user-data-dir={chrome_profile_dir} --new-window {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & "
        f"elif command -v chromium-browser >/dev/null 2>&1; then setsid chromium-browser --no-sandbox --disable-dev-shm-usage --no-first-run --no-default-browser-check --remote-debugging-address=127.0.0.1 --remote-debugging-port={vm_cdp_port} --user-data-dir={chromium_profile_dir} --new-window {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & "
        f"elif command -v chromium >/dev/null 2>&1; then setsid chromium --no-sandbox --disable-dev-shm-usage --no-first-run --no-default-browser-check --remote-debugging-address=127.0.0.1 --remote-debugging-port={vm_cdp_port} --user-data-dir={chromium_profile_dir} --new-window {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & "
        f"elif command -v firefox >/dev/null 2>&1; then setsid firefox --new-instance {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & "
        f"else xdg-open {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & fi; "
        f"sleep 4; exit 0\""
    )


_VM_TRANSIENT_ERROR_CLASSES = {
    "timeout",
    "handshake_io",
    "connect_refused",
    "connection_refused",
}


def _normalize_transport_error_class(raw: str) -> str:
    value = str(raw or "").strip().lower().replace("-", "_")
    if not value:
        return ""
    if value in {"connection_refused", "connect_refused"}:
        return "connect_refused"
    if "timed out" in value or "timeout" in value:
        return "timeout"
    if "handshake" in value or "incomplete server version" in value:
        return "handshake_io"
    if "non_json" in value or "json" in value:
        return "non_json"
    return value


def _classify_transport_exception(exc: Exception) -> str:
    if isinstance(exc, requests.exceptions.Timeout):
        return "timeout"
    if isinstance(exc, requests.exceptions.ConnectionError):
        msg = str(exc).lower()
        if "refused" in msg:
            return "connect_refused"
        return "handshake_io"
    msg = str(exc).lower()
    if "refused" in msg:
        return "connect_refused"
    if "timed out" in msg:
        return "timeout"
    if "handshake" in msg or "incomplete server version" in msg:
        return "handshake_io"
    return "handshake_io"


def _vm_guest_post_once(path: str, payload: dict, timeout_s: float = 8.0) -> dict:
    url = f"{_vm_guest_base_url()}{path}"
    try:
        resp = requests.post(url, json=payload, headers=forgeclaw_auth_headers(include_json=True), timeout=timeout_s)
    except Exception as exc:
        error_class = _classify_transport_exception(exc)
        return {
            "ok": False,
            "status_code": 0,
            "error_class": error_class,
            "error": str(exc),
            "error_detail": str(exc),
        }

    body: dict[str, Any] = {}
    error_class = ""
    try:
        parsed = resp.json()
        if isinstance(parsed, dict):
            body = dict(parsed)
    except Exception:
        error_class = "non_json"
        body = {
            "ok": False,
            "error": f"non_json_response:{resp.status_code}",
            "error_detail": str((resp.text or "")[:220]).strip(),
        }
    body.setdefault("status_code", int(resp.status_code))
    error_class = _normalize_transport_error_class(str(body.get("error_class") or error_class or ""))
    if not error_class and not bool(body.get("ok")):
        detail = str(body.get("error_detail") or body.get("error") or "").lower()
        error_class = _normalize_transport_error_class(detail)
    body["error_class"] = error_class
    return body


def _vm_guest_connect_repair(timeout_s: float = 12.0) -> dict:
    return _vm_guest_post_once(
        "/forgeclaw/vm/connect",
        {"timeout_s": max(2.0, min(float(timeout_s or 12.0), 30.0))},
        timeout_s=max(8.0, min(float(timeout_s or 12.0) + 2.0, 35.0)),
    )


def vm_guest_reconnect(timeout_s: float = 12.0) -> dict:
    """Public reconnect helper used by runner gating before plan/act."""
    return _vm_guest_connect_repair(timeout_s=timeout_s)


def _vm_guest_post(path: str, payload: dict, timeout_s: float = 8.0) -> dict:
    return _vm_guest_post_once(path, payload, timeout_s=timeout_s)


def _vm_guest_call(
    path: str,
    payload: dict,
    *,
    timeout_s: float = 8.0,
    keyboard_heavy: bool = False,
) -> dict:
    effective_timeout = 12.0 if keyboard_heavy else max(2.0, float(timeout_s or 8.0))
    first = _vm_guest_post_once(path, payload, timeout_s=effective_timeout)
    first.setdefault("transport_retry_count", 0)
    first.setdefault("reconnect_attempts", 0)
    first.setdefault("reconnect_ok", False)
    if bool(first.get("ok")):
        return first

    err_class = _normalize_transport_error_class(str(first.get("error_class") or ""))
    if err_class not in _VM_TRANSIENT_ERROR_CLASSES:
        first["error_class"] = err_class
        return first

    reconnect = _vm_guest_connect_repair(timeout_s=max(10.0, effective_timeout))
    reconnect_ok = bool(reconnect.get("ok"))
    if not reconnect_ok:
        first["transport_retry_count"] = 0
        first["reconnect_attempts"] = 1
        first["reconnect_ok"] = False
        if not first.get("error_detail"):
            first["error_detail"] = str(reconnect.get("error_detail") or reconnect.get("error") or "vm_connect_repair_failed")
        return first

    # Cooldown after self-heal to avoid immediate retry timeouts on keyboard paths.
    time.sleep(1.5)
    second = _vm_guest_post_once(path, payload, timeout_s=effective_timeout)
    second["transport_retry_count"] = 1
    second["reconnect_attempts"] = 1
    second["reconnect_ok"] = True
    second["error_class"] = _normalize_transport_error_class(str(second.get("error_class") or ""))
    return second


def _apply_vm_transport_result(rec: ActRecord, result: dict, fallback_error: str) -> ActRecord:
    if isinstance(result, dict):
        rec.raw_result.update(result)
    rec.success = bool(result.get("ok"))
    rec.error_class = str(result.get("error_class") or "")
    rec.transport_retry_count = int(result.get("transport_retry_count") or 0)
    rec.reconnect_attempts = int(result.get("reconnect_attempts") or 0)
    rec.reconnect_ok = bool(result.get("reconnect_ok"))
    if not rec.success:
        rec.error = str(result.get("error_detail") or result.get("error") or fallback_error)
    return rec


def _vm_guest_act(plan: StepPlan, rec: ActRecord) -> ActRecord:
    action = plan.action
    if action is None:
        rec.error = "unsupported_in_vm_guest"
        return rec

    if action == ActionKind.WAIT:
        ms = min(int(plan.value or "1000"), 10000)
        time.sleep(ms / 1000.0)
        rec.success = True
        return rec

    if action == ActionKind.MCP_TOOL:
        tool_name = str(plan.mcp_tool or plan.target_key or "").strip()
        payload = plan.mcp_payload if isinstance(plan.mcp_payload, dict) else plan.value
        result = _dispatch_mcp_tool(tool_name, payload)
        rec.success = bool(result.get("ok"))
        rec.raw_result = result
        if not rec.success:
            rec.error_class = str(result.get("error_class") or result.get("error") or "mcp_tool_failed")
            rec.error = str(result.get("error_detail") or result.get("detail") or result.get("error") or "mcp_tool_failed")
        return rec

    if action == ActionKind.WEB_AGENT_TASK:
        result = run_web_agent_task(plan)
        rec.success = bool(result.get("ok"))
        rec.raw_result = result
        if not rec.success:
            rec.error_class = str(result.get("error_class") or result.get("error") or "web_agent_failed")
            rec.error = str(result.get("error") or rec.error_class)
        return rec

    if action == ActionKind.BROWSER_NAVIGATE:
        url = str(plan.url or plan.value or "").strip()
        if not url:
            rec.error = "unsupported_in_vm_guest:missing_url"
            return rec
        browser_target = _vm_guest_browser_target(url)
        command = str(plan.command or "").strip()
        if command:
            result = _vm_guest_call(
                "/forgeclaw/vm/exec",
                {
                    "command": command,
                    "container": str(browser_target.get("container") or "aegis-vm"),
                    "display": str(browser_target.get("display") or ":1"),
                },
                timeout_s=20.0,
                keyboard_heavy=False,
            )
        else:
            result = _vm_guest_call(
                "/forgeclaw/vm/browser/open_url",
                {
                    "url": url,
                    "container": str(browser_target.get("container") or "aegis-vm"),
                    "display": str(browser_target.get("display") or ":1"),
                    "cdp_port": int(str(browser_target.get("cdp_port") or "9222").strip() or "9222"),
                    "timeout_s": 20,
                },
                timeout_s=25.0,
                keyboard_heavy=False,
            )
        return _apply_vm_transport_result(rec, result, "vm_guest_browser_navigate_failed")

    if action == ActionKind.TYPE_SLOW:
        text = plan.value or ""
        result = _vm_guest_call(
            "/forgeclaw/vm/keyboard",
            {"text": text, "delay_ms": 20},
            keyboard_heavy=True,
        )
        return _apply_vm_transport_result(rec, result, "vm_guest_keyboard_failed")

    if action == ActionKind.KEYPRESS:
        keys = str(plan.value or "").strip().lower()
        if not keys:
            rec.error = "unsupported_in_vm_guest:missing_keypress"
            return rec
        result = _vm_guest_call(
            "/forgeclaw/vm/keyboard",
            {"sequence": keys, "delay_ms": 20},
            keyboard_heavy=True,
        )
        return _apply_vm_transport_result(rec, result, "vm_guest_keyboard_failed")

    if action == ActionKind.CLIPBOARD_PASTE:
        content = plan.paste_content or ""
        if not content:
            rec.error = "unsupported_in_vm_guest:missing_clipboard_content"
            return rec
        clip = _vm_guest_call("/forgeclaw/vm/clipboard", {"text": content}, timeout_s=8.0, keyboard_heavy=False)
        if not bool(clip.get("ok")):
            _apply_vm_transport_result(rec, clip, "vm_guest_clipboard_failed")
            return rec
        paste = _vm_guest_call("/forgeclaw/vm/keyboard", {"sequence": "ctrl+v"}, keyboard_heavy=True)
        return _apply_vm_transport_result(rec, paste, "vm_guest_keyboard_failed")

    if action in {ActionKind.CLICK, ActionKind.DOUBLE_CLICK, ActionKind.RIGHT_CLICK, ActionKind.HOVER}:
        if not plan.target_coords:
            rec.error = "unsupported_in_vm_guest:coords_required"
            return rec
        x = int(plan.target_coords.get("x", 0))
        y = int(plan.target_coords.get("y", 0))
        pointer_action = "move"
        button = "left"
        if action == ActionKind.CLICK:
            pointer_action = "click"
            button = "left"
        elif action == ActionKind.DOUBLE_CLICK:
            first = _vm_guest_call(
                "/forgeclaw/vm/mouse",
                {"x": x, "y": y, "action": "click", "button": "left"},
                timeout_s=8.0,
                keyboard_heavy=False,
            )
            if not bool(first.get("ok")):
                _apply_vm_transport_result(rec, first, "vm_guest_mouse_failed")
                return rec
            time.sleep(0.05)
            second = _vm_guest_call(
                "/forgeclaw/vm/mouse",
                {"x": x, "y": y, "action": "click", "button": "left"},
                timeout_s=8.0,
                keyboard_heavy=False,
            )
            return _apply_vm_transport_result(rec, second, "vm_guest_mouse_failed")
        elif action == ActionKind.RIGHT_CLICK:
            pointer_action = "click"
            button = "right"
        else:
            pointer_action = "move"
            button = "left"

        result = _vm_guest_call(
            "/forgeclaw/vm/mouse",
            {"x": x, "y": y, "action": pointer_action, "button": button},
            timeout_s=8.0,
            keyboard_heavy=False,
        )
        return _apply_vm_transport_result(rec, result, "vm_guest_mouse_failed")

    if action == ActionKind.TERMINAL_COMMAND:
        cmd = str(plan.command or "").strip()
        if not cmd:
            rec.error = "unsupported_in_vm_guest:missing_terminal_command"
            return rec
        result = _vm_guest_call(
            "/forgeclaw/vm/keyboard",
            {"text": cmd, "press_enter": True, "delay_ms": 15},
            keyboard_heavy=True,
        )
        return _apply_vm_transport_result(rec, result, "vm_guest_keyboard_failed")

    if action in {ActionKind.DISMISS, ActionKind.REFOCUS}:
        result = _vm_guest_call(
            "/forgeclaw/vm/keyboard",
            {"sequence": "{esc}", "delay_ms": 10},
            keyboard_heavy=True,
        )
        return _apply_vm_transport_result(rec, result, "vm_guest_keyboard_failed")

    if action == ActionKind.CDP_EVAL:
        expression = str(plan.value or "").strip()
        if not expression:
            rec.error = "unsupported_in_vm_guest:missing_cdp_expression"
            return rec
        cdp_payload: dict[str, Any] = {"expression": expression, "return_by_value": True}
        target_url = str(plan.url or "").strip()
        if target_url:
            cdp_payload["target_url"] = target_url
            host = str(urlparse(target_url).hostname or "").strip().lower()
            if host:
                cdp_payload["target_host"] = host
        result = _vm_guest_call(
            "/forgeclaw/vm/cdp/eval",
            cdp_payload,
            timeout_s=15.0,
        )
        return _apply_vm_transport_result(rec, result, "vm_guest_cdp_eval_failed")

    rec.error = f"unsupported_in_vm_guest:{action.value}"
    return rec


def act(plan: StepPlan, execution_surface: str = "vm_guest") -> ActRecord:
    """Execute one StepPlan and return an ActRecord."""
    surface_contract = resolve_surface_contract(execution_surface)
    surface = surface_contract.surface
    surface_payload = surface_contract.to_dict()
    rec = ActRecord(
        step_id=plan.step_id, session_id=plan.session_id,
        executed_utc=_iso_now(),
        action=plan.action, target_key=plan.target_key,
        target_coords=plan.target_coords, value=plan.value,
        raw_result={"surface": surface_payload},
    )
    t0 = time.time()
    action = plan.action
    cursor_before = _get_cursor_pos() if action in _CURSOR_MOVING_ACTIONS else None

    if surface_contract.failure_class:
        rec.success = False
        rec.error = surface_contract.failure_detail
        rec.error_class = surface_contract.failure_class
        rec.duration_ms = int((time.time() - t0) * 1000)
        return _attach_action_proof(rec, plan, surface=surface_payload, cursor_before=cursor_before)

    if surface == VM_GUEST:
        try:
            rec = _vm_guest_act(plan, rec)
            rec.raw_result.setdefault("surface", surface_payload)
        except Exception as exc:
            rec.success = False
            rec.error = f"vm_guest_action_error:{exc}"
        rec.duration_ms = int((time.time() - t0) * 1000)
        return _attach_action_proof(rec, plan, surface=surface_payload, cursor_before=cursor_before)

    if surface != NATIVE:
        rec.success = False
        rec.error = "surface_unknown"
        rec.error_class = "surface_unknown"
        rec.duration_ms = int((time.time() - t0) * 1000)
        return _attach_action_proof(rec, plan, surface=surface_payload, cursor_before=cursor_before)

    native_error_class, native_error = _native_action_guard(plan)
    if native_error_class:
        rec.success = False
        rec.error = native_error
        rec.error_class = native_error_class
        rec.duration_ms = int((time.time() - t0) * 1000)
        return _attach_action_proof(rec, plan, surface=surface_payload, cursor_before=cursor_before)

    ss_before = _tmp_screenshot("before")
    _save_screenshot(ss_before)
    rec.screenshot_before = ss_before

    try:
        import pyautogui
        pyautogui.FAILSAFE = False
        pyautogui.PAUSE = 0.05

        if action == ActionKind.FIND_AND_CLICK:
            text = plan.target_key or plan.value or ""
            coords = _find_text(text, region=plan.scan_region)
            if coords:
                _ctypes_click(coords[0], coords[1])
                rec.target_coords = {"x": coords[0], "y": coords[1]}
                rec.success = True
            else:
                rec.error = f"text not found on screen: {text!r}"

        elif action == ActionKind.CLICK:
            if plan.target_coords:
                _ctypes_click(plan.target_coords["x"], plan.target_coords["y"])
                rec.success = True
            elif plan.target_key:
                coords = _find_text(plan.target_key)
                if coords:
                    _ctypes_click(coords[0], coords[1])
                    rec.target_coords = {"x": coords[0], "y": coords[1]}
                    rec.success = True
                else:
                    rec.error = f"click target not found: {plan.target_key!r}"

        elif action == ActionKind.DOUBLE_CLICK:
            if plan.target_coords:
                _ctypes_click(plan.target_coords["x"], plan.target_coords["y"], double=True)
                rec.success = True
            elif plan.target_key:
                coords = _find_text(plan.target_key)
                if coords:
                    _ctypes_click(coords[0], coords[1], double=True)
                    rec.success = True

        elif action == ActionKind.RIGHT_CLICK:
            if plan.target_coords:
                _ctypes_click(plan.target_coords["x"], plan.target_coords["y"], right=True)
                rec.success = True

        elif action == ActionKind.HOVER:
            if plan.target_coords:
                duration = float(plan.value or "0.3")
                pyautogui.FAILSAFE = False
                pyautogui.moveTo(plan.target_coords["x"], plan.target_coords["y"], duration=duration)
                rec.success = True

        elif action == ActionKind.TYPE_SLOW:
            text = plan.value or ""
            pyautogui.typewrite(text, interval=0.06)
            rec.success = True

        elif action == ActionKind.KEYPRESS:
            keys = (plan.value or "").lower().strip()
            if "+" in keys:
                pyautogui.hotkey(*[k.strip() for k in keys.split("+")])
            else:
                pyautogui.press(keys)
            rec.success = True

        elif action == ActionKind.MCP_TOOL:
            tool_name = str(plan.mcp_tool or plan.target_key or "").strip()
            payload = plan.mcp_payload if isinstance(plan.mcp_payload, dict) else plan.value
            result = _dispatch_mcp_tool(tool_name, payload)
            rec.success = bool(result.get("ok"))
            rec.raw_result = result
            if not rec.success:
                rec.error_class = str(result.get("error_class") or result.get("error") or "mcp_tool_failed")
                rec.error = str(result.get("error_detail") or result.get("detail") or result.get("error") or "mcp_tool_failed")

        elif action == ActionKind.WEB_AGENT_TASK:
            result = run_web_agent_task(plan)
            rec.success = bool(result.get("ok"))
            rec.raw_result = result
            rec.raw_result.setdefault("surface", surface_payload)
            if not rec.success:
                rec.error_class = str(result.get("error_class") or result.get("error") or "web_agent_failed")
                rec.error = str(result.get("error") or rec.error_class)

        elif action == ActionKind.SCROLL:
            # value encodes "direction=down,clicks=3" or plain int (legacy = down)
            raw_val = str(plan.value or "down,3")
            direction = "down"
            clicks = 3
            if "=" in raw_val:
                for part in raw_val.split(","):
                    k, _, v = part.partition("=")
                    if k.strip() == "direction":
                        direction = v.strip()
                    elif k.strip() == "clicks":
                        try:
                            clicks = int(v.strip())
                        except ValueError:
                            pass
            else:
                try:
                    clicks = abs(int(raw_val))
                except ValueError:
                    pass
            scroll_delta = clicks if direction == "up" else -clicks
            if plan.target_coords:
                pyautogui.scroll(scroll_delta, x=plan.target_coords["x"], y=plan.target_coords["y"])
            else:
                pyautogui.scroll(scroll_delta)
            rec.success = True

        elif action == ActionKind.SCROLL_TO_ELEMENT:
            text = plan.target_key or ""
            for _ in range(8):
                coords = _find_text(text)
                if coords:
                    rec.target_coords = {"x": coords[0], "y": coords[1]}
                    rec.success = True
                    break
                pyautogui.scroll(-3)
                time.sleep(0.4)
            else:
                rec.error = f"element not found after scrolling: {text!r}"

        elif action == ActionKind.SELECT:
            # Click a dropdown option by text
            text = plan.value or plan.target_key or ""
            coords = _find_text(text)
            if coords:
                pyautogui.click(coords[0], coords[1])
                rec.success = True
            else:
                rec.error = f"select option not found: {text!r}"

        elif action == ActionKind.CLIPBOARD_PASTE:
            content = plan.paste_content or ""
            if content:
                import subprocess
                subprocess.run(
                    ["powershell", "-command",
                     f"Set-Clipboard -Value '{content.replace(chr(39), chr(96))}'"],
                    check=True, capture_output=True,
                )
                pyautogui.hotkey("ctrl", "v")
                rec.success = True

        elif action == ActionKind.SELECT_MENU_ITEM:
            path = plan.menu_path or []
            for item in path:
                coords = _find_text(item)
                if coords:
                    pyautogui.click(coords[0], coords[1])
                    time.sleep(0.3)
                else:
                    rec.error = f"menu item not found: {item!r}"
                    break
            else:
                rec.success = True

        elif action == ActionKind.APP_SWITCH:
            target = plan.target_window or plan.target_key or ""
            if target:
                import ctypes
                results: list = []
                WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_int, ctypes.c_int)

                def _cb(hwnd, _):
                    if ctypes.windll.user32.IsWindowVisible(hwnd):
                        n = ctypes.windll.user32.GetWindowTextLengthW(hwnd) + 1
                        buf = ctypes.create_unicode_buffer(n)
                        ctypes.windll.user32.GetWindowTextW(hwnd, buf, n)
                        if target.lower() in buf.value.lower():
                            results.append(hwnd)
                    return True

                ctypes.windll.user32.EnumWindows(WNDENUMPROC(_cb), 0)
                if results:
                    ctypes.windll.user32.ShowWindow(results[0], 9)  # SW_RESTORE
                    ctypes.windll.user32.SetForegroundWindow(results[0])
                    rec.success = True
                else:
                    rec.error = f"window not found: {target!r}"

        elif action == ActionKind.BROWSER_NAVIGATE:
            url = plan.url or ""
            if url:
                try:
                    from playwright.sync_api import sync_playwright
                    with sync_playwright() as pw:
                        browser = pw.chromium.connect_over_cdp("http://localhost:9222")
                        ctx = browser.contexts[0] if browser.contexts else None
                        page = ctx.pages[0] if ctx and ctx.pages else None
                        if page:
                            page.goto(url, timeout=15000)
                            rec.success = True
                        else:
                            rec.error = "no Playwright page available"
                except Exception as e:
                    rec.error = f"playwright error: {e}"

        elif action == ActionKind.TERMINAL_COMMAND:
            cmd = plan.command or ""
            if cmd:
                pyautogui.typewrite(cmd, interval=0.05)
                pyautogui.press("enter")
                rec.success = True

        elif action == ActionKind.WAIT:
            ms = min(int(plan.value or "1000"), 10000)
            time.sleep(ms / 1000)
            rec.success = True

        elif action in (ActionKind.DISMISS, ActionKind.REFOCUS):
            pyautogui.press("escape")
            rec.success = True

        elif action == ActionKind.FOCUS:
            target = plan.target_key or ""
            if target:
                import ctypes
                results2: list = []
                WNDENUMPROC2 = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_int, ctypes.c_int)

                def _cb2(hwnd, _):
                    if ctypes.windll.user32.IsWindowVisible(hwnd):
                        n = ctypes.windll.user32.GetWindowTextLengthW(hwnd) + 1
                        buf = ctypes.create_unicode_buffer(n)
                        ctypes.windll.user32.GetWindowTextW(hwnd, buf, n)
                        if target.lower() in buf.value.lower():
                            results2.append(hwnd)
                    return True

                ctypes.windll.user32.EnumWindows(WNDENUMPROC2(_cb2), 0)
                if results2:
                    ctypes.windll.user32.SetForegroundWindow(results2[0])
                    rec.success = True
                else:
                    rec.error = f"focus target not found: {target!r}"
        else:
            rec.error = f"unhandled action: {action}"

    except ImportError as exc:
        rec.error = f"missing dependency: {exc}"
    except Exception as exc:
        rec.error = str(exc)

    # Read back actual cursor position for every action that physically moves it.
    # Stored separately from target_coords so callers can detect drift.
    if action in _CURSOR_MOVING_ACTIONS:
        pos = _get_cursor_pos()
        if pos:
            rec.actual_cursor_pos = {"x": pos[0], "y": pos[1]}

    rec.duration_ms = int((time.time() - t0) * 1000)
    rec.raw_result.setdefault("surface", surface_contract.to_dict())
    time.sleep(0.3)
    ss_after = _tmp_screenshot("after")
    _save_screenshot(ss_after)
    rec.screenshot_after = ss_after
    cursor_after = _get_cursor_pos() if action in _CURSOR_MOVING_ACTIONS else None
    return _attach_action_proof(
        rec,
        plan,
        surface=surface_payload,
        cursor_before=cursor_before,
        cursor_after=cursor_after,
    )
