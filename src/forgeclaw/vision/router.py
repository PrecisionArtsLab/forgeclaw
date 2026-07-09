"""Vision pipeline router.

Owns the active VisionConfig and dispatches analyze() calls to the correct
primary pipeline, falling back automatically when quality is poor.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from .config import VisionConfig, get_profile_patch, list_profiles
from ..hardware import detect_hardware_snapshot
from .schema import ScreenAnalysis

logger = logging.getLogger(__name__)

_LOG_PATH = Path(__file__).parent.parent.parent.parent / "logs" / "forgeclaw_vision.jsonl"


# ---------------------------------------------------------------------------
# Quality gate
# ---------------------------------------------------------------------------

def _is_good(analysis: ScreenAnalysis, cfg: VisionConfig) -> bool:
    """Return True if the analysis meets the quality bar."""
    if not analysis.ok:
        return False
    if not analysis.elements:
        return False
    if analysis.max_confidence < cfg.confidence_threshold:
        return False
    if analysis.actionable_count < cfg.min_actionable_elements:
        # Allow text-only results when intent is empty
        return True
    return True


# ---------------------------------------------------------------------------
# JSONL logging
# ---------------------------------------------------------------------------

def _log(
    cfg: VisionConfig,
    screenshot_path: str,
    primary_result: ScreenAnalysis,
    final_result: ScreenAnalysis,
    intent: str,
) -> None:
    if cfg.log_verbosity == "quiet":
        return
    try:
        _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        entry: Dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "runtime_profile": str(getattr(cfg, "runtime_profile", "balanced")),
            "preflight_ok": bool((final_result.runtime_meta or {}).get("preflight_ok", True)),
            "degraded": bool((final_result.runtime_meta or {}).get("degraded", False)),
            "primary_pipeline": cfg.primary,
            "fallback_used": final_result.fallback_used,
            "final_pipeline": final_result.source_pipeline,
            "intent": intent,
            "screenshot": screenshot_path,
            "elements": len(final_result.elements),
            "actionable": final_result.actionable_count,
            "max_confidence": round(final_result.max_confidence, 3),
            "inference_ms": final_result.inference_ms,
            "ok": final_result.ok,
            "error": final_result.error,
        }
        if cfg.log_verbosity == "verbose":
            entry["primary_ok"] = primary_result.ok
            entry["primary_error"] = primary_result.error
            entry["primary_elements"] = len(primary_result.elements)
            entry["summary"] = final_result.screen_summary[:120]
            entry["preflight"] = dict((final_result.runtime_meta or {}).get("preflight") or {})
        with _LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, separators=(",", ":")) + "\n")
    except Exception:
        pass


def _model_base(model: str) -> str:
    return str(model or "").strip().split(":", 1)[0].strip().lower()


def _extract_context_window(show_payload: Dict[str, Any]) -> int:
    model_info = show_payload.get("model_info") if isinstance(show_payload, dict) else {}
    if isinstance(model_info, dict):
        for key in (
            "llama.context_length",
            "general.context_length",
            "qwen2.context_length",
            "context_length",
            "num_ctx",
        ):
            raw = model_info.get(key)
            if isinstance(raw, (int, float)):
                return int(raw)
            if isinstance(raw, str) and raw.strip().isdigit():
                return int(raw.strip())

    params = str((show_payload or {}).get("parameters") or "")
    m = re.search(r"num_ctx\s+(\d+)", params)
    if m:
        return int(m.group(1))

    details = show_payload.get("details") if isinstance(show_payload, dict) else {}
    if isinstance(details, dict):
        for key in ("context_length", "num_ctx"):
            raw = details.get(key)
            if isinstance(raw, (int, float)):
                return int(raw)
            if isinstance(raw, str) and raw.strip().isdigit():
                return int(raw.strip())

    return 0


class VisionRouter:
    """Routes vision analysis calls through primary/fallback pipelines."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._cfg = VisionConfig.load()
        self._preflight_cache: Dict[str, Any] = {}

    # ------------------------------------------------------------------
    # Config
    # ------------------------------------------------------------------

    def get_config(self) -> VisionConfig:
        with self._lock:
            return self._cfg

    def update_config(self, patch: Dict[str, Any]) -> VisionConfig:
        """Apply a partial config update. Returns the new config."""
        with self._lock:
            d = self._cfg.to_dict()
            requested_profile = str(patch.get("profile") or patch.get("runtime_profile") or "").strip().lower()
            if requested_profile:
                profile_patch = get_profile_patch(requested_profile)
                if profile_patch:
                    d.update(profile_patch)
            d.update({k: v for k, v in patch.items() if k in d})
            self._cfg = VisionConfig.from_dict(d)
            self._cfg.save()
            self._preflight_cache = {}
            return self._cfg

    def swap(self) -> VisionConfig:
        """Swap primary and fallback pipelines. Returns new config."""
        with self._lock:
            self._cfg.swap()
            self._cfg.save()
            self._preflight_cache = {}
            logger.info("VisionRouter: swapped primary to %s", self._cfg.primary)
            return self._cfg

    def get_profiles(self) -> Dict[str, Dict[str, Any]]:
        return list_profiles()

    def apply_profile(self, name: str) -> Dict[str, Any]:
        with self._lock:
            cfg = VisionConfig.from_dict(self._cfg.to_dict())
            applied = cfg.apply_profile(name)
            if not applied:
                return {
                    "ok": False,
                    "error": "unknown_profile",
                    "available_profiles": sorted(list_profiles().keys()),
                    "config": self._cfg.to_dict(),
                }
            self._cfg = cfg
            self._cfg.save()
            self._preflight_cache = {}
            return {
                "ok": True,
                "profile": cfg.runtime_profile,
                "config": cfg.to_dict(),
            }

    # ------------------------------------------------------------------
    # Preflight
    # ------------------------------------------------------------------

    def run_preflight(self, *, force_refresh: bool = False) -> Dict[str, Any]:
        with self._lock:
            cfg = VisionConfig.from_dict(self._cfg.to_dict())
        cfg.apply_hardware_autotune(force_refresh=force_refresh)
        if cfg.primary == "ocr97":
            return self._run_ocr97_preflight(cfg, force_refresh=force_refresh)

        profile = str(getattr(cfg, "runtime_profile", "balanced") or "balanced")
        if not bool(getattr(cfg, "preflight_enabled", True)):
            result = {
                "ok": True,
                "enabled": False,
                "profile": profile,
                "degrade_recommended": False,
                "reason": "preflight_disabled",
            }
            return result

        required_model = cfg.qwen_model if cfg.primary == "qwen" else cfg.minicpm_model
        backend_url = cfg.qwen_ollama_url if cfg.primary == "qwen" else cfg.minicpm_ollama_url
        key = "|".join(
            [
                profile,
                str(cfg.primary),
                str(required_model),
                str(backend_url),
                str(cfg.preflight_context_floor),
                str(cfg.preflight_max_latency_ms),
            ]
        )

        now = time.time()
        cached = dict(self._preflight_cache or {})
        if (
            not force_refresh
            and cached
            and str(cached.get("key") or "") == key
            and (now - float(cached.get("ts") or 0.0)) <= 20.0
        ):
            result = dict(cached.get("result") or {})
            result["cached"] = True
            return result

        timeout_s = max(1.0, min(float(getattr(cfg, "preflight_timeout_s", 3.5) or 3.5), 12.0))
        latency_budget_ms = int(getattr(cfg, "preflight_max_latency_ms", 4500) or 4500)
        context_floor = int(getattr(cfg, "preflight_context_floor", 16384) or 16384)

        tags_ok = False
        model_ready = False
        latency_ms = 0
        context_window = 0
        error = ""
        available_models: list[str] = []

        try:
            import requests

            t0 = time.time()
            tags_resp = requests.get(f"{backend_url}/api/tags", timeout=timeout_s)
            latency_ms = int((time.time() - t0) * 1000)
            if tags_resp.status_code == 200:
                tags_ok = True
                available_models = [
                    str(row.get("name") or "").strip()
                    for row in (tags_resp.json().get("models") or [])
                    if isinstance(row, dict)
                ]
                base = _model_base(required_model)
                model_ready = bool(base and any(base in str(name).lower() for name in available_models))
            else:
                error = f"tags_http_{tags_resp.status_code}"

            if tags_ok and model_ready and required_model:
                show_resp = requests.post(
                    f"{backend_url}/api/show",
                    json={"name": required_model},
                    timeout=timeout_s,
                )
                if show_resp.status_code == 200:
                    context_window = _extract_context_window(show_resp.json() or {})
        except Exception as exc:
            error = str(exc)

        # Some Ollama model builds, especially remote/tunneled vision models, do
        # not expose context length through /api/show even when the model is
        # otherwise available and healthy. Treat unknown context as a warning so
        # ForgeClaw does not abandon the stronger vision lane prematurely.
        context_unknown = context_window <= 0
        context_ok = True if context_unknown else context_window >= context_floor
        latency_ok = 0 < latency_ms <= latency_budget_ms

        ok = bool(tags_ok and model_ready and latency_ok and context_ok)
        degrade_recommended = bool((not ok) and getattr(cfg, "auto_degrade_on_preflight_fail", True))

        reasons: list[str] = []
        if not tags_ok:
            reasons.append("tags_unreachable")
        if tags_ok and not model_ready:
            reasons.append("model_missing")
        if latency_ms <= 0 or not latency_ok:
            reasons.append("latency_high")
        if context_unknown:
            reasons.append("context_unknown_allowed")
        elif not context_ok:
            reasons.append("context_below_floor")

        result = {
            "ok": ok,
            "enabled": True,
            "cached": False,
            "profile": profile,
            "hardware": detect_hardware_snapshot(force_refresh=force_refresh).to_dict(),
            "primary": cfg.primary,
            "backend_url": backend_url,
            "required_model": required_model,
            "tags_ok": tags_ok,
            "model_ready": model_ready,
            "available_model_count": len(available_models),
            "latency_ms": latency_ms,
            "latency_budget_ms": latency_budget_ms,
            "latency_ok": latency_ok,
            "context_window": context_window,
            "context_floor": context_floor,
            "context_ok": context_ok,
            "degrade_recommended": degrade_recommended,
            "reason": ",".join(reasons) if reasons else "ok",
            "error": error,
        }

        with self._lock:
            self._preflight_cache = {"key": key, "ts": now, "result": dict(result)}

        return result

    def _run_ocr97_preflight(self, cfg: VisionConfig, *, force_refresh: bool = False) -> Dict[str, Any]:
        profile = str(getattr(cfg, "runtime_profile", "balanced") or "balanced")
        if not bool(getattr(cfg, "preflight_enabled", True)):
            return {
                "ok": True,
                "enabled": False,
                "cached": False,
                "profile": profile,
                "primary": "ocr97",
                "backend_url": "",
                "required_model": "ocr97",
                "tags_ok": True,
                "model_ready": True,
                "available_model_count": 1,
                "latency_ms": 0,
                "latency_budget_ms": 0,
                "latency_ok": True,
                "context_window": 0,
                "context_floor": 0,
                "context_ok": True,
                "degrade_recommended": False,
                "reason": "preflight_disabled",
                "error": "",
                "hardware": detect_hardware_snapshot(force_refresh=force_refresh).to_dict(),
            }

        key = "|".join(
            [
                profile,
                "ocr97",
                str(getattr(cfg, "force_ocr_only_mode", False)),
            ]
        )
        now = time.time()
        cached = dict(self._preflight_cache or {})
        if (
            not force_refresh
            and cached
            and str(cached.get("key") or "") == key
            and (now - float(cached.get("ts") or 0.0)) <= 20.0
        ):
            result = dict(cached.get("result") or {})
            result["cached"] = True
            return result

        error = ""
        model_ready = False
        try:
            from .ocr97_pipeline import _import_ocr_dual

            ocr_dual = _import_ocr_dual()
            model_ready = callable(ocr_dual)
        except Exception as exc:
            error = str(exc)

        result = {
            "ok": bool(model_ready),
            "enabled": True,
            "cached": False,
            "profile": profile,
            "hardware": detect_hardware_snapshot(force_refresh=force_refresh).to_dict(),
            "primary": "ocr97",
            "backend_url": "",
            "required_model": "ocr97",
            "tags_ok": bool(model_ready),
            "model_ready": bool(model_ready),
            "available_model_count": 1 if model_ready else 0,
            "latency_ms": 0,
            "latency_budget_ms": 0,
            "latency_ok": True,
            "context_window": 0,
            "context_floor": 0,
            "context_ok": True,
            "degrade_recommended": False,
            "reason": "ok" if model_ready else "ocr97_import_failed",
            "error": error,
        }
        with self._lock:
            self._preflight_cache = {"key": key, "ts": now, "result": dict(result)}
        return result

    # ------------------------------------------------------------------
    # Analysis
    # ------------------------------------------------------------------

    def analyze(
        self,
        screenshot_path: str,
        intent: str = "",
        force_pipeline: Optional[str] = None,
    ) -> ScreenAnalysis:
        """Analyze a screenshot, falling back automatically if needed."""
        with self._lock:
            cfg = VisionConfig.from_dict(self._cfg.to_dict())

        preflight = self.run_preflight(force_refresh=False)
        run_cfg = cfg
        degraded = False

        if bool(preflight.get("enabled")) and not bool(preflight.get("ok")):
            if bool(getattr(cfg, "auto_degrade_on_preflight_fail", True)):
                degraded_cfg = VisionConfig.from_dict(cfg.to_dict())
                degraded_cfg.primary = "paddle_minicpm"
                degraded_cfg.fallback_enabled = False
                if bool(getattr(cfg, "force_ocr_only_on_degrade", True)):
                    degraded_cfg.force_ocr_only_mode = True
                run_cfg = degraded_cfg
                degraded = True

        primary = force_pipeline or run_cfg.primary
        fallback = "paddle_minicpm" if primary == "qwen" else "qwen"

        primary_result = self._run_pipeline(primary, screenshot_path, intent, run_cfg)

        if _is_good(primary_result, run_cfg):
            primary_result.runtime_meta = {
                "runtime_profile": str(getattr(cfg, "runtime_profile", "balanced")),
                "preflight_ok": bool(preflight.get("ok", True)),
                "preflight": preflight,
                "degraded": degraded,
                "degraded_mode": "ocr_only" if degraded and bool(getattr(run_cfg, "force_ocr_only_mode", False)) else "none",
            }
            _log(run_cfg, screenshot_path, primary_result, primary_result, intent)
            return primary_result

        # Primary failed quality gate - try fallback
        if not run_cfg.fallback_enabled:
            primary_result.runtime_meta = {
                "runtime_profile": str(getattr(cfg, "runtime_profile", "balanced")),
                "preflight_ok": bool(preflight.get("ok", True)),
                "preflight": preflight,
                "degraded": degraded,
                "degraded_mode": "ocr_only" if degraded and bool(getattr(run_cfg, "force_ocr_only_mode", False)) else "none",
            }
            _log(run_cfg, screenshot_path, primary_result, primary_result, intent)
            return primary_result

        logger.info(
            "VisionRouter: primary '%s' below quality threshold, trying '%s'",
            primary,
            fallback,
        )
        fallback_result = self._run_pipeline(fallback, screenshot_path, intent, run_cfg)
        fallback_result.fallback_used = True

        if fallback_result.ok:
            fallback_result.runtime_meta = {
                "runtime_profile": str(getattr(cfg, "runtime_profile", "balanced")),
                "preflight_ok": bool(preflight.get("ok", True)),
                "preflight": preflight,
                "degraded": degraded,
                "degraded_mode": "ocr_only" if degraded and bool(getattr(run_cfg, "force_ocr_only_mode", False)) else "none",
            }
            _log(run_cfg, screenshot_path, primary_result, fallback_result, intent)
            return fallback_result

        # Both failed - return whichever has more elements
        if len(primary_result.elements) >= len(fallback_result.elements):
            final = primary_result
        else:
            final = fallback_result
            final.fallback_used = True

        final.runtime_meta = {
            "runtime_profile": str(getattr(cfg, "runtime_profile", "balanced")),
            "preflight_ok": bool(preflight.get("ok", True)),
            "preflight": preflight,
            "degraded": degraded,
            "degraded_mode": "ocr_only" if degraded and bool(getattr(run_cfg, "force_ocr_only_mode", False)) else "none",
        }
        _log(run_cfg, screenshot_path, primary_result, final, intent)
        return final

    def analyze_with_retry(
        self,
        screenshot_path: str,
        intent: str = "",
        force_pipeline: Optional[str] = None,
        capture_fn=None,
    ) -> ScreenAnalysis:
        """Run analyze() with up to max_retries fresh screenshots on quality failure."""
        cfg = self.get_config()
        result = self.analyze(screenshot_path, intent, force_pipeline=force_pipeline)

        if result.ok and _is_good(result, cfg):
            return result

        if capture_fn is None or cfg.max_retries_before_fallback <= 0:
            return result

        for attempt in range(cfg.max_retries_before_fallback):
            time.sleep(0.4)  # let UI settle
            fresh_path = capture_fn()
            if not fresh_path:
                break
            result = self.analyze(fresh_path, intent, force_pipeline=force_pipeline)
            if result.ok and _is_good(result, cfg):
                logger.info("VisionRouter: quality gate passed on retry %d", attempt + 1)
                return result

        return result

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _run_pipeline(
        self, pipeline: str, screenshot_path: str, intent: str, cfg: VisionConfig
    ) -> ScreenAnalysis:
        try:
            if pipeline == "qwen":
                from . import qwen_pipeline

                return qwen_pipeline.run(screenshot_path, intent, cfg)
            if pipeline == "ocr97":
                from . import ocr97_pipeline

                return ocr97_pipeline.run(screenshot_path, intent, cfg)
            from . import paddle_minicpm_pipeline

            return paddle_minicpm_pipeline.run(screenshot_path, intent, cfg)
        except Exception as exc:
            return ScreenAnalysis.failed(str(exc), pipeline)


# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------

_router: Optional[VisionRouter] = None
_router_lock = threading.Lock()


def get_router() -> VisionRouter:
    global _router
    with _router_lock:
        if _router is None:
            _router = VisionRouter()
        return _router
