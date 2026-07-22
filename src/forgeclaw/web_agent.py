"""Optional governed web-task executor for ForgeClaw.

ForgeClaw owns policy and evidence. This module executes a bounded web task
through deterministic browser control first, and through an optional
exploratory executor only when the feature flag and dependency are present.
"""
from __future__ import annotations

import json
import os
import re
import asyncio
import subprocess
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .browser_session import BrowserSession, BrowserSessionStore
from .contracts import StepPlan
from .screen_parser import layout_blocks_to_screen_analysis, parse_screen_analysis
from .site_memory import SiteMemoryStore
from .targeting import heal_selector, merge_dom_and_screen_candidates, rank_target_candidates
from .verification import evaluate_success_criteria, plain_english_verdict
from .workflow import WorkflowPlan, plain_english_workflow_summary, run_workflow_plan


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
    return Path.home() / ".forgeclaw" / "artifacts" / "forgeclaw_web_agent"


def _site_memory_root() -> Path:
    configured = str(os.getenv("FORGECLAW_SITE_MEMORY_ROOT") or "").strip()
    if configured:
        return Path(configured)
    return Path.home() / ".forgeclaw" / "artifacts" / "forgeclaw_site_memory"


def _host_for_url(url: str) -> str:
    return str(urlparse(str(url or "").strip()).hostname or "").strip().lower()


def _session_identifier(plan: StepPlan) -> str:
    return str(plan.browser_session_id or plan.workflow_id or plan.session_id or "browser_session").strip()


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
    verdict = evaluate_success_criteria(payload, success_criteria)
    return bool(verdict.get("met"))


