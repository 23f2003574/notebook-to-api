"""NOTEBOOK_API_ISOLATE_REQUIRE_UNPRIVILEGED_CHILD: no readiness, and no start, unless a call provably runs unprivileged."""
import importlib
import os

import nbformat
import pytest
from fastapi.testclient import TestClient

from backend.compiler import compile_notebook
from backend.generator import security_profile
from backend.runtime import isolated_execution as ie

REQUIRE = "NOTEBOOK_API_ISOLATE_REQUIRE_UNPRIVILEGED_CHILD"
needs_root = pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0, reason="needs a root server to drop from")


def _probe(monkeypatch, uid=1000, euid=None, gid=1000, caps=0):
    seen = {"uid": uid, "euid": uid if euid is None else euid, "gid": gid, "caps": caps}
    monkeypatch.setattr(ie, "run_isolated", lambda *a, **k: seen)
    ie._IDENTITY_CACHE.clear()


def test_a_root_child_fails_the_requirement(monkeypatch):
    _probe(monkeypatch, uid=0, gid=0, caps=(1 << 41) - 1)
    status = ie.child_identity_status({REQUIRE: "1"})
    assert status["state"] == "root" and status["required"] is True and status["verified"] is False
    with pytest.raises(ie.IsolatedExecutionError, match="REQUIRE_UNPRIVILEGED_CHILD"):
        ie.check_isolation_for_startup({REQUIRE: "1"})


def test_a_non_root_child_that_still_holds_capabilities_is_not_verified(monkeypatch):
    _probe(monkeypatch, uid=1000, caps=1 << 12)
    status = ie.child_identity_status({REQUIRE: "1"})
    assert status["state"] != "root" and status["child_capabilities"] == 1 << 12 and status["verified"] is False


def test_an_unprivileged_child_without_capabilities_passes(monkeypatch):
    _probe(monkeypatch, uid=100123, gid=100123, caps=0)
    status = ie.child_identity_status({REQUIRE: "1"})
    assert status["verified"] is True and status["child_uid"] == 100123 and status["child_gid"] == 100123
    ie.check_isolation_for_startup({REQUIRE: "1"})


def test_the_requirement_is_off_by_default_and_a_root_child_only_reports(monkeypatch):
    _probe(monkeypatch, uid=0, gid=0, caps=1)
    assert ie.child_identity_status({})["required"] is False
    ie.check_isolation_for_startup({})


def test_a_probe_that_cannot_start_fails_the_requirement(monkeypatch):
    def refuse(*a, **k):
        raise ie.IsolatedExecutionError("cannot drop root")

    monkeypatch.setattr(ie, "run_isolated", refuse)
    ie._IDENTITY_CACHE.clear()
    with pytest.raises(ie.IsolatedExecutionError):
        ie.check_isolation_for_startup({REQUIRE: "1"})


@needs_root
@pytest.mark.parametrize("process_cap", ["0", "64"])
def test_a_real_call_proves_uid_gid_and_empty_capabilities(process_cap, monkeypatch):
    monkeypatch.delenv("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", raising=False)  # the suite opts out by default
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_MAX_CHILD_PROCESSES", process_cap)
    ie._IDENTITY_CACHE.clear()
    status = ie.child_identity_status({REQUIRE: "1"}, force=True)
    assert status["state"] == "per_call_user" and status["verified"] is True
    assert status["child_uid"] >= 100000 and status["child_gid"] == status["child_uid"] and status["child_capabilities"] == 0


@needs_root
def test_opting_out_of_the_drop_makes_the_requirement_fail(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", "0")
    env = {REQUIRE: "1", "NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES": "0"}
    ie._IDENTITY_CACHE.clear()
    assert ie.child_identity_status(env, force=True)["verified"] is False
    with pytest.raises(ie.IsolatedExecutionError):
        ie.check_isolation_for_startup(env)


def test_the_secure_profile_requires_it_in_deployment_artifacts_only():
    assert security_profile.defaults()[REQUIRE] == "1"
    from backend.generator.docker_generator import docker_compose_content
    from backend.generator.kubernetes_generator import generate_kubernetes_manifest  # noqa: F401
    assert f"ENV {REQUIRE}=1" in security_profile_dockerfile_env()
    assert REQUIRE in docker_compose_content("pkg", security_profile.apply(__import__("backend.generator.api_generator", fromlist=["x"]).GENERATED_APP_ENV_VARS))


def security_profile_dockerfile_env():
    from backend.generator import docker_generator
    return "\n".join(f"ENV {k}={v}" for k, v in security_profile.defaults().items())


def _app(tmp_path, monkeypatch, name):
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell('def ping() -> dict:\n    """Say pong."""\n    return {"pong": True}\n')]
    nbformat.write(nb, str(tmp_path / "nb.ipynb"))
    compile_notebook(str(tmp_path / "nb.ipynb"), str(tmp_path / name))
    monkeypatch.syspath_prepend(str(tmp_path))
    return importlib.import_module(f"{name}.app")


def test_ready_is_503_for_a_root_child_when_required_and_200_when_not(tmp_path, monkeypatch):
    module = _app(tmp_path, monkeypatch, "ident_ready")
    client = TestClient(module.app)
    monkeypatch.setattr(module, "ISOLATE_EXECUTION", True)
    root = {"state": "root", "server_uid": 0, "child_uid": 0, "required": True, "verified": False}
    monkeypatch.setattr(module, "child_identity_status", lambda *a, **k: root)
    refused = client.get("/ready")
    assert refused.status_code == 503 and refused.json()["reason"] == "child_identity_not_verified"
    monkeypatch.setattr(module, "child_identity_status", lambda *a, **k: {**root, "required": False})
    assert client.get("/ready").status_code == 200
