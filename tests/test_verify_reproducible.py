"""verify-reproducible compiles twice and reports differences; compile leaves no bytecode caches behind."""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _nb(path):
    path.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
         "source": "def f(x: int) -> int:\n    return x + 1\n"}]}))
    return path


def _cli(args, cwd):
    return subprocess.run([sys.executable, "-m", "backend.cli", *args], cwd=str(cwd), capture_output=True, text=True,
                          env=dict(os.environ, PYTHONPATH=str(ROOT)), timeout=300)


def test_a_notebook_compiles_reproducibly(tmp_path):
    result = _cli(["verify-reproducible", str(_nb(tmp_path / "nb.ipynb")), "--json"], tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["status"] == "reproducible" and report["differing"] == [] and report["files"] > 5


def test_compile_leaves_no_bytecode_cache_in_the_output(tmp_path):
    nb = _nb(tmp_path / "nb.ipynb")
    assert _cli(["compile", str(nb), "--output", "out", "--no-resolve-versions"], tmp_path).returncode == 0
    assert not (tmp_path / "out" / "__pycache__").exists()
    assert not (tmp_path / "out" / "runtime" / "__pycache__").exists()


def test_a_missing_notebook_is_a_usage_error(tmp_path):
    assert _cli(["verify-reproducible", "nope.ipynb"], tmp_path).returncode == 2
