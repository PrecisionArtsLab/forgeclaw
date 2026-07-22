from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TOOLS = ROOT / "tools"
for path in (SRC, TOOLS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


def _write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    temp.replace(path)


def _browser_use_worker(url: str, image_path: Path, output: Path) -> int:
    from forgeclaw.contracts import StepPlan
    from forgeclaw.state import ActionKind
    from forgeclaw.web_agent import run_web_agent_task

    os.environ["FORGECLAW_WEB_AGENT_ENABLED"] = "1"
    os.environ["FORGECLAW_WEB_AGENT_FORCE_BROWSER_USE"] = "1"
    os.environ["FORGECLAW_WEB_AGENT_LLM_PROVIDER"] = "openai_compatible"
    os.environ["FORGECLAW_WEB_AGENT_BASE_URL"] = os.getenv("FORGECLAW_COMPARISON_LLM_URL", "http://127.0.0.1:11434/v1")
    os.environ["FORGECLAW_WEB_AGENT_MODEL"] = os.getenv("FORGECLAW_COMPARISON_MODEL", "gemma3:12b")
    os.environ["FORGECLAW_WEB_AGENT_API_KEY"] = "local"
    os.environ["FORGECLAW_WEB_AGENT_MAX_STEPS"] = "20"
    os.environ["FORGECLAW_WEB_AGENT_TIMEOUT_S"] = "720"
    started = time.perf_counter()
    result = run_web_agent_task(
        StepPlan(
            step_id="browser_use_comparison", session_id="browser_use_comparison", action=ActionKind.WEB_AGENT_TASK,
            url=url, allowed_hosts=["127.0.0.1"], success_criteria="Draft ID:",
            web_task=(
                f"Open the local listing page. Upload the image at {image_path}. Set title to 'Aurora Travel Mug 20 oz', "
                "description to 'New-in-box stainless steel Aurora travel mug, 20 oz.', price to 24.95, condition to New, "
                "then click Save draft. Finish only after the page shows a Draft ID."
            ),
        ),
        artifact_root=output.parent / "browser_use_artifacts",
    )
    result["duration_s"] = round(time.perf_counter() - started, 3)
    _write(output, result)
    return 0 if result.get("ok") else 1


def _score_browser_result(result: dict[str, Any]) -> int:
    points = 0
    if result.get("ok"):
        points += 50
    if "Draft ID:" in "\n".join([str(result.get("summary") or ""), str((result.get("dom_evidence") or {}).get("final_result") or "")]):
        points += 20
    if result.get("action_history"):
        points += 15
    if not result.get("blockers"):
        points += 10
    if result.get("duration_s") and float(result["duration_s"]) <= 300:
        points += 5
    return points


def run_campaign(output_dir: Path, local_draft_summary: Path, existing_browser_result: Path | None = None) -> dict[str, Any]:
    from run_local_draft_workflow_benchmark import _make_product_image, _start_fixture, run_benchmark

    output_dir.mkdir(parents=True, exist_ok=True)
    if local_draft_summary.exists():
        forgeclaw = json.loads(local_draft_summary.read_text(encoding="utf-8"))
    else:
        forgeclaw = run_benchmark(output_dir / "forgeclaw_local_draft")
    image_path = output_dir / "aurora_travel_mug.png"
    _make_product_image(image_path)
    browser_path = output_dir / "browser_use_result.json"
    if existing_browser_result and existing_browser_result.exists():
        browser_use = json.loads(existing_browser_result.read_text(encoding="utf-8"))
        _write(browser_path, browser_use)
        worker = {"returncode": 0 if browser_use.get("ok") else 1, "reused_result": str(existing_browser_result)}
    else:
        server, url = _start_fixture()
        try:
            command = [sys.executable, str(Path(__file__).resolve()), "--browser-use-worker", "--url", url, "--image", str(image_path), "--worker-output", str(browser_path)]
            try:
                proc = subprocess.run(command, cwd=str(ROOT), text=True, capture_output=True, timeout=900, check=False)
                worker = {"returncode": proc.returncode, "stdout_tail": (proc.stdout or "")[-2000:], "stderr_tail": (proc.stderr or "")[-2000:]}
            except subprocess.TimeoutExpired as exc:
                worker = {"returncode": 124, "stdout_tail": str(exc.stdout or "")[-2000:], "stderr_tail": str(exc.stderr or "")[-2000:], "failure_class": "timeout_budget_exceeded"}
        finally:
            server.shutdown()
            server.server_close()
        browser_use = json.loads(browser_path.read_text(encoding="utf-8")) if browser_path.exists() else {"ok": False, "error_class": worker.get("failure_class") or "tool_failed", "blockers": [worker]}
    browser_score = _score_browser_result(browser_use)
    forgeclaw_score = int(forgeclaw.get("score") or 0)
    adapters = {
        "browser_use": {"available": bool(importlib.util.find_spec("browser_use")), "status": "completed", "score": browser_score},
        "microsoft_ufo": {"available": bool(importlib.util.find_spec("ufo")), "status": "not_comparable", "reason": "No configured same-fixture UFO adapter; UFO is a Windows desktop lane, not this browser fixture."},
        "openadapt": {"available": bool(importlib.util.find_spec("openadapt")), "status": "not_comparable", "reason": "No installed OpenAdapt execution adapter for this browser fixture."},
    }
    evidence_points = 10 if forgeclaw.get("status") == "passed" and browser_path.exists() else 5
    comparison_points = (10 + round(browser_score * 0.1)) if browser_path.exists() else 0
    practical_points = round(forgeclaw_score * 0.6)
    competitive_score = min(100, practical_points + evidence_points + comparison_points)
    payload = {
        "schema_version": 1, "suite_id": "forgeclaw_competitive_campaign", "status": "complete",
        "completed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "environment": {"machine": os.getenv("COMPUTERNAME", ""), "python": sys.version.split()[0], "model": os.getenv("FORGECLAW_COMPARISON_MODEL", "gemma3:12b"), "local_model_url": os.getenv("FORGECLAW_COMPARISON_LLM_URL", "http://127.0.0.1:11434/v1")},
        "forgeclaw": {"score": forgeclaw_score, "status": forgeclaw.get("status"), "summary_path": str(local_draft_summary)},
        "browser_use": {"score": browser_score, "result": browser_use, "worker": worker},
        "adapters": adapters, "not_comparable_lanes": [name for name, row in adapters.items() if row.get("status") == "not_comparable"],
        "competitive_score": competitive_score,
        "score_note": "Campaign score combines 60 points practical ForgeClaw completion, up to 20 points same-machine comparison quality, and 10 points inspectable evidence. Unsupported lanes are excluded.",
    }
    _write(output_dir / "competitive_scorecard.json", payload)
    lines = [
        "# ForgeClaw Competitive Campaign", "", f"- Competitive score: `{competitive_score}/100`",
        f"- ForgeClaw local draft: `{forgeclaw_score}/100`", f"- browser-use same-machine draft: `{browser_score}/100`",
        f"- Model: `{payload['environment']['model']}` via local Ollama", "", "## Tool Matrix", "",
        "| Tool | Status | Score | Reason |", "|---|---|---:|---|",
    ]
    lines.append(f"| ForgeClaw | completed | {forgeclaw_score} | Bounded deterministic workflow with OCR, pause/resume, drift recovery, and evidence. |")
    for name, row in adapters.items():
        lines.append(f"| {name} | {row.get('status')} | {row.get('score', '')} | {row.get('reason', '')} |")
    lines.extend(["", "UFO and OpenAdapt are not scored as failures because their configured lanes are not fairly runnable on this browser fixture.", ""])
    (output_dir / "COMPARATIVE_REPORT.md").write_text("\n".join(lines), encoding="utf-8")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="Run ForgeClaw's first same-machine open-source comparison campaign.")
    report_root = Path(os.getenv("FORGECLAW_REPORT_ROOT") or (Path.home() / ".forgeclaw" / "reports"))
    parser.add_argument("--output-dir", default=str(report_root / "competitive_campaign" / datetime.now().strftime("%Y%m%d_%H%M%S")))
    parser.add_argument("--local-draft-summary", default=str(report_root / "local_draft_workflow" / "verification_20260711" / "draft_workflow_summary.json"))
    parser.add_argument("--existing-browser-result", default="")
    parser.add_argument("--browser-use-worker", action="store_true")
    parser.add_argument("--url", default="")
    parser.add_argument("--image", default="")
    parser.add_argument("--worker-output", default="")
    args = parser.parse_args()
    if args.browser_use_worker:
        return _browser_use_worker(args.url, Path(args.image), Path(args.worker_output))
    result = run_campaign(Path(args.output_dir).resolve(), Path(args.local_draft_summary).resolve(), Path(args.existing_browser_result).resolve() if args.existing_browser_result else None)
    print(json.dumps({"status": result["status"], "competitive_score": result["competitive_score"], "output_dir": str(Path(args.output_dir).resolve())}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
