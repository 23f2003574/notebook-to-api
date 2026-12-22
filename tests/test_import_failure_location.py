"""An import failure names the notebook cell and line, and `compile anyway` accepts only a notebook's own failure."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import backend.routes.upload as upload
from backend.compiler import compile_notebook
from backend.dashboard import app
from backend.notebook_location import describe_position, notebook_position
from tests.live_service import write_notebook

client = TestClient(app, raise_server_exceptions=False)
FN = "def f(x: int) -> int:\n    return x"


def _runtime_line(output, text):
    lines = (Path(output) / "runtime" / "notebook_module.py").read_text().split("\n")
    return next(n for n, line in enumerate(lines, 1) if text in line)


def _locate(tmp_path, *cells, text):
    notebook = write_notebook(tmp_path / "nb.ipynb", *cells)
    compile_notebook(str(notebook), str(tmp_path / "loc_app"))
    line = _runtime_line(tmp_path / "loc_app", text)
    return notebook_position(f"RuntimeError: x at notebook_module.py:{line} in <module>", str(notebook), str(tmp_path / "loc_app"))


@pytest.mark.parametrize("cells, text, cell, line, source", [
    (["x = 1 / 0", FN], "1 / 0", 1, 1, "x = 1 / 0"),
    ([FN, "a = 1\nb = 2\nboom = a / 0"], "a / 0", 2, 3, "boom = a / 0"),
    (["%matplotlib inline\n!pip install x\nimport os\nboom = 1 / 0", FN], "1 / 0", 1, 4, "boom = 1 / 0"),
    (["import os", FN, "def g(y: int) -> int:\n    return y", "%time\ng(1 / 0)"], "1 / 0", 4, 2, "g(1 / 0)"),
    # Everything that adds, rewrites or moves lines: a future import in a later cell, display(), `_`, %env.
    (["%env A=1\ndisplay(3)", "from __future__ import annotations\n5", "y = _\nboom = 1 / 0", FN], "1 / 0", 3, 2, "boom = 1 / 0"),
])
def test_the_cell_and_line_are_those_of_the_notebook(tmp_path, cells, text, cell, line, source):
    position = _locate(tmp_path, *cells, text=text)
    assert (position["cell"], position["line"], position["source"]) == (cell, line, source)
    assert f"code cell {cell}, line {line}" in describe_position(position)


def test_cells_run_out_of_order_keep_their_place_in_the_file(tmp_path):
    notebook = write_notebook(tmp_path / "nb.ipynb", "boom = helper / 0", "helper = 1", FN)
    doc = json.loads(notebook.read_text())
    for cell, count in zip(doc["cells"], (3, 1, 2), strict=True):
        cell["execution_count"] = count
    doc["cells"].insert(0, {"cell_type": "markdown", "metadata": {}, "source": "# title"})
    notebook.write_text(json.dumps(doc))
    compile_notebook(str(notebook), str(tmp_path / "ord_app"))
    line = _runtime_line(tmp_path / "ord_app", "helper / 0")
    position = notebook_position(f"(runtime/notebook_module.py line {line})", str(notebook), str(tmp_path / "ord_app"))
    assert position["cell"] == 1 and position["execution_count"] == 3


def test_helper_lines_and_other_messages_have_no_position(tmp_path):
    notebook = write_notebook(tmp_path / "nb.ipynb", "display(1)", FN)
    compile_notebook(str(notebook), str(tmp_path / "h_app"))
    assert notebook_position("notebook_module.py:1", str(notebook), str(tmp_path / "h_app")) is None
    assert notebook_position("no line here", str(notebook), str(tmp_path / "h_app")) is None
    assert notebook_position("notebook_module.py:99999", str(notebook), str(tmp_path / "h_app")) is None
    assert describe_position(None) == ""


@pytest.fixture
def storage(tmp_path, monkeypatch):
    (tmp_path / "uploads").mkdir()
    monkeypatch.setattr(upload, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(upload, "GENERATED_DIR", str(tmp_path / "generated"))
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_EXECUTION", "1")
    return tmp_path


def _compile(tmp_path, *cells, **extra):
    content = write_notebook(tmp_path / "src" / "v.ipynb", *cells).read_bytes()
    client.post("/api/upload?overwrite=true", files={"file": ("v.ipynb", content, "application/json")})
    return client.post("/api/compile", json={"notebook_path": "v.ipynb", **extra})


def test_the_dashboard_names_the_cell(storage):
    failed = _compile(storage, "import os", FN, "%matplotlib inline\nraise RuntimeError('boom')")
    body = failed.json()
    assert failed.status_code == 422 and "boom" in body["detail"]
    assert "(code cell 3, line 2: `raise RuntimeError('boom')`)" in body["detail"]
    assert body["failure_location"]["cell"] == 3 and body["failure_location"]["line"] == 2


def test_a_failure_inside_a_function_called_at_the_top_level(storage):
    body = _compile(storage, "def helper(x: int) -> int:\n    return 1 // x", FN, "helper(0)").json()
    assert body["failure_location"]["cell"] == 1 and body["failure_location"]["line"] == 2


def test_compile_anyway_accepts_the_notebooks_failure_and_says_so(storage):
    assert _compile(storage, FN).status_code == 200
    generated = storage / "generated" / "runtime" / "notebook_module.py"
    assert _compile(storage, "raise RuntimeError('boom')", FN).status_code == 422
    assert "boom" not in generated.read_text()  # the last working app is still there
    accepted = _compile(storage, "raise RuntimeError('boom')", FN, allow_import_errors=True)
    body = accepted.json()
    assert accepted.status_code == 200 and body["status"] == "success" and body["import_validation"]["status"] == "failed"
    assert "endpoints will fail" in body["message"] and "code cell 1, line 1" in body["message"]
    assert "boom" in generated.read_text()


def test_compile_anyway_does_not_hide_a_check_that_could_not_run(storage, monkeypatch):
    monkeypatch.setattr(upload, "_run_compile_smoke_test", lambda *args, **kw: {"passed": False, "detail": "Could not start the smoke test: no memory"})
    refused = _compile(storage, FN, allow_import_errors=True)
    assert refused.status_code == 422 and refused.json()["error"] == "import_validation_unavailable"


def test_the_cli_names_the_cell(tmp_path):
    write_notebook(tmp_path / "nb.ipynb", FN, "a = 1\nb = a / 0")
    result = subprocess.run([sys.executable, "-m", "backend.cli", "compile", "nb.ipynb", "--output", "cli_app", "--no-resolve-versions"],
                            cwd=tmp_path, capture_output=True, text=True, timeout=120,
                            env={**os.environ, "PYTHONPATH": os.getcwd(), "NOTEBOOK_API_ISOLATE_EXECUTION": "1"})
    assert result.returncode == 1 and "(code cell 2, line 2: `b = a / 0`)" in result.stdout
