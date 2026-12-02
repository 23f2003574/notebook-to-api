"""A release needs green CI for its exact commit, can be rehearsed without publishing, and carries build provenance."""
import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest
import yaml

from backend.generator.sbom_generator import build_platform_sbom

ROOT = Path(__file__).resolve().parent.parent


def _load(name):
    sys.path.insert(0, str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(name, ROOT / f"scripts/{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate, prov, rm = _load("require_green_ci"), _load("build_provenance"), _load("release_manifest")
SHA, OTHER = "ab" * 20, "cd" * 20
WORKFLOW_TEXT = (ROOT / ".github/workflows/release.yml").read_text()
WORKFLOW = yaml.safe_load(WORKFLOW_TEXT)


def run(sha=SHA, status="completed", conclusion="success", updated="2026-11-30T10:00:00Z", attempt=1, ident=1):
    return {"id": ident, "head_sha": sha, "status": status, "conclusion": conclusion, "updated_at": updated, "run_attempt": attempt}


def test_a_green_run_of_the_exact_commit_passes():
    assert gate.evaluate([run()], SHA)[0] is True


@pytest.mark.parametrize("runs, why", [
    ([run(conclusion="failure")], "concluded 'failure'"),
    ([run(conclusion="cancelled")], "concluded 'cancelled'"),
    ([run(sha=OTHER)], "no CI run exists"),
    ([], "no CI run exists"),
    ([run(status="in_progress", conclusion=None)], "has not finished"),
])
def test_anything_but_a_finished_green_run_of_that_commit_is_refused(runs, why):
    passed, message = gate.evaluate(runs, SHA)
    assert passed is False and why in message


def test_the_most_recent_run_decides_so_a_rerun_can_fix_or_break_a_commit():
    assert gate.evaluate([run(conclusion="failure", updated="2026-11-30T09:00:00Z"), run(ident=2, updated="2026-11-30T10:00:00Z")], SHA)[0]
    assert not gate.evaluate([run(updated="2026-11-30T09:00:00Z"), run(ident=2, conclusion="failure", updated="2026-11-30T10:00:00Z")], SHA)[0]


def test_a_malformed_sha_is_refused():
    assert gate.evaluate([run()], "main")[0] is False


def test_the_command_refuses_unless_report_only_and_never_passes_on_an_error(tmp_path, capsys):
    red = tmp_path / "red.json"
    red.write_text(json.dumps({"workflow_runs": [run(conclusion="failure")]}))
    assert gate.main(["--sha", SHA, "--repo", "o/r", "--runs-file", str(red)]) == 1
    assert gate.main(["--sha", SHA, "--repo", "o/r", "--runs-file", str(red), "--report-only"]) == 0
    assert "REFUSED" in capsys.readouterr().out
    assert gate.main(["--sha", SHA, "--repo", "o/r", "--runs-file", str(tmp_path / "missing.json")]) == 1
    green = tmp_path / "green.json"
    green.write_text(json.dumps({"workflow_runs": [run()]}))
    assert gate.main(["--sha", SHA, "--repo", "o/r", "--runs-file", str(green)]) == 0


@pytest.fixture
def files(tmp_path):
    image = tmp_path / "image.tar"
    image.write_bytes(b"exported image bytes")
    sbom = tmp_path / "sbom.cdx.json"
    sbom.write_text(json.dumps(build_platform_sbom((ROOT / "requirements.lock").read_text(), SHA)))
    return {"image": image, "sbom": sbom}


ENV = {"GITHUB_WORKFLOW_REF": "o/r/.github/workflows/release.yml@refs/tags/v1.2.3", "GITHUB_RUN_ID": "99",
       "GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": "o/r"}
IMAGE_ID = "sha256:" + "ef" * 32


def test_provenance_names_source_lock_base_images_workflow_and_artifact_hashes(files):
    statement = prov.build_statement("v1.2.3", SHA, IMAGE_ID, files, ENV)
    assert statement["_type"] == prov.STATEMENT_TYPE and statement["predicateType"] == prov.PREDICATE_TYPE
    digests = {s["name"]: s["digest"]["sha256"] for s in statement["subject"]}
    assert digests == {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files.values()}
    deps = statement["predicate"]["buildDefinition"]["resolvedDependencies"]
    assert {"uri": "git+https://github.com/o/r", "digest": {"gitCommit": SHA}} in deps
    assert any(d["uri"] == "requirements.lock" for d in deps)
    from backend.generator import dashboard_deployment as dd

    assert {d["digest"]["sha256"] for d in deps[2:]} == {r.split("@sha256:")[1] for r in (dd.DEFAULT_NODE_IMAGE, dd.DEFAULT_PYTHON_IMAGE)}
    details = statement["predicate"]["runDetails"]
    assert details["builder"]["id"] == ENV["GITHUB_WORKFLOW_REF"] and details["metadata"]["invocationId"].endswith("/runs/99/attempts/1")


def test_provenance_is_refused_for_an_unknown_workflow_a_mutable_image_or_another_commits_sbom(files):
    with pytest.raises(prov.rm.ReleaseError, match="workflow identity"):
        prov.build_statement("v1.2.3", SHA, IMAGE_ID, files, {})
    with pytest.raises(prov.rm.ReleaseError, match="immutable"):
        prov.build_statement("v1.2.3", SHA, "notebook2api:latest", files, ENV)
    with pytest.raises(prov.rm.ReleaseError, match="SBOM was not generated"):
        prov.build_statement("v1.2.3", OTHER, IMAGE_ID, files, ENV)
    with pytest.raises(prov.rm.ReleaseError, match="missing or empty"):
        prov.build_statement("v1.2.3", SHA, IMAGE_ID, {**files, "image": files["image"].parent / "none.tar"}, ENV)


def test_the_manifest_lists_and_checksums_the_provenance_file(files, tmp_path):
    provenance = tmp_path / "provenance.intoto.json"
    provenance.write_text(json.dumps(prov.build_statement("v1.2.3", SHA, IMAGE_ID, files, ENV)))
    manifest = rm.build_manifest("v1.2.3", SHA, IMAGE_ID, {**files, "provenance": provenance})
    assert [a["role"] for a in manifest["artifacts"]] == ["image", "provenance", "sbom"]
    sums = rm.write_outputs(manifest, tmp_path / "out")[0].read_text()
    assert f"{hashlib.sha256(provenance.read_bytes()).hexdigest()}  provenance.intoto.json" in sums
    with pytest.raises(rm.ReleaseError):
        rm.build_manifest("v1.2.3", SHA, IMAGE_ID, {**files, "provenance": tmp_path / "gone.json"})


def test_a_rehearsal_builds_everything_and_can_never_publish_or_tag():
    triggers = WORKFLOW.get("on", WORKFLOW.get(True))
    assert "workflow_dispatch" in triggers
    publish = WORKFLOW["jobs"]["publish"]
    assert publish["if"] == "startsWith(github.ref, 'refs/tags/v')" and publish["needs"] == "release"
    assert WORKFLOW_TEXT.count("gh release create") == 1 and "gh release create" in yaml.dump(publish)
    for forbidden in ("git tag", "git push", "gh api -X POST", "docker push"):
        assert forbidden not in WORKFLOW_TEXT
    assert "RELEASE_TAG: ${{ startsWith(github.ref, 'refs/tags/v') && github.ref_name || 'v0.0.0' }}" in WORKFLOW_TEXT


def test_the_gate_enforces_on_a_tag_and_only_reports_on_a_rehearsal():
    step = next(s for s in WORKFLOW["jobs"]["release"]["steps"] if s["name"] == "CI must have passed for this exact commit")
    assert "scripts/require_green_ci.py" in step["run"]
    assert "!startsWith(github.ref, 'refs/tags/v') && '--report-only' || ''" in step["run"]
    assert "if" not in step  # never skipped


def test_the_workflow_still_uses_only_pinned_actions_and_no_secrets():
    for line in re.findall(r"uses: (\S+)", WORKFLOW_TEXT):
        assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", line), line
    assert "secrets." not in WORKFLOW_TEXT
