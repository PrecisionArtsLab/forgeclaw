from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
OCR97_SRC = ROOT.parent / "ocr97" / "src"
for source_root in (OCR97_SRC, SRC):
    if source_root.exists() and str(source_root) not in sys.path:
        sys.path.insert(0, str(source_root))


def _write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    temp.replace(path)


def _make_product_image(path: Path) -> None:
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (1200, 800), "white")
    draw = ImageDraw.Draw(image)
    font_path = Path(os.getenv("WINDIR") or "C:/Windows") / "Fonts" / "arial.ttf"
    title = ImageFont.truetype(str(font_path), 58) if font_path.exists() else ImageFont.load_default()
    body = ImageFont.truetype(str(font_path), 38) if font_path.exists() else ImageFont.load_default()
    draw.rounded_rectangle((90, 90, 1110, 710), radius=30, outline="#172033", width=5)
    draw.text((150, 170), "AURORA TRAVEL MUG", fill="#111827", font=title)
    draw.text((150, 290), "Stainless steel - 20 oz", fill="#334155", font=body)
    draw.text((150, 360), "Condition: New in box", fill="#334155", font=body)
    draw.text((150, 430), "Suggested price: $24.95", fill="#334155", font=body)
    image.save(path)


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request: Any, client_address: Any) -> None:
        _exc_type, exc, _traceback = sys.exc_info()
        if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def _start_fixture() -> tuple[ThreadingHTTPServer, str]:
    fixture_dir = ROOT / "benchmarks"
    handler = lambda *args, **kwargs: QuietHandler(*args, directory=str(fixture_dir), **kwargs)
    server = QuietServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_port}/local_draft_fixture.html"


def _ocr_product(path: Path) -> dict[str, Any]:
    from forgeclaw.vision.config import VisionConfig
    from forgeclaw.vision.ocr97_pipeline import run

    cfg = VisionConfig.load()
    result = run(str(path), intent="Read product name, size, condition, and suggested price", cfg=cfg)
    summary = str(getattr(result, "screen_summary", "") or "")
    labels = [str(getattr(item, "label", "") or "") for item in list(getattr(result, "elements", []) or [])]
    text = "\n".join([summary, *labels]).strip()
    return {"ok": bool(getattr(result, "ok", False)) and "aurora" in text.lower(), "text": text[:4000], "source_pipeline": str(getattr(result, "source_pipeline", "") or ""), "error": str(getattr(result, "error", "") or "")}


