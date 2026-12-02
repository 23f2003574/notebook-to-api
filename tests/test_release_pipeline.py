"""The tag-triggered release pipeline: what it publishes, what it refuses, and how it is wired."""
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from backend.generator import dashboard_deployment as dd
from backend.generator.sbom_generator import build_platform_sbom

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("release_manifest", ROOT / "scripts/release_manifest.py")
rm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rm)
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
COMMIT = "ab" * 20
IMAGE_ID = "sha256:" + "cd" * 32


@pytest.fixture
def files(tmp_path):
    image = tmp_path / "image.tar"
    image.write_bytes(b"exported image bytes")
    sbom = tmp_path / "sbom.cdx.json"
    sbom.write_text(json.dumps(build_platform_sbom((ROOT / "requirements.lock").read_text(), COMMIT)))
    return {"image": image, "sbom": sbom}


def test_the_manifest_names_commit_lock_image_bases_and_every_artifact_hash(files):
    manifest = rm.build_manifest("v1.2.3", COMMIT, IMAGE_ID, files)
    assert manifest["source_commit"] == COMMIT and manifest["image_id"] == IMAGE_ID and manifest["tag"] == "v1.2.3"
    assert manifest["lock_sha256"] == hashlib.sha256((ROOT / "requirements.lock").read_bytes()).hexdigest()
    assert manifest["base_images"] == [dd.DEFAULT_NODE_IMAGE, dd.DEFAULT_PYTHON_IMAGE]
    assert all("@sha256:" in ref for ref in manifest["base_images"])
    by_role = {a["role"]: a for a in manifest["artifacts"]}
    assert by_role["image"]["sha256"] == hashlib.sha256(b"exported image bytes").hexdigest()
    assert by_role["image"]["bytes"] == len(b"exported image bytes") and manifest["sbom"] == "sbom.cdx.json"


def test_checksums_verify_with_the_standard_tool_format(files, tmp_path):
    out = tmp_path / "dist"
    sums, manifest = rm.write_outputs(rm.build_manifest("v1.2.3", COMMIT, IMAGE_ID, files), out)
    for line in sums.read_text().splitlines():
        digest, name = line.split("  ")
        assert hashlib.sha256((tmp_path / name).read_bytes()).hexdigest() == digest
    assert json.loads(manifest.read_text())["tag"] == "v1.2.3"


@pytest.mark.parametrize("tag", ["1.2.3", "v1.2", "v1.2.3-rc1", "latest", "v01.2.3", "main"])
def test_an_invalid_tag_is_refused(files, tag):
    with pytest.raises(rm.ReleaseError, match="not a release tag"):
        rm.build_manifest(tag, COMMIT, IMAGE_ID, files)


def test_a_mutable_or_malformed_identity_is_refused(files):
    with pytest.raises(rm.ReleaseError, match="commit"):
        rm.build_manifest("v1.0.0", "main", IMAGE_ID, files)
    with pytest.raises(rm.ReleaseError, match="image id"):
        rm.build_manifest("v1.0.0", COMMIT, "notebook2api-dashboard:latest", files)


def test_a_missing_or_empty_artifact_is_refused(files):
    files["image"].write_bytes(b"")
    with pytest.raises(rm.ReleaseError, match="image artifact"):
        rm.build_manifest("v1.0.0", COMMIT, IMAGE_ID, files)
    files["image"].write_bytes(b"x")
    with pytest.raises(rm.ReleaseError, match="sbom artifact"):
        rm.build_manifest("v1.0.0", COMMIT, IMAGE_ID, {**files, "sbom": files["sbom"].with_name("absent.json")})


def test_an_sbom_from_another_commit_or_lock_is_refused(files, tmp_path):
    other = tmp_path / "other.json"
    other.write_text(json.dumps(build_platform_sbom((ROOT / "requirements.lock").read_text(), "e" * 40)))
    with pytest.raises(rm.ReleaseError, match="not generated from this commit"):
        rm.build_manifest("v1.0.0", COMMIT, IMAGE_ID, {**files, "sbom": other})
    stale = tmp_path / "stale.json"
    stale.write_text(json.dumps(build_platform_sbom("fastapi==0.1.0 \\\n    --hash=sha256:" + "a" * 64 + "\n", COMMIT)))
    with pytest.raises(rm.ReleaseError):
        rm.build_manifest("v1.0.0", COMMIT, IMAGE_ID, {**files, "sbom": stale})


def test_the_command_line_simulation_writes_outputs_and_exits_nonzero_on_refusal(files, tmp_path):
    base = [sys.executable, "scripts/release_manifest.py", "--commit", COMMIT, "--image-id", IMAGE_ID,
            "--image", str(files["image"]), "--sbom", str(files["sbom"]), "--output-dir", str(tmp_path / "out")]
    ok = subprocess.run([*base, "--tag", "v2.0.0"], cwd=ROOT, capture_output=True, text=True)
    assert ok.returncode == 0 and (tmp_path / "out" / "SHA256SUMS").is_file()
    bad = subprocess.run([*base, "--tag", "nightly"], cwd=ROOT, capture_output=True, text=True)
    assert bad.returncode == 1 and "release refused" in bad.stdout


def test_the_workflow_runs_for_version_tags_release_file_pull_requests_and_manual_rehearsals_only():
    triggers = WORKFLOW.get("on", WORKFLOW.get(True))
    assert list(triggers) == ["push", "pull_request", "workflow_dispatch"] and list(triggers["push"]) == ["branches", "paths", "tags"]
    assert triggers["push"]["tags"] == ["v[0-9]+.[0-9]+.[0-9]+"]


def test_the_workflow_is_least_privilege_and_uses_no_secrets_but_the_job_token():
    assert WORKFLOW["permissions"] == {"contents": "read"}
    assert WORKFLOW["jobs"]["release"]["permissions"] == {
        "contents": "read", "actions": "read", "id-token": "write", "attestations": "write"}
    assert WORKFLOW["jobs"]["publish"]["permissions"] == {
        "contents": "write", "actions": "read", "attestations": "read"}
    text = (ROOT / ".github/workflows/release.yml").read_text()
    assert text.count("secrets.") == 0 and "github.token" in text


def test_the_workflow_validates_before_it_publishes_and_never_uses_a_mutable_identity():
    names = [s["name"] for s in WORKFLOW["jobs"]["release"]["steps"]]
    assert names.index("The tag must point at a commit on main") < names.index("Build the dashboard image from the digest-pinned base images")
    assert names.index("CI must have passed for this exact commit") < names.index("Build the dashboard image from the digest-pinned base images")
    assert names.index("Write the build provenance") < names.index("Write the checksums and the release manifest")
    assert WORKFLOW["jobs"]["publish"]["needs"] == "release"
    text = (ROOT / ".github/workflows/release.yml").read_text()
    assert "--require-pinned" in text and "--verify-tag" in text and "merge-base --is-ancestor" in text
    assert ":latest" not in text and "docker push" not in text
    for line in re.findall(r"uses: (\S+)", text):
        assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", line), line  # every action pinned to a full commit SHA


def test_the_release_attaches_exactly_the_files_the_manifest_describes():
    run = next(s["run"] for s in WORKFLOW["jobs"]["publish"]["steps"] if s["name"] == "Create the GitHub release")
    for asset in ("dashboard-${GITHUB_REF_NAME}.tar", "sbom.cdx.json", "dist/SHA256SUMS", "dist/release-manifest.json",
                  "dist/provenance.intoto.json"):
        assert asset in run
