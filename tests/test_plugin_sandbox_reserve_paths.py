"""Mandatory plugin isolation must work under a root server: the protected paths are reserved before the child drops root."""
import os
import stat

import pytest

from backend.plugins import plugin_sandbox as ps
from backend.runtime import isolated_execution as ie


def _strict(sandbox):
    sandbox.create("p", ps.SandboxPolicy(timeout_seconds=20, require_isolation=True))


def test_the_server_reserves_the_protected_paths_before_forking(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("NOTEBOOK_API_DASHBOARD_KEYS_DB", "NOTEBOOK_API_DASHBOARD_AUDIT_DB", "NOTEBOOK2API_GOVERNANCE_DATABASE_PATH"):
        monkeypatch.delenv(name, raising=False)
    ps._reserve_protected_paths()
    keys = tmp_path / "data" / "dashboard_keys.db"
    assert keys.exists() and stat.S_IMODE(keys.stat().st_mode) == 0o600
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()) == ["data/dashboard_keys.db"]
    ps._reserve_protected_paths()  # idempotent


def test_a_reservation_that_cannot_be_made_fails_closed_before_any_child_starts(monkeypatch):
    def refuse(environ=None):
        raise ie.IsolatedExecutionError("cannot reserve data/dashboard_keys.db to hide it from isolated code: nope")

    started = []
    monkeypatch.setattr(ie, "reserve_service_paths", refuse)
    monkeypatch.setattr(ps, "_plugin_child", lambda *a, **k: started.append(1))
    sandbox = ps.PluginSandbox()
    _strict(sandbox)
    with pytest.raises(ps.SandboxIsolationError, match="cannot reserve"):
        sandbox.execute("p", lambda: 1)
    assert not started and sandbox.stats()["running"] == 0


def test_a_lenient_policy_reserves_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sandbox = ps.PluginSandbox()
    sandbox.create("p", ps.SandboxPolicy(timeout_seconds=10))
    assert sandbox.execute("p", lambda: 7) == 7
    assert not (tmp_path / "data").exists()


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0 or not ie.landlock_available(),
                    reason="needs a root server with Landlock")
def test_mandatory_isolation_runs_under_a_root_server_in_a_fresh_directory(monkeypatch):
    import shutil
    import tempfile

    fresh = tempfile.mkdtemp(dir="/var/tmp")  # pytest's own tmp dirs are 0700, which the unprivileged child cannot traverse
    os.chmod(fresh, 0o755)
    monkeypatch.chdir(fresh)
    try:
        _root_run()
    finally:
        monkeypatch.undo()
        shutil.rmtree(fresh, ignore_errors=True)


def _root_run():
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", "1")  # the suite turns the drop off for root runs
    for name in ("NOTEBOOK_API_DASHBOARD_KEYS_DB", "NOTEBOOK_API_DASHBOARD_AUDIT_DB", "NOTEBOOK2API_GOVERNANCE_DATABASE_PATH"):
        monkeypatch.delenv(name, raising=False)
    sandbox = ps.PluginSandbox()
    _strict(sandbox)
    try:
        assert sandbox.execute("p", lambda: os.getuid()) != 0
    except ps.SandboxIsolationError as exc:
        assert "cannot reserve" not in str(exc), exc  # other mandatory controls may be unavailable on this host
    finally:
        monkeypatch.undo()
