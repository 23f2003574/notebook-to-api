"""A dashboard key change and its audit record succeed or fail together."""
import pytest
from fastapi.testclient import TestClient

from backend import dashboard, dashboard_keys
from backend.observability import deployment_governance_api as gov
from backend.observability.deployment_governance_audit import reset_audit_service
from tests.test_dashboard_key_management import ADMIN, H, create, env  # noqa: F401 - the fixture


@pytest.fixture
def client(env):  # noqa: F811
    reset_audit_service()
    yield TestClient(dashboard.app)
    reset_audit_service()


REAL = gov._build_audit_service


def _restore_audit(monkeypatch):
    monkeypatch.setattr(gov, "_build_audit_service", REAL)


def _break_audit(monkeypatch):
    def fail(*a, **k):
        raise OSError("audit database is unavailable")
    monkeypatch.setattr(gov, "_build_audit_service", fail)


def _records(client):
    return client.get("/governance/audit?limit=100", headers=H(ADMIN)).json()


def test_success_writes_the_key_and_its_record_and_the_chain_verifies(client):
    assert create(client, name="ci", scope="read").status_code == 201
    assert client.post("/api/keys/ci/rotate", headers=H(ADMIN)).status_code == 200
    assert client.delete("/api/keys/ci", headers=H(ADMIN)).status_code == 200
    actions = [r["action"] for r in _records(client) if r["resource"] == "dashboard-key:ci"]
    assert {"dashboard.key_created", "dashboard.key_rotated", "dashboard.key_revoked"} <= set(actions)
    assert gov._build_audit_service().verify_chain().valid is True


def test_create_is_rolled_back_when_the_audit_record_cannot_be_written(client, monkeypatch):
    _break_audit(monkeypatch)
    response = create(client, name="ci")
    assert response.status_code == 503 and "audit" in response.json()["detail"]
    assert [k["name"] for k in dashboard_keys.list_keys()] == []
    assert "key" not in response.text


def test_rotate_and_revoke_are_rolled_back_too(client, monkeypatch):
    secret = create(client, name="ci", scope="admin").json()["key"]
    _break_audit(monkeypatch)
    assert client.post("/api/keys/ci/rotate", headers=H(ADMIN)).status_code == 503
    assert client.delete("/api/keys/ci", headers=H(ADMIN)).status_code == 503
    _restore_audit(monkeypatch)
    assert dashboard_keys.list_keys()[0]["revoked_at"] is None and dashboard_keys.list_keys()[0]["rotated_at"] is None
    assert client.get("/api/keys", headers=H(secret)).status_code == 200  # the original secret still works


def test_conflicts_and_missing_keys_keep_their_own_status_codes(client):
    assert create(client, name="ci").status_code == 201
    assert create(client, name="ci").status_code == 409
    assert client.post("/api/keys/nope/rotate", headers=H(ADMIN)).status_code == 404
    assert client.delete("/api/keys/nope", headers=H(ADMIN)).status_code == 404
    assert [r["action"] for r in _records(client)].count("dashboard.key_created") == 1


def test_a_failed_audit_write_leaves_the_chain_intact(client, monkeypatch):
    create(client, name="a")
    _break_audit(monkeypatch)
    create(client, name="b")
    _restore_audit(monkeypatch)
    create(client, name="c")
    assert {k["name"] for k in dashboard_keys.list_keys()} == {"a", "c"}
    assert gov._build_audit_service().verify_chain().valid is True


class _FailingCommit:
    """A connection whose COMMIT fails after the audit record was written."""

    def __init__(self, conn):
        self._conn = conn

    def commit(self):
        raise RuntimeError("disk full at commit")

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _failed_commit(action="dashboard.key_rotated", break_abort=False, monkeypatch=None):
    conn = dashboard_keys._connect(create=True)
    if break_abort:
        real = dashboard_keys._record_audit

        def selective(act, *a, **k):
            if act.endswith(".aborted"):
                raise OSError("audit database is unavailable")
            return real(act, *a, **k)
        monkeypatch.setattr(dashboard_keys, "_record_audit", selective)
    with pytest.raises(dashboard_keys.HTTPException) as caught:
        with dashboard_keys._audited_change(_FailingCommit(conn), action, "ghost", "tester"):
            pass
    assert caught.value.status_code == 503


def test_applied_changes_are_never_reported_unconfirmed(client):
    create(client, name="ok")
    client.post("/api/keys/ok/rotate", headers=H(ADMIN))
    assert client.get("/api/keys/unconfirmed", headers=H(ADMIN)).json() == {"changes": []}


def test_a_rolled_back_commit_with_its_abort_record_is_listed_as_aborted(client):
    _failed_commit()
    changes = client.get("/api/keys/unconfirmed", headers=H(ADMIN)).json()["changes"]
    assert [(c["key"], c["action"], c["state"]) for c in changes] == [("ghost", "dashboard.key_rotated", "aborted")]


def test_a_lost_abort_record_still_surfaces_as_unconfirmed(client, monkeypatch):
    _failed_commit(break_abort=True, monkeypatch=monkeypatch)
    changes = client.get("/api/keys/unconfirmed", headers=H(ADMIN)).json()["changes"]
    assert [c["state"] for c in changes] == ["unconfirmed"] and len(changes[0]["mutation_id"]) == 32
    assert not {"digest", "secret"} & set(changes[0])  # no key material


def test_the_listing_is_admin_only(client):
    create(client, name="reader", scope="read")
    secret = client.post("/api/keys/reader/rotate", headers=H(ADMIN)).json()
    key = next(v for v in secret.values() if isinstance(v, str) and len(v) > 20)
    assert client.get("/api/keys/unconfirmed", headers=H(key)).status_code == 403
    assert client.get("/api/keys/unconfirmed").status_code == 401
