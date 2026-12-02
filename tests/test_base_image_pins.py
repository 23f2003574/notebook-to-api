"""No production Docker build may depend on a tag alone, and Dependabot can update the pins."""
import re
from pathlib import Path

import yaml

from backend.generator import dashboard_deployment as dd
import pytest
pytestmark = pytest.mark.invariant  # repository contract: run by the CI invariants job and scripts/preflight.py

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
    assert expected <= {line.split()[1] for line in tracked}, (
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


def test_the_generator_reads_its_digests_from_the_dependabot_file_only(tmp_path):
    """Change the authoritative file and the generated Dockerfile follows; no digest is written anywhere else."""
    import shutil

    root = tmp_path / "checkout"
    for name in ("backend", "frontend"):
        (root / name).mkdir(parents=True)
    (root / "frontend/package-lock.json").write_text("{}")
    (root / "requirements.txt").write_text("")
    (root / "requirements.lock").write_text("")
    (root / "docker").mkdir()
    node, python = "node:26-slim@sha256:" + "a" * 64, "python:3.14-slim@sha256:" + "b" * 64
    (root / "docker/base-images.Dockerfile").write_text(f"FROM {node} AS node\nFROM {python} AS python\n")
    out = tmp_path / "out"
    dd.generate_dashboard_deployment(out, repo_root=root)
    assert _froms((out / "Dockerfile").read_text()) == [f"FROM {node} AS frontend", f"FROM {python}"]
    assert "`node:26-slim` and `python:3.14-slim`" in (out / "README.md").read_text()
    shutil.rmtree(out)


def test_a_tag_only_or_incomplete_authoritative_file_is_rejected(tmp_path):
    import pytest

    bad = tmp_path / "base.Dockerfile"
    bad.write_text("FROM node:22-slim AS node\nFROM python:3.13-slim@sha256:" + "c" * 64 + " AS python\n")
    with pytest.raises(ValueError, match="not `FROM"):
        dd.load_base_images(bad)
    bad.write_text("FROM python:3.13-slim@sha256:" + "c" * 64 + " AS python\n")
    with pytest.raises(ValueError, match="no FROM line for: node"):
        dd.load_base_images(bad)


def test_no_stale_digest_or_tag_is_hardcoded_in_the_generator_or_tests():
    tracked = (ROOT / "docker/base-images.Dockerfile").read_text()
    source = (ROOT / "backend/generator/dashboard_deployment.py").read_text()
    import re

    for digest in re.findall(r"sha256:[0-9a-f]{64}", tracked):
        assert digest not in source
    assert "node:22-slim" not in source and "python:3.13-slim" not in source
    assert dd.DEFAULT_NODE_IMAGE in tracked and dd.DEFAULT_PYTHON_IMAGE in tracked
