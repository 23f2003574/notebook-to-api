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
_SCRATCH_PREFIX = "n2a-release-check-"


def _public(record: dict) -> dict:
    return {key: value for key, value in record.items() if not key.startswith("_")}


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
    from backend.sqlite_wal import open_wal

    conn = open_wal(store_path())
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
    changed = conn.execute("UPDATE release_checks SET status = ?, record = ?, finished_at = ? WHERE task_id = ? AND status IN (?, ?)",
                           ("interrupted", json.dumps(record), record["finished_at"], row[0], *_ACTIVE)).rowcount
    if not changed:  # the check finished after `row` was read: what it wrote is the truth, not the stale row
        fresh = conn.execute("SELECT record FROM release_checks WHERE task_id = ?", (row[0],)).fetchone()
        if fresh is not None:
            return json.loads(fresh[0])
    return record


def _write(task: dict, conn: sqlite3.Connection | None = None) -> None:
    own = conn is None
    conn = conn or _db()
    try:
        record = dict(task)  # one snapshot: the status, the record and the end time written together are the same moment's
        sql = "UPDATE release_checks SET status = ?, record = ?, heartbeat = ?, finished_at = ? WHERE task_id = ?"
        values: tuple = (record["status"], json.dumps(record), time.time(), record.get("finished_at"), record["task_id"])
        if record["status"] in _ACTIVE:
            # A heartbeat or a cancel that waited on a busy store must never replace a result written meanwhile: only a
            # check still stored as active takes an active record.
            sql += " AND status IN (?, ?)"
            values += _ACTIVE
        conn.execute(sql, values)
    finally:
        if own:
            conn.close()