def _criteria_verdict(payload: dict[str, Any], success_criteria: str) -> dict[str, Any]:
    return evaluate_success_criteria(payload, success_criteria)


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
        # Older optional-executor builds accepted only model. Keep the local
        # config in the artifact even if this fallback is used so the operator
        # can see why a local endpoint may not have been honored.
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
    from browser_use import Agent, BrowserProfile, ChatBrowserUse, ChatOpenAI  # type: ignore

    llm_config = _browser_use_llm_config()
    task = str(plan.web_task or plan.value or plan.target_key or "").strip()
    url = str(plan.url or plan.value or "").strip()
    if url and url not in task:
        task = f"{task}\nStart URL: {url}" if task else f"Open {url} and complete the task."
    profile = BrowserProfile(
        headless=_truthy(os.getenv("FORGECLAW_WEB_AGENT_HEADLESS", "1")),
        allowed_domains=_allowed_domains_for_browser_use(url, plan.allowed_hosts),
    )
    chat_cls = ChatOpenAI if llm_config.get("is_local") or llm_config.get("provider") in {"openai", "openai_compatible", "ollama", "local"} else ChatBrowserUse
    agent = Agent(
        task=task,
        llm=_build_browser_use_llm(chat_cls, llm_config),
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


def _extract_dom_candidates(page: Any) -> list[dict[str, Any]]:
    try:
        return page.evaluate(
            """
            () => {
              const rows = [];
              const nodes = Array.from(document.querySelectorAll('a,button,input,textarea,select,[role="button"],[role="link"],[data-testid]'));
              const labelFor = (el) => {
                const raw = el.innerText || el.textContent || el.getAttribute('aria-label') || el.getAttribute('value') || el.getAttribute('placeholder') || '';
                return String(raw).trim().replace(/\\s+/g, ' ').slice(0, 200);
              };
              const selectorFor = (el) => {
                if (el.id) return `#${CSS.escape(el.id)}`;
                const tag = (el.tagName || '').toLowerCase();
                const role = el.getAttribute('role');
                const text = labelFor(el);
                if (role && text) return `${tag || '*'}[role="${role}"]`;
                if (el.name) return `${tag || '*'}[name="${CSS.escape(el.name)}"]`;
                if (el.getAttribute('data-testid')) return `[data-testid="${CSS.escape(el.getAttribute('data-testid'))}"]`;
                return tag || '*';
              };
              for (const el of nodes.slice(0, 80)) {
                const rect = el.getBoundingClientRect();
                if (!rect || rect.width < 2 || rect.height < 2) continue;
                const style = window.getComputedStyle(el);
                const visible = !(style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0');
                if (!visible) continue;
                rows.push({
                  selector: selectorFor(el),
                  text: labelFor(el),
                  role: el.getAttribute('role') || (el.tagName || '').toLowerCase(),
                  bbox: {x: Math.round(rect.x), y: Math.round(rect.y), w: Math.round(rect.width), h: Math.round(rect.height)},
                  visibility: 1.0,
                  confidence: 0.85
                });
              }
              return rows;
            }
            """
        )
    except Exception:
        return []


def _apply_success_verdicts(payload: dict[str, Any], plan: StepPlan, *, artifact_dir: str | Path | None) -> dict[str, Any]:
    structured = plan.structured_success_criteria if isinstance(plan.structured_success_criteria, dict) else None
    if structured:
        verdict = evaluate_success_criteria(payload, structured, artifact_dir=artifact_dir)
        payload["structured_success_criteria_verdict"] = verdict
        payload["structured_success_criteria_summary"] = plain_english_verdict(verdict)
        payload["ok"] = bool(verdict.get("met"))
        if not payload["ok"]:
            payload["blockers"] = [{"reason": "verification_failed", "criteria": structured}]
            payload["error_class"] = "verification_failed"
    if plan.success_criteria:
        verdict = _criteria_verdict(payload, plan.success_criteria)
        payload["success_criteria_verdict"] = verdict
        payload["ok"] = bool(verdict["met"]) and bool(payload.get("ok", True))
        if not verdict["met"]:
            payload["blockers"] = [{"reason": "verification_failed", "criteria": plan.success_criteria}]
            payload["error_class"] = "verification_failed"
    else:
        payload.setdefault("success_criteria_verdict", _criteria_verdict(payload, ""))
    if structured is None:
        payload.setdefault("structured_success_criteria_verdict", {"checked": False, "met": bool(payload.get("ok")), "reason": "no_structured_success_criteria", "checks": []})
    return payload


def _record_session_snapshot(
    store: BrowserSessionStore | None,
    session: BrowserSession | None,
    *,
    final_url: str,
    title: str,
    tabs: list[dict[str, Any]] | None = None,
    downloads: list[dict[str, Any]] | None = None,
) -> None:
    if not store or not session:
        return
    store.record_page(session, url=final_url, title=title, tabs=tabs or [])
    for item in downloads or []:
        path = str(item.get("path") or "")
        if path:
            store.record_download(session, path=path, suggested_name=str(item.get("suggested_name") or ""))


def _rank_targets_for_payload(
    *,
    payload: dict[str, Any],
    dom_candidates: list[dict[str, Any]],
    session: BrowserSession | None,
    site_memory: SiteMemoryStore | None,
    plan: StepPlan,
) -> None:
    host = _host_for_url(str(payload.get("final_url") or payload.get("url") or plan.url or ""))
    memory_candidates = []
    if site_memory and host:
        memory_candidates = [asdict(item) for item in site_memory.ranked_anchors(host, label=str(plan.target_key or ""), role="")]
    screen_candidates = parse_screen_analysis(layout_blocks_to_screen_analysis(dom_candidates, source="dom_layout")).get("elements", [])
    merged = merge_dom_and_screen_candidates(
        dom_elements=dom_candidates,
        screen_elements=screen_candidates,
        memory_candidates=memory_candidates,
    )
    desired_text = str(plan.target_key or plan.value or "").strip()
    ranked = rank_target_candidates(merged, desired_text=desired_text, preferred_selector=str((plan.artifact_policy or {}).get("selector") or ""))
    payload["target_evidence"] = {
        "candidates": [item.to_dict() for item in ranked[:8]],
        "host_memory_count": len(memory_candidates),
    }
    selector = str((plan.artifact_policy or {}).get("selector") or "").strip()
    if selector:
        heal = heal_selector(selector, merged, desired_text=desired_text)
        payload["selector_healing"] = heal
        if site_memory and host and heal.get("ok") and isinstance(heal.get("candidate"), dict):
            candidate = heal["candidate"]
            site_memory.record_success(
                host,
                selector=str(candidate.get("selector") or ""),
                label=str(candidate.get("text") or candidate.get("label") or ""),
                role=str(candidate.get("role") or ""),
                url=str(payload.get("final_url") or ""),
                bbox=candidate.get("bbox") if isinstance(candidate.get("bbox"), dict) else None,
            )


def _playwright_page_probe(
    plan: StepPlan,
    run_dir: Path,
    max_steps: int,
    *,
    browser_session: BrowserSession | None = None,
    session_store: BrowserSessionStore | None = None,
    site_memory: SiteMemoryStore | None = None,
) -> dict[str, Any]:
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
    downloads: list[dict[str, Any]] = []
    action_history: list[dict[str, Any]] = [{"action": "goto", "url": url}]
    action_blockers: list[dict[str, Any]] = []
    with sync_playwright() as pw:
        launch_kwargs: dict[str, Any] = {"headless": True}
        if browser_session and browser_session.downloads_dir:
            launch_kwargs["downloads_path"] = browser_session.downloads_dir
        browser = pw.chromium.launch(**launch_kwargs)
        context_kwargs: dict[str, Any] = {"viewport": {"width": 1365, "height": 768}}
        if browser_session and session_store:
            context_kwargs.update(session_store.to_context_kwargs(browser_session))
        context = browser.new_context(**context_kwargs)
        page = context.new_page()
        page.on("console", lambda msg: console_messages.append({"type": msg.type, "text": msg.text[:500]}))
        def _capture_download(download: Any) -> None:
            try:
                name = str(download.suggested_filename or "download.bin")
                path = Path(browser_session.downloads_dir if browser_session and browser_session.downloads_dir else run_dir) / name
                download.save_as(str(path))
                downloads.append({"path": str(path), "suggested_name": name})
            except Exception:
                pass
        page.on("download", _capture_download)
        response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
        try:
            page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass
        before_path = run_dir / "playwright_before.png"
        page.screenshot(path=str(before_path), full_page=True)
        screenshots.append(str(before_path))
        actions = list((plan.artifact_policy or {}).get("deterministic_actions") or [])
        for index, raw_action in enumerate(actions[:max_steps]):
            action = dict(raw_action or {})
            kind = str(action.get("action") or "").strip().lower()
            selector = str(action.get("selector") or "").strip()
            label = str(action.get("label") or action.get("text") or "").strip()
            try:
                locator = page.locator(selector).first if selector else None
                healed = False
                if (locator is None or locator.count() == 0) and label:
                    role = str(action.get("role") or "button").strip()
                    locator = page.get_by_role(role, name=label, exact=False).first
                    healed = True
                if kind == "fill":
                    if locator is None:
                        raise RuntimeError("selector_required")
                    locator.fill(str(action.get("value") or ""), timeout=5000)
                elif kind == "upload":
                    path = Path(str(action.get("path") or "")).expanduser().resolve()
                    if not path.exists() or not path.is_file():
                        raise RuntimeError("upload_file_missing")
                    if locator is None:
                        raise RuntimeError("selector_required")
                    locator.set_input_files(str(path), timeout=5000)
                elif kind == "select":
                    if locator is None:
                        raise RuntimeError("selector_required")
                    locator.select_option(str(action.get("value") or ""), timeout=5000)
                elif kind == "check":
                    if locator is None:
                        raise RuntimeError("selector_required")
                    locator.set_checked(bool(action.get("value", True)), timeout=5000)
                elif kind == "click":
                    if locator is None:
                        raise RuntimeError("selector_or_label_required")
                    locator.click(timeout=5000)
                elif kind == "wait_for_text":
                    page.get_by_text(str(action.get("value") or label), exact=False).first.wait_for(state="visible", timeout=int(action.get("timeout_ms") or 5000))
                else:
                    raise RuntimeError(f"unsupported_deterministic_action:{kind}")
                action_history.append({"index": index, "action": kind, "selector": selector, "label": label, "healed": healed, "ok": True})
            except Exception as exc:
                blocker = {"index": index, "action": kind, "selector": selector, "label": label, "reason": "deterministic_action_failed", "detail": str(exc)[:500]}
                action_history.append({**blocker, "ok": False})
                action_blockers.append(blocker)
                break
        title = page.title()
        body_text = ""
        try:
            body_text = page.locator("body").inner_text(timeout=5000)
        except Exception:
            body_text = ""
        dom_candidates = _extract_dom_candidates(page)
        screenshot_path = run_dir / "playwright_final.png"
        page.screenshot(path=str(screenshot_path), full_page=True)
        screenshots.append(str(screenshot_path))
        final_url = page.url
        status_code = response.status if response is not None else None
        tabs = []
        for item in context.pages[:10]:
            try:
                tabs.append({"url": item.url, "title": item.title(), "active": item == page})
            except Exception:
                tabs.append({"url": "", "title": "", "active": item == page})
        if browser_session and session_store:
            try:
                context.storage_state(path=browser_session.storage_state_path)
            except Exception:
                pass
            _record_session_snapshot(
                session_store,
                browser_session,
                final_url=final_url,
                title=title,
                tabs=tabs,
                downloads=downloads,
            )
        context.close()
        browser.close()
    result = {
        "ok": not action_blockers,
        "executor_profile": "playwright",
        "final_url": final_url,
        "title": title,
        "summary": (body_text or title or final_url)[:700],
        "action_history": action_history + [{"action": "screenshot", "path": screenshots[-1]}],
        "screenshots": screenshots,
        "dom_evidence": {"text_excerpt": body_text[:2000], "status_code": status_code, "dom_candidates": dom_candidates[:30]},
        "console_errors": [row for row in console_messages if str(row.get("type") or "").lower() in {"error", "warning"}],
        "blockers": action_blockers,
        "downloads": downloads,
    }
    _rank_targets_for_payload(
        payload=result,
        dom_candidates=dom_candidates,
        session=browser_session,
        site_memory=site_memory,
        plan=plan,
    )
    _apply_success_verdicts(result, plan, artifact_dir=run_dir)
    return result


def _browser_use_probe(
    plan: StepPlan,
    run_dir: Path,
    max_steps: int,
    *,
    browser_session: BrowserSession | None = None,
    session_store: BrowserSessionStore | None = None,
    site_memory: SiteMemoryStore | None = None,
) -> dict[str, Any]:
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
        result = asyncio.run(_run_browser_use_beta(plan, run_dir, max_steps))
    except RuntimeError:
        loop = asyncio.new_event_loop()
        try:
            result = loop.run_until_complete(_run_browser_use_beta(plan, run_dir, max_steps))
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
    result.setdefault("downloads", [])
    _apply_success_verdicts(result, plan, artifact_dir=run_dir)
    if browser_session and session_store:
        _record_session_snapshot(
            session_store,
            browser_session,
            final_url=str(result.get("final_url") or ""),
            title=str(result.get("title") or ""),
            tabs=[],
            downloads=result.get("downloads") if isinstance(result.get("downloads"), list) else [],
        )
    host = _host_for_url(str(result.get("final_url") or plan.url or ""))
    if site_memory and host:
        if result.get("ok"):
            site_memory.record_success(host, label=str(plan.target_key or plan.web_task or ""), role="", url=str(result.get("final_url") or ""))
        else:
            site_memory.record_blocker(host, reason=str(result.get("error_class") or "browser_attach_failed"), detail=str(result.get("error") or ""), url=str(result.get("final_url") or plan.url or ""))
    return result



def _workflow_executor(
    *,
    base_plan: StepPlan,
    run_dir: Path,
    session: BrowserSession | None,
    session_store: BrowserSessionStore | None,
    site_memory: SiteMemoryStore | None,
):
    state: dict[str, Any] = {"last_result": {}}

    def _execute(node: Any, context: dict[str, Any]) -> dict[str, Any]:
        child = StepPlan(
            step_id=str(node.node_id),
            session_id=str(base_plan.session_id),
            web_task=str(node.task or node.intent or base_plan.web_task or ""),
            url=str(node.url or base_plan.url or ""),
            success_criteria=str(base_plan.success_criteria or ""),
            structured_success_criteria=dict(node.success_criteria or base_plan.structured_success_criteria or {}),
            allowed_hosts=list(base_plan.allowed_hosts or []),
            requires_login=bool(base_plan.requires_login),
            artifact_policy=dict(base_plan.artifact_policy or {}),
            browser_session_id=str(session.session_id if session else base_plan.browser_session_id or ""),
            resume_session=True,
            persist_session=bool(base_plan.persist_session or session is not None),
        )
        max_steps = max(1, min(int(os.getenv("FORGECLAW_WEB_AGENT_MAX_STEPS", "12") or "12"), 50))
        if str(node.kind) in {"navigate", "page_check", "probe"}:
            result = _playwright_page_probe(
                child,
                run_dir / node.node_id,
                max_steps,
                browser_session=session,
                session_store=session_store,
                site_memory=site_memory,
            )
        elif str(node.kind) in {"web_task", "explore", "browser_task"}:
            result = _browser_use_probe(
                child,
                run_dir / node.node_id,
                max_steps,
                browser_session=session,
                session_store=session_store,
                site_memory=site_memory,
            )
        elif str(node.kind) == "download_wait":
            payload = dict(state.get("last_result") or {})
            payload["downloads"] = [asdict(item) for item in (session.downloads if session else [])]
            verdict = evaluate_success_criteria(
                payload,
                node.success_criteria or {"kind": "download_completed", "value": str((node.metadata or {}).get("value") or "")},
                artifact_dir=run_dir,
            )
            result = {
                "ok": bool(verdict.get("met")),
                "verification": verdict,
                "error_class": "" if verdict.get("met") else "download_not_completed",
                "error": "" if verdict.get("met") else "download_not_completed",
                "artifacts": [],
            }
        elif str(node.kind) == "verify":
            payload = dict(state.get("last_result") or {})
            verdict = evaluate_success_criteria(payload, node.success_criteria, artifact_dir=run_dir)
            result = {
                "ok": bool(verdict.get("met")),
                "verification": verdict,
                "error_class": "" if verdict.get("met") else "verification_failed",
                "error": "" if verdict.get("met") else "verification_failed",
                "artifacts": [],
            }
        elif str(node.kind) == "replay":
            from .replay import ReplayPlan, run_replay_plan

            replay_payload = dict((node.metadata or {}).get("replay_plan") or {})
            observed = dict(state.get("last_result") or {})
            if isinstance((node.metadata or {}).get("observed_state"), dict):
                observed.update(dict((node.metadata or {}).get("observed_state") or {}))
            candidates = list((((observed.get("target_evidence") or {}).get("candidates")) or []))
            observed["visible_labels"] = [
                str(item.get("text") or item.get("label") or "").strip()
                for item in candidates
                if isinstance(item, dict) and str(item.get("text") or item.get("label") or "").strip()
            ]
            replay = ReplayPlan.from_dict(replay_payload)
            replay_result = run_replay_plan(replay, observed_state=observed)
            result = {
                "ok": bool(replay_result.get("ok")),
                "replay": replay_result,
                "error_class": str(replay_result.get("error_class") or ""),
                "error": str(replay_result.get("error_class") or ""),
                "artifacts": [],
            }
        elif str(node.kind) == "export_artifact":
            screenshots = list((state.get("last_result") or {}).get("screenshots") or [])
            exports = [
                {"artifact_id": f"{node.node_id}_{index}", "kind": "screenshot", "path": str(path)}
                for index, path in enumerate(screenshots[:3])
            ]
            result = {"ok": bool(exports), "artifacts": exports, "error_class": "" if exports else "artifact_missing", "error": "" if exports else "artifact_missing"}
        else:
            result = {"ok": False, "error_class": "workflow_blocked", "error": f"unsupported_workflow_node:{node.kind}", "artifacts": []}
        if isinstance(result, dict):
            state["last_result"] = result
            if "artifacts" not in result:
                artifacts = []
                for path in list(result.get("screenshots") or []):
                    artifacts.append({"artifact_id": f"{node.node_id}_{Path(path).name}", "kind": "screenshot", "path": str(path)})
                for item in list(result.get("downloads") or []):
                    if isinstance(item, dict):
                        artifacts.append(
                            {
                                "artifact_id": f"{node.node_id}_{Path(str(item.get('path') or item.get('suggested_name') or 'download')).name}",
                                "kind": "download",
                                "path": str(item.get("path") or ""),
                                "metadata": {"suggested_name": str(item.get("suggested_name") or "")},
                            }
                        )
                result["artifacts"] = artifacts
        return result

    return _execute


def run_web_agent_task(plan: StepPlan, *, artifact_root: str | Path | None = None) -> dict[str, Any]:
    root = Path(artifact_root) if artifact_root else _default_artifact_root()
    run_id = f"web_agent_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')}_{_safe_name(plan.session_id)}"
    run_dir = root / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    max_steps = max(1, min(int(os.getenv("FORGECLAW_WEB_AGENT_MAX_STEPS", "12") or "12"), 50))
    task = str(plan.web_task or plan.value or plan.target_key or "").strip()
    session_store: BrowserSessionStore | None = None
    browser_session: BrowserSession | None = None
    if plan.persist_session or plan.resume_session or plan.browser_session_id or plan.workflow_id:
        session_store = BrowserSessionStore(root / "browser_sessions")
        browser_session = session_store.start(
            session_id=_session_identifier(plan),
            persist=bool(plan.persist_session or plan.resume_session),
            resume=bool(plan.resume_session),
            allowed_hosts=list(plan.allowed_hosts or []),
            metadata={"workflow_id": str(plan.workflow_id or ""), "requested_by": str(plan.session_id or "")},
        )
    site_memory = SiteMemoryStore(root / "site_memory")
    started = {
        "run_id": run_id,
        "started_utc": _utc_now(),
        "task": task,
        "url": str(plan.url or plan.value or ""),
        "success_criteria": str(plan.success_criteria or ""),
        "structured_success_criteria": dict(plan.structured_success_criteria or {}),
        "requires_login": bool(plan.requires_login),
        "max_steps": max_steps,
        "browser_session_id": str(browser_session.session_id if browser_session else plan.browser_session_id or ""),
    }
    if isinstance(plan.workflow_definition, dict) and plan.workflow_definition:
        workflow = WorkflowPlan.from_dict(
            {
                **plan.workflow_definition,
                "workflow_id": str(plan.workflow_id or plan.workflow_definition.get("workflow_id") or f"workflow_{plan.session_id}"),
                "browser_session_id": str(browser_session.session_id if browser_session else plan.browser_session_id or ""),
            }
        )
        workflow_result = run_workflow_plan(
            workflow,
            executor=_workflow_executor(
                base_plan=plan,
                run_dir=run_dir,
                session=browser_session,
                session_store=session_store,
                site_memory=site_memory,
            ),
            artifact_root=run_dir,
        )
        result = {
            "ok": str(workflow_result.get("status") or "") == "completed",
            "executor_profile": "workflow",
            "workflow_status": workflow_result,
            "summary": plain_english_workflow_summary(workflow_result),
            "blockers": list(workflow_result.get("blockers") or []),
            "checkpoints": list(workflow_result.get("checkpoints") or []),
            "artifacts": list(workflow_result.get("artifacts") or []),
            "error_class": "workflow_blocked" if str(workflow_result.get("status") or "") in {"blocked", "waiting_human"} else "",
        }
        if str(workflow_result.get("status") or "") == "waiting_human":
            _write_json(run_dir / "operator_checkpoint.json", {"workflow_id": workflow.workflow_id, "checkpoints": workflow_result.get("checkpoints") or [], "summary": plain_english_workflow_summary(workflow_result)})
    elif plan.requires_login:
        result = {
            "ok": False,
            "error": "login_required",
            "error_class": "login_required",
            "executor_profile": "browser_use",
            "blockers": [{"reason": "login_required"}],
        }
    elif str(plan.url or plan.value or "").strip() and not _truthy(os.getenv("FORGECLAW_WEB_AGENT_FORCE_BROWSER_USE")):
        result = _playwright_page_probe(
            plan,
            run_dir,
            max_steps,
            browser_session=browser_session,
            session_store=session_store,
            site_memory=site_memory,
        )
    else:
        result = _browser_use_probe(
            plan,
            run_dir,
            max_steps,
            browser_session=browser_session,
            session_store=session_store,
            site_memory=site_memory,
        )
    payload = {
        **started,
        **result,
        "completed_utc": _utc_now(),
        "artifact_dir": str(run_dir),
    }
    payload.setdefault("success_criteria_verdict", _criteria_verdict(payload, str(plan.success_criteria or "")))
    payload.setdefault("structured_success_criteria_verdict", evaluate_success_criteria(payload, plan.structured_success_criteria, artifact_dir=run_dir))
    payload.setdefault("screenshots", [])
    payload.setdefault("dom_evidence", {})
    payload.setdefault("action_history", [])
    payload.setdefault("console_errors", [])
    payload.setdefault("blockers", [])
    _write_json(run_dir / "status.json", payload)
    return payload
