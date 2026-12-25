"""A log handler that fails never changes what an isolated call returns, hides the exception it raised, or stops cleanup."""
import logging
import os
import tempfile

import pytest

from backend.runtime import isolated_execution as iso
from backend.runtime.isolated_execution import IsolatedExecutionError, IsolatedExecutionTimeout, run_isolated


class Broken:
    """A logger whose every level fails, as a full disk or a closed stream can make a real handler fail."""

    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise RuntimeError("log sink down")
        return fail


def _add(a, b):
    return a + b


def _boom():
    raise ValueError("notebook failed")


def _leave_a_temp_file():
    handle, path = tempfile.mkstemp(prefix="n2a-test-stray-")
    os.close(handle)
    return path


def _sleep_forever():
    import time
    time.sleep(60)


@pytest.fixture
def broken_log(monkeypatch):
    monkeypatch.setattr(iso, "_LOG", Broken())


def test_the_helper_swallows_a_failing_handler_and_normal_logging_still_works(monkeypatch, caplog):
    monkeypatch.setattr(iso, "_LOG", Broken())
    iso._log_safely("warning", "never raises %s", "x")
    monkeypatch.setattr(iso, "_LOG", logging.getLogger("uvicorn.error"))
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        iso._log_safely("warning", "still logged %s", "y")
    assert "still logged y" in caplog.text


def test_a_successful_call_still_returns_its_result(broken_log):
    assert run_isolated(_add, (1, 2), timeout=30) == 3


def test_cleanup_with_a_failing_handler_does_not_break_the_call(broken_log):
    path = run_isolated(_leave_a_temp_file, timeout=30)
    try:
        assert run_isolated(_add, (2, 3), timeout=30) == 5
    finally:
        if os.path.exists(path):
            os.unlink(path)


def test_the_notebooks_own_exception_is_preserved(broken_log):
    with pytest.raises(IsolatedExecutionError, match="ValueError"):
        run_isolated(_boom, timeout=30)


def test_a_timeout_is_still_reported_and_the_child_is_gone(broken_log):
    with pytest.raises(IsolatedExecutionTimeout):
        run_isolated(_sleep_forever, timeout=0.5)
    assert iso.terminate_active_processes(0.2) == 0
