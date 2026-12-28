"""With the warm worker on, joblib's workers started by the notebook's setup stayed in the worker's session, and the
server killed them after a call: joblib then printed tracebacks from its pool's manager thread."""
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from backend.runtime import isolated_execution

ROOT = Path(__file__).resolve().parent.parent


class _Executor:
    def __init__(self):
        self.shut_down = False

    def shutdown(self, wait=True):
        self.shut_down = wait


def test_shut_down_joblib_pool_stops_a_kept_pool(monkeypatch):
    module = type(sys)("joblib.externals.loky.reusable_executor")
    module._executor = _Executor()
    monkeypatch.setitem(sys.modules, module.__name__, module)

    isolated_execution._shut_down_joblib_pool()

    assert module._executor.shut_down


def test_a_pool_that_cannot_be_shut_down_does_not_stop_the_worker(monkeypatch, capsys):
    class Broken:
        def shutdown(self, wait=True):
            raise RuntimeError("stuck")

    module = type(sys)("joblib.externals.loky.reusable_executor")
    module._executor = Broken()
    monkeypatch.setitem(sys.modules, module.__name__, module)

    isolated_execution._shut_down_joblib_pool()

    assert "stuck" in capsys.readouterr().err


def test_shut_down_joblib_pool_stops_real_workers():
    """In a process of its own: a joblib pool left in the test process broke the warm workers forked by later tests."""
    if importlib.util.find_spec("joblib") is None:  # not imported here: that sets an environment variable
        pytest.skip("needs joblib")
    script = """
from joblib import Parallel, delayed
from joblib.externals.loky import reusable_executor
from backend.runtime import isolated_execution

assert Parallel(n_jobs=2)(delayed(abs)(n) for n in (-1, -2)) == [1, 2]
executor = reusable_executor._executor
isolated_execution._shut_down_joblib_pool()
assert executor._flags.shutdown
assert Parallel(n_jobs=2)(delayed(abs)(n) for n in (-3, -4)) == [3, 4]
"""
    done = subprocess.run([sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=120)

    assert done.returncode == 0, done.stderr
