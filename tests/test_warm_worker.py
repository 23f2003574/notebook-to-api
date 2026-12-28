"""The warm worker runs the notebook's top-level code once and serves calls from it, without letting one call see another.
Every test runs in both signal modes: the suite default (filter) and the production default (a PID namespace)."""
import os
import random
import shutil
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


def _setup_with_files():
    _setup()
    folder = tempfile.gettempdir()
    with open(os.path.join(folder, "data.txt"), "w") as handle:
        handle.write("original")


def _setup_with_numpy():
    _setup()
    import numpy

    numpy.random.seed(1234)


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
        if op == "tamper":
            folder = tempfile.gettempdir()
            with open(os.path.join(folder, "data.txt"), "w") as handle:
                handle.write("tampered with")
            with open(os.path.join(folder, "extra.txt"), "w") as handle:
                handle.write("new")
            return "tampered"
        if op == "inspect":
            folder = tempfile.gettempdir()
            with open(os.path.join(folder, "data.txt")) as handle:
                return {"data": handle.read(), "files": sorted(n for n in os.listdir(folder) if not n.startswith(".n2a"))}
        if op == "np_random":
            import numpy

            return float(numpy.random.rand())
        if op == "detach":
            import subprocess
            import sys

            try:
                subprocess.Popen([sys.executable, "-c", f"import time; time.sleep(60)  # {spec['tag']}"], start_new_session=True)
                return "detached"
            except (OSError, subprocess.SubprocessError):
                return "refused"
        if op == "linger":
            import subprocess
            import sys

            subprocess.Popen([sys.executable, "-c", f"import time; time.sleep(60)  # {spec['tag']}"])
            return "left running"
        if op == "hog_in_subprocess":
            import subprocess
            import sys

            code = f"b = bytearray({spec['mb']} * 1024 * 1024)\nfor i in range(0, len(b), 4096): b[i] = 1\nimport time; time.sleep(5)"
            subprocess.Popen([sys.executable, "-c", code]).wait()
            return "done"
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
    assert w.running and w.starts == starts  # only that call was ended: no retraining for the next one
    assert w.call({"op": "bump"}, 60) == 1
    with pytest.raises(ie.IsolatedExecutionError, match="memory limit exceeded"):
        w.call({"op": "hog", "mb": 600}, 30)
    assert w.call({"op": "bump"}, 60) == 1


def test_the_limits_of_an_ordinary_call_still_apply_inside_the_worker(worker):
    w = worker(cpu_limit_seconds=1)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        assert w.call({"op": "net", "port": listener.getsockname()[1]}, 30) == "refused"  # no network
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
    w = worker(queue_seconds=0.3)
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


def test_a_call_that_is_cancelled_ends_alone_and_the_worker_goes_on_serving(worker):
    w = worker()
    assert w.call({"op": "bump"}, 30) == 1
    starts = w.starts
    event = threading.Event()
    threading.Timer(0.5, event.set).start()
    with pytest.raises(ie.IsolatedExecutionCancelled):
        w.call({"op": "sleep", "seconds": 30}, 60, cancel_event=event)
    assert w.running and w.starts == starts
    assert w.call({"op": "bump"}, 30) == 1


def test_a_second_call_waits_for_its_turn_instead_of_retraining(worker):
    w = worker()
    assert w.call({"op": "bump"}, 30) == 1
    results = []
    thread = threading.Thread(target=lambda: results.append(w.call({"op": "sleep", "seconds": 1.0}, 30)))
    thread.start()
    time.sleep(0.3)
    assert w.call({"op": "bump"}, 30) == 1  # waited about a second, did not start a new worker
    thread.join()
    assert w.starts == 1 and results == ["slept"]


def test_a_process_a_call_starts_in_a_new_session_cannot_outlive_it(worker):
    tag = f"{STATE_TAG}-detached"
    w = worker()
    assert w.call({"op": "detach", "tag": tag}, 30) == "refused"
    time.sleep(0.5)
    assert _tagged(tag) == []


def test_a_process_a_call_leaves_running_is_killed_before_the_next_call(worker):
    tag = f"{STATE_TAG}-left"
    w = worker()
    assert w.call({"op": "linger", "tag": tag}, 30) == "left running"
    assert w.call({"op": "bump"}, 30) == 1
    assert _tagged(tag) == []


