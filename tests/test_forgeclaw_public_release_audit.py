from pathlib import Path
import importlib.util
import sys


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

AUDIT_PATH = ROOT / "tools" / "forgeclaw_public_release_audit.py"
spec = importlib.util.spec_from_file_location("forgeclaw_public_release_audit", AUDIT_PATH)
assert spec is not None and spec.loader is not None
audit_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit_module)
audit = audit_module.audit


def test_forgeclaw_public_release_audit_has_required_public_artifacts():
    result = audit()

    assert result["missing_required_files"] == []
    assert result["scanned_files"] > 0
    assert result["generated_dirs_present"] == []


def test_forgeclaw_public_readme_documents_native_and_vm_modes():
    readme = (ROOT / "src" / "forgeclaw" / "PUBLIC_README.md").read_text(encoding="utf-8")

    assert "ForgeClaw is a supervised visual automation runtime" in readme
    assert "FORGECLAW_SURFACE" in readme
    assert "FORGECLAW_ALLOW_NATIVE" in readme
    assert "native_desktop_blocked" in readme
    assert "surface_unknown" in readme
