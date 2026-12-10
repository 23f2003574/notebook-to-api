"""A damaged store is a structured 503 with recovery steps, never a bare 500, and the operator can inspect and quarantine it."""
import json
import os
import sqlite3
import sys

import pytest
from fastapi.testclient import TestClient

from backend.persistence import sqlite_integrity as si


@pytest.fixture
def damaged_keys(tmp_path, monkeypatch):
    db = tmp_path / "secret-dir" / "keys.db"
    db.parent.mkdir()
    db.write_bytes(os.urandom(4096))
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_KEYS_DB", str(db))
    from backend import dashboard_keys

    si.reset_state_for_tests()
    dashboard_keys._READY.clear()
    yield db
    si.reset_state_for_tests()
    dashboard_keys._READY.clear()


@pytest.mark.parametrize("path", ["/health", "/ready", "/api/keys", "/api/health"])
def test_a_damaged_key_store_answers_503_with_recovery_steps_and_no_internals(damaged_keys, path):
    from backend.dashboard import app

    response = TestClient(app, raise_server_exceptions=False).get(path, headers={"X-API-Key": "x"})

    assert response.status_code == 503
    body = response.json()
    assert body["error"] == "database_corrupt" and body["store"] == "keys.db" and "db quarantine" in body["recovery"]
    assert "secret-dir" not in response.text and "malformed" not in response.text and "Traceback" not in response.text
    assert str(damaged_keys.parent) not in response.text


def test_a_healthy_service_is_unaffected(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_KEYS_DB", str(tmp_path / "ok.db"))
    from backend.dashboard import app

    response = TestClient(app, raise_server_exceptions=False).get("/openapi.json", headers={"X-API-Key": "x"})
    assert response.status_code != 503


def _cli(*argv, capsys=None):
    from backend import cli

    old = sys.argv
    sys.argv = ["notebook-to-api", *argv]
    try:
        with pytest.raises(SystemExit) as stop:
            cli.main()
    finally:
        sys.argv = old
    return stop.value.code


def _good(path):
    conn = sqlite3.connect(path)
    conn.execute("create table t (v)")
    conn.execute("insert into t values (1)")
    conn.commit()
    conn.close()


def test_check_reports_each_state_and_exits_2_when_a_store_is_damaged(tmp_path, capsys):
    good, bad, fresh = tmp_path / "good.db", tmp_path / "bad.db", tmp_path / "new.db"
    _good(good)
    bad.write_bytes(b"garbage" * 500)
    assert _cli("db", "check", str(good), str(fresh)) == 0
    capsys.readouterr()
    assert _cli("db", "check", "--json", str(good), str(bad)) == 2
    report = json.loads(capsys.readouterr().out)
    assert [(r["store"], r["state"]) for r in report] == [("good.db", "ok"), ("bad.db", "corrupt")]
    assert not (tmp_path / "good.db.initialized").exists()  # check is read-only


def test_check_output_names_the_state(tmp_path, capsys):
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"garbage" * 500)
    _cli("db", "check", str(bad))
    assert "corrupt" in capsys.readouterr().out


def test_quarantine_needs_confirmation_and_refuses_a_healthy_store(tmp_path, capsys):
    bad, good = tmp_path / "bad.db", tmp_path / "good.db"
    bad.write_bytes(b"garbage" * 500)
    _good(good)
    assert _cli("db", "quarantine", str(bad), "--dry-run") == 0 and bad.exists()
    assert _cli("db", "quarantine", str(bad)) == 1 and bad.exists()  # no --yes
    assert _cli("db", "quarantine", str(good), "--yes") == 1 and good.exists()  # healthy: needs --force
    assert _cli("db", "quarantine", str(bad), "--yes") == 0
    assert not bad.exists()
    moved = list(tmp_path.glob("bad.db.quarantined-*"))
    audit = [p for p in moved if p.name.endswith(".audit.json")]
    assert len(moved) == 2 and audit and oct(audit[0].stat().st_mode & 0o777) == "0o600"
    assert json.loads(audit[0].read_text())["state_before"] == "corrupt"


def test_quarantine_force_and_the_missing_case(tmp_path):
    good = tmp_path / "good.db"
    _good(good)
    assert _cli("db", "quarantine", str(good), "--yes", "--force") == 0 and not good.exists()
    assert _cli("db", "quarantine", str(tmp_path / "nothing.db"), "--yes") == 0


def test_an_emptied_store_that_was_used_is_reported(tmp_path):
    db = tmp_path / "s.db"
    _good(db)
    si.ensure_database_healthy(db)
    db.write_bytes(b"")
    assert _cli("db", "check", str(db)) == 2
    si.reset_state_for_tests()
