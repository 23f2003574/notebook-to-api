"""Preflight checks the bundle against the Python of its base image (FROM python:X.Y): every app.py and runtime/*.py
must parse with that version's grammar, and requirements.txt must have been resolved for that version."""
import json
import sys

from backend.compiler import compile_notebook
from backend.deployment_preflight import image_python_version, preflight
from backend.project_validation import validate_project
from tests.live_service import write_notebook

MODERN = "type Score = int\n\ndef score(s: Score) -> Score:\n    return s\n"
PLAIN = "def add(a: int, b: int) -> int:\n    return a + b\n"
HERE = f"{sys.version_info[0]}.{sys.version_info[1]}"


def _compile(tmp_path, source, monkeypatch, image=None):
    if image:
        monkeypatch.setenv("NOTEBOOK_API_BASE_IMAGE", image)
    else:
        monkeypatch.delenv("NOTEBOOK_API_BASE_IMAGE", raising=False)
    out = tmp_path / "app"
    compile_notebook(str(write_notebook(tmp_path / "nb.ipynb", source)), str(out))
    return out


def _codes(findings):
    return {f["code"]: f for f in findings}


def test_the_image_version_is_read_from_the_dockerfile():
    assert image_python_version("FROM python:3.11-slim\nRUN x\n") == (3, 11)
    assert image_python_version("FROM --platform=linux/amd64 docker.io/library/python:3.12@sha256:ab AS base\n") == (3, 12)
    assert image_python_version("FROM ubuntu:24.04\n") is None


def test_the_default_build_passes_and_records_the_lock_python(tmp_path, monkeypatch):
    out = _compile(tmp_path, PLAIN, monkeypatch)
    metadata = json.loads((out / ".compile_metadata.json").read_text())
    assert metadata["python_version"] == HERE and metadata["lock_python_version"] == HERE
    codes = _codes(preflight(str(out)))
    assert not {"python-version-syntax", "lock-python-mismatch", "python-version-unknown"} & set(codes)
    check = next(c for c in validate_project(str(out), import_app=False) if c["check"] == "python-version")
    assert check["status"] == "pass", check


def test_newer_syntax_on_an_older_image_and_a_foreign_lock_fail(tmp_path, monkeypatch):
    if sys.version_info < (3, 12):
        source = "def f(x: int) -> int:\n    match x:\n        case 1:\n            return 1\n    return x\n"
        image = "python:3.9-slim"
    else:
        source, image = MODERN, "python:3.11-slim"
    out = _compile(tmp_path, source, monkeypatch, image)
    codes = _codes(preflight(str(out)))
    syntax = codes["python-version-syntax"]
    assert syntax["severity"] == "error" and syntax["file"] == "runtime/notebook_module.py"
    assert isinstance(syntax["line"], int) and syntax["target"] == image[len("python:"):].split("-")[0] and syntax["detail"]
    assert codes["lock-python-mismatch"]["severity"] == "error"
    check = next(c for c in validate_project(str(out), import_app=False) if c["check"] == "python-version")
    assert check["status"] == "fail" and "notebook_module.py" in check["message"]


def test_an_unknown_base_image_gets_a_diagnostic(tmp_path, monkeypatch):
    out = _compile(tmp_path, PLAIN, monkeypatch)
    dockerfile = out / "Dockerfile"
    dockerfile.write_text(dockerfile.read_text().replace(f"FROM python:{HERE}", "FROM ghcr.io/acme/runtime:1", 1))
    assert _codes(preflight(str(out)))["python-version-unknown"]["severity"] == "warning"
