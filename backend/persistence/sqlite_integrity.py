"""First-open integrity policy shared by the dashboard key store, dashboard storage and the governance audit store.

A corrupt security or audit database is never silently recreated: it is detected once per process (PRAGMA quick_check,
not per request), an evidence copy is preserved beside it (owner-only, WAL/SHM included), and every later open fails
closed with DatabaseCorruptError until an operator quarantines or restores the files. Lock contention and I/O pressure
are transient (sqlite3.OperationalError) and are never reported as corruption.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path

_CORRUPTION_MARKERS = ("malformed", "not a database", "disk image", "corrupt")
_SIDECARS = ("", "-wal", "-shm", "-journal")
_CHECKED: set[str] = set()
_CORRUPT: dict[str, str] = {}
_LOCK = threading.Lock()


class DatabaseCorruptError(RuntimeError):
    """The database file failed its integrity check; opening it is refused (fail closed)."""


def is_corruption_error(exc: BaseException) -> bool:
    """True for SQLite errors that mean damaged data; busy/locked/readonly/IO errors are transient and return False."""
    if not isinstance(exc, sqlite3.DatabaseError) or isinstance(exc, (sqlite3.IntegrityError, sqlite3.ProgrammingError)):
        return False
    text = str(exc).lower()
    if "locked" in text or "busy" in text:
        return False
    return any(marker in text for marker in _CORRUPTION_MARKERS)


def integrity_problems(path: Path | str, limit: int = 5) -> list[str]:
    """Problems found by PRAGMA quick_check (empty when healthy). Transient errors propagate as OperationalError."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        try:
            rows = conn.execute("PRAGMA quick_check(%d)" % int(limit)).fetchall()
        except sqlite3.DatabaseError as exc:
            if is_corruption_error(exc):
                return [type(exc).__name__]
            raise
        return [] if rows == [("ok",)] else [str(row[0])[:200] for row in rows]
    finally:
        conn.close()


def _files(path: Path) -> list[Path]:
    return [p for p in (Path(str(path) + suffix) for suffix in _SIDECARS) if p.exists()]


def preserve_evidence(path: Path | str) -> Path:
    """Copy the database and its WAL/SHM/journal files to <name>.corrupt-<timestamp>.<ext>, readable by the owner only."""
    path = Path(path)
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    target = path.with_name(f"{path.name}.corrupt-{stamp}-{os.getpid()}")
    for source in _files(path):
        copy = Path(str(target) + source.name[len(path.name):])
        shutil.copy2(source, copy)
        os.chmod(copy, 0o600)
    return target


def quarantine(path: Path | str) -> Path:
    """Operator action: move the database and its sidecar files aside so a fresh one can be created. Returns the new base path."""
    path = Path(path)
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    target = path.with_name(f"{path.name}.quarantined-{stamp}-{os.getpid()}")
    for source in _files(path):
        destination = Path(str(target) + source.name[len(path.name):])
        os.replace(source, destination)
        os.chmod(destination, 0o600)
    with _LOCK:
        _CHECKED.discard(str(path))
        _CORRUPT.pop(str(path), None)
    return target


def ensure_database_healthy(path: Path | str) -> None:
    """Check an existing database once per process. A missing or empty file is fine (nothing to lose); a damaged one raises."""
    key = str(path)
    with _LOCK:
        if key in _CORRUPT:
            raise DatabaseCorruptError(_CORRUPT[key])
        if key in _CHECKED:
            return
        file = Path(path)
        if not file.exists() or file.stat().st_size == 0:
            return
        try:
            problems = integrity_problems(file)
        except sqlite3.OperationalError:
            return  # locked or busy: transient, so do not mark it checked and try again on the next open
        if not problems:
            _CHECKED.add(key)
            return
        evidence = preserve_evidence(file)
        _CORRUPT[key] = (f"database {file.name} failed its integrity check ({'; '.join(problems)}); evidence kept at "
                         f"{evidence.name}; restore it or quarantine it before restarting")
        raise DatabaseCorruptError(_CORRUPT[key])


def reset_state_for_tests() -> None:
    with _LOCK:
        _CHECKED.clear()
        _CORRUPT.clear()
