"""A compile that loses its slot lease really stops: its worker thread and child processes end before the slot is freed."""
import contextvars
import os
import sqlite3
import subprocess
import sys
import threading
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import compile_cancellation as cc
from backend import dashboard_compile_slots as slots


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_MAX_CONCURRENT_COMPILES", "1")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_QUEUE_SECONDS", "0")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_BACKEND", "lease")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_LEASE_SECONDS", "0.6")
    for key in slots._STATS:
        slots._STATS[key] = 0
    yield
    cc._EVENT.set(None)


def _steal_lease(tmp_path, after=0.3):
    def run():
        time.sleep(after)
        with sqlite3.connect(tmp_path / "slots" / "leases.db") as conn:
            conn.execute("DELETE FROM leases")
    threading.Thread(target=run, daemon=True).start()


def test_a_synchronous_endpoint_stops_when_its_lease_is_lost(tmp_path):
    log = []
    app = FastAPI()

    @app.post("/api/compile")
    def compile_():  # a plain def, like the real endpoint: it runs in a worker thread
        with cc.working():
            log.append("start")
            try:
                for _ in range(200):
                    cc.check()
                    time.sleep(0.05)
            finally:
                time.sleep(0.3)  # slow cleanup: the 503 must still wait for it
                log.append("stopped")
        log.append("finished-normally")
        return {"ok": 1}

    _steal_lease(tmp_path)
    started = time.monotonic()
    response = TestClient(slots.CompileSlotMiddleware(app)).post("/api/compile", json={})
    assert response.status_code == 503
    assert time.monotonic() - started < 5
    # the 503 is sent only after the work ended, so it never outlives the response
    assert log == ["start", "stopped"]


def test_the_slot_is_not_handed_on_while_the_work_still_runs(tmp_path):
    app = FastAPI()
    running = []

    @app.post("/api/compile")
    def compile_():
        with cc.working():
            running.append(1)
            try:
                for _ in range(100):
                    cc.check()
                    time.sleep(0.05)
            finally:
                running.pop()
        return {"ok": 1}

    _steal_lease(tmp_path)
    seen = []
    client = TestClient(slots.CompileSlotMiddleware(app))

    def second():
        time.sleep(0.5)
        seen.append(len(running))
        client.post("/api/compile", json={})

    thread = threading.Thread(target=second)
    thread.start()
    client.post("/api/compile", json={})
    thread.join()
    assert max(seen) <= 1


def test_a_running_child_process_is_killed_with_its_group(tmp_path):
    marker = tmp_path / "child.pid"
    code = f"import os,time; open({str(marker)!r},'w').write(str(os.getpid())); time.sleep(60)"
    event = cc.install()
    outcome = []

    def work():
        try:
            cc.run_subprocess([sys.executable, "-c", code], timeout=120)
        except cc.CompileCancelled:
            outcome.append("cancelled")

    context = contextvars.copy_context()
    thread = threading.Thread(target=context.run, args=(work,))
    thread.start()
    for _ in range(100):
        if marker.exists() and marker.read_text():
            break
        time.sleep(0.05)
    pid = int(marker.read_text())
    event.set()
    thread.join(10)
    assert outcome == ["cancelled"]
    with pytest.raises(ProcessLookupError):
        for _ in range(50):
            os.kill(pid, 0)
            time.sleep(0.05)


def test_run_subprocess_behaves_like_subprocess_run_when_not_cancelled():
    done = cc.run_subprocess([sys.executable, "-c", "print('hi')"], timeout=30)
    assert (done.returncode, done.stdout.strip()) == (0, "hi")
    with pytest.raises(subprocess.TimeoutExpired):
        cc.run_subprocess([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.3)


def test_cancellation_is_not_swallowed_by_the_resolver_and_leaves_no_output(tmp_path):
    from backend import compiler

    notebook = tmp_path / "nb.ipynb"
    import nbformat
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell("import tabulate\ndef f(a: int) -> int:\n    return a\n"))
    nbformat.write(nb, notebook)
    out = tmp_path / "out"
    event = cc.install()
    event.set()
    with pytest.raises(cc.CompileCancelled):
        compiler.compile_notebook(str(notebook), str(out))
    assert not (out / compiler.COMPILE_METADATA_FILENAME).exists()
    assert not (out / "app.py").exists()


def test_a_normal_compile_is_unaffected(tmp_path):
    from backend import compiler
    import nbformat
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell("def f(a: int) -> int:\n    return a\n"))
    notebook = tmp_path / "ok.ipynb"
    nbformat.write(nb, notebook)
    cc.install()
    compiler.compile_notebook(str(notebook), str(tmp_path / "out"))
    assert (tmp_path / "out" / compiler.COMPILE_METADATA_FILENAME).exists()
