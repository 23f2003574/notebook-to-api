"""`*rest` and `**opts` are in the compile-time OpenAPI and the generated SDK, and the live app takes exactly them."""
import importlib
import json
import subprocess
import sys
from pathlib import Path

import nbformat
import pytest
from fastapi.testclient import TestClient

from backend.compiler import compile_notebook
from backend.exporters.static_openapi import build_static_openapi
from backend.parser.ast_parser import extract_functions_from_code

ROOT = Path(__file__).resolve().parent.parent
SOURCE = "def kw(a: int, /, b: int = 2, *rest: int, flag: bool = False, **opts) -> int:\n    return a + b + sum(rest) + len(opts) + (100 if flag else 0)\n"


def _schema(source=SOURCE, name="kw"):
    document, _ = build_static_openapi(extract_functions_from_code(source))
    return document["paths"][f"/{name}"]["post"]["requestBody"]["content"]["application/json"]["schema"]


def test_static_schema_has_every_parameter_kind():
    schema = _schema()
    assert list(schema["properties"]) == ["a", "b", "rest", "flag", "opts"] and schema["required"] == ["a"]
    assert schema["properties"]["rest"] == {"type": "array", "items": {"type": "integer"}, "default": []}
    assert schema["properties"]["opts"]["type"] == "object" and schema["properties"]["opts"]["default"] == {}
    assert schema["properties"]["flag"]["default"] is False and schema["properties"]["b"]["default"] == 2


def test_unannotated_variadics_are_untyped_but_present():
    schema = _schema("def f(a, *args, **kw):\n    return a\n", "f")
    assert {"a", "args", "kw"} <= set(schema["properties"]) and schema["required"] == ["a"]


@pytest.fixture(scope="module")
def compiled(tmp_path_factory):
    base = tmp_path_factory.mktemp("variadic")
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell(SOURCE)]
    nbformat.write(nb, str(base / "n.ipynb"))
    compile_notebook(str(base / "n.ipynb"), str(base / "out"))
    return base


def test_sdk_request_model_carries_the_variadic_fields(compiled):
    for language, needles in (("python", ("rest: List[int]", "opts: Dict[str, Any]")), ("typescript", ("rest?:", "opts?:"))):
        out = compiled / f"sdk.{language}"
        result = subprocess.run([sys.executable, "-m", "backend.cli", "export-sdk", "--app-dir", str(compiled / "out"), "--language", language, "--output", str(out)],
                                cwd=ROOT, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        text = out.read_text()
        assert all(n in text for n in needles), (language, needles)


def test_live_app_and_static_contract_agree_end_to_end(compiled, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS", "0")
    monkeypatch.setenv("NOTEBOOK_API_KEY", "variadic-test-key-123456")
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_EXECUTION", "0")
    monkeypatch.syspath_prepend(str(compiled))
    before = set(sys.modules)
    try:
        client = TestClient(importlib.import_module("out.app").app)
        live = client.get("/openapi.json").json()
        static = json.loads((compiled / "out" / "openapi.json").read_text())
        key = {"X-API-Key": "variadic-test-key-123456"}
        live_props = set(live["components"]["schemas"]["KwRequest"]["properties"])
        assert live_props == set(static["paths"]["/kw"]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"])
        assert client.post("/kw", json={"a": 1}, headers=key).json() == {"result": 3}  # empty variadics
        body = {"a": 1, "b": 2, "rest": [3, 4], "flag": True, "opts": {"x": 1}}
        assert client.post("/kw", json=body, headers=key).json() == {"result": 1 + 2 + 7 + 1 + 100}
    finally:
        for name in set(sys.modules) - before:
            del sys.modules[name]
