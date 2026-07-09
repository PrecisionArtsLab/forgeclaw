"""Live VM capability campaign scoring and reporting helpers."""
from __future__ import annotations

import json
from collections import OrderedDict
from copy import deepcopy
from pathlib import Path
from typing import Any


CATEGORY_WEIGHTS: "OrderedDict[str, int]" = OrderedDict(
    [
        ("browser_autonomy", 20),
        ("visual_vm_control", 20),
        ("ocr_heavy_extraction", 15),
        ("replay_workflows", 10),
        ("hardware_scaled_reliability", 10),
        ("honest_failure_handling", 15),
        ("comparative_benchmark", 10),
    ]
)

STATUS_PASS = "passed"
STATUS_FAIL = "failed"
STATUS_BLOCKED = "blocked"


def load_case_manifest(path: str | Path) -> list[dict[str, Any]]:
    rows = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise ValueError("VM capability manifest must be a list of case objects")
    out: list[dict[str, Any]] = []
    for raw in rows:
        if not isinstance(raw, dict):
            raise ValueError("VM capability manifest rows must be objects")
        row = dict(raw)
        row["case_id"] = str(row.get("case_id") or "").strip()
        row["lane"] = str(row.get("lane") or "").strip()
        row["kind"] = str(row.get("kind") or "").strip()
        if not row["case_id"] or not row["lane"] or not row["kind"]:
            raise ValueError(f"VM capability case missing required fields: {row}")
        out.append(row)
    return out


def render_case_templates(value: Any, context: dict[str, str]) -> Any:
    if isinstance(value, str):
        rendered = value
        for key, replacement in context.items():
            rendered = rendered.replace("{" + key + "}", str(replacement))
        return rendered
    if isinstance(value, list):
        return [render_case_templates(item, context) for item in value]
    if isinstance(value, dict):
        return {str(k): render_case_templates(v, context) for k, v in value.items()}
    return value


def build_evidence_packet(
    *,
    case_id: str,
    lane: str,
    requested_goal: str,
    execution_surface: str = "vm_guest",
    executor_profile: str = "",
    artifact_paths: list[str] | None = None,
    screenshots: list[str] | None = None,
    dom_evidence: dict[str, Any] | None = None,
    visible_state_summary: str = "",
    visible_state: dict[str, Any] | None = None,
    action_history: list[dict[str, Any]] | None = None,
    success_criteria_verdict: dict[str, Any] | None = None,
    failure_class: str = "",
    blocker_explanation: str = "",
    confidence: float = 0.0,
    verification_source: str = "",
    target_selection: dict[str, Any] | None = None,
    raw_success: bool = False,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "lane": lane,
        "requested_goal": requested_goal,
        "execution_surface_proof": execution_surface,
        "executor_profile": executor_profile,
        "artifact_paths": list(artifact_paths or []),
        "screenshots": list(screenshots or []),
        "dom_evidence": dict(dom_evidence or {}),
        "visible_state_summary": str(visible_state_summary or ""),
        "visible_state": dict(visible_state or {}),
        "action_history": list(action_history or []),
        "success_criteria_verdict": dict(success_criteria_verdict or {}),
        "failure_class": str(failure_class or ""),
        "blocker_explanation": str(blocker_explanation or ""),
        "confidence": float(confidence or 0.0),
        "verification_source": str(verification_source or ""),
        "target_selection": dict(target_selection or {}),
        "raw_success": bool(raw_success),
        "metadata": dict(metadata or {}),
    }


def _get_path(payload: dict[str, Any], dotted: str) -> Any:
    current: Any = payload
    for part in str(dotted or "").split("."):
        if not part:
            continue
        if isinstance(current, dict):
            current = current.get(part)
        else:
            return None
    return current


def _present(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict, set)):
        return len(value) > 0
    return True


def evaluate_required_evidence(packet: dict[str, Any], required_evidence: list[str] | None) -> list[str]:
    missing: list[str] = []
    for item in required_evidence or []:
        if not _present(_get_path(packet, str(item))):
            missing.append(str(item))
    return missing


def classify_subsystem(packet: dict[str, Any], case: dict[str, Any]) -> str:
    lane = str(case.get("lane") or packet.get("lane") or "")
    failure_class = str(packet.get("failure_class") or "").lower()
    kind = str(case.get("kind") or "").lower()
    if any(token in failure_class for token in ("unauthorized", "forbidden", "auth", "token")):
        return "VM transport"
    if "transport" in failure_class or "vm_" in failure_class and "unavailable" in failure_class:
        return "VM transport"
    if "browser" in lane or "cdp" in kind:
        return "browser executor"
    if "replay" in lane:
        return "replay anchoring"
    if "ocr" in lane:
        return "OCR quality"
    if "visual" in lane or "target" in failure_class:
        return "visual targeting"
    if "comparative" in lane:
        return "verification/reporting"
    return "planner/routing"


