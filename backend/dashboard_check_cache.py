"""Deployment-check answers shared by every dashboard worker.

GET /api/deployment-checks imports the compiled notebook, which costs what a compile does, so its answer is kept until
a file of the app changes. The answers live in SQLite (beside release-checks.db, or
NOTEBOOK_API_DASHBOARD_DEPLOYMENT_CHECKS_DB), keyed by the app's folder and a hash of its files, so every worker of a
multi-worker dashboard reads the same answer, and a lease row makes one worker run the checks while the others wait
for its answer instead of running them again. ?refresh=true drops the stored answer for every worker. A store that
cannot be used (missing, locked, corrupt) never fails the request: the checks then simply run.
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Callable

MAX_CACHED = 64
LEASE_SECONDS = 600.0  # a lease older than this (or held by a process that is gone) is taken over
WAIT_SECONDS = 600.0  # how long a worker waits for another worker's run before running the checks itself
_POLL_SECONDS = 0.2


def store_path() -> Path:
    configured = os.environ.get("NOTEBOOK_API_DASHBOARD_DEPLOYMENT_CHECKS_DB", "").strip()
    if configured:
        return Path(configured)
    from backend.dashboard_compile_slots import slot_dir

    return slot_dir().parent / "deployment-checks.db"


def _db() -> sqlite3.Connection:
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS answers (root TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, "
                 "answer TEXT NOT NULL, stored_at REAL NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS leases (root TEXT PRIMARY KEY, holder TEXT NOT NULL, host TEXT NOT NULL, "
                 "pid INTEGER NOT NULL, expires REAL NOT NULL)")
    return conn


def fingerprint_hash(fingerprint: Any) -> str:
    return hashlib.sha256(json.dumps(fingerprint, sort_keys=True, default=str).encode()).hexdigest()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def read(root: str, fingerprint: str) -> "dict | None":
    """The stored answer for `root` in the state `fingerprint` describes, or None."""
    with _db() as conn:
        row = conn.execute("SELECT fingerprint, answer FROM answers WHERE root = ?", (root,)).fetchone()
    if row is None or row[0] != fingerprint:
        return None
    answer = json.loads(row[1])
    return answer if isinstance(answer, dict) else None


def write(root: str, fingerprint: str, answer: dict) -> None:
    with _db() as conn:
        conn.execute("INSERT OR REPLACE INTO answers (root, fingerprint, answer, stored_at) VALUES (?, ?, ?, ?)",
                     (root, fingerprint, json.dumps(answer, default=str), time.time()))
        conn.execute("DELETE FROM answers WHERE root NOT IN (SELECT root FROM answers ORDER BY stored_at DESC LIMIT ?)",
                     (MAX_CACHED,))


def invalidate(root: str) -> None:
    with _db() as conn:
        conn.execute("DELETE FROM answers WHERE root = ?", (root,))


def _take_lease(conn: sqlite3.Connection, root: str, holder: str) -> bool:
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT holder, host, pid, expires FROM leases WHERE root = ?", (root,)).fetchone()
        free = (row is None or row[3] < time.time()
                or (row[1] == socket.gethostname() and not _pid_alive(int(row[2]))))
        if free:
            conn.execute("INSERT OR REPLACE INTO leases (root, holder, host, pid, expires) VALUES (?, ?, ?, ?, ?)",
                         (root, holder, socket.gethostname(), os.getpid(), time.time() + LEASE_SECONDS))
        conn.execute("COMMIT")
        return free
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _drop_lease(root: str, holder: str) -> None:
    with _db() as conn:
        conn.execute("DELETE FROM leases WHERE root = ? AND holder = ?", (root, holder))


def shared_answer(root: str, fingerprint: Callable[[], Any], run: Callable[[], dict], refresh: bool = False) -> "tuple[dict, bool]":
    """(answer, cached): the stored answer for `root` when its files are unchanged, else the answer of one run of
    `run`, made by whichever worker holds the lease and shared with the others. Falls back to running the checks
    when the store cannot be used."""
    holder = uuid.uuid4().hex
    try:
        if refresh:
            invalidate(root)
        else:
            kept = read(root, fingerprint_hash(fingerprint()))
            if kept is not None:
                return kept, True
        deadline = time.monotonic() + WAIT_SECONDS
        while True:
            conn = _db()
            try:
                leased = _take_lease(conn, root, holder)
            finally:
                conn.close()
            if leased:
                break
            time.sleep(_POLL_SECONDS)
            kept = read(root, fingerprint_hash(fingerprint()))
            if kept is not None:  # the worker holding the lease finished: its answer is ours
                return kept, True
            if time.monotonic() > deadline:
                return run(), False
    except (sqlite3.Error, OSError, ValueError):
        return run(), False
    try:
        try:
            kept = None if refresh else read(root, fingerprint_hash(fingerprint()))
        except (sqlite3.Error, ValueError):
            kept = None
        if kept is not None:
            return kept, True
        answer = run()
        try:
            write(root, fingerprint_hash(fingerprint()), answer)
        except (sqlite3.Error, OSError):
            pass
        return answer, False
    finally:
        try:
            _drop_lease(root, holder)
        except (sqlite3.Error, OSError):
            pass
