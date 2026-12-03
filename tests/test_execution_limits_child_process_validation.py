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
