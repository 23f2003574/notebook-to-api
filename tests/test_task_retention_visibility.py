import importlib
import sys
import time

import nbformat
import pytest
from fastapi.testclient import TestClient

from backend.compiler import compile_notebook

H = {"X-API-Key": "ret-key"}
SOURCE = "# notebook-to-api: background\ndef work(x: int) -> int:\n    return x * 2\n"


@pytest.fixture
def module(tmp_path, monkeypatch):
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell(SOURCE)]
    nbformat.write(nb, str(tmp_path / "nb.ipynb"))
    compile_notebook(str(tmp_path / "nb.ipynb"), str(tmp_path / "retapp"))
    monkeypatch.setenv("NOTEBOOK_API_KEY", "ret-key")
    monkeypatch.setenv("NOTEBOOK_API_TASK_TTL_SECONDS", "3600")
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in [m for m in sys.modules if m.startswith("retapp")]:
        del sys.modules[name]
    return importlib.import_module("retapp.app")


def test_finished_task_reports_when_it_will_expire(module):
    client = TestClient(module.app)
    task_id = client.post("/work", json={"x": 2}, headers=H).json()["task_id"]
    task = client.get(f"/tasks/{task_id}", headers=H).json()
    assert task["status"] == "completed"
    assert task["expires_at"] == pytest.approx(task["finished_at"] + 3600)
    listed = client.get("/tasks", headers=H).json()["tasks"][task_id]
    assert listed["expires_at"] == task["expires_at"]


def test_running_task_has_no_expiry(module):
    module.TASKS["live"] = {"status": "processing", "created_at": time.time()}
    assert "expires_at" not in TestClient(module.app).get("/tasks/live", headers=H).json()


def test_expired_task_answers_410_and_unknown_or_deleted_stays_404(module, monkeypatch):
    client = TestClient(module.app)
    task_id = client.post("/work", json={"x": 2}, headers=H).json()["task_id"]
    other = client.post("/work", json={"x": 3}, headers=H).json()["task_id"]
    module.TASKS[task_id]["finished_at"] = time.time() - 7200
    r = client.get(f"/tasks/{task_id}", headers=H)
    assert r.status_code == 410 and "expired" in r.json()["detail"] and "3600" in r.json()["detail"]
    assert client.get("/tasks/never-existed", headers=H).status_code == 404
    assert client.delete(f"/tasks/{other}", headers=H).status_code == 200
    assert client.get(f"/tasks/{other}", headers=H).status_code == 404  # deleted on purpose, not expired


def test_expired_id_memory_is_bounded(module):
    client = TestClient(module.app)
    monkeypatch_max = module._EXPIRED_TASK_IDS_MAX
    for i in range(monkeypatch_max + 5):
        module.EXPIRED_TASK_IDS[f"old{i}"] = 1.0
    module.TASKS["x"] = {"status": "completed", "created_at": 1.0, "finished_at": 1.0}
    client.get("/tasks", headers=H)  # sweep
    assert len(module.EXPIRED_TASK_IDS) <= monkeypatch_max
