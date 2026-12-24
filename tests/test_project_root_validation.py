"""validate-project on a compile-project folder checks every service it lists instead of failing on a missing app.py."""
import json
import subprocess
import sys

from backend.project_compile import compile_project
from backend.project_validation import validate_project
from tests.live_service import write_notebook


def _project(tmp_path, *notebooks):
    paths = [str(write_notebook(tmp_path / f"{name}.ipynb", *cells)) for name, cells in notebooks]
    compile_project(paths, str(tmp_path / "proj"), resolve_versions=False)
    return tmp_path / "proj"


def test_every_listed_service_is_validated(tmp_path):
    root = _project(tmp_path, ("alpha", ["def ping(n: int) -> int:\n    return n\n"]),
                    ("beta", ["def pong(s: str) -> str:\n    return s\n"]))
    checks = validate_project(str(root), import_app=False)
    names = {c["check"].split(": ")[0] for c in checks}
    assert {"alpha", "beta"} <= names, checks
    assert any(c["check"] == "alpha: compiled-app" and c["status"] == "pass" for c in checks)
    assert not [c for c in checks if c["status"] == "fail"], checks
    run = subprocess.run([sys.executable, "-m", "backend.cli", "validate-project", "--app-dir", str(root), "--no-import", "--json"],
                         capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr
    assert json.loads(run.stdout)["status"] == "passed"


def test_a_failed_service_fails_the_project(tmp_path):
    root = _project(tmp_path, ("good", ["def ping(n: int) -> int:\n    return n\n"]), ("broken", ["def pong(n: int) -> int:\n    return n\n"]))
    manifest = json.loads((root / "project.json").read_text())
    for entry in manifest["services"]:
        if entry["name"] == "broken":  # as compile-project records a notebook whose compile failed
            entry.update(status="failed", previous_version_kept=False)
    (root / "project.json").write_text(json.dumps(manifest))
    failed = [c for c in validate_project(str(root), import_app=False) if c["status"] == "fail"]
    assert [c["check"] for c in failed] == ["broken: compiled-app"], failed


def test_a_project_listing_nothing_is_not_a_pass(tmp_path):
    (tmp_path / "project.json").write_text(json.dumps({"services": []}))
    assert [c["status"] for c in validate_project(str(tmp_path))] == ["fail"]
