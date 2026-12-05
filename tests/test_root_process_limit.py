"""RLIMIT_NPROC does not bind root, so a root child drops to an unprivileged user before the cap is applied, and
fails closed when it cannot."""
import os
import time

import pytest

from backend.runtime import isolated_execution as ie
from backend.runtime.isolated_execution import IsolatedExecutionError, can_drop_privileges, process_limit_will_bind, run_isolated

as_root = pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0 or not can_drop_privileges(),
                             reason="needs root with CAP_SETUID/CAP_SETGID")


def _fork_many():
    made = 0
    for _ in range(300):
        try:
            if os.fork() == 0:
                time.sleep(5)
                os._exit(0)
            made += 1
        except OSError:
            break
    return {"made": made, "uid": os.getuid(), "euid": os.geteuid()}


@as_root
def test_root_child_cannot_exceed_the_cap_and_the_service_survives():
    result = run_isolated(_fork_many, timeout=30, max_child_processes=32)
    assert 0 < result["made"] <= 40
    assert result["uid"] == result["euid"] >= ie._CALL_UID_BASE
    assert os.getuid() == 0 and run_isolated(lambda: 1, timeout=10, max_child_processes=32) == 1


@as_root
def test_without_a_cap_root_child_is_unprivileged_and_forks_freely():
    result = run_isolated(_fork_many, timeout=30)
    assert result["made"] == 300 and result["uid"] >= ie._CALL_UID_BASE


@as_root
def test_disabling_the_drop_reports_the_cap_as_not_enforced(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", "0")
    assert can_drop_privileges() is False and process_limit_will_bind() is False
    assert run_isolated(_fork_many, timeout=30, max_child_processes=32)["made"] == 300


def test_a_refused_drop_fails_closed_and_runs_no_notebook_code(monkeypatch, tmp_path):
    if os.geteuid() != 0:
        pytest.skip("only root needs the drop")
    marker = tmp_path / "ran"

    def refuse(uid=65534):
        raise PermissionError("setuid refused")

    monkeypatch.setattr(ie, "drop_privileges", refuse)

    def notebook():
        marker.write_text("x")
        return 1

    with pytest.raises(IsolatedExecutionError, match="setuid refused"):
        run_isolated(notebook, timeout=10, max_child_processes=32)
    assert not marker.exists()


def test_can_drop_privileges_is_false_for_non_root_and_without_the_capability(monkeypatch):
    monkeypatch.setattr(ie.os, "geteuid", lambda: 1000)
    assert can_drop_privileges() is False
    monkeypatch.setattr(ie.os, "geteuid", lambda: 0)
    monkeypatch.setattr(ie, "_effective_caps", lambda: 0)
    assert can_drop_privileges() is False
    monkeypatch.setattr(ie, "_effective_caps", lambda: (1 << 6) | (1 << 7))
    assert can_drop_privileges() is True
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", "off")
    assert can_drop_privileges() is False


def test_drop_privileges_refuses_when_root_is_regainable(monkeypatch):
    calls = []
    monkeypatch.setattr(ie.os, "setgroups", lambda g: calls.append("groups"))
    monkeypatch.setattr(ie.os, "setgid", lambda g: calls.append("gid"))
    monkeypatch.setattr(ie.os, "setuid", lambda u: calls.append(u))  # setuid(0) succeeds: the drop did not hold
    with pytest.raises(PermissionError, match="did not hold"):
        ie.drop_privileges()
    assert calls[:3] == ["groups", "gid", 65534]
