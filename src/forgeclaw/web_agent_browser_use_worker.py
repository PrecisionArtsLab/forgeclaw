"""Subprocess worker for ForgeClaw optional exploratory web execution.

This file intentionally avoids importing Aegis modules so it can run in a
small dedicated venv that only contains the executor and its dependencies.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n", encoding="utf-8")


def _history_value(history: Any, name: str, default: Any = "") -> Any:
    value = getattr(history, name, None)
    if callable(value):
        try:
            return value()
        except Exception:
            return default
    return value if value is not None else default


def _history_action_rows(history: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    raw = _history_value(history, "history", [])
    if not isinstance(raw, list):
        raw = _history_value(history, "model_actions", [])
    if isinstance(raw, list):
        for idx, item in enumerate(raw[:100]):
            if isinstance(item, dict):
                rows.append({"step": idx, **item})
            else:
                rows.append({"step": idx, "text": str(item)[:1000]})
    return rows


def _criteria_met(payload: dict[str, Any], success_criteria: str) -> bool:
    criteria = str(success_criteria or "").strip().lower()
    if not criteria:
        return bool(payload.get("ok"))
    haystack = "\n".join(
        [
            str(payload.get("title") or ""),
            str(payload.get("final_url") or ""),
            str(payload.get("summary") or ""),
            str((payload.get("dom_evidence") or {}).get("text_excerpt") or ""),
            str((payload.get("dom_evidence") or {}).get("final_result") or ""),
        ]
    ).lower()
    return criteria in haystack


async def _run(payload: dict[str, Any]) -> dict[str, Any]:
    from browser_use import Agent, BrowserProfile, ChatBrowserUse, ChatOpenAI  # type: ignore

    llm_config = payload.get("llm_config") if isinstance(payload.get("llm_config"), dict) else {}
    task = str(payload.get("task") or "").strip()
    url = str(payload.get("url") or "").strip()
    if url and url not in task:
        task = f"{task}\nStart URL: {url}" if task else f"Open {url} and complete the task."
    profile = BrowserProfile(
        headless=bool(payload.get("headless", True)),
        allowed_domains=list(payload.get("allowed_domains") or []),
    )
    llm_kwargs = {"model": str(llm_config.get("model") or "openai/gpt-5.5")}
    if llm_config.get("base_url"):
        llm_kwargs["base_url"] = str(llm_config["base_url"])
    if llm_config.get("api_key"):
        llm_kwargs["api_key"] = str(llm_config["api_key"])
    chat_cls = ChatOpenAI if llm_config.get("base_url") else ChatBrowserUse
    agent = Agent(
        task=task,
        llm=chat_cls(**llm_kwargs),
        browser_profile=profile,
    )
    max_steps = int(payload.get("max_steps") or 12)
    try:
        history = await agent.run(max_steps=max_steps)
    except TypeError:
        history = await agent.run()
    final_result = str(_history_value(history, "final_result", "") or "")
    action_history = _history_action_rows(history)
    result = {
        "ok": True,
        "executor_profile": "browser_use",
        "final_url": str(_history_value(history, "final_url", "") or ""),
        "title": str(_history_value(history, "title", "") or ""),
        "summary": final_result[:700],
        "action_history": action_history,
        "screenshots": [],
        "dom_evidence": {"final_result": final_result[:4000]},
        "console_errors": [],
        "blockers": [],
    }
    success_criteria = str(payload.get("success_criteria") or "")
    if success_criteria:
        result["ok"] = _criteria_met(result, success_criteria)
        if not result["ok"]:
            result["blockers"] = [{"reason": "verification_failed", "criteria": success_criteria}]
            result["error_class"] = "verification_failed"
    run_dir = Path(str(payload.get("run_dir") or "."))
    _write_json(run_dir / "browser_use_history.json", {"final_result": final_result, "action_history": action_history})
    return result


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        result = asyncio.run(_run(payload))
    except Exception as exc:
        result = {
            "ok": False,
            "error": f"browser_use_failed:{exc}",
            "error_class": "browser_attach_failed",
            "executor_profile": "browser_use",
            "blockers": [{"reason": "browser_use_failed", "detail": str(exc)[:1000]}],
        }
    sys.stdout.write(json.dumps(result, ensure_ascii=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
