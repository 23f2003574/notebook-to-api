"""RLIMIT_NPROC caps what an isolated call can start; the old setting only limited concurrent calls."""
import json
import os
import subprocess
import sys
import textwrap

import pytest

from backend.runtime import execution_limits
from backend.runtime.isolated_execution import process_limit_enforceable, process_limit_will_bind

pytestmark = pytest.mark.skipif(not (hasattr(os, "killpg") and os.path.isdir("/proc/self")), reason="needs Linux /proc")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_SCRIPT = textwrap.dedent("""
    import json, os, sys, time
    sys.path.insert(0, %r)
    from backend.runtime.isolated_execution import run_isolated

    def bomb():
        made = 0
        for _ in range(300):
            try:
                pid = os.fork()
            except OSError as exc:
                return {"made": made, "error": exc.errno}
            if pid == 0:
                time.sleep(30)
                os._exit(0)
            made += 1
        return {"made": made, "error": None}

    limit = None if sys.argv[1] == "none" else int(sys.argv[1])
    print("RESULT" + json.dumps(run_isolated(bomb, timeout=60, max_child_processes=limit)))
""" % ROOT)


def _run_unprivileged(limit):
    """Run the fork bomb as an ordinary user: root is exempt from RLIMIT_NPROC."""
    kwargs = {}
    if os.geteuid() == 0:
        kwargs["preexec_fn"] = lambda: (os.setgroups([]), os.setgid(65534), os.setuid(65534))
    done = subprocess.run([getattr(sys, "_base_executable", sys.executable), "-c", _SCRIPT, str(limit)], capture_output=True, text=True, timeout=120,
                          env={"PATH": os.environ.get("PATH", ""), "HOME": "/nonexistent"}, **kwargs)
    line = next((ln for ln in done.stdout.splitlines() if ln.startswith("RESULT")), None)
    if line is None:
        pytest.skip("cannot run an unprivileged child here: " + done.stderr[-300:])
    return json.loads(line[len("RESULT"):])


def _processes_of_the_test_user():
    """RLIMIT_NPROC counts every process of the user, not just the call's own: on a busy runner (xdist workers, other tests'
    children) the user may already hold dozens, so a fixed limit of 40 can leave no room to fork at all."""
    uid = 65534 if os.geteuid() == 0 else os.geteuid()
    count = 0
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                if os.stat(f"/proc/{entry}").st_uid == uid:
                    count += 1
            except OSError:
                pass
    return count


def test_a_fork_bomb_is_stopped_by_the_kernel_limit():
    headroom = 40
    # The limit binds `headroom` processes past today's count. Other tests' children (xdist workers, a random
    # module order) exit between counting and the bomb starting, leaving the limit above anything it can fork,
    # so a bomb that ran into no limit is measured again rather than reported as a failure.
    for _ in range(5):
        result = _run_unprivileged(_processes_of_the_test_user() + headroom)
        if result["error"] is not None:
            break
    assert result["error"] == 11  # EAGAIN
    assert 0 < result["made"] < 300  # it forked some, and the kernel stopped it long before the 300 it tried


def test_without_a_limit_the_same_code_forks_freely():
    result = _run_unprivileged("none")
    assert result == {"made": 300, "error": None}


def test_root_is_not_reported_as_enforced():
    if os.geteuid() == 0:
        assert process_limit_enforceable() is False


def test_the_setting_is_validated():
    ok = dict(timeout_seconds=0, memory_limit_mb=0, cpu_limit_seconds=0, isolate=True, rlimits_supported=True)
    execution_limits.validate_execution_limits(**ok, max_child_processes=256)
    for bad in (-1, 1.5, True):
        with pytest.raises(ValueError, match="MAX_CHILD_PROCESSES"):
            execution_limits.validate_execution_limits(**ok, max_child_processes=bad)
    with pytest.raises(ValueError, match="no effect unless"):
        execution_limits.validate_execution_limits(**{**ok, "isolate": False}, max_child_processes=5)
    with pytest.raises(ValueError, match="not supported"):
        execution_limits.validate_execution_limits(**ok, max_child_processes=5, process_limit_supported=False)


