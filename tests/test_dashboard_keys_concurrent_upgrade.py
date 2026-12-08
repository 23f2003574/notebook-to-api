"""The key store's schema upgrade is safe when many processes start against a legacy database at once."""
import multiprocessing
import sqlite3

import pytest

from backend import dashboard_keys


def _legacy(path):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE dashboard_keys (name TEXT PRIMARY KEY, digest TEXT NOT NULL, scope TEXT NOT NULL,"
                 " expires TEXT, created_at TEXT NOT NULL, rotated_at TEXT, revoked_at TEXT)")
    conn.execute("INSERT INTO dashboard_keys (name, digest, scope, created_at) VALUES ('ci', 'd', 'read', 't')")
    conn.commit()
    conn.close()


def _start(path, barrier, queue):
    import os
    os.environ["NOTEBOOK_API_DASHBOARD_KEYS_DB"] = path
    try:
        barrier.wait(30)
        conn = dashboard_keys._connect(create=True)
        conn.close()
        queue.put("ok")
    except Exception as exc:  # noqa: BLE001
        queue.put(f"{type(exc).__name__}: {exc}")


def test_twenty_concurrent_starts_against_a_legacy_database(tmp_path):
    path = str(tmp_path / "keys.db")
    _legacy(path)
    ctx = multiprocessing.get_context("fork")
    barrier, queue = ctx.Barrier(20), ctx.Queue()
    procs = [ctx.Process(target=_start, args=(path, barrier, queue)) for _ in range(20)]
    [p.start() for p in procs]
    results = [queue.get(timeout=60) for _ in procs]
    [p.join(30) for p in procs]
    assert results == ["ok"] * 20
    conn = sqlite3.connect(path)
    assert "last_used_at" in {r[1] for r in conn.execute("PRAGMA table_info(dashboard_keys)")}
    assert conn.execute("SELECT name, digest, scope FROM dashboard_keys").fetchall() == [("ci", "d", "read")]


def test_an_already_upgraded_database_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_KEYS_DB", str(tmp_path / "k.db"))
    dashboard_keys._READY.clear()
    dashboard_keys._connect(create=True).close()
    dashboard_keys._READY.clear()
    conn = dashboard_keys._connect(create=True)
    assert conn.execute("SELECT COUNT(*) FROM dashboard_keys").fetchone()[0] == 0


def test_a_racing_writer_adding_the_column_first_is_tolerated(tmp_path):
    path = tmp_path / "k.db"
    _legacy(str(path))
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    real = conn.execute
    # Make the column look absent although it exists, as when another process adds it between the check and the ALTER.
    sqlite3.connect(path).executescript("ALTER TABLE dashboard_keys ADD COLUMN last_used_at TEXT")

    class Stale:
        def __init__(self, inner):
            self.inner = inner

        def execute(self, sql, *args):
            if sql.startswith("PRAGMA table_info(dashboard_keys)"):
                return iter([])
            return self.inner.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    dashboard_keys._upgrade_schema(Stale(conn))
    assert real("SELECT COUNT(*) FROM dashboard_keys").fetchone()[0] == 1


def test_a_failed_upgrade_rolls_back_and_keeps_existing_keys(tmp_path):
    path = tmp_path / "k.db"
    _legacy(str(path))
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row

    class Failing:
        def __init__(self, inner):
            self.inner = inner

        def execute(self, sql, *args):
            if "key_mutations" in sql:
                raise sqlite3.OperationalError("disk I/O error")
            return self.inner.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    with pytest.raises(sqlite3.OperationalError):
        dashboard_keys._upgrade_schema(Failing(conn))
    check = sqlite3.connect(path)
    assert "last_used_at" not in {r[1] for r in check.execute("PRAGMA table_info(dashboard_keys)")}  # the ALTER was rolled back
    assert check.execute("SELECT COUNT(*) FROM dashboard_keys").fetchone()[0] == 1
    dashboard_keys._upgrade_schema(conn)  # and a retry then succeeds
