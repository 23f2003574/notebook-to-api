"""`validate` resolves the notebook dependency graph: deterministic edges, and cycles, gaps and ambiguity fail."""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent.parent)


def _nb(path, *sources):
    path.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": s} for s in sources]}))


def _validate(folder, name="main.ipynb"):
    env = {**{k: v for k, v in os.environ.items() if not k.startswith(("NOTEBOOK_API_", "PYTEST"))}, "PYTHONPATH": ROOT}
    r = subprocess.run([sys.executable, "-W", "ignore", "-m", "backend.cli", "validate", name, "--json"],
                       capture_output=True, text=True, timeout=300, cwd=folder, env=env)
    return r.returncode, json.loads(r.stdout)


def _stage(out):
    return next(s for s in out["stages"] if s["stage"] == "notebook_dependencies")


FN = "def f(a: int) -> int:\n    return a\n"


def test_multi_level_graph_is_deterministic(tmp_path):
    _nb(tmp_path / "main.ipynb", "%run b.ipynb\n%run a.ipynb\n" + FN)
    _nb(tmp_path / "a.ipynb", "%run c.ipynb\nA = 1\n")
    _nb(tmp_path / "b.ipynb", "B = 2\n")
    _nb(tmp_path / "c.ipynb", "C = 3\n")
    code, first = _validate(tmp_path)
    assert code == 0 and _stage(first)["status"] == "passed"
    assert _stage(first)["graph"] == {"a.ipynb": ["c.ipynb"], "main.ipynb": ["a.ipynb", "b.ipynb"]}
    assert _validate(tmp_path)[1]["stages"] == first["stages"]


def test_a_cycle_fails_with_the_chain(tmp_path):
    _nb(tmp_path / "main.ipynb", "%run a.ipynb\n" + FN)
    _nb(tmp_path / "a.ipynb", "%run b.ipynb\n")
    _nb(tmp_path / "b.ipynb", "%run a.ipynb\n")
    code, out = _validate(tmp_path)
    assert code == 2 and _stage(out)["status"] == "failed" and "a.ipynb -> b.ipynb -> a.ipynb" in _stage(out)["detail"]


def test_a_missing_notebook_fails(tmp_path):
    _nb(tmp_path / "main.ipynb", "%run gone.ipynb\n" + FN)
    code, out = _validate(tmp_path)
    assert code == 2 and "does not exist" in _stage(out)["detail"]


def test_ambiguous_import_between_module_and_notebook_fails(tmp_path):
    _nb(tmp_path / "main.ipynb", "import helperx\n" + FN)
    _nb(tmp_path / "helperx.ipynb", "X = 1\n")
    (tmp_path / "helperx.py").write_text("X = 2\n")
    code, out = _validate(tmp_path)
    assert code == 2 and "ambiguous" in _stage(out)["detail"]