def test_ready_reports_the_limit_and_whether_it_binds(tmp_path, monkeypatch):
    monkeypatch.delenv("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", raising=False)  # the subprocess below sees none either
    from fastapi.testclient import TestClient

    from backend.compiler import compile_notebook_to_api

    nb = tmp_path / "n.ipynb"
    nb.write_text(json.dumps({"cells": [{"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [],
                                         "source": "def f():\n    return 1\n"}], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}))
    (tmp_path / "pkg_np").mkdir()
    compile_notebook_to_api(str(nb), str(tmp_path / "pkg_np" / "app.py"))
    code = ("import sys, json; sys.path.insert(0, sys.argv[1]); from fastapi.testclient import TestClient; "
            "import pkg_np.app as m; print('R' + json.dumps(TestClient(m.app).get('/ready', headers={'X-API-Key': 'k'}).json()['isolation']['max_child_processes']))")
    env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEBOOK_API_")}
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True, env={**env, "NOTEBOOK_API_KEY": "k", "NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS": "0"}, timeout=120)
    reported = json.loads(next(ln for ln in done.stdout.splitlines() if ln.startswith("R"))[1:])
    assert reported == {"configured": 256, "enforced": process_limit_will_bind()}
    assert TestClient is not None


_HIDDEN_SCRIPT = textwrap.dedent("""
    import json, os, sys, threading
    sys.path.insert(0, %r)
    from backend.runtime import isolated_execution as ie

    real = ie._uid_task_count
    helpers = [threading.Event() for _ in range(300)]  # tasks of the same user...
    if os.fork() == 0:
        stop = threading.Event()
        for _ in helpers:
            threading.Thread(target=stop.wait, args=(60,), daemon=True).start()
        print("STARTED", flush=True)
        sys.stdin.read()
        os._exit(0)
    sys.stdin.readline()
    ie._uid_task_count = lambda: real() - 301  # ...that /proc does not show, as for a container on its host

    def threads():
        done = []
        started = [threading.Thread(target=done.append, args=(1,)) for _ in range(8)]
        [t.start() for t in started]; [t.join() for t in started]
        return len(done)

    def bomb():
        import time
        made = 0
        for _ in range(900):
            try:
                pid = os.fork()
            except OSError:
                break
            if pid == 0:
                time.sleep(30)
                os._exit(0)
            made += 1
        return made

    results = []
    for call in (threads, bomb):
        try:
            results.append(ie.run_isolated(call, timeout=60, max_child_processes=100))
        except Exception as exc:  # reported, not raised: the helper process above keeps the output open
            results.append(repr(exc))
    print("RESULT" + json.dumps(results), flush=True)
""" % ROOT)


def test_tasks_of_the_same_user_that_proc_does_not_show_do_not_use_up_the_allowance():
    """In a container the kernel also counts what the same uid runs on the host. The limit was based on /proc alone, so on a
    desktop whose user is uid 1000, as the image's is, a call could not start a single thread."""
    kwargs = {}
    if os.geteuid() == 0:
        kwargs["preexec_fn"] = lambda: (os.setgroups([]), os.setgid(65533), os.setuid(65533))
    child = subprocess.Popen([getattr(sys, "_base_executable", sys.executable), "-c", _HIDDEN_SCRIPT], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, **kwargs,
                             # no namespaces, as Docker's default profile: inside one the kernel counts only its own tasks
                             env={"PATH": os.environ.get("PATH", ""), "HOME": "/nonexistent", "NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION": "filter",
                                  "NOTEBOOK_API_ISOLATE_PRIVATE_TMP": "0"})
    first = child.stdout.readline()
    if "STARTED" not in first:
        child.kill()
        pytest.skip("cannot run an unprivileged child here: " + child.communicate()[1][-300:])
    child.stdin.write("go\n")
    child.stdin.flush()
    line = child.stdout.readline()
    child.stdin.close()
    child.wait(timeout=60)
    assert line.startswith("RESULT"), child.stderr.read()[-1500:]
    started, forked = json.loads(line[len("RESULT"):])
    assert started == 8
    assert 0 < forked < 300  # and a fork bomb is still stopped near the 100 it was allowed, not at the 900 it tried
