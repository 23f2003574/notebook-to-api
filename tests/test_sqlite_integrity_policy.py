"""Corrupt key/audit databases are detected once, preserved as evidence, never silently recreated, and fail closed."""
import sqlite3
import threading

import pytest

from backend import dashboard_keys
from backend.observability.deployment_governance_audit_store import SqliteAuditStore
from backend.persistence import sqlite_integrity as si


@pytest.fixture(autouse=True)
def _fresh():
    si.reset_state_for_tests()
    dashboard_keys._READY.clear()
    yield
    si.reset_state_for_tests()


def _make(path, wal=False):
    conn = sqlite3.connect(path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    conn.executemany("INSERT INTO t (v) VALUES (?)", [("x" * 200,)] * 200)
    conn.commit()
    conn.close()


def _damage(path):
    data = bytearray(path.read_bytes())
    for i in range(4096, min(len(data), 4096 * 4)):
        data[i] = 0xFF
    path.write_bytes(bytes(data))


def test_healthy_database_passes_and_is_checked_once(tmp_path, monkeypatch):
    db = tmp_path / "ok.db"
    _make(db)
    calls = []
    real = si.integrity_problems
    monkeypatch.setattr(si, "integrity_problems", lambda p, *a: calls.append(p) or real(p, *a))
    si.ensure_database_healthy(db)
    si.ensure_database_healthy(db)
    assert len(calls) == 1
    si.ensure_database_healthy(tmp_path / "missing.db")  # nothing to lose


def test_corruption_is_detected_evidence_kept_and_open_fails_closed(tmp_path):
    db = tmp_path / "bad.db"
    _make(db)
    _damage(db)
    before = db.read_bytes()
    with pytest.raises(si.DatabaseCorruptError, match="integrity check"):
        si.ensure_database_healthy(db)
    assert db.read_bytes() == before  # never recreated or modified
    evidence = [p for p in tmp_path.iterdir() if ".corrupt-" in p.name]
    assert len(evidence) == 1 and evidence[0].stat().st_mode & 0o077 == 0
    with pytest.raises(si.DatabaseCorruptError):  # fails closed again without re-checking
        si.ensure_database_healthy(db)


def test_garbage_file_is_corrupt(tmp_path):
    db = tmp_path / "g.db"
    db.write_bytes(b"this is not a sqlite database" * 100)
    with pytest.raises(si.DatabaseCorruptError):
        si.ensure_database_healthy(db)


def test_key_store_fails_closed_and_keeps_keys_file(tmp_path, monkeypatch):
    db = tmp_path / "keys.db"
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_KEYS_DB", str(db))
    db.write_bytes(b"garbage" * 1000)
    with pytest.raises(si.DatabaseCorruptError):
        dashboard_keys.active_credentials()
    assert db.read_bytes() == b"garbage" * 1000


def test_audit_store_fails_closed(tmp_path):
    db = tmp_path / "audit.db"
    db.write_bytes(b"garbage" * 1000)
    with pytest.raises(si.DatabaseCorruptError):
        SqliteAuditStore(db)._connect()


def test_transient_lock_is_not_corruption(tmp_path):
    db = tmp_path / "locked.db"
    _make(db)
    assert si.is_corruption_error(sqlite3.DatabaseError("database disk image is malformed"))
    assert not si.is_corruption_error(sqlite3.OperationalError("database is locked"))
    assert not si.is_corruption_error(sqlite3.OperationalError("disk I/O error"))
    lock = sqlite3.connect(db, isolation_level=None)
    lock.execute("PRAGMA locking_mode=EXCLUSIVE")
    lock.execute("BEGIN EXCLUSIVE")
    try:
        si.ensure_database_healthy(db)  # busy: not marked corrupt, not marked checked
    finally:
        lock.close()
    assert str(db) not in si._CORRUPT
    si.ensure_database_healthy(db)


def test_wal_files_are_preserved_and_quarantine_moves_everything(tmp_path):
    db = tmp_path / "w.db"
    _make(db, wal=True)
    keep = sqlite3.connect(db)  # keeps -wal/-shm present
    keep.execute("INSERT INTO t (v) VALUES ('tail')")
    keep.commit()
    assert (tmp_path / "w.db-wal").exists()
    copied = si.preserve_evidence(db)
    assert any(p.name.startswith(copied.name) and p.name.endswith("-wal") for p in tmp_path.iterdir())
    target = si.quarantine(db)
    keep.close()
    assert not db.exists() and target.exists()
    si.ensure_database_healthy(db)  # a fresh database may now be created


def test_concurrent_first_open_checks_safely(tmp_path):
    db = tmp_path / "c.db"
    _make(db)
    errors = []

    def go():
        try:
            si.ensure_database_healthy(db)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
