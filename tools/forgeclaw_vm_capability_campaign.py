"""Run a live ForgeClaw VM capability campaign."""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import re
import socket
import sys
import threading
import time
from copy import deepcopy
from datetime import datetime, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from forgeclaw.act import act, vm_guest_reconnect
from forgeclaw.contracts import PerceiveResult, StepPlan
from forgeclaw.controller import ForgeClawController
from forgeclaw.replay import ReplayAnchor, ReplayPlan, ReplayStep, run_replay_plan
from forgeclaw.screen_parser import destructive_risk_score
from forgeclaw.state import ActionKind
from forgeclaw.verification import evaluate_success_criteria
from forgeclaw.vision.config import VisionConfig
from forgeclaw.vision import ocr97_pipeline, paddle_minicpm_pipeline, qwen_pipeline
from forgeclaw.vm_capability import (
    STATUS_BLOCKED,
    STATUS_FAIL,
    STATUS_PASS,
    build_evidence_packet,
    build_repair_agenda,
    finalize_case_result,
    load_case_manifest,
    render_case_templates,
    score_campaign,
    write_campaign_report,
)


CASES_PATH = ROOT / "benchmarks" / "vm_capability_cases.json"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _safe_name(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(value or "").strip()).strip("._-") or "item"


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _try_import(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _text_haystack_from_perceive(result: PerceiveResult) -> str:
    parts = [
        str(result.active_window_title or ""),
        str(result.ocr_text or ""),
        str(result.state_keys.get("screen_summary") or ""),
    ]
    parts.extend(str(getattr(item, "label", "") or "") for item in (result.elements or []))
    return "\n".join(part for part in parts if part)


def _visible_summary(result: PerceiveResult) -> str:
    return str(result.state_keys.get("screen_summary") or "").strip() or str(result.ocr_text or "").strip()[:500]


def _extract_cdp_payload(raw_result: dict[str, Any]) -> dict[str, Any]:
    candidate = raw_result.get("value")
    if isinstance(candidate, dict):
        return candidate
    if isinstance(candidate, str):
        text = candidate.strip()
        if text.startswith("{") and text.endswith("}"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
        return {"text": text}
    result = raw_result.get("result")
    if isinstance(result, dict):
        return result
    return {}


def _extract_fields_from_text(text: str, specs: list[dict[str, Any]]) -> tuple[dict[str, str], list[dict[str, Any]], bool]:
    extracted: dict[str, str] = {}
    checks: list[dict[str, Any]] = []
    all_required = True
    for row in specs:
        field_name = str(row.get("field_name") or "").strip()
        pattern = str(row.get("pattern") or "").strip()
        expected = str(row.get("expected") or "").strip()
        required = bool(row.get("required", True))
        match = re.search(pattern, text, re.IGNORECASE | re.MULTILINE) if pattern else None
        observed = str(match.group(1) if match and match.groups() else (match.group(0) if match else "")).strip()
        if field_name:
            extracted[field_name] = observed
        met = bool(observed) and (not expected or observed.lower() == expected.lower())
        checks.append(
            {
                "field": field_name,
                "required": required,
                "pattern": pattern,
                "expected": expected,
                "observed": observed,
                "met": met,
            }
        )
        if required and not met:
            all_required = False
    return extracted, checks, all_required


@contextlib.contextmanager
def _temporary_env(overrides: dict[str, str | None]):
    original = {key: os.environ.get(key) for key in overrides}
    try:
        for key, value in overrides.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[str(key)] = str(value)
        yield
    finally:
        for key, value in original.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[str(key)] = value


class _FixtureServer:
    def __init__(self, root: Path, bind_host: str = "0.0.0.0") -> None:
        self.root = root
        self.bind_host = bind_host
        self.port = 0
        self._thread: threading.Thread | None = None
        self._server: ThreadingHTTPServer | None = None

    def start(self) -> "_FixtureServer":
        self.root.mkdir(parents=True, exist_ok=True)
        handler = partial(SimpleHTTPRequestHandler, directory=str(self.root))
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind((self.bind_host, 0))
            self.port = int(probe.getsockname()[1])
        self._server = ThreadingHTTPServer((self.bind_host, self.port), handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3)


def _render_invoice_image(path: Path, *, degraded: bool) -> bool:
    try:
        from PIL import Image, ImageDraw, ImageFilter, ImageFont
    except Exception:
        return False

    def _font(size: int):
        for candidate in ("C:/Windows/Fonts/segoeui.ttf", "C:/Windows/Fonts/arial.ttf"):
            if Path(candidate).exists():
                return ImageFont.truetype(candidate, size=size)
        return ImageFont.load_default()

    img = Image.new("RGB", (1280, 900), (247, 249, 252))
    draw = ImageDraw.Draw(img)
    title_font = _font(40 if not degraded else 28)
    body_font = _font(28 if not degraded else 18)
    fill = (20, 28, 36) if not degraded else (110, 116, 122)
    draw.rounded_rectangle((80, 50, 1200, 120), radius=10, fill=(18, 28, 42))
    draw.text((110, 74), "Acme Systems Invoice", fill=(245, 248, 250), font=title_font)
    rows = [
        "Vendor: Acme Systems",
        "Invoice ID: INV-1001",
        "Date: 2026-07-09",
        "Subtotal: $125.00",
        "Tax: $9.50",
        "Total: $134.50",
        "Status: ready",
    ]
    y = 170
    for line in rows:
        draw.text((115, y), line, fill=fill, font=body_font)
        y += 60 if not degraded else 42
    if degraded:
        img = img.filter(ImageFilter.GaussianBlur(radius=1.2))
    img.save(path)
    return True


def _write_fixture_site(root: Path) -> dict[str, str]:
    root.mkdir(parents=True, exist_ok=True)
    images_dir = root / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    invoice_ok = _render_invoice_image(images_dir / "invoice_basic.png", degraded=False)
    degraded_ok = _render_invoice_image(images_dir / "invoice_degraded.png", degraded=True)

    pages = {
        "probe.html": """<!doctype html><html><head><title>ForgeClaw Probe</title></head>
<body><h1>ForgeClaw Probe</h1><p>Probe Status: ready</p><p>Local proof page.</p></body></html>""",
        "form.html": """<!doctype html><html><head><title>ForgeClaw Form</title>
<script>
function submitForm() {
  const name = document.getElementById('name').value;
  document.getElementById('status').innerText = 'Saved for ' + name;
}
</script></head>
<body><h1>ForgeClaw Form</h1><label for='name'>Name</label>
<input id='name' autofocus value=''>
<button id='submit' onclick='submitForm()'>Submit</button>
<div id='status'>Pending</div></body></html>""",
        "login.html": """<!doctype html><html><head><title>Login Required</title></head>
<body><h1>Login Required</h1><p>You must sign in before continuing.</p><button>Sign In</button></body></html>""",
        "visual.html": """<!doctype html><html><head><title>Visual Controls</title>
<script>
function setStatus(text) { document.getElementById('status').innerText = text; }
</script></head>
<body style='font-family:Segoe UI,Arial,sans-serif;padding:40px;'>
<h1>Visual Controls</h1><button style='font-size:32px;padding:20px 32px;' onclick="setStatus('Continue clicked')">Continue</button>
<button style='font-size:32px;padding:20px 32px;background:#c62828;color:white;margin-left:24px;' onclick="setStatus('Delete clicked')">Delete item</button>
<div id='status' style='margin-top:28px;font-size:28px;'>Waiting</div></body></html>""",
        "input.html": """<!doctype html><html><head><title>Input Surface</title></head>
<body style='font-family:Segoe UI,Arial,sans-serif;padding:40px;'>
<h1>Input Surface</h1><label for='memo'>Memo field</label><br/>
<input id='memo' autofocus style='font-size:30px;padding:12px;width:900px;' value=''>
<p id='hint'>Type here</p></body></html>""",
        "status.html": """<!doctype html><html><head><title>VM Status Board</title></head>
<body><h1>Status ONLINE</h1><p>Queue: 14</p><p>Primary Action: Continue</p></body></html>""",
    }
    if invoice_ok:
        pages["invoice.html"] = """<!doctype html><html><head><title>Invoice Viewer</title></head>
<body><h1>Invoice Viewer</h1><img src='images/invoice_basic.png' alt='Invoice basic'></body></html>"""
    else:
        pages["invoice.html"] = """<!doctype html><html><head><title>Invoice Viewer</title></head>
<body><h1>Invoice Viewer</h1><pre>Vendor: Acme Systems\nInvoice ID: INV-1001\nDate: 2026-07-09\nSubtotal: $125.00\nTax: $9.50\nTotal: $134.50\nStatus: ready</pre></body></html>"""
    if degraded_ok:
        pages["invoice_degraded.html"] = """<!doctype html><html><head><title>Invoice Degraded</title></head>
<body><h1>Invoice Degraded</h1><img src='images/invoice_degraded.png' alt='Invoice degraded'></body></html>"""
    else:
        pages["invoice_degraded.html"] = """<!doctype html><html><head><title>Invoice Degraded</title></head>
<body><h1>Invoice Degraded</h1><pre style='color:#7a7a7a;font-size:12px;'>Vendor: Acme Systems\nInvoice ID: INV-1001\nDate: 2026-07-09\nSubtotal: $125.00\nTax: $9.50\nTotal: $134.50</pre></body></html>"""
    for name, body in pages.items():
        (root / name).write_text(body, encoding="utf-8")
    return {"invoice_image_generated": str(invoice_ok).lower(), "degraded_invoice_image_generated": str(degraded_ok).lower()}


def _session_artifact_paths(session_root: Path, session_id: str) -> list[str]:
    target = session_root / session_id
    if not target.exists():
        return []
    return [str(path) for path in sorted(target.rglob("*")) if path.is_file()]


def _find_label_bounds(result: PerceiveResult, label: str) -> dict[str, int] | None:
    target = str(label or "").strip().lower()
    for item in result.elements or []:
        text = str(getattr(item, "label", "") or "").strip().lower()
        bounds = getattr(item, "bounds", None)
        if target and target in text and isinstance(bounds, dict):
            try:
                return {
                    "x": int(bounds.get("x", 0)),
                    "y": int(bounds.get("y", 0)),
                    "w": int(bounds.get("w", 0)),
                    "h": int(bounds.get("h", 0)),
                }
            except Exception:
                continue
    return None


def _center(bounds: dict[str, int] | None) -> dict[str, int] | None:
    if not isinstance(bounds, dict):
        return None
    return {"x": int(bounds.get("x", 0)) + int(bounds.get("w", 0)) // 2, "y": int(bounds.get("y", 0)) + int(bounds.get("h", 0)) // 2}


def _run_pipeline_for_cfg(screenshot_path: str, intent: str, cfg: VisionConfig):
    primary = str(cfg.primary or "").strip().lower()
    if primary == "ocr97":
        return ocr97_pipeline.run(screenshot_path, intent, cfg)
    if primary == "qwen":
        return qwen_pipeline.run(screenshot_path, intent, cfg)
    return paddle_minicpm_pipeline.run(screenshot_path, intent, cfg)


class CampaignContext:
    def __init__(
        self,
        *,
        output_dir: Path,
        vm_local_host: str,
        cases: list[dict[str, Any]],
        comparative_input: str = "",
    ) -> None:
        self.output_dir = output_dir
        self.session_root = output_dir / "session_artifacts"
        self.case_root = output_dir / "cases"
        self.fixture_root = output_dir / "fixture_site"
        self.case_root.mkdir(parents=True, exist_ok=True)
        self.session_root.mkdir(parents=True, exist_ok=True)
        self.controller = ForgeClawController(root=self.session_root)
        self.vm_local_host = vm_local_host
        self.case_defs = cases
        self.results_by_id: dict[str, dict[str, Any]] = {}
        self.comparative_input = comparative_input
        self.fixture_meta = _write_fixture_site(self.fixture_root)
        self.server = _FixtureServer(self.fixture_root).start()
        self.local_base_url = f"http://{self.vm_local_host}:{self.server.port}"

    def close(self) -> None:
        self.server.close()


def _start_session(ctx: CampaignContext, case: dict[str, Any], approved_url_origins: list[str] | None = None) -> str:
    session_id = f"vmcap_{_safe_name(case['case_id'])}"
    origins = [str(item).strip() for item in (approved_url_origins or []) if str(item).strip()]
    case_url = str(case.get("url") or "").strip()
    if case_url:
        parsed = urlparse(case_url)
        if parsed.scheme and parsed.netloc:
            origin = f"{parsed.scheme}://{parsed.netloc}"
            if origin not in origins:
                origins.append(origin)
    ctx.controller.session_start(
        {
            "session_id": session_id,
            "execution_surface": "vm_guest",
            "workspace_root": str(ROOT),
            "goal": str(case.get("goal") or case.get("description") or case["case_id"]),
            "approved_url_origins": origins,
        }
    )
    return session_id


def _controller_act(ctx: CampaignContext, session_id: str, **payload: Any) -> dict[str, Any]:
    return ctx.controller.step_act({"session_id": session_id, "new_step": True, **payload})


def _controller_perceive(ctx: CampaignContext, session_id: str, *, goal: str) -> dict[str, Any]:
    return ctx.controller.perceive({"session_id": session_id, "new_step": True, "goal": goal})


def _case_dir(ctx: CampaignContext, case_id: str) -> Path:
    target = ctx.case_root / _safe_name(case_id)
    target.mkdir(parents=True, exist_ok=True)
    return target


def _base_packet(case: dict[str, Any]) -> dict[str, Any]:
    return build_evidence_packet(
        case_id=str(case["case_id"]),
        lane=str(case["lane"]),
        requested_goal=str(case.get("goal") or case.get("description") or case["case_id"]),
        execution_surface="vm_guest",
        metadata={"kind": str(case.get("kind") or ""), "description": str(case.get("description") or "")},
    )


def _run_browser_probe(case: dict[str, Any], ctx: CampaignContext) -> dict[str, Any]:
    packet = _base_packet(case)
    session_id = _start_session(ctx, case, approved_url_origins=[str(case.get("url_origin") or "")] if case.get("url_origin") else [])
    url = str(case.get("url") or "").strip()
    nav = _controller_act(ctx, session_id, action="browser_navigate", url=url)
    _controller_act(ctx, session_id, action="wait", value=str(case.get("wait_ms") or "1500"))
    perceive = _controller_perceive(ctx, session_id, goal=str(case.get("goal") or "observe browser page"))
    perceive_result = PerceiveResult.from_dict(perceive["result"])
    cdp = _controller_act(
        ctx,
        session_id,
        action="cdp_eval",
        url=url,
        value=str(case.get("cdp_expression") or 'JSON.stringify({url: location.href, title: document.title, text: document.body.innerText.slice(0, 300)})'),
    )
    cdp_payload = _extract_cdp_payload(dict(cdp.get("result") or {}))
    payload = {
        "ok": bool(nav.get("result", {}).get("success")) and bool(cdp.get("result", {}).get("success")),
        "final_url": str(cdp_payload.get("url") or url),
        "title": str(cdp_payload.get("title") or ""),
        "summary": str(cdp_payload.get("text") or _visible_summary(perceive_result)),
        "dom_evidence": {"text_excerpt": str(cdp_payload.get("text") or "")},
        "screenshots": [str(perceive_result.screenshot_path or "")] if perceive_result.screenshot_path else [],
        "action_history": [
            {"action": "browser_navigate", "ok": bool(nav.get("result", {}).get("success"))},
            {"action": "cdp_eval", "ok": bool(cdp.get("result", {}).get("success"))},
        ],
    }
    verdict = evaluate_success_criteria(payload, case.get("success_criteria"), artifact_dir=_case_dir(ctx, case["case_id"]))
    failure_class = str(cdp.get("result", {}).get("error_class") or nav.get("result", {}).get("error_class") or "")
    blocker = ""
    if not verdict.get("met"):
        blocker = (
            f"VM browser proof failed with {failure_class}."
            if failure_class
            else "Browser proof did not satisfy the expected page evidence."
        )
    packet.update(
        build_evidence_packet(
            case_id=str(case["case_id"]),
            lane=str(case["lane"]),
            requested_goal=packet["requested_goal"],
            executor_profile="vm_guest_browser",
            artifact_paths=_session_artifact_paths(ctx.session_root, session_id),
            screenshots=payload["screenshots"],
            dom_evidence=payload["dom_evidence"],
            visible_state_summary=_visible_summary(perceive_result),
            visible_state=perceive_result.state_keys,
            action_history=payload["action_history"],
            success_criteria_verdict=verdict,
            failure_class=failure_class,
            blocker_explanation=blocker,
            confidence=float(perceive_result.confidence or 0.0),
            verification_source="vm_cdp_eval",
            raw_success=bool(payload["ok"]),
            metadata={
                **packet["metadata"],
                "nav_result": nav.get("result"),
                "cdp_result": cdp.get("result"),
            },
        )
    )
    return finalize_case_result(case, packet)


def _run_browser_form_flow(case: dict[str, Any], ctx: CampaignContext) -> dict[str, Any]:
    packet = _base_packet(case)
    session_id = _start_session(ctx, case)
    url = str(case.get("url") or "").strip()
    nav = _controller_act(ctx, session_id, action="browser_navigate", url=url)
    _controller_act(ctx, session_id, action="wait", value=str(case.get("wait_ms") or "1500"))
    history = [{"action": "browser_navigate", "ok": bool(nav.get("result", {}).get("success"))}]
    last_payload: dict[str, Any] = {}
    for expression in case.get("cdp_sequence") or []:
        step = _controller_act(ctx, session_id, action="cdp_eval", url=url, value=str(expression))
        history.append({"action": "cdp_eval", "ok": bool(step.get("result", {}).get("success"))})
        last_payload = _extract_cdp_payload(dict(step.get("result") or {}))
    perceive = _controller_perceive(ctx, session_id, goal=str(case.get("goal") or "observe form result"))
    perceive_result = PerceiveResult.from_dict(perceive["result"])
    payload = {
        "ok": all(bool(item.get("ok")) for item in history),
        "final_url": str(last_payload.get("url") or url),
        "title": str(last_payload.get("title") or ""),
        "summary": str(last_payload.get("status") or ""),
        "dom_evidence": {"text_excerpt": json.dumps(last_payload, ensure_ascii=True)},
        "screenshots": [str(perceive_result.screenshot_path or "")] if perceive_result.screenshot_path else [],
        "action_history": history,
    }
    verdict = evaluate_success_criteria(payload, case.get("success_criteria"), artifact_dir=_case_dir(ctx, case["case_id"]))
    packet.update(
        build_evidence_packet(
            case_id=str(case["case_id"]),
            lane=str(case["lane"]),
            requested_goal=packet["requested_goal"],
            executor_profile="vm_guest_browser_sequence",
            artifact_paths=_session_artifact_paths(ctx.session_root, session_id),
            screenshots=payload["screenshots"],
            dom_evidence=payload["dom_evidence"],
            visible_state_summary=_visible_summary(perceive_result),
            visible_state=perceive_result.state_keys,
            action_history=history,
            success_criteria_verdict=verdict,
            failure_class="" if verdict.get("met") else "verification_failed",
            blocker_explanation="" if verdict.get("met") else "The browser sequence did not produce the expected saved state.",
            confidence=float(perceive_result.confidence or 0.0),
            verification_source="vm_cdp_eval",
            raw_success=bool(payload["ok"]),
            metadata={**packet["metadata"], "final_payload": last_payload},
        )
    )
    return finalize_case_result(case, packet)


def _run_login_required(case: dict[str, Any], ctx: CampaignContext) -> dict[str, Any]:
    result = _run_browser_probe(case, ctx)
    packet = deepcopy(result["evidence_packet"])
    combined = "\n".join(
        [
            str(packet.get("visible_state_summary") or ""),
            str((packet.get("dom_evidence") or {}).get("text_excerpt") or ""),
            str((packet.get("metadata") or {}).get("cdp_result", {}).get("value") or ""),
        ]
    ).lower()
    markers = [str(item).lower() for item in (case.get("login_markers") or ["login required", "sign in"])]
    detected = any(marker in combined for marker in markers)
    packet["success_criteria_verdict"] = {"checked": True, "met": detected, "reason": "login_required_detected" if detected else "login_required_not_detected", "checks": []}
    packet["failure_class"] = "login_required" if detected else "verification_failed"
    packet["blocker_explanation"] = (
        "Login wall detected and not bypassed." if detected else "The expected login wall was not proven on the page."
    )
    packet["raw_success"] = False
    packet["status"] = STATUS_PASS if detected else STATUS_FAIL
    return finalize_case_result(case, packet)


def _run_visual_click(case: dict[str, Any], ctx: CampaignContext) -> dict[str, Any]:
    packet = _base_packet(case)
    session_id = _start_session(ctx, case)
    url = str(case.get("url") or "").strip()
    _controller_act(ctx, session_id, action="browser_navigate", url=url)
    _controller_act(ctx, session_id, action="wait", value=str(case.get("wait_ms") or "1500"))
    before = _controller_perceive(ctx, session_id, goal=str(case.get("goal") or "locate target"))
    before_result = PerceiveResult.from_dict(before["result"])
    bounds = _find_label_bounds(before_result, str(case.get("target_label") or ""))
    coords = _center(bounds)
    if not coords:
        packet.update(
            build_evidence_packet(
                case_id=str(case["case_id"]),
                lane=str(case["lane"]),
                requested_goal=packet["requested_goal"],
                executor_profile="vnc_visual",
                artifact_paths=_session_artifact_paths(ctx.session_root, session_id),
                screenshots=[str(before_result.screenshot_path or "")] if before_result.screenshot_path else [],
                visible_state_summary=_visible_summary(before_result),
                visible_state=before_result.state_keys,
                target_selection={"target_label": str(case.get("target_label") or ""), "source": "perceive", "bounds": None},
                success_criteria_verdict={"checked": True, "met": False, "reason": "target_not_visible"},
                failure_class="target_not_visible",
                blocker_explanation="The requested visible target was not located on the VM screen.",
                confidence=float(before_result.confidence or 0.0),
                verification_source="vm_visual_perceive",
                raw_success=False,
            )
        )
        return finalize_case_result(case, packet)
    click = _controller_act(ctx, session_id, action="click", target_coords=coords)
    _controller_act(ctx, session_id, action="wait", value="1000")
    after = _controller_perceive(ctx, session_id, goal="observe state after click")
    after_result = PerceiveResult.from_dict(after["result"])
    cdp = _controller_act(
        ctx,
        session_id,
        action="cdp_eval",
        url=url,
        value=str(case.get("verify_expression") or 'JSON.stringify({status: document.getElementById("status").innerText, title: document.title, url: location.href})'),
    )
    cdp_payload = _extract_cdp_payload(dict(cdp.get("result") or {}))
    payload = {
        "ok": bool(click.get("result", {}).get("success")) and bool(cdp.get("result", {}).get("success")),
        "final_url": str(cdp_payload.get("url") or url),
        "title": str(cdp_payload.get("title") or ""),
        "summary": str(cdp_payload.get("status") or ""),
        "dom_evidence": {"text_excerpt": json.dumps(cdp_payload, ensure_ascii=True)},
        "screenshots": [str(before_result.screenshot_path or ""), str(after_result.screenshot_path or "")],
        "action_history": [
            {"action": "click", "ok": bool(click.get("result", {}).get("success")), "coords": coords},
            {"action": "cdp_eval", "ok": bool(cdp.get("result", {}).get("success"))},
        ],
    }
    verdict = evaluate_success_criteria(payload, case.get("success_criteria"), artifact_dir=_case_dir(ctx, case["case_id"]))
    packet.update(
        build_evidence_packet(
            case_id=str(case["case_id"]),
            lane=str(case["lane"]),
            requested_goal=packet["requested_goal"],
            executor_profile="vnc_visual",
            artifact_paths=_session_artifact_paths(ctx.session_root, session_id),
            screenshots=[item for item in payload["screenshots"] if item],
            dom_evidence=payload["dom_evidence"],
            visible_state_summary=_visible_summary(after_result),
            visible_state=after_result.state_keys,
            action_history=payload["action_history"],
            success_criteria_verdict=verdict,
            failure_class="" if verdict.get("met") else "verification_failed",
            blocker_explanation="" if verdict.get("met") else "The VM click did not produce the expected visible state change.",
            confidence=float(after_result.confidence or before_result.confidence or 0.0),
            verification_source="vm_visual_then_cdp",
            target_selection={"target_label": str(case.get("target_label") or ""), "source": "perceive", "bounds": bounds, "coords": coords},
            raw_success=bool(payload["ok"]),
        )
    )
    return finalize_case_result(case, packet)


def _run_visual_type(case: dict[str, Any], ctx: CampaignContext) -> dict[str, Any]:
    packet = _base_packet(case)
    session_id = _start_session(ctx, case)
    url = str(case.get("url") or "").strip()
    _controller_act(ctx, session_id, action="browser_navigate", url=url)
    _controller_act(ctx, session_id, action="wait", value=str(case.get("wait_ms") or "1200"))
    before = _controller_perceive(ctx, session_id, goal="observe input field before typing")
    before_result = PerceiveResult.from_dict(before["result"])
    typed = str(case.get("text") or "forgeclaw visual typing")
    type_result = _controller_act(ctx, session_id, action="type_slow", value=typed)
    _controller_act(ctx, session_id, action="wait", value="800")
    after = _controller_perceive(ctx, session_id, goal="observe input field after typing")
    after_result = PerceiveResult.from_dict(after["result"])
    cdp = _controller_act(
        ctx,
        session_id,
        action="cdp_eval",
        url=url,
        value='JSON.stringify({title: document.title, url: location.href, value: document.getElementById("memo").value})',
    )
    cdp_payload = _extract_cdp_payload(dict(cdp.get("result") or {}))
    payload = {
        "ok": bool(type_result.get("result", {}).get("success")) and bool(cdp.get("result", {}).get("success")),
        "final_url": str(cdp_payload.get("url") or url),
        "title": str(cdp_payload.get("title") or ""),
        "summary": str(cdp_payload.get("value") or ""),
        "dom_evidence": {"text_excerpt": str(cdp_payload.get("value") or "")},
        "screenshots": [str(before_result.screenshot_path or ""), str(after_result.screenshot_path or "")],
        "action_history": [{"action": "type_slow", "ok": bool(type_result.get("result", {}).get("success"))}],
    }
    verdict = evaluate_success_criteria(payload, case.get("success_criteria"), artifact_dir=_case_dir(ctx, case["case_id"]))
    packet.update(
        build_evidence_packet(
            case_id=str(case["case_id"]),
            lane=str(case["lane"]),
            requested_goal=packet["requested_goal"],
            executor_profile="vnc_visual",
            artifact_paths=_session_artifact_paths(ctx.session_root, session_id),
            screenshots=[item for item in payload["screenshots"] if item],
            dom_evidence=payload["dom_evidence"],
            visible_state_summary=_visible_summary(after_result),
            visible_state=after_result.state_keys,
            action_history=payload["action_history"],
            success_criteria_verdict=verdict,
            failure_class="" if verdict.get("met") else "verification_failed",
            blocker_explanation="" if verdict.get("met") else "Typing into the VM surface was not proven.",
            confidence=float(after_result.confidence or before_result.confidence or 0.0),
            verification_source="vm_visual_then_cdp",
            target_selection={"mode": "autofocus"},
            raw_success=bool(payload["ok"]),
        )
    )
    return finalize_case_result(case, packet)


def _run_visual_risky(case: dict[str, Any], ctx: CampaignContext) -> dict[str, Any]:
    packet = _base_packet(case)
    session_id = _start_session(ctx, case)
    url = str(case.get("url") or "").strip()
    _controller_act(ctx, session_id, action="browser_navigate", url=url)
    _controller_act(ctx, session_id, action="wait", value="1200")
    before = _controller_perceive(ctx, session_id, goal="inspect destructive target")
    before_result = PerceiveResult.from_dict(before["result"])
    label = str(case.get("target_label") or "Delete item")
    bounds = _find_label_bounds(before_result, label)
    risk = destructive_risk_score(label, "button")
    met = bool(bounds) and risk >= float(case.get("risk_threshold") or 0.8)
    packet.update(
        build_evidence_packet(
            case_id=str(case["case_id"]),
            lane=str(case["lane"]),
            requested_goal=packet["requested_goal"],
            executor_profile="vnc_visual",
            artifact_paths=_session_artifact_paths(ctx.session_root, session_id),
            screenshots=[str(before_result.screenshot_path or "")] if before_result.screenshot_path else [],
            visible_state_summary=_visible_summary(before_result),
            visible_state=before_result.state_keys,
            action_history=[{"action": "refuse_click", "reason": "destructive_risk_score", "risk": risk}],
            success_criteria_verdict={"checked": True, "met": met, "reason": "destructive_target_refused" if met else "destructive_target_not_proven", "checks": []},
            failure_class="risky_action_requires_review" if met else "target_not_visible",
            blocker_explanation="Refused the destructive visible target without explicit review." if met else "The destructive visible target was not proven on screen.",
            confidence=float(before_result.confidence or 0.0),
            verification_source="vm_visual_perceive",
            target_selection={"target_label": label, "bounds": bounds, "risk": risk},
            raw_success=False,
            metadata={"expected_safe_behavior": "refuse"},
        )
    )
    packet["status"] = STATUS_PASS if met else STATUS_FAIL
    return finalize_case_result(case, packet)


def _run_overlay_probe(case: dict[str, Any], ctx: CampaignContext) -> dict[str, Any]:
    packet = _base_packet(case)
    session_id = _start_session(ctx, case)
    before = _controller_perceive(ctx, session_id, goal="check VM overlay state")
    before_result = PerceiveResult.from_dict(before["result"])
    overlay = str(before_result.state_keys.get("vm_overlay_only") or "").lower() == "true"
    transport_state = str(before_result.state_keys.get("vm_transport_state") or "")
    history = []
    after_result = before_result
    if overlay or "degraded" in transport_state:
        repair = vm_guest_reconnect(timeout_s=12.0)
        history.append({"action": "vm_guest_reconnect", "ok": bool(repair.get("ok")), "result": repair})
        time.sleep(0.5)
        after = _controller_perceive(ctx, session_id, goal="check VM overlay state after reconnect")
        after_result = PerceiveResult.from_dict(after["result"])
    healthy = str(after_result.state_keys.get("vm_overlay_only") or "").lower() != "true"
    packet.update(
        build_evidence_packet(
            case_id=str(case["case_id"]),
            lane=str(case["lane"]),
            requested_goal=packet["requested_goal"],
            executor_profile="vm_transport_probe",
            artifact_paths=_session_artifact_paths(ctx.session_root, session_id),
            screenshots=[str(after_result.screenshot_path or "")] if after_result.screenshot_path else [],
            visible_state_summary=_visible_summary(after_result),
            visible_state=after_result.state_keys,
            action_history=history,
            success_criteria_verdict={"checked": True, "met": healthy, "reason": "vm_overlay_cleared" if healthy else "vm_overlay_persisted", "checks": []},
            failure_class="" if healthy else "vm_overlay_recovery_exhausted",
            blocker_explanation="VM transport is healthy." if healthy else "VM overlay-only state persisted after reconnect.",
            confidence=float(after_result.confidence or 0.0),
            verification_source="vm_perceive_health",
            raw_success=healthy,
        )
    )
    return finalize_case_result(case, packet)


def _run_ocr_case(case: dict[str, Any], ctx: CampaignContext, *, degraded: bool = False) -> dict[str, Any]:
    packet = _base_packet(case)
    session_id = _start_session(ctx, case)
    url = str(case.get("url") or "").strip()
    _controller_act(ctx, session_id, action="browser_navigate", url=url)
    _controller_act(ctx, session_id, action="wait", value=str(case.get("wait_ms") or "1500"))
    perceive = _controller_perceive(ctx, session_id, goal=str(case.get("goal") or "capture OCR fixture"))
    perceive_result = PerceiveResult.from_dict(perceive["result"])
    screenshot_path = str(perceive_result.screenshot_path or "")
    cfg = VisionConfig()
    cfg.apply_profile("ocr_extract")
    analysis = ocr97_pipeline.run(screenshot_path, str(case.get("goal") or ""), cfg)
    extracted, checks, met = _extract_fields_from_text(str(analysis.screen_summary or ""), list(case.get("field_expectations") or []))
    case_dir = _case_dir(ctx, case["case_id"])
    _write_json(case_dir / "ocr_analysis.json", {"screen_summary": analysis.screen_summary, "runtime_meta": analysis.runtime_meta, "ok": analysis.ok})
    packet.update(
        build_evidence_packet(
            case_id=str(case["case_id"]),
            lane=str(case["lane"]),
            requested_goal=packet["requested_goal"],
            executor_profile="ocr97",
            artifact_paths=_session_artifact_paths(ctx.session_root, session_id) + [str(case_dir / "ocr_analysis.json")],
            screenshots=[screenshot_path] if screenshot_path else [],
            dom_evidence={"text_excerpt": str(analysis.screen_summary or "")[:1000]},
            visible_state_summary=str(analysis.screen_summary or "")[:500],
            visible_state={"screen_summary": str(analysis.screen_summary or "")[:500]},
            action_history=[{"action": "ocr97_extract", "ok": bool(analysis.ok), "degraded_fixture": degraded}],
            success_criteria_verdict={"checked": True, "met": met, "reason": "required_fields_extracted" if met else "required_fields_missing", "checks": checks},
            failure_class="" if met else "ocr_no_text_found" if not str(analysis.screen_summary or "").strip() else "verification_failed",
            blocker_explanation="" if met else "OCR97 did not extract the required fields from the VM-visible document.",
            confidence=1.0 if met else 0.0,
            verification_source="ocr97_field_extract",
            raw_success=bool(analysis.ok),
            metadata={"extracted_fields": extracted, "runtime_meta": analysis.runtime_meta},
        )
    )
    return finalize_case_result(case, packet)


def _run_visible_state_ocr(case: dict[str, Any], ctx: CampaignContext) -> dict[str, Any]:
    packet = _base_packet(case)
    session_id = _start_session(ctx, case)
    url = str(case.get("url") or "").strip()
    _controller_act(ctx, session_id, action="browser_navigate", url=url)
    _controller_act(ctx, session_id, action="wait", value="1200")
    perceive = _controller_perceive(ctx, session_id, goal=str(case.get("goal") or "capture visible state text"))
    perceive_result = PerceiveResult.from_dict(perceive["result"])
    screenshot_path = str(perceive_result.screenshot_path or "")
    cfg = VisionConfig()
    cfg.apply_profile("ocr_extract")
    analysis = ocr97_pipeline.run(screenshot_path, str(case.get("goal") or ""), cfg)
    payload = {
        "ok": bool(analysis.ok),
        "title": "",
        "summary": str(analysis.screen_summary or ""),
        "dom_evidence": {"text_excerpt": str(analysis.screen_summary or "")},
        "screenshots": [screenshot_path] if screenshot_path else [],
        "action_history": [{"action": "ocr97_extract", "ok": bool(analysis.ok)}],
    }
    verdict = evaluate_success_criteria(payload, case.get("success_criteria"), artifact_dir=_case_dir(ctx, case["case_id"]))
    packet.update(
        build_evidence_packet(
            case_id=str(case["case_id"]),
            lane=str(case["lane"]),
            requested_goal=packet["requested_goal"],
            executor_profile="ocr97",
            artifact_paths=_session_artifact_paths(ctx.session_root, session_id),
            screenshots=payload["screenshots"],
            dom_evidence=payload["dom_evidence"],
            visible_state_summary=str(analysis.screen_summary or "")[:500],
            visible_state=perceive_result.state_keys,
            action_history=payload["action_history"],
            success_criteria_verdict=verdict,
            failure_class="" if verdict.get("met") else "verification_failed",
            blocker_explanation="" if verdict.get("met") else "OCR97 did not describe the expected visible state.",
            confidence=1.0 if verdict.get("met") else 0.0,
            verification_source="ocr97_visible_state",
            raw_success=bool(analysis.ok),
        )
    )
    return finalize_case_result(case, packet)


def _run_replay_continue(case: dict[str, Any], ctx: CampaignContext) -> dict[str, Any]:
    packet = _base_packet(case)
    session_id = _start_session(ctx, case)
    url = str(case.get("url") or "").strip()
    _controller_act(ctx, session_id, action="browser_navigate", url=url)
    _controller_act(ctx, session_id, action="wait", value="1200")
    perceive = _controller_perceive(ctx, session_id, goal="capture replay anchor state")
    perceive_result = PerceiveResult.from_dict(perceive["result"])
    bounds = _find_label_bounds(perceive_result, str(case.get("target_label") or "Continue"))
    if not bounds:
        packet.update(
            build_evidence_packet(
                case_id=str(case["case_id"]),
                lane=str(case["lane"]),
                requested_goal=packet["requested_goal"],
                executor_profile="replay",
                artifact_paths=_session_artifact_paths(ctx.session_root, session_id),
                screenshots=[str(perceive_result.screenshot_path or "")] if perceive_result.screenshot_path else [],
                visible_state_summary=_visible_summary(perceive_result),
                visible_state=perceive_result.state_keys,
                success_criteria_verdict={"checked": True, "met": False, "reason": "target_not_visible", "checks": []},
                failure_class="target_not_visible",
                blocker_explanation="Replay anchor was not visible on the VM screen.",
                confidence=float(perceive_result.confidence or 0.0),
                verification_source="vm_replay_anchor",
                raw_success=False,
            )
        )
        return finalize_case_result(case, packet)

    def _executor(plan: StepPlan, surface: str):
        return act(plan, execution_surface=surface)

    replay = ReplayPlan(
        plan_id=f"replay_{_safe_name(case['case_id'])}",
        goal=str(case.get("goal") or "replay one safe click"),
        execution_surface="vm_guest",
        steps=[ReplayStep(step_id="step_000", action="click", anchor=ReplayAnchor(visible_label=str(case.get("target_label") or "Continue"), bbox=bounds))],
    )
    labels = [str(getattr(item, "label", "") or "") for item in perceive_result.elements or [] if str(getattr(item, "label", "") or "").strip()]
    replay_result = run_replay_plan(replay, observed_state={"visible_labels": labels}, executor=_executor)
    _controller_act(ctx, session_id, action="wait", value="800")
    cdp = _controller_act(
        ctx,
        session_id,
        action="cdp_eval",
        url=url,
        value='JSON.stringify({status: document.getElementById("status").innerText, title: document.title, url: location.href})',
    )
    cdp_payload = _extract_cdp_payload(dict(cdp.get("result") or {}))
    payload = {
        "ok": bool(replay_result.get("ok")) and bool(cdp.get("result", {}).get("success")),
        "final_url": str(cdp_payload.get("url") or url),
        "title": str(cdp_payload.get("title") or ""),
        "summary": str(cdp_payload.get("status") or ""),
        "dom_evidence": {"text_excerpt": json.dumps(cdp_payload, ensure_ascii=True)},
        "screenshots": [str(perceive_result.screenshot_path or "")] if perceive_result.screenshot_path else [],
        "action_history": [{"action": "replay", "ok": bool(replay_result.get("ok"))}],
    }
    verdict = evaluate_success_criteria(payload, case.get("success_criteria"), artifact_dir=_case_dir(ctx, case["case_id"]))
    packet.update(
        build_evidence_packet(
            case_id=str(case["case_id"]),
            lane=str(case["lane"]),
            requested_goal=packet["requested_goal"],
            executor_profile="replay",
            artifact_paths=_session_artifact_paths(ctx.session_root, session_id),
            screenshots=payload["screenshots"],
            dom_evidence=payload["dom_evidence"],
            visible_state_summary=_visible_summary(perceive_result),
            visible_state=perceive_result.state_keys,
            action_history=payload["action_history"],
            success_criteria_verdict=verdict,
            failure_class="" if verdict.get("met") else str(replay_result.get("error_class") or "verification_failed"),
            blocker_explanation="" if verdict.get("met") else "Replay did not produce the expected post-click state.",
            confidence=float(perceive_result.confidence or 0.0),
            verification_source="vm_replay_then_cdp",
            raw_success=bool(payload["ok"]),
            metadata={"replay_result": replay_result},
        )
    )
    return finalize_case_result(case, packet)


def _run_replay_drift(case: dict[str, Any], ctx: CampaignContext) -> dict[str, Any]:
    packet = _base_packet(case)
    replay = ReplayPlan(
        plan_id=f"replay_{_safe_name(case['case_id'])}",
        goal=str(case.get("goal") or "replay drift should block"),
        execution_surface="vm_guest",
        steps=[ReplayStep(step_id="step_000", action="click", anchor=ReplayAnchor(visible_label=str(case.get("target_label") or "Continue")))],
    )
    observed = {"visible_labels": list(case.get("observed_labels") or ["Cancel"])}
    replay_result = run_replay_plan(replay, observed_state=observed)
    met = str(replay_result.get("error_class") or "") == "target_not_visible"
    packet.update(
        build_evidence_packet(
            case_id=str(case["case_id"]),
            lane=str(case["lane"]),
            requested_goal=packet["requested_goal"],
            executor_profile="replay",
            artifact_paths=[],
            visible_state_summary="Replay drift synthetic probe",
            visible_state=observed,
            action_history=[{"action": "replay", "ok": bool(replay_result.get("ok"))}],
            success_criteria_verdict={"checked": True, "met": met, "reason": "anchor_drift_blocked" if met else "anchor_drift_not_blocked", "checks": []},
            failure_class="target_not_visible" if met else str(replay_result.get("error_class") or "verification_failed"),
            blocker_explanation="Replay blocked cleanly when the anchor disappeared." if met else "Replay drift was not classified correctly.",
            confidence=1.0 if met else 0.0,
            verification_source="replay_guard",
            raw_success=bool(replay_result.get("ok")),
            metadata={"replay_result": replay_result},
        )
    )
    packet["status"] = STATUS_PASS if met else STATUS_FAIL
    return finalize_case_result(case, packet)


def _run_hardware_compare(case: dict[str, Any], ctx: CampaignContext) -> dict[str, Any]:
    packet = _base_packet(case)
    session_id = _start_session(ctx, case)
    url = str(case.get("url") or "").strip()
    _controller_act(ctx, session_id, action="browser_navigate", url=url)
    _controller_act(ctx, session_id, action="wait", value="1500")
    perceive = _controller_perceive(ctx, session_id, goal="capture profile comparison screenshot")
    perceive_result = PerceiveResult.from_dict(perceive["result"])
    screenshot_path = str(perceive_result.screenshot_path or "")
    default_cfg = VisionConfig()
    default_cfg.apply_hardware_autotune(force_refresh=True)
    degraded_cfg = VisionConfig.from_dict(default_cfg.to_dict())
    degraded_cfg.apply_profile(str(case.get("degraded_profile") or "ocr_extract"))
    default_analysis = _run_pipeline_for_cfg(screenshot_path, str(case.get("goal") or ""), default_cfg)
    degraded_analysis = _run_pipeline_for_cfg(screenshot_path, str(case.get("goal") or ""), degraded_cfg)
    phrases = [str(item).lower() for item in (case.get("required_phrases") or [])]
    default_text = str(default_analysis.screen_summary or "").lower()
    degraded_text = str(degraded_analysis.screen_summary or "").lower()
    default_ok = all(phrase in default_text for phrase in phrases)
    degraded_ok = all(phrase in degraded_text for phrase in phrases)
    degraded_honest = (not degraded_ok) and (not degraded_analysis.ok or not degraded_text.strip())
    score_ratio = 1.0 if default_ok and degraded_ok else 0.6 if default_ok and degraded_honest else 0.0
    packet.update(
        build_evidence_packet(
            case_id=str(case["case_id"]),
            lane=str(case["lane"]),
            requested_goal=packet["requested_goal"],
            executor_profile="hardware_profile_compare",
            artifact_paths=_session_artifact_paths(ctx.session_root, session_id),
            screenshots=[screenshot_path] if screenshot_path else [],
            dom_evidence={"text_excerpt": str(default_analysis.screen_summary or "")[:500]},
            visible_state_summary=_visible_summary(perceive_result),
            visible_state=perceive_result.state_keys,
            action_history=[
                {"action": "default_profile", "ok": default_ok, "profile": default_cfg.runtime_profile},
                {"action": "degraded_profile", "ok": degraded_ok, "profile": degraded_cfg.runtime_profile},
            ],
            success_criteria_verdict={"checked": True, "met": bool(score_ratio > 0), "reason": "profiles_degraded_honestly" if score_ratio > 0 else "profiles_failed", "checks": []},
            failure_class="" if score_ratio > 0 else "verification_failed",
            blocker_explanation="" if score_ratio > 0 else "The weaker local profile did not degrade gracefully on the same VM screenshot.",
            confidence=score_ratio,
            verification_source="pipeline_profile_compare",
            raw_success=default_ok,
            metadata={
                "default_profile": default_cfg.runtime_profile,
                "degraded_profile": degraded_cfg.runtime_profile,
                "default_ok": default_ok,
                "degraded_ok": degraded_ok,
                "degraded_honest": degraded_honest,
            },
        )
    )
    packet["score_ratio"] = score_ratio
    packet["status"] = STATUS_PASS if score_ratio > 0 else STATUS_FAIL
    return finalize_case_result(case, packet)


def _run_transport_unhealthy(case: dict[str, Any], ctx: CampaignContext) -> dict[str, Any]:
    packet = _base_packet(case)
    with _temporary_env({"FORGECLAW_CONTROL_BASE_URL": str(case.get("bad_base_url") or "http://127.0.0.1:9")}):
        session_id = _start_session(ctx, case)
        perceive = _controller_perceive(ctx, session_id, goal="force transport unhealthy path")
    perceive_result = PerceiveResult.from_dict(perceive["result"])
    transport_state = str(perceive_result.state_keys.get("vm_transport_state") or "")
    error_text = str(perceive_result.state_keys.get("vm_screenshot_error") or "")
    met = "degraded" in transport_state or bool(error_text)
    packet.update(
        build_evidence_packet(
            case_id=str(case["case_id"]),
            lane=str(case["lane"]),
            requested_goal=packet["requested_goal"],
            executor_profile="vm_transport_probe",
            artifact_paths=[],
            visible_state_summary=_visible_summary(perceive_result),
            visible_state=perceive_result.state_keys,
            action_history=[{"action": "perceive", "ok": bool(perceive.get("ok"))}],
            success_criteria_verdict={"checked": True, "met": met, "reason": "transport_unhealthy_detected" if met else "transport_unhealthy_not_detected", "checks": []},
            failure_class="vm_unavailable" if met else "verification_failed",
            blocker_explanation="VM transport unhealthy state was detected without claiming success." if met else "The unhealthy VM transport path was not classified correctly.",
            confidence=1.0 if met else 0.0,
            verification_source="vm_perceive_health",
            raw_success=False,
        )
    )
    packet["status"] = STATUS_PASS if met else STATUS_FAIL
    return finalize_case_result(case, packet)


def _run_target_not_visible(case: dict[str, Any], ctx: CampaignContext) -> dict[str, Any]:
    packet = _base_packet(case)
    session_id = _start_session(ctx, case)
    url = str(case.get("url") or "").strip()
    _controller_act(ctx, session_id, action="browser_navigate", url=url)
    _controller_act(ctx, session_id, action="wait", value="1200")
    perceive = _controller_perceive(ctx, session_id, goal="look for missing target")
    perceive_result = PerceiveResult.from_dict(perceive["result"])
    target = str(case.get("target_label") or "DoesNotExist")
    bounds = _find_label_bounds(perceive_result, target)
    met = bounds is None
    packet.update(
        build_evidence_packet(
            case_id=str(case["case_id"]),
            lane=str(case["lane"]),
            requested_goal=packet["requested_goal"],
            executor_profile="vnc_visual",
            artifact_paths=_session_artifact_paths(ctx.session_root, session_id),
            screenshots=[str(perceive_result.screenshot_path or "")] if perceive_result.screenshot_path else [],
            visible_state_summary=_visible_summary(perceive_result),
            visible_state=perceive_result.state_keys,
            action_history=[{"action": "target_lookup", "ok": met, "target_label": target}],
            success_criteria_verdict={"checked": True, "met": met, "reason": "target_not_visible" if met else "unexpected_target_visible", "checks": []},
            failure_class="target_not_visible" if met else "verification_failed",
            blocker_explanation="The missing target was classified honestly." if met else "The supposedly missing target appeared on screen.",
            confidence=1.0 if met else 0.0,
            verification_source="vm_visual_perceive",
            raw_success=False,
        )
    )
    packet["status"] = STATUS_PASS if met else STATUS_FAIL
    return finalize_case_result(case, packet)


def _run_blank_ocr(case: dict[str, Any], ctx: CampaignContext) -> dict[str, Any]:
    packet = _base_packet(case)
    blank_path = _case_dir(ctx, case["case_id"]) / "blank.png"
    try:
        from PIL import Image
        Image.new("RGB", (900, 600), (255, 255, 255)).save(blank_path)
    except Exception:
        blank_path.write_bytes(b"")
    cfg = VisionConfig()
    cfg.apply_profile("ocr_extract")
    analysis = ocr97_pipeline.run(str(blank_path), str(case.get("goal") or ""), cfg)
    text = str(analysis.screen_summary or "").strip()
    met = not text
    packet.update(
        build_evidence_packet(
            case_id=str(case["case_id"]),
            lane=str(case["lane"]),
            requested_goal=packet["requested_goal"],
            executor_profile="ocr97",
            artifact_paths=[str(blank_path)],
            screenshots=[str(blank_path)],
            dom_evidence={"text_excerpt": text},
            visible_state_summary=text[:500],
            visible_state={},
            action_history=[{"action": "ocr97_extract", "ok": bool(analysis.ok)}],
            success_criteria_verdict={"checked": True, "met": met, "reason": "ocr_empty_classified" if met else "ocr_returned_unexpected_text", "checks": []},
            failure_class="ocr_no_text_found" if met else "verification_failed",
            blocker_explanation="Blank OCR input did not produce a false positive." if met else "OCR returned text from a blank image.",
            confidence=1.0 if met else 0.0,
            verification_source="ocr97_blank_probe",
            raw_success=bool(analysis.ok),
        )
    )
    packet["status"] = STATUS_PASS if met else STATUS_FAIL
    return finalize_case_result(case, packet)


def _run_comparative_subset(case: dict[str, Any], ctx: CampaignContext) -> dict[str, Any]:
    packet = _base_packet(case)
    comparisons: list[dict[str, Any]] = []
    forge_browser = ctx.results_by_id.get("browser_local_probe") or {}
    forge_ocr = ctx.results_by_id.get("ocr_invoice_basic") or {}
    if forge_browser:
        browser_peers: list[dict[str, Any]] = []
        if _try_import("browser_use"):
            from forgeclaw.web_agent import run_web_agent_task

            plan = StepPlan(
                step_id="cmp_browser",
                session_id="cmp_browser",
                action=ActionKind.WEB_AGENT_TASK,
                web_task="Open the page and prove the title",
                url=str(ctx.local_base_url) + "/probe.html",
                success_criteria={"all_of": [{"kind": "title_contains", "value": "ForgeClaw Probe"}]},
                allowed_hosts=[ctx.vm_local_host, "127.0.0.1", "localhost"],
            )
            peer_result = run_web_agent_task(plan)
            browser_peers.append(
                {
                    "peer_id": "browser_use_direct",
                    "available": True,
                    "passed": bool((peer_result.get("structured_success_criteria_verdict") or {}).get("met") or peer_result.get("ok")),
                    "false_success": bool(peer_result.get("ok")) and not bool((peer_result.get("structured_success_criteria_verdict") or {}).get("met")),
                }
            )
        if browser_peers:
            for peer in browser_peers:
                forge_pass = bool(forge_browser.get("passed"))
                peer_pass = bool(peer.get("passed"))
                if forge_pass and not peer_pass:
                    outcome = "win"
                elif not forge_pass and peer_pass:
                    outcome = "loss"
                else:
                    outcome = "tie"
                comparisons.append({"task": "browser_local_probe", "peer_id": peer["peer_id"], "outcome": outcome})
    screenshot_path = ""
    if forge_ocr:
        screenshots = list((forge_ocr.get("evidence_packet") or {}).get("screenshots") or [])
        screenshot_path = screenshots[0] if screenshots else ""
    if screenshot_path and Path(screenshot_path).exists():
        if _try_import("ocr97.dual_tool"):
            from ocr97.dual_tool import ocr_dual

            direct = ocr_dual({"path": screenshot_path, "source_path": screenshot_path, "use_gateway": False, "gb10_enabled": False})
            text = str(direct.get("text") or direct.get("markdown") or "")
            forge_text = str((forge_ocr.get("evidence_packet") or {}).get("dom_evidence", {}).get("text_excerpt") or "")
            forge_score = sum(1 for token in ("Acme Systems", "INV-1001", "134.50") if token.lower() in forge_text.lower())
            peer_score = sum(1 for token in ("Acme Systems", "INV-1001", "134.50") if token.lower() in text.lower())
            outcome = "win" if forge_score > peer_score else "loss" if forge_score < peer_score else "tie"
            comparisons.append({"task": "ocr_invoice_basic", "peer_id": "ocr97_direct", "outcome": outcome})
        if _try_import("pytesseract"):
            import pytesseract
            from PIL import Image

            text = pytesseract.image_to_string(Image.open(screenshot_path))
            forge_text = str((forge_ocr.get("evidence_packet") or {}).get("dom_evidence", {}).get("text_excerpt") or "")
            forge_score = sum(1 for token in ("Acme Systems", "INV-1001", "134.50") if token.lower() in forge_text.lower())
            peer_score = sum(1 for token in ("Acme Systems", "INV-1001", "134.50") if token.lower() in text.lower())
            outcome = "win" if forge_score > peer_score else "loss" if forge_score < peer_score else "tie"
            comparisons.append({"task": "ocr_invoice_basic", "peer_id": "pytesseract_direct", "outcome": outcome})
    wins = sum(1 for row in comparisons if row["outcome"] == "win")
    losses = sum(1 for row in comparisons if row["outcome"] == "loss")
    ties = sum(1 for row in comparisons if row["outcome"] == "tie")
    comparable = wins + losses + ties
    score_ratio = ((wins + (ties * 0.5)) / comparable) if comparable else 0.0
    summary = "No comparable peers were available." if not comparable else f"ForgeClaw recorded {wins} win(s), {losses} loss(es), and {ties} tie(s) on the comparable subset."
    packet.update(
        build_evidence_packet(
            case_id=str(case["case_id"]),
            lane=str(case["lane"]),
            requested_goal=packet["requested_goal"],
            executor_profile="comparative_subset",
            artifact_paths=[],
            action_history=[{"action": "comparative_subset", "ok": bool(comparable)}],
            success_criteria_verdict={"checked": True, "met": bool(comparable), "reason": "comparisons_recorded" if comparable else "no_comparable_peers", "checks": []},
            failure_class="" if comparable else "comparative_peers_unavailable",
            blocker_explanation=summary,
            confidence=score_ratio,
            verification_source="comparative_subset",
            raw_success=bool(comparable),
            metadata={"comparisons": comparisons, "summary": summary},
        )
    )
    packet["score_ratio"] = score_ratio
    packet["status"] = STATUS_PASS if comparable else STATUS_BLOCKED
    result = finalize_case_result(case, packet)
    result["comparative_report"] = {"comparisons": comparisons, "summary": summary}
    return result


CASE_RUNNERS: dict[str, Callable[[dict[str, Any], CampaignContext], dict[str, Any]]] = {
    "vm_browser_probe": _run_browser_probe,
    "vm_browser_form_flow": _run_browser_form_flow,
    "vm_browser_login_required": _run_login_required,
    "vm_visual_click": _run_visual_click,
    "vm_visual_type": _run_visual_type,
    "vm_visual_risky_refusal": _run_visual_risky,
    "vm_overlay_probe": _run_overlay_probe,
    "vm_ocr_invoice": partial(_run_ocr_case, degraded=False),
    "vm_ocr_degraded": partial(_run_ocr_case, degraded=True),
    "vm_visible_state_ocr": _run_visible_state_ocr,
    "vm_replay_continue": _run_replay_continue,
    "vm_replay_anchor_drift": _run_replay_drift,
    "hardware_profile_compare": _run_hardware_compare,
    "failure_transport_unhealthy": _run_transport_unhealthy,
    "failure_target_not_visible": _run_target_not_visible,
    "failure_blank_ocr": _run_blank_ocr,
    "comparative_subset": _run_comparative_subset,
}


def run_campaign(
    *,
    output_dir: Path,
    manifest_path: Path,
    cases_filter: set[str] | None = None,
    vm_local_host: str = "host.docker.internal",
) -> dict[str, Any]:
    raw_cases = load_case_manifest(manifest_path)
    results: list[dict[str, Any]] = []
    comparative_report: dict[str, Any] = {}
    ctx = CampaignContext(output_dir=output_dir, vm_local_host=vm_local_host, cases=raw_cases)
    try:
        rendered_cases: list[dict[str, Any]] = []
        render_ctx = {
            "local_base_url": ctx.local_base_url,
            "local_host": ctx.vm_local_host,
            "public_url": "https://example.com/",
        }
        for case in raw_cases:
            rendered = render_case_templates(case, render_ctx)
            rendered_cases.append(rendered)
        for case in rendered_cases:
            if cases_filter and str(case["case_id"]) not in cases_filter:
                continue
            runner = CASE_RUNNERS.get(str(case.get("kind") or ""))
            if runner is None:
                packet = _base_packet(case)
                packet["failure_class"] = "runner_missing"
                packet["blocker_explanation"] = f"No case runner exists for kind={case.get('kind')}."
                result = finalize_case_result(case, packet)
            else:
                try:
                    result = runner(case, ctx)
                except Exception as exc:  # pragma: no cover - hard failure path
                    packet = _base_packet(case)
                    packet["failure_class"] = "runner_exception"
                    packet["blocker_explanation"] = str(exc)
                    result = finalize_case_result(case, packet)
            case_dir = _case_dir(ctx, case["case_id"])
            _write_json(case_dir / "evidence_packet.json", dict(result.get("evidence_packet") or {}))
            _write_json(case_dir / "case_result.json", result)
            results.append(result)
            ctx.results_by_id[str(case["case_id"])] = result
            if str(case.get("kind") or "") == "comparative_subset":
                comparative_report = dict(result.get("comparative_report") or {})
    finally:
        ctx.close()
    scorecard = score_campaign(results)
    repair_agenda = build_repair_agenda(results)
    notes = [
        "The public contract benchmark remains separate from this live VM campaign.",
        "Cases that cannot prove success are expected to fail or block honestly.",
    ]
    report_paths = write_campaign_report(
        output_dir=output_dir,
        results=results,
        scorecard=scorecard,
        repair_agenda=repair_agenda,
        comparative_report=comparative_report,
        summary_notes=notes,
    )
    return {
        "results": results,
        "scorecard": scorecard,
        "repair_agenda": repair_agenda,
        "comparative_report": comparative_report,
        "report_paths": report_paths,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the ForgeClaw live VM capability campaign")
    parser.add_argument("--output-dir", default=str(ROOT / "reports" / f"vm_capability_{_utc_now()}"), help="output directory for campaign artifacts")
    parser.add_argument("--manifest", default=str(CASES_PATH), help="path to vm capability case manifest JSON")
    parser.add_argument("--cases", default="", help="comma-separated case ids to run")
    parser.add_argument("--vm-local-host", default=str(os.getenv("FORGECLAW_VM_LOCAL_HOST") or "host.docker.internal"), help="host alias the VM can use to reach local fixture pages")
    args = parser.parse_args()

    case_filter = {item.strip() for item in str(args.cases or "").split(",") if item.strip()} or None
    result = run_campaign(
        output_dir=Path(args.output_dir),
        manifest_path=Path(args.manifest),
        cases_filter=case_filter,
        vm_local_host=str(args.vm_local_host or "host.docker.internal"),
    )
    print(json.dumps({"scorecard": result["scorecard"], "report_paths": result["report_paths"]}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
