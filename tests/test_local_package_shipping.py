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


def _requirements(app):
    return [line.split(" ")[0] for line in (app / "requirements.txt").read_text().splitlines() if line and line[0] not in " #-"]


def test_the_package_comes_from_the_build_context_and_its_dependencies_from_requirements(tmp_path):
    """`requests` exists on PyPI: the notebook's own package of that name must never be fetched from there."""
    pkg = tmp_path / "requests"
    (pkg / "src" / "shadow").mkdir(parents=True)
    (pkg / "src" / "shadow" / "__init__.py").write_text("import helperlib\n")
    (pkg / "pyproject.toml").write_text('[project]\nname = "requests"\nversion = "1"\ndependencies = ["idna>=2", "helperlib", "no-such-dist-n2a>=1"]\n')
    helper = tmp_path / "helperlib"
    helper.mkdir()
    (helper / "helperlib.py").write_text("X = 1\n")
    (helper / "setup.cfg").write_text("[metadata]\nname = helperlib\n[options]\ninstall_requires =\n    anyio>=3\n    idna<99\n")
    nb = _project(tmp_path, "!pip install -e ./requests ./helperlib\nimport requests, shadow, helperlib\n", package=False)
    result = _compile(tmp_path, nb)
    assert result.returncode == 0, result.stdout + result.stderr
    lines = _requirements(tmp_path / "app")
    names = [re.split(r"[<>=]", line)[0] for line in lines]
    assert not {"requests", "shadow", "helperlib"} & set(names)
    assert sorted(names) == sorted(set(names)) and {"idna", "anyio", "no-such-dist-n2a"} <= set(names)
    assert any(line.startswith("idna==") for line in lines) and "no-such-dist-n2a>=1" in lines
    dockerfile = (tmp_path / "app" / "Dockerfile").read_text()
    assert dockerfile.index("-r requirements.txt") < dockerfile.index("local_packages/requests")


@pytest.mark.parametrize("line", ["!pip install -e ../outside_pkg\nimport outside_pkg\n", "!pip install ./gone\nimport gone\n"])
def test_a_refused_local_package_is_never_replaced_by_an_index_package(tmp_path, line):
    (tmp_path / "outside_pkg" / "outside_pkg").mkdir(parents=True)
    (tmp_path / "outside_pkg" / "outside_pkg" / "__init__.py").write_text("")
    (tmp_path / "outside_pkg" / "setup.py").write_text("from setuptools import setup\nsetup(name='outside_pkg')\n")
    work = tmp_path / "work"
    work.mkdir()
    result = _compile(work, _project(work, line, package=False))
    assert result.returncode == 0 and "local package" in result.stdout
    assert not any(line.startswith(("outside", "gone")) for line in _requirements(work / "app"))


def test_computed_dependencies_are_reported_not_guessed(tmp_path):
    from backend.compiler import plan_local_packages

    pkg = tmp_path / "dyn"
    pkg.mkdir()
    (pkg / "setup.py").write_text("from setuptools import setup\nsetup(name='dyn', install_requires=open('r.txt').read().split())\n")
    plan = plan_local_packages(["./dyn"], tmp_path / "nb.ipynb")
    assert [name for name, _ in plan["ship"]] == ["dyn"] and plan["dependencies"] == []
    assert "cannot be read without running it" in plan["problems"][0][1]


def test_a_virtual_environment_built_the_way_the_dockerfile_does_imports_the_package(tmp_path):
    """The real installation, in the Dockerfile's order: requirements first, then the shipped package without deps."""
    nb = _project(tmp_path, "!pip install -e ./localpkg\nimport localpkg\n")
    (tmp_path / "localpkg" / "localpkg" / "__init__.py").write_text("import tabulate\nVALUE = tabulate.tabulate([[41]])\n")
    (tmp_path / "localpkg" / "setup.py").write_text(
        "from setuptools import setup\nsetup(name='localpkg', version='0.1', packages=['localpkg'], install_requires=['tabulate>=0.8'])\n")
    assert _compile(tmp_path, nb).returncode == 0
    wanted = [line for line in _requirements(tmp_path / "app") if line.startswith(("tabulate", "localpkg"))]
    assert len(wanted) == 1 and wanted[0].startswith("tabulate")
    python = tmp_path / "venv" / "bin" / "python"
    subprocess.run([sys.executable, "-m", "venv", str(tmp_path / "venv")], check=True, capture_output=True, timeout=120)
    for args in (wanted, ["--no-deps", str(tmp_path / "app" / "local_packages" / "localpkg")]):
        done = subprocess.run([str(python), "-m", "pip", "install", "-q", *args], capture_output=True, text=True, timeout=180)
        if done.returncode and ("No matching distribution" in done.stderr or "Could not install build dependencies" in done.stderr):
            pytest.skip("no package index reachable")
        assert done.returncode == 0, done.stderr
    out = subprocess.run([str(python), "-c", "import localpkg; print(localpkg.VALUE)"], capture_output=True, text=True)
    assert "41" in out.stdout, out.stderr
