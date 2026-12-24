"""A single-notebook compile refuses to downgrade an app written by a newer notebook-to-api, as compile-project does."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from backend.compiler import compile_notebook_to_api, generator_version

ROOT = Path(__file__).resolve().parent.parent
CELL = "def f(x: int) -> int:\n    return x\n"


def _nb(path, source=CELL):
    path.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source}]}))
    return path


def _cli(nb, out, cwd):
    return subprocess.run([sys.executable, "-m", "backend.cli", "compile", str(nb), "--output", str(out), "--no-resolve-versions"],
                          cwd=str(cwd), env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin", "HOME": str(cwd)},
                          capture_output=True, text=True, timeout=180)


def _stamp(app, version):
    path = app / ".compile_metadata.json"
    meta = json.loads(path.read_text())
    meta["generator_version"] = version
    path.write_text(json.dumps(meta))


def _newer():
    parts = [int(p) for p in generator_version().split(".")[:3] if p.isdigit()] or [0]
    return ".".join(str(p) for p in [parts[0] + 1, *parts[1:]])


def test_the_cli_refuses_to_downgrade_and_changes_nothing(tmp_path):
    nb = _nb(tmp_path / "nb.ipynb")
    assert _cli(nb, tmp_path / "app", tmp_path).returncode == 0
    _stamp(tmp_path / "app", _newer())
    before = {p: p.read_bytes() for p in (tmp_path / "app").rglob("*") if p.is_file()}
    _nb(nb, CELL + "def g(y: int) -> int:\n    return y\n")
    result = _cli(nb, tmp_path / "app", tmp_path)
    assert result.returncode != 0 and "newer than the installed" in result.stdout + result.stderr
    assert {p: p.read_bytes() for p in (tmp_path / "app").rglob("*") if p.is_file()} == before


def test_the_library_call_refuses_too(tmp_path):
    nb = _nb(tmp_path / "nb.ipynb")
    compile_notebook_to_api(str(nb), str(tmp_path / "app" / "app.py"))
    _stamp(tmp_path / "app", _newer())
    with pytest.raises(ValueError, match="would downgrade"):
        compile_notebook_to_api(str(nb), str(tmp_path / "app" / "app.py"))


@pytest.mark.parametrize("version", ["0.0.1", None])
def test_same_older_or_unrecorded_versions_recompile(tmp_path, version):
    nb = _nb(tmp_path / "nb.ipynb")
    compile_notebook_to_api(str(nb), str(tmp_path / "app" / "app.py"))
    _stamp(tmp_path / "app", version if version else generator_version())
    compile_notebook_to_api(str(nb), str(tmp_path / "app" / "app.py"))
    assert json.loads((tmp_path / "app" / ".compile_metadata.json").read_text())["generator_version"] == generator_version()
