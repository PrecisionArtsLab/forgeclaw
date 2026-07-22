from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping


REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

import run_ocr_heavy_campaign as campaign  # noqa: E402
from forgeclaw.vision.config import VisionConfig  # noqa: E402
from forgeclaw.vision.ocr97_pipeline import run as run_ocr97_pipeline  # noqa: E402

try:  # noqa: E402
    from ocr97.truth_benchmark import load_manifest, score_case
    from ocr97.truth_runner import generate_image_fixtures
except Exception as exc:  # pragma: no cover - surfaced in report
    load_manifest = None
    score_case = None
    generate_image_fixtures = None
    OCR97_IMPORT_ERROR = str(exc)
else:
    OCR97_IMPORT_ERROR = ""


DEFAULT_SUITE_A = ["invoice_basic", "settings_form", "shipping_table", "invoice_dense", "degraded_invoice"]
LATENCY_BUCKETS = [
    "model_load_overhead_ms",
    "preprocessing_overhead_ms",
    "ocr_engine_time_ms",
    "fallback_or_chaining_overhead_ms",
    "residual_overhead_ms",
]


def _baseline_key(*, suite: str, case_id: str, run_label: str) -> str:
    return f"{suite}::{case_id}::{run_label}"


@dataclass
class ProfileRun:
    suite: str
    case_id: str
    run_label: str
    fixture_path: str
    passed: bool
    score: float
    total_latency_ms: float
    latency_breakdown: Dict[str, float]
    timing_meta: Dict[str, Any]
    fallback_happened: bool
    selected_engine: str
    selected_preprocess: str
    runtime_meta: Dict[str, Any]
    extra: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "suite": self.suite,
            "case_id": self.case_id,
            "run_label": self.run_label,
            "fixture_path": self.fixture_path,
            "passed": self.passed,
            "score": self.score,
            "total_latency_ms": self.total_latency_ms,
            "latency_breakdown": dict(self.latency_breakdown),
            "timing_meta": dict(self.timing_meta),
            "fallback_happened": self.fallback_happened,
            "selected_engine": self.selected_engine,
            "selected_preprocess": self.selected_preprocess,
            "runtime_meta": dict(self.runtime_meta),
            "extra": dict(self.extra),
        }


def _coerce_ms(value: Any) -> float:
    try:
        return round(max(0.0, float(value)), 2)
    except Exception:
        return 0.0


def _clone_breakdown(raw: Mapping[str, Any] | None) -> Dict[str, float]:
    out = {key: 0.0 for key in LATENCY_BUCKETS}
    if not isinstance(raw, Mapping):
        return out
    for key in LATENCY_BUCKETS:
        out[key] = _coerce_ms(raw.get(key))
    return out


def _percent(value: float, total: float) -> float:
    if total <= 0.0:
        return 0.0
    return round((value / total) * 100.0, 2)


def _percentile(values: Iterable[float], pct: float) -> float:
    ordered = sorted(float(v) for v in values)
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return round(ordered[0], 2)
    idx = (len(ordered) - 1) * pct
    lower = int(idx)
    upper = min(lower + 1, len(ordered) - 1)
    weight = idx - lower
    return round((ordered[lower] * (1.0 - weight)) + (ordered[upper] * weight), 2)


def _make_cfg() -> VisionConfig:
    cfg = VisionConfig()
    cfg.apply_profile("ocr_extract")
    cfg.primary = "ocr97"
    cfg.preferred_pipeline = "ocr97"
    return cfg


def _load_baseline_case_summaries(path_str: str) -> Dict[str, Dict[str, Any]]:
    raw = str(path_str or "").strip()
    if not raw:
        return {}
    path = Path(raw)
    summary_path = path / "case_summary.json" if path.is_dir() else path
    if not summary_path.exists():
        return {}
    try:
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for row in list(payload or []):
        if not isinstance(row, dict):
            continue
        key = _baseline_key(
            suite=str(row.get("suite") or ""),
            case_id=str(row.get("case_id") or ""),
            run_label=str(row.get("run_label") or ""),
        )
        out[key] = dict(row)
    return out


def _suite_a_plans(selected: List[str]) -> List[Any]:
    wanted = {item.strip() for item in selected if item.strip()}
    return [plan for plan in campaign.PLAN if plan.fixture_id in wanted]


