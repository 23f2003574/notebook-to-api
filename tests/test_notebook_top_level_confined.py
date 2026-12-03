"""Notebook top-level code runs in the isolated child, never in the server process."""
import json
import os
import subprocess
import sys
import textwrap

import nbformat
import pytest

from backend.compiler import compile_notebook_to_api

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="isolation needs Linux")

NOTEBOOK = '''
import os, socket
from pydantic import BaseModel
open(os.environ["MARKER"], "a").write("top-level ran in pid %d\\n" % os.getpid())
open(os.environ["MARKER"] + ".env", "w").write(repr({k: v for k, v in os.environ.items() if "KEY" in k or "SECRET" in k}))
try:
    socket.socket(socket.AF_INET, socket.SOCK_STREAM).connect(("203.0.113.1", 9))
    NET = "reachable"
except Exception as exc:
    NET = "blocked"
THRESHOLD = 7
TABLE = {"a": 1}

class Box(BaseModel):
    n: int

def net_state() -> str:
    return NET

def scaled(box: Box, k: int = THRESHOLD) -> int:
    return box.n * k + TABLE["a"]

async def ascaled(x: int) -> int:
    return x + THRESHOLD

def boom_at_init() -> int:
    return 1
'''

DRIVER = '''
import json, os, sys
from fastapi.testclient import TestClient
sys.path.insert(0, sys.argv[1])
import app as generated
client = TestClient(generated.app, headers={"X-API-Key": "service-secret"})
out = {"startup_marker": os.path.exists(os.environ["MARKER"])}
out["net"] = client.post("/net_state", json={}).json()
out["scaled"] = client.post("/scaled", json={"box": {"n": 3}}).json()
out["ascaled"] = client.post("/ascaled", json={"x": 1}).json()
out["scaled2"] = client.post("/scaled", json={"box": {"n": 4}, "k": 2}).json()
out["marker_lines"] = open(os.environ["MARKER"]).read().count("top-level ran")
out["pids_differ"] = all(str(os.getpid()) not in l.split("pid ")[1] for l in open(os.environ["MARKER"]).read().splitlines())
out["env"] = open(os.environ["MARKER"] + ".env").read()
print("RESULT" + json.dumps(out))
'''


def test_top_level_code_never_runs_in_the_server_and_runs_confined_per_call(tmp_path):
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell(NOTEBOOK))
    path = tmp_path / "n.ipynb"
    nbformat.write(nb, path)
    out = tmp_path / "gen"
    out.mkdir()
    compile_notebook_to_api(str(path), str(out / "app.py"))
    marker = tmp_path / "marker"
    env = {**os.environ, "MARKER": str(marker), "NOTEBOOK_API_KEY": "service-secret", "NOTEBOOK_API_ISOLATE_EXECUTION": "1",
           "NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK": "0", "OPENAI_API_KEY": "sk-host-secret"}
    done = subprocess.run([sys.executable, "-c", textwrap.dedent(DRIVER), str(out)], capture_output=True, text=True, env=env, cwd=out, timeout=180)
    assert done.returncode == 0, done.stderr[-3000:]
    result = json.loads(done.stdout.split("RESULT", 1)[1])
    assert result["startup_marker"] is False  # importing the app ran none of the notebook's top-level statements
    assert result["net"]["result"] == "blocked"
    assert result["scaled"]["result"] == 22 and result["scaled2"]["result"] == 9 and result["ascaled"]["result"] == 8
    assert result["marker_lines"] == 4 and result["pids_differ"]
    assert "service-secret" not in result["env"] and "sk-host-secret" not in result["env"]


def test_the_loader_runs_only_declarations_and_refuses_to_initialise_in_the_server(tmp_path):
    from backend.runtime.confined_notebook import load_confined_notebook
    marker = tmp_path / "ran"
    src = tmp_path / "notebook_module.py"
    src.write_text(f"from pydantic import Field\nLIMIT = 3\nopen({str(marker)!r}, 'w').write('x')\n"
                   "def f(n: int = Field(1)) -> int:\n    return n + LIMIT\n")
    module = load_confined_notebook(src, "confined_unit_a")
    assert not marker.exists() and module.LIMIT == 3
    with pytest.raises(RuntimeError, match="isolated child"):
        module.f(1)
    from backend.runtime.isolated_execution import run_isolated
    assert run_isolated(module.f, (2,), timeout=20) == 5 and marker.exists()  # the child ran the top-level write


def test_an_initialisation_failure_is_reported_per_call_and_does_not_stop_the_server(tmp_path):
    from backend.runtime.confined_notebook import load_confined_notebook
    from backend.runtime.isolated_execution import IsolatedExecutionError, run_isolated
    src = tmp_path / "notebook_module.py"
    src.write_text("def f() -> int:\n    return 1\n1 / 0\n")
    module = load_confined_notebook(src, "confined_unit_b")
    for _ in range(2):
        with pytest.raises(IsolatedExecutionError, match="ZeroDivisionError"):
            run_isolated(module.f, timeout=20)
