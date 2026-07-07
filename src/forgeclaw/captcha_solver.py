"""
CAPTCHA solving strategies for ForgeClaw VM automation.

Strategy hierarchy:

  1. undetected-chromedriver (always active in VM)
     aegis-vm-chrome wraps UC 3.5.5 — spoofs browser fingerprint so most CAPTCHAs
     never appear. Verify: /tmp/aegis_uc_last_launch.json  (ok=true, fallback=false)

  2. Checkbox click (captcha_checkbox kind)
     "Verify you are human" checkbox — ForgeClaw clicks it directly.
     Handled by _forgeclaw_vm_captcha_assist_payload without this module.

  3. VLM local solve (captcha_escalated, image challenges, captcha_gate)
     Uses qwen3-vl:32b (already in VM Ollama) with coordinate-focused prompts.
     Screenshot is auto-cropped to the CAPTCHA widget before sending.
     Returns exact grid cell positions or text for ForgeClaw to act on.
     Free, local. ~15-60s.

  4. Human fallback
     If VLM fails, notify operator via Argus.

When to use each strategy:
  - captcha_checkbox:         strategy "click" (no solver needed)
  - captcha_escalated (grid): strategy "vlm", fallback "human"
  - captcha_gate (any):       strategy "vlm", fallback "human"
  - unknown/fallback:         strategy "human"
"""
from __future__ import annotations

import base64
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .hardware import detect_hardware_snapshot


def _vlm_ollama_url() -> str:
    return str(
        os.getenv("FORGECLAW_CAPTCHA_OLLAMA_URL")
        or os.getenv("FORGECLAW_OLLAMA_URL")
        or os.getenv("AEGIS_MINICPM_OLLAMA_URL")
        or os.getenv("OLLAMA_URL")
        or "http://127.0.0.1:11434"
    ).rstrip("/")


def _vlm_model() -> str:
    configured = str(
        os.getenv("FORGECLAW_CAPTCHA_VLM_MODEL")
        or os.getenv("AEGIS_CAPTCHA_VLM_MODEL")
        or ""
    ).strip()
    if configured:
        return configured
    snapshot = detect_hardware_snapshot()
    if snapshot.qwen_candidates:
        return str(snapshot.qwen_candidates[0])
    if snapshot.minicpm_candidates:
        return str(snapshot.minicpm_candidates[0])
    return "minicpm-v:latest"


def available_strategies(captcha_kind: str, provider: str) -> list[str]:
    """Return ordered list of applicable strategies for a given CAPTCHA kind."""
    if captcha_kind == "captcha_checkbox":
        return ["click"]
    return ["vlm", "human"]


def solver_configured() -> dict[str, Any]:
    """Report current solver configuration."""
    return {
        "vlm_url": _vlm_ollama_url(),
        "vlm_model": _vlm_model(),
    }


# ── screenshot cropping ───────────────────────────────────────────────────────

def _crop_to_captcha_widget(img_path: Path) -> Path:
    """
    Crop screenshot to just the CAPTCHA widget area.
    Strategy:
      1. Find the largest high-contrast rectangular region (widget border detection).
      2. Fallback: center 60% width x middle-bottom 65% height — where CAPTCHAs live.
    Returns path to cropped image (temp file), or original if crop fails.
    """
    try:
        from PIL import Image, ImageFilter, ImageOps
        import numpy as np

        img = Image.open(img_path).convert("RGB")
        w, h = img.size

        # Convert to grayscale and find edges
        gray = ImageOps.grayscale(img)
        edges = gray.filter(ImageFilter.FIND_EDGES)

        # Build row/col edge density to find widget boundaries
        arr = list(edges.getdata())
        rows = [arr[i * w:(i + 1) * w] for i in range(h)]

        def _row_density(row):
            return sum(1 for p in row if p > 30) / w

        def _col_density(col_idx):
            return sum(1 for row in rows if row[col_idx] > 30) / h

        # Find top/bottom by looking for dense horizontal edge bands
        row_d = [_row_density(r) for r in rows]
        col_d = [_col_density(c) for c in range(w)]

        threshold = 0.08
        dense_rows = [i for i, d in enumerate(row_d) if d > threshold]
        dense_cols = [i for i, d in enumerate(col_d) if d > threshold]

        if len(dense_rows) > 20 and len(dense_cols) > 20:
            top = max(0, dense_rows[0] - 10)
            bottom = min(h, dense_rows[-1] + 10)
            left = max(0, dense_cols[0] - 10)
            right = min(w, dense_cols[-1] + 10)
            # Sanity check: crop must be at least 150x150 and at most 85% of screen
            cw, ch = right - left, bottom - top
            if cw >= 150 and ch >= 150 and cw <= w * 0.85 and ch <= h * 0.85:
                cropped = img.crop((left, top, right, bottom))
                tmp = Path(tempfile.mktemp(suffix="_captcha_crop.png"))
                cropped.save(tmp)
                return tmp
    except Exception:
        pass

    # Fallback: center 60% wide, rows 25%-90% tall (avoids browser chrome)
    try:
        from PIL import Image
        img = Image.open(img_path).convert("RGB")
        w, h = img.size
        left = int(w * 0.20)
        right = int(w * 0.80)
        top = int(h * 0.25)
        bottom = int(h * 0.90)
        cropped = img.crop((left, top, right, bottom))
        tmp = Path(tempfile.mktemp(suffix="_captcha_crop.png"))
        cropped.save(tmp)
        return tmp
    except Exception:
        pass

    return img_path


