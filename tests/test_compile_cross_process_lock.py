"""Compiles into one output directory are serialized across processes, not only across threads."""
import ast
import json
import multiprocessing as mp
import os
import signal
import sys

import pytest

from backend import compiler

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="uses the fork start method")
CTX = mp.get_context("fork")


def _notebook(path, body):
    cells = [body]
    nb = {"cells": [{"cell_type": "code", "metadata": {}, "source": s, "outputs": [], "execution_count": None} for s in cells],
          "metadata": {}, "nbformat": 4, "nbformat_minor": 5}
    path.write_text(json.dumps(nb))
    return str(path)


def _compile(barrier, notebook, out, results, index):
    barrier.wait(30)
    try:
        compiler.compile_notebook(notebook, out)
        results[index] = 0
    except BaseException as exc:  # noqa: BLE001 - report every failure to the parent
        results[index] = f"{type(exc).__name__}: {exc}"[:200]


def _run(jobs):
    barrier = CTX.Barrier(len(jobs))
    results = CTX.Manager().dict()
    procs = [CTX.Process(target=_compile, args=(barrier, nb, out, results, i)) for i, (nb, out) in enumerate(jobs)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(240)
        assert proc.exitcode == 0
    return [results[i] for i in range(len(jobs))]


def _consistent(out):
    source = (out / "app.py").read_text()
    ast.parse(source)
    assert (out / ".compile_metadata.json").exists()
    return source


def test_six_processes_compiling_one_directory_all_succeed(tmp_path):
    nb = _notebook(tmp_path / "a.ipynb", "def alpha(x: int):\n    return x\n")
    out = tmp_path / "out"
    assert _run([(nb, str(out))] * 6) == [0] * 6
    assert "alpha" in _consistent(out)


def test_two_different_notebooks_into_one_directory_both_succeed(tmp_path):
    a = _notebook(tmp_path / "a.ipynb", "def alpha(x: int):\n    return x\n")
    b = _notebook(tmp_path / "b.ipynb", "def beta(x: int):\n    return x\n")
    out = tmp_path / "out"
    assert _run([(a, str(out)), (b, str(out)), (a, str(out)), (b, str(out))]) == [0] * 4
    source = _consistent(out)
    assert ("alpha" in source) != ("beta" in source)  # one complete notebook's output, never a mix


def test_independent_directories_compile_concurrently(tmp_path):
    nb = _notebook(tmp_path / "a.ipynb", "def alpha(x: int):\n    return x\n")
    outs = [tmp_path / f"o{i}" for i in range(4)]
    assert _run([(nb, str(o)) for o in outs]) == [0] * 4
    for out in outs:
        _consistent(out)


def test_recompiling_into_an_existing_output_directory_still_works(tmp_path):
    nb = _notebook(tmp_path / "a.ipynb", "def alpha(x: int):\n    return x\n")
    out = tmp_path / "out"
    compiler.compile_notebook(nb, str(out))
    assert _run([(nb, str(out))] * 3) == [0] * 3
    _consistent(out)


def _hold(out, ready):
    with compiler._output_dir_process_lock(str(out)):
        ready.set()
        signal.pause()


def test_a_killed_holder_does_not_leave_a_stale_lock(tmp_path):
    nb = _notebook(tmp_path / "a.ipynb", "def alpha(x: int):\n    return x\n")
    out = tmp_path / "out"
    ready = CTX.Event()
    holder = CTX.Process(target=_hold, args=(out, ready))
    holder.start()
    assert ready.wait(30)
    holder.kill()
    holder.join(30)
    assert _run([(nb, str(out))]) == [0]
    _consistent(out)


def test_a_held_lock_blocks_only_its_own_directory(tmp_path):
    nb = _notebook(tmp_path / "a.ipynb", "def alpha(x: int):\n    return x\n")
    held, other = tmp_path / "held", tmp_path / "other"
    ready = CTX.Event()
    holder = CTX.Process(target=_hold, args=(held, ready))
    holder.start()
    try:
        assert ready.wait(30)
        assert _run([(nb, str(other))]) == [0]  # not blocked by the unrelated directory's lock
        blocked = CTX.Process(target=_compile, args=(CTX.Barrier(1), nb, str(held), CTX.Manager().dict(), 0))
        blocked.start()
        blocked.join(3)
        assert blocked.is_alive()  # still waiting on the held directory
        blocked.kill()
        blocked.join(30)
    finally:
        holder.kill()
        holder.join(30)


def test_the_lock_is_not_a_generated_artefact(tmp_path):
    nb = _notebook(tmp_path / "a.ipynb", "def alpha(x: int):\n    return x\n")
    out = tmp_path / "out"
    compiler.compile_notebook(nb, str(out))
    assert not [n for n in os.listdir(out) if n.endswith(".lock")]


def test_unusable_lock_directory_does_not_fail_the_compile(tmp_path, monkeypatch):
    from backend import compiler

    def refuse(*args, **kwargs):
        raise PermissionError("lock folder belongs to another user")

    monkeypatch.setattr(compiler.os, "makedirs", refuse)
    ran = []
    with compiler._output_dir_process_lock(str(tmp_path / "out")):
        ran.append(True)
    assert ran == [True]
