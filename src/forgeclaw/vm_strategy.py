"""VM-specific ForgeClaw reasoning and recovery rules.

This module captures the operational lessons from guest-only VM work:

* Prefer deterministic keyboard/terminal/config paths before pixel retries.
* Treat vision clicks as bounded fallbacks, not an infinite control loop.
* Classify common VM/VS Code blockers into explicit recovery actions.
* Keep all actions on the vm_guest lane; never fall back to host input.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import os
import re
import shlex
from typing import Any, Iterable, Optional

from .contracts import PerceiveResult, StepPlan
from .state import ActionKind, ClawStep


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


SHELL_TEXT_HAZARDS = frozenset("{}+|&;<>$`'\"\\")


@dataclass
class VMStrategyDecision:
    """A deterministic next action chosen from VM observation context."""

    reason: str
    plan: Optional[StepPlan] = None
    notes: list[str] = field(default_factory=list)
    fail_closed: bool = False

    @property
    def has_plan(self) -> bool:
        return self.plan is not None


@dataclass
class VMStrategyState:
    """Small rolling state for one ForgeClaw VM run."""

    failed_signatures: dict[str, int] = field(default_factory=dict)
    last_recovery_reason: str = ""

    def note_failed_plan(self, plan: StepPlan, error: str = "") -> int:
        sig = action_signature(plan, error=error)
        self.failed_signatures[sig] = int(self.failed_signatures.get(sig, 0)) + 1
        return self.failed_signatures[sig]

    def attempts_for(self, plan: StepPlan, error: str = "") -> int:
        return int(self.failed_signatures.get(action_signature(plan, error=error), 0))


def action_signature(plan: StepPlan, error: str = "") -> str:
    action = plan.action.value if plan.action else "none"
    coords = plan.target_coords or {}
    return "|".join(
        [
            action,
            str(plan.target_key or ""),
            str(plan.value or plan.command or plan.paste_content or ""),
            str(coords.get("x", "")),
            str(coords.get("y", "")),
            str(error or ""),
        ]
    )


def shell_text_has_hazards(text: str) -> bool:
    """True when text must be sent as literal text, not sequence/hotkey syntax."""
    return any(ch in SHELL_TEXT_HAZARDS for ch in str(text or ""))


def observation_text(perceive_result: PerceiveResult) -> str:
    parts: list[str] = [perceive_result.ocr_text or ""]
    parts.extend(str(v) for v in (perceive_result.state_keys or {}).values())
    for el in perceive_result.elements or []:
        parts.append(str(el.label or ""))
    return "\n".join(parts).lower()


def _goal_mentions_vscode(goal: str) -> bool:
    g = str(goal or "").lower()
    return any(tok in g for tok in ("vs code", "vscode", "codex", "forge"))


def _goal_mentions_codex(goal: str) -> bool:
    g = str(goal or "").lower()
    return "codex" in g


def _goal_mentions_forge(goal: str) -> bool:
    g = str(goal or "").lower()
    return "forge" in g


def _goal_extract_url(goal: str) -> str:
    g = str(goal or "").strip()
    if not g:
        return ""
    m = re.search(r"(https?://[^\s\]\)>'\"]+)", g, flags=re.I)
    return str(m.group(1) if m else "").strip()


def _goal_extract_stock_quote_url(goal: str) -> str:
    g = str(goal or "").strip().lower()
    if not g or not any(tok in g for tok in ("stock", "quote", "ticker", "trading site")):
        return ""
    ticker = ""
    for candidate in re.findall(r"\b([A-Z]{1,5})\b", str(goal or "")):
        token = str(candidate or "").strip().upper()
        if token and token not in {"VM", "URL", "HTTP", "HTTPS", "GPU", "CPU"}:
            ticker = token
            break
    if not ticker:
        return ""
    if "google finance" in g:
        return f"https://www.google.com/finance/quote/{ticker}:NASDAQ"
    if "yahoo" in g:
        return f"https://finance.yahoo.com/quote/{ticker}/"
    return f"https://www.cnbc.com/quotes/{ticker}"


def _goal_extract_configured_url_shortcut(goal: str) -> str:
    """Resolve optional public-safe keyword=url shortcuts from env.

    Format: FORGECLAW_VM_URL_SHORTCUTS="docs=https://example.test;demo=https://demo.test"
    """
    g = str(goal or "").strip().lower()
    shortcuts = str(os.getenv("FORGECLAW_VM_URL_SHORTCUTS", "") or "").strip()
    if not g or not shortcuts:
        return ""
    for row in shortcuts.split(";"):
        key, sep, url = row.partition("=")
        if sep and key.strip().lower() in g and url.strip().lower().startswith(("http://", "https://")):
            return url.strip()
    return ""


def _goal_extract_navigable_url(goal: str) -> str:
    explicit = _goal_extract_url(goal)
    if explicit:
        return explicit
    return _goal_extract_stock_quote_url(goal) or _goal_extract_configured_url_shortcut(goal)


def _vm_browser_launch_command(url: str) -> str:
    safe_url = shlex.quote(str(url or "").strip())
    lower_url = str(url or "").strip().lower()
    chrome_profile_dir = shlex.quote(
        str(os.getenv("AEGIS_VM_BROWSER_PROFILE_DIR", "/root/.config/google-chrome") or "/root/.config/google-chrome").strip()
        or "/root/.config/google-chrome"
    )
    chromium_profile_dir = shlex.quote(
        str(os.getenv("AEGIS_VM_CHROMIUM_PROFILE_DIR", "/root/.config/chromium") or "/root/.config/chromium").strip()
        or "/root/.config/chromium"
    )
    vm_cdp_port = int(str(os.getenv("AEGIS_VM_BROWSER_CDP_PORT", "9222") or "9222").strip() or "9222")
    profile_match = str(os.getenv("FORGECLAW_VM_BROWSER_PROFILE_URL_MATCH", "") or "").strip().lower()
    if profile_match and profile_match in lower_url:
        profile_dir = shlex.quote(
            str(os.getenv("FORGECLAW_VM_BROWSER_PROFILE_DIR", "/root/.config/google-chrome") or "/root/.config/google-chrome").strip()
            or "/root/.config/google-chrome"
        )
        cdp_port = int(str(os.getenv("FORGECLAW_VM_BROWSER_PROFILE_CDP_PORT", "9222") or "9222").strip() or "9222")
        return (
            "sh -lc "
            f"\"pkill google-chrome-stable >/dev/null 2>&1 || true; "
            f"pkill google-chrome >/dev/null 2>&1 || true; "
            f"pkill chromium >/dev/null 2>&1 || true; "
            f"pkill chromium-browser >/dev/null 2>&1 || true; "
            f"sleep 1; "
            f"if command -v aegis-vm-chrome >/dev/null 2>&1; then setsid aegis-vm-chrome --no-sandbox --disable-dev-shm-usage --no-first-run --no-default-browser-check --remote-debugging-address=127.0.0.1 --remote-debugging-port={cdp_port} --user-data-dir={profile_dir} --new-window {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & "
            f"elif command -v google-chrome >/dev/null 2>&1; then setsid google-chrome --no-sandbox --disable-dev-shm-usage --no-first-run --no-default-browser-check --remote-debugging-address=127.0.0.1 --remote-debugging-port={cdp_port} --user-data-dir={profile_dir} --new-window {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & "
            f"elif command -v chromium-browser >/dev/null 2>&1; then setsid chromium-browser --no-sandbox --disable-dev-shm-usage --no-first-run --no-default-browser-check --remote-debugging-address=127.0.0.1 --remote-debugging-port={cdp_port} --user-data-dir={profile_dir} --new-window {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & "
            f"elif command -v chromium >/dev/null 2>&1; then setsid chromium --no-sandbox --disable-dev-shm-usage --no-first-run --no-default-browser-check --remote-debugging-address=127.0.0.1 --remote-debugging-port={cdp_port} --user-data-dir={profile_dir} --new-window {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & "
            f"else xdg-open {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & fi; "
            f"sleep 4; exit 0\""
        )
    return (
        "sh -lc "
        f"\"pkill google-chrome-stable >/dev/null 2>&1 || true; "
        f"pkill google-chrome >/dev/null 2>&1 || true; "
        f"pkill chromium-browser >/dev/null 2>&1 || true; "
        f"pkill chromium >/dev/null 2>&1 || true; "
        f"pkill firefox >/dev/null 2>&1 || true; "
        f"sleep 1; "
        f"if command -v aegis-vm-chrome >/dev/null 2>&1; then setsid aegis-vm-chrome --no-sandbox --disable-dev-shm-usage --no-first-run --no-default-browser-check --remote-debugging-address=127.0.0.1 --remote-debugging-port={vm_cdp_port} --user-data-dir={chrome_profile_dir} --new-window {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & "
        f"elif command -v google-chrome >/dev/null 2>&1; then setsid google-chrome --no-sandbox --disable-dev-shm-usage --no-first-run --no-default-browser-check --remote-debugging-address=127.0.0.1 --remote-debugging-port={vm_cdp_port} --user-data-dir={chrome_profile_dir} --new-window {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & "
        f"elif command -v chromium-browser >/dev/null 2>&1; then setsid chromium-browser --no-sandbox --disable-dev-shm-usage --no-first-run --no-default-browser-check --remote-debugging-address=127.0.0.1 --remote-debugging-port={vm_cdp_port} --user-data-dir={chromium_profile_dir} --new-window {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & "
        f"elif command -v chromium >/dev/null 2>&1; then setsid chromium --no-sandbox --disable-dev-shm-usage --no-first-run --no-default-browser-check --remote-debugging-address=127.0.0.1 --remote-debugging-port={vm_cdp_port} --user-data-dir={chromium_profile_dir} --new-window {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & "
        f"elif command -v firefox >/dev/null 2>&1; then setsid firefox --new-instance {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & "
        f"else xdg-open {safe_url} >/tmp/aegis_browser_launch.log 2>&1 & fi; "
        f"sleep 4; exit 0\""
    )


def _goal_extract_terminal_command(goal: str) -> str:
    g = str(goal or "").strip()
    if not g:
        return ""
    m = re.search(r"\btype\s+(.+?)\s+and\s+press\s+enter\b", g, flags=re.I | re.S)
    if m:
        return str(m.group(1) or "").strip()
    m = re.search(r"\brun\s+command\s+(.+?)\b(?:and\s+press\s+enter|$)", g, flags=re.I | re.S)
    if m:
        return str(m.group(1) or "").strip()
    m = re.search(r"\b(echo\s+[A-Za-z0-9_:\\.-]+)\b", g, flags=re.I)
    if m:
        return str(m.group(1) or "").strip()
    return ""


def _vm_host_vscode_url() -> str:
    # In VM guest sessions, 127.0.0.1 points to the guest itself, not Aegis host.
    return "http://host.docker.internal:9001/vscode/"


def classify_observation(perceive_result: PerceiveResult) -> set[str]:
    """Classify known recoverable VM states from screenshot/OCR/state evidence."""
    text = observation_text(perceive_result)
    classes: set[str] = set()
    if "do you trust the authors" in text:
        classes.add("vscode_workspace_trust_modal")
    if "window terminated unexpectedly" in text or "reopen the window" in text:
        classes.add("vscode_restore_modal")
    if "search files by name" in text and ">" not in text:
        classes.add("vscode_quick_open")
    if "claude code" in text and "how do you want to log in" in text:
        classes.add("claude_code_login_required")
    if "this site can't be reached" in text and ("127.0.0.1:9001" in text or "localhost:9001" in text):
        classes.add("vscode_loopback_unreachable")
    if (
        str((perceive_result.state_keys or {}).get("vm_overlay_only") or "").lower() == "true"
        or "live - port 6080" in text
        or "live — port 6080" in text
    ):
        classes.add("vm_overlay_only")
    if "root@" in text or ":/root#" in text:
        classes.add("root_terminal_ready")
    if str((perceive_result.state_keys or {}).get("execution_surface") or "").lower() == "vm_guest":
        classes.add("vm_guest_surface")
    return classes


def _new_plan(
    step: ClawStep,
    action: ActionKind,
    *,
    value: str = "",
    command: str = "",
    rationale: str = "",
) -> StepPlan:
    return StepPlan(
        step_id=step.step_id,
        session_id=step.session_id,
        planned_utc=_iso_now(),
        action=action,
        value=value or None,
        command=command or None,
        rationale=rationale,
    )


def _terminal_settings_command() -> str:
    # Use printf octal braces because ForgeClaw sequence syntax treats {...}
    # as key names. This is safe for sequence mode and shell-visible as JSON.
    return (
        "printf '\\173\"security.workspace.trust.enabled\": false, "
        "\"workbench.startupEditor\": \"none\"\\175\\n' "
        "> /root/.vscode-root/User/settings.json"
    )


def deterministic_pre_plan(
    *,
    step: ClawStep,
    perceive_result: PerceiveResult,
    goal: str,
    strategy_state: VMStrategyState,
) -> VMStrategyDecision:
    """Return a deterministic plan before invoking vision/planner fallbacks."""
    classes = classify_observation(perceive_result)
    goal_l = str(goal or "").lower()
    goal_url = _goal_extract_navigable_url(goal)
    terminal_cmd = _goal_extract_terminal_command(goal)

    if "claude_code_login_required" in classes:
        return VMStrategyDecision(
            reason="claude_code_login_required",
            fail_closed=True,
            notes=["Claude Code is installed/open, but auth must be completed interactively or via provider config."],
        )

    if "vscode_loopback_unreachable" in classes and _goal_mentions_vscode(goal_l):
        plan = _new_plan(
            step,
            ActionKind.KEYPRESS,
            value=f"{{ctrl+l}}{_vm_host_vscode_url()}{{enter}}",
            rationale="VM strategy: rewrite VS Code loopback URL to host.docker.internal inside guest.",
        )
        return VMStrategyDecision("vscode_loopback_rewrite_host_docker_internal", plan=plan)

    if "vm_guest_surface" in classes and goal_url:
        phase = int(strategy_state.failed_signatures.get(f"url_nav_phase|{goal_url}", 0))
        if phase <= 0:
            strategy_state.failed_signatures[f"url_nav_phase|{goal_url}"] = 1
            plan = _new_plan(
                step,
                ActionKind.BROWSER_NAVIGATE,
                value=goal_url,
                rationale="VM strategy: launch guest browser directly on requested URL using VM-native command execution.",
            )
            plan.url = goal_url
            plan.command = _vm_browser_launch_command(goal_url)
            return VMStrategyDecision("vm_url_launch_browser", plan=plan)
        if phase == 1:
            strategy_state.failed_signatures[f"url_nav_phase|{goal_url}"] = 2
            plan = _new_plan(
                step,
                ActionKind.KEYPRESS,
                value="ctrl+l",
                rationale="VM strategy: focus browser location bar after direct launch so URL is readable for verification.",
            )
            return VMStrategyDecision("vm_url_focus_location_bar", plan=plan)
        if phase == 2:
            strategy_state.failed_signatures[f"url_nav_phase|{goal_url}"] = 3
            plan = _new_plan(
                step,
                ActionKind.CLIPBOARD_PASTE,
                value=goal_url,
                rationale="VM strategy: paste requested URL exactly to avoid VM keyboard-layout punctuation drift.",
            )
            plan.paste_content = goal_url
            return VMStrategyDecision("vm_url_paste_text", plan=plan)
        if phase == 3:
            strategy_state.failed_signatures[f"url_nav_phase|{goal_url}"] = 4
            plan = _new_plan(
                step,
                ActionKind.KEYPRESS,
                value="enter",
                rationale="VM strategy: submit location bar navigation.",
            )
            return VMStrategyDecision("vm_url_submit_navigation", plan=plan)
        if phase == 4 and "vm_overlay_only" in classes:
            strategy_state.failed_signatures[f"url_nav_phase|{goal_url}"] = 5
            plan = _new_plan(
                step,
                ActionKind.BROWSER_NAVIGATE,
                value=goal_url,
                rationale="VM strategy: overlay-only persisted; relaunch browser on the target URL before one bounded retry.",
            )
            plan.url = goal_url
            plan.command = _vm_browser_launch_command(goal_url)
            return VMStrategyDecision("vm_url_reopen_browser_window", plan=plan)
        if phase == 5 and "vm_overlay_only" in classes:
            strategy_state.failed_signatures[f"url_nav_phase|{goal_url}"] = 6
            plan = _new_plan(
                step,
                ActionKind.KEYPRESS,
                value="ctrl+l",
                rationale="VM strategy: retry location bar focus after browser reopen.",
            )
            return VMStrategyDecision("vm_url_retry_focus_location_bar", plan=plan)
        if phase == 6 and "vm_overlay_only" in classes:
            strategy_state.failed_signatures[f"url_nav_phase|{goal_url}"] = 7
            plan = _new_plan(
                step,
                ActionKind.CLIPBOARD_PASTE,
                value=goal_url,
                rationale="VM strategy: bounded URL retry paste after browser relaunch.",
            )
            plan.paste_content = goal_url
            return VMStrategyDecision("vm_url_retry_paste_text", plan=plan)
        if phase == 7 and "vm_overlay_only" in classes:
            strategy_state.failed_signatures[f"url_nav_phase|{goal_url}"] = 8
            plan = _new_plan(
                step,
                ActionKind.KEYPRESS,
                value="enter",
                rationale="VM strategy: bounded URL retry submit after browser reopen.",
            )
            return VMStrategyDecision("vm_url_retry_submit_navigation", plan=plan)
        if phase >= 8 and "vm_overlay_only" in classes:
            return VMStrategyDecision(
                "vm_url_navigation_unverified_overlay_only",
                fail_closed=True,
                notes=[
                    "URL navigation sequence ran, but VM still reports overlay-only/disconnected view.",
                    "Stop before falling back to unsupported OCR click actions.",
                ],
            )

    if terminal_cmd:
        phase_key = f"terminal_cmd_phase|{terminal_cmd}"
        phase = int(strategy_state.failed_signatures.get(phase_key, 0))
        if "root_terminal_ready" not in classes and phase <= 0:
            strategy_state.failed_signatures[phase_key] = 1
            plan = _new_plan(
                step,
                ActionKind.KEYPRESS,
                value="alt+tab",
                rationale="VM strategy: focus terminal window before deterministic terminal command.",
            )
            return VMStrategyDecision("vm_terminal_focus_window", plan=plan)
        if phase <= 1:
            strategy_state.failed_signatures[phase_key] = 2
            plan = _new_plan(
                step,
                ActionKind.TERMINAL_COMMAND,
                command=terminal_cmd,
                rationale="VM strategy: execute deterministic terminal command in guest terminal.",
            )
            return VMStrategyDecision("vm_terminal_command_execute", plan=plan)

    if "vm_overlay_only" in classes and _goal_mentions_vscode(goal_l):
        plan = _new_plan(
            step,
            ActionKind.KEYPRESS,
            value="ctrl+shift+p",
            rationale="VM strategy: overlay-only view detected; open command palette via deterministic key chord.",
        )
        return VMStrategyDecision("vm_overlay_only_open_command_palette", plan=plan)

    if "vscode_restore_modal" in classes:
        plan = _new_plan(
            step,
            ActionKind.KEYPRESS,
            value="{tab}{enter}",
            rationale="VM strategy: activate VS Code restore modal Reopen via keyboard.",
        )
        return VMStrategyDecision("vscode_restore_modal_keyboard_reopen", plan=plan)

    if "vscode_workspace_trust_modal" in classes:
        # The click path was unreliable in VNC. If the goal is VS Code/Claude work,
        # route through terminal/config fallback after one keyboard attempt.
        if any(token in goal_l for token in ("vs code", "vscode", "claude code", "workspace trust")):
            plan = _new_plan(
                step,
                ActionKind.KEYPRESS,
                value="alt+tab",
                rationale="VM strategy: workspace-trust modal detected; switch to terminal for settings fallback.",
            )
            return VMStrategyDecision("vscode_workspace_trust_switch_to_terminal", plan=plan)

    if "vscode_quick_open" in classes and any(token in goal_l for token in ("claude", "command palette", "open in new tab")):
        plan = _new_plan(
            step,
            ActionKind.KEYPRESS,
            value=">Claude Code: Open in New Tab{enter}",
            rationale="VM strategy: Quick Open is active; prefix > to run VS Code command.",
        )
        return VMStrategyDecision("vscode_quick_open_command_mode", plan=plan)

    if "vscode_quick_open" in classes and _goal_mentions_codex(goal_l):
        plan = _new_plan(
            step,
            ActionKind.KEYPRESS,
            value=">Codex: New Chat{enter}",
            rationale="VM strategy: Quick Open is active; launch Codex panel command deterministically.",
        )
        return VMStrategyDecision("vscode_quick_open_codex_command", plan=plan)

    if "vscode_quick_open" in classes and _goal_mentions_forge(goal_l):
        plan = _new_plan(
            step,
            ActionKind.KEYPRESS,
            value=">Forge{enter}",
            rationale="VM strategy: Quick Open is active; filter to Forge command set and execute first result.",
        )
        return VMStrategyDecision("vscode_quick_open_forge_command", plan=plan)

    return VMStrategyDecision("no_deterministic_pre_plan")


def recovery_after_failure(
    *,
    step: ClawStep,
    perceive_result: PerceiveResult,
    failed_plan: StepPlan,
    error: str,
    strategy_state: VMStrategyState,
) -> VMStrategyDecision:
    """Choose a bounded recovery after an action failure/no-change verify."""
    attempts = strategy_state.note_failed_plan(failed_plan, error=error)
    classes = classify_observation(perceive_result)

    if failed_plan.action in {ActionKind.CLICK, ActionKind.FIND_AND_CLICK} and attempts >= 1:
        if "vscode_workspace_trust_modal" in classes:
            plan = _new_plan(
                step,
                ActionKind.KEYPRESS,
                value="alt+tab",
                rationale="VM strategy: trust-modal click failed; switch to terminal for config fallback.",
            )
            return VMStrategyDecision("click_failed_switch_to_terminal", plan=plan)
        return VMStrategyDecision(
            "pixel_click_retry_budget_exhausted",
            fail_closed=True,
            notes=["Pixel click did not change VM state; use deterministic route or request a target-specific recovery."],
        )

    if failed_plan.action == ActionKind.TYPE_SLOW and shell_text_has_hazards(failed_plan.value or ""):
        return VMStrategyDecision(
            "literal_text_required",
            fail_closed=True,
            notes=["Text contains shell/control characters; use VM keyboard `text` mode or clipboard, not sequence mode."],
        )

    if (
        failed_plan.action == ActionKind.KEYPRESS
        and str(failed_plan.value or "").strip().lower() == "ctrl+shift+p"
        and attempts >= 3
    ):
        return VMStrategyDecision(
            "command_palette_retry_budget_exhausted",
            fail_closed=True,
            notes=[
                "Ctrl+Shift+P repeatedly failed in VM guest; stopping to avoid non-productive loops.",
                f"Last transport error: {str(error or 'unknown_transport_error')}",
                "Manual step required: run /forgeclaw/vm/connect, confirm VM console reports Live, then retry VS Code command-palette action.",
            ],
        )

    return VMStrategyDecision("no_recovery_available")


def build_vm_operator_context(
    *,
    goal: str,
    perceive_result: PerceiveResult,
    extra_notes: Iterable[str] = (),
) -> str:
    """Context block suitable for Aegis/Gemma-4 reasoning prompts."""
    classes = sorted(classify_observation(perceive_result))
    state = perceive_result.state_keys or {}
    lines = [
        "VM operator context:",
        f"goal={goal}",
        f"execution_surface={state.get('execution_surface', '')}",
        f"guest_only={state.get('guest_only', '')}",
        f"host_input={state.get('host_input', '')}",
        f"screenshot_path={perceive_result.screenshot_path or ''}",
        f"observation_classes={', '.join(classes) or 'none'}",
    ]
    lines.extend(str(note) for note in extra_notes if str(note).strip())
    return "\n".join(lines)
