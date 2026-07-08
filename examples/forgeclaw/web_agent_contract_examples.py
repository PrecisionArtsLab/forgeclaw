"""Small public examples for the governed web-agent task contract.

These examples avoid live websites and accounts. They show the payload shapes
that ForgeClaw accepts for deterministic browser evidence and blocked flows.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from forgeclaw.contracts import StepPlan
from forgeclaw.state import ActionKind
from forgeclaw.web_agent import run_web_agent_task


def local_page_check() -> StepPlan:
    return StepPlan(
        step_id="web_local_page",
        session_id="example",
        action=ActionKind.WEB_AGENT_TASK,
        web_task="Open the local test page and summarize what is visible.",
        url="http://localhost:8000/",
        allowed_hosts=["localhost"],
        success_criteria="",
    )


def local_form_fill() -> StepPlan:
    return StepPlan(
        step_id="web_local_form",
        session_id="example",
        action=ActionKind.WEB_AGENT_TASK,
        web_task="Fill the sample form with the provided non-sensitive demo values.",
        url="http://localhost:8000/form.html",
        allowed_hosts=["localhost"],
        success_criteria="submitted",
    )


def login_required_blocked() -> dict:
    plan = StepPlan(
        step_id="web_login_required",
        session_id="example",
        action=ActionKind.WEB_AGENT_TASK,
        web_task="Open a page that requires a human sign-in boundary.",
        url="http://localhost:8000/private.html",
        allowed_hosts=["localhost"],
        requires_login=True,
    )
    return run_web_agent_task(plan)


def browser_use_disabled_blocked() -> dict:
    plan = StepPlan(
        step_id="web_ambiguous_disabled",
        session_id="example",
        action=ActionKind.WEB_AGENT_TASK,
        web_task="Figure out the next step on an ambiguous browser workflow.",
    )
    return run_web_agent_task(plan)


if __name__ == "__main__":
    payload = {
        "local_page_check": local_page_check().to_dict(),
        "local_form_fill": local_form_fill().to_dict(),
        "login_required_blocked": login_required_blocked(),
        "browser_use_disabled_blocked": browser_use_disabled_blocked(),
    }
    print(json.dumps(payload, indent=2, sort_keys=True))
