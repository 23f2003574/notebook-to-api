"""Without per-call users (a non-root server, as in the Docker image), a fixed /tmp entry one isolated call leaves
behind is gone before the next call; entries that existed before, and what is made inside them, are left alone.

Each scenario runs in a fresh interpreter, the way a server process starts: an earlier test in the same worker may
have left process-wide sandbox state behind."""
import json
import os
import subprocess
import sys
import textwrap
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

PRELUDE = """
import json, os, threading, time
from backend.runtime.isolated_execution import IsolatedExecutionError, private_temp_available, run_isolated
P = {path!r}
def write(then=None):
    def call():
        with open(P, "w") as handle:
            handle.write("secret-from-an-earlier-call")
        if then == "fail":
            raise RuntimeError("boom")
        if then == "hang":
            time.sleep(30)
        return True
    return call
def read():
    return open(P).read() if os.path.exists(P) else None
out = {{}}
"""


def _scenario(body, path):
    script = textwrap.dedent(PRELUDE.format(path=path)) + textwrap.dedent(body) + "\nprint(json.dumps(out))\n"
    # a clean environment: a service store configured under /tmp (as the test suite's own fixtures do) is hidden from
    # notebook code, which on its own stops new entries being created directly in /tmp
    env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/root"), "PYTHONPATH": str(ROOT),
           "NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES": "0"}
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, cwd=ROOT, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.fixture
def path():
    found = f"/tmp/n2a-fixed-{uuid.uuid4().hex}"
    yield found
    for leftover in (found, found + "-other", found + "-made"):
        if os.path.isdir(leftover):
            import shutil

            shutil.rmtree(leftover, ignore_errors=True)
        elif os.path.lexists(leftover):
            os.unlink(leftover)


@pytest.mark.parametrize("ending", ["ok", "fail", "hang"])
def test_a_later_call_cannot_read_what_an_earlier_call_left(path, ending):
    out = _scenario(f"""
        try:
            run_isolated(write({ending!r} if {ending!r} != "ok" else None), timeout=2 if {ending!r} == "hang" else None)
        except IsolatedExecutionError:
            pass
        out["next_call_reads"] = run_isolated(read)
        out["left_on_disk"] = os.path.exists(P)
    """, path)
    assert out == {"next_call_reads": None, "left_on_disk": False}


def test_files_that_existed_before_the_call_survive(path):
    Path(path).write_text("operator data")
    out = _scenario("""
        out["seen"] = run_isolated(read)
        run_isolated(lambda: open(P + "-other", "w").write("x"))
        out["kept"] = open(P).read()
        out["other_left"] = os.path.exists(P + "-other")
    """, path)
    assert out == {"seen": "operator data", "kept": "operator data", "other_left": False}


def test_a_call_still_running_keeps_its_files_until_it_ends(path):
    out = _scenario("""
        def long_call():
            with open(P, "w") as handle:
                handle.write("in use")
            time.sleep(1.5)
            return open(P).read()
        result = {}
        worker = threading.Thread(target=lambda: result.setdefault("value", run_isolated(long_call)))
        worker.start()
        time.sleep(0.5)
        run_isolated(lambda: open(P + "-other", "w").write("x"))  # a short call that ends while the long one runs
        worker.join(30)
        out["long_call_read"] = result.get("value")
        out["left_on_disk"] = os.path.exists(P)
    """, path)
    assert out == {"long_call_read": "in use", "left_on_disk": False}


def test_only_new_top_level_entries_go(path):
    os.mkdir(path)
    Path(path + "-other").write_text("another process wrote this while the call ran")
    out = _scenario("""
        def call():
            os.makedirs(os.path.join(P, "new", "deep"))
            os.close(os.open(os.path.join(P, "flag"), os.O_CREAT | os.O_WRONLY, 0o600))
            os.mkdir(P + "-made")
            return sorted(os.listdir(P))
        out["made"] = run_isolated(call)
    """, path)
    # a folder that already existed is someone's on purpose: what is made inside it stays; new top-level entries go
    assert out["made"] == ["flag", "new"] and sorted(os.listdir(path)) == ["flag", "new"]
    assert not os.path.exists(path + "-made") and os.path.exists(path + "-other")


