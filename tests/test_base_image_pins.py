"""No production Docker build may depend on a tag alone, and Dependabot can update the pins."""
import re
from pathlib import Path

import yaml

from backend.generator import dashboard_deployment as dd

ROOT = Path(__file__).resolve().parent.parent
PINNED = re.compile(r"^FROM \S+@sha256:[0-9a-f]{64}( AS \w+)?$")


def _froms(text):
    return [line for line in text.splitlines() if line.startswith("FROM ")]


def test_every_dashboard_from_line_is_digest_pinned(tmp_path):
    dd.generate_dashboard_deployment(tmp_path)
    froms = _froms((tmp_path / "Dockerfile").read_text())
    assert len(froms) == 2 and all(PINNED.match(line) for line in froms), froms


def test_the_dependabot_file_and_the_generator_carry_the_same_digests():
    tracked = _froms((ROOT / "docker/base-images.Dockerfile").read_text())
    expected = {dd.DEFAULT_NODE_IMAGE, dd.DEFAULT_PYTHON_IMAGE}
    assert {line.split()[1] for line in tracked} == expected, (
        "docker/base-images.Dockerfile and DEFAULT_*_IMAGE in dashboard_deployment.py must pin the same digests")


def test_dependabot_watches_docker():
    config = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text())
    docker = [u for u in config["updates"] if u["package-ecosystem"] == "docker"]
    assert docker and docker[0]["directory"] == "/docker"
    assert "/docker" and (ROOT / "docker/base-images.Dockerfile").is_file()


def test_no_committed_dockerfile_uses_a_floating_tag():
    for path in ROOT.rglob("*Dockerfile*"):
        if any(part in {"node_modules", ".git", "uploads", "generated_apps"} for part in path.parts) or not path.is_file():
            continue
        for line in _froms(path.read_text()):
            assert PINNED.match(line), f"{path.relative_to(ROOT)}: {line}"
