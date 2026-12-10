"""Compile-time and runtime OpenAPI agree across a corpus of function shapes; drift fails with an actionable diff."""
import importlib
import json
import sys

import nbformat
import pytest
from fastapi.testclient import TestClient

from backend.compiler import compile_notebook
from backend.exporters.openapi_contract import compare_contracts

CORPUS = '''from typing import Literal, Optional

def plain(a: int, b: int = 2) -> int:
    return a + b

def optional(x: Optional[str] = None, flag: bool = False) -> str:
    return x or ""

def containers(items: list[int], mapping: dict[str, float]) -> dict[str, int]:
    return {}

def choice(mode: Literal["fast", "slow"] = "fast") -> str:
    return mode

def nothing() -> str:
    """Takes no arguments."""
    return "ok"

def untyped(a, b=3):
    return a

async def coroutine(n: int) -> int:
    return n
'''
EXPECTED = {"/plain", "/optional", "/containers", "/choice", "/nothing", "/untyped", "/coroutine"}


@pytest.fixture(scope="module")
def pair(tmp_path_factory):
    base = tmp_path_factory.mktemp("corpus")
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell(CORPUS)]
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


def test_the_same_operations_are_declared(pair):
    static, live = pair
    assert set(static["paths"]) == EXPECTED
    missing = EXPECTED - set(live["paths"])
    assert not missing, f"runtime app lacks compile-time operations: {sorted(missing)}"


def test_no_drift_between_compile_time_and_runtime(pair):
    static, live = pair
    findings = compare_contracts(static, live)
    assert not findings, "OpenAPI contract drift:\n" + "\n".join(findings)


def test_the_comparison_reports_actionable_findings():
    static = {"paths": {"/a": {"post": {"security": [{"K": []}], "responses": {"200": {}, "401": {}},
              "requestBody": {"required": True, "content": {"application/json": {"schema": {"required": ["x"], "properties": {"x": {"type": "integer"}}}}}}}},
                        "/gone": {"post": {"responses": {"200": {}}}}}}
    live = {"paths": {"/a": {"post": {"security": [], "responses": {"200": {}, "500": {}},
            "requestBody": {"required": True, "content": {"application/json": {"schema": {"required": [], "properties": {"x": {"type": "string", "description": "d"}}}}}}}}}}
    findings = compare_contracts(static, live)
    text = "\n".join(findings)
    assert "/gone: declared at compile time but not served" in text
    assert "authentication differs" in text and "compile-time-only ['401'], runtime-only ['500']" in text and "request contract differs" in text
    assert compare_contracts(static, live, frozenset({("/a", "security"), ("/a", "responses"), ("/a", "request"), ("/gone", "x")}))[0].startswith("/gone")
    assert compare_contracts(live, live) == []


def test_cli_reports_drift_and_agreement(pair, tmp_path, capsys):
    from backend import cli

    static, live = pair
    (tmp_path / "s.json").write_text(json.dumps(static))
    (tmp_path / "l.json").write_text(json.dumps(live))
    argv = sys.argv
    try:
        sys.argv = ["notebook-to-api", "check-openapi-contract", str(tmp_path / "s.json"), str(tmp_path / "l.json")]
        cli.main()
        assert "agree" in capsys.readouterr().out
        del live["paths"]["/plain"]
        (tmp_path / "l.json").write_text(json.dumps(live))
        with pytest.raises(SystemExit) as err:
            cli.main()
        assert err.value.code == 1 and "/plain" in capsys.readouterr().err
        sys.argv = ["notebook-to-api", "check-openapi-contract", str(tmp_path / "nope.json"), str(tmp_path / "l.json")]
        with pytest.raises(SystemExit) as err:
            cli.main()
        assert err.value.code == 2
    finally:
        sys.argv = argv