SUBPROCESS = """
def shell(command):
    def call():
        import subprocess
        subprocess.run(["sh", "-c", command], check=True)
        return True
    return call
"""


@pytest.mark.parametrize("ending", ["ok", "fail", "hang"])
def test_a_file_a_subprocess_wrote_does_not_reach_the_next_call(path, ending):
    tail = {"ok": "", "fail": "; exit 3", "hang": "; sleep 30"}[ending]
    out = _scenario(SUBPROCESS + textwrap.dedent(f"""
        out["private"] = private_temp_available()
        try:
            run_isolated(shell("echo secret > {path}; echo x > /var/tmp/$(basename {path})" + {tail!r}), timeout=3)
        except Exception:
            pass
        out["next_call_reads"] = run_isolated(read)
        out["left_on_disk"] = os.path.exists(P) or os.path.exists("/var/tmp/" + os.path.basename(P))
    """), path)
    if not out["private"]:
        pytest.skip("this host allows no private /tmp (no mount or user namespace): only Python-level writes are removed")
    assert out == {"private": True, "next_call_reads": None, "left_on_disk": False}


def test_concurrent_calls_see_existing_files_but_not_each_other(path):
    Path(path).write_text("operator data")
    out = _scenario(SUBPROCESS + textwrap.dedent("""
        out["private"] = private_temp_available()
        def long_call():
            import subprocess
            subprocess.run(["sh", "-c", f"echo mine > {P}-other"], check=True)
            time.sleep(1.5)
            return open(P + "-other").read(), open(P).read()
        result = {}
        worker = threading.Thread(target=lambda: result.setdefault("value", run_isolated(long_call)))
        worker.start()
        time.sleep(0.5)
        out["other_call_sees"] = run_isolated(lambda: os.path.exists(P + "-other"))
        worker.join(30)
        out["long_call_read"] = list(result.get("value") or [])
        out["kept"] = open(P).read()
    """), path)
    if not out["private"]:
        pytest.skip("this host allows no private /tmp (no mount or user namespace)")
    assert out == {"private": True, "other_call_sees": False, "long_call_read": ["mine\n", "operator data"], "kept": "operator data"}
    assert not os.path.exists(path + "-other")


@pytest.fixture
def shm_path():
    found = f"/dev/shm/n2a-shm-{uuid.uuid4().hex}"
    yield found
    for leftover in (found, found + "-other"):
        if os.path.lexists(leftover):
            os.unlink(leftover)


@pytest.mark.skipif(not os.path.isdir("/dev/shm"), reason="no /dev/shm on this host")
@pytest.mark.parametrize("writer", ["python", "subprocess"])
def test_dev_shm_is_private_to_each_call(shm_path, writer):
    out = _scenario(SUBPROCESS + textwrap.dedent(f"""
        out["private"] = private_temp_available()
        Q = {shm_path!r}
        def py_write():
            open(Q, "w").write("secret")
            return True
        run_isolated(py_write if {writer!r} == "python" else shell("echo secret > " + Q))
        out["next_call_reads"] = run_isolated(lambda: os.path.exists(Q))
        out["left_on_host"] = os.path.exists(Q)
        def long_call():
            open(Q + "-other", "w").write("mine")
            time.sleep(1.5)
            return open(Q + "-other").read()
        result = {{}}
        worker = threading.Thread(target=lambda: result.setdefault("value", run_isolated(long_call)))
        worker.start()
        time.sleep(0.5)
        out["concurrent_call_sees"] = run_isolated(lambda: os.path.exists(Q + "-other"))
        worker.join(30)
        out["own_file_readable"] = result.get("value")
    """), shm_path)
    if not out["private"]:
        pytest.skip("this host allows no private mounts: /dev/shm falls back to the journal (see the journal test)")
    assert out == {"private": True, "next_call_reads": False, "left_on_host": False,
                   "concurrent_call_sees": False, "own_file_readable": "mine"}
    assert not os.path.exists(shm_path + "-other")