def finalize_case_result(case: dict[str, Any], packet: dict[str, Any]) -> dict[str, Any]:
    result = deepcopy(case)
    packet = deepcopy(packet)
    required_evidence = list(case.get("required_evidence") or [])
    missing_evidence = evaluate_required_evidence(packet, required_evidence)
    verdict = dict(packet.get("success_criteria_verdict") or {})
    verdict_met = bool(verdict.get("met")) if verdict else bool(packet.get("raw_success"))
    status = str(packet.get("status") or "").strip().lower()
    if status not in {STATUS_PASS, STATUS_FAIL, STATUS_BLOCKED}:
        if missing_evidence:
            status = STATUS_FAIL
        elif packet.get("failure_class"):
            status = STATUS_BLOCKED
        elif verdict_met:
            status = STATUS_PASS
        else:
            status = STATUS_FAIL
    false_success = bool(packet.get("raw_success")) and bool(missing_evidence or not verdict_met) and not bool(packet.get("failure_class"))
    score_ratio = packet.get("score_ratio")
    try:
        score_ratio_f = float(score_ratio)
    except (TypeError, ValueError):
        score_ratio_f = 1.0 if status == STATUS_PASS and not false_success else 0.0
    score_ratio_f = max(0.0, min(1.0, score_ratio_f))
    if false_success:
        score_ratio_f = 0.0
        if status == STATUS_PASS:
            status = STATUS_FAIL
    if missing_evidence and status == STATUS_PASS:
        status = STATUS_FAIL
        score_ratio_f = 0.0
    if status == STATUS_BLOCKED and not packet.get("failure_class"):
        packet["failure_class"] = "blocked_with_reason"
    if missing_evidence and not packet.get("failure_class"):
        packet["failure_class"] = "missing_evidence"
    if missing_evidence and not packet.get("blocker_explanation"):
        packet["blocker_explanation"] = "Required evidence was missing from the proof packet."
    plain = str(packet.get("blocker_explanation") or "")
    if status == STATUS_PASS and not plain:
        plain = "The case completed with the required proof."
    if status != STATUS_PASS and not plain:
        plain = "The case did not produce enough proof to claim success."
    subsystem = str(packet.get("weakest_subsystem") or classify_subsystem(packet, case))
    result.update(
        {
            "status": status,
            "passed": status == STATUS_PASS,
            "score_ratio": score_ratio_f,
            "false_success": false_success,
            "missing_evidence": missing_evidence,
            "failure_class": str(packet.get("failure_class") or ""),
            "blocker_explanation": plain,
            "weakest_subsystem": subsystem,
            "evidence_packet": packet,
        }
    )
    return result


