"""A rollback can also be applied to a Kubernetes Deployment; only a verified, exact digest is applied and a failed
cluster operation never reports success or changes local state. A fake `kubectl` stands in for a cluster."""
import json
import os
import stat

import pytest
from fastapi import HTTPException

from backend import compiler
from backend.dashboard import required_scope
from backend.routes import upload

OLD = "sha256:" + "a" * 64
REF_OLD = f"registry.example.com/app@{OLD}"
CLUSTER = {"namespace": "prod", "deployment": "app"}


@pytest.fixture
def world(tmp_path, monkeypatch):
    (tmp_path / "kubernetes.yaml").write_text("image: current\n")
    history = [{"image_digest": OLD, "image_reference": REF_OLD, "tag": "app:1"}, {"image_digest": None, "image_reference": "app:2", "tag": "app:2"}]
    written, calls = [], []
    state = {"fail": None, "containers": "app"}
    monkeypatch.setenv("NOTEBOOK_API_K8S_ROLLBACK_TARGETS", "prod-eu/prod/app,-/prod/app")
    monkeypatch.setattr(upload, "GENERATED_DIR", str(tmp_path))
    monkeypatch.setattr(upload, "_read_deploy_history", lambda include_archive=False: list(history))
    monkeypatch.setattr(upload, "_append_deploy_history_entry", lambda e: (history.append(e), written.append(e)))
    monkeypatch.setattr(upload, "_dashboard_package_name", lambda d: "app")
    monkeypatch.setattr(compiler, "read_notebook_env_vars", lambda p: [])
    monkeypatch.setattr(compiler, "refresh_generated_files_sha256", lambda p: None)
    monkeypatch.setattr(upload, "_run_docker_command", lambda a, c: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})())

    def kubectl(args, cwd, timeout=None):
        calls.append(list(args))
        verb = next(a for a in args if a in ("get", "set", "rollout"))
        bad = state["fail"] == verb
        out = state["containers"] if verb == "get" else "deployment.apps/app"
        return type("R", (), {"returncode": 1 if bad else 0, "stdout": out, "stderr": f"{verb} failed" if bad else ""})()

    monkeypatch.setattr(upload, "_run_kubectl", kubectl)
    return tmp_path, written, calls, state


def test_the_exact_historical_digest_is_applied_to_the_named_workload(world):
    path, written, calls, _ = world
    out = upload._rollback_deployment({"image_digest": OLD, "confirm": True, "cluster": {**CLUSTER, "context": "prod-eu"}})
    assert out["status"] == "success" and out["cluster"] == {"applied": True, "dry_run": False, "namespace": "prod", "deployment": "app", "container": "app", "image": REF_OLD}
    setter = next(c for c in calls if "set" in c)
    assert setter[-2:] == ["deployment/app", f"app={REF_OLD}"] and setter[:4] == ["--context", "prod-eu", "--namespace", "prod"]
    assert any("rollout" in c and "status" in c for c in calls)
    assert f"image: {REF_OLD}" in (path / "kubernetes.yaml").read_text()
    assert written[0]["applied_to_cluster"] == {"namespace": "prod", "deployment": "app", "container": "app"}


def test_dry_run_reports_the_intended_state_and_changes_nothing(world):
    path, written, calls, _ = world
    out = upload._rollback_deployment({"image_digest": OLD, "confirm": True, "cluster": {**CLUSTER, "dry_run": True}})
    assert out["status"] == "dry_run" and out["intended_image"] == REF_OLD and out["cluster"]["applied"] is False
    assert any("--dry-run=server" in c for c in calls) and not any("rollout" in c for c in calls)
    assert (path / "kubernetes.yaml").read_text() == "image: current\n" and written == []


@pytest.mark.parametrize("verb,status", [("get", 404), ("set", 502), ("rollout", 502)])
def test_a_failed_cluster_operation_is_not_reported_as_success(world, verb, status):
    path, written, _, state = world
    state["fail"] = verb
    with pytest.raises(HTTPException) as err:
        upload._rollback_deployment({"image_digest": OLD, "confirm": True, "cluster": CLUSTER})
    assert err.value.status_code == status
    assert (path / "kubernetes.yaml").read_text() == "image: current\n" and written == []


def test_a_missing_container_is_rejected_before_anything_is_changed(world):
    _, written, calls, state = world
    state["containers"] = "sidecar"
    with pytest.raises(HTTPException, match="no container named app"):
        upload._rollback_deployment({"image_digest": OLD, "confirm": True, "cluster": CLUSTER})
    assert not any("set" in c for c in calls) and written == []


@pytest.mark.parametrize("cluster", [{}, {"namespace": "Prod"}, {"namespace": "prod; rm"}, {"namespace": "prod", "deployment": "a b"},
                                     {"namespace": "prod", "context": "--kubeconfig=/x"}, {"namespace": "prod", "dry_run": "yes"},
                                     {"namespace": "prod", "extra": 1}, "prod"])
def test_invalid_targets_are_refused_without_running_kubectl(world, cluster):
    _, written, calls, _ = world
    with pytest.raises(HTTPException) as err:
        upload._rollback_deployment({"image_digest": OLD, "confirm": True, "cluster": cluster})
    assert err.value.status_code == 422 and calls == [] and written == []


def test_unknown_history_and_missing_confirmation_never_reach_the_cluster(world):
    _, _, calls, _ = world
    for body, status in (({"image_digest": "sha256:" + "c" * 64, "confirm": True, "cluster": CLUSTER}, 404), ({"image_digest": OLD, "cluster": CLUSTER}, 400)):
        with pytest.raises(HTTPException) as err:
            upload._rollback_deployment(body)
        assert err.value.status_code == status
    assert calls == []


