from __future__ import annotations

import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from forgeclaw.browser_session import BrowserSessionStore
from forgeclaw.contracts import StepPlan
from forgeclaw.site_memory import SiteMemoryStore
from forgeclaw.state import ActionKind
from forgeclaw.targeting import TargetCandidate, heal_selector, merge_dom_and_screen_candidates
from forgeclaw.verification import evaluate_success_criteria
from forgeclaw.web_agent import run_web_agent_task
from forgeclaw.workflow import WorkflowPlan, WorkflowRun, run_workflow_plan


def test_browser_session_store_persists_and_resumes(tmp_path):
    store = BrowserSessionStore(tmp_path)

    session = store.start(session_id="listing_portal", persist=True, allowed_hosts=["example.com"])
    store.record_page(
        session,
        url="https://example.com/listing",
        title="Listing page",
        tabs=[{"url": "https://example.com/listing", "title": "Listing page", "active": True}],
    )

    resumed = store.start(session_id="listing_portal", persist=True, resume=True, allowed_hosts=["example.com", "localhost"])

    assert resumed.session_id == "listing_portal"
    assert resumed.profile_mode == "persistent"
    assert resumed.last_url == "https://example.com/listing"
    assert "localhost" in resumed.allowed_hosts


def test_structured_success_criteria_supports_nested_checks(tmp_path):
    download_path = tmp_path / "report.pdf"
    download_path.write_text("ok", encoding="utf-8")
    payload = {
        "final_url": "https://example.com/export",
        "title": "Export completed",
        "dom_evidence": {"text_excerpt": "Your export is ready"},
        "downloads": [{"path": str(download_path), "suggested_name": "report.pdf"}],
    }

    verdict = evaluate_success_criteria(
        payload,
        {
            "all_of": [
                {"kind": "url_contains", "value": "example.com"},
                {"kind": "text_contains", "value": "export is ready"},
                {"kind": "download_completed", "value": "report.pdf"},
            ]
        },
        artifact_dir=tmp_path,
    )

    assert verdict["checked"] is True
    assert verdict["met"] is True


def test_selector_healing_uses_memory_and_reports_ambiguity(tmp_path):
    memory = SiteMemoryStore(tmp_path)
    memory.record_success(
        "example.com",
        selector="button.save",
        label="Save draft",
        role="button",
        url="https://example.com/item",
    )
    candidates = merge_dom_and_screen_candidates(
        dom_elements=[
            {"selector": "button.primary", "text": "Save draft", "role": "button", "confidence": 0.9},
            {"selector": "button.secondary", "text": "Save copy", "role": "button", "confidence": 0.89},
        ],
        memory_candidates=[item.__dict__ for item in memory.ranked_anchors("example.com", label="Save", role="button")],
    )

    healed = heal_selector("button.save", candidates, desired_text="Save draft", desired_role="button")

    assert healed["ok"] is True
    assert healed["healed_selector"] in {"button.save", "button.primary"}

    ambiguous = heal_selector(
        "button.missing",
        [
            TargetCandidate(selector="button.a", text="Approve", role="button", confidence=0.8, visibility=1.0, stability=0.8),
            TargetCandidate(selector="button.b", text="Apply", role="button", confidence=0.8, visibility=1.0, stability=0.8),
        ],
        desired_role="button",
    )
    assert ambiguous["ok"] is False
    assert ambiguous["error_class"] == "target_ambiguous"


def test_workflow_plan_pauses_for_human_and_writes_status(tmp_path):
    plan = WorkflowPlan.from_dict(
        {
            "workflow_id": "wf_human",
            "goal": "resume after login",
            "nodes": [
                {"node_id": "login", "kind": "pause_for_human", "intent": "Complete sign in."},
                {"node_id": "verify", "kind": "verify", "depends_on": ["login"], "success_criteria": {"kind": "text_contains", "value": "done"}},
            ],
        }
    )

    result = run_workflow_plan(
        plan,
        executor=lambda node, context: {"ok": True},
        artifact_root=tmp_path,
    )

    assert result["status"] == "waiting_human"
    assert (tmp_path / "workflow_plan.json").exists()
    assert (tmp_path / "workflow_status.json").exists()
    assert (tmp_path / "workflow_timeline.jsonl").exists()


def test_workflow_run_resumes_after_human_checkpoint(tmp_path):
    plan = WorkflowPlan.from_dict(
        {
            "workflow_id": "wf_resume",
            "goal": "resume after approval",
            "nodes": [
                {"node_id": "approval", "kind": "pause_for_human", "intent": "Approve this step."},
                {"node_id": "finish", "kind": "verify", "depends_on": ["approval"], "success_criteria": {"kind": "text_contains", "value": "done"}},
            ],
        }
    )
    first = run_workflow_plan(plan, executor=lambda node, context: {"ok": True}, artifact_root=tmp_path / "first")
    resumed = WorkflowRun(
        workflow_id="wf_resume",
        goal="resume after approval",
        status="active",
        completed_nodes=["approval"],
        timeline=list(first["timeline"]),
    )
    second = run_workflow_plan(
        plan,
        executor=lambda node, context: {"ok": True, "artifacts": [{"artifact_id": "final", "kind": "report", "path": "report.txt"}]},
        artifact_root=tmp_path / "second",
        run_state=resumed,
    )

    assert first["status"] == "waiting_human"
    assert second["status"] == "completed"
    assert second["completed_nodes"] == ["approval", "finish"]
    assert second["artifacts"][0]["artifact_id"] == "final"


def test_run_web_agent_task_workflow_checkpoint_without_browser(tmp_path):
    plan = StepPlan(
        step_id="wf_step",
        session_id="wf_session",
        action=ActionKind.WEB_AGENT_TASK,
        web_task="Run approval workflow",
        workflow_id="wf_operator",
        workflow_definition={
            "workflow_id": "wf_operator",
            "goal": "Need operator login",
            "nodes": [
                {"node_id": "login", "kind": "pause_for_human", "intent": "Operator login required."},
            ],
        },
        persist_session=True,
    )

    result = run_web_agent_task(plan, artifact_root=tmp_path)

    assert result["ok"] is False
    assert result["executor_profile"] == "workflow"
    assert result["workflow_status"]["status"] == "waiting_human"
    assert (Path(result["artifact_dir"]) / "operator_checkpoint.json").exists()


def test_run_web_agent_task_workflow_replay_node(tmp_path):
    plan = StepPlan(
        step_id="wf_replay",
        session_id="wf_session",
        action=ActionKind.WEB_AGENT_TASK,
        workflow_id="wf_replay",
        workflow_definition={
            "workflow_id": "wf_replay",
            "goal": "Replay a safe step",
            "nodes": [
                {
                    "node_id": "replay",
                    "kind": "replay",
                    "metadata": {
                        "observed_state": {"visible_labels": ["Continue"]},
                        "replay_plan": {
                            "plan_id": "rp",
                            "goal": "safe replay",
                            "execution_surface": "vm_guest",
                            "steps": [
                                {"step_id": "s0", "action": "wait", "value": "1", "anchor": {"visible_label": "Continue"}}
                            ],
                        },
                    },
                }
            ],
        },
        persist_session=True,
    )

    result = run_web_agent_task(plan, artifact_root=tmp_path)

    assert result["ok"] is True
    assert result["workflow_status"]["status"] == "completed"
