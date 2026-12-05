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


def test_a_fork_bomb_is_stopped_by_the_kernel_limit():
    result = _run_unprivileged(40)
    assert result["error"] == 11  # EAGAIN
    assert 0 < result["made"] <= 40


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
