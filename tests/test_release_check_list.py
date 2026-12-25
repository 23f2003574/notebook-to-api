"""GET /api/release-checks lists recent release checks newest first, for one notebook or all, so the dashboard can
resume a running check and show the history after a reload. Reading needs only a read key."""
import json
import os
import socket
import time

import pytest

import backend.dashboard_release_tasks as tasks
from backend import dashboard
from tests.test_dashboard_operational_contract import client  # noqa: F401 (fixture)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_RELEASE_CHECKS_DB", str(tmp_path / "release-checks.db"))
    conn = tasks._db()
    rows = [("a", "passed", ["one.ipynb"], 100.0, 110.0, os.getpid()), ("b", "failed", ["two.ipynb"], 200.0, 210.0, os.getpid()),
            ("c", "running", ["one.ipynb", "two.ipynb"], 300.0, None, 2 ** 22 + 11),
            ("d", "running", ["one.ipynb"], 400.0, None, 1)]  # pid 1: a live worker that is not this one
    for task_id, status, notebooks, started, finished, pid in rows:
        record = {"task_id": task_id, "kind": "project" if len(notebooks) > 1 else "notebook", "notebooks": notebooks,
                  "live": True, "status": status, "verdict": status if finished else None, "stages": [], "error": None,
                  "started_at": started, "finished_at": finished}
        conn.execute("INSERT INTO release_checks (task_id, status, record, host, pid, heartbeat, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (task_id, status, json.dumps(record), socket.gethostname(), pid, time.time(), finished))
    conn.close()


def test_list_is_newest_first_filtered_and_limited(store):
    assert [t["task_id"] for t in tasks.list_tasks()] == ["d", "c", "b", "a"]
    assert [t["task_id"] for t in tasks.list_tasks("one.ipynb")] == ["d", "c", "a"]
    assert [t["task_id"] for t in tasks.list_tasks("two.ipynb", limit=1)] == ["c"]
    found = {t["task_id"]: t["status"] for t in tasks.list_tasks()}
    assert found["c"] == "interrupted"  # its worker is gone
    assert found["d"] == "running"


def test_the_route_lists_and_validates(store, client):  # noqa: F811
    body = client.get("/api/release-checks", params={"notebook": "one.ipynb", "limit": 2}).json()
    assert [t["task_id"] for t in body["checks"]] == ["d", "c"]
    assert all(not key.startswith("_") for t in body["checks"] for key in t)
    assert client.get("/api/release-checks", params={"limit": 0}).status_code == 400
    assert client.get("/api/release-checks", params={"limit": 51}).status_code == 400
    assert client.get("/api/release-checks", params={"notebook": "none.ipynb"}).json() == {"checks": []}
    assert dashboard.required_scope("GET", "/api/release-checks", "notebook=one.ipynb") == "read"
