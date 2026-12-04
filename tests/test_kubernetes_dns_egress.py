"""DNS egress goes only to the cluster resolvers (default kube-dns pods), never to arbitrary destinations."""
import pytest
import yaml

from backend.generator.api_generator import GENERATED_APP_ENV_VARS
from backend.generator.kubernetes_generator import _k8s_dns_egress_rule, kubernetes_manifest_content

PORTS = [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}]


def _egress(monkeypatch, **env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    docs = [d for d in yaml.safe_load_all(kubernetes_manifest_content("app", GENERATED_APP_ENV_VARS)) if d]
    return next(d for d in docs if d["kind"] == "NetworkPolicy")["spec"]["egress"]


def test_default_dns_is_limited_to_the_cluster_dns_pods(monkeypatch):
    (rule,) = _egress(monkeypatch)
    assert rule["ports"] == PORTS
    assert rule["to"] == [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                           "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}]


def test_every_dns_rule_names_its_destination_so_external_resolvers_are_excluded(monkeypatch):
    for rule in _egress(monkeypatch, NOTEBOOK_API_K8S_EGRESS_CIDRS="203.0.113.0/24"):
        if rule.get("ports") == PORTS:
            assert rule["to"] and all("ipBlock" not in p or p["ipBlock"]["cidr"] != "0.0.0.0/0" for p in rule["to"])


def test_custom_ipv4_ipv6_and_pod_resolvers(monkeypatch):
    (rule,) = _egress(monkeypatch, NOTEBOOK_API_K8S_DNS_RESOLVERS="10.96.0.10, fd00::10/128, ns:name=dns+pod:app=nodelocal")
    assert rule["to"] == [{"ipBlock": {"cidr": "10.96.0.10/32"}}, {"ipBlock": {"cidr": "fd00::10/128"}},
                          {"namespaceSelector": {"matchLabels": {"name": "dns"}}, "podSelector": {"matchLabels": {"app": "nodelocal"}}}]


def test_any_restores_the_unrestricted_rule_explicitly(monkeypatch):
    assert _egress(monkeypatch, NOTEBOOK_API_K8S_DNS_RESOLVERS="any") == [{"ports": PORTS}]


def test_dns_stays_alongside_allowed_cidrs_and_default_deny_holds(monkeypatch):
    rules = _egress(monkeypatch, NOTEBOOK_API_K8S_EGRESS_CIDRS="203.0.113.0/24", NOTEBOOK_API_K8S_DNS_RESOLVERS="10.0.0.2")
    assert rules[0] == {"to": [{"ipBlock": {"cidr": "10.0.0.2/32"}}], "ports": PORTS}
    assert rules[1]["to"] == [{"ipBlock": {"cidr": "203.0.113.0/24"}}]


@pytest.mark.parametrize("bad", ["not-an-ip", "10.0.0.1/99", "any,10.0.0.1", "team=x", "10.0.0.1,"[:0] or "pod:"])
def test_malformed_resolvers_are_refused(bad):
    with pytest.raises(ValueError, match="NOTEBOOK_API_K8S_DNS_RESOLVERS"):
        _k8s_dns_egress_rule({"NOTEBOOK_API_K8S_DNS_RESOLVERS": bad})
