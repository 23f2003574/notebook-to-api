"""A dashboard key change and its audit record succeed or fail together."""
import sys
import pytest
from fastapi.testclient import TestClient

from backend import dashboard, dashboard_keys
from backend.observability import deployment_governance_api as gov
from backend.observability.deployment_governance_audit import reset_audit_service
from tests.test_dashboard_key_management import ADMIN, H, create, env  # noqa: F401 - the fixture


@pytest.fixture
def client(env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_KEY_INFLIGHT_SECONDS", "0")  # nothing in these tests is in flight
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
    assert client.get("/api/keys/unconfirmed", headers=H(ADMIN)).json()["changes"] == []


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


def test_a_change_inside_the_in_flight_window_is_not_reported_unconfirmed(client, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_KEY_INFLIGHT_SECONDS", "3600")
    _failed_commit(break_abort=True, monkeypatch=monkeypatch)
    assert client.get("/api/keys/unconfirmed", headers=H(ADMIN)).json()["changes"] == []
    shown = client.get("/api/keys/unconfirmed?include_in_flight=true", headers=H(ADMIN)).json()["changes"]
    assert [c["state"] for c in shown] == ["in_flight"]
    mutation = shown[0]["mutation_id"]
    assert client.post(f"/api/keys/unconfirmed/{mutation}/reconcile", headers=H(ADMIN),
                       json={"resolution": "applied"}).status_code == 409


def test_reconciling_records_the_finding_once_changes_no_key_and_hides_the_change(client, monkeypatch):
    _failed_commit(break_abort=True, monkeypatch=monkeypatch)
    before = client.get("/api/keys", headers=H(ADMIN)).json()
    mutation = client.get("/api/keys/unconfirmed", headers=H(ADMIN)).json()["changes"][0]["mutation_id"]
    url = f"/api/keys/unconfirmed/{mutation}/reconcile"
    first = client.post(url, headers=H(ADMIN), json={"resolution": "not_applied", "note": "checked by hand"})
    again = client.post(url, headers=H(ADMIN), json={"resolution": "applied"})
    assert first.json()["already_reconciled"] is False
    assert again.json() == {"mutation_id": mutation, "resolution": "not_applied", "already_reconciled": True}
    assert client.get("/api/keys/unconfirmed", headers=H(ADMIN)).json()["changes"] == []
    assert client.get("/api/keys", headers=H(ADMIN)).json() == before
    assert client.post("/api/keys/unconfirmed/nope/reconcile", headers=H(ADMIN), json={"resolution": "applied"}).status_code == 404
    assert client.post(url, headers=H(ADMIN), json={"resolution": "maybe"}).status_code == 422
    assert client.post(url, headers=H("x" * 24), json={"resolution": "applied"}).status_code in (401, 403)


def test_pagination_pages_through_every_unconfirmed_change(client, monkeypatch):
    for _ in range(3):
        _failed_commit(break_abort=True, monkeypatch=monkeypatch)
    seen, cursor = [], None
    while True:
        query = "?limit=2" + (f"&cursor={cursor}" if cursor else "")
        page = client.get("/api/keys/unconfirmed" + query, headers=H(ADMIN)).json()
        seen += [c["mutation_id"] for c in page["changes"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert len(seen) == 3 and len(set(seen)) == 3


def test_only_markers_older_than_the_retention_window_are_pruned(client):
    create(client, name="old")
    create(client, name="new")
    conn = dashboard_keys._connect()
    conn.execute("UPDATE key_mutations SET applied_at = '2000-01-01T00:00:00+00:00' WHERE name = 'old'")
    conn.close()
    assert dashboard_keys.prune_mutations() == 1
    conn = dashboard_keys._connect()
    assert [r["name"] for r in conn.execute("SELECT name FROM key_mutations")] == ["new"]
    conn.close()


def test_the_cli_lists_and_reconciles_without_printing_key_material(client, monkeypatch, capsys):
    import types

    from backend import cli_remote_keys

    _failed_commit(break_abort=True, monkeypatch=monkeypatch)

    class Shim:
        HTTPError = Exception

        @staticmethod
        def request(method, url, timeout=None, **kw):
            path = url.split("://", 1)[1].split("/", 1)[1]
            return client.request(method, "/" + path, headers=H(ADMIN), **kw)

    monkeypatch.setitem(sys.modules, "httpx", Shim)
    base = dict(dashboard_url="http://x", timeout=5, json_output=False, remote_keys_command="unconfirmed",
                limit=50, cursor=None, include_in_flight=False)
    assert cli_remote_keys.run(types.SimpleNamespace(**base)) == 0
    out = capsys.readouterr().out
    assert "unconfirmed" in out and ADMIN not in out
    mutation = out.split()[0]
    fix = types.SimpleNamespace(**{**base, "remote_keys_command": "reconcile", "mutation_id": mutation,
                                   "resolution": "applied", "note": "ok"})
    assert cli_remote_keys.run(fix) == 0 and "No key was changed" in capsys.readouterr().out
    assert cli_remote_keys.run(types.SimpleNamespace(**base)) == 0 and "No unconfirmed" in capsys.readouterr().out
