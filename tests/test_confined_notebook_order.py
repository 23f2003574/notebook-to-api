"""The isolated child must compute what the notebook computes, whichever statements load in the server."""
import inspect
import itertools

import pytest

from backend.runtime.confined_notebook import load_confined_notebook
from backend.runtime.isolated_execution import run_isolated

_COUNTER = itertools.count()


def load(tmp_path, source):
    number = next(_COUNTER)
    folder = tmp_path / f"app{number}"
    folder.mkdir()
    (folder / "notebook_module.py").write_text(source, encoding="utf-8")
    return load_confined_notebook(folder / "notebook_module.py", f"confined_order_{number}")


ORDERED = {
    "list filled by a loop": "xs = []\nfor i in range(3): xs.append(i)\ny = xs + [9]\n",
    "reset after a computed value": "y = divmod(7, 2)\ny = 0\n",
    "value read after a computed rebind": "x = 1\nx = max(5, 7)\ny = x\n",
    "computed from a name bound again later": "x = 1\ny = max(x, 0)\nx = 2\n",
    "swap then augmented assignment": "a, b = 1, 2\na, b = b, a\na += 5\ny = a * 10\n",
    "alias of a mutated list": "xs = [1]\nzs = xs\nxs.append(2)\ny = zs + [3]\n",
    "global changed by a function": "n = 0\ndef inc():\n    global n\n    n += 1\ninc(); inc()\ny = n\n",
    "nested object changed by a function": "r = {'a': [1]}\ninner = r['a']\ndef add(): r['a'].append(5)\nadd()\ny = inner + [0]\n",
    "class attribute": "class C:\n    n = 1\nC.n = 7\ny = C.n\n",
    "class built from a computed value": "x = 1\nx = max(3, 4)\nclass K:\n    v = x\ny = K.v\n",
    "function defined twice": "def g(): return 2\nh = g()\ndef g(): return 3\ny = [h, g()]\n",
    "deleted then bound again": "w = 5\ndel w\nw = 6\ny = w\n",
}


@pytest.mark.parametrize("source", ORDERED.values(), ids=ORDERED.keys())
def test_an_isolated_call_sees_the_values_the_notebook_computed(tmp_path, source):
    source += "def f():\n    return y\n"
    expected: dict = {"__name__": "plain"}
    exec(source, expected)
    assert run_isolated(load(tmp_path, source).f, (), timeout=20) == expected["f"]()


def test_a_default_read_from_a_changed_name_is_the_notebooks_own(tmp_path):
    source = "x = 1\nx = max(5, 7)\ndef f(n=x):\n    return n\nx = 3\n"
    assert run_isolated(load(tmp_path, source).f, (), timeout=20) == 7


def test_names_from_a_trusted_star_import_are_declarative(tmp_path):
    source = ("from datetime import *\nfrom typing import *\nfrom pydantic import *\nUserId = NewType('UserId', int)\n"
              "class M(BaseModel):\n    n: int = Field(2, ge=1)\n"
              "def f(d: date = date(2024, 1, 1), u: UserId = UserId(3)):\n    return d.year\n")
    module = load(tmp_path, source)
    assert module.M().n == 2 and module.UserId(3) == 3


def test_a_star_import_keeps_a_computed_date_default_in_the_schema(tmp_path):
    module = load(tmp_path, "from datetime import *\ndef f(d: date = date(2024, 1, 1)):\n    return d.year\n")
    assert inspect.signature(module.f).parameters["d"].default.isoformat() == "2024-01-01"
    assert run_isolated(module.f, (), timeout=20) == 2024


def test_recursion_reaches_the_notebooks_own_depth(tmp_path):
    source = "def depth(n):\n    return 0 if n == 0 else 1 + depth(n - 1)\n"
    assert run_isolated(load(tmp_path, source).depth, (800,), timeout=20) == 800


def test_a_function_defined_before_and_after_deferred_code_is_the_last_one(tmp_path):
    source = "def g():\n    return 1\nfirst = [g()]\ndef g():\n    return 2\nh = [g()]\ndef f():\n    return first + h + [g()]\n"
    assert run_isolated(load(tmp_path, source).f, (), timeout=20) == [1, 2, 2]
