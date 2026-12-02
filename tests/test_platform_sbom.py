"""The platform's runtime lock has a validated, deterministic SBOM that names the commit and the lock."""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from backend.generator.sbom_generator import build_platform_sbom, parse_locked_requirements, validate_sbom
pytestmark = pytest.mark.invariant  # repository contract: run by the CI invariants job and scripts/preflight.py

ROOT = Path(__file__).resolve().parent.parent
LOCK = (ROOT / "requirements.lock").read_text()
COMMIT = "0123456789abcdef0123456789abcdef01234567"


def test_it_lists_exactly_the_runtime_lock_with_its_hashes_and_validates():
    document = build_platform_sbom(LOCK, COMMIT)
    validate_sbom(document)
    locked = {(n, v): h for n, v, h in parse_locked_requirements(LOCK)}
    assert {(c["name"], c["version"]): sorted(x["content"] for x in c["hashes"]) for c in document["components"]} == locked
    assert len(locked) > 20 and all(h for h in locked.values())


def test_development_only_packages_are_absent():
    names = {c["name"] for c in build_platform_sbom(LOCK, COMMIT)["components"]}
    assert {"fastapi", "uvicorn", "nbformat"} <= names
    assert not {"pytest", "mypy", "ruff", "pytest-xdist", "pytest-cov"} & names


def test_it_names_the_commit_and_the_lock_it_describes():
    document = build_platform_sbom(LOCK, COMMIT)
    props = {p["name"]: p["value"] for p in document["metadata"]["properties"]}
    assert props["notebook-to-api:source-commit"] == COMMIT == document["metadata"]["component"]["version"]
    assert props["notebook-to-api:lock-sha256"] == hashlib.sha256(LOCK.encode()).hexdigest()


def test_output_is_deterministic_and_changes_with_the_commit_or_the_lock():
    one = json.dumps(build_platform_sbom(LOCK, COMMIT), sort_keys=True)
    assert one == json.dumps(build_platform_sbom(LOCK, COMMIT), sort_keys=True)
    assert one != json.dumps(build_platform_sbom(LOCK, "f" * 40), sort_keys=True)
    assert "timestamp" not in one


def test_a_lock_without_hashes_is_refused():
    from backend.generator.sbom_generator import SBOMError
    with pytest.raises(SBOMError):
        build_platform_sbom("fastapi==0.1.0\n", COMMIT)


def test_the_script_writes_a_verified_file(tmp_path):
    out = tmp_path / "sbom.json"
    done = subprocess.run([sys.executable, "scripts/generate_platform_sbom.py", "--commit", COMMIT, "--output", str(out)],
                          cwd=ROOT, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    document = json.loads(out.read_text())
    validate_sbom(document)
    assert document["metadata"]["component"]["version"] == COMMIT


def test_ci_generates_validates_and_uploads_it_on_every_run_of_the_invariants_job():
    import yaml
    workflow = yaml.safe_load((ROOT / ".github/workflows/tests.yml").read_text())
    steps = workflow["jobs"]["invariants"]["steps"]
    assert any("scripts/generate_platform_sbom.py" in s.get("run", "") for s in steps)
    upload = next(s for s in steps if "upload-artifact" in s.get("uses", ""))
    assert upload["with"]["path"] == "platform-sbom.cdx.json" and "github.sha" in upload["with"]["name"]
    assert "if" not in upload  # uploaded whenever the job gets this far
