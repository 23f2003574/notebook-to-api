"""Release artifacts carry verifiable attestations tied to their exact commit, workflow and file hashes."""
import hashlib
import importlib.util
import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml
pytestmark = pytest.mark.invariant  # repository contract: run by the CI invariants job and scripts/preflight.py

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("verify_attestations", ROOT / "scripts" / "verify_attestations.py")
va = importlib.util.module_from_spec(spec)
spec.loader.exec_module(va)

WORKFLOW_TEXT = (ROOT / ".github" / "workflows" / "release.yml").read_text()
WORKFLOW = yaml.safe_load(WORKFLOW_TEXT)
SHA = "a" * 40
OTHER = "b" * 40


def _dist(tmp_path, files=None):
    files = files or {"image.tar": b"image", "sbom.json": b"sbom"}
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    (tmp_path / "SHA256SUMS").write_text("".join(f"{hashlib.sha256(d).hexdigest()}  {n}\n" for n, d in files.items()))
    return tmp_path


def _result(digest, commit=SHA, workflow=".github/workflows/release.yml"):
    return [{"verificationResult": {"statement": {
        "subject": [{"digest": {"sha256": digest}}],
        "predicate": {"buildDefinition": {"externalParameters": {"workflow": {"path": workflow}},
                                          "resolvedDependencies": [{"digest": {"gitCommit": commit}}]}}}}}]


def _runner(tmp_path, make):
    def run(command, **kwargs):
        name = Path(command[3]).name
        digest = hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
        out = make(name, digest)
        if out is None:
            return subprocess.CompletedProcess(command, 1, "", "no attestations found")
        return subprocess.CompletedProcess(command, 0, json.dumps(out), "")
    return run


def test_every_listed_artifact_with_a_matching_attestation_passes(tmp_path):
    d = _dist(tmp_path)
    assert va.verify(d, "o/r", SHA, run=_runner(d, lambda n, h: _result(h))) == []


def test_the_command_pins_repo_signer_workflow_and_source_commit(tmp_path):
    d = _dist(tmp_path)
    seen = []

    def run(command, **kw):
        seen.append(command)
        return subprocess.CompletedProcess(command, 0, json.dumps(_result(hashlib.sha256((d / Path(command[3]).name).read_bytes()).hexdigest())), "")

    va.verify(d, "o/r", SHA, run=run)
    command = seen[0]
    assert command[:3] == ["gh", "attestation", "verify"]
    assert command[command.index("--repo") + 1] == "o/r"
    assert command[command.index("--signer-workflow") + 1] == "o/r/.github/workflows/release.yml"
    assert command[command.index("--source-digest") + 1] == SHA


def test_a_missing_attestation_is_refused(tmp_path):
    d = _dist(tmp_path)
    problems = va.verify(d, "o/r", SHA, run=_runner(d, lambda n, h: None))
    assert len(problems) == 2 and all("verify failed" in p for p in problems)


def test_an_attestation_for_another_commit_is_refused(tmp_path):
    d = _dist(tmp_path)
    problems = va.verify(d, "o/r", SHA, run=_runner(d, lambda n, h: _result(h, commit=OTHER)))
    assert problems and all("another commit" in p for p in problems)


def test_an_attestation_for_an_unrelated_artifact_is_refused(tmp_path):
    d = _dist(tmp_path)
    problems = va.verify(d, "o/r", SHA, run=_runner(d, lambda n, h: _result("c" * 64)))
    assert problems and all("different artifact" in p for p in problems)


def test_an_attestation_from_another_workflow_is_refused(tmp_path):
    d = _dist(tmp_path)
    problems = va.verify(d, "o/r", SHA, run=_runner(d, lambda n, h: _result(h, workflow=".github/workflows/tests.yml")))
    assert problems and all("not made by" in p for p in problems)


def test_a_file_changed_after_checksumming_or_missing_is_refused(tmp_path):
    d = _dist(tmp_path)
    (d / "sbom.json").write_bytes(b"tampered")
    (d / "image.tar").unlink()
    problems = va.verify(d, "o/r", SHA, run=_runner(d, lambda n, h: _result(h)))
    assert any("does not match SHA256SUMS" in p for p in problems) and any("missing" in p for p in problems)


def test_malformed_input_is_refused(tmp_path):
    assert va.verify(_dist(tmp_path), "o/r", "abc") != []
    with pytest.raises(va.AttestationError):
        va.read_sums(tmp_path / "nowhere")
    assert va.check_results("x", "a" * 64, SHA, "release.yml", "garbage") == ["x: no verified attestation"]


def test_the_cli_exits_nonzero_on_refusal(tmp_path, capsys):
    assert va.main(["--repo", "o/r", "--commit", SHA, "--dir", str(tmp_path / "empty")]) == 1
    assert "attestation REFUSED" in capsys.readouterr().out


def test_the_release_job_attests_with_a_pinned_action_and_verifies_before_keeping_the_files():
    steps = [s.get("name", "") for s in WORKFLOW["jobs"]["release"]["steps"]]
    attest = next(s for s in WORKFLOW["jobs"]["release"]["steps"] if "attest-build-provenance" in s.get("uses", ""))
    assert re.fullmatch(r"actions/attest-build-provenance@[0-9a-f]{40}", attest["uses"])
    assert attest["with"]["subject-checksums"] == "dist/SHA256SUMS"
    assert steps.index("Write the checksums and the release manifest") < steps.index(attest["name"]) \
        < next(i for i, n in enumerate(steps) if n.startswith("Verify the attestations")) \
        < steps.index("Keep the release files with this run")
    perms = WORKFLOW["jobs"]["release"]["permissions"]
    assert perms["id-token"] == "write" and perms["attestations"] == "write" and perms["contents"] == "read"


def test_the_publish_job_reverifies_and_the_rehearsal_still_cannot_publish():
    publish = WORKFLOW["jobs"]["publish"]
    names = [s.get("name", "") for s in publish["steps"]]
    assert names.index("The downloaded files still carry valid attestations for this commit") < names.index("Create the GitHub release")
    assert publish["if"] == "startsWith(github.ref, 'refs/tags/v')" and publish["permissions"]["attestations"] == "read"
    release_job_text = yaml.dump(WORKFLOW["jobs"]["release"])
    assert "gh release create" not in release_job_text and "git tag" not in WORKFLOW_TEXT
