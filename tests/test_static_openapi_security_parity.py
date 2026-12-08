"""The compile-time contract declares the API-key scheme and the standard error responses the live app declares."""
import importlib
import json
import sys

import nbformat
import pytest
from fastapi.testclient import TestClient

from backend.compiler import compile_notebook

SOURCE = "def add(a: int, b: int = 2) -> int:\n    return a + b\n\ndef neg(x: float) -> float:\n    return -x\n"


@pytest.fixture(scope="module")
def pair(tmp_path_factory):
    base = tmp_path_factory.mktemp("parity")
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell(SOURCE)]
    nbformat.write(nb, str(base / "n.ipynb"))
    compile_notebook(str(base / "n.ipynb"), str(base / "out"))
    static = json.loads((base / "out" / "openapi.json").read_text())
    mp = pytest.MonkeyPatch()
    mp.setenv("NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS", "0")
    mp.setenv("NOTEBOOK_API_KEY", "parity-test-key-123456")
    mp.syspath_prepend(str(base))
    before = set(sys.modules)
    try:
        live = TestClient(importlib.import_module("out.app").app).get("/openapi.json").json()
    finally:
        for name in set(sys.modules) - before:
            del sys.modules[name]
        mp.undo()
    return static, live


def test_security_scheme_and_requirement_match(pair):
    static, live = pair
    assert static["components"]["securitySchemes"] == live["components"]["securitySchemes"] == {"ApiKeyAuth": {"type": "apiKey", "in": "header", "name": "X-API-Key"}}
    for path, item in static["paths"].items():
        assert item["post"]["security"] == live["paths"][path]["post"]["security"] == [{"ApiKeyAuth": []}]


def test_paths_request_schemas_and_status_codes_match(pair):
    static, live = pair
    assert set(static["paths"]) == {"/add", "/neg"} <= set(live["paths"])  # live adds the app's own utility routes
    for path in static["paths"]:
        assert set(static["paths"][path]["post"]["responses"]) == set(live["paths"][path]["post"]["responses"]) == {"200", "401", "413", "422", "429", "500"}
    assert static["components"]["schemas"]["HTTPValidationError"] == live["components"]["schemas"]["HTTPValidationError"]
    mine, theirs = static["components"]["schemas"]["ValidationError"], live["components"]["schemas"]["ValidationError"]
    assert mine["required"] == theirs["required"] and set(mine["properties"]) <= set(theirs["properties"])  # FastAPI adds optional input/ctx
    props = static["paths"]["/add"]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]
    assert set(props) == set(live["components"]["schemas"]["AddRequest"]["properties"])


def test_422_references_a_schema_that_exists(pair):
    static, _ = pair
    ref = static["paths"]["/add"]["post"]["responses"]["422"]["content"]["application/json"]["schema"]["$ref"]
    assert ref.rsplit("/", 1)[-1] in static["components"]["schemas"]
