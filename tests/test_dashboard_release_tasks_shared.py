"""Release checks started from the dashboard are shared by every worker: another worker sees a check's stages, can
cancel it, counts it towards the running limit, and a check whose worker died is reported interrupted."""
import json
import os
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import backend.dashboard_release_tasks as tasks

ROOT = Path(__file__).resolve().parent.parent
SLOW = "import time\ntime.sleep(120)\ndef f(a: int) -> int:\n    return a\n"

WORKER = textwrap.dedent("""
    import json, sys, time
    import backend.dashboard_release_tasks as tasks
    task = tasks.start([sys.argv[1]], live=False)
    print(json.dumps(task), flush=True)
    deadline = time.monotonic() + 90
    while tasks._LOCAL and time.monotonic() < deadline:
        time.sleep(0.1)
    print(json.dumps(tasks.get(task["task_id"])), flush=True)
""")


def _notebook(path, source):
    path.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source}]}))
    return str(path)


@pytest.fixture
def shared(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_RELEASE_CHECKS_DB", str(tmp_path / "release-checks.db"))
    return tmp_path


def _other_worker(tmp_path, notebook):
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    proc = subprocess.Popen([sys.executable, "-c", WORKER, notebook], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, cwd=tmp_path, env=env)
    first = proc.stdout.readline()
    assert first, proc.stderr.read()
    return proc, json.loads(first)


def test_another_worker_sees_cancels_and_counts_a_running_check(shared, monkeypatch):
    proc, task = _other_worker(shared, _notebook(shared / "slow.ipynb", SLOW))
    try:
        assert task["status"] == "running" and task["task_id"] not in tasks._LOCAL
        seen = tasks.get(task["task_id"])
        assert seen is not None and seen["status"] == "running" and seen["notebooks"] == ["slow.ipynb"]

        monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_MAX_RELEASE_CHECKS", "1")
        with pytest.raises(tasks.Busy):
            tasks.start([_notebook(shared / "other.ipynb", "def g() -> int:\n    return 1\n")], live=False)

        assert tasks.cancel(task["task_id"])["status"] == "cancelling"
        out, err = proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
    final = json.loads(out.strip().splitlines()[-1])
    assert final["status"] == "cancelled", err[-2000:]
    assert tasks.get(task["task_id"])["status"] == "cancelled"


def test_a_check_whose_worker_died_is_interrupted_and_frees_its_place(shared, monkeypatch):
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    conn = tasks._db()
    record = {"task_id": "gone", "status": "running", "stages": [], "finished_at": None}
    conn.execute("INSERT INTO release_checks (task_id, status, record, host, pid, heartbeat) VALUES (?, ?, ?, ?, ?, ?)",
                 ("gone", "running", json.dumps(record), socket.gethostname(), dead.pid, time.time()))
    conn.execute("INSERT INTO release_checks (task_id, status, record, host, pid, heartbeat) VALUES (?, ?, ?, ?, ?, ?)",
                 ("silent", "running", json.dumps({**record, "task_id": "silent"}), "another-host", 1, time.time() - 600))
    conn.close()
    assert tasks.get("gone")["status"] == "interrupted"
    assert tasks.get("silent")["status"] == "interrupted"
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_MAX_RELEASE_CHECKS", "1")
    started = tasks.start([_notebook(shared / "quick.ipynb", "def g() -> int:\n    return 1\n")], live=False)
    deadline = time.monotonic() + 300
    while tasks.get(started["task_id"])["status"] in ("running", "cancelling") and time.monotonic() < deadline:
        time.sleep(0.2)
    assert tasks.get(started["task_id"])["status"] == "passed"


def test_each_running_check_holds_a_compile_slot(shared, monkeypatch):
    from fastapi import HTTPException

    from backend import dashboard_compile_slots as slots

    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_MAX_CONCURRENT_COMPILES", "1")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_QUEUE_SECONDS", "0")
    holder = slots.acquire()
    holder.__enter__()
    try:
        with pytest.raises(HTTPException) as caught:
            tasks.start([_notebook(shared / "q.ipynb", "def g() -> int:\n    return 1\n")], live=False)
    finally:
        holder.__exit__(None, None, None)
    assert caught.value.status_code == 503
    conn = tasks._db()
    assert conn.execute("SELECT COUNT(*) FROM release_checks").fetchone()[0] == 0  # nothing half-started is left
    conn.close()


def _insert_running(task_id):
    task = {"task_id": task_id, "kind": "notebook", "notebooks": ["a.ipynb"], "live": False, "reproducible": False,
            "status": "running", "verdict": None, "stages": [], "error": None, "started_at": time.time(), "finished_at": None}
    conn = tasks._db()
    try:
        conn.execute("INSERT INTO release_checks (task_id, status, record, host, pid, heartbeat) VALUES (?, ?, ?, ?, ?, ?)",
                     (task_id, "running", json.dumps(task), socket.gethostname(), os.getpid(), time.time()))
    finally:
        conn.close()
    return task


@pytest.mark.parametrize("reader", ["get", "list_tasks"])
def test_a_check_that_finishes_while_it_is_being_read_is_never_reported_interrupted(shared, monkeypatch, reader):
    """The reader saw the row 'running', then the worker wrote the final result and dropped the check from its own list; the
    reader must report the result, not 'interrupted' (it used to, from the stale row)."""
    task = _insert_running("race" * 8)
    real_abandoned = tasks._abandoned

    def finish_then_decide(row):
        finished = {**task, "status": "passed", "verdict": "passed", "finished_at": time.time()}
        tasks._write(finished)  # the worker's final write lands between the read and the decision
        return real_abandoned(row)  # this worker no longer lists the check: it looks abandoned

    with monkeypatch.context() as patched:
        patched.setattr(tasks, "_abandoned", finish_then_decide)
        seen = tasks.get(task["task_id"]) if reader == "get" else tasks.list_tasks()[0]
    assert seen["status"] == "passed", seen
    assert tasks.get(task["task_id"])["status"] == "passed"  # and the stored result was not overwritten


class _Slow:
    """A connection whose UPDATE waits (a busy store) until `meanwhile` has run, after the caller built the values."""

    def __init__(self, real, meanwhile):
        self._real, self._meanwhile = real, meanwhile

    def execute(self, sql, params=()):
        if sql.lstrip().upper().startswith("UPDATE"):
            self._meanwhile()
        return self._real.execute(sql, params)

    def close(self):
        self._real.close()


@pytest.mark.parametrize("late", ["running", "cancelling"])
def test_a_late_heartbeat_or_cancel_cannot_put_a_finished_check_back_to_running(shared, late):
    """The heartbeat built its 'running' record, then waited on a busy store; the worker wrote the final result and dropped the
    check from its own list; the heartbeat's UPDATE landed last. Every later reader then found a 'running' check nobody ran and
    stored 'interrupted' for good."""
    task = _insert_running("late" * 8)
    heartbeat = {**task, "status": late}
    final = {**task, "status": "passed", "verdict": "passed", "finished_at": time.time()}
    conn = tasks._db()
    try:
        tasks._write(heartbeat, _Slow(conn, lambda: tasks._write(final)))
    finally:
        conn.close()
    assert "late" * 8 not in tasks._LOCAL  # this worker no longer lists the check, as after the worker's final write
    assert tasks.get("late" * 8)["status"] == "passed"  # not 'interrupted'
    assert tasks.get("late" * 8)["status"] == "passed"  # and it stays that way for every later reader
