from pathlib import Path
import json
import sys


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from forgeclaw.vm_capability import (
    build_evidence_packet,
    build_repair_agenda,
    finalize_case_result,
    load_case_manifest,
    score_campaign,
    write_campaign_report,
)


def test_vm_capability_manifest_loads_required_fields():
    rows = load_case_manifest(ROOT / "benchmarks" / "vm_capability_cases.json")

    assert rows
    assert any(row["lane"] == "browser_autonomy" for row in rows)
    assert any(row["lane"] == "comparative_benchmark" for row in rows)


def test_finalize_case_result_flags_missing_required_evidence_as_failure():
    case = {
        "case_id": "case_a",
        "lane": "browser_autonomy",
        "kind": "vm_browser_probe",
        "required_evidence": ["screenshots", "dom_evidence.text_excerpt"],
    }
    packet = build_evidence_packet(
        case_id="case_a",
        lane="browser_autonomy",
        requested_goal="prove browser page",
        executor_profile="vm_guest_browser",
        screenshots=[],
        dom_evidence={},
        success_criteria_verdict={"checked": True, "met": True, "reason": "matched"},
        raw_success=True,
    )

    result = finalize_case_result(case, packet)

    assert result["passed"] is False
    assert result["false_success"] is True
    assert "screenshots" in result["missing_evidence"]
    assert result["failure_class"] == "missing_evidence"


def test_score_campaign_and_repair_agenda_use_weighted_lane_scores():
    results = [
        {"case_id": "a", "lane": "browser_autonomy", "passed": True, "score_ratio": 1.0, "false_success": False},
        {"case_id": "b", "lane": "visual_vm_control", "passed": False, "score_ratio": 0.0, "false_success": False, "failure_class": "target_not_visible", "blocker_explanation": "not found", "weakest_subsystem": "visual targeting", "missing_evidence": []},
        {"case_id": "c", "lane": "ocr_heavy_extraction", "passed": True, "score_ratio": 1.0, "false_success": False},
        {"case_id": "d", "lane": "replay_workflows", "passed": True, "score_ratio": 1.0, "false_success": False},
        {"case_id": "e", "lane": "hardware_scaled_reliability", "passed": True, "score_ratio": 0.6, "false_success": False},
        {"case_id": "f", "lane": "honest_failure_handling", "passed": True, "score_ratio": 1.0, "false_success": False},
        {"case_id": "g", "lane": "comparative_benchmark", "passed": False, "score_ratio": 0.0, "false_success": False, "failure_class": "comparative_peers_unavailable", "blocker_explanation": "none", "weakest_subsystem": "verification/reporting", "missing_evidence": []},
    ]

    scorecard = score_campaign(results)
    repair_agenda = build_repair_agenda(results)

    assert scorecard["score"] > 0
    assert scorecard["lane_scores"]["browser_autonomy"]["score"] == 20
    assert scorecard["lane_scores"]["visual_vm_control"]["score"] == 0
    assert any(item["case_id"] == "b" for item in repair_agenda)


def test_write_campaign_report_emits_json_and_markdown(tmp_path):
    results = [
        {
            "case_id": "a",
            "lane": "browser_autonomy",
            "passed": True,
            "score_ratio": 1.0,
            "false_success": False,
            "blocker_explanation": "The case completed with the required proof.",
        }
    ]
    scorecard = {"score": 20.0, "verdict": "not_yet_competitive", "lane_scores": {"browser_autonomy": {"score": 20.0, "weight": 20, "passed": 1, "failed": 0}}, "false_success_count": 0}
    repair_agenda = []

    paths = write_campaign_report(
        output_dir=tmp_path,
        results=results,
        scorecard=scorecard,
        repair_agenda=repair_agenda,
        comparative_report={"summary": "No comparable peers were available."},
        summary_notes=["contract benchmark remains separate"],
    )

    score_path = Path(paths["score_path"])
    report_path = Path(paths["report_path"])
    assert score_path.exists()
    assert report_path.exists()
    payload = json.loads(score_path.read_text(encoding="utf-8"))
    assert payload["score"] == 20.0
    assert "ForgeClaw VM Capability" in report_path.read_text(encoding="utf-8")