@pytest.mark.skipif(not os.path.isdir("/dev/shm"), reason="no /dev/shm on this host")
def test_multiprocessing_still_works_with_a_private_dev_shm():
    out = _scenario(textwrap.dedent("""
        def use_shared_memory():
            import multiprocessing
            from multiprocessing import shared_memory
            lock = multiprocessing.Lock()
            with lock:
                block = shared_memory.SharedMemory(create=True, size=16)
                block.buf[:5] = b"hello"
                copy = bytes(block.buf[:5])
                block.close()
                block.unlink()
            return copy.decode()
        out["value"] = run_isolated(use_shared_memory)
    """), "/tmp/unused")
    assert out == {"value": "hello"}


@pytest.mark.skipif(not os.path.isdir("/dev/shm"), reason="no /dev/shm on this host")
def test_without_private_mounts_the_journal_still_clears_dev_shm(shm_path):
    out = _scenario(textwrap.dedent(f"""
        os.environ["NOTEBOOK_API_ISOLATE_PRIVATE_TMP"] = "0"
        Q = {shm_path!r}
        def py_write():
            open(Q, "w").write("secret")
            return True
        run_isolated(py_write)
        out["next_call_reads"] = run_isolated(lambda: os.path.exists(Q))
        out["left_on_host"] = os.path.exists(Q)
    """), shm_path)
    assert out == {"next_call_reads": False, "left_on_host": False}


@pytest.mark.parametrize("ending", ["ok", "fail", "hang", "nested"])
def test_journal_mode_removes_what_a_subprocess_left_in_shared_temp(path, ending):
    """Without private temp roots, a shell's file in /tmp or /var/tmp (invisible to the Python-level journal) is
    removed after the call however it ended, while files that existed before the call stay."""
    tail = {"ok": "", "fail": "; exit 3", "hang": "; sleep 30", "nested": ""}[ending]
    write = f"echo secret > {path}; mkdir {path}-made; echo x > {path}-made/f; echo x > /var/tmp/{os.path.basename(path)}"
    if ending == "nested":
        import shlex

        write = "sh -c " + shlex.quote("sh -c " + shlex.quote(write))
    out = _scenario(SUBPROCESS + textwrap.dedent(f"""
        os.environ["NOTEBOOK_API_ISOLATE_PRIVATE_TMP"] = "0"
        open(P + "-other", "w").write("unrelated, from before the call")
        try:
            run_isolated(shell({write!r} + {tail!r}), timeout=3)
        except Exception:
            pass
        out["next_call_reads"] = run_isolated(read)
        out["left"] = [os.path.exists(x) for x in (P, P + "-made", "/var/tmp/" + os.path.basename(P))]
        out["unrelated_kept"] = os.path.exists(P + "-other")
    """), path)
    assert out == {"next_call_reads": None, "left": [False, False, False], "unrelated_kept": True}


def test_journal_mode_keeps_what_other_processes_create_meanwhile(path):
    """Other processes of the same user (another worker, the server itself) create /tmp entries while a call runs:
    only what the call's own programs named goes, also while another call overlaps; the rest stays and is counted."""
    out = _scenario(SUBPROCESS + textwrap.dedent(f"""
        os.environ["NOTEBOOK_API_ISOLATE_PRIVATE_TMP"] = "0"
        from backend.runtime import isolated_execution as ie

        def meanwhile():
            time.sleep(0.5)
            open(P + "-other", "w").write("another process's file, made during the call")
            return True

        t = threading.Thread(target=meanwhile)
        t.start()
        run_isolated(shell("echo mine > {path}; sleep 1.5"), timeout=10)
        t.join()
        out["own_removed"] = not os.path.exists(P)
        out["others_kept"] = os.path.exists(P + "-other")
        out["counted"] = ie._UNATTRIBUTED_TEMP_ENTRIES[0] >= 1
        os.unlink(P + "-other")
        slow = threading.Thread(target=lambda: run_isolated(shell("sleep 2"), timeout=10))
        slow.start()
        time.sleep(0.5)
        run_isolated(shell("echo shared > {path}"), timeout=10)
        out["named_removed_while_another_call_runs"] = not os.path.exists(P)
        slow.join()
    """), path)
    assert out == {"own_removed": True, "others_kept": True, "counted": True, "named_removed_while_another_call_runs": True}
