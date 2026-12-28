"""The process limit is based on the kernel's own count: here a stand-in kernel that counts a known number of tasks."""
import resource

import pytest

from backend.runtime import isolated_execution as ie


class Kernel:
    """RLIMIT_NPROC as the kernel applies it: a thread starts only while the tasks it counts, the new one included, fit."""

    def __init__(self, monkeypatch, visible, hidden=0, hard=resource.RLIM_INFINITY, broken=False):
        self.visible, self.tasks, self.hard, self.soft, self.broken, self.tries = visible, visible + hidden, hard, hard, broken, 0
        monkeypatch.setattr(resource, "getrlimit", lambda kind: (self.soft, self.hard))
        monkeypatch.setattr(resource, "setrlimit", self.set)
        monkeypatch.setattr(ie, "_can_start_a_thread", self.start)
        monkeypatch.setattr(ie, "_uid_task_count", lambda: visible)
        monkeypatch.setattr(ie, "process_limit_enforceable", lambda: True)

    def set(self, kind, limits):
        assert kind == resource.RLIMIT_NPROC
        soft, hard = limits
        assert self.hard == resource.RLIM_INFINITY or (hard != resource.RLIM_INFINITY and hard <= self.hard and soft <= hard)
        self.soft, self.hard = soft, hard

    def start(self):
        self.tries += 1
        return not self.broken and (self.soft == resource.RLIM_INFINITY or self.tasks + 1 <= self.soft)


def test_nothing_hidden_costs_one_thread_and_leaves_the_limit_exact(monkeypatch):
    kernel = Kernel(monkeypatch, visible=40)
    ie._apply_process_limit(256)
    assert (kernel.soft, kernel.hard, kernel.tries) == (296, 296, 1)


@pytest.mark.parametrize("hidden", [3, 17, 100, 1500, 40_000])
def test_hidden_tasks_do_not_use_up_the_allowance(monkeypatch, hidden):
    kernel = Kernel(monkeypatch, visible=5, hidden=hidden)
    ie._apply_process_limit(256)
    assert 256 <= kernel.soft - kernel.tasks <= 264  # the allowance, and at most the 8 the search may be off by
    assert kernel.tries < 40


def test_the_warm_worker_leaves_room_for_the_hidden_tasks_to_double(monkeypatch):
    kernel = Kernel(monkeypatch, visible=5, hidden=600)
    ie._apply_process_limit(256, long_lived=True)
    assert 856 <= kernel.soft - kernel.tasks <= 872


def test_a_hard_limit_is_never_exceeded(monkeypatch):
    kernel = Kernel(monkeypatch, visible=5, hidden=600, hard=700)
    ie._apply_process_limit(256)
    assert (kernel.soft, kernel.hard) == (700, 700)


@pytest.mark.parametrize("hard", [resource.RLIM_INFINITY, 700])
def test_when_threads_cannot_start_for_another_reason_the_visible_count_is_used(monkeypatch, hard):
    """Out of memory, for example: no limit helps, and the search must end with a limit no looser than it was."""
    kernel = Kernel(monkeypatch, visible=40, hard=hard, broken=True)
    ie._apply_process_limit(256)
    assert (kernel.soft, kernel.hard) == (296, 296)


def test_no_allowance_sets_no_limit(monkeypatch):
    kernel = Kernel(monkeypatch, visible=40)
    ie._apply_process_limit(0)
    assert kernel.tries == 0 and kernel.soft == resource.RLIM_INFINITY


def test_can_start_a_thread(monkeypatch):
    import _thread

    assert ie._can_start_a_thread() is True

    def refuse(*args):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(_thread, "start_new_thread", refuse)
    assert ie._can_start_a_thread() is False


def test_the_text_of_a_worker_killed_by_the_cpu_limit():
    assert ie._explain_cpu_kill("exit codes {SIGXCPU(-24)}").startswith("CPU limit exceeded in a worker process")
    assert ie._explain_cpu_kill("something else") == "something else"


def test_gnu_openmp_is_assumed_when_the_loaded_libraries_cannot_be_read(monkeypatch):
    import builtins

    def refuse(*args, **kwargs):
        raise OSError("no /proc")

    monkeypatch.setattr(builtins, "open", refuse)
    assert ie._gnu_openmp_loaded() is True
