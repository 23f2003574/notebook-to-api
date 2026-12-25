"""Release acceptance (`notebook-to-api release-check`) started from the dashboard and run in the background.

POST /api/release-checks answers at once with a task id; GET /api/release-checks/{id} shows each stage as it
finishes (the same stage entries the CLI reports), then the verdict; DELETE cancels it. A cancelled check stops at
the next stage boundary or while a CLI step runs (that step's whole process group is killed, see
compile_cancellation.run_subprocess); a compiled app started for the live stages is always stopped. The check runs in
a scratch folder of its own, removed when it ends, so it never touches the dashboard's compiled apps.

Tasks live in a SQLite store in the dashboard's data directory (beside the compile slots, or
NOTEBOOK_API_DASHBOARD_RELEASE_CHECKS_DB), so every worker of a multi-worker dashboard sees, limits and cancels the
same checks: a GET or DELETE answered by another worker than the one running the check works, the running limit
counts every worker's checks, and a check whose worker died is reported "interrupted" instead of running forever.
Each running check also holds one compile slot, the capacity compiles and deploys share.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
import uuid
from pathlib import Path

from backend import compile_cancellation, release_check

_LOCAL: dict[str, dict] = {}  # task_id -> {"scope": cancel event, "task": live record} for checks this worker runs
_LOCK = threading.Lock()
_KEEP_FINISHED = 50
_HEARTBEAT_SECONDS = 2.0
_STALE_SECONDS = 30.0  # a running check whose worker has not written for this long is reported interrupted
_ACTIVE = ("running", "cancelling")


def max_running() -> int:
    """How many release checks may run at once across all workers (NOTEBOOK_API_DASHBOARD_MAX_RELEASE_CHECKS,
    default 2)."""
    try:
        return max(1, int(os.environ.get("NOTEBOOK_API_DASHBOARD_MAX_RELEASE_CHECKS", "2")))
    except ValueError:
        return 2


class Busy(Exception):
    """As many release checks as allowed are already running."""


def store_path() -> Path:
    configured = os.environ.get("NOTEBOOK_API_DASHBOARD_RELEASE_CHECKS_DB", "").strip()
    if configured:
        return Path(configured)
    from backend.dashboard_compile_slots import slot_dir

    return slot_dir().parent / "release-checks.db"


def _db() -> sqlite3.Connection:
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS release_checks (task_id TEXT PRIMARY KEY, status TEXT NOT NULL, "
                 "record TEXT NOT NULL, host TEXT NOT NULL, pid INTEGER NOT NULL, heartbeat REAL NOT NULL, "
                 "cancel_requested INTEGER NOT NULL DEFAULT 0, finished_at REAL)")
    return conn


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _abandoned(row: sqlite3.Row | tuple) -> bool:
    """Whether an active row's worker is gone: this worker without the thread, a dead pid on this host, or no
    heartbeat for _STALE_SECONDS."""
    task_id, _status, _record, host, pid, heartbeat = row[:6]
    if host == socket.gethostname() and pid == os.getpid():
        return task_id not in _LOCAL
    if host == socket.gethostname() and not _pid_alive(pid):
        return True
    return time.time() - heartbeat > _STALE_SECONDS


def _interrupt(conn: sqlite3.Connection, row) -> dict:
    record = json.loads(row[2])
    record.update(status="interrupted", finished_at=record.get("finished_at") or time.time(),
                  error=record.get("error") or "the dashboard worker running this check stopped before it finished")
    conn.execute("UPDATE release_checks SET status = ?, record = ?, finished_at = ? WHERE task_id = ? AND status IN (?, ?)",
                 ("interrupted", json.dumps(record), record["finished_at"], row[0], *_ACTIVE))
    return record


def _write(task: dict, conn: sqlite3.Connection | None = None) -> None:
    own = conn is None
    conn = conn or _db()
    try:
        conn.execute("UPDATE release_checks SET status = ?, record = ?, heartbeat = ?, finished_at = ? WHERE task_id = ?",
                     (task["status"], json.dumps(task), time.time(), task.get("finished_at"), task["task_id"]))
    finally:
        if own:
            conn.close()


def start(notebooks: list[str], live: bool = True) -> dict:
    """Start a release check of one notebook (a single release) or of several (a compile-project release). `notebooks`
    are paths the caller has already resolved and checked. Raises Busy at the running limit, and the compile slots'
    HTTP 503 when no slot frees up in time."""
    from backend.dashboard_compile_slots import acquire

    task_id = uuid.uuid4().hex
    task = {"task_id": task_id, "kind": "project" if len(notebooks) > 1 else "notebook",
            "notebooks": [os.path.basename(n) for n in notebooks], "live": live, "status": "running",
            "verdict": None, "stages": [], "error": None, "started_at": time.time(), "finished_at": None}
    conn = _db()
    try:
        with _LOCK:
            conn.execute("BEGIN IMMEDIATE")
            try:
                active = conn.execute("SELECT task_id, status, record, host, pid, heartbeat FROM release_checks "
                                      "WHERE status IN (?, ?)", _ACTIVE).fetchall()
                running = 0
                for row in active:
                    if _abandoned(row):
                        _interrupt(conn, row)
                    else:
                        running += 1
                if running >= max_running():
                    raise Busy
                old = conn.execute("SELECT task_id FROM release_checks WHERE finished_at IS NOT NULL "
                                   "ORDER BY finished_at DESC LIMIT -1 OFFSET ?", (_KEEP_FINISHED - 1,)).fetchall()
                conn.executemany("DELETE FROM release_checks WHERE task_id = ?", old)
                conn.execute("INSERT INTO release_checks (task_id, status, record, host, pid, heartbeat) VALUES (?, ?, ?, ?, ?, ?)",
                             (task_id, "running", json.dumps(task), socket.gethostname(), os.getpid(), time.time()))
                _LOCAL[task_id] = {"task": task, "scope": None}
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
    finally:
        conn.close()
    slot = acquire()
    try:
        slot.__enter__()  # one compile slot for the whole check
    except BaseException:
        _LOCAL.pop(task_id, None)
        conn = _db()
        try:
            conn.execute("DELETE FROM release_checks WHERE task_id = ?", (task_id,))
        finally:
            conn.close()
        raise
    ready = threading.Event()
    threading.Thread(target=_run, args=(task, list(notebooks), live, slot, ready), daemon=True,
                     name=f"release-check-{task_id[:8]}").start()
    ready.wait(5)
    return dict(task)


def _watch(task: dict, scope, done: threading.Event) -> None:
    """While the check runs: keep its heartbeat fresh and stop it when any worker asked to cancel it."""
    while not done.wait(_HEARTBEAT_SECONDS):
        try:
            conn = _db()
            try:
                row = conn.execute("SELECT cancel_requested FROM release_checks WHERE task_id = ?", (task["task_id"],)).fetchone()
                if row and row[0] and not scope.is_set():
                    task["status"] = "cancelling"
                    scope.set()
                _write(task, conn)
            finally:
                conn.close()
        except sqlite3.Error:
            continue


def _run(task: dict, notebooks: list[str], live: bool, slot, ready: threading.Event) -> None:
    scope = compile_cancellation.install()
    _LOCAL[task["task_id"]]["scope"] = scope
    ready.set()
    done = threading.Event()
    threading.Thread(target=_watch, args=(task, scope, done), daemon=True).start()
    workdir = tempfile.mkdtemp(prefix="n2a-release-check-")
    _LOCAL[task["task_id"]]["workdir"] = workdir

    def on_stage(entry):
        task["stages"].append(entry)
        try:
            _write(task)
        except sqlite3.Error:
            pass

    token = release_check._ON_STAGE.set(on_stage)
    try:
        output = os.path.join(workdir, "app")
        if len(notebooks) == 1:
            result = release_check.release_check(notebooks[0], output, live=live)
        else:
            folder = os.path.join(workdir, "notebooks")
            os.makedirs(folder)
            for path in notebooks:
                shutil.copy2(path, os.path.join(folder, os.path.basename(path)))
            result = release_check.release_check_project(folder, output, live=live)
        task["stages"][:] = result["stages"]  # the final word, in the CLI's order
        ended = {"status": result["status"], "verdict": result["status"]}
    except compile_cancellation.CompileCancelled:
        ended = {"status": "cancelled"}
    except Exception as exc:  # reported on the task: a release check that could not run is never "passed"
        ended = {"status": "error", "error": f"{type(exc).__name__}: {str(exc)[:500]}"}
    finally:
        release_check._ON_STAGE.reset(token)
        shutil.rmtree(workdir, ignore_errors=True)
        done.set()
        slot.__exit__(None, None, None)
    if task.get("status") == "interrupted":  # shutdown already recorded how it ended
        _LOCAL.pop(task["task_id"], None)
        return
    # finished_at first: a poller that sees the final status also sees when it ended
    task["finished_at"] = time.time()
    task.update(ended)
    for _ in range(3):
        try:
            _write(task)
            break
        except sqlite3.Error:
            time.sleep(0.2)
    _LOCAL.pop(task["task_id"], None)


def get(task_id: str) -> dict | None:
    """The task as every worker sees it; None when there is no such task."""
    conn = _db()
    try:
        row = conn.execute("SELECT task_id, status, record, host, pid, heartbeat FROM release_checks WHERE task_id = ?",
                           (task_id,)).fetchone()
        if row is None:
            return None
        local = _LOCAL.get(task_id)
        if local is not None:
            return dict(local["task"])  # this worker runs it: its own record is the newest
        if row[1] in _ACTIVE and _abandoned(row):
            return _interrupt(conn, row)
        return json.loads(row[2])
    finally:
        conn.close()


def cancel(task_id: str) -> dict | None:
    """Ask a running check to stop, whichever worker runs it; None when there is no such task. A finished task is
    returned unchanged."""
    conn = _db()
    try:
        row = conn.execute("SELECT task_id, status, record, host, pid, heartbeat FROM release_checks WHERE task_id = ?",
                           (task_id,)).fetchone()
        if row is None:
            return None
        local = _LOCAL.get(task_id)
        if row[1] == "running":
            conn.execute("UPDATE release_checks SET cancel_requested = 1 WHERE task_id = ?", (task_id,))
            if local is not None:
                local["task"]["status"] = "cancelling"
                if local["scope"] is not None:
                    local["scope"].set()
                _write(local["task"], conn)
                return dict(local["task"])
            record = json.loads(row[2])
            record["status"] = "cancelling"
            conn.execute("UPDATE release_checks SET status = ?, record = ? WHERE task_id = ? AND status = ?",
                         ("cancelling", json.dumps(record), task_id, "running"))
            return record
    finally:
        conn.close()
    return get(task_id)
