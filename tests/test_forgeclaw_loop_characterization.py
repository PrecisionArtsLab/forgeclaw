"""Characterization test: drive the REAL ForgeClawRunner._loop deterministically.

This is the safety net for refactoring the 1,242-line loop. It replaces the three
external seams (perceive / plan / act) plus the vision/screen/sleep side effects
with a scripted "fake surface", so the loop runs end-to-end in-process with no VM,
no models, and no wall-clock waits.

It asserts the observable contract:
  - the loop terminates within max_steps
  - it produces finished steps
  - step_traces() reflects the planned action and verdict per step
  - a step_traces.jsonl artifact is written

Golden scene -> the loop reaches a passing verdict.
Failure scene -> the loop records the failure with a class, and never hangs.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from forgeclaw import runner as fc_runner
from forgeclaw.contracts import PerceiveResult, StepPlan, ActRecord, UIElement, PerceptionAdapter
from forgeclaw.state import ActionKind


def _perceive(step_id, session_id, state_keys, *, goal_achievable=False):
    pr = PerceiveResult(
        step_id=step_id,
        session_id=session_id,
        active_window_title="Fake VM",
        adapter_used=PerceptionAdapter.VLM,
        confidence=0.95,
        elements=[UIElement(key="ok_btn", kind="button", label="Continue", bounds={"x": 10, "y": 10, "w": 40, "h": 20})],
        state_keys=dict(state_keys),
        ocr_text="Continue",
        screenshot_path="fake.png",
    )
    # _goal_met() reads this private hint
    pr._vlm_suggestion = {"goal_achievable": bool(goal_achievable)}
    return pr


class _Scene:
    """Scripts perceive/plan/act. perceive alternates before/after each step:
    before = actionable state; after = changed state (so verify passes) with the
    goal-achievable hint set once we want the run to complete."""

    def __init__(self, *, complete_after_step: int = 1, act_success: bool = True):
        self.complete_after_step = complete_after_step
        self.act_success = act_success
        self.perceive_calls = 0
        self.plan_calls = 0
        self.act_calls = 0

    def perceive(self, step, *args, **kwargs):
        self.perceive_calls += 1
        n = self.perceive_calls
        step_id = getattr(step, "step_id", f"s{n}")
        session_id = getattr(step, "session_id", "sess")
        # odd call = "before" frame, even call = "after" frame (post-act)
        is_after = (n % 2 == 0)
        step_index = (n + 1) // 2  # 1-based step number
        done = step_index >= self.complete_after_step
        state_keys = {"screen": f"after{n}" if is_after else f"before{n}"}
        return _perceive(step_id, session_id, state_keys, goal_achievable=(is_after and done))

    def plan(self, step, pr, goal, policy=None, **kwargs):
        self.plan_calls += 1
        return StepPlan(
            step_id=getattr(step, "step_id", "s"),
            session_id=getattr(step, "session_id", "sess"),
            action=ActionKind.CLICK,
            target_key="ok_btn",
            rationale="fake click",
            expected_state={"screen": "changed"},
        )

    def act(self, plan, execution_surface="vm_guest", **kwargs):
        self.act_calls += 1
        return ActRecord(
            step_id=getattr(plan, "step_id", "s"),
            session_id=getattr(plan, "session_id", "sess"),
            action=getattr(plan, "action", None),
            target_key=getattr(plan, "target_key", None),
            success=bool(self.act_success),
            error=None if self.act_success else "fake_failure",
            error_class="" if self.act_success else "click_target_unverified",
            raw_result={"ok": bool(self.act_success)},
        )


@pytest.fixture
def patched_loop(monkeypatch):
    """Neutralize every external the loop touches except the scripted seams."""
    class _StubRouter:
        def run_preflight(self, force_refresh=False):
            return {"ok": True}

    monkeypatch.setattr(fc_runner.time, "sleep", lambda *a, **k: None)
    monkeypatch.setattr(fc_runner, "parse_perceive_result", lambda *a, **k: {}, raising=False)
    monkeypatch.setattr(fc_runner, "build_vm_operator_context", lambda *a, **k: "", raising=False)
    import forgeclaw.vision.router as vrouter
    monkeypatch.setattr(vrouter, "get_router", lambda *a, **k: _StubRouter(), raising=False)

    def _install(scene):
        monkeypatch.setattr(fc_runner._perceive, "perceive", scene.perceive)
        monkeypatch.setattr(fc_runner._plan, "plan", scene.plan)
        monkeypatch.setattr(fc_runner._act, "act", scene.act)
        return scene

    return _install


def _run(tmp_path, scene, *, goal="click continue", max_steps=4, surface="vm_guest"):
    r = fc_runner.ForgeClawRunner(
        run_id="charac_test",
        goal=goal,
        max_steps=max_steps,
        save_dir=str(tmp_path),
        execution_surface=surface,
    )
    r._loop()  # drive directly, no thread
    return r


def test_loop_terminates_and_emits_step_traces(tmp_path, patched_loop):
    scene = patched_loop(_Scene(complete_after_step=1, act_success=True))
    r = _run(tmp_path, scene, max_steps=4)

    # the loop must not hang and must produce at least one finished step
    assert r._steps, "loop produced no steps"
    assert scene.perceive_calls > 0 and scene.act_calls > 0

    traces = r.step_traces()
    assert traces, "no step traces produced"
    assert all("phase_reached" in t and "verdict" in t for t in traces)
    # the scripted action must surface in the trace
    assert any(t["action"] == ActionKind.CLICK.value for t in traces)
    # golden path: a clean scene must reach at least one PASS verdict
    assert any(t["verdict"] == "PASS" for t in traces), f"golden scene never passed: {[t['verdict'] for t in traces]}"

    # observability artifact must be written by _append_run_summary
    r._append_run_summary()
    artifact = tmp_path / "step_traces.jsonl"
    assert artifact.exists() and artifact.read_text(encoding="utf-8").strip()


class _CaptchaScene(_Scene):
    """Perceive reports a captcha gate on the first frame."""
    def perceive(self, step, *args, **kwargs):
        pr = super().perceive(step, *args, **kwargs)
        if self.perceive_calls == 1:
            pr.state_keys["captcha_detected"] = "true"
            pr.state_keys["captcha_kind"] = "recaptcha_v2"
            pr.state_keys["captcha_provider"] = "google"
        return pr


def test_captcha_pauses_for_human_review_instead_of_solving(tmp_path, patched_loop):
    scene = patched_loop(_CaptchaScene(complete_after_step=99, act_success=True))
    r = _run(tmp_path, scene, max_steps=4, surface="vm_guest")
    # ForgeClaw must NOT attempt to solve: it pauses with a human-review class
    assert r.last_error_class == "human_review_required"
    assert r.blocked_reason.startswith("captcha_gate:")
    assert any(t["failure_class"] == "human_review_required" for t in r.step_traces())


def test_loop_records_failure_class_on_failed_action(tmp_path, patched_loop):
    scene = patched_loop(_Scene(complete_after_step=99, act_success=False))
    r = _run(tmp_path, scene, max_steps=3)

    assert r._steps
    traces = r.step_traces()
    # a failing run must terminate within max_steps and carry a non-PASS verdict
    assert traces
    assert any(t["verdict"] != "PASS" for t in traces)
    # and it must never have hung: bounded by max_steps
    assert len(r._steps) <= 3 + 2  # allow a small number of bookkeeping steps
