"""NOTEBOOK_API_ISOLATE_REQUIRE_RESTRICTED_READS: report the proven read confinement and refuse to run unconfined."""
import importlib
import os
import shutil

import nbformat
import pytest
from fastapi.testclient import TestClient

from backend.compiler import compile_notebook
from backend.generator import security_profile
from backend.runtime import isolated_execution as ie

RESTRICT = "NOTEBOOK_API_ISOLATE_RESTRICT_READS"
REQUIRE = "NOTEBOOK_API_ISOLATE_REQUIRE_RESTRICTED_READS"
needs_landlock = pytest.mark.skipif(not ie.landlock_available(), reason="Landlock is not available on this host")


def _stub(monkeypatch, readable):
    monkeypatch.setattr(ie, "run_isolated", lambda *a, **k: {"readable": readable, "roots": 7})
    ie._FS_CACHE.clear()


def test_disabled_restriction_is_reported_not_claimed():
    status = ie.filesystem_restriction_status({RESTRICT: "0"})
    assert status["state"] == "disabled" and status["verified"] is False


def test_a_child_that_can_still_read_is_unconfined(monkeypatch):
    _stub(monkeypatch, ["/etc/passwd"])
    status = ie.filesystem_restriction_status({RESTRICT: "1", REQUIRE: "1"})
    assert status["state"] == "unconfined" and status["verified"] is False and "/etc/passwd" in status["detail"]


def test_a_confined_child_is_enforced(monkeypatch):
    _stub(monkeypatch, [])
    status = ie.filesystem_restriction_status({RESTRICT: "1"})
    assert status["state"] == "enforced" and status["verified"] is True and status["allowed_roots"] == 7


def test_startup_refuses_unconfined_reads_when_required_and_tolerates_them_otherwise(monkeypatch):
    _stub(monkeypatch, ["/etc/passwd"])
    with pytest.raises(ie.IsolatedExecutionError, match="REQUIRE_RESTRICTED_READS"):
        ie.check_isolation_for_startup({RESTRICT: "1", REQUIRE: "1"})
    ie.check_isolation_for_startup({RESTRICT: "1"})  # development: only reported


def test_requiring_confinement_while_it_is_switched_off_refuses_to_start():
    with pytest.raises(ie.IsolatedExecutionError, match="RESTRICT_READS is off"):
        ie.check_isolation_for_startup({RESTRICT: "0", REQUIRE: "1"})


def test_a_child_that_cannot_start_fails_the_requirement(monkeypatch):
    def refuse(*a, **k):
        raise ie.IsolatedExecutionError("cannot restrict the notebook's filesystem access (Landlock is not available in this kernel)")

    monkeypatch.setattr(ie, "run_isolated", refuse)
    ie._FS_CACHE.clear()
    assert ie.filesystem_restriction_status({RESTRICT: "1", REQUIRE: "1"})["state"] == "failed"
    with pytest.raises(ie.IsolatedExecutionError):
        ie.check_isolation_for_startup({RESTRICT: "1", REQUIRE: "1"})


def test_without_landlock_a_required_restriction_runs_no_notebook_code(monkeypatch):
    monkeypatch.setenv(RESTRICT, "1")
    monkeypatch.setenv(REQUIRE, "1")
    monkeypatch.setattr("platform.machine", lambda: "riscv64")  # no Landlock syscall numbers for this machine
    ie._RESTRICTED = None
    with pytest.raises(ie.IsolatedExecutionError, match="REQUIRE_RESTRICTED_READS"):
        ie.restrict_filesystem()
    monkeypatch.delenv(REQUIRE)
    assert ie.restrict_filesystem() == []  # optional development mode: warns and carries on


@needs_landlock
def test_a_real_call_cannot_read_a_world_readable_file_outside_the_allow_list(monkeypatch):
    import tempfile

    try:  # the user's home is outside the allow list and writable on every runner (/srv is not)
        secret_dir = tempfile.mkdtemp(prefix=".nb2api_fs_probe_", dir=os.path.expanduser("~"))
    except OSError:
        pytest.skip("no writable directory outside the allow list")
    secret = os.path.join(secret_dir, "secret.txt")
    with open(secret, "w") as fh:
        fh.write("host credential")
    os.chmod(secret_dir, 0o755)
    os.chmod(secret, 0o644)
    monkeypatch.setenv(RESTRICT, "1")
    monkeypatch.setenv(REQUIRE, "1")
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", "0")  # prove Landlock itself, not file permissions
    try:
        def read(path):
            try:
                return open(path).read()
            except OSError as exc:
                return type(exc).__name__

        assert ie.run_isolated(read, (secret,)) == "PermissionError"
        ie._FS_CACHE.clear()
        status = ie.filesystem_restriction_status(force=True)
        assert status["state"] == "enforced" and status["verified"] is True
    finally:
        shutil.rmtree(secret_dir, ignore_errors=True)


def test_the_secure_profile_requires_it_for_deployments():
    assert security_profile.defaults()[REQUIRE] == "1"
    assert REQUIRE in security_profile.DEPLOYMENT_ONLY_DEFAULTS


def test_ready_is_503_when_required_reads_are_not_restricted(tmp_path, monkeypatch):
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell('def ping() -> dict:\n    """Say pong."""\n    return {"pong": True}\n')]
    nbformat.write(nb, str(tmp_path / "nb.ipynb"))
    compile_notebook(str(tmp_path / "nb.ipynb"), str(tmp_path / "fs_ready"))
    monkeypatch.syspath_prepend(str(tmp_path))
    module = importlib.import_module("fs_ready.app")
    client = TestClient(module.app)
    monkeypatch.setattr(module, "ISOLATE_EXECUTION", True)
    unconfined = {"state": "unconfined", "verified": False, "required": True}
    monkeypatch.setattr(module, "filesystem_restriction_status", lambda *a, **k: unconfined)
    refused = client.get("/ready")
    assert refused.status_code == 503 and refused.json()["reason"] == "filesystem_not_restricted"
    monkeypatch.setattr(module, "filesystem_restriction_status", lambda *a, **k: {**unconfined, "required": False})
    ready = client.get("/ready")
    assert ready.status_code == 200 and ready.json()["isolation"]["filesystem"]["state"] == "unconfined"
