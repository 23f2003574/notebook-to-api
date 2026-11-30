"""The generated Dockerfile's base image can be pinned by digest, and --require-pinned insists on it."""
import json
import subprocess
import sys
from pathlib import Path

import nbformat
import pytest

from backend.generator.docker_generator import (
    base_image_is_digest_pinned, configured_base_image, dockerfile_content, validate_base_image,
)

DIGEST = "sha256:" + "ab12" * 16
PINNED = f"python@{DIGEST}"
ROOT = Path(__file__).resolve().parent.parent


def test_default_dockerfile_is_digest_pinned_and_the_tag_is_an_explicit_opt_out(monkeypatch):
    monkeypatch.delenv("NOTEBOOK_API_BASE_IMAGE", raising=False)
    assert "FROM python:3.13-slim\n" not in dockerfile_content("app", "3.13")  # the default is now digest-pinned
    monkeypatch.setenv("NOTEBOOK_API_FLOATING_BASE_IMAGE", "1")
    assert "FROM python:3.13-slim\n" in dockerfile_content("app", "3.13")


def test_explicit_digest_reference_is_used_verbatim():
    text = dockerfile_content("app", "3.13", base_image=PINNED)
    assert f"\nFROM {PINNED}\n" in "\n" + text and "python:3.13-slim" not in text
    assert "pinned by digest" in text


def test_environment_variable_selects_the_base_image(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_BASE_IMAGE", "registry.example.com/team/python:3.13-slim")
    text = dockerfile_content("app", "3.13")
    assert "FROM registry.example.com/team/python:3.13-slim\n" in text and "pinned by digest" not in text


@pytest.mark.parametrize("ref", [
    "python@sha256:abc", f"python@sha256:{'A' * 64}", f"python@sha512:{'a' * 64}", "py thon:3", "python:3\nRUN evil",
    "python:3 AS x", "@sha256:" + "a" * 64, "",
])
def test_invalid_references_are_rejected(ref):
    with pytest.raises(ValueError):
        validate_base_image(ref)


def test_digest_pinned_detection():
    assert base_image_is_digest_pinned(PINNED)
    assert base_image_is_digest_pinned(f"python:3.13-slim@{DIGEST}")
    assert not base_image_is_digest_pinned("python:3.13-slim")
    assert not base_image_is_digest_pinned("python@sha256:short")


def test_blank_environment_value_means_unset():
    assert configured_base_image({"NOTEBOOK_API_BASE_IMAGE": "  "}) is None


def _compile(tmp_path, *flags):
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n"))
    path = tmp_path / "n.ipynb"
    nbformat.write(nb, path)
    out = tmp_path / "out"
    env = {k: v for k, v in __import__("os").environ.items() if k != "NOTEBOOK_API_BASE_IMAGE"}
    proc = subprocess.run(
        [sys.executable, "-m", "backend.cli", "compile", str(path), "--output", str(out), *flags],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
    )
    return proc, out


def test_compile_writes_the_pinned_base_image(tmp_path):
    proc, out = _compile(tmp_path, "--base-image", PINNED)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert f"FROM {PINNED}\n" in (out / "Dockerfile").read_text()


def test_require_pinned_refuses_a_floating_tag(tmp_path):
    proc, out = _compile(tmp_path, "--require-pinned", "--base-image", "python:3.13-slim")
    assert proc.returncode == 1 and "not pinned by digest" in proc.stderr
    assert not (out / "Dockerfile").exists()


def test_require_pinned_accepts_the_tracked_default(tmp_path):
    proc, out = _compile(tmp_path, "--require-pinned")
    assert "not pinned by digest" not in proc.stderr
    assert "@sha256:" in (out / "Dockerfile").read_text().split("FROM ", 1)[1].splitlines()[0]


def test_require_pinned_accepts_a_digest_reference(tmp_path):
    proc, out = _compile(tmp_path, "--require-pinned", "--base-image", PINNED)
    # requirements may be unpinned here (nothing is installed), but the base image check passed
    assert "base image is not pinned" not in proc.stderr
    assert f"FROM {PINNED}\n" in (out / "Dockerfile").read_text()


def test_invalid_base_image_is_rejected_before_compiling(tmp_path):
    proc, out = _compile(tmp_path, "--base-image", "python@sha256:xyz")
    assert proc.returncode == 1 and "invalid base image" in proc.stderr
    assert not out.exists() or not (out / "Dockerfile").exists()


def test_every_supported_python_gets_a_tracked_digest_and_unknown_versions_stay_floating(monkeypatch):
    from backend.generator.docker_generator import base_image_is_digest_pinned, tracked_python_image

    monkeypatch.delenv("NOTEBOOK_API_FLOATING_BASE_IMAGE", raising=False)
    for version in ("3.11", "3.12", "3.13"):
        image = tracked_python_image(version)
        assert image and image.startswith(f"python:{version}-slim@sha256:") and base_image_is_digest_pinned(image)
        assert f"\nFROM {image}\n" in "\n" + dockerfile_content("app", version)
    assert tracked_python_image("3.9") is None and "FROM python:3.9-slim\n" in dockerfile_content("app", "3.9")


def test_a_digest_updated_in_the_tracked_file_reaches_the_generated_dockerfile(tmp_path):
    from backend.generator import docker_generator as dg

    tracked = tmp_path / "base.Dockerfile"
    new = "python:3.13-slim@sha256:" + "d" * 64
    tracked.write_text(f"FROM {new} AS python\n")
    assert dg.tracked_python_image("3.13", path=tracked) == new
    assert dg.tracked_python_image("3.13", path=tmp_path / "missing") is None


def test_require_pinned_passes_for_ordinary_output_and_an_override_must_be_pinned(tmp_path, monkeypatch):
    import types

    from backend import cli

    monkeypatch.delenv("NOTEBOOK_API_BASE_IMAGE", raising=False)
    monkeypatch.delenv("NOTEBOOK_API_FLOATING_BASE_IMAGE", raising=False)
    version = cli.compiling_python_version()
    from backend.generator.docker_generator import tracked_python_image

    if tracked_python_image(version):
        assert cli._apply_base_image(types.SimpleNamespace(base_image=None, require_pinned=True)) is None
    assert "not pinned" in cli._apply_base_image(types.SimpleNamespace(base_image="python:3.13-slim", require_pinned=True))
    monkeypatch.setenv("NOTEBOOK_API_FLOATING_BASE_IMAGE", "1")
    assert "not pinned" in cli._apply_base_image(types.SimpleNamespace(base_image=None, require_pinned=True))
