import os
import threading
import time

import pytest

from backend.runtime import isolated_execution as iso
from backend.runtime.isolated_execution import IsolatedExecutionError, IsolatedExecutionTimeout, IsolatedWorker

pytestmark = pytest.mark.skipif(not hasattr(os, "killpg"), reason="needs POSIX process groups")

STATE = {"calls": 0}


def handler(payload):
    kind = payload["kind"]
    if kind == "count":
        STATE["calls"] += 1
        return {"calls": STATE["calls"], "pid": os.getpid()}
    if kind == "crash":
        os._exit(3)
    if kind == "sleep":
        time.sleep(payload["seconds"])
    if kind == "raise":
        raise ValueError("boom")
    return payload.get("value")


@pytest.fixture
def worker():
    w = IsolatedWorker(handler, startup_grace_seconds=1)
    yield w
    w.close()


def test_start_serve_and_clean_shutdown(worker):
    assert not worker.running
    assert worker.request({"kind": "echo", "value": 5}, timeout=10) == 5
    pid = worker._proc.pid
    assert worker.running and pid in iso._WORKERS

    worker.close()

    assert not worker.running and pid not in iso._WORKERS
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)  # reaped, not a zombie


def test_many_sequential_requests_reuse_one_worker(worker):
    for i in range(5):
        assert worker.request({"kind": "echo", "value": i}, timeout=10) == i

    assert worker.starts == 1


def test_state_never_leaks_between_requests(worker):
    results = [worker.request({"kind": "count"}, timeout=10) for _ in range(3)]

    assert [r["calls"] for r in results] == [1, 1, 1]  # each request saw pristine state
    assert len({r["pid"] for r in results}) == 3  # each ran in its own child
    assert STATE["calls"] == 0  # and the app's own state is untouched


def test_handler_exception_is_reported_and_worker_keeps_serving(worker):
    with pytest.raises(IsolatedExecutionError, match="ValueError: boom"):
        worker.request({"kind": "raise"}, timeout=10)

    assert worker.request({"kind": "echo", "value": 1}, timeout=10) == 1
    assert worker.starts == 1


def test_child_crash_is_contained(worker):
    with pytest.raises(IsolatedExecutionError, match="exitcode=3"):
        worker.request({"kind": "crash"}, timeout=10)

    assert worker.request({"kind": "echo", "value": 2}, timeout=10) == 2


def test_timeout_kills_the_request_and_the_next_one_still_works(worker):
    started = time.monotonic()
    with pytest.raises(IsolatedExecutionTimeout):
        worker.request({"kind": "sleep", "seconds": 30}, timeout=0.5)

    assert time.monotonic() - started < 30
    assert worker.request({"kind": "echo", "value": 3}, timeout=10) == 3


def test_killed_worker_is_replaced_not_reused(worker):
    worker.request({"kind": "echo"}, timeout=10)
    old = worker._proc.pid
    os.kill(old, 9)
    time.sleep(0.2)

    assert worker.request({"kind": "echo", "value": 4}, timeout=10) == 4
    assert worker.starts == 2 and worker._proc.pid != old


def test_app_shutdown_cleanup_also_stops_workers(worker):
    worker.request({"kind": "echo"}, timeout=10)
    pid = worker._proc.pid

    iso.terminate_active_processes(grace_seconds=2)
    time.sleep(0.2)

    assert not worker.running
    assert pid not in iso._WORKERS


def test_concurrent_callers_are_serialized_safely(worker):
    out = []
    threads = [threading.Thread(target=lambda i=i: out.append(worker.request({"kind": "echo", "value": i}, timeout=10))) for i in range(4)]
    [t.start() for t in threads]
    [t.join(20) for t in threads]

    assert sorted(out) == [0, 1, 2, 3]


def _forged_pickle(marker):
    import pickle

    class Evil:
        def __reduce__(self):
            return (open, (str(marker), "w"))

    return pickle.dumps(("ok", Evil()))


def test_a_forged_pickle_reply_is_rejected_and_never_executed(worker, tmp_path):
    import multiprocessing as mp
    marker = tmp_path / "pwned"
    assert worker.request({"kind": "echo", "value": 1}, timeout=10) == 1
    real = worker._conn
    fake, peer = mp.Pipe(duplex=True)
    worker._conn = fake
    threading.Thread(target=lambda: (peer.recv_bytes(), peer.send_bytes(_forged_pickle(marker))), daemon=True).start()

    with pytest.raises(IsolatedExecutionError, match="invalid message"):
        worker.request({"kind": "echo", "value": 2}, timeout=10)

    assert not marker.exists()
    real.close()
    assert worker.request({"kind": "echo", "value": 3}, timeout=10) == 3  # a fresh worker serves the next request
    assert worker.starts == 2


def test_the_worker_ignores_a_forged_pickle_request_and_stops(worker, tmp_path):
    marker = tmp_path / "pwned"
    assert worker.request({"kind": "echo", "value": 1}, timeout=10) == 1
    pid = worker._proc.pid
    worker._conn.send_bytes(_forged_pickle(marker))
    worker._proc.join(5)

    assert not worker._proc.is_alive() and not marker.exists()
    assert worker.request({"kind": "echo", "value": 2}, timeout=10) == 2
    assert worker._proc.pid != pid


def test_a_non_json_payload_is_refused_without_killing_the_worker(worker):
    assert worker.request({"kind": "echo", "value": 1}, timeout=10) == 1
    with pytest.raises(IsolatedExecutionError, match="cannot be sent"):
        worker.request({"kind": "echo", "value": object()}, timeout=10)
    assert worker.starts == 1 and worker.request({"kind": "echo", "value": 4}, timeout=10) == 4


def test_a_stalled_reply_frame_times_out_and_the_worker_is_replaced(worker):
    import multiprocessing as mp, struct
    assert worker.request({"kind": "echo", "value": 1}, timeout=10) == 1
    real = worker._conn  # keep the real end open so the worker stays alive
    fake, peer = mp.Pipe(duplex=True)
    worker._conn = fake
    threading.Thread(target=lambda: (peer.recv_bytes(), os.write(peer.fileno(), struct.pack("!i", 500) + b"x")), daemon=True).start()
    started = time.monotonic()
    with pytest.raises(IsolatedExecutionTimeout):
        worker.request({"kind": "echo"}, timeout=1)
    assert time.monotonic() - started < 5 and not worker.running
    real.close()