def _run_suite_a_case(plan: Any, run_root: Path, cfg: VisionConfig) -> ProfileRun:
    case_result = campaign._run_case(  # noqa: SLF001
        plan,
        run_root,
        cfg,
        primary_pipeline="ocr97",
        comparison_pipeline="ocr97",
    )
    evidence = json.loads((run_root / "ocr_evidence.json").read_text(encoding="utf-8"))
    raw_output = dict((evidence.get("raw_output") or {}))
    runtime_meta = dict(raw_output.get("runtime_meta") or {})
    timing_meta = dict(runtime_meta.get("timing_meta") or {})
    breakdown = _clone_breakdown(runtime_meta.get("latency_breakdown"))
    total_latency_ms = _coerce_ms(runtime_meta.get("latency_ms") or case_result.get("parse_elapsed_ms"))
    attempts = list(runtime_meta.get("attempts") or [])
    primary_attempt = next((row for row in attempts if str(row.get("attempt_role") or "") == "primary"), {})
    final_quality = float((runtime_meta.get("quality") or {}).get("score") or 0.0)
    primary_quality = float(primary_attempt.get("score") or 0.0)
    second_attempt = next((row for row in attempts if str(row.get("attempt_role") or "") == "fallback_chain"), {})
    return ProfileRun(
        suite="suite_a_forgeclaw",
        case_id=str(plan.fixture_id),
        run_label=str(run_root.name),
        fixture_path=str(run_root / "artifacts" / "source_screen.png"),
        passed=str(case_result.get("final_verdict") or "") == "passed",
        score=float((case_result.get("score") or {}).get("total") or 0.0),
        total_latency_ms=total_latency_ms,
        latency_breakdown=breakdown,
        timing_meta=timing_meta,
        fallback_happened=breakdown.get("fallback_or_chaining_overhead_ms", 0.0) > 0.0,
        selected_engine=str(timing_meta.get("engine_selected") or raw_output.get("engine") or ""),
        selected_preprocess=str(timing_meta.get("selected_preprocess") or raw_output.get("selected_preprocess") or ""),
        runtime_meta=runtime_meta,
        extra={
            "quality_score": final_quality,
            "primary_attempt_quality": primary_quality,
            "score_gain_from_fallback": round(final_quality - primary_quality, 4),
            "missing_fields": list(case_result.get("missing_fields") or []),
            "uncertain_count": len(list(case_result.get("uncertain_fields") or [])),
            "fast_accept_applied": bool(timing_meta.get("fast_accept_applied")),
            "fast_accept_reason": str(timing_meta.get("fast_accept_reason") or ""),
            "fast_accept_thresholds": dict(timing_meta.get("fast_accept_thresholds") or {}),
            "second_local_engine_skipped": bool(timing_meta.get("second_local_engine_skipped")),
            "second_local_engine_latency_ms": _coerce_ms(second_attempt.get("latency_ms")),
        },
    )


