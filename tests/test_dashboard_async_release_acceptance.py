"""Release acceptance started from the dashboard runs in the background: POST answers at once with a task id, GET
shows the stages as they finish and then the verdict (the same stages the CLI's release-check reports), DELETE
cancels it, killing the step that runs and leaving no compiled app behind."""
import os
import time

import backend.dashboard_release_tasks as tasks
from tests.test_dashboard_operational_contract import _nb, client  # noqa: F401 (fixture)

FN = "def f(a: int) -> int:\n    return a\n"


def _upload(client, name, source=FN):  # noqa: F811
    assert client.post("/api/upload?overwrite=true", files={"file": (name, _nb(source), "application/json")}).status_code == 200


def _wait(client, task_id, until=("passed", "failed", "cancelled", "error"), timeout=600):  # noqa: F811
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = client.get(f"/api/release-checks/{task_id}").json()
        if task["status"] in until:
            return task
        time.sleep(0.2)
    row = None
    try:
        conn = tasks._db()
        try:
            row = conn.execute("SELECT status, host, pid, heartbeat, finished_at FROM release_checks WHERE task_id = ?", (task_id,)).fetchone()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - only for the message below
        row = repr(exc)
    local = tasks._LOCAL.get(task_id)
    raise AssertionError(f"release check still {task['status']} after {timeout}s; stored row {row!r}, this worker {'runs' if local else 'does not run'} it"
                         f" (thread alive: {bool(local and local.get('thread') and local['thread'].is_alive())}), store {tasks.store_path()}, "
                         f"this pid {os.getpid()}, now {time.time():.0f}")


def test_a_notebook_release_runs_in_the_background(client, monkeypatch):  # noqa: F811
    _upload(client, "rel.ipynb")
    started = time.monotonic()
    response = client.post("/api/release-checks", json={"notebook": "rel.ipynb", "live": False})
    assert response.status_code == 202 and time.monotonic() - started < 10
    task = response.json()
    assert task["status"] == "running" and task["kind"] == "notebook"
    done = _wait(client, task["task_id"])
    stages = {s["stage"]: s["status"] for s in done["stages"]}
    assert done["status"] == "passed", done
    assert stages["compile"] == "passed" and stages["validate_project"] == "passed" and stages["live_contract"] == "not_run"
    assert done["finished_at"] and not [k for k in done if k.startswith("_")]


def test_a_project_release_names_every_service(client):  # noqa: F811
    _upload(client, "alpha.ipynb")
    _upload(client, "beta.ipynb", "def g(s: str) -> str:\n    return s\n")
    task = client.post("/api/release-checks", json={"notebooks": ["alpha.ipynb", "beta.ipynb"], "live": False}).json()
    done = _wait(client, task["task_id"])
    names = [s["stage"] for s in done["stages"]]
    assert task["kind"] == "project" and done["status"] == "passed", done
    assert "compile_project" in names and "alpha: validate_project" in names and "beta: preflight" in names


def test_a_running_release_can_be_cancelled(client):  # noqa: F811
    _upload(client, "slow.ipynb", "import time\ntime.sleep(120)\n" + FN)  # its compile-time import takes two minutes
    task = client.post("/api/release-checks", json={"notebook": "slow.ipynb", "live": False}).json()
    time.sleep(1)
    assert client.get(f"/api/release-checks/{task['task_id']}").json()["status"] == "running"
    cancelling = client.delete(f"/api/release-checks/{task['task_id']}").json()
    assert cancelling["status"] in ("cancelling", "cancelled")
    started = time.monotonic()
    done = _wait(client, task["task_id"], timeout=60)
    assert done["status"] == "cancelled" and time.monotonic() - started < 30
    assert client.delete(f"/api/release-checks/{task['task_id']}").json()["status"] == "cancelled"  # stays cancelled


def test_bad_requests_and_the_running_limit(client, monkeypatch, tmp_path):  # noqa: F811
    assert client.post("/api/release-checks", json={}).status_code == 400
    assert client.post("/api/release-checks", json={"notebook": "missing.ipynb"}).status_code == 404
    assert client.post("/api/release-checks", json={"notebook": "../etc/passwd"}).status_code == 400
    assert client.post("/api/release-checks", json={"notebooks": ["a.ipynb", "a.ipynb"]}).status_code == 400
    assert client.get("/api/release-checks/nope").status_code == 404
    assert client.delete("/api/release-checks/nope").status_code == 404
    _upload(client, "busy.ipynb")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_MAX_RELEASE_CHECKS", "1")
    monkeypatch.setattr(tasks, "_LOCAL", {"x": {"task": {"task_id": "x", "status": "running"}, "scope": None}})
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_RELEASE_CHECKS_DB", str(tmp_path / "release-checks.db"))
    import os
    import socket

    conn = tasks._db()
    conn.execute("INSERT INTO release_checks (task_id, status, record, host, pid, heartbeat) VALUES (?, ?, ?, ?, ?, ?)",
                 ("x", "running", "{}", socket.gethostname(), os.getpid(), time.time()))
    conn.close()
    busy = client.post("/api/release-checks", json={"notebook": "busy.ipynb", "live": False})
    assert busy.status_code == 429 and busy.headers.get("Retry-After")