# ── VLM prompts ───────────────────────────────────────────────────────────────

_JSON_SCHEMA = '''{
  "type": "grid | click | checkbox | text | audio | slider | other",
  "selections": ["row 1 col 1", "row 2 col 3", ...],
  "coordinates": [[x1, y1], [x2, y2], ...],
  "text": "characters to type if type=text",
  "confidence": 0-100,
  "explanation": "one sentence"
}'''

_PROMPT_GRID = f"""You are an expert CAPTCHA solver. Analyze this CAPTCHA grid challenge screenshot.

Rules:
- Identify the task instruction visible on screen (e.g. "Select all images with traffic lights").
- Identify the grid dimensions (3x3, 4x4, etc.).
- List every tile that matches the task. Use 1-based indexing from top-left.
- Only include tiles you are confident about.
- If no tiles match and a Skip button is visible, set type="click" and selections=["Skip"].

Output ONLY valid JSON in this exact format, nothing else:
{_JSON_SCHEMA}"""

_PROMPT_GATE = f"""You are an expert CAPTCHA solver. Analyze this CAPTCHA screenshot.

Rules:
- Determine the CAPTCHA type: grid, click, checkbox, text, audio, slider, or other.
- For grid: list matching tiles as "row R col C" (1-based, top-left origin). Include pixel coordinates of each tile center.
- For text: transcribe the exact distorted characters into the "text" field.
- For slider: estimate drag distance as a percentage in "explanation" and set coordinates to [[start_x, y], [end_x, y]].
- For checkbox: set type="checkbox", coordinates to the checkbox center pixel.
- For audio button: set type="audio", coordinates to the audio icon pixel.
- Set confidence 0-100 based on how certain you are.

Output ONLY valid JSON in this exact format, nothing else:
{_JSON_SCHEMA}"""

_PROMPT_TEXT = f"""You are an expert CAPTCHA solver. Analyze this text CAPTCHA screenshot.

Rules:
- Transcribe the distorted or obscured characters exactly as shown.
- Letters and numbers only. Case-sensitive if you can determine case.
- If uncertain about a character, make your best guess — do not skip it.

Output ONLY valid JSON in this exact format, nothing else:
{_JSON_SCHEMA}"""

_PROMPT_GENERIC = f"""You are an expert CAPTCHA solver. Analyze this CAPTCHA screenshot.

Rules:
- Determine the type: grid, click, checkbox, text, audio, slider, or other.
- Provide exact positions. For grids use "row R col C" (1-based). For clicks use pixel coordinates.
- Set confidence 0-100.

Output ONLY valid JSON in this exact format, nothing else:
{_JSON_SCHEMA}"""


def _prompt_for_kind(captcha_kind: str, provider: str) -> str:
    if captcha_kind == "captcha_escalated":
        return _PROMPT_GRID
    if provider in ("google_recaptcha", "hcaptcha"):
        return _PROMPT_GATE
    if captcha_kind == "captcha_text":
        return _PROMPT_TEXT
    return _PROMPT_GENERIC


def _parse_vlm_response(raw: str) -> dict[str, Any]:
    """Extract JSON from VLM response, tolerating markdown fences and leading text."""
    text = raw.strip()
    # Strip markdown code fences
    for fence in ("```json", "```"):
        if fence in text:
            parts = text.split(fence)
            for part in parts:
                candidate = part.split("```")[0].strip()
                if candidate.startswith("{"):
                    text = candidate
                    break
    # Find first { ... } block
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            pass
    return {"type": "other", "selections": [], "coordinates": [], "confidence": 0, "explanation": raw[:200]}


# ── VLM local solver ──────────────────────────────────────────────────────────

