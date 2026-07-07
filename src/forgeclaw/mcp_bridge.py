"""ForgeClaw access bridge for the Aegis MCP tool registry."""

from __future__ import annotations

import importlib
import json
from typing import Any


def _tool_registry_class():
    try:
        module = importlib.import_module("src.mcp.tool_registry")
        return getattr(module, "ToolRegistry")
    except Exception:
        return None


def list_tools(*, enabled_only: bool = True) -> list[dict[str, Any]]:
    ToolRegistry = _tool_registry_class()
    if ToolRegistry is None:
        return []
    tools = [dict(item) for item in ToolRegistry.lightweight_specs()]
    if enabled_only:
        tools = [item for item in tools if bool(item.get("enabled"))]
    tools.sort(key=lambda item: str(item.get("name") or ""))
    return tools


def tool_names(*, enabled_only: bool = True) -> list[str]:
    return [str(item.get("name") or "") for item in list_tools(enabled_only=enabled_only) if str(item.get("name") or "")]


def capability_snapshot() -> dict[str, Any]:
    tools = list_tools(enabled_only=True)
    by_mode: dict[str, int] = {}
    mutating: list[str] = []
    read_only: list[str] = []
    for tool in tools:
        mode = str(tool.get("mode") or "unknown")
        by_mode[mode] = by_mode.get(mode, 0) + 1
        name = str(tool.get("name") or "")
        if not name:
            continue
        if bool(tool.get("mutates")):
            mutating.append(name)
        else:
            read_only.append(name)
    return {
        "ok": True,
        "tool_count": len(tools),
        "by_mode": dict(sorted(by_mode.items())),
        "tool_names": [str(item.get("name") or "") for item in tools],
        "mutating_tool_names": mutating,
        "read_only_tool_names": read_only,
        "visual_operator_tools": [name for name in tool_names() if name.startswith("forgeclaw_visual_")],
    }


def _coerce_payload(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except Exception:
            return {"value": raw}
        return dict(parsed) if isinstance(parsed, dict) else {"value": parsed}
    return {"value": raw}


def dispatch_tool(tool_name: str, payload: dict[str, Any] | str | None = None) -> dict[str, Any]:
    name = str(tool_name or "").strip()
    if not name:
        return {"ok": False, "status": 400, "error": "mcp_tool_name_required"}
    if name == "forgeclaw_mcp_dispatch":
        return {"ok": False, "status": 400, "error": "recursive_mcp_dispatch_blocked", "tool": name}

    ToolRegistry = _tool_registry_class()
    if ToolRegistry is None:
        return {
            "ok": False,
            "status": 503,
            "error": "mcp_registry_unavailable",
            "tool": name,
            "detail": "No MCP registry is installed; run without mcp_tool actions or provide an integration adapter.",
        }

    tools = {str(item.get("name") or ""): item for item in list_tools(enabled_only=True)}
    spec = tools.get(name)
    if not spec:
        return {
            "ok": False,
            "status": 404,
            "error": "mcp_tool_not_registered_for_forgeclaw",
            "tool": name,
            "available_tool_count": len(tools),
        }

    result = ToolRegistry().dispatch(name, _coerce_payload(payload))
    if isinstance(result, dict):
        out = dict(result)
    else:
        out = {"ok": True, "result": result}
    out.setdefault("mcp_tool", name)
    out.setdefault("forgeclaw_mcp_bridge", True)
    out.setdefault("mutates", bool(spec.get("mutates")))
    out.setdefault("mode", str(spec.get("mode") or ""))
    return out
