"""A background task's status, including its progress, is described by the compile-time and the served contract alike,
and the last progress a notebook reported is never lost to the save throttle."""
import json
import time
import urllib.request

import pytest

from backend.exporters.openapi_contract import check_live_behaviour
from backend.exporters.task_status_schema import TASK_PROGRESS_SCHEMA, TASK_STATUS_SCHEMA
from tests.live_service import KEY, serving

NB = """
# notebook-to-api: background
def work(n: int) -> int:
    for i in range(n):
        notebook_progress(i / n, f"step {i}")
    return n


# notebook-to-api: background
def failing(n: int) -> int:
    notebook_progress(0.25, "first")
    notebook_progress(0.5, "second")
    raise ValueError("stop")


# notebook-to-api: background
def quiet(n: int) -> int:
    return n


# notebook-to-api: background
def slow(n: int) -> int:
    import time
    notebook_progress(0.1, "started")
    time.sleep(30)
    return n
"""


@pytest.fixture(scope="module", params=["0", "1"], ids=["in-process", "isolated"])
def live(request, tmp_path_factory):
    base = tmp_path_factory.mktemp("prog")
    with serving(base, NB, NOTEBOOK_API_ISOLATE_EXECUTION=request.param, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (url, served):
        yield url, served, json.load(open(base / "livesvc" / "openapi.json")), json.load(open(served))


def _http(url, path, body=None, method=None):
    request = urllib.request.Request(url + path, data=None if body is None else json.dumps(body).encode(), method=method,
                                     headers={"X-API-Key": KEY, "Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(request).read())


def _finish(url, path, body, wait=20):
    task = _http(url, path, body)["task_id"]
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        status = _http(url, f"/tasks/{task}")
        if status["status"] not in ("pending", "processing"):
            return task, status
        time.sleep(0.1)
    raise AssertionError("task did not finish")


def test_the_task_status_schema_is_the_same_in_the_static_and_the_served_contract(live):
    _, _, static, served = live
    for doc in (static, served):
        schema = doc["paths"]["/tasks/{task_id}"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        assert schema == TASK_STATUS_SCHEMA and schema["properties"]["progress"] == TASK_PROGRESS_SCHEMA


def test_a_completed_task_ends_at_one_with_its_last_message(live):
    url, _, _, _ = live
    _, status = _finish(url, "/work", {"n": 3})
    assert status["status"] == "completed" and status["result"] == 3
    assert status["progress"]["fraction"] == 1.0 and status["progress"]["message"] == "step 2"


def test_a_task_that_never_reported_progress_completes_at_one_without_a_message(live):
    url, _, _, _ = live
    _, status = _finish(url, "/quiet", {"n": 1})
    assert status["progress"]["fraction"] == 1.0 and status["progress"]["message"] is None


def test_a_failed_task_keeps_where_it_stopped_not_one(live):
    url, _, _, _ = live
    _, status = _finish(url, "/failing", {"n": 1})
    assert status["status"] == "failed"
    assert status["progress"]["fraction"] == 0.5 and status["progress"]["message"] == "second"


def test_a_cancelled_task_keeps_its_last_reported_progress(live, request):
    if "isolated" not in request.node.callspec.id:
        pytest.skip("only a task running in an isolated child can be cancelled")
    url, _, _, _ = live
    task = _http(url, "/slow", {"n": 1})["task_id"]
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and "progress" not in _http(url, f"/tasks/{task}"):
        time.sleep(0.1)
    _http(url, f"/tasks/{task}/cancel", {}, method="POST")
    deadline = time.monotonic() + 15
    status = _http(url, f"/tasks/{task}")
    while status["status"] == "processing" and time.monotonic() < deadline:
        time.sleep(0.1)
        status = _http(url, f"/tasks/{task}")
    assert status["status"] == "cancelled" and status["progress"]["fraction"] == 0.1


def test_every_status_body_passes_its_schema_and_the_live_check_passes(live):
    url, served, _, _ = live
    import jsonschema

    _, status = _finish(url, "/work", {"n": 2})
    jsonschema.validate(status, TASK_STATUS_SCHEMA)
    report = check_live_behaviour(served, url, KEY, task_timeout=30)
    assert not list(report), list(report)
