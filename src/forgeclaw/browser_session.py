"""Persistent browser session metadata and storage-state helpers."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _safe_id(prefix: str = "browser") -> str:
    return f"{prefix}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')}"


@dataclass
class BrowserTab:
    url: str = ""
    title: str = ""
    active: bool = False
    opened_utc: str = field(default_factory=_utc_now)


@dataclass
class BrowserDownload:
    path: str = ""
    suggested_name: str = ""
    completed_utc: str = field(default_factory=_utc_now)
    size_bytes: int = 0


@dataclass
class BrowserSession:
    session_id: str
    profile_mode: str = "ephemeral"
    storage_state_path: str = ""
    downloads_dir: str = ""
    last_url: str = ""
    last_title: str = ""
    tabs: list[BrowserTab] = field(default_factory=list)
    downloads: list[BrowserDownload] = field(default_factory=list)
    allowed_hosts: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=_utc_now)
    updated_at: str = field(default_factory=_utc_now)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "tabs": [asdict(item) for item in self.tabs],
            "downloads": [asdict(item) for item in self.downloads],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "BrowserSession":
        data = dict(payload or {})
        data["tabs"] = [BrowserTab(**dict(item or {})) for item in data.get("tabs") or []]
        data["downloads"] = [BrowserDownload(**dict(item or {})) for item in data.get("downloads") or []]
        data.setdefault("metadata", {})
        data.setdefault("allowed_hosts", [])
        return cls(**data)


class BrowserSessionStore:
    def __init__(self, root: str | Path | None = None) -> None:
        configured = str(root or os.getenv("FORGECLAW_BROWSER_SESSION_ROOT") or "").strip()
        self.root = Path(configured) if configured else Path(__file__).resolve().parents[2] / "artifacts" / "forgeclaw_browser_sessions"
        self.root.mkdir(parents=True, exist_ok=True)

    def session_dir(self, session_id: str) -> Path:
        return self.root / str(session_id or "").strip()

    def session_path(self, session_id: str) -> Path:
        return self.session_dir(session_id) / "session.json"

    def load(self, session_id: str) -> BrowserSession | None:
        path = self.session_path(session_id)
        if not path.exists():
            return None
        try:
            return BrowserSession.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            return None

    def save(self, session: BrowserSession) -> BrowserSession:
        session.updated_at = _utc_now()
        path = self.session_path(session.session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(session.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return session

    def start(
        self,
        *,
        session_id: str | None = None,
        persist: bool = False,
        resume: bool = False,
        allowed_hosts: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> BrowserSession:
        requested_id = str(session_id or "").strip() or _safe_id()
        existing = self.load(requested_id)
        if resume and existing is not None:
            if allowed_hosts:
                merged = sorted({*(existing.allowed_hosts or []), *(allowed_hosts or [])})
                existing.allowed_hosts = merged
            if metadata:
                existing.metadata.update(dict(metadata))
            return self.save(existing)

        session_dir = self.session_dir(requested_id)
        session_dir.mkdir(parents=True, exist_ok=True)
        downloads_dir = session_dir / "downloads"
        downloads_dir.mkdir(parents=True, exist_ok=True)
        storage_state_path = session_dir / "storage_state.json"
        profile_mode = "persistent" if persist else "ephemeral"
        session = BrowserSession(
            session_id=requested_id,
            profile_mode=profile_mode,
            storage_state_path=str(storage_state_path),
            downloads_dir=str(downloads_dir),
            allowed_hosts=sorted({str(item).strip().lower() for item in (allowed_hosts or []) if str(item).strip()}),
            metadata=dict(metadata or {}),
        )
        return self.save(session)

    def record_page(
        self,
        session: BrowserSession,
        *,
        url: str,
        title: str,
        tabs: list[dict[str, Any]] | None = None,
    ) -> BrowserSession:
        session.last_url = str(url or "")
        session.last_title = str(title or "")
        rows: list[BrowserTab] = []
        for item in tabs or []:
            rows.append(
                BrowserTab(
                    url=str(item.get("url") or ""),
                    title=str(item.get("title") or ""),
                    active=bool(item.get("active")),
                    opened_utc=str(item.get("opened_utc") or _utc_now()),
                )
            )
        if rows:
            session.tabs = rows[:20]
        return self.save(session)

    def record_download(
        self,
        session: BrowserSession,
        *,
        path: str,
        suggested_name: str = "",
    ) -> BrowserSession:
        file_path = Path(path)
        session.downloads.append(
            BrowserDownload(
                path=str(file_path),
                suggested_name=str(suggested_name or file_path.name),
                size_bytes=file_path.stat().st_size if file_path.exists() else 0,
            )
        )
        session.downloads = session.downloads[-20:]
        return self.save(session)

    def to_context_kwargs(self, session: BrowserSession) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "accept_downloads": True,
        }
        if session.profile_mode == "persistent":
            state_path = Path(session.storage_state_path)
            if state_path.exists() and state_path.stat().st_size > 0:
                kwargs["storage_state"] = str(state_path)
        return kwargs
