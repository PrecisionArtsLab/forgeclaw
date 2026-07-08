"""Bounded record/replay helpers for ForgeClaw.

Replay plans are not raw macros. Each step is re-validated against stable
anchors before it is executed through the normal ForgeClaw act path.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from .act import act
from .contracts import ActRecord, StepPlan
from .state import ActionKind
from .surface import NATIVE, resolve_surface_contract


_CREDENTIAL_TOKENS = {"password", "passcode", "2fa", "mfa", "token", "secret", "api key"}
_RISKY_TOKENS = {"submit", "send", "pay", "purchase", "delete", "approve", "confirm", "post"}


@dataclass
class ReplayAnchor:
    visible_label: str = ""
    url: str = ""
    title: str = ""
    dom_selector: str = ""
    bbox: dict[str, int] | None = None
    screenshot_sha256: str = ""
    expected_state: dict[str, str] = field(default_factory=dict)


@dataclass
class ReplayStep:
    step_id: str
    action: str
    anchor: ReplayAnchor = field(default_factory=ReplayAnchor)
    value: str = ""
    target_coords: dict[str, int] | None = None
    expected_state: dict[str, str] = field(default_factory=dict)


@dataclass
class ReplayPlan:
    plan_id: str
    goal: str
    execution_surface: str = "vm_guest"
    steps: list[ReplayStep] = field(default_factory=list)
    schema_version: int = 1

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ReplayPlan":
        steps = []
        for row in payload.get("steps") or []:
            anchor = ReplayAnchor(**dict(row.get("anchor") or {}))
            data = dict(row)
            data["anchor"] = anchor
            steps.append(ReplayStep(**data))
        return cls(
            plan_id=str(payload.get("plan_id") or "replay_plan"),
            goal=str(payload.get("goal") or ""),
            execution_surface=str(payload.get("execution_surface") or "vm_guest"),
            steps=steps,
            schema_version=int(payload.get("schema_version") or 1),
        )

    def save(self, path: str | Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")


def load_replay_plan(path: str | Path) -> ReplayPlan:
    return ReplayPlan.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


def _observed_labels(observed_state: dict[str, Any]) -> set[str]:
    labels = set()
    for item in observed_state.get("elements") or []:
        if isinstance(item, dict) and str(item.get("label") or "").strip():
            labels.add(str(item["label"]).strip().lower())
    raw = observed_state.get("visible_labels")
    if isinstance(raw, str):
        labels.update(part.strip().lower() for part in raw.splitlines() if part.strip())
    elif isinstance(raw, (list, tuple, set)):
        labels.update(str(part).strip().lower() for part in raw if str(part).strip())
    return labels


def _block_reason(step: ReplayStep, plan: ReplayPlan, observed_state: dict[str, Any]) -> tuple[str, str]:
    haystack = " ".join([step.anchor.visible_label, step.value, step.action]).lower()
    if any(token in haystack for token in _CREDENTIAL_TOKENS):
        return "credential_prompt_detected", "Replay step appears to involve credential entry."
    if plan.execution_surface == NATIVE and any(token in haystack for token in _RISKY_TOKENS):
        return "human_review_required", "Native replay step is risky and requires operator review."
    if step.anchor.title:
        observed_title = str(observed_state.get("title") or observed_state.get("active_window_title") or "")
        if observed_title and step.anchor.title.lower() not in observed_title.lower():
            return "state_changed", "Recorded title/window anchor no longer matches."
    if step.anchor.url:
        observed_url = str(observed_state.get("url") or observed_state.get("final_url") or "")
        if observed_url and not observed_url.startswith(step.anchor.url):
            return "state_changed", "Recorded URL anchor no longer matches."
    if step.anchor.visible_label:
        labels = _observed_labels(observed_state)
        if labels and step.anchor.visible_label.lower() not in labels:
            return "target_not_visible", "Recorded visible label is not present."
    return "", ""


def _to_step_plan(step: ReplayStep, plan: ReplayPlan) -> StepPlan:
    action = ActionKind(step.action)
    coords = step.target_coords or step.anchor.bbox
    if coords and {"x", "y", "w", "h"}.issubset(coords):
        coords = {"x": int(coords["x"]) + int(coords["w"]) // 2, "y": int(coords["y"]) + int(coords["h"]) // 2}
    return StepPlan(
        step_id=step.step_id,
        session_id=plan.plan_id,
        action=action,
        target_key=step.anchor.visible_label or None,
        target_coords=coords,
        value=step.value or None,
        url=step.anchor.url or None,
        expected_state=dict(step.expected_state or step.anchor.expected_state or {}),
        rationale="bounded replay step",
    )


def run_replay_plan(
    plan: ReplayPlan | dict[str, Any],
    *,
    observed_state: dict[str, Any] | None = None,
    executor: Callable[[StepPlan, str], ActRecord] | None = None,
) -> dict[str, Any]:
    replay = ReplayPlan.from_dict(plan) if isinstance(plan, dict) else plan
    observed = dict(observed_state or {})
    surface_contract = resolve_surface_contract(replay.execution_surface)
    if surface_contract.failure_class:
        return {
            "ok": False,
            "error_class": surface_contract.failure_class,
            "blockers": [{"reason": surface_contract.failure_class, "detail": surface_contract.failure_detail}],
            "steps": [],
        }
    run = executor or act
    rows = []
    for step in replay.steps:
        reason, detail = _block_reason(step, replay, observed)
        if reason:
            rows.append({"step_id": step.step_id, "ok": False, "error_class": reason, "detail": detail})
            return {"ok": False, "error_class": reason, "blockers": rows[-1:], "steps": rows}
        step_plan = _to_step_plan(step, replay)
        rec = run(step_plan, replay.execution_surface)
        rows.append({"step_id": step.step_id, "ok": bool(rec.success), "act": rec.to_dict()})
        if not rec.success:
            return {"ok": False, "error_class": rec.error_class or "replay_step_failed", "blockers": rows[-1:], "steps": rows}
    return {"ok": True, "error_class": "", "blockers": [], "steps": rows}
