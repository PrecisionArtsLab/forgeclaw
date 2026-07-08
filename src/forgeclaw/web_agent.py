"""Optional governed web-agent executor for ForgeClaw.

ForgeClaw owns policy and evidence. This module executes a bounded web task
through deterministic Playwright first, and through browser-use only when the
feature flag and dependency are both present.
"""
from __future__ import annotations

import json
import os
import re
import asyncio
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .contracts import StepPlan


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _truthy(value: object) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _clean_env(name: str) -> str:
    return str(os.getenv(name) or "").strip()


def _safe_name(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(value or "").strip()).strip("._-")[:80] or "web_task"


def _default_artifact_root() -> Path:
    configured = str(os.getenv("FORGECLAW_ARTIFACT_ROOT") or "").strip()
    if configured:
        return Path(configured) / "forgeclaw_web_agent"
    return Path(__file__).resolve().parents[2] / "artifacts" / "forgeclaw_web_agent"


def _allowed_hosts_from_env() -> set[str]:
    hosts = {"127.0.0.1", "localhost", "::1", "host.docker.internal"}
    hosts.update(item.strip().lower() for item in str(os.getenv("FORGECLAW_PLAYWRIGHT_ALLOWED_HOSTS") or "").split(",") if item.strip())
    hosts.update(item.strip().lower() for item in str(os.getenv("AEGIS_PLAYWRIGHT_ALLOWED_HOSTS") or "").split(",") if item.strip())
    hosts.update(item.strip().lower() for item in str(os.getenv("FORGECLAW_WEB_AGENT_ALLOWED_HOSTS") or "").split(",") if item.strip())
    return hosts


def url_allowed(url: str, allowed_hosts: list[str] | None = None) -> tuple[bool, str]:
    parsed = urlparse(str(url or "").strip())
    if parsed.scheme not in {"http", "https"}:
        return False, "only_http_https_allowed"
    host = (parsed.hostname or "").lower()
    allowed = _allowed_hosts_from_env()
    allowed.update(str(item or "").strip().lower() for item in (allowed_hosts or []) if str(item or "").strip())
    if host in allowed:
        return True, ""
    if _truthy(os.getenv("AEGIS_PLAYWRIGHT_ALLOW_EXTERNAL")) or _truthy(os.getenv("FORGECLAW_WEB_AGENT_ALLOW_EXTERNAL")):
        return True, ""
    return False, "url_not_allowed"


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n", encoding="utf-8")
    tmp.replace(path)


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
        ]
    ).lower()
    return criteria in haystack


def _criteria_verdict(payload: dict[str, Any], success_criteria: str) -> dict[str, Any]:
    criteria = str(success_criteria or "").strip()
    if not criteria:
        return {"checked": False, "met": bool(payload.get("ok")), "criteria": "", "reason": "no_success_criteria"}
    met = _criteria_met(payload, criteria)
    return {
        "checked": True,
        "met": bool(met),
        "criteria": criteria,
        "reason": "matched_evidence" if met else "criteria_not_found_in_url_title_summary_or_dom",
    }


def _allowed_domains_for_browser_use(url: str, allowed_hosts: list[str] | None = None) -> list[str]:
    hosts = sorted(_allowed_hosts_from_env().union(str(item or "").strip().lower() for item in (allowed_hosts or []) if str(item or "").strip()))
    parsed = urlparse(str(url or "").strip())
    if parsed.hostname:
        hosts.append(parsed.hostname.lower())
    return sorted({host for host in hosts if host})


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


def _browser_use_llm_config() -> dict[str, Any]:
    provider = (
        _clean_env("FORGECLAW_WEB_AGENT_LLM_PROVIDER")
        or _clean_env("BROWSER_USE_LLM_PROVIDER")
        or "browser_use"
    ).lower()
    base_url = (
        _clean_env("FORGECLAW_WEB_AGENT_BASE_URL")
        or _clean_env("BROWSER_USE_BASE_URL")
        or _clean_env("OPENAI_BASE_URL")
    )
    model = (
        _clean_env("FORGECLAW_WEB_AGENT_MODEL")
        or _clean_env("BROWSER_USE_MODEL")
        or (_clean_env("OLLAMA_MODEL_CHAT") if base_url else "")
        or (_clean_env("OLLAMA_MODEL") if base_url else "")
        or "openai/gpt-5.5"
    )
    api_key = (
        _clean_env("FORGECLAW_WEB_AGENT_API_KEY")
        or _clean_env("BROWSER_USE_API_KEY")
        or _clean_env("OPENAI_API_KEY")
        or _clean_env("ANTHROPIC_API_KEY")
        or _clean_env("GOOGLE_API_KEY")
    )
    is_local = provider in {"local", "ollama", "lmstudio", "lm_studio", "openai_compatible"} or bool(base_url)
    if is_local and not api_key:
        # OpenAI-compatible local servers usually ignore auth, but many client
        # constructors still require a non-empty token-shaped value.
        api_key = "local"
    return {
        "provider": provider,
        "model": model,
        "base_url": base_url,
        "api_key": api_key,
        "is_local": bool(is_local),
    }


