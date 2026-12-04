"""The Kubernetes manifest denies egress by default, never uses :latest, and a deploy records and pins the image digest."""
import json

from backend.generator import security_profile
from backend.generator.api_generator import GENERATED_APP_ENV_VARS
from backend.generator.kubernetes_generator import kubernetes_manifest_content

DNS_TO_KUBE_DNS = [{"to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                            "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}],
                    "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}]}]



def _manifest(monkeypatch=None, **kw):
    return kubernetes_manifest_content("app", GENERATED_APP_ENV_VARS, **kw)


def test_a_network_policy_denies_egress_except_dns_by_default():
    text = _manifest()
    assert "kind: NetworkPolicy" in text and '["Ingress", "Egress"]' in text
    egress = json.loads(text.split("  egress: ", 1)[1].splitlines()[0])
    assert egress == DNS_TO_KUBE_DNS


def test_a_declared_network_need_keeps_egress_open_and_the_policy_can_be_switched_off(monkeypatch):
    with security_profile.declaring_network_access(True):
        assert "egress:" not in _manifest()
    monkeypatch.setenv("NOTEBOOK_API_K8S_NETWORK_POLICY", "false")
    assert "kind: NetworkPolicy" not in _manifest()


def test_the_default_image_is_never_latest_and_a_digest_reference_is_kept_verbatim():
    assert ":latest" not in _manifest() and "image: app:unreleased" in _manifest()
    pinned = "registry.example.com/app@sha256:" + "a" * 64
    assert f"image: {pinned}" in _manifest(image=pinned)


def test_the_process_limit_reaches_the_container():
    assert 'name: NOTEBOOK_API_ISOLATE_MAX_CHILD_PROCESSES\n              value: "256"' in _manifest()


def test_a_push_records_the_image_id_and_digest_and_pins_the_manifest(tmp_path, monkeypatch):
    from backend.routes import upload

    digest = "sha256:" + "b" * 64

    def fake(args, cwd):
        class R:
            returncode = 0
            stderr = ""
            stdout = ""
        r = R()
        if args[:3] == ["docker", "image", "inspect"]:
            r.stdout = "sha256:" + "c" * 64 if "{{.Id}}" in args else f"registry.example.com/app@{digest}"
        return r

    assert upload._docker_inspect.__name__ == "_docker_inspect"
    monkeypatch.setattr(upload, "_run_docker_command", fake)
    assert upload._docker_inspect("t", "{{.Id}}", tmp_path) == "sha256:" + "c" * 64
    assert upload._docker_inspect("t", "{{index .RepoDigests 0}}", tmp_path).endswith(digest)
    monkeypatch.setattr(upload, "_run_docker_command", lambda a, c: type("R", (), {"returncode": 1, "stdout": "x", "stderr": ""})())
    assert upload._docker_inspect("t", "{{.Id}}", tmp_path) is None
