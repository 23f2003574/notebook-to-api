"""Callables bound by assignment are reported across cells, with annotations and callable instances included."""
import json
import os
import subprocess
import sys
from pathlib import Path

from backend.inspector import inspect_notebook_data

ROOT = str(Path(__file__).resolve().parent.parent)
CELLS = [
    "import functools\nfrom typing import Callable\ndef base(x: int, y: int = 2) -> int:\n    return x + y\n"
    "class Handler:\n    def __init__(self):\n        self.n = 1\n    @property\n    def size(self):\n        return 1\n"
    "    def __call__(self, a: int) -> int:\n        return a\n    def helper(self):\n        return 2\n",
    "alias = base\ntyped: Callable[[int], int] = lambda x: x\nhandler = Handler()\npart = functools.partial(base, int('1'))\n"
    "plain = Handler\nnumber: int = 3\n",
]


def _skipped(tmp_path):
    nb = tmp_path / "n.ipynb"
    nb.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": c} for c in CELLS]}))
    return nb, {s["name"]: s["reason"] for s in inspect_notebook_data(str(nb))["skipped_functions"]}


def test_cross_cell_alias_annotated_lambda_and_callable_instance_are_reported(tmp_path):
    _, skipped = _skipped(tmp_path)
    assert "'base'" in skipped["alias"]
    assert "typed" not in skipped  # an annotated lambda is exposed as an endpoint (see test_lambda_assigned_endpoints)
    assert "__call__" in skipped["handler"]
    assert "partial" in skipped["part"]


def test_values_classes_dunders_and_properties_are_not_noise(tmp_path):
    _, skipped = _skipped(tmp_path)
    assert not {"number", "plain", "__init__", "__call__", "size", "base"} & set(skipped)
    assert "helper" in skipped  # a real method still says why it has no endpoint


def test_compile_reports_them_and_serves_only_the_def(tmp_path):
    nb, _ = _skipped(tmp_path)
    r = subprocess.run([sys.executable, "-W", "ignore", "-m", "backend.cli", "compile", str(nb), "--output", str(tmp_path / "o"),
                        "--no-resolve-versions", "--allow-import-errors"], capture_output=True, text=True, timeout=300,
                       cwd=tmp_path, env={**os.environ, "PYTHONPATH": ROOT})
    assert r.returncode == 0, r.stdout + r.stderr
    for name in ("alias", "handler", "part"):
        assert f"  {name}: " in r.stdout
    assert "  typed: " not in r.stdout
    paths = json.loads((tmp_path / "o" / "openapi.json").read_text())["paths"]
    assert {"/base", "/typed"} <= set(paths) and not {"/alias", "/handler", "/part"} & set(paths)
