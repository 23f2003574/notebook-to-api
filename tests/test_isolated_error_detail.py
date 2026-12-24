"""A 500 detail and a failed task's error read the same whether the notebook ran isolated or in-process: the notebook's
own exception, once, never IsolatedExecutionError (which stays for failures of the sandbox itself)."""
import json
import time
import urllib.error
import urllib.request

from tests.live_service import KEY, serving

CELLS = (
    "import os\n"
    "def bad(n: int) -> int:\n    raise ValueError('bad value')\n"
    "def div(n: int) -> float:\n    return 1 / n\n"
    "def bare(n: int) -> int:\n    raise KeyError()\n"
    "def dies(n: int) -> int:\n    os._exit(3)\n"
    "# notebook-to-api: background\n"
    "def later(n: int) -> int:\n    raise ValueError('late')\n",
)


def _post(url, path, body):
    request = urllib.request.Request(f"{url}{path}", data=json.dumps(body).encode(), method="POST",
                                     headers={"X-API-Key": KEY, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read())


def _task_error(url):
    task_id = _post(url, "/later", {"n": 1})[1]["task_id"]
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        request = urllib.request.Request(f"{url}/tasks/{task_id}", headers={"X-API-Key": KEY})
        task = json.loads(urllib.request.urlopen(request, timeout=30).read())
        if task["status"] != "processing":
            return task["error"]
        time.sleep(0.1)
    raise AssertionError("the task did not finish")


def _details(tmp_path, isolate):
    with serving(tmp_path / isolate, *CELLS, NOTEBOOK_API_ISOLATE_EXECUTION=isolate, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (url, _):
        found = {name: _post(url, f"/{name}", {"n": 0})[1]["detail"] for name in ("bad", "div", "bare")}
        found["task"] = _task_error(url)
        found["dies"] = _post(url, "/dies", {"n": 0}) if isolate == "1" else None
    return found


def test_isolated_details_match_in_process_details(tmp_path):
    isolated, plain = _details(tmp_path, "1"), _details(tmp_path, "0")
    assert isolated["bad"] == plain["bad"] == "'bad' raised ValueError: bad value"
    assert isolated["div"] == plain["div"] and isolated["div"].startswith("'div' raised ZeroDivisionError: ")
    assert isolated["bare"] == plain["bare"]
    assert isolated["task"] == plain["task"] and "IsolatedExecutionError" not in isolated["task"]
    assert all("IsolatedExecutionError" not in isolated[name] for name in ("bad", "div", "bare"))


def test_a_sandbox_failure_keeps_its_isolation_name(tmp_path):
    status, body = _details(tmp_path, "1")["dies"]
    assert status == 500 and "IsolatedExecutionError" in body["detail"]
