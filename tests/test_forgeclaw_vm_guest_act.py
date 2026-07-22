from pathlib import Path
import sys
from types import SimpleNamespace
import requests

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from forgeclaw.act import act
from forgeclaw.contracts import StepPlan
from forgeclaw.state import ActionKind
from forgeclaw.surface import resolve_surface_contract


def _fake_response(payload, status_code=200):
    return SimpleNamespace(status_code=status_code, json=lambda: dict(payload))


def test_vm_guest_type_slow_uses_guest_keyboard_route(monkeypatch):
    monkeypatch.setenv("AEGIS_LOCAL_TOKEN", "pytest-local-token")
    calls = []

    def _post(url, json=None, headers=None, timeout=0):
        calls.append((url, dict(json or {}), headers or {}, timeout))
        return _fake_response({"ok": True, "action": "forgeclaw_vm_keyboard"}, 200)

    monkeypatch.setattr("forgeclaw.act.requests.post", _post)
    plan = StepPlan(step_id="s1", session_id="sid", action=ActionKind.TYPE_SLOW, value="hello")
    rec = act(plan, execution_surface="vm_guest")
    assert rec.success is True
    assert calls
    assert calls[0][0].endswith("/forgeclaw/vm/keyboard")
    assert calls[0][1]["text"] == "hello"
    assert calls[0][2]["X-Aegis-Token"] == "pytest-local-token"
    assert calls[0][2]["X-ForgeClaw-Token"] == "pytest-local-token"


def test_vm_guest_click_requires_coords(monkeypatch):
    plan = StepPlan(step_id="s2", session_id="sid", action=ActionKind.CLICK, target_key="button")
    rec = act(plan, execution_surface="vm_guest")
    assert rec.success is False
    assert str(rec.error or "").startswith("unsupported_in_vm_guest:coords_required")


def test_desktop_host_act_requires_env_unlock(monkeypatch):
    monkeypatch.delenv("FORGECLAW_ALLOW_HOST_INPUT", raising=False)
    monkeypatch.delenv("FORGECLAW_NATIVE_DESKTOP_CONTROL", raising=False)
    monkeypatch.delenv("FORGECLAW_SURFACE", raising=False)
    monkeypatch.delenv("FORGECLAW_ALLOW_NATIVE", raising=False)
    plan = StepPlan(step_id="desktop-block", session_id="sid", action=ActionKind.TYPE_SLOW, value="nope")

    rec = act(plan, execution_surface="desktop_host")

    assert rec.success is False
    assert rec.error_class == "native_desktop_blocked"
    assert rec.raw_result["surface"]["surface"] == "native"
    assert rec.raw_result["surface"]["risk_level"] == "elevated"


def test_native_surface_requires_explicit_public_unlock(monkeypatch):
    monkeypatch.setenv("FORGECLAW_SURFACE", "native")
    monkeypatch.delenv("FORGECLAW_ALLOW_NATIVE", raising=False)

    contract = resolve_surface_contract("native")

    assert contract.ok is False
    assert contract.failure_class == "native_desktop_blocked"


def test_native_surface_contract_records_elevated_runtime_proof(monkeypatch):
    monkeypatch.setenv("FORGECLAW_SURFACE", "native")
    monkeypatch.setenv("FORGECLAW_ALLOW_NATIVE", "1")
    monkeypatch.setenv("FORGECLAW_HOST_LABEL", "redacted-host")

    contract = resolve_surface_contract("native")
    payload = contract.to_dict()

    assert contract.ok is True
    assert payload["surface"] == "native"
    assert payload["native_mode_enabled"] is True
    assert payload["operator_approved_native"] is True
    assert payload["host_name"] == "redacted-host"
    assert payload["display_target"] == "primary_desktop"
    assert payload["risk_level"] == "elevated"


def test_unknown_surface_fails_closed():
    contract = resolve_surface_contract("mystery_surface")

    assert contract.ok is False
    assert contract.surface == "unknown"
    assert contract.failure_class == "surface_unknown"


