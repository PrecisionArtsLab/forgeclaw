"""ForgeClaw-local auth helpers for optional control services.

The public package should not require Aegis imports just to build headers for a
local VM-control HTTP endpoint. When ForgeClaw is embedded in Aegis, the same
environment token names remain compatible.
"""

from __future__ import annotations

import os


def forgeclaw_auth_headers(*, include_json: bool = False) -> dict[str, str]:
    headers: dict[str, str] = {}
    token = (
        os.getenv("FORGECLAW_LOCAL_TOKEN")
        or os.getenv("AEGIS_LOCAL_TOKEN")
        or os.getenv("SKY_LOCAL_TOKEN")
        or ""
    ).strip()
    if token:
        headers["X-Aegis-Token"] = token
        headers["X-ForgeClaw-Token"] = token
    if include_json:
        headers["Content-Type"] = "application/json"
    return headers
