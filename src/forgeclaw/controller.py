"""ForgeClaw canonical lifecycle controller.

This activates the MCP-facing ForgeClaw primitives as one auditable state
machine while reusing the existing contracts, policy, perception, planning,
and actuation modules.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from .act import act as execute_act
from .contracts import (
    ActRecord,
    ClawEvent,
    PerceiveResult,
    PerceptionAdapter,
    RecoverRecord,
    StateDiff,
    StepPlan,
    VerifyResult,
)
from .paths import ClawArtifactLayout
from .perceive import perceive as execute_perceive
from .plan import plan as build_plan
from .policy import ClawPolicy, PolicyChecker, PolicyViolation
from .state import ActionKind, ClawSession, ClawStep, SessionStatus, StepPhase, StepVerdict
from .stuck_detection import detect_stuck
from .surface import NATIVE, VM_GUEST, normalize_surface, resolve_surface_contract


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SESSION_ROOT = Path(
    str(Path(os.getenv("FORGECLAW_SESSION_ROOT") or (REPO_ROOT / "artifacts" / "forgeclaw_sessions")))
)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _safe_id(prefix: str = "fc") -> str:
    return f"{prefix}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"


def _json_read(path: Path) -> Dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _parse_action(value: Any) -> Optional[ActionKind]:
    if isinstance(value, ActionKind):
        return value
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return ActionKind(raw)
    except ValueError:
        lowered = raw.lower()
        for item in ActionKind:
            if item.name.lower() == lowered:
                return item
    raise ValueError(f"unknown ForgeClaw action: {raw}")


def _policy_from_payload(payload: Dict[str, Any]) -> ClawPolicy:
    preset = str(payload.get("policy_preset") or "default").strip().lower()
    if preset == "strict":
        return ClawPolicy.strict()
    if preset == "relaxed":
        return ClawPolicy.relaxed()
    return ClawPolicy.default()


class ForgeClawController:
    """Small persistent controller for the canonical ForgeClaw primitives."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root or DEFAULT_SESSION_ROOT)

    def session_start(self, payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
        payload = dict(payload or {})
        session_id = str(payload.get("session_id") or _safe_id("fc")).strip()
        workspace_root = str(payload.get("workspace_root") or REPO_ROOT).strip()
        surface_contract = resolve_surface_contract(
            payload.get("execution_surface"),
            allow_native=bool(payload.get("allow_native") or payload.get("allow_host_input")),
            operator_approved_native=bool(payload.get("operator_approved_native")),
        )
        execution_surface = surface_contract.surface
        if surface_contract.failure_class:
            return {
                "ok": False,
                "status": 409,
                "action": "forgeclaw_session_start",
                "implemented": True,
                "error": surface_contract.failure_class,
                "detail": surface_contract.failure_detail,
                "surface": surface_contract.to_dict(),
            }
        owner_window = str(payload.get("owner_window") or "").strip()
        if not owner_window and execution_surface == VM_GUEST:
            owner_window = "ForgeClaw VM guest"

        session = ClawSession(
            session_id=session_id,
            created_utc=_iso_now(),
            status=SessionStatus.ACTIVE,
            workspace_root=workspace_root,
            owner_window=owner_window or None,
            owner_pid=self._int_or_none(payload.get("owner_pid")),
            goal=str(payload.get("goal") or payload.get("objective") or "").strip(),
            constraints={
                "execution_surface": execution_surface,
                "policy_preset": str(payload.get("policy_preset") or "default"),
                "host_input": execution_surface == NATIVE,
                "guest_only": execution_surface == VM_GUEST,
                "surface": surface_contract.to_dict(),
            },
            approved_windows=self._list_str(payload.get("approved_windows")),
            approved_url_origins=self._list_str(payload.get("approved_url_origins")),
            terminal_command_allowlist=self._list_str(payload.get("terminal_command_allowlist")),
            terminal_window=str(payload.get("terminal_window") or "").strip() or None,
        )
        layout = self._layout(session_id)
        layout.ensure()
        session.artifact_dir = str(layout.forgeclaw_dir)
        session.log("session_start", "ForgeClaw session created", execution_surface=execution_surface)
        session.save(layout.session_path)
        ClawEvent(kind="session_start", session_id=session_id, detail=session.goal).append_to(layout.timeline_path)
        return self._ok("forgeclaw_session_start", session, artifact_dir=str(layout.forgeclaw_dir))

    def perceive(self, payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
        payload = dict(payload or {})
        session, layout = self._require_session(payload)
        step = self._ensure_step(session, payload)
        step.phase = StepPhase.PERCEIVE
        session.current_step = step.index
        execution_surface = self._execution_surface(session, payload)

        if isinstance(payload.get("observed_state"), dict) or str(execution_surface) == "contract_only":
            observed = {
                str(k): str(v)
                for k, v in (payload.get("observed_state") or {"execution_surface": execution_surface}).items()
            }
            result = PerceiveResult(
                step_id=step.step_id,
                session_id=session.session_id,
                active_window_title=session.owner_window or "",
                ocr_text=str(payload.get("ocr_text") or ""),
                state_keys=observed,
                adapter_used=PerceptionAdapter.NONE,
                confidence=0.0,
            )
        else:
            result = execute_perceive(
                step,
                goal=str(payload.get("goal") or step.goal or session.goal or ""),
                save_dir=str(layout.screenshots_dir),
                execution_surface=execution_surface,
            )

        result.save(layout.step_perceive(step.index))
        step.evidence.perceive_path = str(layout.step_perceive(step.index))
        step.evidence.screenshot_before = result.screenshot_path
        session.log("step_perceive", "Captured normalized screen state", step_id=step.step_id)
        session.save(layout.session_path)
        ClawEvent(
            kind="step_perceive",
            session_id=session.session_id,
            step_id=step.step_id,
            data={"adapter_used": result.adapter_used.value, "confidence": result.confidence},
        ).append_to(layout.timeline_path)
        return self._ok("forgeclaw_perceive", session, step=step, result=result.to_dict())

    def step_plan(self, payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
        payload = dict(payload or {})
        session, layout = self._require_session(payload)
        step = self._ensure_step(session, payload)
        step.phase = StepPhase.PLAN

        action = _parse_action(payload.get("action"))
        if action:
            plan = StepPlan(
                step_id=step.step_id,
                session_id=session.session_id,
                action=action,
                target_key=str(payload.get("target_key") or "").strip() or None,
                target_coords=payload.get("target_coords") if isinstance(payload.get("target_coords"), dict) else None,
                value=str(payload.get("value") or "").strip() or None,
                expected_state={str(k): str(v) for k, v in (payload.get("expected_state") or {}).items()},
                verify_predicate=str(payload.get("verify_predicate") or "").strip() or None,
                rationale=str(payload.get("rationale") or "explicit caller plan").strip(),
                url=str(payload.get("url") or "").strip() or None,
                command=str(payload.get("command") or "").strip() or None,
                paste_content=str(payload.get("paste_content") or "") if payload.get("paste_content") is not None else None,
                target_window=str(payload.get("target_window") or "").strip() or None,
                menu_path=self._list_str(payload.get("menu_path")) or None,
                scan_region=payload.get("scan_region") if isinstance(payload.get("scan_region"), dict) else None,
                mcp_tool=str(payload.get("mcp_tool") or "").strip() or None,
                mcp_payload=payload.get("mcp_payload") if isinstance(payload.get("mcp_payload"), dict) else None,
                web_task=str(payload.get("web_task") or "").strip() or None,
                success_criteria=str(payload.get("success_criteria") or "").strip() or None,
                structured_success_criteria=payload.get("structured_success_criteria") if isinstance(payload.get("structured_success_criteria"), dict) else None,
                allowed_hosts=self._list_str(payload.get("allowed_hosts")) or None,
                requires_login=bool(payload.get("requires_login")),
                artifact_policy=payload.get("artifact_policy") if isinstance(payload.get("artifact_policy"), dict) else None,
                browser_session_id=str(payload.get("browser_session_id") or "").strip() or None,
                resume_session=bool(payload.get("resume_session")),
                persist_session=bool(payload.get("persist_session")),
                workflow_id=str(payload.get("workflow_id") or "").strip() or None,
                workflow_definition=payload.get("workflow_definition") if isinstance(payload.get("workflow_definition"), dict) else None,
                checkpoint_policy=payload.get("checkpoint_policy") if isinstance(payload.get("checkpoint_policy"), dict) else None,
                artifact_inputs=payload.get("artifact_inputs") if isinstance(payload.get("artifact_inputs"), list) else None,
            )
        else:
            perceive_path = layout.step_perceive(step.index)
            if perceive_path.exists():
                perceived = PerceiveResult.from_dict(_json_read(perceive_path))
                plan = build_plan(step, perceived, str(payload.get("goal") or step.goal or session.goal or ""), _policy_from_payload(payload))
            else:
                plan = StepPlan(
                    step_id=step.step_id,
                    session_id=session.session_id,
                    action=ActionKind.WAIT,
                    value="1000",
                    rationale="No perception artifact available; safe wait plan.",
                )

        plan.save(layout.step_plan(step.index))
        step.proposed_action = plan.action
        step.proposed_target = plan.target_key
        step.proposed_value = plan.value
        step.expected_state = dict(plan.expected_state)
        step.verify_predicate = plan.verify_predicate
        session.log("step_plan", plan.rationale or "Planned one bounded action", step_id=step.step_id)
        session.save(layout.session_path)
        ClawEvent(
            kind="step_plan",
            session_id=session.session_id,
            step_id=step.step_id,
            data={"action": plan.action.value if plan.action else None, "target_key": plan.target_key},
        ).append_to(layout.timeline_path)
        return self._ok("forgeclaw_step_plan", session, step=step, result=plan.to_dict())

    def step_act(self, payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
        payload = dict(payload or {})
        session, layout = self._require_session(payload)
        step = self._ensure_step(session, payload)
        plan = self._load_or_build_plan(payload, session, step, layout)
        checker = PolicyChecker(_policy_from_payload({**session.constraints, **payload}))
        try:
            if session.lock_holder is None:
                checker.assert_lock_free(session)
                session.acquire_lock(step.step_id)
            checker.assert_may_act(
                session,
                step.step_id,
                plan.action or ActionKind.WAIT,
                StepPhase.ACT,
                wait_duration_ms=self._wait_ms(plan),
                target_window=plan.target_window,
                url=plan.url,
                command=plan.command,
                menu_path=plan.menu_path,
                paste_content=plan.paste_content,
                web_task=plan.web_task,
            )
        except PolicyViolation as exc:
            rec = ActRecord(
                step_id=step.step_id,
                session_id=session.session_id,
                action=plan.action,
                target_key=plan.target_key,
                target_coords=plan.target_coords,
                value=plan.value,
                success=False,
                error=exc.detail,
                error_class=exc.reason,
            )
            return self._record_act_failure(session, layout, step, rec, exc.reason)

        step.phase = StepPhase.ACT
        session.save(layout.session_path)
        execution_surface = self._execution_surface(session, payload)
        if execution_surface == "contract_only":
            rec = self._contract_only_act(plan)
        else:
            rec = execute_act(plan, execution_surface=execution_surface)
        rec.save(layout.step_act(step.index))
        step.evidence.act_path = str(layout.step_act(step.index))
        if rec.screenshot_before:
            step.evidence.screenshot_before = rec.screenshot_before
        if rec.screenshot_after:
            step.evidence.screenshot_after = rec.screenshot_after
        session.release_lock()
        session.log("step_act", "Executed one bounded action", step_id=step.step_id, success=rec.success)
        session.save(layout.session_path)
        ClawEvent(
            kind="step_act",
            session_id=session.session_id,
            step_id=step.step_id,
            data={"success": rec.success, "error_class": rec.error_class, "duration_ms": rec.duration_ms},
        ).append_to(layout.timeline_path)
        return self._ok("forgeclaw_step_act", session, step=step, result=rec.to_dict())

    def step_verify(self, payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
        payload = dict(payload or {})
        session, layout = self._require_session(payload)
        step = self._ensure_step(session, payload)
        plan = self._load_plan(layout, step)
        act_record = self._load_act(layout, step)

        observed = {
            str(k): str(v)
            for k, v in (payload.get("observed_state") or {}).items()
        }
        if not observed:
            perceive_path = layout.step_perceive(step.index)
            if perceive_path.exists():
                observed = dict(PerceiveResult.from_dict(_json_read(perceive_path)).state_keys)
        expected = {
            str(k): str(v)
            for k, v in (payload.get("expected_state") or (plan.expected_state if plan else step.expected_state) or {}).items()
        }
        predicate = str(payload.get("verify_predicate") or (plan.verify_predicate if plan else step.verify_predicate) or "").strip()
        predicate_met = self._predicate_met(predicate, observed, expected, payload, act_record)
        verdict = StepVerdict.PASS if predicate_met else StepVerdict.FAIL
        vr = VerifyResult(
            step_id=step.step_id,
            session_id=session.session_id,
            verdict=verdict,
            observed_state=observed,
            expected_state=expected,
            predicate_used=predicate or "expected_state_or_act_success",
            predicate_met=predicate_met,
            state_diff=StateDiff.compute(expected, observed).to_dict() if expected or observed else {},
            notes=str(payload.get("notes") or ""),
        )
        vr.save(layout.step_verify(step.index))
        step.evidence.verify_path = str(layout.step_verify(step.index))
        step.finish(verdict)
        session.log(
            "step_verify_pass" if predicate_met else "step_verify_fail",
            "Verified expected state" if predicate_met else "Expected state was not proven",
            step_id=step.step_id,
        )
        session.save(layout.session_path)
        ClawEvent(
            kind="step_verify_pass" if predicate_met else "step_verify_fail",
            session_id=session.session_id,
            step_id=step.step_id,
            data={"predicate_used": vr.predicate_used, "predicate_met": predicate_met},
        ).append_to(layout.timeline_path)
        return self._ok("forgeclaw_step_verify", session, step=step, result=vr.to_dict())

    def step_recover(self, payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
        payload = dict(payload or {})
        session, layout = self._require_session(payload)
        step = self._ensure_step(session, payload)
        action = _parse_action(payload.get("action") or "refocus") or ActionKind.REFOCUS
        checker = PolicyChecker(_policy_from_payload({**session.constraints, **payload}))
        try:
            if session.lock_holder is None:
                checker.assert_lock_free(session)
                session.acquire_lock(step.step_id)
            checker.assert_may_act(session, step.step_id, action, StepPhase.RECOVER)
            success = True
            error = None
        except PolicyViolation as exc:
            success = False
            error = f"{exc.reason}: {exc.detail}".strip()

        step.phase = StepPhase.RECOVER
        step.retry_count += 1
        session.total_retries += 1
        rec = RecoverRecord(
            step_id=step.step_id,
            session_id=session.session_id,
            action=action,
            reason=str(payload.get("reason") or step.last_error or "bounded recovery requested"),
            success=success,
            error=error,
            retry_number=step.retry_count,
        )
        rec.save(layout.step_recover(step.index, step.retry_count))
        step.evidence.recover_path = str(layout.step_recover(step.index, step.retry_count))
        session.release_lock()
        session.log("step_recover", rec.reason, step_id=step.step_id, success=success)
        session.save(layout.session_path)
        ClawEvent(
            kind="step_recover",
            session_id=session.session_id,
            step_id=step.step_id,
            data={"success": success, "action": action.value, "retry_number": step.retry_count},
        ).append_to(layout.timeline_path)
        return self._ok("forgeclaw_step_recover", session, step=step, result=rec.to_dict())

    def status(self, payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
        payload = dict(payload or {})
        session_id = str(payload.get("session_id") or "").strip()
        if not session_id:
            latest = self._latest_session_path()
            if not latest:
                return {
                    "ok": True,
                    "status": 200,
                    "action": "forgeclaw_status",
                    "implemented": True,
                    "sessions": [],
                    "detail": "No ForgeClaw sessions found.",
                }
            session_id = latest.parent.name
        session, layout = self._load_session(session_id)
        stuck = detect_stuck(session)
        return self._ok(
            "forgeclaw_status",
            session,
            stuck=stuck,
            artifacts=layout.evidence_paths(max(int(session.current_step or 0), 0)),
            existing_artifacts=[str(path) for path in layout.list_existing_artifacts()],
        )

    def abort(self, payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
        payload = dict(payload or {})
        session, layout = self._require_session(payload)
        session.status = SessionStatus.ABORTED
        session.hard_stop_reason = str(payload.get("reason") or "operator_abort")
        session.release_lock()
        session.log("session_abort", session.hard_stop_reason)
        session.save(layout.session_path)
        ClawEvent(kind="session_abort", session_id=session.session_id, detail=session.hard_stop_reason).append_to(layout.timeline_path)
        return self._ok("forgeclaw_abort", session, forensic_archive_name=layout.forensic_archive_name(session.session_id))

    def dispatch(self, name: str, payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
        methods = {
            "forgeclaw_session_start": self.session_start,
            "forgeclaw_perceive": self.perceive,
            "forgeclaw_step_plan": self.step_plan,
            "forgeclaw_step_act": self.step_act,
            "forgeclaw_step_verify": self.step_verify,
            "forgeclaw_step_recover": self.step_recover,
            "forgeclaw_status": self.status,
            "forgeclaw_abort": self.abort,
        }
        method = methods.get(name)
        if not method:
            return {"ok": False, "status": 404, "error": "unknown_forgeclaw_primitive", "tool": name}
        try:
            result = method(payload or {})
            result.setdefault("mcp_tool", name)
            return result
        except FileNotFoundError as exc:
            return {"ok": False, "status": 404, "error": "forgeclaw_session_not_found", "detail": str(exc), "mcp_tool": name}
        except ValueError as exc:
            return {"ok": False, "status": 400, "error": "forgeclaw_bad_request", "detail": str(exc), "mcp_tool": name}

    def _layout(self, session_id: str) -> ClawArtifactLayout:
        return ClawArtifactLayout.for_standalone(self.root, session_id)

    def _load_session(self, session_id: str) -> tuple[ClawSession, ClawArtifactLayout]:
        layout = self._layout(session_id)
        if not layout.session_path.exists():
            raise FileNotFoundError(f"No ForgeClaw session at {layout.session_path}")
        return ClawSession.load(layout.session_path), layout

    def _require_session(self, payload: Dict[str, Any]) -> tuple[ClawSession, ClawArtifactLayout]:
        session_id = str(payload.get("session_id") or "").strip()
        if not session_id:
            latest = self._latest_session_path()
            if latest:
                session_id = latest.parent.name
            else:
                started = self.session_start(payload)
                session_id = str(started["session_id"])
        return self._load_session(session_id)

    def _latest_session_path(self) -> Optional[Path]:
        if not self.root.exists():
            return None
        sessions = sorted(self.root.glob("*/session.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        return sessions[0] if sessions else None

    def _ensure_step(self, session: ClawSession, payload: Dict[str, Any]) -> ClawStep:
        if payload.get("step_id"):
            step_id = str(payload.get("step_id"))
            for item in session.steps:
                if item.step_id == step_id:
                    return item
            index = len(session.steps)
        elif payload.get("step_index") is not None:
            index = int(payload.get("step_index") or 0)
            for item in session.steps:
                if item.index == index:
                    return item
            step_id = f"step_{index:03d}"
        elif session.steps and not bool(payload.get("new_step")):
            return session.steps[-1]
        else:
            index = len(session.steps)
            step_id = f"step_{index:03d}"
        step = ClawStep(
            step_id=step_id,
            session_id=session.session_id,
            index=index,
            goal=str(payload.get("goal") or session.goal or ""),
        )
        step.start()
        session.steps.append(step)
        session.current_step = index
        return step

    def _load_plan(self, layout: ClawArtifactLayout, step: ClawStep) -> Optional[StepPlan]:
        path = layout.step_plan(step.index)
        return StepPlan.from_dict(_json_read(path)) if path.exists() else None

    def _load_act(self, layout: ClawArtifactLayout, step: ClawStep) -> Optional[ActRecord]:
        path = layout.step_act(step.index)
        return ActRecord.from_dict(_json_read(path)) if path.exists() else None

    def _load_or_build_plan(
        self,
        payload: Dict[str, Any],
        session: ClawSession,
        step: ClawStep,
        layout: ClawArtifactLayout,
    ) -> StepPlan:
        if payload.get("action"):
            result = self.step_plan({**payload, "session_id": session.session_id, "step_id": step.step_id})
            return StepPlan.from_dict(result["result"])
        plan = self._load_plan(layout, step)
        if not plan:
            result = self.step_plan({"session_id": session.session_id, "step_id": step.step_id, "action": "wait", "value": "1000"})
            plan = StepPlan.from_dict(result["result"])
        return plan

    def _record_act_failure(
        self,
        session: ClawSession,
        layout: ClawArtifactLayout,
        step: ClawStep,
        rec: ActRecord,
        reason: str,
    ) -> Dict[str, Any]:
        rec.save(layout.step_act(step.index))
        step.evidence.act_path = str(layout.step_act(step.index))
        step.last_error = reason
        step.finish(StepVerdict.FAIL)
        session.release_lock()
        session.log("policy_violation", reason, step_id=step.step_id)
        session.save(layout.session_path)
        ClawEvent(kind="policy_violation", session_id=session.session_id, step_id=step.step_id, detail=reason).append_to(layout.timeline_path)
        return self._ok("forgeclaw_step_act", session, step=step, result=rec.to_dict(), ok=False, status=409)

    @staticmethod
    def _contract_only_act(plan: StepPlan) -> ActRecord:
        t0 = time.time()
        success = plan.action in {ActionKind.WAIT, ActionKind.MCP_TOOL}
        rec = ActRecord(
            step_id=plan.step_id,
            session_id=plan.session_id,
            action=plan.action,
            target_key=plan.target_key,
            target_coords=plan.target_coords,
            value=plan.value,
            success=success,
            error=None if success else "contract_only_does_not_mutate_ui",
            error_class="" if success else "contract_only_no_actuation",
            duration_ms=int((time.time() - t0) * 1000),
            raw_result={"contract_only": True},
        )
        rec.action_proof = {
            "schema_version": 1,
            "action": plan.action.value if plan.action else None,
            "surface": {"surface": "contract_only", "risk_level": "none"},
            "target": {
                "target_key": plan.target_key,
                "target_coords": plan.target_coords,
                "url": plan.url,
                "web_task_present": bool(plan.web_task),
            },
            "success": bool(rec.success),
            "failure_class": rec.error_class or "",
            "before_after_match_state": "unproven",
        }
        rec.raw_result["action_proof"] = rec.action_proof
        return rec

    @staticmethod
    def _execution_surface(session: ClawSession, payload: Dict[str, Any]) -> str:
        return normalize_surface(payload.get("execution_surface") or session.constraints.get("execution_surface") or "vm_guest")

    @staticmethod
    def _predicate_met(
        predicate: str,
        observed: Dict[str, str],
        expected: Dict[str, str],
        payload: Dict[str, Any],
        act_record: Optional[ActRecord],
    ) -> bool:
        if predicate.startswith("key_equals:"):
            _, _, rest = predicate.partition(":")
            key, _, expected_value = rest.partition(":")
            return str(observed.get(key) or "") == expected_value
        if predicate.startswith("text_present:"):
            _, _, text = predicate.partition(":")
            haystack = " ".join([str(payload.get("ocr_text") or ""), " ".join(observed.values())]).lower()
            return text.lower() in haystack
        if predicate == "act_success":
            return bool(act_record and act_record.success)
        if expected:
            return all(str(observed.get(key) or "") == str(value) for key, value in expected.items())
        if act_record is not None:
            return bool(act_record.success)
        return bool(payload.get("predicate_met"))

    @staticmethod
    def _wait_ms(plan: StepPlan) -> Optional[int]:
        if plan.action != ActionKind.WAIT:
            return None
        try:
            return int(str(plan.value or "1000"))
        except ValueError:
            return None

    @staticmethod
    def _int_or_none(value: Any) -> Optional[int]:
        try:
            return int(value) if value is not None and str(value).strip() else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _list_str(value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return [value] if value.strip() else []
        if isinstance(value, (list, tuple, set)):
            return [str(item).strip() for item in value if str(item).strip()]
        return []

    @staticmethod
    def _ok(action: str, session: ClawSession, **extra: Any) -> Dict[str, Any]:
        ok = bool(extra.pop("ok", True))
        status = int(extra.pop("status", 200 if ok else 500))
        payload: Dict[str, Any] = {
            "ok": ok,
            "status": status,
            "action": action,
            "implemented": True,
            "session_id": session.session_id,
            "session_status": session.status.value,
            "current_step": session.current_step,
            "session": session.to_dict(),
        }
        if "step" in extra and extra["step"] is not None:
            payload["step"] = extra.pop("step").to_dict()
        payload.update(extra)
        return payload


_CONTROLLER: ForgeClawController | None = None


def get_controller() -> ForgeClawController:
    global _CONTROLLER
    if _CONTROLLER is None:
        _CONTROLLER = ForgeClawController()
    return _CONTROLLER