def solve_with_vlm(screenshot_path: str, captcha_kind: str = "", provider: str = "") -> dict[str, Any]:
    """
    Crop screenshot to CAPTCHA widget, then use qwen3-vl:32b to solve it.
    Returns coordinate-level click instructions for ForgeClaw to act on.
    """
    import urllib.request

    try:
        img_path = Path(screenshot_path)
        if not img_path.exists():
            return {"ok": False, "strategy": "vlm", "error": "screenshot_not_found"}

        cropped_path = _crop_to_captcha_widget(img_path)
        was_cropped = cropped_path != img_path

        with open(cropped_path, "rb") as f:
            img_b64 = base64.b64encode(f.read()).decode()

        # Clean up temp crop file
        if was_cropped:
            try:
                cropped_path.unlink()
            except Exception:
                pass

        prompt = _prompt_for_kind(captcha_kind, provider)
        ollama_url = _vlm_ollama_url()
        model = _vlm_model()

        payload = json.dumps({
            "model": model,
            "prompt": prompt,
            "images": [img_b64],
            "stream": False,
            "options": {"temperature": 0.1},
        }).encode()

        req = urllib.request.Request(
            f"{ollama_url}/api/generate",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=90) as resp:
            body = json.loads(resp.read().decode())

        raw = str(body.get("response") or "").strip()
        if not raw:
            return {"ok": False, "strategy": "vlm", "error": "empty_response"}

        parsed = _parse_vlm_response(raw)
        confidence = int(parsed.get("confidence") or 0)

        # Build a human-readable instruction from the structured result
        captcha_type = str(parsed.get("type") or "other")
        selections = parsed.get("selections") or []
        coords = parsed.get("coordinates") or []
        text_answer = str(parsed.get("text") or "")
        explanation = str(parsed.get("explanation") or "")

        if captcha_type == "grid" and selections:
            instruction = f"Click tiles: {', '.join(str(s) for s in selections)}. Then click Verify."
        elif captcha_type == "text" and text_answer:
            instruction = f"Type: {text_answer}"
        elif captcha_type == "checkbox":
            instruction = "Click the checkbox."
        elif captcha_type == "audio":
            instruction = "Click the audio challenge button."
        elif captcha_type == "slider" and coords:
            instruction = f"Drag slider from {coords[0]} to {coords[-1]}."
        elif captcha_type == "click" and selections:
            instruction = f"Click: {', '.join(str(s) for s in selections)}"
        elif coords:
            instruction = f"Click coordinates: {coords[0]}"
        else:
            instruction = explanation or raw[:300]

        return {
            "ok": True,
            "strategy": "vlm",
            "instruction": instruction,
            "click_guidance": instruction,
            "parsed": parsed,
            "captcha_type": captcha_type,
            "selections": selections,
            "coordinates": coords,
            "confidence": confidence,
            "provider": provider,
            "kind": captcha_kind,
            "was_cropped": was_cropped,
            "model": model,
        }
    except Exception as exc:
        return {"ok": False, "strategy": "vlm", "error": str(exc)}


# ── CDP token injection script ────────────────────────────────────────────────

def make_token_inject_script(token: str, provider: str, cdp_port: int = 9222) -> str:
    """
    Build a Python script (for docker_container_exec) that injects a solved token
    into the browser via Chrome CDP Runtime.evaluate.
    """
    safe_token = json.dumps(str(token))
    safe_provider = str(provider)

    if safe_provider == "google_recaptcha":
        js_expr = f"""
(function() {{
  var el = document.getElementById('g-recaptcha-response');
  if (!el) {{ el = document.querySelector('[name=g-recaptcha-response]'); }}
  if (el) {{ el.value = {safe_token}; el.style.display = 'block'; }}
  if (window.___grecaptcha_cfg) {{
    var clients = Object.values(window.___grecaptcha_cfg.clients || {{}});
    for (var c of clients) {{
      for (var k of Object.keys(c || {{}})) {{
        var cb = ((c[k] || {{}}).callback);
        if (typeof cb === 'function') {{ try {{ cb({safe_token}); }} catch(e) {{}} }}
      }}
    }}
  }}
  return 'recaptcha_token_injected';
}})()
""".strip()
    elif safe_provider == "hcaptcha":
        js_expr = f"""
(function() {{
  var el = document.querySelector('[name=h-captcha-response]') || document.querySelector('.h-captcha textarea');
  if (el) {{ el.value = {safe_token}; }}
  if (window.hcaptcha) {{ try {{ window.hcaptcha.submit(); }} catch(e) {{}} }}
  return 'hcaptcha_token_injected';
}})()
""".strip()
    elif safe_provider == "cloudflare_turnstile":
        js_expr = f"""
(function() {{
  var el = document.querySelector('[name=cf-turnstile-response]');
  if (el) {{ el.value = {safe_token}; }}
  return 'turnstile_token_injected';
}})()
""".strip()
    else:
        js_expr = f"'unsupported_provider_{safe_provider}'"

    return f'''
import asyncio
import json
import urllib.request
import websockets

CDP_PORT = {int(cdp_port)}
EXPRESSION = {json.dumps(js_expr)}


def http_json(url):
    with urllib.request.urlopen(url, timeout=8) as r:
        return json.loads(r.read().decode())


async def inject():
    targets = http_json(f"http://127.0.0.1:{{CDP_PORT}}/json/list")
    page = next((t for t in targets if t.get("type") == "page"), None)
    if not page:
        print(json.dumps({{"ok": False, "error": "no_page_target"}}))
        return
    ws_url = page["webSocketDebuggerUrl"]
    msg_id = 1
    async with websockets.connect(ws_url, ping_interval=None) as ws:
        await ws.send(json.dumps({{"id": msg_id, "method": "Runtime.evaluate",
            "params": {{"expression": EXPRESSION, "returnByValue": True}}}}))
        resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        result = (resp.get("result") or {{}}).get("result") or {{}}
        print(json.dumps({{"ok": True, "value": result.get("value"), "resp": resp}}))


asyncio.run(inject())
'''.strip()