def _public_llm_config(config: dict[str, Any]) -> dict[str, Any]:
    return {
        "provider": str(config.get("provider") or ""),
        "model": str(config.get("model") or ""),
        "base_url": str(config.get("base_url") or ""),
        "is_local": bool(config.get("is_local")),
        "api_key_present": bool(config.get("api_key")),
    }


def _build_browser_use_llm(chat_cls: Any, config: dict[str, Any]) -> Any:
    kwargs: dict[str, Any] = {"model": str(config.get("model") or "openai/gpt-5.5")}
    if config.get("base_url"):
        kwargs["base_url"] = str(config["base_url"])
    if config.get("api_key"):
        kwargs["api_key"] = str(config["api_key"])
    try:
        return chat_cls(**kwargs)
    except TypeError:
        # Older browser-use builds accepted only model. Keep the local config in
        # the artifact even if this fallback is used so the operator can see why
        # a local endpoint may not have been honored by that installed version.
        return chat_cls(model=kwargs["model"])


def _browser_use_worker_path() -> Path:
    return Path(__file__).with_name("web_agent_browser_use_worker.py")


def _external_browser_use_python() -> str:
    return _clean_env("FORGECLAW_WEB_AGENT_PYTHON")


def _run_browser_use_external(plan: StepPlan, run_dir: Path, max_steps: int, llm_config: dict[str, Any]) -> dict[str, Any]:
    python_exe = _external_browser_use_python()
    if not python_exe:
        return {}
    worker_path = _browser_use_worker_path()
    if not Path(python_exe).exists():
        return {
            "ok": False,
            "error": f"browser_use_python_missing:{python_exe}",
            "error_class": "browser_attach_failed",
            "executor_profile": "browser_use",
            "llm_config": _public_llm_config(llm_config),
            "blockers": [{"reason": "browser_use_python_missing", "detail": python_exe}],
        }
    if not worker_path.exists():
        return {
            "ok": False,
            "error": f"browser_use_worker_missing:{worker_path}",
            "error_class": "browser_attach_failed",
            "executor_profile": "browser_use",
            "llm_config": _public_llm_config(llm_config),
            "blockers": [{"reason": "browser_use_worker_missing", "detail": str(worker_path)}],
        }
    request = {
        "task": str(plan.web_task or plan.value or plan.target_key or "").strip(),
        "url": str(plan.url or plan.value or ""),
        "success_criteria": str(plan.success_criteria or ""),
        "max_steps": max_steps,
        "headless": _truthy(os.getenv("FORGECLAW_WEB_AGENT_HEADLESS", "1")),
        "allowed_domains": _allowed_domains_for_browser_use(str(plan.url or plan.value or ""), plan.allowed_hosts),
        "llm_config": {
            "model": str(llm_config.get("model") or ""),
            "base_url": str(llm_config.get("base_url") or ""),
            "api_key": str(llm_config.get("api_key") or ""),
        },
        "run_dir": str(run_dir),
    }
    timeout_s = max(30, min(int(os.getenv("FORGECLAW_WEB_AGENT_TIMEOUT_S", "300") or "300"), 1800))
    completed = subprocess.run(
        [python_exe, str(worker_path)],
        input=json.dumps(request, ensure_ascii=True),
        text=True,
        capture_output=True,
        timeout=timeout_s,
    )
    if completed.returncode != 0:
        return {
            "ok": False,
            "error": f"browser_use_worker_failed:{completed.returncode}",
            "error_class": "browser_attach_failed",
            "executor_profile": "browser_use",
            "llm_config": _public_llm_config(llm_config),
            "blockers": [{"reason": "browser_use_worker_failed", "stderr": completed.stderr[-2000:]}],
        }
    try:
        result = json.loads(completed.stdout.strip().splitlines()[-1])
    except Exception as exc:
        return {
            "ok": False,
            "error": f"browser_use_worker_bad_json:{exc}",
            "error_class": "browser_attach_failed",
            "executor_profile": "browser_use",
            "llm_config": _public_llm_config(llm_config),
            "blockers": [{"reason": "browser_use_worker_bad_json", "stdout": completed.stdout[-2000:], "stderr": completed.stderr[-2000:]}],
        }
    if isinstance(result, dict):
        result["llm_config"] = _public_llm_config(llm_config)
        result["worker_python"] = python_exe
        if completed.stderr.strip():
            result["worker_stderr_tail"] = completed.stderr[-2000:]
        return result
    return {
        "ok": False,
        "error": "browser_use_worker_result_not_object",
        "error_class": "browser_attach_failed",
        "executor_profile": "browser_use",
        "llm_config": _public_llm_config(llm_config),
        "blockers": [{"reason": "browser_use_worker_result_not_object"}],
    }


