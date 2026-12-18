import importlib
import sys

import nbformat
import pytest
from fastapi.testclient import TestClient

from backend.compiler import compile_notebook

SOURCE = '''from decimal import Decimal

def a() -> float:
    return float("nan")

def b() -> dict:
    return {"v": [1.0, float("inf"), -float("inf")], "n": {"deep": float("nan")}}

def c() -> float:
    return float("-inf")

def d() -> float:
    return float("inf")

def e() -> object:
    return Decimal("NaN")

def f() -> dict:
    return {"x": 1.5, "y": [1, 2, 3], "z": 2.5}
'''
H = {"X-API-Key": "nf-key"}


def _client(tmp_path, monkeypatch, mode):
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell(SOURCE)]
    nbformat.write(nb, str(tmp_path / "nb.ipynb"))
    pkg = f"nfapp_{mode or 'default'}"
    compile_notebook(str(tmp_path / "nb.ipynb"), str(tmp_path / pkg))
    monkeypatch.setenv("NOTEBOOK_API_KEY", "nf-key")
    if mode:
        monkeypatch.setenv("NOTEBOOK_API_NON_FINITE", mode)
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in [m for m in sys.modules if m.startswith(pkg)]:
        del sys.modules[name]
    return TestClient(importlib.import_module(f"{pkg}.app").app, raise_server_exceptions=False)


def test_default_keeps_null(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch, None)
    assert c.post("/a", json={}, headers=H).json() == {"result": None}
    assert c.post("/b", json={}, headers=H).json()["result"] == {"v": [1.0, None, None], "n": {"deep": None}}
    assert c.post("/c", json={}, headers=H).json() == {"result": None}


def test_string_mode_keeps_the_information(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch, "string")
    assert c.post("/a", json={}, headers=H).json() == {"result": "NaN"}
    assert c.post("/b", json={}, headers=H).json()["result"] == {"v": [1.0, "Infinity", "-Infinity"], "n": {"deep": "NaN"}}
    assert c.post("/c", json={}, headers=H).json() == {"result": "-Infinity"}
    assert c.post("/d", json={}, headers=H).json() == {"result": "Infinity"}
    assert c.post("/e", json={}, headers=H).json() == {"result": "NaN"}


def test_strict_mode_refuses_with_a_clear_error_and_passes_finite_values(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch, "strict")
    for path in ("a", "b", "c", "d", "e"):
        r = c.post(f"/{path}", json={}, headers=H)
        assert r.status_code == 500 and "non-finite number" in r.json()["detail"]
    assert "NaN" in c.post("/a", json={}, headers=H).json()["detail"]
    assert c.post("/f", json={}, headers=H).json()["result"] == {"x": 1.5, "y": [1, 2, 3], "z": 2.5}


NUMPY_SOURCE = "import numpy as np\n\ndef n64() -> float:\n    return np.float64('nan')\n\ndef n32() -> float:\n    return np.float32('inf')\n"


def test_numpy_scalars_follow_the_same_policy(tmp_path, monkeypatch):
    pytest.importorskip("numpy")
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell(NUMPY_SOURCE, id="c1")]
    nbformat.write(nb, str(tmp_path / "nb.ipynb"))
    compile_notebook(str(tmp_path / "nb.ipynb"), str(tmp_path / "nfnp"))
    monkeypatch.setenv("NOTEBOOK_API_KEY", "nf-key")
    monkeypatch.setenv("NOTEBOOK_API_NON_FINITE", "string")
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in [m for m in sys.modules if m.startswith("nfnp")]:
        del sys.modules[name]
    client = TestClient(importlib.import_module("nfnp.app").app, raise_server_exceptions=False)
    assert client.post("/n64", json={}, headers=H).json() == {"result": "NaN"}
    assert client.post("/n32", json={}, headers=H).json() == {"result": "Infinity"}


def test_invalid_mode_fails_at_startup(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="NOTEBOOK_API_NON_FINITE"):
        _client(tmp_path, monkeypatch, "banana")
