"""Dictionaries with non-string keys answer the same JSON with isolated execution on and off."""
import importlib
import sys

import nbformat
import pytest
from fastapi.testclient import TestClient

from backend.compiler import compile_notebook

SOURCE = '''import datetime, enum
from typing import Dict, Optional

class Color(enum.Enum):
    RED = "red"

def ints() -> Dict[int, str]: return {1: "a", -2: "b"}
def untyped(): return {2024: 5}
def bools(): return {True: 1, False: 0}
def boolmap() -> Dict[bool, int]: return {True: 1}
def mixed() -> dict: return {"s": 0, 1: 1, 2.5: 2, None: 3, True and "t": 4}
def nested() -> dict: return {"years": {2024: {1: [{7: "x"}]}}}
def dates(): return {datetime.date(2026, 1, 2): 1, (1, 2): 2, Color.RED: 3}
def optional() -> Dict[Optional[int], str]: return {1: "a", 2: "b"}
def collide(): return {1: "int", "1": "text"}
def collide_nested(): return {"k": [{None: 1, "null": 2}]}
'''
EXPECTED = {
    "ints": {"1": "a", "-2": "b"}, "untyped": {"2024": 5}, "bools": {"true": 1, "false": 0}, "boolmap": {"true": 1},
    "mixed": {"s": 0, "1": 1, "2.5": 2, "null": 3, "t": 4}, "nested": {"years": {"2024": {"1": [{"7": "x"}]}}},
    "dates": {"2026-01-02": 1, "(1, 2)": 2, "red": 3}, "optional": {"1": "a", "2": "b"},
}


@pytest.fixture(params=["1", "0"], ids=["isolated", "in-process"])
def client(request, tmp_path, monkeypatch):
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell(SOURCE)]
    nbformat.write(nb, str(tmp_path / "nb.ipynb"))
    package = f"mapkeys_{request.param}"
    compile_notebook(str(tmp_path / "nb.ipynb"), str(tmp_path / package))
    monkeypatch.setenv("NOTEBOOK_API_KEY", "map-key")
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_EXECUTION", request.param)
    monkeypatch.syspath_prepend(str(tmp_path))
    app = importlib.import_module(f"{package}.app").app
    with TestClient(app, raise_server_exceptions=False, headers={"X-API-Key": "map-key"}) as test_client:
        yield test_client
    for name in [m for m in sys.modules if m.split(".")[0] == package]:
        del sys.modules[name]


def test_supported_keys_become_the_strings_json_uses(client):
    for name, expected in EXPECTED.items():
        reply = client.post(f"/{name}", json={})
        assert (reply.status_code, reply.json().get("result")) == (200, expected), (name, reply.text)


def test_keys_that_collide_as_text_are_an_error_not_a_lost_value(client):
    for name, text in (("collide", "1 and '1'"), ("collide_nested", "None and 'null'")):
        reply = client.post(f"/{name}", json={})
        assert reply.status_code == 500 and text in reply.json()["detail"], reply.text