def _run_suite_b_case(case: Mapping[str, Any], fixture_path: Path, run_label: str, cfg: VisionConfig) -> ProfileRun:
    result = run_ocr97_pipeline(str(fixture_path), "Extract exact business fields and preserve numeric values.", cfg)
    runtime_meta = dict(result.runtime_meta or {})
    timing_meta = dict(runtime_meta.get("timing_meta") or {})
    breakdown = _clone_breakdown(runtime_meta.get("latency_breakdown"))
    total_latency_ms = _coerce_ms(runtime_meta.get("latency_ms") or result.inference_ms)
    extracted_text = str(result.screen_summary or "")
    scoring = dict(score_case(case, extracted_text=extracted_text) if score_case else {})
    score_value = float(scoring.get("score") or 0.0)
    attempts = list(runtime_meta.get("attempts") or [])
    primary_attempt = next((row for row in attempts if str(row.get("attempt_role") or "") == "primary"), {})
    second_attempt = next((row for row in attempts if str(row.get("attempt_role") or "") == "fallback_chain"), {})
    final_quality = float((runtime_meta.get("quality") or {}).get("score") or 0.0)
    primary_quality = float(primary_attempt.get("score") or 0.0)
    return ProfileRun(
        suite="suite_b_ocr97_truth",
        case_id=str(case.get("id") or "unknown"),
        run_label=run_label,
        fixture_path=str(fixture_path),
        passed=score_value >= 85.0,
        score=score_value,
        total_latency_ms=total_latency_ms,
        latency_breakdown=breakdown,
        timing_meta=timing_meta,
        fallback_happened=breakdown.get("fallback_or_chaining_overhead_ms", 0.0) > 0.0,
        selected_engine=str(timing_meta.get("engine_selected") or ""),
        selected_preprocess=str(timing_meta.get("selected_preprocess") or ""),
        runtime_meta=runtime_meta,
        extra={
            "quality_score": final_quality,
            "primary_attempt_quality": primary_quality,
            "score_gain_from_fallback": round(final_quality - primary_quality, 4),
            "field_score": score_value,
            "case_label": str(case.get("label") or case.get("id") or ""),
            "fast_accept_applied": bool(timing_meta.get("fast_accept_applied")),
            "fast_accept_reason": str(timing_meta.get("fast_accept_reason") or ""),
            "fast_accept_thresholds": dict(timing_meta.get("fast_accept_thresholds") or {}),
            "second_local_engine_skipped": bool(timing_meta.get("second_local_engine_skipped")),
            "second_local_engine_latency_ms": _coerce_ms(second_attempt.get("latency_ms")),
        },
    )


