"""Python forms notebooks use (constants in limits, Field defaults, aliases, awaits) behave the same in the compiled app."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from backend.compiler import compile_notebook
from backend.exporters.static_openapi import collect_models, type_schema
from backend.runtime.confined_notebook import load_confined_notebook

ROOT = Path(__file__).resolve().parents[1]


def answers(tmp_path, source, calls, name="limits_app"):
    """Compile `source` and return [status, result] per (function, body), then the request properties of each function."""
    notebook = tmp_path / "nb.ipynb"
    notebook.write_text(json.dumps({"cells": [{"cell_type": "code", "metadata": {}, "source": source, "outputs": [], "execution_count": None}],
                                    "metadata": {}, "nbformat": 4, "nbformat_minor": 5}), encoding="utf-8")
    out = tmp_path / name
    compile_notebook(str(notebook), str(out))
    script = (
        "import json, sys, app\nfrom fastapi.testclient import TestClient\nc = TestClient(app.app)\nout = []\n"
        "for name, body in json.loads(sys.argv[1]):\n"
        "    r = c.post('/' + name, json=body, headers={'X-API-Key': app.API_KEYS[0]})\n"
        "    out.append([r.status_code, r.json().get('result')])\n"
        "print('OUT' + json.dumps([out, c.get('/openapi.json').json()]))")
    done = subprocess.run([sys.executable, "-W", "ignore", "-c", script, json.dumps(calls)], cwd=out, capture_output=True, text=True,
                          timeout=120, env={**os.environ, "PYTHONPATH": f"{out}{os.pathsep}{ROOT}",
                                            "NOTEBOOK_API_ISOLATE_EXECUTION": "1"})
    assert done.returncode == 0, done.stderr[-3000:]
    results, live = json.loads(done.stdout.split("OUT", 1)[1])
    return results, live, json.loads((out / "openapi.json").read_text(encoding="utf-8"))


def test_a_field_limit_may_name_a_notebook_constant(tmp_path):
    source = ("from typing import Annotated, Optional\nfrom pydantic import Field\nLOW, WORD = 3, 'ab'\n"
              "def f(n: Annotated[int, Field(ge=LOW, description='LOW')], m: Optional[Annotated[int, Field(lt=LOW * 2)]] = None) -> int:\n    return n\n")
    results, live, _ = answers(tmp_path, source, [["f", {"n": 3}], ["f", {"n": 2}], ["f", {"n": 3, "m": 6}]])
    assert results == [[200, 3], [422, None], [422, None]]
    assert live["components"]["schemas"]["FRequest"]["properties"]["n"]["minimum"] == 3


def test_a_field_call_used_as_a_parameter_default(tmp_path):
    source = ("from pydantic import Field\nfrom datetime import date\nBASE = 2\n"
              "def f(s: str = Field('ab', min_length=2, description='a word'), n: int = Field(BASE, le=5), xs: list[int] = Field(default_factory=list),\n"
              "      d: date = Field(default=date(2024, 1, 2)), *, k: float = Field(1.5)) -> list:\n    return [s, n, xs, str(d), k]\n"
              "def g(n: int = Field(..., ge=1)) -> int:\n    return n\n")
    calls = [["f", {}], ["f", {"s": "x"}], ["f", {"n": 6}], ["f", {"n": 5, "xs": [1]}], ["g", {}], ["g", {"n": 0}], ["g", {"n": 1}]]
    results, live, static = answers(tmp_path, source, calls)
    assert results == [[200, ["ab", 2, [], "2024-01-02", 1.5]], [422, None], [422, None], [200, ["ab", 5, [1], "2024-01-02", 1.5]],
                       [422, None], [422, None], [200, 1]]
    served = live["components"]["schemas"]["FRequest"]["properties"]["s"]
    published = static["paths"]["/f"]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]["s"]
    assert published == {key: value for key, value in served.items() if key != "title"}
    assert published == {"type": "string", "minLength": 2, "description": "a word", "default": "ab"}


ALIASES = '''
from typing import Annotated, NamedTuple, NewType, TypeVar
import collections
from pydantic import Field
Rows = list[float]
Table = dict[str, Rows]
UserId = NewType("UserId", int)
T = TypeVar("T")
MOST = 3
class Point(NamedTuple):
    x: int
    label: str = "q"
def f(rows: Rows, table: Table, user: UserId, items: list[T], seen: frozenset[int], last: collections.deque, point: Point,
      n: Annotated[int, Field(le=MOST)]) -> float:
    return sum(rows)
'''


def _untitled(schema):
    if isinstance(schema, dict):
        return {key: _untitled(value) for key, value in schema.items() if key not in ("title", "description")}
    return [_untitled(item) for item in schema] if isinstance(schema, list) else schema


def test_type_aliases_are_described_at_compile_time_as_the_app_serves_them(tmp_path):
    body = {"rows": [1.5], "table": {"a": [1]}, "user": 1, "items": [1], "seen": [1], "last": [], "point": [1], "n": 3}
    results, live, static = answers(tmp_path, ALIASES, [["f", body]])
    assert results == [[200, 1.5]]
    published = static["paths"]["/f"]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]
    schemas = live["components"]["schemas"]
    served = {name: schemas["Point"] if "$ref" in field else field for name, field in schemas["FRequest"]["properties"].items()}
    assert published == _untitled(served)


@pytest.mark.skipif(sys.version_info < (3, 12), reason="the type statement is new in Python 3.12")
def test_a_type_statement_is_a_real_type(tmp_path):
    source = "type Rows = list[float]\ndef f(rows: Rows) -> float:\n    return sum(rows)\n"
    results, _, static = answers(tmp_path, source, [["f", {"rows": [1, 2]}], ["f", {"rows": "x"}]])
    assert results == [[200, 3.0], [422, None]]
    schema = static["paths"]["/f"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert schema["properties"]["rows"] == {"type": "array", "items": {"type": "number"}}


def test_a_recursive_alias_and_a_rebound_name_are_not_guessed():
    models = collect_models(["Tree = dict[str, 'Tree']\nROWS = list[int]\nfor ROWS in range(3): pass\n"])
    assert type_schema("Tree", set(), models)["type"] == "object"
    assert type_schema("ROWS", set(), models) == {"x-unsupported-type": "ROWS"}


def test_an_async_function_that_awaits_and_a_top_level_await(tmp_path):
    source = ("import asyncio\nrows = []\nasync def fetch(n: int = 2) -> int:\n    await asyncio.sleep(0)\n    return n * 10\n"
              "rows = await fetch(3)\nkept = [rows]\n"
              "async def stream(n: int = 2):\n    for i in range(n):\n        await asyncio.sleep(0)\n        yield i\n"
              "def total() -> list:\n    return kept\n")
    results, _, _ = answers(tmp_path, source, [["fetch", {}], ["fetch", {"n": 5}], ["stream", {}], ["total", {}]])
    assert results == [[200, 20], [200, 50], [200, [0, 1]], [200, [30]]]


def test_notebook_classes_can_be_pickled_and_sent_to_a_process_pool(tmp_path):
    source = ("import multiprocessing as mp\nimport pickle\nclass Point:\n    def __init__(self, x): self.x = x\n"
              "def square(p):\n    return p.x * p.x\n"
              "def roundtrip() -> int:\n    return pickle.loads(pickle.dumps(Point(3))).x\n"
              "def pooled() -> list:\n    with mp.get_context('fork').Pool(2) as pool:\n        return pool.map(square, [Point(2), Point(3)])\n")
    results, _, _ = answers(tmp_path, source, [["roundtrip", {}], ["pooled", {}]], name="pickling_app")
    assert results == [[200, 3], [200, [4, 9]]]


def test_loading_a_notebook_leaves_its_package_name_free_in_the_server(tmp_path):
    (tmp_path / "notebook_module.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    load_confined_notebook(tmp_path / "notebook_module.py", "free_package_name.runtime.notebook_module")
    assert "free_package_name" not in sys.modules
