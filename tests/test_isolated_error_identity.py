"""An isolated call reports the notebook's own exception type, the same as a non-isolated call does."""
import json
import time
import urllib.error
import urllib.request

import pytest

from backend.runtime.isolated_execution import IsolatedExecutionError, _ipc_parse_child_message, run_isolated
from tests.live_service import KEY, serving

CELLS = (
    "def div(v: int) -> int:\n    return 1 // v\n",
    "def bad(v: int) -> int:\n    raise ValueError('nope')\n",
    "# notebook-to-api: background\ndef later(v: int) -> int:\n    raise KeyError('k')\n",
    "# notebook-to-api: background\ndef blob(v: int):\n    return object()\n",
)


def _call(url, path, body, method="POST"):
    request = urllib.request.Request(url + path, data=None if body is None else json.dumps(body).encode(), method=method,
                                     headers={"X-API-Key": KEY, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, {k.lower(): v for k, v in response.headers.items()}, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as err:
        return err.code, {k.lower(): v for k, v in err.headers.items()}, json.loads(err.read() or b"{}")


def _task(url, name):
    task_id = _call(url, f"/{name}", {"v": 1})[2]["task_id"]
    for _ in range(200):
        task = _call(url, f"/tasks/{task_id}", None, "GET")[2]
        if task["status"] not in ("processing", "queued"):
            return task
        time.sleep(0.05)
    return task


def _observe(tmp_path, isolate):
    with serving(tmp_path, *CELLS, NOTEBOOK_API_ISOLATE_EXECUTION=isolate, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (url, _):
        seen = {path: _call(url, path, {"v": 0})[1].get("x-error-type") for path in ("/div", "/bad")}
        seen["later"] = _task(url, "later")["error_type"]
        seen["blob"] = _task(url, "blob")["error_type"]
        metrics = urllib.request.urlopen(urllib.request.Request(url + "/metrics", headers={"X-API-Key": KEY}), timeout=30).read().decode()
    return seen, metrics


def test_both_modes_name_the_notebook_exception(tmp_path):
    (tmp_path / "iso").mkdir()
    (tmp_path / "plain").mkdir()
    isolated, metrics = _observe(tmp_path / "iso", "1")
    plain, _ = _observe(tmp_path / "plain", "0")
    assert isolated == plain == {"/div": "ZeroDivisionError", "/bad": "ValueError", "later": "KeyError", "blob": "ValueError"}
    assert "IsolatedExecutionError" not in metrics


def test_a_sandbox_failure_is_still_reported_as_one():
    import os

    with pytest.raises(IsolatedExecutionError) as caught:
        run_isolated(lambda: os._exit(3))
    assert getattr(caught.value, "error_type", None) is None


def test_only_a_plain_class_name_crosses_the_ipc_boundary():
    _, ok = _ipc_parse_child_message({"v": 1, "type": "error", "message": "ValueError: x", "error_type": "ValueError"})
    _, forged = _ipc_parse_child_message({"v": 1, "type": "error", "message": "x", "error_type": "Bad\nX-Injected: 1"})
    assert ok.error_type == "ValueError" and forged.error_type is None
