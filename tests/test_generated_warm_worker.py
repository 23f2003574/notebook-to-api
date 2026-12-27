"""A generated app with NOTEBOOK_API_ISOLATE_WARM=1 runs the notebook's top-level code once and serves every call from it."""
import json
import os
import time
import urllib.error
import urllib.request

import pytest

from tests.live_service import KEY, serving

NB = """
import os, time
time.sleep(1.5)  # the notebook's "training"
TRAINED_WITH = os.urandom(8).hex()
COUNTER = 0

def predict(x: int) -> dict:
    global COUNTER
    COUNTER += 1
    return {"x": x, "counter": COUNTER, "trained_with": TRAINED_WITH}
"""


def _post(url, path, body):
    request = urllib.request.Request(url + path, data=json.dumps(body).encode(), headers={"X-API-Key": KEY, "Content-Type": "application/json"})
    began = time.monotonic()
    try:
        return json.loads(urllib.request.urlopen(request, timeout=60).read()), time.monotonic() - began
    except urllib.error.HTTPError as exc:
        return exc.code, time.monotonic() - began


def _wait_until_ready(url):
    deadline = time.monotonic() + 60
    while True:
        try:
            return urllib.request.urlopen(url + "/ready", timeout=60).read()
        except urllib.error.HTTPError as exc:
            assert exc.code == 503 and time.monotonic() < deadline, exc.read()
        time.sleep(0.1)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX isolation")
@pytest.mark.parametrize("signal_mode", ["filter", "1"])
def test_training_runs_once_across_five_calls_and_calls_do_not_share_state(tmp_path, signal_mode):
    settings = dict(NOTEBOOK_API_ISOLATE_EXECUTION="1", NOTEBOOK_API_ISOLATE_WARM="1", NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION=signal_mode,
                    NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="1")
    with serving(tmp_path, NB, **settings) as (url, _):
        _wait_until_ready(url)
        answers = [_post(url, "/predict", {"x": i}) for i in range(5)]
        results = [a[0]["result"] for a in answers]
        assert len({r["trained_with"] for r in results}) == 1  # trained once: every call carries the same training
        assert [r["counter"] for r in results] == [1] * 5  # a call's change to a global is gone with the call
        assert [r["x"] for r in results] == [0, 1, 2, 3, 4]
        assert max(a[1] for a in answers) < 1.0, [a[1] for a in answers]  # not even the first call trains: the worker started with the service
