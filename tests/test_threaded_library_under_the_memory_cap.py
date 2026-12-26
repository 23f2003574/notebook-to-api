"""A library that starts many threads (two dozen here) (CatBoost, XGBoost, OpenMP) must fit under the default address-space cap: each thread
reserves a stack and a malloc arena before it uses any memory, and glibc allows eight arenas per CPU (1 GB on just two), so
a CatBoost notebook died with "can't start new thread" or a failed allocation under the default cap on a two-core laptop."""
import threading
import time

import pytest

from backend.runtime.isolated_execution import IsolatedExecutionError, run_isolated


def _two_dozen_threads_each_allocating():
    ready = threading.Barrier(25)
    kept = []

    def work():
        kept.append([bytearray(2000) for _ in range(50)])
        ready.wait()
        time.sleep(0.2)

    threads = [threading.Thread(target=work) for _ in range(24)]
    for thread in threads:
        thread.start()
    ready.wait()
    for thread in threads:
        thread.join()
    return len(kept)


def test_two_dozen_threads_fit_under_a_small_address_space_headroom(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB", "512")
    assert run_isolated(_two_dozen_threads_each_allocating, timeout=60) == 24


def test_an_unexplained_child_death_names_the_memory_settings():
    import os

    def die():
        os._exit(2)

    with pytest.raises(IsolatedExecutionError) as caught:
        run_isolated(die, timeout=30)
    assert "NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB" in str(caught.value) and "exitcode=2" in str(caught.value)


def test_the_arena_cap_is_requested_from_malloc_and_its_absence_is_reported(monkeypatch):
    import ctypes

    from backend.runtime import isolated_execution as ie

    calls = []

    class FakeLibc:
        def mallopt(self, option, value):
            calls.append((option, value))
            return 1

    monkeypatch.setattr(ctypes, "CDLL", lambda name: FakeLibc())
    assert ie._limit_malloc_arenas(3) is True and calls == [(-8, 3)]  # M_ARENA_MAX

    def refused(name):
        raise OSError("no libc")

    monkeypatch.setattr(ctypes, "CDLL", refused)
    assert ie._limit_malloc_arenas(3) is False

    class NoMallopt:
        pass

    monkeypatch.setattr(ctypes, "CDLL", lambda name: NoMallopt())
    assert ie._limit_malloc_arenas(3) is False  # musl and macOS have no mallopt
