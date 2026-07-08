"""ForgeClaw public package surface.

FC0: contracts, policy, state schemas, and artifact layout.
Subsequent phases add perception (FC1), planning (FC2), actuation (FC3),
verification + recovery (FC4), orchestration (FC5), registry wiring (FC6),
and E2E benchmarking (FC7).
"""

from .hardware import HardwareSnapshot, detect_hardware_snapshot
from .replay import ReplayAnchor, ReplayPlan, ReplayStep, load_replay_plan, run_replay_plan

__all__ = [
    "HardwareSnapshot",
    "ReplayAnchor",
    "ReplayPlan",
    "ReplayStep",
    "detect_hardware_snapshot",
    "load_replay_plan",
    "run_replay_plan",
]