async def _run_browser_use_beta(plan: StepPlan, run_dir: Path, max_steps: int) -> dict[str, Any]:
    from browser_use.beta import Agent, BrowserProfile, ChatBrowserUse  # type: ignore

    llm_config = _browser_use_llm_config()
    task = str(plan.web_task or plan.value or plan.target_key or "").strip()
    url = str(plan.url or plan.value or "").strip()
    if url and url not in task:
        task = f"{task}\nStart URL: {url}" if task else f"Open {url} and complete the task."
    profile = BrowserProfile(
        headless=_truthy(os.getenv("FORGECLAW_WEB_AGENT_HEADLESS", "1")),
        allowed_domains=_allowed_domains_for_browser_use(url, plan.allowed_hosts),
    )
    agent = Agent(
        task=task,
        llm=_build_browser_use_llm(ChatBrowserUse, llm_config),
        browser_profile=profile,
    )
    try:
        history = await agent.run(max_steps=max_steps)
    except TypeError:
        history = await agent.run()
    final_result = str(_history_value(history, "final_result", "") or "")
    action_history = _history_action_rows(history)
    payload = {
        "ok": True,
        "executor_profile": "browser_use",
        "llm_config": _public_llm_config(llm_config),
        "final_url": str(_history_value(history, "final_url", "") or ""),
        "title": str(_history_value(history, "title", "") or ""),
        "summary": final_result[:700],
        "action_history": action_history,
        "screenshots": [],
        "dom_evidence": {"final_result": final_result[:4000]},
        "console_errors": [],
        "blockers": [],
    }
    if plan.success_criteria:
        verdict = _criteria_verdict(payload, plan.success_criteria)
        payload["success_criteria_verdict"] = verdict
        payload["ok"] = bool(verdict["met"])
        if not payload["ok"]:
            payload["blockers"] = [{"reason": "verification_failed", "criteria": plan.success_criteria}]
            payload["error_class"] = "verification_failed"
    else:
        payload["success_criteria_verdict"] = _criteria_verdict(payload, "")
    _write_json(run_dir / "browser_use_history.json", {"final_result": final_result, "action_history": action_history, "llm_config": _public_llm_config(llm_config)})
    return payload


def _playwright_page_probe(plan: StepPlan, run_dir: Path, max_steps: int) -> dict[str, Any]:
    url = str(plan.url or plan.value or "").strip()
    if not url:
        return {"ok": False, "error": "url_required", "error_class": "url_required", "executor_profile": "playwright"}
    allowed, reason = url_allowed(url, plan.allowed_hosts)
    if not allowed:
        return {"ok": False, "error": reason, "error_class": reason, "executor_profile": "playwright"}
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        return {"ok": False, "error": f"playwright_unavailable:{exc}", "error_class": "browser_attach_failed", "executor_profile": "playwright"}

    console_messages: list[dict[str, str]] = []
    screenshots: list[str] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1365, "height": 768})
        page.on("console", lambda msg: console_messages.append({"type": msg.type, "text": msg.text[:500]}))
        response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
        try:
            page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass
        title = page.title()
        body_text = ""
        try:
            body_text = page.locator("body").inner_text(timeout=5000)
        except Exception:
            body_text = ""
        screenshot_path = run_dir / "playwright_final.png"
        page.screenshot(path=str(screenshot_path), full_page=True)
        screenshots.append(str(screenshot_path))
        final_url = page.url
        status_code = response.status if response is not None else None
        browser.close()
    result = {
        "ok": True,
        "executor_profile": "playwright",
        "final_url": final_url,
        "title": title,
        "summary": (body_text or title or final_url)[:700],
        "action_history": [{"action": "goto", "url": url}, {"action": "screenshot", "path": screenshots[-1]}],
        "screenshots": screenshots,
        "dom_evidence": {"text_excerpt": body_text[:2000], "status_code": status_code},
        "console_errors": [row for row in console_messages if str(row.get("type") or "").lower() in {"error", "warning"}],
        "blockers": [],
    }
    if plan.success_criteria:
        verdict = _criteria_verdict(result, plan.success_criteria)
        result["success_criteria_verdict"] = verdict
        result["ok"] = bool(verdict["met"])
        if not result["ok"]:
            result["blockers"] = [{"reason": "verification_failed", "criteria": plan.success_criteria}]
            result["error_class"] = "verification_failed"
    else:
        result["success_criteria_verdict"] = _criteria_verdict(result, "")
    return result


