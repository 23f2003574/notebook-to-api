"""Limits written with the notebook's own constants (`Field(ge=LIMIT)`) are enforced by the compiled app."""
import json
import os
import subprocess
import sys
from pathlib import Path

from backend.compiler import compile_notebook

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
                          timeout=120, env={**os.environ, "PYTHONPATH": f"{out}{os.pathsep}{ROOT}"})
    assert done.returncode == 0, done.stderr[-3000:]
    results, live = json.loads(done.stdout.split("OUT", 1)[1])
    return results, live, json.loads((out / "openapi.json").read_text(encoding="utf-8"))


def test_a_field_limit_may_name_a_notebook_constant(tmp_path):
    source = ("from typing import Annotated, Optional\nfrom pydantic import Field\nLOW, WORD = 3, 'ab'\n"
              "def f(n: Annotated[int, Field(ge=LOW, description='LOW')], m: Optional[Annotated[int, Field(lt=LOW * 2)]] = None) -> int:\n    return n\n")
    results, live, _ = answers(tmp_path, source, [["f", {"n": 3}], ["f", {"n": 2}], ["f", {"n": 3, "m": 6}]])
    assert results == [[200, 3], [422, None], [422, None]]
    assert live["components"]["schemas"]["FRequest"]["properties"]["n"]["minimum"] == 3