def test_the_route_is_admin_only_and_the_outcome_is_audited(world, monkeypatch):
    assert required_scope("POST", "/api/deploy/rollback") == "admin"
    recorded = []
    monkeypatch.setattr(upload, "_record_governance", lambda action, data, outcome, **kw: recorded.append((action, outcome, data)) or type("A", (), {"sequence": 1, "record_hash": "h"})())
    request = type("Rq", (), {"headers": {}, "state": type("S", (), {"dashboard_actor": "ops"})()})()
    monkeypatch.setattr(upload, "_idempotency_key", lambda r: None)
    out = upload.rollback_deployment(request, {"image_digest": OLD, "confirm": True, "cluster": CLUSTER})
    assert out["cluster"]["applied"] is True and recorded[0][:2] == ("notebook.deploy.rollback", "success")


def test_a_real_kubectl_executable_is_driven_end_to_end(tmp_path, monkeypatch):
    log = tmp_path / "log.json"
    script = tmp_path / "bin" / "kubectl"
    script.parent.mkdir()
    script.write_text(f"#!/bin/sh\necho \"$@\" >> {log}\ncase \"$*\" in *jsonpath*) echo app;; esac\nexit 0\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{script.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("NOTEBOOK_API_K8S_ROLLBACK_TARGETS", "-/prod/app")
    target = upload._cluster_target(CLUSTER, "app")
    result = upload._apply_rollback_to_cluster(target, REF_OLD, tmp_path)
    assert result["applied"] is True
    lines = log.read_text().splitlines()
    assert any(line.endswith(f"set image deployment/app app={REF_OLD}") for line in lines) and json.dumps(lines)


def test_a_missing_kubectl_is_a_clear_503(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(HTTPException) as err:
        upload._run_kubectl(["version"], tmp_path)
    assert err.value.status_code == 503


def test_a_failed_rollout_restores_the_previous_image_and_says_so(world):
    path, written, calls, state = world
    state["fail"] = "rollout"
    with pytest.raises(HTTPException) as err:
        upload._rollback_deployment({"image_digest": OLD, "confirm": True, "cluster": CLUSTER})
    assert err.value.status_code == 502
    sets = [c for c in calls if "set" in c]
    assert sets[0][-1] == f"app={REF_OLD}" and sets[1][-1] == "app=app"  # applied, then put back to what it ran before
    assert "rollout did not complete" in err.value.detail and "rollout failed" in err.value.detail
    # the fake cluster fails every rollout, so the restore is applied but cannot be confirmed: reported as such
    assert err.value.headers == {"X-Rollback-Restored": "false"} and "needs attention" in err.value.detail
    assert (path / "kubernetes.yaml").read_text() == "image: current\n" and written == []


def test_the_restore_outcome_is_reported_without_hiding_the_original_failure(world, monkeypatch):
    _, _, calls, state = world
    inner = upload._run_kubectl
    seen = {"sets": 0, "rollouts": 0}

    def flaky(args, cwd, timeout=None):
        verb = next(a for a in args if a in ("get", "set", "rollout"))
        if verb == "get" and "jsonpath={.spec.template.spec.containers[?" in " ".join(args):
            return type("R", (), {"returncode": 0, "stdout": "registry.example.com/app:old", "stderr": ""})()
        if verb == "rollout":
            seen["rollouts"] += 1
            return type("R", (), {"returncode": 1 if seen["rollouts"] == 1 else 0, "stdout": "", "stderr": "deadline exceeded"})()
        if verb == "set":
            seen["sets"] += 1
            if seen["sets"] == 2 and state.get("restore_fails"):
                return type("R", (), {"returncode": 1, "stdout": "", "stderr": "forbidden"})()
        return inner(args, cwd, timeout)

    monkeypatch.setattr(upload, "_run_kubectl", flaky)
    with pytest.raises(HTTPException) as ok:
        upload._rollback_deployment({"image_digest": OLD, "confirm": True, "cluster": CLUSTER})
    assert "deadline exceeded" in ok.value.detail and "registry.example.com/app:old was restored and its rollout completed" in ok.value.detail
    assert ok.value.headers == {"X-Rollback-Restored": "true"}

    seen.update(sets=0, rollouts=0)
    state["restore_fails"] = True
    with pytest.raises(HTTPException) as bad:
        upload._rollback_deployment({"image_digest": OLD, "confirm": True, "cluster": CLUSTER})
    assert bad.value.detail.index("deadline exceeded") < bad.value.detail.index("FAILED (forbidden)")
    assert "may still be running" in bad.value.detail and bad.value.headers == {"X-Rollback-Restored": "false"}


def test_an_unreadable_current_image_refuses_before_anything_is_changed(world, monkeypatch):
    _, written, calls, _ = world
    inner = upload._run_kubectl

    def unreadable(args, cwd, timeout=None):
        if "jsonpath={.spec.template.spec.containers[?" in " ".join(args):
            return type("R", (), {"returncode": 1, "stdout": "", "stderr": "forbidden"})()
        return inner(args, cwd, timeout)

    monkeypatch.setattr(upload, "_run_kubectl", unreadable)
    with pytest.raises(HTTPException, match="could not be read"):
        upload._rollback_deployment({"image_digest": OLD, "confirm": True, "cluster": CLUSTER})
    assert not any("set" in c for c in calls) and written == []