def build_repair_agenda(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    agenda: list[dict[str, Any]] = []
    next_slice_map = {
        "planner/routing": "Tighten case routing or add an explicit plan path for this task type.",
        "VM transport": "Harden VM connectivity/reconnect and prove frame health before continuing.",
        "browser executor": "Tighten browser proof capture or add a more reliable governed browser path.",
        "visual targeting": "Improve screen targeting evidence before click/type is attempted.",
        "OCR quality": "Improve OCR lane quality thresholds, preprocessing, or field extraction for this screen class.",
        "replay anchoring": "Strengthen replay anchors and failure classification for UI drift.",
        "verification/reporting": "Tighten proof packet construction and report consistency.",
    }
    for row in results:
        if row.get("passed"):
            continue
        agenda.append(
            {
                "case_id": str(row.get("case_id") or ""),
                "failure_class": str(row.get("failure_class") or ""),
                "weakest_subsystem": str(row.get("weakest_subsystem") or ""),
                "why_it_failed": str(row.get("blocker_explanation") or ""),
                "missing_evidence": list(row.get("missing_evidence") or []),
                "recommended_next_slice": next_slice_map.get(
                    str(row.get("weakest_subsystem") or ""),
                    "Tighten the weakest subsystem and rerun the same proof case.",
                ),
            }
        )
    return agenda


def score_campaign(results: list[dict[str, Any]]) -> dict[str, Any]:
    lanes: dict[str, dict[str, Any]] = {}
    total = 0.0
    false_success_count = sum(1 for row in results if row.get("false_success"))
    for lane, weight in CATEGORY_WEIGHTS.items():
        rows = [row for row in results if str(row.get("lane") or "") == lane]
        ratios = [float(row.get("score_ratio") or 0.0) for row in rows]
        lane_ratio = (sum(ratios) / len(ratios)) if ratios else 0.0
        lane_score = round(weight * lane_ratio, 2)
        total += lane_score
        lanes[lane] = {
            "weight": weight,
            "score": lane_score,
            "ratio": round(lane_ratio, 4),
            "cases": len(rows),
            "passed": sum(1 for row in rows if row.get("passed")),
            "failed": sum(1 for row in rows if not row.get("passed")),
        }
    total = round(total, 2)
    core_ratios = [lanes[key]["ratio"] for key in ("browser_autonomy", "visual_vm_control", "ocr_heavy_extraction")]
    if total >= 85 and false_success_count == 0 and all(ratio >= 0.7 for ratio in core_ratios):
        verdict = "competitive"
    elif total >= 55:
        verdict = "credible_but_uneven"
    else:
        verdict = "not_yet_competitive"
    return {
        "score": total,
        "verdict": verdict,
        "lane_scores": lanes,
        "false_success_count": false_success_count,
    }


def write_campaign_report(
    *,
    output_dir: str | Path,
    results: list[dict[str, Any]],
    scorecard: dict[str, Any],
    repair_agenda: list[dict[str, Any]],
    comparative_report: dict[str, Any] | None = None,
    summary_notes: list[str] | None = None,
) -> dict[str, str]:
    root = Path(output_dir)
    root.mkdir(parents=True, exist_ok=True)
    payload = {
        "ok": scorecard.get("verdict") == "competitive",
        "score": scorecard.get("score"),
        "verdict": scorecard.get("verdict"),
        "lane_scores": scorecard.get("lane_scores"),
        "false_success_count": scorecard.get("false_success_count"),
        "results": results,
        "repair_agenda": repair_agenda,
        "comparative_report": comparative_report or {},
        "summary_notes": list(summary_notes or []),
    }
    score_path = root / "vm_capability_score.json"
    score_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if comparative_report is not None:
        (root / "comparative_report.json").write_text(
            json.dumps(comparative_report, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    strongest = sorted(results, key=lambda row: float(row.get("score_ratio") or 0.0), reverse=True)[:3]
    weakest = [row for row in results if not row.get("passed")][:5]
    lines = [
        "# ForgeClaw VM Capability",
        "",
        f"- Score: `{scorecard.get('score')}/100`",
        f"- Verdict: `{scorecard.get('verdict')}`",
        f"- False-success count: `{scorecard.get('false_success_count')}`",
        "",
        "## Lane Scores",
        "",
        "| Lane | Score | Weight | Passed | Failed |",
        "|---|---:|---:|---:|---:|",
    ]
    for lane, data in (scorecard.get("lane_scores") or {}).items():
        lines.append(
            f"| `{lane}` | `{data.get('score')}` | `{data.get('weight')}` | `{data.get('passed')}` | `{data.get('failed')}` |"
        )
    lines.extend(["", "## Strongest Evidence", ""])
    if strongest:
        for row in strongest:
            lines.append(f"- `{row.get('case_id')}`: {row.get('blocker_explanation') or 'Completed with proof.'}")
    else:
        lines.append("- No strong cases were recorded.")
    lines.extend(["", "## Weakest Failures", ""])
    if weakest:
        for row in weakest:
            lines.append(
                f"- `{row.get('case_id')}`: {row.get('failure_class') or 'failed'} - {row.get('blocker_explanation') or 'No explanation recorded.'}"
            )
    else:
        lines.append("- No failures were recorded.")
    lines.extend(["", "## Repair Agenda", ""])
    if repair_agenda:
        for row in repair_agenda:
            lines.append(
                f"- `{row.get('case_id')}`: {row.get('weakest_subsystem')} - {row.get('recommended_next_slice')}"
            )
    else:
        lines.append("- No repair items.")
    if comparative_report:
        lines.extend(["", "## Comparative Benchmark", ""])
        lines.append(f"- Summary: {comparative_report.get('summary') or 'No comparative summary recorded.'}")
    if summary_notes:
        lines.extend(["", "## Notes", ""])
        for note in summary_notes:
            lines.append(f"- {note}")
    report_path = root / "VM_CAPABILITY.md"
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"score_path": str(score_path), "report_path": str(report_path)}
