"""Applied migrations are checksummed; edited history and databases from newer releases are refused, legacy ones adopted."""
import sqlite3
import threading

import pytest

from backend.persistence.sqlite_database import (
    SQLiteDatabase, SQLiteDatabaseConfig, SQLiteMigration, SQLiteMigrationDriftError, SQLiteMigrationError, SQLiteSchemaTooNewError,
)

M1 = SQLiteMigration(1, "create t", ("CREATE TABLE t (id INTEGER PRIMARY KEY)",))
M2 = SQLiteMigration(2, "add c", ("ALTER TABLE t ADD COLUMN c TEXT",))


def _db(path):
    return SQLiteDatabase(SQLiteDatabaseConfig(database_path=path))


def test_clean_history_reapplies_nothing_and_stores_checksums(tmp_path):
    db = _db(tmp_path / "a.db")
    db.initialize([M1, M2])
    assert _db(tmp_path / "a.db").apply_migrations([M1, M2]) == ()
    rows = sqlite3.connect(tmp_path / "a.db").execute("SELECT version, checksum FROM notebook2api_schema_migrations ORDER BY 1").fetchall()
    assert rows == [(1, M1.checksum), (2, M2.checksum)] and M1.checksum != M2.checksum


def test_an_edited_applied_migration_is_refused(tmp_path):
    _db(tmp_path / "a.db").initialize([M1])
    edited = SQLiteMigration(1, "create t", ("CREATE TABLE t (id INTEGER PRIMARY KEY, extra TEXT)",))
    with pytest.raises(SQLiteMigrationDriftError, match="checksum mismatch"):
        _db(tmp_path / "a.db").apply_migrations([edited, M2])
    assert sqlite3.connect(tmp_path / "a.db").execute("SELECT COUNT(*) FROM notebook2api_schema_migrations").fetchone()[0] == 1


def test_a_database_from_a_newer_release_is_refused_untouched(tmp_path):
    _db(tmp_path / "a.db").initialize([M1, M2])
    with pytest.raises(SQLiteSchemaTooNewError, match=r"\[2\]"):
        _db(tmp_path / "a.db").apply_migrations([M1])
    assert sqlite3.connect(tmp_path / "a.db").execute("SELECT COUNT(*) FROM notebook2api_schema_migrations").fetchone()[0] == 2


def test_a_legacy_table_without_checksums_is_adopted_once(tmp_path):
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE notebook2api_schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL DEFAULT 'x')")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO notebook2api_schema_migrations (version, name) VALUES (1, 'create t')")
    conn.commit()
    conn.close()
    assert _db(path).apply_migrations([M1, M2]) == (2,)
    rows = sqlite3.connect(path).execute("SELECT version, checksum FROM notebook2api_schema_migrations ORDER BY 1").fetchall()
    assert rows == [(1, M1.checksum), (2, M2.checksum)]
    with pytest.raises(SQLiteMigrationDriftError):  # after adoption it is enforced
        _db(path).apply_migrations([SQLiteMigration(1, "create t", ("CREATE TABLE t (id INTEGER PRIMARY KEY, z INT)",)), M2])


def test_a_failing_migration_rolls_back_its_row(tmp_path):
    bad = SQLiteMigration(2, "bad", ("CREATE TABLE ok (id INT)", "THIS IS NOT SQL"))
    db = _db(tmp_path / "a.db")
    db.initialize([M1])
    with pytest.raises(SQLiteMigrationError):
        db.apply_migrations([M1, bad])
    conn = sqlite3.connect(tmp_path / "a.db")
    assert conn.execute("SELECT COUNT(*) FROM notebook2api_schema_migrations").fetchone()[0] == 1
    assert conn.execute("SELECT name FROM sqlite_master WHERE name='ok'").fetchone() is None


def test_concurrent_initialization_applies_each_migration_once(tmp_path):
    errors = []

    def run():
        try:
            _db(tmp_path / "c.db").initialize([M1, M2])
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(8)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert errors == []
    assert sqlite3.connect(tmp_path / "c.db").execute("SELECT COUNT(*) FROM notebook2api_schema_migrations").fetchone()[0] == 2
