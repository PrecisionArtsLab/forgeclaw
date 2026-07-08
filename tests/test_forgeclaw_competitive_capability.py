from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from forgeclaw.act import act
from forgeclaw.contracts import ActRecord, StepPlan
from forgeclaw.replay import ReplayAnchor, ReplayPlan, ReplayStep, run_replay_plan
from forgeclaw.screen_parser import (
    destructive_risk_score,
    layout_blocks_to_screen_analysis,
    parse_screen_analysis,
)
from forgeclaw.state import ActionKind


def test_vm_guest_action_records_action_proof_on_failure():
    plan = StepPlan(step_id="proof", session_id="sid", action=ActionKind.CLICK, target_key="Missing")

    rec = act(plan, execution_surface="vm_guest")

    assert rec.success is False
    assert rec.action_proof["action"] == "click"
    assert rec.action_proof["surface"]["surface"] == "vm_guest"
    assert rec.action_proof["target"]["target_key"] == "Missing"
    assert rec.action_proof["before_after_match_state"] == "unproven"
    assert rec.raw_result["action_proof"] == rec.action_proof


def test_screen_parser_enriches_layout_blocks_with_scores():
    analysis = layout_blocks_to_screen_analysis(
        [{"label": "Delete item", "role": "button", "bbox": [8, 9, 100, 32], "confidence": 0.9}],
        source="synthetic_layout",
    )

    parsed = parse_screen_analysis(analysis)

    element = parsed["elements"][0]
    assert element["clickable_score"] > 0.7
    assert element["destructive_risk_score"] > 0.8
    assert element["stability_score"] > 0
    assert destructive_risk_score("Delete item", "button") > 0.8


def test_replay_executes_only_after_anchor_match():
    calls = []

    def _executor(plan: StepPlan, surface: str) -> ActRecord:
        calls.append((plan, surface))
        return ActRecord(
            step_id=plan.step_id,
            session_id=plan.session_id,
            action=plan.action,
            target_key=plan.target_key,
            target_coords=plan.target_coords,
            success=True,
            action_proof={"schema_version": 1, "action": plan.action.value, "success": True},
        )

    replay = ReplayPlan(
        plan_id="rp",
        goal="safe replay",
        execution_surface="vm_guest",
        steps=[ReplayStep(step_id="s0", action="click", anchor=ReplayAnchor(visible_label="Continue", bbox={"x": 1, "y": 2, "w": 20, "h": 10}))],
    )

    result = run_replay_plan(replay, observed_state={"visible_labels": ["Continue"]}, executor=_executor)

    assert result["ok"] is True
    assert calls[0][0].target_coords == {"x": 11, "y": 7}


def test_replay_blocks_when_anchor_disappears():
    replay = ReplayPlan(
        plan_id="rp",
        goal="safe replay",
        execution_surface="vm_guest",
        steps=[ReplayStep(step_id="s0", action="click", anchor=ReplayAnchor(visible_label="Continue"))],
    )

    result = run_replay_plan(replay, observed_state={"visible_labels": ["Cancel"]})

    assert result["ok"] is False
    assert result["error_class"] == "target_not_visible"


def test_capability_benchmark_writes_public_outputs(tmp_path):
    module_path = ROOT / "tools" / "forgeclaw_capability_benchmark.py"
    spec = importlib.util.spec_from_file_location("forgeclaw_capability_benchmark", module_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    result = mod.run_benchmark()
    mod.write_report(result, tmp_path)

    assert result["score"] == 100.0
    assert (tmp_path / "capability_score.json").exists()
    assert (tmp_path / "CAPABILITY.md").exists()
    saved = json.loads((tmp_path / "capability_score.json").read_text(encoding="utf-8"))
    assert saved["ok"] is True
