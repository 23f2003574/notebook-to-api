"""The release rehearsal runs in CI when a release file changes, and can never publish."""
import fnmatch
import hashlib
import importlib.util
import re
from pathlib import Path

import pytest
import yaml
pytestmark = pytest.mark.invariant  # repository contract: run by the CI invariants job and scripts/preflight.py

ROOT = Path(__file__).resolve().parent.parent
TEXT = (ROOT / ".github" / "workflows" / "release.yml").read_text()
WORKFLOW = yaml.safe_load(TEXT)
TRIGGERS = WORKFLOW.get("on", WORKFLOW.get(True))
PATHS = TRIGGERS["pull_request"]["paths"]


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"scripts/{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def triggered_by(path):
    return any(fnmatch.fnmatch(path, pattern.replace("**", "*")) for pattern in PATHS)


@pytest.mark.parametrize("path", [
    ".github/workflows/release.yml", "scripts/build_provenance.py", "scripts/generate_platform_sbom.py",
    "scripts/release_manifest.py", "scripts/verify_attestations.py", "scripts/require_green_ci.py",
    "requirements.lock", "docker/base-images.Dockerfile", "backend/generator/dashboard_deployment.py",
])
def test_a_release_file_change_triggers_the_rehearsal(path):
    assert triggered_by(path)


@pytest.mark.parametrize("path", ["README.md", "frontend/src/App.jsx", "tests/test_cli.py", "backend/cli.py", ".github/workflows/tests.yml"])
def test_an_unrelated_change_does_not(path):
    assert not triggered_by(path)


def test_every_script_the_workflow_runs_is_a_trigger_path():
    for script in set(re.findall(r"scripts/[a-z_]+\.py", TEXT)):
        assert script in PATHS, script


def test_the_files_the_release_builds_from_are_trigger_paths():
    for needed in ("requirements.lock", "requirements-dev.lock"):
        assert needed in PATHS


def test_a_pull_request_rehearses_but_publishes_and_tags_nothing():
    assert "push" in TRIGGERS and TRIGGERS["pull_request"]["branches"] == ["main"]
    publish = WORKFLOW["jobs"]["publish"]
    assert publish["if"] == "github.event_name == 'push'"  # a pull_request event is never a push
    assert "gh release create" not in yaml.dump(WORKFLOW["jobs"]["release"])
    for forbidden in ("git tag", "git push", "docker push", "gh release"):
        assert forbidden not in yaml.dump(WORKFLOW["jobs"]["release"])
    assert "RELEASE_TAG: ${{ github.event_name == 'push' && github.ref_name || 'v0.0.0' }}" in TEXT


def test_the_tag_and_ci_gates_still_enforce_only_for_a_real_tag():
    steps = {s["name"]: s for s in WORKFLOW["jobs"]["release"]["steps"] if "name" in s}
    assert steps["The tag must point at a commit on main"]["if"] == "github.event_name == 'push'"
    assert "github.event_name != 'push' && '--report-only' || ''" in steps["CI must have passed for this exact commit"]["run"]


def test_forks_and_dependabot_are_not_rehearsed_because_they_cannot_sign():
    condition = WORKFLOW["jobs"]["release"]["if"]
    assert "head.repo.full_name == github.repository" in condition and "dependabot[bot]" in condition


def test_a_superseded_pull_request_run_is_cancelled_but_a_tag_run_never_is():
    concurrency = WORKFLOW["concurrency"]
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    assert "format('pr-{0}'" in concurrency["group"] and "github.sha" in concurrency["group"]


def test_no_step_can_fail_silently():
    for job in WORKFLOW["jobs"].values():
        assert not job.get("continue-on-error")
        for step in job["steps"]:
            assert not step.get("continue-on-error"), step.get("name")


def test_the_rehearsal_stops_without_an_sbom_or_with_invalid_provenance(tmp_path):
    manifest, provenance = _load("release_manifest"), _load("build_provenance")
    image = tmp_path / "image.tar"
    image.write_bytes(b"image")
    sha, image_id = "ab" * 20, "sha256:" + hashlib.sha256(b"image").hexdigest()
    with pytest.raises(manifest.ReleaseError):
        manifest.build_manifest("v1.2.3", sha, image_id, {"image": image, "sbom": tmp_path / "missing.json", "provenance": None})
    with pytest.raises(Exception, match="missing or empty"):
        provenance.build_statement("v1.2.3", sha, image_id, {"image": image, "sbom": tmp_path / "missing.json"}, environ={})
