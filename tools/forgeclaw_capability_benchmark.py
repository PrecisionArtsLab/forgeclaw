"""Generate a public ForgeClaw capability score.

The benchmark is deterministic and dependency-light. It verifies public
contracts and evidence shapes instead of driving a live desktop.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPORT_ROOT = Path(os.getenv("FORGECLAW_REPORT_ROOT") or (Path.home() / ".forgeclaw" / "reports"))
CASES_PATH = ROOT / "benchmarks" / "capability_cases.json"
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _load_cases(path: Path = CASES_PATH) -> list[dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8"))


def _case_browser_artifact_contract() -> tuple[bool, dict[str, Any]]:
    from forgeclaw.contracts import StepPlan
    from forgeclaw.state import ActionKind
    from forgeclaw.web_agent import _criteria_verdict

    plan = StepPlan(
        step_id="browser",
        session_id="capability",
        action=ActionKind.WEB_AGENT_TASK,
        web_task="Inspect a local page",
        url="http://localhost/example",
        success_criteria="Example",
    )
    sample = {
        "ok": True,
        "executor_profile": "playwright",
        "final_url": plan.url,
        "title": "Example",
        "summary": "Example local page",
        "screenshots": ["playwright_final.png"],
        "dom_evidence": {"text_excerpt": "Example local page"},
        "action_history": [{"action": "goto"}],
        "console_errors": [],
        "blockers": [],
    }
    verdict = _criteria_verdict(sample, plan.success_criteria or "")
    required = {"executor_profile", "final_url", "title", "screenshots", "dom_evidence", "action_history", "blockers"}
    return bool(verdict["met"] and required.issubset(sample)), {"verdict": verdict, "required_fields": sorted(required)}


def _case_vm_surface_contract() -> tuple[bool, dict[str, Any]]:
    from forgeclaw.surface import resolve_surface_contract

    payload = resolve_surface_contract("vm_guest").to_dict()
    return bool(payload["ok"] and payload["surface"] == "vm_guest" and payload["guest_only"]), payload


def _case_native_blocked_contract() -> tuple[bool, dict[str, Any]]:
    from forgeclaw.surface import resolve_surface_contract

    payload = resolve_surface_contract("native", allow_native=False).to_dict()
    return bool(not payload["ok"] and payload["failure_class"] == "native_desktop_blocked"), payload


def _case_screen_parser_contract() -> tuple[bool, dict[str, Any]]:
    from forgeclaw.screen_parser import layout_blocks_to_screen_analysis, parse_screen_analysis

    analysis = layout_blocks_to_screen_analysis(
        [{"label": "Continue", "role": "button", "bbox": [10, 20, 120, 40], "confidence": 0.92}],
        source="synthetic_layout",
    )
    parsed = parse_screen_analysis(analysis)
    first = parsed["elements"][0] if parsed["elements"] else {}
    ok = bool(
        parsed["ok"]
        and first.get("clickable_score", 0) > 0.7
        and "destructive_risk_score" in first
        and "stability_score" in first
    )
    return ok, parsed


def _case_record_replay_contract() -> tuple[bool, dict[str, Any]]:
    from forgeclaw.contracts import ActRecord, StepPlan
    from forgeclaw.replay import ReplayAnchor, ReplayPlan, ReplayStep, run_replay_plan

    def _executor(plan: StepPlan, surface: str) -> ActRecord:
        return ActRecord(
            step_id=plan.step_id,
            session_id=plan.session_id,
            action=plan.action,
            target_key=plan.target_key,
            target_coords=plan.target_coords,
            success=True,
            raw_result={"surface": {"surface": surface}},
            action_proof={
                "schema_version": 1,
                "action": plan.action.value if plan.action else None,
                "surface": {"surface": surface},
                "target": {"target_key": plan.target_key, "target_coords": plan.target_coords},
                "success": True,
                "before_after_match_state": "unproven",
            },
        )

    replay = ReplayPlan(
        plan_id="capability_replay",
        goal="replay one safe click",
        execution_surface="vm_guest",
        steps=[
            ReplayStep(
                step_id="step_000",
                action="click",
                anchor=ReplayAnchor(visible_label="Continue", bbox={"x": 10, "y": 20, "w": 120, "h": 40}),
            )
        ],
    )
    result = run_replay_plan(replay, observed_state={"visible_labels": ["Continue"]}, executor=_executor)
    proof = result["steps"][0]["act"].get("action_proof") if result.get("steps") else {}
    return bool(result["ok"] and result["steps"][0]["ok"] and proof and proof.get("schema_version") == 1), result


def _case_hardware_degrade_contract() -> tuple[bool, dict[str, Any]]:
    from forgeclaw.hardware import HardwareSnapshot

    snapshot = HardwareSnapshot(
        profile="cpu_portable",
        has_gpu=False,
        runtime_profile="dev",
        primary_pipeline="paddle_minicpm",
        force_ocr_only_mode=True,
        reasons=["cpu_only_portable_mode", "semantic_vlm_unavailable"],
    )
    payload = snapshot.to_dict()
    return bool(payload["profile"] == "cpu_portable" and payload["force_ocr_only_mode"]), payload


CASE_RUNNERS = {
    "browser_artifact_contract": _case_browser_artifact_contract,
    "vm_surface_contract": _case_vm_surface_contract,
    "native_blocked_contract": _case_native_blocked_contract,
    "screen_parser_contract": _case_screen_parser_contract,
    "record_replay_contract": _case_record_replay_contract,
    "hardware_degrade_contract": _case_hardware_degrade_contract,
}


def run_benchmark() -> dict[str, Any]:
    rows = []
    earned = 0
    possible = 0
    for case in _load_cases():
        case_id = str(case["case_id"])
        points = int(case.get("points") or 0)
        possible += points
        runner = CASE_RUNNERS.get(case_id)
        if not runner:
            rows.append({**case, "ok": False, "earned": 0, "evidence": {"error": "runner_missing"}})
            continue
        ok, evidence = runner()
        score = points if ok else 0
        earned += score
        rows.append({**case, "ok": bool(ok), "earned": score, "evidence": evidence})
    return {
        "ok": earned == possible,
        "score": round((earned / possible) * 100, 2) if possible else 0.0,
        "earned": earned,
        "possible": possible,
        "cases": rows,
    }


def write_report(result: dict[str, Any], output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "capability_score.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    lines = [
        "# ForgeClaw Capability Score",
        "",
        f"- Score: `{result['score']}/100`",
        f"- Passed: `{sum(1 for row in result['cases'] if row['ok'])}/{len(result['cases'])}`",
        "",
        "| Case | Category | Points | Result |",
        "|---|---|---:|---|",
    ]
    for row in result["cases"]:
        lines.append(f"| `{row['case_id']}` | `{row['category']}` | `{row['earned']}/{row['points']}` | {'pass' if row['ok'] else 'fail'} |")
    lines.extend(
        [
            "",
            "This score measures public ForgeClaw contract capability. It is separate from private FTP grading and does not require live account automation.",
            "",
        ]
    )
    (output_dir / "CAPABILITY.md").write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run ForgeClaw public capability benchmark")
    parser.add_argument("--output-dir", default=str(DEFAULT_REPORT_ROOT / "capability"), help="directory for capability_score.json and CAPABILITY.md")
    args = parser.parse_args()
    result = run_benchmark()
    write_report(result, Path(args.output_dir))
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