def test_native_surface_blocks_credential_entry_even_when_unlocked(monkeypatch):
    monkeypatch.setenv("FORGECLAW_SURFACE", "native")
    monkeypatch.setenv("FORGECLAW_ALLOW_NATIVE", "1")
    plan = StepPlan(step_id="native-credential", session_id="sid", action=ActionKind.TYPE_SLOW, value="password: secret")

    rec = act(plan, execution_surface="native")

    assert rec.success is False
    assert rec.error_class == "credential_prompt_detected"


def test_native_surface_blocks_risky_action_without_review(monkeypatch):
    monkeypatch.setenv("FORGECLAW_SURFACE", "native")
    monkeypatch.setenv("FORGECLAW_ALLOW_NATIVE", "1")
    monkeypatch.delenv("FORGECLAW_NATIVE_REVIEW_APPROVED", raising=False)
    plan = StepPlan(step_id="native-risk", session_id="sid", action=ActionKind.CLICK, target_key="Submit order")

    rec = act(plan, execution_surface="native")

    assert rec.success is False
    assert rec.error_class == "risky_action_requires_review"


def test_vm_guest_browser_navigate_uses_browser_open_url_route(monkeypatch):
    calls = []

    def _post(url, json=None, headers=None, timeout=0):
        calls.append((url, dict(json or {}), headers or {}, timeout))
        return _fake_response({"ok": True, "action": "forgeclaw_vm_browser_open_url", "final_url": "http://example"}, 200)

    monkeypatch.setattr("forgeclaw.act.requests.post", _post)
    plan = StepPlan(step_id="s3", session_id="sid", action=ActionKind.BROWSER_NAVIGATE, url="http://example")
    rec = act(plan, execution_surface="vm_guest")
    assert rec.success is True
    assert calls
    assert calls[0][0].endswith("/forgeclaw/vm/browser/open_url")
    assert calls[0][1]["url"] == "http://example"
    assert calls[0][1]["container"] == "aegis-vm"
    assert calls[0][1]["display"] == ":1"
    assert calls[0][1]["cdp_port"] == 9222


def test_vm_guest_browser_navigate_uses_configured_profile_match(monkeypatch):
    calls = []
    monkeypatch.setenv("FORGECLAW_VM_BROWSER_PROFILE_URL_MATCH", "profile.example")
    monkeypatch.setenv("FORGECLAW_VM_BROWSER_PROFILE_DIR", "/tmp/forgeclaw-profile")

    def _post(url, json=None, headers=None, timeout=0):
        calls.append((url, dict(json or {}), headers or {}, timeout))
        return _fake_response({"ok": True, "action": "forgeclaw_vm_browser_open_url"}, 200)

    monkeypatch.setattr("forgeclaw.act.requests.post", _post)
    plan = StepPlan(step_id="s3-profile", session_id="sid", action=ActionKind.BROWSER_NAVIGATE, url="https://profile.example/dashboard")
    rec = act(plan, execution_surface="vm_guest")

    assert rec.success is True
    assert calls
    assert calls[0][0].endswith("/forgeclaw/vm/browser/open_url")
    assert calls[0][1]["container"] == "aegis-vm"
    assert calls[0][1]["display"] == ":1"
    assert calls[0][1]["cdp_port"] == 9222


def test_vm_guest_browser_navigate_keeps_explicit_command_on_exec_route(monkeypatch):
    calls = []

    def _post(url, json=None, headers=None, timeout=0):
        calls.append((url, dict(json or {}), headers or {}, timeout))
        return _fake_response({"ok": True, "action": "forgeclaw_vm_exec"}, 200)

    monkeypatch.setattr("forgeclaw.act.requests.post", _post)
    plan = StepPlan(
        step_id="s3-command",
        session_id="sid",
        action=ActionKind.BROWSER_NAVIGATE,
        url="https://example.com",
        command="echo custom-browser-command",
    )
    rec = act(plan, execution_surface="vm_guest")

    assert rec.success is True
    assert calls
    assert calls[0][0].endswith("/forgeclaw/vm/exec")
    assert calls[0][1]["command"] == "echo custom-browser-command"


