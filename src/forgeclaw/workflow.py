"""Governed multi-step browser workflow execution."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


_HUMAN_BOUNDARY_ERRORS = {
    "login_required",
    "approval_required",
    "choice_required",
    "captcha_detected",
    "payment_boundary",
    "human_review_required",
}


@dataclass
class WorkflowArtifact:
    artifact_id: str
    kind: str
    path: str = ""
    produced_by: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class WorkflowCheckpoint:
    checkpoint_id: str
    node_id: str
    kind: str
    reason: str
    detail: str = ""
    resume_token: str = ""
    created_utc: str = field(default_factory=_utc_now)


@dataclass
class WorkflowNode:
    node_id: str
    kind: str
    intent: str = ""
    depends_on: list[str] = field(default_factory=list)
    task: str = ""
    url: str = ""
    success_criteria: dict[str, Any] = field(default_factory=dict)
    requires_human: bool = False
    artifact_inputs: list[str] = field(default_factory=list)
    artifact_outputs: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class WorkflowPlan:
    workflow_id: str
    goal: str
    nodes: list[WorkflowNode] = field(default_factory=list)
    browser_session_id: str = ""
    schema_version: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "goal": self.goal,
            "browser_session_id": self.browser_session_id,
            "schema_version": self.schema_version,
            "nodes": [asdict(item) for item in self.nodes],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "WorkflowPlan":
        rows = [WorkflowNode(**dict(item or {})) for item in payload.get("nodes") or []]
        return cls(
            workflow_id=str(payload.get("workflow_id") or payload.get("plan_id") or "workflow"),
            goal=str(payload.get("goal") or ""),
            browser_session_id=str(payload.get("browser_session_id") or ""),
            schema_version=int(payload.get("schema_version") or 1),
            nodes=rows,
        )


@dataclass
class WorkflowRun:
    workflow_id: str
    goal: str
    status: str = "pending"
    current_node_id: str = ""
    completed_nodes: list[str] = field(default_factory=list)
    blocked_nodes: list[str] = field(default_factory=list)
    artifacts: list[WorkflowArtifact] = field(default_factory=list)
    checkpoints: list[WorkflowCheckpoint] = field(default_factory=list)
    blockers: list[dict[str, Any]] = field(default_factory=list)
    timeline: list[dict[str, Any]] = field(default_factory=list)
    created_utc: str = field(default_factory=_utc_now)
    updated_utc: str = field(default_factory=_utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "goal": self.goal,
            "status": self.status,
            "current_node_id": self.current_node_id,
            "completed_nodes": list(self.completed_nodes),
            "blocked_nodes": list(self.blocked_nodes),
            "artifacts": [asdict(item) for item in self.artifacts],
            "checkpoints": [asdict(item) for item in self.checkpoints],
            "blockers": list(self.blockers),
            "timeline": list(self.timeline),
            "created_utc": self.created_utc,
            "updated_utc": self.updated_utc,
        }


def _topological_nodes(nodes: list[WorkflowNode]) -> list[WorkflowNode]:
    by_id = {node.node_id: node for node in nodes}
    pending = {node.node_id for node in nodes}
    order: list[WorkflowNode] = []
    while pending:
        ready = sorted(
            node_id for node_id in pending
            if all(dep in {item.node_id for item in order} for dep in (by_id[node_id].depends_on or []))
        )
        if not ready:
            raise ValueError("workflow_cycle_detected")
        for node_id in ready:
            order.append(by_id[node_id])
            pending.remove(node_id)
    return order


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _register_artifacts(run: WorkflowRun, node_id: str, rows: list[dict[str, Any]] | None) -> None:
    for index, item in enumerate(rows or []):
        if not isinstance(item, dict):
            continue
        run.artifacts.append(
            WorkflowArtifact(
                artifact_id=str(item.get("artifact_id") or f"{node_id}_{index}"),
                kind=str(item.get("kind") or "artifact"),
                path=str(item.get("path") or ""),
                produced_by=node_id,
                metadata=dict(item.get("metadata") or {}),
            )
        )


def run_workflow_plan(
    plan: WorkflowPlan | dict[str, Any],
    *,
    executor: Callable[[WorkflowNode, dict[str, Any]], dict[str, Any]],
    artifact_root: str | Path | None = None,
    run_state: WorkflowRun | None = None,
) -> dict[str, Any]:
    workflow = WorkflowPlan.from_dict(plan) if isinstance(plan, dict) else plan
    run = run_state or WorkflowRun(workflow_id=workflow.workflow_id, goal=workflow.goal)
    run.status = "active"
    by_id = {node.node_id: node for node in workflow.nodes}
    completed = set(run.completed_nodes)
    root = Path(artifact_root) if artifact_root else None
    if root:
        root.mkdir(parents=True, exist_ok=True)
        _write_json(root / "workflow_plan.json", workflow.to_dict())
    for node in _topological_nodes(workflow.nodes):
        if node.node_id in completed:
            continue
        if any(dep not in completed for dep in node.depends_on or []):
            continue
        run.current_node_id = node.node_id
        run.timeline.append({"ts": _utc_now(), "event": "node_start", "node_id": node.node_id, "kind": node.kind})
        context = {
            "workflow_id": workflow.workflow_id,
            "browser_session_id": workflow.browser_session_id,
            "completed_nodes": list(run.completed_nodes),
            "artifacts": [asdict(item) for item in run.artifacts],
            "checkpoints": [asdict(item) for item in run.checkpoints],
        }
        if node.requires_human or node.kind == "pause_for_human":
            checkpoint = WorkflowCheckpoint(
                checkpoint_id=f"ckpt_{workflow.workflow_id}_{node.node_id}",
                node_id=node.node_id,
                kind=str(node.metadata.get("checkpoint_kind") or "human_review_required"),
                reason=str(node.metadata.get("reason") or "operator_action_required"),
                detail=str(node.intent or node.task or "Operator action required."),
                resume_token=f"{workflow.workflow_id}:{node.node_id}",
            )
            run.checkpoints.append(checkpoint)
            run.status = "waiting_human"
            run.blocked_nodes.append(node.node_id)
            run.timeline.append({"ts": _utc_now(), "event": "checkpoint", "node_id": node.node_id, "kind": checkpoint.kind})
            break

        result = executor(node, context)
        _register_artifacts(run, node.node_id, result.get("artifacts") if isinstance(result, dict) else None)
        if not bool(result.get("ok")):
            error_class = str(result.get("error_class") or "workflow_blocked")
            blocker = {
                "node_id": node.node_id,
                "error_class": error_class,
                "detail": str(result.get("error") or result.get("detail") or ""),
            }
            run.blockers.append(blocker)
            run.blocked_nodes.append(node.node_id)
            if error_class in _HUMAN_BOUNDARY_ERRORS:
                checkpoint = WorkflowCheckpoint(
                    checkpoint_id=f"ckpt_{workflow.workflow_id}_{node.node_id}",
                    node_id=node.node_id,
                    kind=error_class,
                    reason=error_class,
                    detail=str(result.get("error") or result.get("detail") or ""),
                    resume_token=f"{workflow.workflow_id}:{node.node_id}",
                )
                run.checkpoints.append(checkpoint)
                run.status = "waiting_human"
            else:
                run.status = "blocked"
            run.timeline.append({"ts": _utc_now(), "event": "node_failed", "node_id": node.node_id, "error_class": error_class})
            break
        run.completed_nodes.append(node.node_id)
        completed.add(node.node_id)
        run.timeline.append({"ts": _utc_now(), "event": "node_completed", "node_id": node.node_id})
    else:
        run.status = "completed"
        run.current_node_id = ""

    run.updated_utc = _utc_now()
    payload = run.to_dict()
    if root:
        _write_json(root / "workflow_status.json", payload)
        timeline_path = root / "workflow_timeline.jsonl"
        timeline_path.write_text(
            "".join(json.dumps(row, sort_keys=True) + "\n" for row in run.timeline),
            encoding="utf-8",
        )
    return payload


def plain_english_workflow_summary(run: WorkflowRun | dict[str, Any]) -> str:
    payload = run.to_dict() if isinstance(run, WorkflowRun) else dict(run or {})
    status = str(payload.get("status") or "unknown")
    completed = len(payload.get("completed_nodes") or [])
    blocked = payload.get("blocked_nodes") or []
    if status == "completed":
        return f"Workflow completed after {completed} nodes."
    if status == "waiting_human":
        node_id = str((blocked or [""])[-1] or "")
        return f"Workflow paused for operator action at node {node_id or 'unknown'}."
    if status == "blocked":
        node_id = str((blocked or [""])[-1] or "")
        return f"Workflow blocked at node {node_id or 'unknown'}."
    return f"Workflow status is {status} with {completed} completed nodes."
