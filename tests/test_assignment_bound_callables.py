"""Callables bound by assignment are reported as skipped instead of silently disappearing."""
from backend.parser.ast_parser import extract_skipped_functions_from_code

CODE = '''
import functools
from functools import partial
def f(a: int) -> int:
    return a
sq = lambda x: x * x
part = functools.partial(f, int("10"))  # computed arguments: not readable statically
part2 = partial(len, [1])  # not a notebook function
alias = f
_hidden = lambda: 1
number = 3
made = dict(a=1)
def real(): return 1
'''


def _skipped():
    return {entry["name"]: entry["reason"] for entry in extract_skipped_functions_from_code(CODE)}


def test_partial_bindings_are_reported_with_a_reason_and_lambdas_are_served_instead():
    skipped = _skipped()
    assert "sq" not in skipped  # a lambda is exposed as an endpoint, see test_lambda_assigned_endpoints
    assert "partial" in skipped["part"] and "partial" in skipped["part2"]


def test_an_alias_names_the_function_that_is_served():
    assert "'f'" in _skipped()["alias"]


def test_helpers_values_and_real_functions_are_not_reported():
    skipped = _skipped()
    assert not {"_hidden", "number", "made", "f", "real"} & set(skipped)


def test_compile_output_lists_the_skipped_binding(tmp_path):
    import json, os, subprocess, sys
    from pathlib import Path
    cell = {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": CODE}
    nb = tmp_path / "n.ipynb"
    nb.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [cell]}))
    r = subprocess.run([sys.executable, "-W", "ignore", "-m", "backend.cli", "compile", str(nb), "--output", str(tmp_path / "o"),
                        "--no-resolve-versions", "--allow-import-errors"], capture_output=True, text=True, timeout=300, cwd=tmp_path,
                       env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)})
    assert r.returncode == 0 and "part: bound to" in r.stdout and "sq: bound to" not in r.stdout
    paths = json.loads((tmp_path / "o" / "openapi.json").read_text())["paths"]
    assert "/sq" in paths and "/part" not in paths
