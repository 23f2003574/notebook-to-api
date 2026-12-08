"""Where the signal boundary cannot separate concurrent calls (seccomp fallback, non-root server), calls run one at a time."""
import os
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from backend.runtime import isolated_execution as ie

REPRODUCTION = textwrap.dedent('''
    import os, signal, sys, tempfile, threading, time
    sys.path.insert(0, %r)
    from backend.runtime import isolated_execution as ie
    os.environ["NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION"] = "filter"
    os.environ["NOTEBOOK_API_ISOLATE_REQUIRE_SIGNAL_ISOLATION"] = "1"
    d = tempfile.mkdtemp(); os.chmod(d, 0o777)
    if os.geteuid() == 0:
        os.setgid(1000); os.setuid(1000)
    path = os.path.join(d, "pid")
    def victim(path):
        open(path, "w").write(str(os.getpid()))
        time.sleep(2)
        return "survived"
    def attacker(path):
        for _ in range(100):
            if os.path.exists(path) and open(path).read().strip():
                break
            time.sleep(0.05)
        try:
            os.kill(int(open(path).read()), signal.SIGKILL)
            return "killed"
        except OSError:
            return "blocked"
    res = {}
    def run_victim():
        try:
            res["v"] = ie.run_isolated(victim, args=(path,), timeout=30)
        except Exception as exc:
            res["v"] = "died: %%s" %% exc
    t = threading.Thread(target=run_victim); t.start()
    time.sleep(0.5)
    a = ie.run_isolated(attacker, args=(path,), timeout=30)
    t.join()
    status = ie.signal_isolation_status(force=True)
    print(res["v"], a, status["protects_sibling_calls"], status["sibling_protection"])
''') % os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_a_call_cannot_kill_its_concurrent_sibling_under_the_seccomp_fallback():
    env = {k: v for k, v in os.environ.items() if k != "NOTEBOOK_API_ISOLATE_ALLOW_SIBLING_SIGNALS"}
    out = subprocess.run([sys.executable, "-c", REPRODUCTION], capture_output=True, text=True, timeout=120, env=env)
    assert out.returncode == 0, out.stderr
    victim, attacker, protects, how = out.stdout.split()[-4:]
    assert victim == "survived" and attacker == "blocked"
    assert protects == "False" and how == "serialized"  # honest: siblings are not separated, so they are not concurrent


@pytest.fixture(autouse=True)
def _default_policy(monkeypatch):
    monkeypatch.delenv("NOTEBOOK_API_ISOLATE_ALLOW_SIBLING_SIGNALS", raising=False)  # the suite accepts it; these test the default


def _fake_status(monkeypatch, protects, root=False):
    monkeypatch.setattr(ie, "signal_isolation_status", lambda *a, **k: {"protects_sibling_calls": protects})
    monkeypatch.setattr(ie, "can_drop_privileges", lambda *a, **k: root)


def _peak_concurrency(n=4):
    live, peak, lock = [0], [0], threading.Lock()

    def work():
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        time.sleep(0.15)
        with lock:
            live[0] -= 1

    real = ie._run_isolated
    try:
        ie._run_isolated = lambda func, args, kwargs, **o: work()
        threads = [threading.Thread(target=lambda: ie.run_isolated(print)) for _ in range(n)]
        [t.start() for t in threads]
        [t.join() for t in threads]
    finally:
        ie._run_isolated = real
    return peak[0]


def test_calls_are_serialized_when_siblings_are_not_separated(monkeypatch):
    _fake_status(monkeypatch, protects=False)
    assert ie.sibling_signal_protection({}) == "serialized"
    assert _peak_concurrency() == 1


@pytest.mark.parametrize("protects,root,expected", [(True, False, "namespace"), (False, True, "per_call_user")])
def test_calls_stay_concurrent_where_a_real_boundary_exists(monkeypatch, protects, root, expected):
    _fake_status(monkeypatch, protects=protects, root=root)
    assert ie.sibling_signal_protection({}) == expected
    assert _peak_concurrency() > 1


def test_opting_out_of_signal_isolation_does_not_serialize(monkeypatch):
    _fake_status(monkeypatch, protects=False)
    assert ie.sibling_signal_protection({"NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION": "0"}) == "none"


def test_waiting_for_the_slot_honours_cancellation(monkeypatch):
    _fake_status(monkeypatch, protects=False)
    event = threading.Event()
    ie._SIBLING_GATE.acquire()
    try:
        threading.Timer(0.2, event.set).start()
        with pytest.raises(ie.IsolatedExecutionCancelled):
            ie.run_isolated(print, cancel_event=event)
    finally:
        ie._SIBLING_GATE.release()


def test_ordinary_isolated_calls_and_timeouts_still_work():
    assert ie.run_isolated(os.getpid) != os.getpid()
    with pytest.raises(ie.IsolatedExecutionTimeout):
        ie.run_isolated(time.sleep, (5,), timeout=0.5)


def test_accepting_sibling_signals_is_explicit_and_runs_concurrently(monkeypatch):
    _fake_status(monkeypatch, protects=False)
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_ALLOW_SIBLING_SIGNALS", "1")
    assert ie.sibling_signal_protection() == "accepted"
    assert _peak_concurrency() > 1
