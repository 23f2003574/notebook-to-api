"""A module swapped for a whole test file (a module-scoped fixture) must not leak into the next file: `from backend import
dashboard` then bound the replacement, so its test patched one module and exercised the other. It failed only when the
random order put the two files next to each other."""
import importlib
import sys

import pytest

import backend.dashboard

ORIGINAL = sys.modules["backend.dashboard"]


@pytest.fixture(scope="class")
def swapped():
    sys.modules.pop("backend.dashboard")
    try:
        yield importlib.import_module("backend.dashboard")
    finally:
        sys.modules["backend.dashboard"] = ORIGINAL


class TestSwapped:
    def test_the_replacement_is_used_while_it_is_there(self, swapped):
        assert backend.dashboard is swapped is not ORIGINAL


def test_the_next_test_gets_the_original_back():
    from backend import dashboard

    assert dashboard is ORIGINAL
