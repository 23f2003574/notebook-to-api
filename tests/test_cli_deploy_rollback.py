"""`deploy-rollback`: dry run, explicit confirmation, target listing; the server's allowlist stays the only authority."""
import json

from tests import test_cli as _cli

_json_response, _run_cli = _cli._json_response, _cli._run_cli
fake_dashboard = _cli.fake_dashboard  # the same in-process dashboard stand-in the other CLI tests use

DIGEST = "sha256:" + "a" * 64


def _rollback(tmp_path, dashboard_url, *argv):
    workdir = tmp_path / "w"
    workdir.mkdir(exist_ok=True)
    return _run_cli(["deploy-rollback", "--dashboard-url", dashboard_url, *argv], cwd=workdir)


def test_lists_the_servers_rollback_targets(tmp_path, fake_dashboard):
    url, handler = fake_dashboard
    handler.responses = [_json_response(200, {"targets": [{"context": "prod-eu", "namespace": "prod", "deployment": "app"},
                                                          {"context": None, "namespace": "prod", "deployment": "api"}], "policy_error": None})]
    proc = _rollback(tmp_path, url, "--targets")
    assert proc.returncode == 0, proc.stderr
    assert "prod-eu/prod/app" in proc.stdout and "-/prod/api" in proc.stdout
    assert handler.requests == ["/api/deploy/rollback/targets"]


def test_an_empty_allowlist_is_explained(tmp_path, fake_dashboard):
    url, handler = fake_dashboard
    handler.responses = [_json_response(200, {"targets": [], "policy_error": None})]
    proc = _rollback(tmp_path, url, "--targets")
    assert proc.returncode == 0 and "No cluster is on" in proc.stdout


def test_a_real_rollback_needs_confirm_and_sends_nothing_without_it(tmp_path, fake_dashboard):
    url, handler = fake_dashboard
    proc = _rollback(tmp_path, url, "--digest", DIGEST)
    assert proc.returncode == 1 and "--confirm" in proc.stderr
    assert handler.requests == []


def test_dry_run_needs_a_cluster_and_excludes_confirm(tmp_path, fake_dashboard):
    url, handler = fake_dashboard
    assert "--namespace" in _rollback(tmp_path, url, "--digest", DIGEST, "--dry-run").stderr
    assert "mutually exclusive" in _rollback(tmp_path, url, "--digest", DIGEST, "--dry-run", "--confirm", "--namespace", "prod").stderr
    assert handler.requests == []


def test_dry_run_posts_a_cluster_dry_run_and_reports_that_nothing_changed(tmp_path, fake_dashboard):
    url, handler = fake_dashboard
    handler.responses = [_json_response(200, {"status": "dry_run", "image_digest": DIGEST, "intended_image": f"r/app@{DIGEST}",
                                              "cluster": {"applied": False, "dry_run": True, "namespace": "prod", "deployment": "app"}})]
    proc = _rollback(tmp_path, url, "--digest", DIGEST, "--dry-run", "--namespace", "prod", "--deployment", "app", "--context", "prod-eu")
    assert proc.returncode == 0, proc.stderr
    assert "Dry run: would set app in prod" in proc.stdout and "Nothing was changed" in proc.stdout
    body = json.loads(handler.bodies[0])
    assert body == {"image_digest": DIGEST, "confirm": True,
                    "cluster": {"namespace": "prod", "dry_run": True, "deployment": "app", "context": "prod-eu"}}


def test_confirmed_rollback_is_sent_and_reported(tmp_path, fake_dashboard):
    url, handler = fake_dashboard
    handler.responses = [_json_response(200, {"status": "success", "image_digest": DIGEST, "kubernetes_manifest_image": f"r/app@{DIGEST}",
                                              "rolled_back_from": "r/app:2", "cluster": {"applied": True, "namespace": "prod", "deployment": "app"}})]
    proc = _rollback(tmp_path, url, "--digest", DIGEST, "--confirm", "--namespace", "prod")
    assert proc.returncode == 0, proc.stderr
    assert f"Rolled back to r/app@{DIGEST} (previous: r/app:2)" in proc.stdout and "rollout completed" in proc.stdout
    body = json.loads(handler.bodies[0])
    assert body["confirm"] is True and body["cluster"] == {"namespace": "prod", "dry_run": False}


def test_a_target_the_server_refuses_is_reported_with_its_reason(tmp_path, fake_dashboard):
    url, handler = fake_dashboard
    handler.responses = [_json_response(403, {"detail": "That context, namespace and deployment are not on this server's cluster rollback allowlist; nothing was changed."})]
    proc = _rollback(tmp_path, url, "--digest", DIGEST, "--confirm", "--namespace", "kube-system")
    assert proc.returncode == 1 and "(403)" in proc.stderr and "allowlist" in proc.stderr


def test_authentication_and_server_failures_exit_non_zero_with_the_detail(tmp_path, fake_dashboard):
    url, handler = fake_dashboard
    handler.responses = [_json_response(401, {"detail": "Invalid or missing API key"}), _json_response(502, {"detail": "kubectl could not update deployment/app"})]
    unauthorised = _rollback(tmp_path, url, "--digest", DIGEST, "--confirm")
    failed = _rollback(tmp_path, url, "--digest", DIGEST, "--confirm", "--namespace", "prod")
    assert unauthorised.returncode == 1 and "(401)" in unauthorised.stderr
    assert failed.returncode == 1 and "(502)" in failed.stderr and "kubectl could not update" in failed.stderr


def test_json_output_is_the_dashboards_response(tmp_path, fake_dashboard):
    url, handler = fake_dashboard
    handler.responses = [_json_response(200, {"status": "success", "image_digest": DIGEST})]
    proc = _rollback(tmp_path, url, "--digest", DIGEST, "--confirm", "--json")
    assert json.loads(proc.stdout)["status"] == "success"


def test_the_command_is_registered(tmp_path):
    proc = _run_cli(["deploy-rollback", "--help"], cwd=tmp_path)
    assert proc.returncode == 0 and "--confirm" in proc.stdout and "--dry-run" in proc.stdout
