"""NOTEBOOK_API_K8S_INGRESS_FROM narrows the NetworkPolicy's ingress to labelled client peers."""
import json

import pytest
import yaml

from backend.generator.api_generator import GENERATED_APP_ENV_VARS
from backend.generator.kubernetes_generator import _k8s_ingress_peers, kubernetes_manifest_content


def _policy(monkeypatch, value=None, **env):
    if value is not None:
        monkeypatch.setenv("NOTEBOOK_API_K8S_INGRESS_FROM", value)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    text = kubernetes_manifest_content("app", GENERATED_APP_ENV_VARS)
    docs = [d for d in yaml.safe_load_all(text) if d]
    return next(d for d in docs if d["kind"] == "NetworkPolicy"), docs, text


def test_default_admits_only_pods_of_the_same_namespace_on_the_app_port(monkeypatch):
    monkeypatch.delenv("NOTEBOOK_API_K8S_INGRESS_FROM", raising=False)
    policy, docs, text = _policy(monkeypatch)
    assert policy["spec"]["ingress"] == [{"from": [{"podSelector": {}}], "ports": [{"protocol": "TCP", "port": 8000}]}]
    assert "namespaceSelector" not in policy["spec"]["ingress"][0]["from"][0] and "ipBlock" not in text
    assert "only from pods in this namespace" in text  # the migration path is stated where the policy is read


def test_the_default_is_a_fresh_copy_and_does_not_apply_when_the_policy_is_switched_off(monkeypatch):
    monkeypatch.delenv("NOTEBOOK_API_K8S_INGRESS_FROM", raising=False)
    first = _k8s_ingress_peers()
    first[0]["podSelector"]["matchLabels"] = {"x": "y"}
    assert _k8s_ingress_peers() == [{"podSelector": {}}]
    assert _k8s_ingress_peers({"NOTEBOOK_API_K8S_NETWORK_POLICY": "false"}) is None
    monkeypatch.setenv("NOTEBOOK_API_K8S_NETWORK_POLICY", "false")
    text = kubernetes_manifest_content("app", GENERATED_APP_ENV_VARS)
    assert "kind: NetworkPolicy" not in text


def test_a_namespace_peer_replaces_the_default_instead_of_adding_to_it(monkeypatch):
    policy, _, _ = _policy(monkeypatch, "ns:kubernetes.io/metadata.name=ingress-nginx")
    assert policy["spec"]["ingress"][0]["from"] == [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "ingress-nginx"}}}]


def test_any_is_the_explicit_opt_in_to_every_source(monkeypatch):
    policy, _, _ = _policy(monkeypatch, "any")
    assert policy["spec"]["ingress"] == [{"ports": [{"protocol": "TCP", "port": 8000}]}]


def test_trusted_namespace_and_pod_labels_become_peers(monkeypatch):
    policy, docs, _ = _policy(monkeypatch, "ns:team=web&env=prod+pod:app=gateway, pod:role=ci")
    rule = policy["spec"]["ingress"][0]
    assert rule["from"] == [
        {"namespaceSelector": {"matchLabels": {"team": "web", "env": "prod"}}, "podSelector": {"matchLabels": {"app": "gateway"}}},
        {"podSelector": {"matchLabels": {"role": "ci"}}},
    ]
    assert rule["ports"] == [{"protocol": "TCP", "port": 8000}]
    assert policy["spec"]["policyTypes"] == ["Ingress", "Egress"]  # egress default deny is untouched
    # the policy still selects the pods the Deployment creates and the Service routes to
    deployment = next(d for d in docs if d["kind"] == "Deployment")
    assert policy["spec"]["podSelector"]["matchLabels"] == deployment["spec"]["selector"]["matchLabels"]


def test_custom_label_keys_with_prefixes_are_preserved(monkeypatch):
    policy, _, _ = _policy(monkeypatch, "ns:kubernetes.io/metadata.name=frontend")
    assert policy["spec"]["ingress"][0]["from"][0]["namespaceSelector"]["matchLabels"] == {"kubernetes.io/metadata.name": "frontend"}


@pytest.mark.parametrize("bad", ["team=web", "ns:", "ns:team", "foo:a=b", "ns:a=b+ns:c=d", "any,pod:a=b", "ns:-bad=x", "ns:a=b c"])
def test_malformed_entries_are_refused(bad):
    with pytest.raises(ValueError, match="NOTEBOOK_API_K8S_INGRESS_FROM"):
        _k8s_ingress_peers({"NOTEBOOK_API_K8S_INGRESS_FROM": bad})


def test_refused_when_the_policy_is_switched_off(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_K8S_INGRESS_FROM", "pod:a=b")
    monkeypatch.setenv("NOTEBOOK_API_K8S_NETWORK_POLICY", "false")
    with pytest.raises(ValueError, match="no effect"):
        kubernetes_manifest_content("app", GENERATED_APP_ENV_VARS)


def test_manifest_stays_valid_yaml_with_all_documents(monkeypatch):
    _, docs, text = _policy(monkeypatch, "pod:app=gw")
    assert [d["kind"] for d in docs] == ["Deployment", "Service", "NetworkPolicy"]
    assert json.loads(text.split("    - from: ", 1)[1].splitlines()[0])[0]["podSelector"]["matchLabels"] == {"app": "gw"}
