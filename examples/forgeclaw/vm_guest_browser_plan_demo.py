"""ForgeClaw VM browser plan demo.

This builds a VM-guest browser navigation plan and prints the resulting
metadata. It does not require a live VM unless you call step_act yourself.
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
    controller = ForgeClawController(root=ROOT / "artifacts" / "forgeclaw_public_demo")
    session_id = "public_vm_browser_plan_demo"
    target_url = "http://example.test"

    started = controller.session_start(
        {
            "session_id": session_id,
            "execution_surface": "vm_guest",
            "workspace_root": str(ROOT),
            "goal": "open a VM browser to a test URL",
            "approved_url_origins": ["http://example.test"],
        }
    )
    planned = controller.step_plan(
        {
            "session_id": session_id,
            "action": "browser_navigate",
            "url": target_url,
            "expected_state": {"browser_url": target_url},
        }
    )

    print(
        {
            "ok": bool(started.get("ok") and planned.get("ok")),
            "surface": started["session"]["constraints"]["execution_surface"],
            "guest_only": started["session"]["constraints"]["guest_only"],
            "host_input": started["session"]["constraints"]["host_input"],
            "planned_action": planned["result"]["action"],
            "url": planned["result"]["url"],
        }
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
