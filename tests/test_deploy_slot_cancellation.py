"""A deploy build holds a compile slot, and losing the lease kills the real docker process before capacity is freed."""
import io
import os
import sqlite3
import stat
import threading
import time
from pathlib import Path

import nbformat
import pytest
from fastapi.testclient import TestClient

from backend import compile_cancellation as cc
from backend import dashboard_compile_slots as slots
from backend.dashboard import app

client = TestClient(app)


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_MAX_CONCURRENT_COMPILES", "1")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_QUEUE_SECONDS", "0")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_BACKEND", "lease")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_LEASE_SECONDS", "0.6")
    for key in slots._STATS:
        slots._STATS[key] = 0
    return tmp_path


def _fake_docker(tmp_path, monkeypatch, body):
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    stub = bin_dir / "docker"
    stub.write_text("#!/bin/sh\n" + body)
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


@pytest.fixture(autouse=True)
def _remove_uploaded_notebook():
    yield
    from backend.routes.upload import UPLOAD_DIR

    path = os.path.join(UPLOAD_DIR, "deploy_slot_probe.ipynb")
    os.path.exists(path) and os.remove(path)


def _compiled(name="deploy_slot_probe.ipynb"):
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n"))
    buffer = io.StringIO(nbformat.writes(nb))
    assert client.post("/api/upload?overwrite=true", files={"file": (name, io.BytesIO(buffer.getvalue().encode()), "application/json")}).status_code == 200
    assert client.post("/api/compile", json={"notebook_path": name}).status_code == 200


def _steal_lease(tmp_path, after):
    def run():
        time.sleep(after)
        with sqlite3.connect(tmp_path / "slots" / "leases.db") as conn:
            conn.execute("DELETE FROM leases")
    threading.Thread(target=run, daemon=True).start()


def _alive(pid):
    """Running, not merely a zombie waiting for a parent that never reaps it."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state != "Z"


def test_a_deploy_build_that_loses_its_lease_is_killed_and_answered_503(env, monkeypatch):
    _compiled()
    pidfile = env / "docker.pid"
    _fake_docker(env, monkeypatch, f'echo $$ > "{pidfile}"\nsleep 60 &\necho $! >> "{pidfile}"\nwait\n')
    _steal_lease(env, 1.5)
    started = time.monotonic()
    r = client.post("/api/deploy", json={"tag": "probe:latest"})
    assert r.status_code == 503 and "lease" in r.json()["detail"]
    assert time.monotonic() - started < 20
    pids = [int(x) for x in pidfile.read_text().split()]
    assert len(pids) == 2 and not any(_alive(p) for p in pids)  # the build and the process it started are gone


def test_the_slot_is_not_handed_on_while_the_build_still_runs(env, monkeypatch):
    _compiled()
    marker = env / "second_started"
    _fake_docker(env, monkeypatch, f'if [ -f "{env}/first" ]; then touch "{marker}"; exit 0; fi\ntouch "{env}/first"\nsleep 30\n')
    _steal_lease(env, 1.0)
    first = client.post("/api/deploy", json={"tag": "probe:latest"})
    assert first.status_code == 503
    # the capacity came back only after the first build was already dead
    second = client.post("/api/deploy", json={"tag": "probe:latest"})
    assert second.status_code == 200 and marker.exists()


def test_a_second_deploy_cannot_exceed_the_configured_capacity(env, monkeypatch):
    _compiled()
    _fake_docker(env, monkeypatch, f'touch "{env}/running"\nsleep 4\n')
    results = []
    threading.Thread(target=lambda: results.append(client.post("/api/deploy", json={"tag": "probe:latest"}).status_code)).start()
    for _ in range(100):
        if (env / "running").exists():
            break
        time.sleep(0.05)
    assert client.post("/api/deploy", json={"tag": "probe:latest"}).status_code == 503  # all slots busy
    time.sleep(10)  # build, then the image inspection, each 4s in the fake docker
    assert results == [200]


def test_a_timed_out_build_is_reaped_with_its_children(env, monkeypatch):
    _compiled()
    pidfile = env / "t.pid"
    _fake_docker(env, monkeypatch, f'sleep 60 &\necho $! > "{pidfile}"\nwait\n')
    monkeypatch.setattr("backend.routes.upload.DEPLOY_SUBPROCESS_TIMEOUT_SECONDS", 1)
    r = client.post("/api/deploy", json={"tag": "probe:latest"})
    assert r.status_code >= 400
    time.sleep(0.3)
    assert not _alive(int(pidfile.read_text()))


def test_a_successful_deploy_still_works_and_records_the_tag(env, monkeypatch):
    _compiled()
    _fake_docker(env, monkeypatch, "exit 0\n")
    r = client.post("/api/deploy", json={"tag": "probe:latest"})
    assert r.status_code == 200 and r.json()["tag"] == "probe:latest"


def test_a_failed_build_is_not_reported_as_a_success(env, monkeypatch):
    _compiled()
    _fake_docker(env, monkeypatch, "echo broken >&2\nexit 3\n")
    r = client.post("/api/deploy", json={"tag": "probe:latest"})
    assert r.status_code >= 400 and r.json().get("status") != "success"


def test_the_deploy_path_shares_the_slot_pool_with_compiles_and_runs_as_cancellable_work():
    assert "/api/deploy" in slots.SLOT_PATHS and "/api/compile" in slots.SLOT_PATHS
    src = Path(__file__).resolve().parent.parent / "backend" / "routes" / "upload.py"
    text = src.read_text()
    assert "compile_cancellation.run_subprocess(\n            args," in text and "_deploy_under_cancellation" in text
    assert cc.working  # the context manager the deploy path runs under
