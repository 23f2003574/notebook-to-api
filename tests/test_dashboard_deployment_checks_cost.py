"""GET /api/deployment-checks imports the notebook once per compiled state, not on every poll: the answer is kept
until a file of the app changes, concurrent requests share one run, the run holds a compile slot, ?refresh=true
needs compile scope, and checks about the dashboard's own shell do not decide the app's status."""
import json
import os
import threading

import backend.project_validation as project_validation
import backend.routes.upload as upload
from backend import dashboard
from tests.test_dashboard_operational_contract import _compile, client  # noqa: F401 (fixture)


def _counting(monkeypatch, delay=0.0):
    calls = []
    real = project_validation.validate_project

    def counted(root, *args, **kwargs):
        calls.append(root)
        if delay:
            import time

            time.sleep(delay)
        return real(root, *args, **kwargs)

    monkeypatch.setattr(project_validation, "validate_project", counted)
    import tempfile

    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_DEPLOYMENT_CHECKS_DB", os.path.join(tempfile.mkdtemp(), "checks.db"))
    return calls


def test_repeated_polls_reuse_one_run_until_the_app_changes(client, monkeypatch):  # noqa: F811
    assert _compile(client, "cost.ipynb").status_code == 200
    calls = _counting(monkeypatch)
    first = client.get("/api/deployment-checks", params={"notebook": "cost.ipynb"}).json()
    second = client.get("/api/deployment-checks", params={"notebook": "cost.ipynb"}).json()
    assert len(calls) == 1 and first["cached"] is False and second["cached"] is True
    assert {k: v for k, v in first.items() if k != "cached"} == {k: v for k, v in second.items() if k != "cached"}

    path = os.path.join(upload._generated_root("cost.ipynb"), "openapi.json")
    doc = json.load(open(path))
    doc["info"]["title"] = "edited"
    json.dump(doc, open(path, "w"))
    third = client.get("/api/deployment-checks", params={"notebook": "cost.ipynb"}).json()
    assert len(calls) == 2 and third["cached"] is False

    forced = client.get("/api/deployment-checks", params={"notebook": "cost.ipynb", "refresh": "true"}).json()
    assert len(calls) == 3 and forced["cached"] is False


def test_concurrent_requests_share_one_run(client, monkeypatch):  # noqa: F811
    assert _compile(client, "burst.ipynb").status_code == 200
    calls = _counting(monkeypatch, delay=0.5)
    answers = []
    threads = [threading.Thread(target=lambda: answers.append(
        client.get("/api/deployment-checks", params={"notebook": "burst.ipynb"}).status_code)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert answers == [200] * 4 and len(calls) == 1


def test_the_run_holds_a_compile_slot(client, monkeypatch):  # noqa: F811
    assert _compile(client, "slot.ipynb").status_code == 200
    _counting(monkeypatch)
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_MAX_CONCURRENT_COMPILES", "1")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_QUEUE_SECONDS", "0")
    from backend import dashboard_compile_slots as slots

    holder = slots.acquire()
    holder.__enter__()
    try:
        busy = client.get("/api/deployment-checks", params={"notebook": "slot.ipynb"})
    finally:
        holder.__exit__(None, None, None)
    assert busy.status_code == 503 and "Retry-After" in busy.headers
    assert client.get("/api/deployment-checks", params={"notebook": "slot.ipynb"}).status_code == 200


def test_refresh_needs_a_compile_scope_and_plain_reads_do_not():
    assert dashboard.required_scope("GET", "/api/deployment-checks", "notebook=a.ipynb") == "read"
    assert dashboard.required_scope("GET", "/api/deployment-checks", "notebook=a.ipynb&refresh=true") == "compile"
    assert dashboard.required_scope("GET", "/api/deployment-checks", "refresh=0") == "read"


def test_host_only_checks_do_not_decide_the_status(client, monkeypatch):  # noqa: F811
    assert _compile(client, "host.ipynb").status_code == 200
    monkeypatch.delenv("NOTEBOOK_API_KEY", raising=False)
    import tempfile

    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_DEPLOYMENT_CHECKS_DB", os.path.join(tempfile.mkdtemp(), "checks.db"))
    body = client.get("/api/deployment-checks", params={"notebook": "host.ipynb"}).json()
    checks = {c["check"]: c["status"] for c in body["project"]["checks"]}
    assert checks.get("runtime-config") == "warn"
    assert "runtime-config" in body["project"]["host_only_checks"]
    others = [c for c in body["project"]["checks"] if c["check"] not in body["project"]["host_only_checks"]]
    expected = "failed" if any(c["status"] == "fail" for c in others) else "warnings" if any(c["status"] == "warn" for c in others) else "passed"
    assert body["project"]["status"] == expected
