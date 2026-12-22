"""Functions whose own `def` can only run in the isolated child still get a working endpoint."""
import json
import os
import subprocess
import sys
from pathlib import Path

from backend.compiler import compile_notebook

ROOT = Path(__file__).resolve().parents[1]
NOTEBOOK = '''
import functools, os
from datetime import date

def times(k):
    def decorate(fn):
        @functools.wraps(fn)
        def inner(*args, **kwargs):
            return fn(*args, **kwargs) * k
        return inner
    return decorate

@times(3)
def decorated(n: int = 2) -> int:
    return n

def computed(name: str = os.getenv("NB_UNSET_NAME", "dflt"), n: int = max(1, 2), *, d: date = date.fromisoformat("2024-01-02")) -> list:
    return [name, n, str(d)]

SIZE = len("abcd")

def from_constant(n: int = SIZE, /) -> int:
    return n
'''
CALL = '''
import json, sys
import app
from fastapi.testclient import TestClient
client = TestClient(app.app)
def post(name, body):
    response = client.post("/" + name, json=body, headers={"X-API-Key": app.API_KEYS[0]})
    return [response.status_code, response.json().get("result")]
schema = client.get("/openapi.json").json()["components"]["schemas"]["ComputedRequest"]
print("OUT" + json.dumps({
    "decorated": post("decorated", {}), "decorated4": post("decorated", {"n": 4}), "computed": post("computed", {}),
    "partly": post("computed", {"n": 9}), "constant": post("from_constant", {}), "bad": post("computed", {"n": "x"})[0],
    "required": schema.get("required", []), "n": schema["properties"]["n"]["type"]}))
'''


def test_computed_defaults_and_decorators_with_arguments(tmp_path):
    notebook = tmp_path / "nb.ipynb"
    notebook.write_text(json.dumps({"cells": [{"cell_type": "code", "metadata": {}, "source": NOTEBOOK, "outputs": [], "execution_count": None}],
                                    "metadata": {}, "nbformat": 4, "nbformat_minor": 5}), encoding="utf-8")
    out = tmp_path / "deferred_app"
    compile_notebook(str(notebook), str(out))
    done = subprocess.run([sys.executable, "-W", "ignore", "-c", CALL], cwd=out, capture_output=True, text=True, timeout=120,
                          env={**os.environ, "PYTHONPATH": f"{out}{os.pathsep}{ROOT}", "NOTEBOOK_API_ISOLATE_EXECUTION": "1"})
    assert done.returncode == 0, done.stderr[-3000:]
    result = json.loads(done.stdout.split("OUT", 1)[1])
    assert result == {"decorated": [200, 6], "decorated4": [200, 12], "computed": [200, ["dflt", 2, "2024-01-02"]],
                      "partly": [200, ["dflt", 9, "2024-01-02"]], "constant": [200, 4], "bad": 422, "required": [], "n": "integer"}
