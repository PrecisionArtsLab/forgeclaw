"""No-mutation ForgeClaw lifecycle demo.

This example is safe for public documentation because it uses the contract-only
surface and never sends mouse, keyboard, browser, or desktop input.
"""

from __future__ import annotations

from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from forgeclaw.controller import ForgeClawController


def main() -> int:
    artifact_root = ROOT / "artifacts" / "forgeclaw_public_demo"
    controller = ForgeClawController(root=artifact_root)
    session_id = "public_contract_only_demo"

    started = controller.session_start(
        {
            "session_id": session_id,
            "execution_surface": "contract_only",
            "workspace_root": str(ROOT),
            "owner_window": "Public Demo",
            "goal": "prove the ForgeClaw lifecycle without mutating a UI",
        }
    )
    if not started.get("ok"):
        print(started)
        return 1

    controller.perceive(
        {
            "session_id": session_id,
            "observed_state": {"demo_ready": "true"},
            "ocr_text": "ForgeClaw public demo ready",
        }
    )
    controller.step_plan(
        {
            "session_id": session_id,
            "action": "wait",
            "value": "1",
            "expected_state": {"demo_ready": "true"},
            "verify_predicate": "key_equals:demo_ready:true",
        }
    )
    acted = controller.step_act({"session_id": session_id})
    verified = controller.step_verify(
        {
            "session_id": session_id,
            "observed_state": {"demo_ready": "true"},
        }
    )

    print(
        {
            "ok": bool(acted.get("ok") and verified.get("ok")),
            "surface": started["session"]["constraints"]["execution_surface"],
            "artifact_dir": started["artifact_dir"],
            "verify_verdict": verified["result"]["verdict"],
        }
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
