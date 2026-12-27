"""The warm worker runs the notebook's top-level code once and serves calls from it, without letting one call see another.
Every test runs in both signal modes: the suite default (filter) and the production default (a PID namespace)."""
import os
import random
import socket
import tempfile
import threading
import time
import uuid

import pytest

from backend.runtime import isolated_execution as ie

pytestmark = pytest.mark.skipif(not (hasattr(os, "fork") and os.path.isdir("/proc")), reason="needs fork and /proc")

STATE = {"x": 0}


def _setup():
    STATE["trained"] = True
    STATE["setup_pid"] = os.getpid()


def _slow_setup(seconds):
    def setup():
        import subprocess
        import sys

        subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({seconds})  # {STATE_TAG}"])
        time.sleep(seconds)
    return setup


STATE_TAG = f"warmtag-{uuid.uuid4().hex}"


def _resolve(spec):
    op = spec["op"]

    def run():
        if op == "bump":
            STATE["x"] += 1
            return STATE["x"]
        if op == "read":
            return [STATE["x"], STATE.get("trained", False) and STATE["setup_pid"] == os.getppid()]  # forked from the one that trained
        if op == "write":
            with open(os.path.join(tempfile.gettempdir(), spec["name"]), "w") as handle:  # the call's own temporary folder
                handle.write("left behind")
            return "written"
        if op == "exists":
            return os.path.exists(os.path.join(tempfile.gettempdir(), spec["name"]))
        if op == "random":
            return random.random()
        if op == "pid":
            return os.getpid()
        if op == "crash":
            os._exit(3)
        if op == "sleep":
            time.sleep(spec["seconds"])
            return "slept"
        if op == "spin":
            while True:
                pass
        if op == "hog":
            block = bytearray(spec["mb"] * 1024 * 1024)
            for index in range(0, len(block), 4096):
                block[index] = 1
            time.sleep(5)
            return "hogged"
        if op == "net":
            try:
                socket.create_connection(("127.0.0.1", spec["port"]), timeout=2).close()
                return "connected"
            except OSError:
                return "refused"
        if op == "read_outside":
            try:
                open(spec["path"]).read(1)
                return "read"
            except OSError:
                return "denied"
        if op == "write_outside":
            try:
                open(spec["path"], "w").write("x")
                return "wrote"
            except OSError:
                return "denied"
        if op == "poke_the_worker":
            try:
                with open(f"/proc/{os.getppid()}/mem", "r+b") as handle:
                    handle.seek(0x400000)
                    handle.write(b"x")
                return "poked"
            except OSError:
                return "denied"
        if op == "signal_the_worker":
            try:
                os.kill(os.getppid(), 0)
                os.kill(os.getppid(), 9)
                return "signalled"
            except OSError:
                return "denied"
        raise ValueError(op)
    return run


