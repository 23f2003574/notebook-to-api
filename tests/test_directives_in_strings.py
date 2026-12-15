"""Directive-shaped text inside a string literal is documentation, never a directive."""
import json
import re

import pytest

from backend import compiler as c
from backend.compiler import compile_notebook

DIRECTIVES = ["timeout 1", "tag Admin", "cache 60", "rate-limit 1", "background", "deprecated"]
EXTRACTORS = {
    "timeout 1": c._extract_timeout_overrides,
    "tag Admin": c._extract_tag_overrides,
    "cache 60": c._extract_cache_overrides,
    "rate-limit 1": c._extract_rate_limit_overrides,
    "background": c._extract_background_overrides,
    "deprecated": c._extract_deprecated_functions,
}


def _in_string(directive):
    return f"NOTE = '''\n# notebook-to-api: {directive}\ndef f(a: int):\n'''\ndef f(a: int):\n    return a\n"


def _real(directive):
    return f"# notebook-to-api: {directive}\ndef f(a: int):\n    return a\n"


def _routes(tmp_path, cells):
    nb = {"cells": [{"cell_type": "code", "metadata": {}, "source": s, "outputs": [], "execution_count": None} for s in cells],
          "metadata": {}, "nbformat": 4, "nbformat_minor": 5}
    path = tmp_path / "nb.ipynb"
    path.write_text(json.dumps(nb))
    out = tmp_path / "out"
    compile_notebook(str(path), str(out))
    return set(re.findall(r'@app\.post\("(/[A-Za-z_0-9]+)"', (out / "app.py").read_text()))


@pytest.mark.parametrize("directive", DIRECTIVES)
def test_directive_inside_a_string_is_inert(directive):
    assert not EXTRACTORS[directive]([_in_string(directive)])


@pytest.mark.parametrize("directive", DIRECTIVES)
def test_real_directive_still_applies(directive):
    assert "f" in EXTRACTORS[directive]([_real(directive)])


def test_private_directive_inside_a_string_keeps_the_endpoint(tmp_path):
    assert "/victim" in _routes(tmp_path, [_in_string("private").replace("def f", "def victim"), "def real(a: int):\n    return a\n"])


def test_real_private_directive_still_removes_the_endpoint(tmp_path):
    routes = _routes(tmp_path, ["# notebook-to-api: private\ndef hidden(a: int):\n    return a\n", "def real(a: int):\n    return a\n"])
    assert "/hidden" not in routes and "/real" in routes


def test_decorator_text_inside_a_docstring_keeps_the_endpoint(tmp_path):
    cells = ["def helper(x: int):\n    return x\n",
             "def target(x: int):\n    '''Usage:\n    @helper\n    def f(): ...\n    '''\n    return x\n"]
    assert {"/helper", "/target"} <= _routes(tmp_path, cells)


def test_a_real_decorator_still_makes_the_helper_private():
    cells = ["def deco(fn):\n    return fn\n", "@deco\ndef g(x: int):\n    return x\n"]
    assert "deco" in c._extract_private_function_names(cells)
    assert "deco" not in c._extract_private_function_names(["def deco(fn):\n    return fn\n", "'''\n@deco\n'''\n"])


def test_strings_and_real_directives_in_one_cell_do_not_interfere():
    cell = "'''\n# notebook-to-api: timeout 1\ndef a(x: int):\n'''\n# notebook-to-api: timeout 7\ndef b(x: int):\n    return x\n"
    assert c._extract_timeout_overrides([cell]) == {"b": 7}
