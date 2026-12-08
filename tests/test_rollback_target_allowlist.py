"""A cluster rollback may touch only the (context, namespace, deployment) triples the server lists in
NOTEBOOK_API_K8S_ROLLBACK_TARGETS; an admin key and well-formed names are not enough."""
import pytest
from fastapi import HTTPException

from backend.routes import upload

OLD = "sha256:" + "a" * 64
REF = f"registry.example.com/app@{OLD}"
SETTING = "NOTEBOOK_API_K8S_ROLLBACK_TARGETS"


@pytest.fixture
def world(tmp_path, monkeypatch):
    (tmp_path / "kubernetes.yaml").write_text("image: current\n")
    calls = []
    monkeypatch.setattr(upload, "GENERATED_DIR", str(tmp_path))
    monkeypatch.setattr(upload, "_read_deploy_history", lambda include_archive=False: [{"image_digest": OLD, "image_reference": REF, "tag": "a"}])
    monkeypatch.setattr(upload, "_append_deploy_history_entry", lambda e: None)
    monkeypatch.setattr(upload, "_dashboard_package_name", lambda d: "app")
    monkeypatch.setattr(upload, "_run_docker_command", lambda a, c: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})())
    monkeypatch.setattr(upload, "_run_kubectl", lambda args, cwd, timeout=None: (calls.append(list(args)), type("R", (), {"returncode": 0, "stdout": "app", "stderr": ""})())[1])
    monkeypatch.delenv(SETTING, raising=False)
    return calls


def _roll(cluster):
    return upload._rollback_deployment({"image_digest": OLD, "confirm": True, "cluster": cluster})


def test_without_an_allowlist_every_cluster_rollback_is_refused_before_kubectl(world):
    for cluster in ({"namespace": "prod", "deployment": "app"}, {"namespace": "prod", "deployment": "app", "dry_run": True}):
        with pytest.raises(HTTPException) as err:
            _roll(cluster)
        assert err.value.status_code == 403 and "disabled" in err.value.detail
    assert world == []


def test_an_allowed_target_succeeds_and_the_context_is_part_of_the_tuple(world, monkeypatch):
    monkeypatch.setenv(SETTING, "prod-eu/prod/app, -/staging/app")
    assert _roll({"namespace": "prod", "deployment": "app", "context": "prod-eu"})["cluster"]["applied"] is True
    assert _roll({"namespace": "staging", "deployment": "app"})["cluster"]["applied"] is True


@pytest.mark.parametrize("cluster", [
    {"namespace": "prod", "deployment": "app", "context": "prod-us"},      # unlisted context
    {"namespace": "prod", "deployment": "app"},                            # current context is not prod-eu
    {"namespace": "kube-system", "deployment": "app", "context": "prod-eu"},   # unlisted namespace
    {"namespace": "prod", "deployment": "other", "context": "prod-eu"},    # unlisted deployment
])
def test_any_unlisted_part_of_the_tuple_is_refused_for_real_and_dry_runs(world, monkeypatch, cluster):
    monkeypatch.setenv(SETTING, "prod-eu/prod/app")
    for dry in (False, True):
        with pytest.raises(HTTPException) as err:
            _roll({**cluster, "dry_run": dry})
        assert err.value.status_code == 403 and "allowlist" in err.value.detail
    assert world == []


@pytest.mark.parametrize("value", ["prod/app", "a/b/c/D", "prod-eu/Prod/app", "*/prod/app", "prod-eu/prod/*", "ok/ns/app,broken", "/prod/app", "prod-eu/prod/"])
def test_a_malformed_allowlist_fails_closed_even_for_its_valid_entries(world, monkeypatch, value):
    monkeypatch.setenv(SETTING, value)
    with pytest.raises(HTTPException) as err:
        _roll({"namespace": "prod", "deployment": "app", "context": "prod-eu"})
    assert err.value.status_code == 403 and "must look like" in err.value.detail
    assert world == []


def test_a_context_with_slashes_such_as_an_eks_arn_can_be_listed(world, monkeypatch):
    arn = "arn:aws:eks:eu-west-1:123456789012:cluster/prod"
    monkeypatch.setenv(SETTING, f"{arn}/prod/app")
    assert _roll({"namespace": "prod", "deployment": "app", "context": arn})["cluster"]["applied"] is True


def test_the_local_manifest_rollback_does_not_need_the_allowlist(world):
    out = upload._rollback_deployment({"image_digest": OLD, "confirm": True})
    assert out["status"] == "success" and "cluster" not in out and world == []


def test_the_allowlist_is_read_from_the_server_environment_never_from_the_request(world, monkeypatch):
    monkeypatch.setenv(SETTING, "prod-eu/prod/app")
    with pytest.raises(HTTPException) as err:
        _roll({"namespace": "prod", "deployment": "app", "context": "prod-eu", "allowed_targets": ["prod-us/x/y"], "allow": True})
    assert err.value.status_code == 422 and "Unknown" in err.value.detail  # extra fields are rejected outright


def test_a_refused_target_is_recorded_in_the_governance_audit_as_a_failure(world, monkeypatch):
    recorded = []
    monkeypatch.setattr(upload, "_record_governance", lambda action, data, outcome, **kw: recorded.append((action, outcome, kw.get("error"))) or type("A", (), {"sequence": 7})())
    monkeypatch.setattr(upload, "_idempotency_key", lambda r: None)
    request = type("Rq", (), {"headers": {}, "state": type("S", (), {"dashboard_actor": "ops"})()})()
    with pytest.raises(HTTPException) as err:
        upload.rollback_deployment(request, {"image_digest": OLD, "confirm": True, "cluster": {"namespace": "prod", "deployment": "app"}})
    assert err.value.status_code == 403 and err.value.headers["X-Governance-Audit-Sequence"] == "7"
    assert recorded[0][:2] == ("notebook.deploy.rollback", "failure") and "disabled" in str(recorded[0][2])


def test_targets_endpoint_lists_the_allowlist_and_reports_a_bad_setting(monkeypatch):
    from backend.routes import upload

    monkeypatch.setenv(upload.ROLLBACK_TARGETS_SETTING, "-/prod/app,ctx-a/staging/api")
    targets = upload.rollback_targets_endpoint()["targets"]
    assert {"context": None, "namespace": "prod", "deployment": "app"} in targets
    assert {"context": "ctx-a", "namespace": "staging", "deployment": "api"} in targets
    monkeypatch.setenv(upload.ROLLBACK_TARGETS_SETTING, "not-a-target")
    result = upload.rollback_targets_endpoint()
    assert result["targets"] == [] and "must look like" in result["policy_error"]
    monkeypatch.delenv(upload.ROLLBACK_TARGETS_SETTING)
    assert upload.rollback_targets_endpoint() == {"targets": [], "policy_error": None}
