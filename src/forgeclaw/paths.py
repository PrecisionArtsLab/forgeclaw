"""ForgeClaw artifact layout.

FC0 — defines and creates the directory tree under
artifacts/forge/runs/<run_id>/forgeclaw/ for a session.

Structure mirrors the Forge ArtifactLayout pattern so tooling
can navigate both Forge and ForgeClaw artifacts consistently.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional


class ClawArtifactLayout:
    """Paths for one ForgeClaw session nested inside a Forge run.

    Usage::

        layout = ClawArtifactLayout.for_run(run_dir, session_id)
        layout.ensure()                       # create all dirs
        layout.session_path                   # session.json
        layout.timeline_path                  # timeline.jsonl
        layout.step_perceive(3)               # step_003_perceive.json
        layout.step_screenshot(3, "before")   # screenshots/step_003_before.png
    """

    def __init__(self, forgeclaw_dir: Path) -> None:
        self.forgeclaw_dir   = forgeclaw_dir
        self.session_path    = forgeclaw_dir / "session.json"
        self.timeline_path   = forgeclaw_dir / "timeline.jsonl"
        self.screenshots_dir = forgeclaw_dir / "screenshots"

    @classmethod
    def for_run(cls, run_dir: Path, session_id: str) -> "ClawArtifactLayout":
        """Build the layout rooted at <run_dir>/forgeclaw/<session_id>/."""
        return cls(run_dir / "forgeclaw" / session_id)

    @classmethod
    def for_standalone(cls, base_dir: Path, session_id: str) -> "ClawArtifactLayout":
        """Build the layout when used outside a Forge run (e.g. tests)."""
        return cls(base_dir / session_id)

    def ensure(self) -> None:
        """Create all directories."""
        for d in (self.forgeclaw_dir, self.screenshots_dir):
            d.mkdir(parents=True, exist_ok=True)

    # -- Per-step artifact paths -------------------------------------------

    def _step_prefix(self, index: int) -> str:
        return f"step_{index:03d}"

    def step_perceive(self, index: int) -> Path:
        return self.forgeclaw_dir / f"{self._step_prefix(index)}_perceive.json"

    def step_plan(self, index: int) -> Path:
        return self.forgeclaw_dir / f"{self._step_prefix(index)}_plan.json"

    def step_act(self, index: int) -> Path:
        return self.forgeclaw_dir / f"{self._step_prefix(index)}_act.json"

    def step_verify(self, index: int) -> Path:
        return self.forgeclaw_dir / f"{self._step_prefix(index)}_verify.json"

    def step_recover(self, index: int, attempt: int = 0) -> Path:
        suffix = f"_r{attempt:02d}" if attempt else ""
        return self.forgeclaw_dir / f"{self._step_prefix(index)}_recover{suffix}.json"

    def step_screenshot(self, index: int, label: str) -> Path:
        """Return a path like screenshots/step_003_before.png."""
        return self.screenshots_dir / f"{self._step_prefix(index)}_{label}.png"

    # -- Evidence bundle helper --------------------------------------------

    def evidence_paths(self, index: int) -> dict:
        """Return all expected artifact paths for step at *index* as a dict."""
        return {
            "perceive":           str(self.step_perceive(index)),
            "plan":               str(self.step_plan(index)),
            "act":                str(self.step_act(index)),
            "verify":             str(self.step_verify(index)),
            "recover":            str(self.step_recover(index)),
            "screenshot_before":  str(self.step_screenshot(index, "before")),
            "screenshot_after":   str(self.step_screenshot(index, "after")),
        }

    # -- Forensic helpers --------------------------------------------------

    def forensic_archive_name(self, session_id: str) -> str:
        """Base name for a forensic zip on abort (not created here)."""
        return f"forgeclaw_forensic_{session_id}.zip"

    def list_existing_artifacts(self) -> list:
        """Return sorted list of artifact files that currently exist."""
        if not self.forgeclaw_dir.exists():
            return []
        return sorted(p for p in self.forgeclaw_dir.rglob("*") if p.is_file())
