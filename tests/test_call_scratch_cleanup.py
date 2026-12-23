"""Temporary files an isolated call creates are removed however the call ends."""
import glob
import os
import tempfile

import pytest

from backend.runtime.isolated_execution import IsolatedExecutionError, run_isolated


def _make_file_then(how):
    def call():
        folder = tempfile.mkdtemp(prefix="n2a-probe-")
        with open(os.path.join(folder, "data"), "w") as handle:
            handle.write("x" * 1000)
        if how == "fail":
            raise RuntimeError("boom")
        if how == "exit":
            os._exit(3)
        return folder
    return call


def _leftovers():
    return glob.glob(os.path.join(tempfile.gettempdir(), "n2a-call-*"))


@pytest.fixture(autouse=True)
def _private_tempdir(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))


@pytest.mark.parametrize("how", ["ok", "fail", "exit"])
def test_scratch_directory_is_removed(how):
    before = set(_leftovers())
    if how == "ok":
        folder = run_isolated(_make_file_then(how))
        assert folder.startswith(tempfile.gettempdir()) and "n2a-call-" in folder
        assert not os.path.exists(folder)
    else:
        with pytest.raises(IsolatedExecutionError):
            run_isolated(_make_file_then(how))
    assert set(_leftovers()) == before


def test_repeated_failures_leave_nothing_behind():
    before = set(_leftovers())
    for _ in range(5):
        with pytest.raises(IsolatedExecutionError):
            run_isolated(_make_file_then("fail"))
    assert set(_leftovers()) == before


def test_timeout_removes_the_scratch_directory():
    import time

    def slow():
        open(os.path.join(tempfile.gettempdir(), "marker"), "w").write("1")
        time.sleep(30)

    before = set(_leftovers())
    with pytest.raises(IsolatedExecutionError):
        run_isolated(slow, timeout=1)
    assert set(_leftovers()) == before
