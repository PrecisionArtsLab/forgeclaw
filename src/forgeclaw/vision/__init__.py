"""ForgeClaw Vision - local vision pipeline orchestration.

The active pipeline can be swapped at runtime via the router's swap() method
or the /forgeclaw/vision/swap API endpoint.
"""

from .schema import ScreenAnalysis, VisionElement, ActionTarget
from .config import VisionConfig
from .router import VisionRouter, get_router

__all__ = [
    "ScreenAnalysis",
    "VisionElement",
    "ActionTarget",
    "VisionConfig",
    "VisionRouter",
    "get_router",
]