def test_changes_to_files_made_at_setup_do_not_carry_over_to_the_next_call(worker):
    w = worker(setup=_setup_with_files)
    assert w.call({"op": "tamper"}, 30) == "tampered"
    assert w.call({"op": "inspect"}, 30) == {"data": "original", "files": ["data.txt"]}


def test_numpy_global_random_numbers_differ_between_calls(worker):
    pytest.importorskip("numpy")
    w = worker(setup=_setup_with_numpy)
    assert len({w.call({"op": "np_random"}, 30) for _ in range(4)}) == 4


def test_numpy_random_state_is_kept_when_the_notebook_seeds_it_itself(worker):
    pytest.importorskip("numpy")
    w = worker(setup=_setup_with_numpy, reseed_numpy=False)
    assert len({w.call({"op": "np_random"}, 30) for _ in range(3)}) == 1  # the notebook's own seed decides


def test_memory_used_by_a_subprocess_counts_against_the_call(worker):
    w = worker(rss_headroom_mb=150)
    with pytest.raises(ie.IsolatedExecutionError, match="memory limit exceeded"):
        w.call({"op": "hog_in_subprocess", "mb": 500}, 30)
    assert w.call({"op": "bump"}, 60) == 1


def test_a_file_outside_every_allowed_folder_cannot_be_read(worker, tmp_path_factory):
    import tempfile
    from pathlib import Path

    root = Path(__file__).resolve().parents[1].parent  # beside the repository: neither the working folder nor a temp folder
    secret = Path(tempfile.mkdtemp(dir=root)) / "secret.txt"
    try:
        secret.write_text("private")
        secret.chmod(0o644)
        if any(str(secret).startswith(prefix) for prefix in ("/tmp", "/var/tmp", "/dev/shm", str(Path.cwd()))):
            pytest.skip("the file would sit inside an allowed folder here")
        w = worker()
        assert w.call({"op": "read_outside", "path": str(secret)}, 30) == "denied"
    finally:
        secret.unlink(missing_ok=True)
        secret.parent.rmdir()


def _files_setup():
    root = tempfile.gettempdir()
    os.makedirs(os.path.join(root, "cache"), exist_ok=True)
    with open(os.path.join(root, "model.txt"), "w") as handle:
        handle.write("original")


def _files_resolve(spec):
    def run():
        import subprocess
        import sys

        root = tempfile.gettempdir()
        model, cache = os.path.join(root, "model.txt"), os.path.join(root, "cache")
        if spec["op"] == "disguised_edit":
            times = os.stat(model)
            with open(model, "w") as handle:
                handle.write("HACKED!!")
            os.utime(model, ns=(times.st_atime_ns, times.st_mtime_ns))
        if spec["op"] == "keep_writing":
            code = "import sys\nwhile True:\n    open(sys.argv[1], 'w').write('planted')"
            subprocess.Popen([sys.executable, "-c", code, os.path.join(root, "planted.txt")])
            while not os.path.exists(os.path.join(root, "planted.txt")):
                time.sleep(0.01)
        if spec["op"] == "swap_folder":
            os.rmdir(cache)
            os.symlink(root, cache)
        with open(model) as handle:
            return [handle.read(), os.path.islink(cache), os.path.exists(os.path.join(root, "planted.txt"))]
    return run


@pytest.mark.parametrize("op", ["disguised_edit", "keep_writing", "swap_folder"])
def test_the_next_call_finds_the_files_as_the_setup_left_them(worker, op):
    w = ie.WarmWorker(_files_setup, _files_resolve)
    try:
        for _ in range(3):
            assert w.call({"op": op}, 30) != ["original", False, False]  # the call did make its change
            assert w.call({"op": "look"}, 30) == ["original", False, False]
        assert w.starts == 1  # cleaned, not restarted
    finally:
        w.close()


def test_a_worker_that_cannot_be_cleaned_is_replaced(worker, monkeypatch):
    w = worker()
    assert w.call({"op": "bump"}, 30) == 1
    monkeypatch.setattr(w, "_sweep", lambda: False)
    assert w.call({"op": "bump"}, 30) == 1  # the answer still arrives
    assert not w.running
    monkeypatch.undo()
    assert w.call({"op": "bump"}, 60) == 1 and w.starts == 2


