"""`!pip install ./pkg` and `-e ./pkg` ship the local package into the build context and the Dockerfile installs it."""
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FN = "def f(x: int) -> int:\n    return x\n"


def _project(tmp_path, install_line, package=True):
    if package:
        pkg = tmp_path / "localpkg"
        (pkg / "localpkg").mkdir(parents=True)
        (pkg / "localpkg" / "__init__.py").write_text("VALUE = 41\n")
        (pkg / "setup.py").write_text("from setuptools import setup\nsetup(name='localpkg', version='0.1', packages=['localpkg'])\n")
        (pkg / ".env").write_text("SECRET=1\n")
        (pkg / "__pycache__").mkdir()
        (pkg / "__pycache__" / "x.pyc").write_bytes(b"0")
    nb = tmp_path / "nb.ipynb"
    nb.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": src}
        for src in (install_line, FN)]}))
    return nb


def _compile(tmp_path, nb):
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    return subprocess.run([sys.executable, "-m", "backend.cli", "compile", str(nb), "--output", "app", "--no-resolve-versions",
                           "--allow-import-errors"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=180)


@pytest.mark.parametrize("line", ["!pip install -e ./localpkg\n", "!pip install ./localpkg\n"])
def test_the_local_package_is_in_the_build_context_and_installed_by_the_dockerfile(tmp_path, line):
    result = _compile(tmp_path, _project(tmp_path, line))
    assert result.returncode == 0, result.stdout + result.stderr
    shipped = tmp_path / "app" / "local_packages" / "localpkg"
    assert (shipped / "localpkg" / "__init__.py").read_text() == "VALUE = 41\n" and (shipped / "setup.py").is_file()
    assert not (shipped / ".env").exists() and not (shipped / "__pycache__").exists()
    dockerfile = (tmp_path / "app" / "Dockerfile").read_text()
    package = re.search(r"^COPY \. (\S+)/$", dockerfile, re.M).group(1)
    assert f"RUN pip install --no-cache-dir --no-deps ./{package}/local_packages/localpkg" in dockerfile
    assert dockerfile.index(f"COPY . {package}/") < dockerfile.index("local_packages/localpkg")
    assert "localpkg" not in (tmp_path / "app" / "requirements.txt").read_text()


@pytest.mark.skipif(importlib.util.find_spec("setuptools") is None, reason="setuptools is needed to build the shipped package")
def test_the_shipped_package_installs_and_imports(tmp_path):
    assert _compile(tmp_path, _project(tmp_path, "!pip install -e ./localpkg\n")).returncode == 0
    target = tmp_path / "site"
    install = subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "--no-build-isolation", "--target", str(target),
                              str(tmp_path / "app" / "local_packages" / "localpkg")], capture_output=True, text=True, timeout=180)
    assert install.returncode == 0, install.stderr
    out = subprocess.run([sys.executable, "-c", "import localpkg; print(localpkg.VALUE)"], env=dict(os.environ, PYTHONPATH=str(target)),
                         capture_output=True, text=True)
    assert out.stdout.strip() == "41"


def test_a_missing_path_is_reported_and_nothing_is_shipped(tmp_path):
    result = _compile(tmp_path, _project(tmp_path, "!pip install -e ./nowhere\n", package=False))
    assert "does not exist beside the notebook" in result.stdout
    assert not (tmp_path / "app" / "local_packages").exists() or not any((tmp_path / "app" / "local_packages").iterdir())
    assert "local_packages" not in (tmp_path / "app" / "Dockerfile").read_text().split("COPY . ")[1]


def test_paths_outside_the_notebook_folder_and_non_packages_are_refused(tmp_path):
    outside = tmp_path / "outside" / "evil"
    outside.mkdir(parents=True)
    (outside / "setup.py").write_text("")
    work = tmp_path / "work"
    work.mkdir()
    (work / "plain").mkdir()
    (work / "plain" / "a.txt").write_text("x")
    os.symlink(outside, work / "linked")
    nb = _project(work, "!pip install ../outside/evil\n!pip install ./plain\n!pip install ./linked\n", package=False)
    result = _compile(work, nb)
    assert "is outside the notebook's folder" in result.stdout
    assert "has no pyproject.toml, setup.py or setup.cfg" in result.stdout
    assert not (work / "app" / "local_packages").exists() or not any((work / "app" / "local_packages").iterdir())
    assert "local_packages/" not in (work / "app" / "Dockerfile").read_text().split("COPY . ")[1]
