"""The Dockerfile verifies shipped local packages against compile-time hashes before pip installs them."""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FN = "def f(x: int) -> int:\n    return x\n"


def _app(tmp_path):
    pkg = tmp_path / "localpkg"
    (pkg / "localpkg").mkdir(parents=True)
    (pkg / "localpkg" / "__init__.py").write_text("VALUE = 41\n")
    (pkg / "setup.py").write_text("from setuptools import setup\nsetup(name='localpkg', version='0.1', packages=['localpkg'])\n")
    nb = tmp_path / "nb.ipynb"
    nb.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": src}
        for src in ("!pip install ./localpkg\n", FN)]}))
    result = subprocess.run([sys.executable, "-m", "backend.cli", "compile", str(nb), "--output", "app", "--no-resolve-versions",
                             "--allow-import-errors"], cwd=tmp_path, env=dict(os.environ, PYTHONPATH=str(ROOT)),
                            capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stdout + result.stderr
    return tmp_path / "app"


def _verify(app):
    return subprocess.run([sys.executable, "-I", str(app / "local_packages" / "verify_integrity.py")], capture_output=True, text=True)


def test_the_dockerfile_verifies_before_it_installs(tmp_path):
    app = _app(tmp_path)
    lines = (app / "Dockerfile").read_text().splitlines()
    check = next(i for i, line in enumerate(lines) if "verify_integrity.py" in line)
    install = next(i for i, line in enumerate(lines) if "pip install --no-cache-dir --no-deps" in line and "local_packages" in line)
    assert lines[check].startswith("RUN python ") and check < install


def test_the_recorded_hashes_match_the_compile_identity(tmp_path):
    from backend.compiler import local_package_digests

    app = _app(tmp_path)
    recorded = json.loads((app / "local_packages" / "integrity.json").read_text())
    assert recorded == local_package_digests(str(app)) and list(recorded) == ["localpkg"]
    assert _verify(app).returncode == 0


def test_an_edited_package_fails_the_check(tmp_path):
    app = _app(tmp_path)
    (app / "local_packages" / "localpkg" / "localpkg" / "__init__.py").write_text("VALUE = 666\n")
    result = _verify(app)
    assert result.returncode == 1 and "localpkg: content changed since compile" in result.stderr


def test_a_missing_or_extra_package_fails_the_check(tmp_path):
    import shutil

    app = _app(tmp_path)
    shutil.copytree(app / "local_packages" / "localpkg", app / "local_packages" / "intruder")
    assert "intruder: shipped but never compiled" in _verify(app).stderr
    shutil.rmtree(app / "local_packages" / "localpkg")
    assert "localpkg: not in the build context" in _verify(app).stderr


def test_without_local_packages_there_is_no_check(tmp_path):
    from backend.generator.docker_generator import local_packages_content

    assert local_packages_content("app", []) == ""
    assert "verify_integrity.py" in local_packages_content("app", ["p"])
