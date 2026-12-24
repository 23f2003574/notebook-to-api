"""Every remaining heavy dashboard operation (the deploy smoke test's docker commands, the compile smoke test's child)
stops for real when the slot lease is lost, keeps its capacity until then, and cleans up after itself."""
import os
import sys
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from backend import compile_cancellation as cc
from backend.routes import upload as upload_module
from backend import dashboard_compile_slots as slots
from tests.test_deploy_slot_cancellation import _alive, _compiled, _fake_docker, _steal_lease, client


@pytest.fixture(name="env")
def _slot_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_MAX_CONCURRENT_COMPILES", "1")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_QUEUE_SECONDS", "0")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_BACKEND", "lease")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_LEASE_SECONDS", "0.6")
    for key in slots._STATS:
        slots._STATS[key] = 0
    yield tmp_path
    path = os.path.join(upload_module.UPLOAD_DIR, "deploy_slot_probe.ipynb")
    os.path.exists(path) and os.remove(path)

DOCKER = r'''
case "$1" in
  build) exit 0 ;;
  run) echo "$$" > "{dir}/run.pid"; {run_body} ;;
  port) echo "127.0.0.1:9" ;;
  inspect) echo "true 0" ;;
  logs) echo "container log" ;;
  rm) echo "$@" >> "{dir}/removed" ;;
  *) exit 0 ;;
esac
'''


def _docker(env, monkeypatch, run_body="echo cid-123"):
    _fake_docker(env, monkeypatch, DOCKER.format(dir=env, run_body=run_body))


def _deploy():
    return client.post("/api/deploy", json={"tag": "probe:latest", "smoke_test": True})


def test_losing_the_lease_while_polling_the_container_stops_the_polling_and_removes_the_container(env, monkeypatch):
    _compiled()
    _docker(env, monkeypatch)  # the container never answers /health, so the poll loop keeps going
    monkeypatch.setattr(upload_module, "_DEPLOY_SMOKE_TEST_POLL_INTERVAL_SECONDS", 0.1, raising=False)
    _steal_lease(env, 1.5)
    started = time.monotonic()
    r = _deploy()
    assert r.status_code == 503 and "lease" in r.json()["detail"]
    assert time.monotonic() - started < 20
    removed = (env / "removed").read_text()
    assert "rm -f cid-123" in removed  # cleanup ran although the operation was cancelled


def test_a_hanging_docker_run_is_killed_with_its_children(env, monkeypatch):
    _compiled()
    _docker(env, monkeypatch, run_body=f'sleep 60 &\n echo $! > "{env}/child.pid"\n wait')
    _steal_lease(env, 1.5)
    assert _deploy().status_code == 503
    time.sleep(0.3)
    assert not _alive(int((env / "child.pid").read_text())) and not _alive(int((env / "run.pid").read_text()))
    assert not (env / "removed").exists()  # no container was ever created, so none is removed


def test_capacity_is_kept_until_the_cancelled_operation_has_really_ended(env, monkeypatch):
    _compiled()
    _docker(env, monkeypatch)
    monkeypatch.setattr(upload_module, "_DEPLOY_SMOKE_TEST_POLL_INTERVAL_SECONDS", 0.1, raising=False)
    statuses = []
    thread = threading.Thread(target=lambda: statuses.append(_deploy().status_code))
    thread.start()
    leases = env / "slots" / "leases.db"
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:  # wait until the deploy really holds the slot: a loaded runner starts it late
        try:
            with sqlite3.connect(leases) as conn:
                if conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0]:
                    break
        except sqlite3.Error:
            pass
        time.sleep(0.02)
    _steal_lease(env, 0.5)
    assert client.post("/api/deploy", json={"tag": "other:latest"}).status_code == 503  # still busy: one slot, in use
    thread.join(30)
    assert statuses == [503]
    assert client.post("/api/deploy", json={"tag": "after:latest"}).status_code == 200  # freed only afterwards


def test_a_timed_out_docker_command_is_reaped(env, monkeypatch):
    _compiled()
    _docker(env, monkeypatch, run_body=f'sleep 60 &\n echo $! > "{env}/child.pid"\n wait')
    monkeypatch.setattr(upload_module, "DEPLOY_SUBPROCESS_TIMEOUT_SECONDS", 1)
    r = _deploy()
    assert r.status_code == 200 and r.json()["smoke_test"]["passed"] is False  # the smoke test failed; the deploy is reported
    time.sleep(0.3)
    assert not _alive(int((env / "child.pid").read_text()))


def test_a_healthy_container_still_passes_the_smoke_test(env, monkeypatch):
    _compiled()
    _docker(env, monkeypatch)
    import httpx

    monkeypatch.setattr(upload_module.httpx, "get", lambda *a, **k: httpx.Response(200, request=httpx.Request("GET", "http://x")))
    r = _deploy()
    assert r.status_code == 200 and r.json()["smoke_test"]["passed"] is True
    assert (env / "removed").exists()


def test_the_compile_smoke_test_child_is_killed_when_the_lease_is_lost(tmp_path, monkeypatch):
    import contextvars

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_WRITE_ALLOW", str(tmp_path))  # the probe child reports its pid there
    package = tmp_path / "blocking_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    pidfile = tmp_path / "child.pid"
    (package / "app.py").write_text(f"import os, time\nopen({str(pidfile)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n")
    monkeypatch.setattr(upload_module, "SMOKE_TEST_TIMEOUT_SECONDS", 60)
    scope = cc.install()
    outcome = []

    def work():
        try:
            upload_module._run_compile_smoke_test("blocking_pkg")
        except cc.CompileCancelled:
            outcome.append("cancelled")

    thread = threading.Thread(target=contextvars.copy_context().run, args=(work,))
    thread.start()
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text():
            break
        time.sleep(0.05)
    started = time.monotonic()
    scope.set()
    scope.set()  # cancelling twice is harmless
    thread.join(15)
    assert outcome == ["cancelled"] and time.monotonic() - started < 10
    assert not _alive(int(pidfile.read_text()))
    cc._EVENT.set(None)


def test_no_docker_subprocess_in_the_dashboard_routes_bypasses_the_cancellable_runner():
    text = Path(upload_module.__file__).read_text()
    docker_runs = [line for line in text.splitlines() if "subprocess.run(" in line]
    # the only plain subprocess.run left is the uncancellable `docker rm -f` cleanup (and prose mentions)
    code = [line for line in docker_runs if not line.lstrip().startswith("#")]
    assert len(code) == 1, code
    assert 'subprocess.run(\n                ["docker", "rm", "-f", container_id]' in text
