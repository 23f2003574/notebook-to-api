"""Plugin children get the notebook-call confinement and fail closed when required isolation is unavailable."""
import os

import pytest

from backend.plugins import plugin_sandbox as ps
from backend.plugins.plugin_sandbox import PluginSandbox, SandboxIsolationError, SandboxPolicy
from backend.runtime import isolated_execution as ie


def _box(**policy):
    box = PluginSandbox()
    box.create("p", SandboxPolicy(timeout_seconds=20, **policy))
    return box


def test_service_secrets_are_not_inherited(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ADMIN_DSN", "postgres://admin:pw@db/x")
    monkeypatch.setenv("SENTRY_DSN", "https://key@sentry.example/1")
    seen = _box().execute("p", lambda: sorted(k for k in os.environ if k in ("NOTEBOOK_API_ADMIN_DSN", "SENTRY_DSN")))
    assert seen == []
    assert os.environ["SENTRY_DSN"]  # the server itself is untouched


def test_child_hardening_runs_in_order(monkeypatch):
    calls = []
    for name in ("drop_to_call_user", "isolate_signals", "hide_protected_paths", "restrict_filesystem",
                 "scrub_service_secrets", "block_network", "_close_inherited_descriptors", "_apply_file_limits"):
        monkeypatch.setattr(ie, name, lambda *a, _n=name, **k: calls.append(_n))
    ie._ipc_harden_child_process([3])
    assert calls == ["drop_to_call_user", "isolate_signals", "hide_protected_paths", "restrict_filesystem",
                     "scrub_service_secrets", "block_network", "_close_inherited_descriptors", "_apply_file_limits"]


def test_required_isolation_fails_closed_when_unavailable(monkeypatch):
    def refuse(*a, **k):
        raise ie.IsolatedExecutionError("landlock unavailable")

    monkeypatch.setattr(ie, "restrict_filesystem", refuse)
    with pytest.raises(SandboxIsolationError, match="landlock unavailable"):
        _box(require_isolation=True).execute("p", lambda: "must not run")


def test_policy_reports_require_isolation_and_default_is_functional():
    assert SandboxPolicy(require_isolation=True).to_dict()["require_isolation"] is True
    assert _box().execute("p", lambda: 7 * 6) == 42


def test_hardening_failure_never_runs_plugin(monkeypatch, tmp_path):
    marker = tmp_path / "ran"
    monkeypatch.setattr(ie, "drop_to_call_user", lambda *a, **k: (_ for _ in ()).throw(ie.IsolatedExecutionError("cannot drop root")))
    with pytest.raises(SandboxIsolationError):
        _box().execute("p", lambda: marker.write_text("x"))
    assert not marker.exists()
    assert ps.SandboxIsolationError is SandboxIsolationError
