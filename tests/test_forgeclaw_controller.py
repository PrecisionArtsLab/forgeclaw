from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from forgeclaw.controller import ForgeClawController


def test_forgeclaw_controller_session_status_and_artifacts(tmp_path):
    controller = ForgeClawController(root=tmp_path)

    started = controller.session_start(
        {
            "session_id": "fc_test_session",
            "goal": "prove lifecycle",
            "workspace_root": str(tmp_path),
            "execution_surface": "contract_only",
            "owner_window": "Unit Test",
        }
    )

    assert started["ok"] is True
    assert started["implemented"] is True
    session_path = tmp_path / "fc_test_session" / "session.json"
    timeline_path = tmp_path / "fc_test_session" / "timeline.jsonl"
    assert session_path.exists()
    assert timeline_path.exists()

    status = controller.status({"session_id": "fc_test_session"})
    assert status["ok"] is True
    assert status["session_id"] == "fc_test_session"
    assert status["session_status"] == "ACTIVE"


def test_forgeclaw_controller_blocks_native_session_without_explicit_unlock(tmp_path, monkeypatch):
    monkeypatch.delenv("FORGECLAW_SURFACE", raising=False)
    monkeypatch.delenv("FORGECLAW_ALLOW_NATIVE", raising=False)
    controller = ForgeClawController(root=tmp_path)

    result = controller.session_start(
        {
            "session_id": "fc_native_blocked",
            "goal": "native should be explicit",
            "workspace_root": str(tmp_path),
            "execution_surface": "native",
        }
    )

    assert result["ok"] is False
    assert result["error"] == "native_desktop_blocked"
    assert result["surface"]["surface"] == "native"


def test_forgeclaw_controller_records_native_surface_metadata_when_unlocked(tmp_path, monkeypatch):
    monkeypatch.setenv("FORGECLAW_SURFACE", "native")
    monkeypatch.setenv("FORGECLAW_ALLOW_NATIVE", "1")
    controller = ForgeClawController(root=tmp_path)

    result = controller.session_start(
        {
            "session_id": "fc_native_allowed",
            "goal": "native explicitly approved",
            "workspace_root": str(tmp_path),
            "execution_surface": "native",
            "owner_window": "Unit Test Native App",
        }
    )

    assert result["ok"] is True
    surface = result["session"]["constraints"]["surface"]
    assert surface["surface"] == "native"
    assert surface["risk_level"] == "elevated"
    assert surface["operator_approved_native"] is True


def test_forgeclaw_controller_perceive_plan_verify_contract_only(tmp_path):
    controller = ForgeClawController(root=tmp_path)
    controller.session_start(
        {
            "session_id": "fc_test_flow",
            "workspace_root": str(tmp_path),
            "execution_surface": "contract_only",
            "owner_window": "Unit Test",
        }
    )

    perceived = controller.perceive(
        {
            "session_id": "fc_test_flow",
            "observed_state": {"dialog_open": "false", "screen": "Forge ready"},
            "ocr_text": "Forge ready",
        }
    )
    assert perceived["ok"] is True
    assert perceived["result"]["state_keys"]["dialog_open"] == "false"

    planned = controller.step_plan(
        {
            "session_id": "fc_test_flow",
            "action": "wait",
            "value": "1",
            "expected_state": {"dialog_open": "false"},
            "verify_predicate": "key_equals:dialog_open:false",
        }
    )
    assert planned["ok"] is True
    assert planned["result"]["action"] == "wait"

    verified = controller.step_verify(
        {
            "session_id": "fc_test_flow",
            "observed_state": {"dialog_open": "false"},
        }
    )
    assert verified["ok"] is True
    assert verified["result"]["verdict"] == "PASS"
    assert (tmp_path / "fc_test_flow" / "step_000_verify.json").exists()


def test_forgeclaw_controller_policy_blocks_unapproved_navigation(tmp_path):
    controller = ForgeClawController(root=tmp_path)
    controller.session_start(
        {
            "session_id": "fc_nav_policy",
            "workspace_root": str(tmp_path),
            "execution_surface": "contract_only",
            "owner_window": "Unit Test",
        }
    )

    result = controller.step_act(
        {
            "session_id": "fc_nav_policy",
            "action": "browser_navigate",
            "url": "https://example.com",
        }
    )

    assert result["ok"] is False
    assert result["status"] == 409
    assert result["result"]["error_class"] == "no_approved_url_origins"


def test_forgeclaw_abort_releases_lock_and_records_forensics(tmp_path):
    controller = ForgeClawController(root=tmp_path)
    controller.session_start(
        {
            "session_id": "fc_abort",
            "workspace_root": str(tmp_path),
            "execution_surface": "contract_only",
            "owner_window": "Unit Test",
        }
    )
    controller.step_plan({"session_id": "fc_abort", "action": "wait", "value": "1"})
    acted = controller.step_act({"session_id": "fc_abort"})
    assert acted["result"]["success"] is True
    assert acted["result"]["raw_result"]["contract_only"] is True

    aborted = controller.abort({"session_id": "fc_abort", "reason": "test done"})

    assert aborted["ok"] is True
    assert aborted["session_status"] == "ABORTED"
    assert aborted["session"]["lock_holder"] is None
    assert aborted["forensic_archive_name"].startswith("forgeclaw_forensic_fc_abort")


def test_forgeclaw_controller_dispatch_primitives_are_implemented(tmp_path):
    controller = ForgeClawController(root=tmp_path)

    started = controller.dispatch(
        "forgeclaw_session_start",
        {
            "session_id": "fc_registry",
            "workspace_root": str(tmp_path),
            "execution_surface": "contract_only",
            "owner_window": "Unit Test",
        },
    )
    assert started["ok"] is True
    assert started["implemented"] is True

    status = controller.dispatch("forgeclaw_status", {"session_id": "fc_registry"})
    assert status["ok"] is True
    assert status["implemented"] is True
    assert "not_implemented" not in json.dumps(status)


def test_forgeclaw_status_reports_repeated_same_action_stuck(tmp_path):
    controller = ForgeClawController(root=tmp_path)
    controller.session_start(
        {
            "session_id": "fc_stuck_repeat",
            "workspace_root": str(tmp_path),
            "execution_surface": "contract_only",
            "owner_window": "Unit Test",
        }
    )
    for _ in range(3):
        controller.step_plan({"session_id": "fc_stuck_repeat", "new_step": True, "action": "wait", "value": "1"})

    status = controller.status({"session_id": "fc_stuck_repeat"})

    assert status["stuck"]["stuck"] is True
    assert "repeated_same_action" in status["stuck"]["classes"]


def test_forgeclaw_status_reports_failed_verify_stuck(tmp_path):
    controller = ForgeClawController(root=tmp_path)
    controller.session_start(
        {
            "session_id": "fc_stuck_verify",
            "workspace_root": str(tmp_path),
            "execution_surface": "contract_only",
            "owner_window": "Unit Test",
        }
    )
    for _ in range(2):
        controller.step_plan(
            {
                "session_id": "fc_stuck_verify",
                "new_step": True,
                "action": "wait",
                "value": "1",
                "expected_state": {"done": "true"},
            }
        )
        controller.step_verify({"session_id": "fc_stuck_verify", "observed_state": {"done": "false"}})

    status = controller.status({"session_id": "fc_stuck_verify"})

    assert status["stuck"]["stuck"] is True
    assert "repeated_failed_verification_no_new_act" in status["stuck"]["classes"]