def test_vm_guest_cdp_eval_preserves_value_payload(monkeypatch):
    calls = []

    def _post(url, json=None, headers=None, timeout=0):
        calls.append((url, dict(json or {}), headers or {}, timeout))
        return _fake_response(
            {
                "ok": True,
                "type": "string",
                "value": '{"url":"https://example.com","title":"Example Domain","text":"Example Domain"}',
            },
            200,
        )

    monkeypatch.setattr("forgeclaw.act.requests.post", _post)
    plan = StepPlan(
        step_id="s3-cdp",
        session_id="sid",
        action=ActionKind.CDP_EVAL,
        url="https://example.com",
        value='JSON.stringify({url: location.href, title: document.title, text: document.body.innerText.slice(0,200)})',
    )
    rec = act(plan, execution_surface="vm_guest")

    assert rec.success is True
    assert calls
    assert calls[0][0].endswith("/forgeclaw/vm/cdp/eval")
    assert calls[0][1]["target_url"] == "https://example.com"
    assert calls[0][1]["target_host"] == "example.com"
    assert rec.raw_result["value"] == '{"url":"https://example.com","title":"Example Domain","text":"Example Domain"}'
    assert rec.raw_result["type"] == "string"


def test_vm_guest_transport_retries_once_on_transient_timeout_and_repairs(monkeypatch):
    calls = []

    def _post(url, json=None, headers=None, timeout=0):
        calls.append((url, dict(json or {}), headers or {}, timeout))
        if url.endswith("/forgeclaw/vm/keyboard") and len([c for c in calls if c[0].endswith("/forgeclaw/vm/keyboard")]) == 1:
            raise requests.exceptions.Timeout("timed out")
        if url.endswith("/forgeclaw/vm/connect"):
            return _fake_response({"ok": True, "action": "forgeclaw_vm_connect"}, 200)
        return _fake_response({"ok": True, "action": "forgeclaw_vm_keyboard"}, 200)

    monkeypatch.setattr("forgeclaw.act.requests.post", _post)
    monkeypatch.setattr("forgeclaw.act.time.sleep", lambda *_a, **_k: None)
    plan = StepPlan(step_id="s4", session_id="sid", action=ActionKind.TYPE_SLOW, value="hello")
    rec = act(plan, execution_surface="vm_guest")

    assert rec.success is True
    assert rec.transport_retry_count == 1
    assert rec.reconnect_attempts == 1
    assert rec.reconnect_ok is True
    assert [u for u, _p, _h, _t in calls] == [
        "http://127.0.0.1:5221/forgeclaw/vm/keyboard",
        "http://127.0.0.1:5221/forgeclaw/vm/connect",
        "http://127.0.0.1:5221/forgeclaw/vm/keyboard",
    ]


def test_vm_guest_transport_does_not_retry_non_transient_errors(monkeypatch):
    calls = []

    def _post(url, json=None, headers=None, timeout=0):
        calls.append((url, dict(json or {}), headers or {}, timeout))
        return _fake_response({"ok": False, "error_class": "bad_request", "error": "invalid payload"}, 400)

    monkeypatch.setattr("forgeclaw.act.requests.post", _post)
    monkeypatch.setattr("forgeclaw.act.time.sleep", lambda *_a, **_k: None)
    plan = StepPlan(step_id="s5", session_id="sid", action=ActionKind.TYPE_SLOW, value="hello")
    rec = act(plan, execution_surface="vm_guest")

    assert rec.success is False
    assert rec.transport_retry_count == 0
    assert rec.reconnect_attempts == 0
    assert all(not url.endswith("/forgeclaw/vm/connect") for url, _p, _h, _t in calls)
    assert len(calls) == 1
