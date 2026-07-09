"""Structured browser/workflow verification helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def _get_path(data: Any, path: str) -> Any:
    current = data
    for part in str(path or "").split("."):
        if not part:
            continue
        if isinstance(current, dict):
            current = current.get(part)
        else:
            return None
    return current


def _text_haystack(payload: dict[str, Any]) -> str:
    parts = [
        str(payload.get("title") or ""),
        str(payload.get("final_url") or payload.get("url") or ""),
        str(payload.get("summary") or ""),
        str(_get_path(payload, "dom_evidence.text_excerpt") or ""),
        str(_get_path(payload, "dom_evidence.final_result") or ""),
    ]
    for item in payload.get("action_history") or []:
        if isinstance(item, dict):
            parts.append(str(item.get("text") or item.get("action") or ""))
    return "\n".join(parts).lower()


def _check_download(payload: dict[str, Any], value: Any, artifact_dir: str | Path | None) -> tuple[bool, str]:
    downloads = list(payload.get("downloads") or [])
    needle = str(value or "").strip().lower()
    for item in downloads:
        if isinstance(item, dict):
            path = str(item.get("path") or "")
            name = str(item.get("suggested_name") or Path(path).name).lower()
            if not needle or needle in name or needle in path.lower():
                if path and Path(path).exists():
                    return True, f"download_completed:{name or Path(path).name}"
    if artifact_dir and needle:
        root = Path(artifact_dir)
        for path in root.rglob("*"):
            if path.is_file() and needle in path.name.lower():
                return True, f"download_completed:{path.name}"
    return False, "download_not_completed"


def _evaluate_leaf(payload: dict[str, Any], row: dict[str, Any], artifact_dir: str | Path | None) -> dict[str, Any]:
    kind = str(row.get("kind") or "").strip().lower()
    value = row.get("value")
    field = str(row.get("field") or "").strip()
    haystack = _text_haystack(payload)

    if kind == "url_contains":
        met = str(value or "").lower() in str(payload.get("final_url") or payload.get("url") or "").lower()
        return {"kind": kind, "met": met, "reason": "url_contains" if met else "url_missing_value"}
    if kind == "title_contains":
        met = str(value or "").lower() in str(payload.get("title") or "").lower()
        return {"kind": kind, "met": met, "reason": "title_contains" if met else "title_missing_value"}
    if kind == "text_contains":
        met = str(value or "").lower() in haystack
        return {"kind": kind, "met": met, "reason": "text_contains" if met else "text_missing_value"}
    if kind == "field_equals":
        observed = _get_path(payload, field)
        met = str(observed) == str(value)
        return {"kind": kind, "met": met, "reason": "field_equals" if met else "field_not_equal", "observed": observed, "field": field}
    if kind == "button_enabled":
        observed = _get_path(payload, field) if field else None
        met = bool(observed) is bool(value)
        return {"kind": kind, "met": met, "reason": "button_state_matches" if met else "button_state_mismatch", "field": field, "observed": observed}
    if kind == "row_present":
        rows = _get_path(payload, field) if field else _get_path(payload, "dom_evidence.rows")
        if isinstance(rows, list):
            met = any(str(value or "").lower() in str(item).lower() for item in rows)
        else:
            met = str(value or "").lower() in haystack
        return {"kind": kind, "met": met, "reason": "row_present" if met else "row_missing"}
    if kind == "modal_present":
        modals = _get_path(payload, field) if field else _get_path(payload, "dom_evidence.modals")
        met = any(str(value or "").lower() in str(item).lower() for item in (modals or []))
        return {"kind": kind, "met": met, "reason": "modal_present" if met else "modal_missing"}
    if kind == "modal_absent":
        modals = _get_path(payload, field) if field else _get_path(payload, "dom_evidence.modals")
        met = not any(str(value or "").lower() in str(item).lower() for item in (modals or []))
        return {"kind": kind, "met": met, "reason": "modal_absent" if met else "modal_still_present"}
    if kind == "artifact_exists":
        path = Path(str(value or ""))
        if not path.is_absolute() and artifact_dir:
            path = Path(artifact_dir) / path
        met = path.exists()
        return {"kind": kind, "met": met, "reason": "artifact_exists" if met else "artifact_missing", "path": str(path)}
    if kind == "download_completed":
        met, reason = _check_download(payload, value, artifact_dir)
        return {"kind": kind, "met": met, "reason": reason}
    return {"kind": kind or "unknown", "met": False, "reason": "unsupported_criterion"}


def evaluate_success_criteria(
    payload: dict[str, Any],
    criteria: str | dict[str, Any] | None,
    *,
    artifact_dir: str | Path | None = None,
) -> dict[str, Any]:
    if criteria is None:
        return {"checked": False, "met": bool(payload.get("ok")), "reason": "no_success_criteria", "checks": []}
    if isinstance(criteria, str):
        text = criteria.strip()
        if not text:
            return {"checked": False, "met": bool(payload.get("ok")), "reason": "no_success_criteria", "checks": []}
        met = text.lower() in _text_haystack(payload)
        return {
            "checked": True,
            "met": met,
            "reason": "matched_text_criteria" if met else "text_criteria_not_found",
            "criteria": text,
            "checks": [{"kind": "text_contains", "met": met, "reason": "text_contains" if met else "text_missing_value"}],
        }

    rows = dict(criteria or {})
    if "all_of" in rows:
        checks = [evaluate_success_criteria(payload, item, artifact_dir=artifact_dir) for item in rows.get("all_of") or []]
        met = all(bool(item.get("met")) for item in checks)
        return {"checked": True, "met": met, "reason": "all_of_met" if met else "all_of_failed", "checks": checks, "criteria": rows}
    if "any_of" in rows:
        checks = [evaluate_success_criteria(payload, item, artifact_dir=artifact_dir) for item in rows.get("any_of") or []]
        met = any(bool(item.get("met")) for item in checks)
        return {"checked": True, "met": met, "reason": "any_of_met" if met else "any_of_failed", "checks": checks, "criteria": rows}

    leaf = _evaluate_leaf(payload, rows, artifact_dir)
    return {"checked": True, "met": bool(leaf.get("met")), "reason": str(leaf.get("reason") or ""), "checks": [leaf], "criteria": rows}


def plain_english_verdict(verdict: dict[str, Any]) -> str:
    if not verdict.get("checked"):
        return "No structured success criteria were checked."
    if verdict.get("met"):
        return f"Verification passed: {verdict.get('reason') or 'criteria met'}."
    return f"Verification failed: {verdict.get('reason') or 'criteria not met'}."
