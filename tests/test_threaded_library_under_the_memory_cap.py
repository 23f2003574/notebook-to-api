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