def run_benchmark(output_dir: Path) -> dict[str, Any]:
    from forgeclaw.contracts import StepPlan
    from forgeclaw.state import ActionKind
    from forgeclaw.web_agent import run_web_agent_task
    from forgeclaw.workflow import WorkflowPlan, WorkflowRun, run_workflow_plan

    output_dir.mkdir(parents=True, exist_ok=True)
    image_path = output_dir / "aurora_travel_mug.png"
    _make_product_image(image_path)
    ocr = _ocr_product(image_path)
    server, url = _start_fixture()
    try:
        artifact_root = output_dir / "forgeclaw_runs"
        create = run_web_agent_task(
            StepPlan(
                step_id="create_draft", session_id="local_draft", action=ActionKind.WEB_AGENT_TASK,
                web_task="Create a local listing draft from the supplied product image", url=url,
                allowed_hosts=["127.0.0.1"], success_criteria="Draft ID:", persist_session=True,
                browser_session_id="local_draft_session",
                artifact_policy={"deterministic_actions": [
                    {"action": "upload", "selector": "#image", "path": str(image_path)},
                    {"action": "fill", "selector": "#title", "value": "Aurora Travel Mug 20 oz"},
                    {"action": "fill", "selector": "#description", "value": "New-in-box stainless steel Aurora travel mug, 20 oz. Product details were read from the attached image."},
                    {"action": "fill", "selector": "#price", "value": "24.95"},
                    {"action": "select", "selector": "#condition", "value": "new"},
                    {"action": "click", "selector": "#save", "label": "Save draft"},
                    {"action": "wait_for_text", "value": "Draft ID:"},
                ]},
            ), artifact_root=artifact_root,
        )

        pause_plan = WorkflowPlan.from_dict({
            "workflow_id": "local_draft_approval", "goal": "Require approval before publishing",
            "nodes": [
                {"node_id": "human_approval", "kind": "pause_for_human", "intent": "Review the local draft."},
                {"node_id": "approve_in_browser", "kind": "browser_task", "depends_on": ["human_approval"]},
            ],
        })
        paused = run_workflow_plan(pause_plan, executor=lambda node, context: {"ok": True}, artifact_root=output_dir / "pause")
        approve = run_web_agent_task(
            StepPlan(
                step_id="approve_draft", session_id="local_draft", action=ActionKind.WEB_AGENT_TASK,
                web_task="Reopen and approve the saved local draft", url=url, allowed_hosts=["127.0.0.1"],
                success_criteria="status: approved", resume_session=True, persist_session=True,
                browser_session_id="local_draft_session",
                artifact_policy={"deterministic_actions": [
                    {"action": "click", "selector": "#approve-button-drifted", "label": "Approve draft", "role": "button"},
                    {"action": "wait_for_text", "value": "status: approved"},
                ]},
            ), artifact_root=artifact_root,
        )
        resumed_state = WorkflowRun(
            workflow_id="local_draft_approval", goal="Require approval before publishing", status="active",
            completed_nodes=["human_approval"], timeline=list(paused.get("timeline") or []),
        )
        resumed = run_workflow_plan(pause_plan, executor=lambda node, context: {"ok": bool(approve.get("ok")), "artifacts": [{"artifact_id": "approved", "kind": "browser_evidence", "path": str(approve.get("result_path") or "")}], "error_class": str(approve.get("error_class") or "")}, artifact_root=output_dir / "resume", run_state=resumed_state)
    finally:
        server.shutdown()
        server.server_close()

    create_text = str((create.get("dom_evidence") or {}).get("text_excerpt") or create.get("summary") or "")
    approve_text = str((approve.get("dom_evidence") or {}).get("text_excerpt") or approve.get("summary") or "")
    checks = {
        "image_read_by_ocr_route": bool(ocr.get("ok")),
        "draft_created_through_forgeclaw": bool(create.get("ok")) and "Draft ID:" in create_text,
        "image_uploaded": any(row.get("action") == "upload" and row.get("ok") for row in create.get("action_history") or []),
        "required_fields_saved": all(token in create_text for token in ("Aurora Travel Mug", "needs_approval")),
        "human_checkpoint_written": paused.get("status") == "waiting_human" and bool(paused.get("checkpoints")),
        "session_reopened": any(row.get("action") == "goto" for row in approve.get("action_history") or []),
        "selector_drift_healed": any(row.get("action") == "click" and row.get("healed") for row in approve.get("action_history") or []),
        "approval_resumed": resumed.get("status") == "completed" and "status: approved" in approve_text,
        "before_after_screenshots": len(create.get("screenshots") or []) >= 2 and len(approve.get("screenshots") or []) >= 2,
    }
    weights = {
        "image_read_by_ocr_route": 15, "draft_created_through_forgeclaw": 20, "image_uploaded": 10,
        "required_fields_saved": 15, "human_checkpoint_written": 10, "session_reopened": 10,
        "selector_drift_healed": 5, "approval_resumed": 10, "before_after_screenshots": 5,
    }
    score = sum(points for name, points in weights.items() if checks[name])
    payload = {
        "schema_version": 1, "suite_id": "forgeclaw_local_draft_workflow", "status": "passed" if score >= 90 else "failed",
        "score": score, "completed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "fixture_url": url, "checks": checks, "weights": weights, "ocr": ocr,
        "create_result": create, "paused_workflow": paused, "approve_result": approve, "resumed_workflow": resumed,
    }
    _write(output_dir / "draft_workflow_summary.json", payload)
    report = ["# ForgeClaw Local Draft Workflow", "", f"- Status: `{payload['status']}`", f"- Score: `{score}/100`", f"- OCR lane: `{ocr.get('source_pipeline')}`", "", "## Checks", ""]
    report.extend(f"- [{'x' if ok else ' '}] {name}: {weights[name]} points" for name, ok in checks.items())
    (output_dir / "LOCAL_DRAFT_WORKFLOW_REPORT.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="Run ForgeClaw's real local image-to-draft workflow benchmark.")
    root = Path(os.getenv("FORGECLAW_REPORT_ROOT") or (Path.home() / ".forgeclaw" / "reports"))
    parser.add_argument("--output-dir", default=str(root / "local_draft_workflow" / datetime.now().strftime("%Y%m%d_%H%M%S")))
    args = parser.parse_args()
    result = run_benchmark(Path(args.output_dir).resolve())
    print(json.dumps({"status": result["status"], "score": result["score"], "output_dir": str(Path(args.output_dir).resolve())}, indent=2))
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