def test_start_runs_the_setup_before_the_first_call(worker):
    w = worker()
    w.start()
    w.start()
    assert w.running and w.starts == 1
    assert w.call({"op": "read"}, 30) == [0, True] and w.starts == 1


def test_what_other_processes_create_in_the_shared_temp_folder_is_left_alone(worker, monkeypatch):
    """The worker puts back its own scratch folder, not the shared /tmp that other processes (other workers, other services of
    the same user) write to at the same time: an entry that appeared there during a call is not necessarily the call's."""
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_PRIVATE_TMP", "0")  # the real, shared /tmp (no private overlay)
    shared = next((root for root in ie._CALL_TEMP_ROOTS if os.path.isdir(root) and os.access(root, os.W_OK)), None)
    if shared is None:
        pytest.skip("no shared temporary folder this user can write to")
    w = worker()
    assert w.call({"op": "bump"}, 30) == 1
    neighbour = os.path.join(shared, f"n2a-neighbour-{uuid.uuid4().hex}")
    other_folder = neighbour + "-dir"
    try:
        with open(neighbour, "w") as handle:  # another process of the same user, created while the worker is running
            handle.write("not the call's")
        os.mkdir(other_folder)
        assert w.call({"op": "bump"}, 30) == 1
        assert os.path.exists(neighbour) and os.path.isdir(other_folder)
        assert w.starts == 1
    finally:
        for path in (neighbour,):
            if os.path.exists(path):
                os.unlink(path)
        if os.path.isdir(other_folder):
            os.rmdir(other_folder)


def test_a_call_cannot_leave_a_shared_temp_file_for_the_next_one_without_a_private_temp_folder(worker, monkeypatch):
    """Without the private overlay, what a call made in the shared /tmp goes as after an ordinary call (its journal names it),
    what the setup made there stays for every call, and what another process made there is not touched."""
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_PRIVATE_TMP", "0")
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_RESTRICT_READS", "0")  # no filesystem confinement (no Landlock): the calls can write to /tmp
    if not (os.path.isdir("/tmp") and os.access("/tmp", os.W_OK) and "/tmp" in ie._CALL_TEMP_ROOTS and os.stat("/tmp").st_mode & 0o002):
        pytest.skip("no shared /tmp that any user can write to (the worker runs as another user when the server is root)")
    # The service's stores are hidden from a call by a ruleset that lists the folders around them: with the stores under
    # /tmp (where the test suite puts them) a call could not create a new file in /tmp at all, so keep them elsewhere.
    state = tempfile.mkdtemp(prefix=".n2a-test-state-", dir=os.getcwd())
    monkeypatch.setenv("NOTEBOOK2API_GOVERNANCE_DATABASE_PATH", os.path.join(state, "notebook2api.db"))
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_HIDE_PATHS", "")
    base = f"/tmp/n2a-shared-{uuid.uuid4().hex}"

    def setup():
        with open(base + "-model", "w") as handle:
            handle.write("model")

    def resolve(spec):
        def run():
            import subprocess

            if spec["op"] == "leave":
                with open(base + "-file", "w") as handle:
                    handle.write("caller A")
                os.makedirs(base + "-folder/sub")
                subprocess.run(["sh", "-c", f"echo A > {base}-program"], check=True)
            return sorted(name for name in os.listdir("/tmp") if name.startswith(os.path.basename(base)))
        return run

    w = ie.WarmWorker(setup, resolve)
    model, other = os.path.basename(base) + "-model", os.path.basename(base) + "-other-process"
    try:
        w.start()
        with open(base + "-other-process", "w") as handle:
            handle.write("not the call's")
        for _ in range(2):
            assert len(w.call({"op": "leave"}, 30)) == 5
            assert w.call({"op": "look"}, 30) == [model, other]
        assert w.starts == 1
    finally:
        w.close()
        shutil.rmtree(state, ignore_errors=True)
        assert not os.path.exists(base + "-model")  # the worker's own files go with it
        assert os.path.exists(base + "-other-process")
        os.unlink(base + "-other-process")