def _browser_use_probe(plan: StepPlan, run_dir: Path, max_steps: int) -> dict[str, Any]:
    llm_config = _browser_use_llm_config()
    if not _truthy(os.getenv("FORGECLAW_WEB_AGENT_ENABLED")):
        return {
            "ok": False,
            "error": "web_agent_disabled",
            "error_class": "web_agent_disabled",
            "executor_profile": "browser_use",
            "llm_config": _public_llm_config(llm_config),
        }
    if not llm_config.get("api_key"):
        return {
            "ok": False,
            "error": "browser_use_llm_not_configured",
            "error_class": "browser_attach_failed",
            "executor_profile": "browser_use",
            "llm_config": _public_llm_config(llm_config),
            "blockers": [{"reason": "browser_use_llm_not_configured"}],
        }
    if _external_browser_use_python() and Path(_external_browser_use_python()).resolve() != Path(sys.executable).resolve():
        return _run_browser_use_external(plan, run_dir, max_steps, llm_config)
    try:
        import browser_use  # type: ignore  # noqa: F401
    except Exception as exc:
        return {
            "ok": False,
            "error": f"browser_use_unavailable:{exc}",
            "error_class": "browser_attach_failed",
            "executor_profile": "browser_use",
            "llm_config": _public_llm_config(llm_config),
        }
    try:
        return asyncio.run(_run_browser_use_beta(plan, run_dir, max_steps))
    except RuntimeError:
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(_run_browser_use_beta(plan, run_dir, max_steps))
        finally:
            loop.close()
    except Exception as exc:
        return {
            "ok": False,
            "error": f"browser_use_failed:{exc}",
            "error_class": "browser_attach_failed",
            "executor_profile": "browser_use",
            "llm_config": _public_llm_config(llm_config),
            "blockers": [{"reason": "browser_use_failed", "detail": str(exc)[:1000]}],
        }



def run_web_agent_task(plan: StepPlan, *, artifact_root: str | Path | None = None) -> dict[str, Any]:
    root = Path(artifact_root) if artifact_root else _default_artifact_root()
    run_id = f"web_agent_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')}_{_safe_name(plan.session_id)}"
    run_dir = root / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    max_steps = max(1, min(int(os.getenv("FORGECLAW_WEB_AGENT_MAX_STEPS", "12") or "12"), 50))
    task = str(plan.web_task or plan.value or plan.target_key or "").strip()
    started = {
        "run_id": run_id,
        "started_utc": _utc_now(),
        "task": task,
        "url": str(plan.url or plan.value or ""),
        "success_criteria": str(plan.success_criteria or ""),
        "requires_login": bool(plan.requires_login),
        "max_steps": max_steps,
    }
    if plan.requires_login:
        result = {
            "ok": False,
            "error": "login_required",
            "error_class": "login_required",
            "executor_profile": "browser_use",
            "blockers": [{"reason": "login_required"}],
        }
    elif str(plan.url or plan.value or "").strip() and not _truthy(os.getenv("FORGECLAW_WEB_AGENT_FORCE_BROWSER_USE")):
        result = _playwright_page_probe(plan, run_dir, max_steps)
    else:
        result = _browser_use_probe(plan, run_dir, max_steps)
    payload = {
        **started,
        **result,
        "completed_utc": _utc_now(),
        "artifact_dir": str(run_dir),
    }
    payload.setdefault("success_criteria_verdict", _criteria_verdict(payload, str(plan.success_criteria or "")))
    payload.setdefault("screenshots", [])
    payload.setdefault("dom_evidence", {})
    payload.setdefault("action_history", [])
    payload.setdefault("console_errors", [])
    payload.setdefault("blockers", [])
    _write_json(run_dir / "status.json", payload)
    return payload
