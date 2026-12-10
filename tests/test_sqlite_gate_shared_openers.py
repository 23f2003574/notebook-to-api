"""Every SQLite opener applies the integrity gate: governance stores fail closed, disposable stores are quarantined and rebuilt."""
import sqlite3
import threading

import pytest

from backend import dashboard_compile_slots as slots
from backend import dashboard_rate_limit as rate
from backend.observability.sqlite_deployment_governance_provider_secrets import (
    SQLiteGovernanceIntegrityProviderSecretsRepository,
)
from backend.persistence import sqlite_integrity as si
from backend.persistence.sqlite_database import SQLiteDatabase, SQLiteDatabaseConfig


@pytest.fixture(autouse=True)
def _fresh():
    si.reset_state_for_tests()
    si.RECOVERIES.clear()
    yield
    si.reset_state_for_tests()
    si.RECOVERIES.clear()


def _garbage(path):
    path.write_bytes(b"this is not a sqlite database" * 400)


def _database(path):
    return SQLiteDatabase(SQLiteDatabaseConfig(database_path=path))


def test_a_corrupt_provider_secrets_store_refuses_to_open_and_keeps_its_evidence(tmp_path):
    db = tmp_path / "gov.db"
    _garbage(db)
    with pytest.raises(si.DatabaseCorruptError):
        SQLiteGovernanceIntegrityProviderSecretsRepository(_database(db))
    assert list(tmp_path.glob("gov.db.corrupt-*")) and db.read_bytes().startswith(b"this is not")  # never recreated
    with pytest.raises(si.DatabaseCorruptError):
        _database(db).connect()


def test_a_healthy_shared_database_still_opens_migrates_and_is_marked(tmp_path):
    database = _database(tmp_path / "gov.db")
    database.initialize()
    with database.connection() as connection:
        assert connection.execute("select 1").fetchone()[0] == 1
    assert (tmp_path / "gov.db.initialized").exists()


def test_a_truncated_governance_store_fails_closed_after_a_restart(tmp_path):
    db = tmp_path / "gov.db"
    _database(db).initialize()
    si.reset_state_for_tests()
    db.write_bytes(b"")
    with pytest.raises(si.DatabaseCorruptError):
        _database(db).connect()


def test_the_gate_runs_once_per_process_not_per_connection(tmp_path, monkeypatch):
    db = tmp_path / "gov.db"
    database = _database(db)
    database.initialize()
    calls = []
    real = si.integrity_problems
    monkeypatch.setattr(si, "integrity_problems", lambda *a, **k: calls.append(1) or real(*a, **k))
    for _ in range(5):
        database.connect().close()
    assert len(calls) <= 1


def test_a_transient_lock_is_not_reported_as_corruption(tmp_path, monkeypatch):
    db = tmp_path / "gov.db"
    _database(db).initialize()
    si.reset_state_for_tests()

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(si, "integrity_problems", locked)
    _database(db).connect().close()  # opens; the check is simply retried at the next open
    assert str(db) not in si._CHECKED


def test_a_damaged_rate_limit_store_is_quarantined_rebuilt_and_reported(tmp_path):
    db = tmp_path / "rate.db"
    _garbage(db)
    rate._LOCAL.__dict__.clear()
    conn = rate._connect(str(db))
    assert conn.execute("select count(*) from rate_windows").fetchone()[0] == 0
    assert list(tmp_path.glob("rate.db.quarantined-*")) and si.RECOVERIES == ["rate.db"]
    conn.close()
    rate._LOCAL.__dict__.clear()


def test_a_damaged_compile_slot_store_is_quarantined_and_rebuilt(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_DIR", str(tmp_path))
    _garbage(tmp_path / "leases.db")
    conn = slots._lease_db()
    assert conn.execute("select count(*) from leases").fetchone()[0] == 0
    conn.close()
    assert list(tmp_path.glob("leases.db.quarantined-*")) and si.RECOVERIES == ["leases.db"]


def test_a_vanished_or_emptied_disposable_store_is_simply_fresh(tmp_path):
    db = tmp_path / "rate.db"
    sqlite3.connect(db).execute("create table t (v)").connection.commit()
    si.ensure_database_healthy(db)
    assert (tmp_path / "rate.db.initialized").exists()
    db.write_bytes(b"")
    assert si.recover_disposable(db) is None and not (tmp_path / "rate.db.initialized").exists() and si.RECOVERIES == []


def test_concurrent_startup_on_a_new_database_has_no_errors(tmp_path):
    database = _database(tmp_path / "gov.db")
    errors = []

    def start():
        try:
            database.initialize()
            database.connect().close()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=start) for _ in range(10)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
