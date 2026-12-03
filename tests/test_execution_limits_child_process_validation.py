import pytest

from backend.runtime.execution_limits import validate_execution_limits

BASE = dict(timeout_seconds=0, memory_limit_mb=0, cpu_limit_seconds=0, isolate=True, rlimits_supported=True)


@pytest.mark.parametrize("kwargs, message", [
    ({"max_child_processes": True}, "whole number"),
    ({"max_child_processes": -1}, "whole number"),
    ({"max_child_processes": 1.5}, "whole number"),
    ({"max_child_processes": "x"}, "whole number"),
    ({"max_child_processes": 5, "isolate": False}, "no effect"),
    ({"max_child_processes": 5, "process_limit_supported": False}, "not supported"),
    ({"max_child_processes": 5, "rlimits_supported": False}, "not supported"),
])
def test_invalid_child_process_limits_are_refused(kwargs, message):
    with pytest.raises(ValueError, match=message):
        validate_execution_limits(**{**BASE, **kwargs})


def test_a_valid_child_process_limit_is_accepted():
    validate_execution_limits(**BASE, max_child_processes=256)
    validate_execution_limits(**{**BASE, "isolate": False})


def test_process_limit_support_reflects_proc_and_platform_problems_are_described(monkeypatch):
    import os

    from backend.runtime import execution_limits as limits

    assert limits.process_limit_supported() is os.path.isdir("/proc/self")
    monkeypatch.setattr(os.path, "isdir", lambda p: False)
    assert limits.process_limit_supported() is False
    assert limits.isolation_platform_problem(start_methods=["spawn"], has_killpg=False) == (
        'this platform lacks the "fork" process start method and process groups (os.killpg)')
    assert limits.isolation_platform_problem(start_methods=["fork"], has_killpg=True) is None


@pytest.mark.parametrize("kwargs, message", [
    ({"timeout_seconds": -1}, "finite number"),
    ({"max_file_mb": -1}, "finite number"),
    ({"max_file_mb": 5, "isolate": False}, "no effect"),
    ({"max_open_files": 100, "rlimits_supported": False}, "not supported"),
    ({"isolation_problem": "this platform lacks fork"}, "not supported here"),
    ({"max_processes": 3, "isolate": False}, "no effect"),
    ({"memory_limit_mb": 1}, "at least"),
])
def test_other_invalid_limits_are_refused(kwargs, message):
    with pytest.raises(ValueError, match=message):
        validate_execution_limits(**{**BASE, **kwargs})