def _serialize_case_summary(run: ProfileRun, baseline_rows: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    total = run.total_latency_ms
    baseline = dict(
        baseline_rows.get(
            _baseline_key(suite=run.suite, case_id=run.case_id, run_label=run.run_label),
            {},
        )
        or {}
    )
    baseline_total = _coerce_ms(baseline.get("total_latency_ms"))
    baseline_buckets = dict(baseline.get("buckets_ms") or {})
    extra = dict(run.extra)
    if baseline:
        extra["delta_total_ms_vs_baseline"] = round(total - baseline_total, 2)
        extra["delta_fallback_ms_vs_baseline"] = round(
            run.latency_breakdown.get("fallback_or_chaining_overhead_ms", 0.0)
            - _coerce_ms(baseline_buckets.get("fallback_or_chaining_overhead_ms")),
            2,
        )
        extra["delta_score_vs_baseline"] = round(run.score - float(baseline.get("score") or 0.0), 2)
    if extra.get("fast_accept_applied"):
        extra["estimated_saved_ms_vs_prior_dual_engine"] = extra.get("second_local_engine_latency_ms", 0.0)
    return {
        "suite": run.suite,
        "case_id": run.case_id,
        "run_label": run.run_label,
        "passed": run.passed,
        "score": run.score,
        "total_latency_ms": total,
        "buckets_ms": dict(run.latency_breakdown),
        "buckets_percent": {key: _percent(value, total) for key, value in run.latency_breakdown.items()},
        "selected_engine": run.selected_engine,
        "selected_preprocess": run.selected_preprocess,
        "fallback_happened": run.fallback_happened,
        "fixture_path": run.fixture_path,
        "timing_meta": dict(run.timing_meta),
        "extra": extra,
    }


def _aggregate_runs(runs: List[ProfileRun]) -> Dict[str, Any]:
    bucket_summary: Dict[str, Dict[str, Any]] = {}
    total_latencies = [row.total_latency_ms for row in runs]
    share_of_total = {
        key: round(sum(row.latency_breakdown.get(key, 0.0) for row in runs) / max(1.0, sum(total_latencies)) * 100.0, 2)
        for key in LATENCY_BUCKETS
    }
    cold_runs = [row for row in runs if row.run_label.endswith("_cold")]
    warm_runs = [row for row in runs if "_warm_" in row.run_label]
    for key in LATENCY_BUCKETS:
        values = [row.latency_breakdown.get(key, 0.0) for row in runs]
        warm_values = [row.latency_breakdown.get(key, 0.0) for row in warm_runs]
        cold_values = [row.latency_breakdown.get(key, 0.0) for row in cold_runs]
        median_ms = _percentile(values, 0.5)
        cold_median = _percentile(cold_values, 0.5)
        warm_median = _percentile(warm_values, 0.5)
        if key == "model_load_overhead_ms":
            quality_dependency = "mostly_waste" if warm_median < max(1.0, cold_median * 0.5) else "partially_reducible"
        elif key == "fallback_or_chaining_overhead_ms":
            quality_dependency = "mostly_waste"
        elif key == "preprocessing_overhead_ms":
            quality_dependency = "partially_reducible"
        else:
            quality_dependency = "required"
        reduction_factor = {"required": 0.15, "partially_reducible": 0.3, "mostly_waste": 0.5}[quality_dependency]
        bucket_summary[key] = {
            "current_median_ms": median_ms,
            "current_p95_ms": _percentile(values, 0.95),
            "current_max_ms": round(max(values) if values else 0.0, 2),
            "share_of_total_percent": share_of_total[key],
            "cold_median_ms": cold_median,
            "warm_median_ms": warm_median,
            "quality_dependency": quality_dependency,
            "improvement_headroom_ms": round(median_ms * reduction_factor, 2),
        }
    wasted = sorted(
        (
            {
                "suite": row.suite,
                "case_id": row.case_id,
                "run_label": row.run_label,
                "fallback_or_chaining_overhead_ms": row.latency_breakdown.get("fallback_or_chaining_overhead_ms", 0.0),
                "selected_engine": row.selected_engine,
                "score": row.score,
            }
            for row in runs
        ),
        key=lambda item: item["fallback_or_chaining_overhead_ms"],
        reverse=True,
    )[:5]
    unjustified = []
    for row in runs:
        fallback_ms = row.latency_breakdown.get("fallback_or_chaining_overhead_ms", 0.0)
        score_gain = float(row.extra.get("score_gain_from_fallback") or 0.0)
        if fallback_ms >= 500.0 and score_gain < 0.03:
            unjustified.append(
                {
                    "suite": row.suite,
                    "case_id": row.case_id,
                    "run_label": row.run_label,
                    "fallback_or_chaining_overhead_ms": fallback_ms,
                    "score_gain_from_fallback": round(score_gain, 4),
                    "selected_engine": row.selected_engine,
                }
            )
    return {
        "run_count": len(runs),
        "latency_ms": {
            "median": _percentile(total_latencies, 0.5),
            "p95": _percentile(total_latencies, 0.95),
            "max": round(max(total_latencies) if total_latencies else 0.0, 2),
        },
        "bucket_summary": bucket_summary,
        "cold_vs_warm": {
            "cold_run_count": len(cold_runs),
            "warm_run_count": len(warm_runs),
            "latency_ms": {
                "cold_median": _percentile([row.total_latency_ms for row in cold_runs], 0.5),
                "warm_median": _percentile([row.total_latency_ms for row in warm_runs], 0.5),
            },
        },
        "largest_wasted_time_cases": wasted,
        "fallback_not_justified_cases": unjustified,
    }


def _build_optimization_plan(aggregate: Dict[str, Any]) -> str:
    bucket_summary = dict(aggregate.get("bucket_summary") or {})
    lines = [
        "# OCR97 Latency Optimization Plan",
        "",
        "Generated from measured OCR97 latency attribution. Changes are limited to buckets with demonstrated headroom.",
        "",
    ]
    decisions = {
        "model_load_overhead_ms": "Add engine warm-state caching, lazy one-time init caches, and reuse OCR engine objects across runs.",
        "preprocessing_overhead_ms": "Cache preprocess variants by image fingerprint, short-circuit unused variants, and split always-run preprocess from quality-escalation preprocess.",
        "ocr_engine_time_ms": "Profile image size and page-region routing before touching model choice; optimize granularity before quality cuts.",
        "fallback_or_chaining_overhead_ms": "Gate consensus, cleanup, region retry, and alternate-engine hops behind measurable quality triggers.",
        "residual_overhead_ms": "Trace remaining orchestration overhead and either classify it or remove duplicate router work.",
    }
    for key in LATENCY_BUCKETS:
        bucket = dict(bucket_summary.get(key) or {})
        if not bucket:
            continue
        lines.extend(
            [
                f"## {key}",
                f"- Current median: `{bucket.get('current_median_ms', 0.0)} ms`",
                f"- Current p95: `{bucket.get('current_p95_ms', 0.0)} ms`",
                f"- Share of total: `{bucket.get('share_of_total_percent', 0.0)}%`",
                f"- Quality dependency: `{bucket.get('quality_dependency', 'required')}`",
                f"- Improvement headroom: `{bucket.get('improvement_headroom_ms', 0.0)} ms`",
                f"- Recommended change: {decisions[key]}",
                "",
            ]
        )
    return "\n".join(lines).strip() + "\n"


def _build_report(case_summaries: List[Dict[str, Any]], aggregate: Dict[str, Any], import_error: str) -> str:
    lines = [
        "# OCR97 Latency Attribution Report",
        "",
        f"- Generated: `{datetime.now().isoformat(timespec='seconds')}`",
        f"- OCR97 import status: `{'ok' if not import_error else import_error}`",
        "",
        "## Case Summaries",
        "",
    ]
    for row in case_summaries:
        lines.extend(
            [
                f"### {row['suite']} :: {row['case_id']} :: {row['run_label']}",
                f"- Passed field extraction scoring: `{row['passed']}` at score `{row['score']}`",
                f"- Total latency: `{row['total_latency_ms']} ms`",
                f"- Selected engine: `{row['selected_engine']}`",
                f"- Selected preprocess: `{row['selected_preprocess']}`",
                f"- Fallback or chaining happened: `{row['fallback_happened']}`",
                f"- Fast-accept applied: `{row['extra'].get('fast_accept_applied', False)}`",
                f"- Fast-accept reason: `{row['extra'].get('fast_accept_reason', '')}`",
                f"- Second local engine skipped: `{row['extra'].get('second_local_engine_skipped', False)}`",
            ]
        )
        if row["extra"].get("estimated_saved_ms_vs_prior_dual_engine") is not None:
            lines.append(
                f"- Estimated latency saved vs prior dual-engine path: `{row['extra'].get('estimated_saved_ms_vs_prior_dual_engine', 0.0)} ms`"
            )
        if "delta_total_ms_vs_baseline" in row["extra"]:
            lines.append(
                f"- Delta vs baseline total/fallback/score: `{row['extra']['delta_total_ms_vs_baseline']} ms / {row['extra']['delta_fallback_ms_vs_baseline']} ms / {row['extra']['delta_score_vs_baseline']}`"
            )
        for key in LATENCY_BUCKETS:
            lines.append(f"- {key}: `{row['buckets_ms'][key]} ms` ({row['buckets_percent'][key]}%)")
        lines.append("")
    lines.extend(
        [
            "## Aggregate Summary",
            "",
            f"- Total runs: `{aggregate['run_count']}`",
            f"- Latency median/p95/max: `{aggregate['latency_ms']['median']} / {aggregate['latency_ms']['p95']} / {aggregate['latency_ms']['max']} ms`",
            f"- Cold median: `{aggregate['cold_vs_warm']['latency_ms']['cold_median']} ms`",
            f"- Warm median: `{aggregate['cold_vs_warm']['latency_ms']['warm_median']} ms`",
            "",
            "### Bucket Summary",
            "",
        ]
    )
    for key, bucket in (aggregate.get("bucket_summary") or {}).items():
        lines.extend(
            [
                f"- {key}: median `{bucket['current_median_ms']} ms`, p95 `{bucket['current_p95_ms']} ms`, share `{bucket['share_of_total_percent']}%`, dependency `{bucket['quality_dependency']}`, headroom `{bucket['improvement_headroom_ms']} ms`",
            ]
        )
    lines.extend(["", "### Largest Wasted Time Cases", ""])
    for row in aggregate.get("largest_wasted_time_cases") or []:
        lines.append(
            f"- {row['suite']} / {row['case_id']} / {row['run_label']}: `{row['fallback_or_chaining_overhead_ms']} ms` fallback overhead on `{row['selected_engine']}`"
        )
    lines.extend(["", "### Fallback Not Justified Cases", ""])
    for row in aggregate.get("fallback_not_justified_cases") or []:
        lines.append(
            f"- {row['suite']} / {row['case_id']} / {row['run_label']}: `{row['fallback_or_chaining_overhead_ms']} ms` fallback cost for only `{row['score_gain_from_fallback']}` quality gain"
        )
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Profile OCR97 latency inside ForgeClaw's OCR97-first lane.")
    default_report_root = Path(os.getenv("FORGECLAW_REPORT_ROOT") or (Path.home() / ".forgeclaw" / "reports"))
    parser.add_argument("--output-dir", default=str(default_report_root / f"ocr97_latency_profile_{datetime.now().strftime('%Y%m%d_%H%M%S')}"))
    parser.add_argument("--baseline-dir", default="", help="Prior profiler output directory or case_summary.json for before/after comparison.")
    parser.add_argument("--fixtures", default=",".join(DEFAULT_SUITE_A))
    parser.add_argument("--cold-runs", type=int, default=1)
    parser.add_argument("--warm-runs", type=int, default=2)
    parser.add_argument("--skip-suite-b", action="store_true")
    parser.add_argument(
        "--truth-manifest",
        default=str(
            Path(
                os.getenv("FORGECLAW_OCR97_TRUTH_MANIFEST")
                or (REPO_ROOT / "benchmarks" / "truth10_manifest.json")
            )
        ),
    )
    parser.add_argument("--truth-limit", type=int, default=3)
    parser.add_argument("--truth-variant", default="mild_degraded")
    args = parser.parse_args()

    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    baseline_rows = _load_baseline_case_summaries(str(args.baseline_dir or ""))

    cfg = _make_cfg()
    runs: List[ProfileRun] = []

    selected_fixtures = [item.strip() for item in str(args.fixtures or "").split(",") if item.strip()]
    for plan in _suite_a_plans(selected_fixtures):
        for idx in range(max(0, int(args.cold_runs))):
            run_root = output_dir / "suite_a" / plan.fixture_id / f"{plan.fixture_id}_cold"
            runs.append(_run_suite_a_case(plan, run_root, cfg))
        for idx in range(max(0, int(args.warm_runs))):
            run_root = output_dir / "suite_a" / plan.fixture_id / f"{plan.fixture_id}_warm_{idx + 1}"
            runs.append(_run_suite_a_case(plan, run_root, cfg))

    truth_manifest_path = Path(str(args.truth_manifest or "")).expanduser() if str(args.truth_manifest or "").strip() else None

    if (
        not args.skip_suite_b
        and truth_manifest_path
        and truth_manifest_path.exists()
        and not OCR97_IMPORT_ERROR
        and load_manifest
        and score_case
        and generate_image_fixtures
    ):
        manifest = load_manifest(truth_manifest_path)
        cases = [case for case in list(manifest.get("cases") or []) if isinstance(case, dict)][: max(0, int(args.truth_limit))]
        suite_b_fixture_dir = output_dir / "suite_b" / "fixtures"
        suite_b_paths = generate_image_fixtures({"cases": cases}, suite_b_fixture_dir, variant=str(args.truth_variant))
        for case in cases:
            case_id = str(case.get("id") or "")
            if not case_id:
                continue
            fixture_path = Path(suite_b_paths[case_id])
            runs.append(_run_suite_b_case(case, fixture_path, f"{case_id}_cold", cfg))
            for idx in range(max(0, int(args.warm_runs))):
                runs.append(_run_suite_b_case(case, fixture_path, f"{case_id}_warm_{idx + 1}", cfg))

    case_summaries = [_serialize_case_summary(run, baseline_rows) for run in runs]
    aggregate = _aggregate_runs(runs)
    report = _build_report(case_summaries, aggregate, OCR97_IMPORT_ERROR)
    optimization_plan = _build_optimization_plan(aggregate)

    (output_dir / "case_runs.json").write_text(json.dumps([run.to_dict() for run in runs], indent=2), encoding="utf-8")
    (output_dir / "case_summary.json").write_text(json.dumps(case_summaries, indent=2), encoding="utf-8")
    (output_dir / "aggregate_summary.json").write_text(json.dumps(aggregate, indent=2), encoding="utf-8")
    (output_dir / "latency_report.md").write_text(report, encoding="utf-8")
    (output_dir / "optimization_plan.md").write_text(optimization_plan, encoding="utf-8")
    print(json.dumps({"ok": True, "output_dir": str(output_dir), "run_count": len(runs)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
