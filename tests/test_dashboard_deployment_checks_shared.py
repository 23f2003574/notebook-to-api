"""Deployment-check answers are shared by every dashboard worker through SQLite: two processes asking about the same
app state run the checks once, a refresh in one is seen by the other, and a corrupt store only means the checks run."""
import json
import os
import subprocess
import sys
import time

from backend import dashboard_check_cache as cache

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKER = """
import json, sys, time
from backend.dashboard_check_cache import shared_answer
root, counter, refresh = sys.argv[1], sys.argv[2], sys.argv[3] == "1"
def run():
    with open(counter, "a") as handle:
        handle.write("run\\n")
    time.sleep(1.5)
    return {"status": "passed", "checked_at": time.time()}
answer, cached = shared_answer(root, lambda: ["same files"], run, refresh=refresh)
print(json.dumps({"answer": answer, "cached": cached}))
"""


def _workers(tmp_path, count, refresh="0"):
    env = {**os.environ, "NOTEBOOK_API_DASHBOARD_DEPLOYMENT_CHECKS_DB": str(tmp_path / "checks.db"), "PYTHONPATH": ROOT}
    procs = [subprocess.Popen([sys.executable, "-c", WORKER, "/apps/one", str(tmp_path / "runs.txt"), refresh],
                              stdout=subprocess.PIPE, text=True, env=env, cwd=ROOT) for _ in range(count)]
    return [json.loads(p.communicate(timeout=60)[0]) for p in procs]


def _runs(tmp_path):
    path = tmp_path / "runs.txt"
    return len(path.read_text().splitlines()) if path.exists() else 0


def test_two_workers_run_the_checks_once_and_share_the_answer(tmp_path):
    first, second = _workers(tmp_path, 2)
    assert _runs(tmp_path) == 1
    assert first["answer"] == second["answer"] and sorted([first["cached"], second["cached"]]) == [False, True]
    (third,) = _workers(tmp_path, 1)
    assert _runs(tmp_path) == 1 and third["cached"] and third["answer"] == first["answer"]


def test_a_refresh_in_one_worker_is_seen_by_the_others(tmp_path):
    (before,) = _workers(tmp_path, 1)
    (refreshed,) = _workers(tmp_path, 1, refresh="1")
    assert _runs(tmp_path) == 2 and not refreshed["cached"]
    (after,) = _workers(tmp_path, 1)
    assert after["cached"] and after["answer"]["checked_at"] == refreshed["answer"]["checked_at"] != before["answer"]["checked_at"]


def test_a_changed_app_is_checked_again(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_DEPLOYMENT_CHECKS_DB", str(tmp_path / "checks.db"))
    state = {"files": 1, "runs": 0}

    def run():
        state["runs"] += 1
        return {"status": "passed", "run": state["runs"]}

    assert cache.shared_answer("/apps/two", lambda: state["files"], run) == ({"status": "passed", "run": 1}, False)
    assert cache.shared_answer("/apps/two", lambda: state["files"], run) == ({"status": "passed", "run": 1}, True)
    state["files"] = 2
    assert cache.shared_answer("/apps/two", lambda: state["files"], run) == ({"status": "passed", "run": 2}, False)


def test_a_corrupt_store_falls_back_to_running_the_checks(tmp_path, monkeypatch):
    store = tmp_path / "checks.db"
    store.write_bytes(b"this is not a database" * 100)
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_DEPLOYMENT_CHECKS_DB", str(store))
    calls = []
    answer, cached = cache.shared_answer("/apps/three", lambda: 1, lambda: calls.append(1) or {"status": "passed"})
    assert answer == {"status": "passed"} and cached is False and calls == [1]


def test_a_lease_left_by_a_dead_worker_is_taken_over(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_DEPLOYMENT_CHECKS_DB", str(tmp_path / "checks.db"))
    import socket

    with cache._db() as conn:
        conn.execute("INSERT INTO leases VALUES (?, ?, ?, ?, ?)", ("/apps/four", "gone", socket.gethostname(), 2 ** 22 + 7, time.time() + 600))
    started = time.monotonic()
    answer, cached = cache.shared_answer("/apps/four", lambda: 1, lambda: {"status": "passed"})
    assert answer == {"status": "passed"} and not cached and time.monotonic() - started < 5


OPENER = """
import sys, sqlite3
sys.path.insert(0, sys.argv[1])
from backend import dashboard_check_cache as cache, dashboard_release_tasks as tasks
try:
    cache._db().close()
    tasks._db().close()
    print("ok")
except sqlite3.Error as exc:
    print("ERR", exc)
"""


def test_many_processes_opening_fresh_stores_together_never_fail(tmp_path):
    for round_number in range(40):
        env = {**os.environ, "NOTEBOOK_API_DASHBOARD_DEPLOYMENT_CHECKS_DB": str(tmp_path / f"c{round_number}.db"),
               "NOTEBOOK_API_DASHBOARD_RELEASE_CHECKS_DB": str(tmp_path / f"r{round_number}.db")}
        procs = [subprocess.Popen([sys.executable, "-c", OPENER, ROOT], stdout=subprocess.PIPE, text=True, env=env, cwd=str(tmp_path))
                 for _ in range(8)]
        outs = [p.communicate(timeout=60)[0].strip() for p in procs]
        assert outs == ["ok"] * 8, (round_number, outs)


def test_the_wal_switch_retries_a_lock_and_stops_at_its_deadline(monkeypatch):
    import sqlite3

    from backend import sqlite_wal

    calls = []

    class Conn:
        def execute(self, sql):
            calls.append(sql)
            if sql == "PRAGMA journal_mode":
                return type("R", (), {"fetchone": lambda self: ("delete",)})()
            if len([c for c in calls if c.endswith("=WAL")]) < 3:
                raise sqlite3.OperationalError("database is locked")
            return None

    sqlite_wal.ensure_wal(Conn(), deadline_seconds=5)
    assert len([c for c in calls if c.endswith("=WAL")]) == 3
    calls.clear()

    class Always(Conn):
        def execute(self, sql):
            if sql == "PRAGMA journal_mode":
                return type("R", (), {"fetchone": lambda self: ("delete",)})()
            raise sqlite3.OperationalError("database is locked")

    with __import__("pytest").raises(sqlite3.OperationalError):
        sqlite_wal.ensure_wal(Always(), deadline_seconds=0.1)


def test_a_genuine_database_error_is_not_retried_or_hidden(tmp_path):
    import sqlite3

    import pytest

    from backend import sqlite_wal

    bad = tmp_path / "bad.db"
    bad.write_bytes(b"this is not a database" * 100)
    with pytest.raises(sqlite3.DatabaseError):
        sqlite_wal.open_wal(bad)
    assert sqlite_wal.open_wal(tmp_path / "ok.db").execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_a_corrupt_store_only_means_the_checks_run(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_DEPLOYMENT_CHECKS_DB", str(tmp_path / "checks.db"))
    (tmp_path / "checks.db").write_bytes(b"garbage" * 500)
    ran = []
    answer, cached = cache.shared_answer("/apps/x", lambda: ["f"], lambda: ran.append(1) or {"status": "passed"})
    assert answer == {"status": "passed"} and not cached and ran == [1]
