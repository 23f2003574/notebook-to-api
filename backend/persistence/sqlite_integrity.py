"""First-open integrity policy shared by the dashboard key store, dashboard storage and the governance audit store.

A corrupt security or audit database is never silently recreated: it is detected once per process (PRAGMA quick_check,
not per request), an evidence copy is preserved beside it (owner-only, WAL/SHM included), and every later open fails
closed with DatabaseCorruptError until an operator quarantines or restores the files. Lock contention and I/O pressure
are transient (sqlite3.OperationalError) and are never reported as corruption.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path

_CORRUPTION_MARKERS = ("malformed", "not a database", "disk image", "corrupt")
_SIDECARS = ("", "-wal", "-shm", "-journal", ".initialized")  # ".initialized": see mark_initialized
_CHECKED: set[str] = set()
_CORRUPT: dict[str, str] = {}
_LOCK = threading.Lock()
_LOG = logging.getLogger("notebook2api.sqlite_integrity")
RECOVERIES: list[str] = []  # names of disposable stores quarantined and recreated in this process (observable by tests and operators)


class DatabaseCorruptError(RuntimeError):
    """The database file failed its integrity check; opening it is refused (fail closed). ``store`` is the file's bare name
    (never a directory), safe to show a client."""

    def __init__(self, message: str, store: str | None = None) -> None:
        super().__init__(message)
        self.store = store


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


def _marker(path: Path) -> Path:
    return Path(str(path) + ".initialized")


def mark_initialized(path: Path | str) -> None:
    """Record, once, that this store has held data: an owner-only marker beside it, created atomically (O_EXCL) only after the
    database file has content. A later missing or zero-byte file with a marker is damage or tampering, never a fresh store."""
    file = Path(path)
    try:
        if not file.exists() or file.stat().st_size == 0:
            return
        fd = os.open(_marker(file), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return
    except OSError:
        return  # best effort: the integrity check itself does not depend on the marker
    with os.fdopen(fd, "w") as handle:
        json.dump({"initialized_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "format": 1}, handle)


def ensure_database_healthy(path: Path | str) -> None:
    """Check an existing database once per process. A missing or empty file is fine (nothing to lose); a damaged one raises."""
    key = str(path)
    with _LOCK:
        if key in _CORRUPT:
            raise DatabaseCorruptError(_CORRUPT[key], store=Path(key).name)
        if key in _CHECKED:
            return
        file = Path(path)
        if not file.exists() or file.stat().st_size == 0:
            if not _marker(file).exists():
                return  # never held data (or an interrupted first start): nothing to lose
            evidence = preserve_evidence(file)
            _CORRUPT[key] = (f"database {file.name} held data before but is now {'missing' if not file.exists() else 'empty'}; "
                             f"evidence kept at {evidence.name}; restore it or quarantine it before restarting")
            raise DatabaseCorruptError(_CORRUPT[key], store=Path(key).name)
        try:
            problems = integrity_problems(file)
        except sqlite3.OperationalError:
            return  # locked or busy: transient, so do not mark it checked and try again on the next open
        if not problems:
            _CHECKED.add(key)
            mark_initialized(file)
            return
        evidence = preserve_evidence(file)
        _CORRUPT[key] = (f"database {file.name} failed its integrity check ({'; '.join(problems)}); evidence kept at "
                         f"{evidence.name}; restore it or quarantine it before restarting")
        raise DatabaseCorruptError(_CORRUPT[key], store=Path(key).name)


def inspect_database(path: Path | str) -> dict:
    """Read-only state of one store for operators (nothing is created, moved or marked): state is "ok", "fresh" (absent or
    empty and never used), "missing_after_use", "empty_after_use", "corrupt" or "busy" (locked: try again). ``problems`` are
    SQLite's own short findings."""
    file = Path(path)
    used = _marker(file).exists()
    if not file.exists():
        return {"state": "missing_after_use" if used else "fresh", "problems": []}
    if file.stat().st_size == 0:
        return {"state": "empty_after_use" if used else "fresh", "problems": []}
    try:
        problems = integrity_problems(file)
    except sqlite3.OperationalError:
        return {"state": "busy", "problems": []}
    return {"state": "corrupt" if problems else "ok", "problems": problems}


def recover_disposable(path: Path | str) -> Path | None:
    """The integrity gate for a store whose contents are rebuilt on demand (rate-limit windows, compile-slot leases).
    A damaged one is moved aside, evidence and sidecars included, with a warning, so a fresh store is created; a missing or
    emptied one is simply fresh. Never use this for a key, audit or governance store: those fail closed instead."""
    file = Path(path)
    if not file.exists() or file.stat().st_size == 0:
        _marker(file).unlink(missing_ok=True)
        return None
    try:
        ensure_database_healthy(file)
    except DatabaseCorruptError:
        moved = quarantine(file)
        RECOVERIES.append(file.name)
        _LOG.warning("sqlite_integrity disposable_store_recovered store=%s quarantined_as=%s", file.name, moved.name)
        return moved
    return None


def reset_state_for_tests() -> None:
    with _LOCK:
        _CHECKED.clear()
        _CORRUPT.clear()
