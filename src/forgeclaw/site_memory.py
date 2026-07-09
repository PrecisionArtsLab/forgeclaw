"""Host-scoped site memory for stable anchors and recurring blockers."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _safe_host(host: str) -> str:
    return re.sub(r"[^a-z0-9_.-]+", "_", str(host or "").strip().lower()) or "unknown_host"


@dataclass
class SiteAnchorMemory:
    selector: str = ""
    label: str = ""
    role: str = ""
    url: str = ""
    bbox: dict[str, int] | None = None
    successful_runs: int = 0
    last_seen_utc: str = field(default_factory=_utc_now)


@dataclass
class SiteBlockerMemory:
    reason: str = ""
    detail: str = ""
    url: str = ""
    count: int = 1
    last_seen_utc: str = field(default_factory=_utc_now)


@dataclass
class SiteMemory:
    host: str
    anchors: list[SiteAnchorMemory] = field(default_factory=list)
    blockers: list[SiteBlockerMemory] = field(default_factory=list)
    updated_at: str = field(default_factory=_utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "anchors": [asdict(item) for item in self.anchors],
            "blockers": [asdict(item) for item in self.blockers],
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "SiteMemory":
        data = dict(payload or {})
        data["anchors"] = [SiteAnchorMemory(**dict(item or {})) for item in data.get("anchors") or []]
        data["blockers"] = [SiteBlockerMemory(**dict(item or {})) for item in data.get("blockers") or []]
        return cls(**data)


class SiteMemoryStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root or (Path(__file__).resolve().parents[2] / "artifacts" / "forgeclaw_site_memory"))
        self.root.mkdir(parents=True, exist_ok=True)

    def path_for_host(self, host: str) -> Path:
        return self.root / f"{_safe_host(host)}.json"

    def load(self, host: str) -> SiteMemory:
        path = self.path_for_host(host)
        if not path.exists():
            return SiteMemory(host=str(host or "").strip().lower())
        try:
            return SiteMemory.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            return SiteMemory(host=str(host or "").strip().lower())

    def save(self, memory: SiteMemory) -> SiteMemory:
        memory.updated_at = _utc_now()
        path = self.path_for_host(memory.host)
        path.write_text(json.dumps(memory.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return memory

    def record_success(
        self,
        host: str,
        *,
        selector: str = "",
        label: str = "",
        role: str = "",
        url: str = "",
        bbox: dict[str, int] | None = None,
    ) -> SiteMemory:
        memory = self.load(host)
        selector = str(selector or "").strip()
        label = str(label or "").strip()
        role = str(role or "").strip().lower()
        url = str(url or "").strip()
        for anchor in memory.anchors:
            if selector and anchor.selector == selector:
                anchor.successful_runs += 1
                anchor.label = label or anchor.label
                anchor.role = role or anchor.role
                anchor.url = url or anchor.url
                anchor.bbox = bbox or anchor.bbox
                anchor.last_seen_utc = _utc_now()
                return self.save(memory)
        memory.anchors.append(
            SiteAnchorMemory(
                selector=selector,
                label=label,
                role=role,
                url=url,
                bbox=bbox,
                successful_runs=1,
            )
        )
        memory.anchors = memory.anchors[-50:]
        return self.save(memory)

    def record_blocker(self, host: str, *, reason: str, detail: str = "", url: str = "") -> SiteMemory:
        memory = self.load(host)
        reason = str(reason or "").strip()
        detail = str(detail or "").strip()
        url = str(url or "").strip()
        for blocker in memory.blockers:
            if blocker.reason == reason and blocker.url == url:
                blocker.count += 1
                blocker.detail = detail or blocker.detail
                blocker.last_seen_utc = _utc_now()
                return self.save(memory)
        memory.blockers.append(SiteBlockerMemory(reason=reason, detail=detail, url=url))
        memory.blockers = memory.blockers[-30:]
        return self.save(memory)

    def ranked_anchors(self, host: str, *, label: str = "", role: str = "") -> list[SiteAnchorMemory]:
        memory = self.load(host)
        want_label = str(label or "").strip().lower()
        want_role = str(role or "").strip().lower()

        def _score(anchor: SiteAnchorMemory) -> tuple[int, int]:
            score = 0
            if want_label and want_label in anchor.label.lower():
                score += 3
            if want_role and want_role == anchor.role:
                score += 2
            return (score, anchor.successful_runs)

        return sorted(memory.anchors, key=_score, reverse=True)
