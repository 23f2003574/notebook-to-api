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
        log = (tmp_path / "server.log").read_text()  # says why the worker was dropped, should it have been
        assert len({r["trained_with"] for r in results}) == 1, log  # trained once: every call carries the same training
        assert [r["counter"] for r in results] == [1] * 5  # a call's change to a global is gone with the call
        assert [r["x"] for r in results] == [0, 1, 2, 3, 4]
        assert max(a[1] for a in answers) < 1.0, [a[1] for a in answers]  # not even the first call trains: the worker started with the service


SLOW_NB = """
import time

def slow(x: int) -> dict:
    time.sleep(0.05)
    return {"x": x}
"""


def _burst(url, count):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(count) as pool:
        return [a[0] if isinstance(a[0], int) else 200 for a in pool.map(lambda i: _post(url, "/slow", {"x": i}), range(count))]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX isolation")
@pytest.mark.parametrize("signal_mode", ["filter", "1"])
def test_a_burst_of_warm_calls_waits_for_a_slot_instead_of_being_refused(tmp_path, signal_mode):
    settings = dict(NOTEBOOK_API_ISOLATE_EXECUTION="1", NOTEBOOK_API_ISOLATE_WARM="1", NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION=signal_mode,
                    NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="1", NOTEBOOK_API_ISOLATE_MAX_PROCESSES="2")
    with serving(tmp_path, SLOW_NB, **settings) as (url, _):
        _wait_until_ready(url)
        assert _burst(url, 20) == [200] * 20  # 20 at once on 2 slots: all answered, none refused


@pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX isolation")
def test_the_wait_is_bounded_by_the_queue_size_and_the_time(tmp_path):
    base = dict(NOTEBOOK_API_ISOLATE_EXECUTION="1", NOTEBOOK_API_ISOLATE_WARM="1", NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="1",
                NOTEBOOK_API_ISOLATE_MAX_PROCESSES="1")
    with serving(tmp_path / "full", SLOW_NB, NOTEBOOK_API_ISOLATE_WARM_QUEUE_MAX="1", **base) as (url, _):
        _wait_until_ready(url)
        answers = _burst(url, 12)
        assert 503 in answers and 200 in answers, answers  # a full queue refuses, the rest are served
    with serving(tmp_path / "now", SLOW_NB, NOTEBOOK_API_ISOLATE_WARM_QUEUE_SECONDS="0", **base) as (url, _):
        _wait_until_ready(url)
        answers = _burst(url, 12)
        assert 503 in answers and 200 in answers, answers  # no wait: refused at once, as without the warm worker


LONG_NB = """
import time

def work(seconds: float) -> dict:
    time.sleep(seconds)
    return {"seconds": seconds}
"""


@pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX isolation")
def test_ready_answers_quickly_while_the_queue_is_full_behind_a_slow_call(tmp_path):
    import threading

    settings = dict(NOTEBOOK_API_ISOLATE_EXECUTION="1", NOTEBOOK_API_ISOLATE_WARM="1", NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="1",
                    NOTEBOOK_API_ISOLATE_MAX_PROCESSES="1", NOTEBOOK_API_ISOLATE_WARM_QUEUE_SECONDS="30", NOTEBOOK_API_ISOLATE_WARM_QUEUE_MAX="200")
    with serving(tmp_path, LONG_NB, **settings) as (url, _):
        _wait_until_ready(url)
        threads = [threading.Thread(target=_post, args=(url, "/work", {"seconds": 4.0}))]
        threads += [threading.Thread(target=_post, args=(url, "/work", {"seconds": 0.01})) for _ in range(80)]
        for thread in threads:
            thread.start()
            time.sleep(0.01)
        time.sleep(1.0)  # the slow call runs; the others wait for it, each holding a request thread
        slowest = 0.0
        for _ in range(5):
            began = time.monotonic()
            assert urllib.request.urlopen(url + "/ready", timeout=30).status == 200
            slowest = max(slowest, time.monotonic() - began)
            time.sleep(0.2)
        for thread in threads:
            thread.join(60)
        assert slowest < 1.0, slowest  # a Kubernetes readiness probe times out after 1 s by default
