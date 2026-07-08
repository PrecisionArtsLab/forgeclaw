"""ForgeClaw execution-surface contract.

ForgeClaw supports both VM and native desktop control through explicit surface
selection. Native desktop control remains an elevated-risk mode, but it must be
explicit and auditable.
"""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass, asdict
from typing import Any


VM_GUEST = "vm_guest"
NATIVE = "native"
CONTRACT_ONLY = "contract_only"
UNKNOWN = "unknown"

_NATIVE_ALIASES = {"native", "desktop_host", "host", "native_desktop"}
_VM_ALIASES = {"vm", "vm_guest", "guest", "aegis_vm"}
_CONTRACT_ALIASES = {"contract_only", "dry_run", "test"}


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def normalize_surface(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        return VM_GUEST
    if raw in _VM_ALIASES:
        return VM_GUEST
    if raw in _NATIVE_ALIASES:
        return NATIVE
    if raw in _CONTRACT_ALIASES:
        return CONTRACT_ONLY
    return UNKNOWN


@dataclass(frozen=True)
class SurfaceContract:
    surface: str
    native_mode_enabled: bool
    vm_mode_enabled: bool
    operator_approved_native: bool
    host_name: str
    display_target: str
    risk_level: str
    failure_class: str = ""
    failure_detail: str = ""

    @property
    def ok(self) -> bool:
        return not self.failure_class

    @property
    def guest_only(self) -> bool:
        return self.surface == VM_GUEST

    @property
    def host_input(self) -> bool:
        return self.surface == NATIVE

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["ok"] = self.ok
        data["guest_only"] = self.guest_only
        data["host_input"] = self.host_input
        return data


def resolve_surface_contract(
    requested_surface: Any = None,
    *,
    allow_native: bool | None = None,
    operator_approved_native: bool | None = None,
) -> SurfaceContract:
    """Resolve and validate the surface for one ForgeClaw run/action.

    Native desktop activation can come from either the public contract
    (`FORGECLAW_SURFACE=native` + `FORGECLAW_ALLOW_NATIVE=1`) or the older
    Aegis host-input flags used by existing internal routes.
    """

    requested = requested_surface
    if requested is None or not str(requested).strip():
        requested = os.getenv("FORGECLAW_SURFACE") or VM_GUEST
    surface = normalize_surface(requested)
    host_name = os.getenv("FORGECLAW_HOST_LABEL") or socket.gethostname()
    display_target = os.getenv("FORGECLAW_DISPLAY_TARGET") or ("primary_desktop" if surface == NATIVE else "vm_guest")

    env_native_requested = normalize_surface(os.getenv("FORGECLAW_SURFACE")) == NATIVE
    public_native_allowed = env_native_requested and _truthy(os.getenv("FORGECLAW_ALLOW_NATIVE"))
    legacy_native_allowed = _truthy(os.getenv("FORGECLAW_ALLOW_HOST_INPUT")) and _truthy(os.getenv("FORGECLAW_NATIVE_DESKTOP_CONTROL"))
    native_allowed = bool(allow_native) or public_native_allowed or legacy_native_allowed
    operator_ok = bool(operator_approved_native) or native_allowed

    if surface == UNKNOWN:
        return SurfaceContract(
            surface=UNKNOWN,
            native_mode_enabled=False,
            vm_mode_enabled=False,
            operator_approved_native=False,
            host_name=host_name,
            display_target=display_target,
            risk_level="unknown",
            failure_class="surface_unknown",
            failure_detail="ForgeClaw could not prove whether the target is a VM guest or native desktop.",
        )

    if surface == NATIVE and not native_allowed:
        return SurfaceContract(
            surface=NATIVE,
            native_mode_enabled=False,
            vm_mode_enabled=False,
            operator_approved_native=False,
            host_name=host_name,
            display_target=display_target,
            risk_level="elevated",
            failure_class="native_desktop_blocked",
            failure_detail="Native desktop control requires FORGECLAW_SURFACE=native and FORGECLAW_ALLOW_NATIVE=1, or the legacy host-input policy flags.",
        )

    return SurfaceContract(
        surface=surface,
        native_mode_enabled=surface == NATIVE and native_allowed,
        vm_mode_enabled=surface == VM_GUEST,
        operator_approved_native=surface == NATIVE and operator_ok,
        host_name=host_name,
        display_target=display_target,
        risk_level="elevated" if surface == NATIVE else ("none" if surface == CONTRACT_ONLY else "controlled"),
    )