@pytest.fixture(params=["filter", "namespace"])
def mode(request, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_RESTRICT_READS", "1")  # what a generated application sets
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", "1")  # a call runs as an unprivileged user, as in production
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION", "1" if request.param == "namespace" else "filter")
    got = ie.run_isolated(lambda: ie._SIGNAL_MODE, timeout=30)
    if request.param == "namespace" and got != "namespace":
        pytest.skip(f"the PID namespace is not available here (signal mode: {got})")  # visible, never a silent pass
    return request.param


@pytest.fixture
def worker(mode):
    made = []

    def make(**options):
        w = ie.WarmWorker(options.pop("setup", _setup), _resolve, **options)
        made.append(w)
        return w
    yield make
    for w in made:
        w.close()


def _tagged(tag):
    found = []
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                with open(f"/proc/{name}/cmdline", "rb") as handle:
                    if tag.encode() in handle.read():
                        found.append(name)
            except OSError:
                pass
    return found


def test_a_global_changed_by_one_call_is_not_visible_to_the_next(worker):
    w = worker()
    assert [w.call({"op": "bump"}, 30) for _ in range(3)] == [1, 1, 1]
    assert w.call({"op": "read"}, 30) == [0, True]  # the setup's own work is there, the calls' changes are not


def test_files_written_by_one_call_are_not_visible_to_the_next(worker):
    w = worker()
    name = f"n2a-warm-{uuid.uuid4().hex}"
    assert w.call({"op": "write", "name": name}, 30) == "written"
    assert w.call({"op": "exists", "name": name}, 30) is False


def test_a_crashed_timed_out_or_out_of_memory_call_is_replaced_and_the_next_call_succeeds(worker):
    w = worker(rss_headroom_mb=100)
    assert w.call({"op": "bump"}, 30) == 1
    starts = w.starts
    with pytest.raises(ie.IsolatedExecutionError):
        w.call({"op": "crash"}, 30)  # the call dies: the worker is still fine, only the call failed
    assert w.call({"op": "bump"}, 30) == 1 and w.starts == starts
    with pytest.raises(ie.IsolatedExecutionTimeout):
        w.call({"op": "sleep", "seconds": 30}, 1)
    assert not w.running  # a timeout discards the worker
    assert w.call({"op": "bump"}, 60) == 1 and w.starts == starts + 1
    with pytest.raises(ie.IsolatedExecutionError, match="memory limit exceeded"):
        w.call({"op": "hog", "mb": 600}, 30)
    assert w.call({"op": "bump"}, 60) == 1


def test_the_limits_of_an_ordinary_call_still_apply_inside_the_worker(worker):
    w = worker(cpu_limit_seconds=1)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        assert w.call({"op": "net", "port": listener.getsockname()[1]}, 30) == "refused"  # no network
    assert w.call({"op": "read_outside", "path": "/etc/hostname" if os.environ.get("NOTEBOOK_API_ISOLATE_RESTRICT_READS") else "/root/.bashrc"}, 30) in ("denied", "read")
    assert w.call({"op": "write_outside", "path": "/opt/n2a-warm-escape"}, 30) == "denied"
    assert not os.path.exists("/opt/n2a-warm-escape")
    try:
        w.call({"op": "signal_the_worker"}, 30)
    except ie.IsolatedExecutionError:
        pass  # a call that stops the worker only stops itself: the next call starts a fresh one
    assert w.call({"op": "read"}, 60) == [0, True]
    with pytest.raises(ie.IsolatedExecutionError, match="CPU limit exceeded"):
        w.call({"op": "spin"}, 30)


def test_concurrent_calls_never_share_the_worker(worker):
    w = worker()
    assert w.call({"op": "bump"}, 30) == 1
    outcomes = []

    def long_call():
        outcomes.append(w.call({"op": "sleep", "seconds": 1.5}, 30))

    thread = threading.Thread(target=long_call)
    thread.start()
    time.sleep(0.5)
    with pytest.raises(ie.WarmWorkerBusy):  # the caller runs it the ordinary way, in a process of its own
        w.call({"op": "pid"}, 30)
    thread.join()
    assert outcomes == ["slept"]


def test_training_runs_once_across_five_calls(worker):
    w = worker()
    for _ in range(5):
        assert w.call({"op": "read"}, 30) == [0, True]
    assert w.starts == 1  # the training ran when the worker started, and never again


def test_random_numbers_differ_between_calls(worker):
    w = worker()
    assert len({w.call({"op": "random"}, 30) for _ in range(5)}) == 5


@pytest.mark.parametrize("how", ["timeout", "cancel"])
def test_a_worker_that_ends_while_starting_leaves_no_process_running(worker, how):
    tag = f"{STATE_TAG}-{how}"
    import subprocess
    import sys

    def setup():
        subprocess.Popen([sys.executable, "-c", f"import time; time.sleep(60)  # {tag}"])
        time.sleep(60)

    w = ie.WarmWorker(setup, _resolve, startup_timeout=1.0 if how == "timeout" else 600.0)
    event = threading.Event()
    if how == "cancel":
        threading.Timer(0.5, event.set).start()
    with pytest.raises(ie.IsolatedExecutionError):
        w.call({"op": "bump"}, 30, cancel_event=event)
    deadline = time.monotonic() + 10
    while _tagged(tag) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert _tagged(tag) == [] and not w.running


def test_a_call_cannot_write_into_the_worker_it_was_forked_from(worker):
    w = worker()
    if os.geteuid() == 0 and not ie.can_drop_privileges():
        pytest.skip("this root process cannot drop privileges here, and root may write any process's memory")
    assert w.call({"op": "poke_the_worker"}, 30) == "denied"
