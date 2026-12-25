"""One safe way for dashboard stores to open a SQLite file in WAL mode when several processes start together.

Switching a database to WAL needs an exclusive lock, and SQLite does not apply the busy timeout to that switch: of
several processes opening a brand-new file at once, some fail at once with "database is locked". A store that treats
that as "unusable" then does the work the store exists to share. This helper reads the mode first, switches only when
needed, and retries a transient lock with a short backoff until a deadline; any other error is raised unchanged."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

OPEN_DEADLINE_SECONDS = 15.0


def _locked(exc: sqlite3.OperationalError) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def ensure_wal(conn: sqlite3.Connection, deadline_seconds: float = OPEN_DEADLINE_SECONDS) -> None:
    """Put `conn`'s database in WAL mode. Does nothing when it already is; retries a locked switch until the deadline."""
    deadline = time.monotonic() + deadline_seconds
    pause = 0.005
    while True:
        try:
            if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
                return
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if not _locked(exc) or time.monotonic() >= deadline:
                raise
        time.sleep(pause)
        pause = min(pause * 2, 0.25)


def open_wal(path: "str | Path", timeout: float = 10.0, deadline_seconds: float = OPEN_DEADLINE_SECONDS) -> sqlite3.Connection:
    """A connection (autocommit, `timeout` busy wait) to `path` in WAL mode; closed again if opening fails."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=timeout, isolation_level=None)
    try:
        ensure_wal(conn, deadline_seconds)
    except BaseException:
        conn.close()
        raise
    return conn
