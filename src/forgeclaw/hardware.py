from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List

_CACHE_LOCK = threading.Lock()
_CACHE: Dict[str, Any] = {"ts": 0.0, "snapshot": None}
_CACHE_TTL_S = 20.0

_DEFAULT_OLLAMA_URLS = ("http://127.0.0.1:11434",)
_QWEN_VL_HINTS = ("qwen2.5-vl", "qwen3-vl", "qwen-vl", "qwen2-vl")
_MINICPM_HINTS = ("minicpm-v", "minicpm")


def _env_csv(name: str) -> List[str]:
    raw = str(os.getenv(name) or "").strip()
    if not raw:
        return []
    out: List[str] = []
    for item in raw.split(","):
        clean = str(item or "").strip()
        if clean and clean not in out:
            out.append(clean)
    return out


def _resolve_ollama_urls() -> List[str]:
    out: List[str] = []
    for candidate in _env_csv("FORGECLAW_OLLAMA_URLS"):
        out.append(candidate.rstrip("/"))
    for env_name in ("FORGECLAW_OLLAMA_URL", "OLLAMA_URL"):
        raw = str(os.getenv(env_name) or "").strip()
        if raw:
            clean = raw.rstrip("/")
            if clean not in out:
                out.append(clean)
    for default in _DEFAULT_OLLAMA_URLS:
        if default not in out:
            out.append(default)
    return out


