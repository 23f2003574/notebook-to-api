"""A store that once held data and is later emptied or removed is corruption, never a fresh store."""
import os
import sqlite3
import stat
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
    dashboard_keys._READY.clear()


def _populated(path):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (v TEXT)")
    conn.execute("INSERT INTO t VALUES ('x')")
    conn.commit()
    conn.close()


def _restart():
    si.reset_state_for_tests()
    dashboard_keys._READY.clear()


def test_first_initialisation_is_fine_and_leaves_an_owner_only_marker(tmp_path):
    db = tmp_path / "s.db"
    si.ensure_database_healthy(db)  # missing: a fresh store
    assert not (tmp_path / "s.db.initialized").exists()
    _populated(db)
    si.ensure_database_healthy(db)
    marker = tmp_path / "s.db.initialized"
    assert marker.exists() and stat.S_IMODE(marker.stat().st_mode) == 0o600 and marker.stat().st_uid == os.geteuid()


def test_an_interrupted_first_start_with_an_empty_file_and_no_marker_is_still_fresh(tmp_path):
    db = tmp_path / "s.db"
    db.write_bytes(b"")
    si.ensure_database_healthy(db)  # never held data: nothing to lose


def test_a_zero_byte_store_that_held_data_is_corruption_and_the_evidence_is_kept(tmp_path):
    db = tmp_path / "s.db"
    _populated(db)
    si.ensure_database_healthy(db)
    _restart()
    db.write_bytes(b"")
    with pytest.raises(si.DatabaseCorruptError, match="empty"):
        si.ensure_database_healthy(db)
    assert list(tmp_path.glob("s.db.corrupt-*"))
    with pytest.raises(si.DatabaseCorruptError):  # and every later open still fails closed
        si.ensure_database_healthy(db)


def test_a_deleted_store_with_a_marker_is_corruption_until_an_operator_quarantines_it(tmp_path):
    db = tmp_path / "s.db"
    _populated(db)
    si.ensure_database_healthy(db)
    _restart()
    db.unlink()
    with pytest.raises(si.DatabaseCorruptError, match="missing"):
        si.ensure_database_healthy(db)
    si.quarantine(db)
    assert not (tmp_path / "s.db.initialized").exists()
    si.ensure_database_healthy(db)  # a deliberate fresh start is possible again


def test_a_healthy_restored_database_is_accepted(tmp_path):
    db = tmp_path / "s.db"
    _populated(db)
    si.ensure_database_healthy(db)
    _restart()
    db.unlink()
    _populated(db)  # restored from a backup
    si.ensure_database_healthy(db)


def test_the_key_store_fails_closed_after_truncation_instead_of_reinitialising(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_KEYS_DB", str(tmp_path / "keys.db"))
    dashboard_keys._connect(create=True).close()
    assert (tmp_path / "keys.db.initialized").exists()
    _restart()
    (tmp_path / "keys.db").write_bytes(b"")
    with pytest.raises(si.DatabaseCorruptError):
        dashboard_keys.list_keys()


def test_the_audit_store_fails_closed_and_keeps_its_evidence(tmp_path):
    path = tmp_path / "audit.db"
    store = SqliteAuditStore(path)
    assert (tmp_path / "audit.db.initialized").exists()
    store.close()
    _restart()
    path.write_bytes(b"")
    with pytest.raises(si.DatabaseCorruptError):
        SqliteAuditStore(path)
    assert list(tmp_path.glob("audit.db.corrupt-*"))


def test_concurrent_first_opens_create_one_marker_and_no_errors(tmp_path):
    db = tmp_path / "s.db"
    _populated(db)
    errors = []

    def run():
        try:
            si.mark_initialized(db)
            si.ensure_database_healthy(db)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors and (tmp_path / "s.db.initialized").exists()


def test_a_corrupt_non_empty_database_still_raises(tmp_path):
    db = tmp_path / "s.db"
    _populated(db)
    data = bytearray(db.read_bytes())
    data[:16] = b"X" * 16
    db.write_bytes(bytes(data))
    with pytest.raises(si.DatabaseCorruptError):
        si.ensure_database_healthy(db)
