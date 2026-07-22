"""Audit ForgeClaw public-release readiness.

The audit is intentionally conservative. It checks the files intended for a
public ForgeClaw extraction and reports issues that should be fixed before
publishing a standalone GitHub repo.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterable
from setuptools import find_packages


ROOT = Path(__file__).resolve().parents[1]

PUBLIC_PATHS = [ROOT / "src", ROOT / "examples", ROOT / "tests", ROOT / "tools", ROOT]

REQUIRED_FILES = [
    ROOT / "src" / "forgeclaw" / "PUBLIC_README.md",
    ROOT / "src" / "forgeclaw" / "surface.py",
    ROOT / "examples" / "forgeclaw" / "contract_only_lifecycle_demo.py",
    ROOT / "examples" / "forgeclaw" / "vm_guest_browser_plan_demo.py",
]

FORBIDDEN_PATTERNS = {
    "absolute_user_path": re.compile(r"C:\\Users\\[^\\\s]+", re.IGNORECASE),
    "env_secret_assignment": re.compile(r"(?i)(api[_-]?key|token|password|secret)\s*=\s*['\"][^'\"]{6,}"),
    "private_env_file": re.compile(r"(^|[\\/])\.env($|[\\/])", re.IGNORECASE),
    "direct_internal_import": re.compile(r"from\s+src\.(?:aegis|mcp)\b|import\s+src\.(?:aegis|mcp)\b|from\s+Sky\.|import\s+Sky\.|from\s+Aegis\.|import\s+Aegis\.", re.IGNORECASE),
    "employee_portal": re.compile(r"employee portal|louisa|precisionartslab", re.IGNORECASE),
    "live_account_workflow": re.compile(r"\bebay\b|\bwhatsapp\b|\bgarmin\b", re.IGNORECASE),
}

GENERATED_DIR_NAMES = {
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    "artifacts",
    "reports",
}
HARD_FAIL_GENERATED_DIR_NAMES = {"artifacts", "reports"}


def iter_public_files(paths: Iterable[Path]) -> Iterable[Path]:
    seen: set[Path] = set()
    for path in paths:
        if path in seen:
            continue
        seen.add(path)
        if path.is_file():
            yield path
            continue
        if path.is_dir():
            for item in path.rglob("*"):
                if any(part in GENERATED_DIR_NAMES for part in item.parts):
                    continue
                if item.name == "README.md" and (item.parent / "PUBLIC_README.md").exists():
                    continue
                if item.is_file() and item.suffix.lower() in {".py", ".md", ".json", ".toml", ".txt"}:
                    yield item


def _generated_dirs_present() -> list[str]:
    found: list[str] = []
    for name in GENERATED_DIR_NAMES:
        if name not in HARD_FAIL_GENERATED_DIR_NAMES:
            continue
        for path in ROOT.rglob(name):
            if path.is_dir():
                rel = str(path.relative_to(ROOT))
                if rel not in found:
                    found.append(rel)
    return sorted(found)


def audit() -> dict:
    missing = [str(path.relative_to(ROOT)) for path in REQUIRED_FILES if not path.exists()]
    packages = find_packages(where=str(ROOT / "src"), include=["forgeclaw*"])
    findings = []
    scanned = 0
    for path in iter_public_files(PUBLIC_PATHS):
        if path.name == "forgeclaw_public_release_audit.py":
            continue
        if path.parent == ROOT and path.name not in {"pyproject.toml", "README.md", "MANIFEST.in", "LICENSE"}:
            continue
        scanned += 1
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except Exception as exc:
            findings.append(
                {
                    "file": str(path.relative_to(ROOT)),
                    "kind": "read_failed",
                    "detail": str(exc),
                }
            )
            continue
        for kind, pattern in FORBIDDEN_PATTERNS.items():
            if pattern.search(text):
                findings.append(
                    {
                        "file": str(path.relative_to(ROOT)),
                        "kind": kind,
                        "detail": "public candidate file contains private or live-account wording",
                    }
                )
    if not packages:
        findings.append(
            {
                "file": "pyproject.toml",
                "kind": "package_discovery_failed",
                "detail": "setuptools.find_packages(where='src', include=['forgeclaw*']) returned no packages",
            }
        )

    return {
        "ok": not missing and not findings and not _generated_dirs_present(),
        "scanned_files": scanned,
        "discovered_packages": packages,
        "generated_dirs_present": _generated_dirs_present(),
        "missing_required_files": missing,
        "findings": findings,
        "release_label": "v0.1.0-alpha.6",
        "next_action": (
            "Ready for final owner review and v0.1.0-alpha.6 tag."
            if not missing and not findings and not _generated_dirs_present()
            else "Fix findings, then rerun this audit before publishing."
        ),
    }


def main() -> int:
    result = audit()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
