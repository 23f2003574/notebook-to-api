"""A failed request or background task names the notebook line, also when the call ran in an isolated child."""
import json
import time
import urllib.error
import urllib.request

import pytest

from tests.live_service import KEY, serving

SOURCE = '''
def boom(x: int) -> int:
    return 1 // x
def ok(x: int) -> int:
    return x
# notebook-to-api: background
def slow(n: int) -> int:
    raise ValueError("bad")
'''


def _post(url, name, body, **headers):
    request = urllib.request.Request(f"{url}/{name}", data=json.dumps(body).encode(), method="POST",
                                     headers={"X-API-Key": KEY, "Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, dict(response.headers), json.loads(response.read())
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), json.loads(err.read())


@pytest.mark.parametrize("isolate", ["0", "1"])
def test_request_and_task_failures_carry_the_notebook_line(tmp_path, isolate):
    with serving(tmp_path, SOURCE, NOTEBOOK_API_ISOLATE_EXECUTION=isolate) as (url, _):
        status, headers, _ = _post(url, "boom", {"x": 0}, **{"X-Request-ID": "rid-7"})
        lowered = {k.lower(): v for k, v in headers.items()}
        assert status == 500 and lowered["x-request-id"] == "rid-7" and lowered["x-error-type"]
        assert lowered["x-error-location"].startswith("notebook_module.py:") and "boom" in lowered["x-error-location"]
        assert "x-error-location" not in {k.lower() for k in _post(url, "ok", {"x": 1})[1]}
        task_id = _post(url, "slow", {"n": 1})[2]["task_id"]
        deadline = time.monotonic() + 60  # an isolated child on a loaded runner can take seconds to start
        while True:
            request = urllib.request.Request(f"{url}/tasks/{task_id}", headers={"X-API-Key": KEY})
            task = json.loads(urllib.request.urlopen(request, timeout=30).read())
            if task["status"] != "processing" or time.monotonic() > deadline:
                break
            time.sleep(0.1)
        assert task["status"] == "failed" and "bad" in task["error"] and task["error_type"]
        assert task["error_location"].startswith("notebook_module.py:") and "slow" in task["error_location"]
