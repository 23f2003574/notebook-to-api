"""When the dashboard stops, its running release checks stop too: each is cancelled, whatever still runs in its
scratch folder is killed with its process group, the folder is removed and the check is recorded "interrupted". At
startup, scratch folders a killed dashboard left behind are removed, unless a running check still uses them."""
import json
import os
import subprocess
import sys
import tempfile
import time

import nbformat
import pytest
from fastapi.testclient import TestClient

import backend.dashboard_release_tasks as tasks
import backend.routes.upload as upload
from backend import dashboard

SLOW = "import time\ntime.sleep(300)\ndef f(a: int) -> int:\n    return a\n"


def _notebook(path, source=SLOW):
    path.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source}]}))
    return str(path)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_RELEASE_CHECKS_DB", str(tmp_path / "release-checks.db"))
    return tmp_path


def _wait_for_children(workdir, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = tasks._processes_in(workdir)
        if found:
            return found
        time.sleep(0.1)
    return []


def _alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as handle:
            return handle.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return False


def test_shutdown_interrupts_kills_and_removes_a_running_check(store):
    task = tasks.start([_notebook(store / "slow.ipynb")], live=False)
    workdir = tasks._LOCAL[task["task_id"]]["workdir"]
    children = _wait_for_children(workdir)
    started = time.monotonic()
    assert tasks.shutdown(timeout=10) == [task["task_id"]]
    assert time.monotonic() - started < 30
    final = tasks.get(task["task_id"])
    assert final["status"] == "interrupted" and final["finished_at"] and "dashboard stopped" in final["error"]
    assert not os.path.exists(workdir)
    time.sleep(0.5)
    assert not [pid for pid in children if _alive(pid)]
    assert "_workdir" not in final


def test_startup_sweep_removes_only_unused_scratch_folders(store):
    root = store / "tmp"
    root.mkdir()
    left = root / (tasks._SCRATCH_PREFIX + "left")
    left.mkdir()
    lingering = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], cwd=left, start_new_session=True)
    used = root / (tasks._SCRATCH_PREFIX + "used")
    used.mkdir()
    unrelated = root / "something-else"
    unrelated.mkdir()
    conn = tasks._db()
    record = {"task_id": "elsewhere", "status": "running", "_workdir": str(used), "finished_at": None}
    conn.execute("INSERT INTO release_checks (task_id, status, record, host, pid, heartbeat) VALUES (?, ?, ?, ?, ?, ?)",
                 ("elsewhere", "running", json.dumps(record), "another-host", 1, time.time()))
    conn.close()
    young = root / (tasks._SCRATCH_PREFIX + "young")
    young.mkdir()
    long_ago = time.time() - 7200
    for folder in (left, used, unrelated):
        os.utime(folder, (long_ago, long_ago))
    try:
        removed = tasks.sweep_stale_scratch(str(root))
        assert removed == [os.path.realpath(left)]
        assert not left.exists() and used.exists() and unrelated.exists()
        assert young.exists()  # possibly another dashboard's, still at work
        lingering.wait(10)  # killed by the sweep
    finally:
        if lingering.poll() is None:
            lingering.kill()


def test_the_dashboard_lifespan_runs_the_sweep_and_the_shutdown(store, monkeypatch):
    for name in ("NOTEBOOK_API_DASHBOARD_KEY", "NOTEBOOK_API_DASHBOARD_KEYS", "NOTEBOOK_API_DASHBOARD_KEYS_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NOTEBOOK2API_GOVERNANCE_PERSISTENCE_BACKEND", "memory")
    (store / "up").mkdir()
    monkeypatch.setattr(upload, "UPLOAD_DIR", str(store / "up"))
    monkeypatch.setattr(upload, "GENERATED_DIR", str(store / "gen"))
    monkeypatch.setattr(upload, "GENERATED_APPS_DIR", str(store / "apps"))
    stale = tempfile.mkdtemp(prefix=tasks._SCRATCH_PREFIX)
    os.utime(stale, (time.time() - 7200, time.time() - 7200))
    from backend.observability.deployment_governance_audit import reset_audit_service

    reset_audit_service()
    try:
        with TestClient(dashboard.app) as client:
            assert not os.path.exists(stale)
            nb = nbformat.writes(nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell(SLOW)]))
            assert client.post("/api/upload?overwrite=true", files={"file": ("slow.ipynb", nb, "application/json")}).status_code == 200
            task = client.post("/api/release-checks", json={"notebook": "slow.ipynb", "live": False}).json()
            workdir = tasks._LOCAL[task["task_id"]]["workdir"]
            _wait_for_children(workdir)
        assert tasks.get(task["task_id"])["status"] == "interrupted" and not os.path.exists(workdir)
    finally:
        reset_audit_service()
        tasks.shutdown(timeout=5)