def start(notebooks: list[str], live: bool = True, reproducible: bool = False) -> dict:
    """Start a release check of one notebook (a single release) or of several (a compile-project release). `notebooks`
    are paths the caller has already resolved and checked. Raises Busy at the running limit, and the compile slots'
    HTTP 503 when no slot frees up in time."""
    from backend.dashboard_compile_slots import acquire

    task_id = uuid.uuid4().hex
    task = {"task_id": task_id, "kind": "project" if len(notebooks) > 1 else "notebook",
            "notebooks": [os.path.basename(n) for n in notebooks], "live": live, "reproducible": reproducible,
            "status": "running",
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
    runner = threading.Thread(target=_run, args=(task, list(notebooks), live, slot, ready, reproducible), daemon=True,
                              name=f"release-check-{task_id[:8]}")
    _LOCAL[task_id]["thread"] = runner
    runner.start()
    ready.wait(5)
    return _public(task)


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


def _with_data_files(notebook: str, workdir: str) -> str:
    """`notebook`, or a copy beside its data files when it was uploaded with some. The dashboard keeps those in a
    folder of their own, which the release-check commands, running as separate processes, would not look in."""
    path = Path(notebook)
    data = path.parent / f".{path.name}.files"  # see _companion_dir in backend/routes/upload.py
    if not data.is_dir():
        return notebook
    source = Path(workdir) / "source"
    shutil.copytree(data, source)
    return str(shutil.copy2(path, source / path.name))


def _run(task: dict, notebooks: list[str], live: bool, slot, ready: threading.Event, reproducible: bool = False) -> None:
    scope = compile_cancellation.install()
    _LOCAL[task["task_id"]]["scope"] = scope
    done = threading.Event()
    threading.Thread(target=_watch, args=(task, scope, done), daemon=True).start()
    workdir = tempfile.mkdtemp(prefix=_SCRATCH_PREFIX)
    _LOCAL[task["task_id"]]["workdir"] = workdir
    task["_workdir"] = workdir  # kept in the store, never shown: the startup sweep must not remove a live check's folder
    try:
        _write(task)
    except sqlite3.Error:
        pass
    ready.set()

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
            result = release_check.release_check(_with_data_files(notebooks[0], workdir), output, live=live, reproducible=reproducible)
        else:
            folder = os.path.join(workdir, "notebooks")
            os.makedirs(folder)
            for path in notebooks:
                shutil.copy2(path, os.path.join(folder, os.path.basename(path)))
            result = release_check.release_check_project(folder, output, live=live, reproducible=reproducible)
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
    for _ in range(120):  # a busy store (many workers, a loaded host) must not leave the check "running" for ever
        try:
            _write(task)
            break
        except sqlite3.Error:
            time.sleep(0.5)
    else:
        return  # still unwritten: stay in _LOCAL so this worker keeps reporting the real result rather than "interrupted"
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
            return _public(local["task"])  # this worker runs it: its own record is the newest
        if row[1] in _ACTIVE and _abandoned(row):
            return _public(_interrupt(conn, row))
        return _public(json.loads(row[2]))
    finally:
        conn.close()


def list_tasks(notebook: str | None = None, limit: int = 10) -> list[dict]:
    """The newest release checks first (running ones as their worker last wrote them, abandoned ones as interrupted),
    only those that include `notebook` when it is given; at most `limit`."""
    conn = _db()
    try:
        rows = conn.execute("SELECT task_id, status, record, host, pid, heartbeat FROM release_checks").fetchall()
        found = []
        for row in rows:
            local = _LOCAL.get(row[0])
            if local is not None:
                record = local["task"]
            elif row[1] in _ACTIVE and _abandoned(row):
                record = _interrupt(conn, row)
            else:
                record = json.loads(row[2])
            if notebook is None or notebook in (record.get("notebooks") or []):
                found.append(_public(record))
    finally:
        conn.close()
    found.sort(key=lambda task: (task.get("started_at") or 0, task.get("task_id")), reverse=True)
    return found[:max(0, limit)]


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
                return _public(local["task"])
            record = json.loads(row[2])
            record["status"] = "cancelling"
            conn.execute("UPDATE release_checks SET status = ?, record = ? WHERE task_id = ? AND status = ?",
                         ("cancelling", json.dumps(record), task_id, "running"))
            return _public(record)
    finally:
        conn.close()
    return get(task_id)


def _processes_in(folder: str) -> list[int]:
    """Processes (other than this one) working inside `folder` or given a path inside it: the compile, the import
    probe and the compiled app a check started there."""
    found = []
    prefix = os.path.realpath(folder) + os.sep
    try:
        entries = os.listdir("/proc")
    except OSError:
        return found
    for entry in entries:
        if not entry.isdigit() or int(entry) == os.getpid():
            continue
        try:
            cwd = os.path.realpath(os.readlink(f"/proc/{entry}/cwd")) + os.sep
            with open(f"/proc/{entry}/cmdline", "rb") as handle:
                argv = handle.read().decode("utf-8", "replace").split("\0")
        except OSError:
            continue
        if cwd.startswith(prefix) or any(arg.startswith(prefix) or (arg + os.sep) == prefix for arg in argv):
            found.append(int(entry))
    return found


def _kill_processes_in(folder: str) -> int:
    import signal

    killed = 0
    own_group = os.getpgid(0)
    for pid in _processes_in(folder):
        try:
            group = os.getpgid(pid)
            if group != own_group:
                os.killpg(group, signal.SIGKILL)
            else:
                os.kill(pid, signal.SIGKILL)
            killed += 1
        except OSError:
            continue
    return killed


def shutdown(timeout: float = 20.0) -> list[str]:
    """When the dashboard stops: cancel every check this worker runs, give each `timeout` seconds to stop, kill what
    is still running in its scratch folder (with its process group), remove the folder and record the check as
    "interrupted". Returns the ids of the checks it ended."""
    ended = []
    deadline = time.monotonic() + timeout
    for task_id, local in list(_LOCAL.items()):
        task = local["task"]
        was_running = task.get("finished_at") is None  # whatever it ends with now, the shutdown ended it
        if local.get("scope") is not None:
            local["scope"].set()
        runner = local.get("thread")
        if runner is not None:
            runner.join(max(0.0, deadline - time.monotonic()))
        workdir = local.get("workdir")
        if workdir:
            _kill_processes_in(workdir)
            shutil.rmtree(workdir, ignore_errors=True)
        if was_running:
            task.update(status="interrupted", finished_at=task.get("finished_at") or time.time(),
                        error="the dashboard stopped while this check ran; start it again")
        try:
            _write(task)
        except sqlite3.Error:
            pass
        _LOCAL.pop(task_id, None)
        ended.append(task_id)
    return ended


def scratch_grace_seconds() -> float:
    """How long a release-check scratch folder must have been left untouched before the startup sweep removes it
    (NOTEBOOK_API_DASHBOARD_RELEASE_SCRATCH_GRACE_SECONDS, default one hour): a dashboard with its own store (another
    installation on the host) may still be using a younger one."""
    try:
        return max(0.0, float(os.environ.get("NOTEBOOK_API_DASHBOARD_RELEASE_SCRATCH_GRACE_SECONDS", "3600")))
    except ValueError:
        return 3600.0


def _last_touched(path: str) -> float:
    newest = 0.0
    for dirpath, dirnames, filenames in os.walk(path):
        for name in [dirpath, *(os.path.join(dirpath, n) for n in dirnames + filenames)]:
            try:
                newest = max(newest, os.lstat(name).st_mtime)
            except OSError:
                continue
    return newest


def sweep_stale_scratch(root: str | None = None) -> list[str]:
    """At startup: remove release-check scratch folders that no running check of any worker uses (left behind by a
    dashboard that was killed) and that nothing touched for scratch_grace_seconds(), killing what still runs in them,
    and mark checks whose worker is gone as interrupted. Returns the removed folders."""
    root = root or tempfile.gettempdir()
    in_use = set()
    try:
        conn = _db()
        try:
            for row in conn.execute("SELECT task_id, status, record, host, pid, heartbeat FROM release_checks "
                                    "WHERE status IN (?, ?)", _ACTIVE).fetchall():
                if _abandoned(row):
                    _interrupt(conn, row)
                else:
                    workdir = json.loads(row[2]).get("_workdir")
                    if workdir:
                        in_use.add(os.path.realpath(workdir))
        finally:
            conn.close()
    except sqlite3.Error:
        return []  # without the store it cannot tell whose folder is whose: remove nothing
    in_use.update(os.path.realpath(local["workdir"]) for local in _LOCAL.values() if local.get("workdir"))
    removed = []
    try:
        names = os.listdir(root)
    except OSError:
        return removed
    for name in names:
        path = os.path.realpath(os.path.join(root, name))
        if not name.startswith(_SCRATCH_PREFIX) or path in in_use or not os.path.isdir(path) or os.path.islink(os.path.join(root, name)):
            continue
        try:
            if os.stat(path).st_uid != os.getuid():
                continue
        except OSError:
            continue
        if time.time() - _last_touched(path) < scratch_grace_seconds():
            continue
        _kill_processes_in(path)
        shutil.rmtree(path, ignore_errors=True)
        removed.append(path)
    return removed
