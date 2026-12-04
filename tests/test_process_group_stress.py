"""Stress the cleanup of isolated process groups: many calls that finish, time out, are cancelled or crash, each leaving
grandchildren behind, must leave no process, no execution slot and no zombie. The sequence is seeded, and a failure
prints the seed and what was left running so it can be repeated: PG_STRESS_SEED=<n> PG_STRESS_ITERATIONS=<n> pytest."""
import os
import random
import sys
import threading
import time
import uuid

import pytest

from backend.runtime import isolated_execution as ie
from backend.runtime.isolated_execution import IsolatedExecutionCancelled, IsolatedExecutionError, IsolatedExecutionTimeout, run_isolated

pytestmark = pytest.mark.skipif(not (hasattr(os, "killpg") and os.path.isdir("/proc")), reason="needs process groups and /proc")

SEED = int(os.environ.get("PG_STRESS_SEED", "20261204"))
ITERATIONS = int(os.environ.get("PG_STRESS_ITERATIONS", "40"))


# Each level starts the next one (argv: tag, remaining depth) and sleeps; the tag is visible in every command line.
_CHAIN = ("import subprocess,sys,time\n"
          "d=int(sys.argv[2])\n"
          "if d>0: subprocess.Popen([sys.executable,'-c',sys.argv[3],sys.argv[1],str(d-1),sys.argv[3]])\n"
          "time.sleep(60)\n")


def _with_descendants(tag, mode, depth):
    """Start `depth` levels of descendants that sleep and carry `tag` in their command line, then act per `mode`."""
    import subprocess

    code = _CHAIN
    subprocess.Popen([sys.executable, "-c", code, tag, str(depth), code])
    if mode == "hang":
        time.sleep(60)
    if mode == "crash":
        os._exit(7)
    if mode == "raise":
        raise RuntimeError("boom")
    return "ok"


def _tagged(tag):
    found = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/cmdline", "rb") as fh:
                cmd = fh.read()
            with open(f"/proc/{name}/stat") as fh:
                state = fh.read().rsplit(")", 1)[1].split()[0]
        except OSError:
            continue
        if tag.encode() in cmd:
            found.append((int(name), state))
    return found


def _gone(tag, patience=10.0):
    deadline = time.monotonic() + patience
    while time.monotonic() < deadline:
        if not _tagged(tag):
            return True
        time.sleep(0.05)
    return False


def _call(mode, tag, depth, cancel_after=None):
    if mode == "cancel":
        event = threading.Event()
        threading.Timer(cancel_after, event.set).start()
        return run_isolated(_with_descendants, (tag, "hang", depth), timeout=30, cancel_event=event)
    timeout = 1.0 if mode == "timeout" else 20
    inner = "hang" if mode == "timeout" else mode
    return run_isolated(_with_descendants, (tag, inner, depth), timeout=timeout)


EXPECTED = {"ok": None, "raise": IsolatedExecutionError, "crash": IsolatedExecutionError,
            "timeout": IsolatedExecutionTimeout, "cancel": IsolatedExecutionCancelled}


def test_repeated_finish_timeout_cancel_and_crash_leave_nothing_behind():
    rng = random.Random(SEED)
    plan = [(rng.choice(sorted(EXPECTED)), rng.randint(0, 3), round(rng.uniform(0.3, 0.8), 2)) for _ in range(ITERATIONS)]
    tag = f"pgstress-{uuid.uuid4().hex}"
    before = len(ie._ACTIVE)
    for index, (mode, depth, delay) in enumerate(plan):
        run_tag = f"{tag}-{index}"
        expected = EXPECTED[mode]
        context = f"seed={SEED} iteration={index} mode={mode} depth={depth} plan={plan[:index + 1]}"
        if expected is None:
            assert _call(mode, run_tag, depth) == "ok", context
        else:
            with pytest.raises(expected):
                _call(mode, run_tag, depth, delay)
        assert _gone(run_tag), f"descendants survived ({_tagged(run_tag)}): {context}"
        assert len(ie._ACTIVE) == before, f"an execution slot was not released: {context}"
    assert _tagged(tag) == [], f"leftover processes: {_tagged(tag)} seed={SEED}"
    zombies = [p for p in os.listdir("/proc") if p.isdigit() and _is_zombie_child(int(p))]
    assert zombies == [], f"unreaped children of this process: {zombies}"


def _is_zombie_child(pid):
    try:
        with open(f"/proc/{pid}/stat") as fh:
            fields = fh.read().rsplit(")", 1)[1].split()
    except OSError:
        return False
    return fields[0] == "Z" and int(fields[1]) == os.getpid()


def test_slots_are_reclaimed_under_concurrent_failures():
    tag = f"pgconc-{uuid.uuid4().hex}"
    outcomes = []

    def worker(i):
        try:
            run_isolated(_with_descendants, (f"{tag}-{i}", "hang", 2), timeout=0.8)
        except IsolatedExecutionTimeout:
            outcomes.append("timeout")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert outcomes == ["timeout"] * 8
    assert _gone(tag) and ie._ACTIVE == {}
