"""CI rehearses the release's inputs on every pull request, offline and read-only, and can never publish."""
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.invariant

WORKFLOW = yaml.safe_load((Path(__file__).resolve().parent.parent / ".github" / "workflows" / "tests.yml").read_text())
JOB = WORKFLOW["jobs"]["release-dry-run"]
STEPS = "\n".join(str(step.get("run", "")) for step in JOB["steps"])


def test_runs_for_every_pull_request_not_a_path_filter():
    triggers = WORKFLOW.get("on", WORKFLOW.get(True))
    assert "paths" not in triggers["pull_request"] and "paths" not in triggers["push"]
    assert "if" not in JOB and "needs" not in JOB


def test_builds_each_release_input_and_verifies_offline():
    for needed in ("pip wheel", "generate_platform_sbom.py", "build_provenance.py", "release_manifest.py", "sha256sum --check SHA256SUMS"):
        assert needed in STEPS


def test_is_read_only_and_never_publishes_or_signs():
    assert JOB["permissions"] == {"contents": "read"}
    text = yaml.safe_dump(JOB)
    for forbidden in ("gh release", "docker push", "attest-build-provenance", "id-token", "git tag", "twine", "GITHUB_TOKEN"):
        assert forbidden not in text


def test_actions_are_pinned_to_a_commit():
    uses = [step["uses"] for step in JOB["steps"] if "uses" in step]
    assert uses and all(len(ref.split("@")[1].split()[0]) == 40 for ref in uses)