def _probe_gpu() -> Dict[str, Any]:
    cmd = shutil.which("nvidia-smi")
    if not cmd:
        return {"has_gpu": False, "gpu_name": "", "vram_mb": 0}
    try:
        proc = subprocess.run(
            [cmd, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return {"has_gpu": False, "gpu_name": "", "vram_mb": 0}
    if proc.returncode != 0:
        return {"has_gpu": False, "gpu_name": "", "vram_mb": 0}
    lines = [str(line or "").strip() for line in str(proc.stdout or "").splitlines() if str(line or "").strip()]
    if not lines:
        return {"has_gpu": False, "gpu_name": "", "vram_mb": 0}
    parts = [part.strip() for part in lines[0].split(",")]
    vram_mb = 0
    if len(parts) >= 2:
        try:
            vram_mb = int(float(parts[1]))
        except Exception:
            vram_mb = 0
    return {"has_gpu": True, "gpu_name": parts[0] if parts else "", "vram_mb": vram_mb}


def _probe_ollama(urls: Iterable[str]) -> Dict[str, Any]:
    try:
        import requests
    except Exception:
        return {"ollama_available": False, "available_models": [], "primary_url": "", "urls": []}

    discovered: List[str] = []
    reachable_urls: List[str] = []
    primary_url = ""
    for url in urls:
        clean = str(url or "").strip().rstrip("/")
        if not clean:
            continue
        try:
            resp = requests.get(f"{clean}/api/tags", timeout=4)
        except Exception:
            continue
        if resp.status_code != 200:
            continue
        reachable_urls.append(clean)
        body = resp.json() if resp.content else {}
        for row in (body.get("models") or []):
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip()
            if name and name not in discovered:
                discovered.append(name)
        if not primary_url:
            primary_url = clean
    return {
        "ollama_available": bool(reachable_urls),
        "available_models": discovered,
        "primary_url": primary_url,
        "urls": reachable_urls,
    }


def _model_param_billions(name: str) -> float:
    match = re.search(r"(\d+(?:\.\d+)?)\s*b", str(name or "").lower())
    if not match:
        return 999.0
    try:
        return float(match.group(1))
    except Exception:
        return 999.0


def _rank_models(models: Iterable[str], *, prefer_small: bool, hints: Iterable[str]) -> List[str]:
    matched = []
    for model in models:
        lower = str(model or "").strip().lower()
        if any(hint in lower for hint in hints):
            matched.append(str(model))
    return sorted(
        matched,
        key=lambda item: (_model_param_billions(item), item.lower()) if prefer_small else (-_model_param_billions(item), item.lower()),
    )


def _module_available(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except Exception:
        return False


@dataclass
class HardwareSnapshot:
    profile: str
    has_gpu: bool
    gpu_name: str = ""
    vram_mb: int = 0
    ollama_available: bool = False
    ollama_primary_url: str = ""
    ollama_urls: List[str] = field(default_factory=list)
    available_models: List[str] = field(default_factory=list)
    qwen_candidates: List[str] = field(default_factory=list)
    minicpm_candidates: List[str] = field(default_factory=list)
    paddle_available: bool = False
    pytesseract_available: bool = False
    ocr97_available: bool = False
    use_paddle_gpu: bool = False
    runtime_profile: str = "balanced"
    primary_pipeline: str = "paddle_minicpm"
    force_ocr_only_mode: bool = False
    reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def detect_hardware_snapshot(*, force_refresh: bool = False) -> HardwareSnapshot:
    now = time.time()
    with _CACHE_LOCK:
        cached = _CACHE.get("snapshot")
        if not force_refresh and cached is not None and (now - float(_CACHE.get("ts") or 0.0)) <= _CACHE_TTL_S:
            return cached

    gpu = _probe_gpu()
    ollama = _probe_ollama(_resolve_ollama_urls())
    paddle_available = _module_available("paddleocr")
    pytesseract_available = _module_available("pytesseract")
    ocr97_available = _module_available("ocr97.dual_tool")

    prefer_small = not bool(gpu.get("has_gpu"))
    if int(gpu.get("vram_mb") or 0) < 12000:
        prefer_small = True
    qwen_candidates = _rank_models(ollama.get("available_models") or [], prefer_small=prefer_small, hints=_QWEN_VL_HINTS)
    minicpm_candidates = _rank_models(ollama.get("available_models") or [], prefer_small=prefer_small, hints=_MINICPM_HINTS)

    reasons: List[str] = []
    has_gpu = bool(gpu.get("has_gpu"))
    vram_mb = int(gpu.get("vram_mb") or 0)
    if has_gpu and vram_mb >= 20000:
        profile = "local_gpu_large"
        runtime_profile = "max_quality"
        reasons.append("large_local_gpu_detected")
    elif has_gpu:
        profile = "local_gpu"
        runtime_profile = "balanced"
        reasons.append("local_gpu_detected")
    elif bool(ollama.get("ollama_available")):
        profile = "cpu_ollama"
        runtime_profile = "balanced"
        reasons.append("ollama_available_without_gpu")
    else:
        profile = "cpu_portable"
        runtime_profile = "dev"
        reasons.append("cpu_only_portable_mode")

    primary_pipeline = "qwen" if qwen_candidates else "paddle_minicpm"
    force_ocr_only_mode = primary_pipeline == "paddle_minicpm" and not minicpm_candidates
    if force_ocr_only_mode:
        reasons.append("semantic_vlm_unavailable")
    if not qwen_candidates and not paddle_available and pytesseract_available:
        reasons.append("tesseract_only_fallback")

    snapshot = HardwareSnapshot(
        profile=profile,
        has_gpu=has_gpu,
        gpu_name=str(gpu.get("gpu_name") or ""),
        vram_mb=vram_mb,
        ollama_available=bool(ollama.get("ollama_available")),
        ollama_primary_url=str(ollama.get("primary_url") or ""),
        ollama_urls=list(ollama.get("urls") or []),
        available_models=list(ollama.get("available_models") or []),
        qwen_candidates=qwen_candidates,
        minicpm_candidates=minicpm_candidates,
        paddle_available=paddle_available,
        pytesseract_available=pytesseract_available,
        ocr97_available=ocr97_available,
        use_paddle_gpu=has_gpu and paddle_available,
        runtime_profile=runtime_profile,
        primary_pipeline=primary_pipeline,
        force_ocr_only_mode=force_ocr_only_mode,
        reasons=reasons,
    )
    with _CACHE_LOCK:
        _CACHE["ts"] = now
        _CACHE["snapshot"] = snapshot
    return snapshot
