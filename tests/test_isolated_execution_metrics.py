"""Isolated-call outcomes and queue waits are counted once each, under fixed labels."""
import threading
import time

import pytest

from backend.runtime import isolated_execution as iso


def _delta(before, after):
    return {k: after["outcomes"][k] - before["outcomes"][k] for k in iso.OUTCOMES if after["outcomes"][k] != before["outcomes"][k]}


def _boom():
    raise ValueError("secret-token-123")


def _sleep():
    time.sleep(30)


def test_a_completed_call_counts_once():
    before = iso.execution_metrics()
    assert iso.run_isolated(lambda: 1, timeout=20) == 1
    assert _delta(before, iso.execution_metrics()) == {"completed": 1}


def test_an_error_counts_as_error_and_no_message_is_a_label():
    before = iso.execution_metrics()
    with pytest.raises(iso.IsolatedExecutionError):
        iso.run_isolated(_boom, timeout=20)
    after = iso.execution_metrics()
    assert _delta(before, after) == {"error": 1} and "secret" not in repr(after)


def test_timeout_and_cancel_are_distinct():
    before = iso.execution_metrics()
    with pytest.raises(iso.IsolatedExecutionTimeout):
        iso.run_isolated(_sleep, timeout=0.5)
    event = threading.Event()
    threading.Timer(0.5, event.set).start()
    with pytest.raises(iso.IsolatedExecutionCancelled):
        iso.run_isolated(_sleep, timeout=20, cancel_event=event)
    assert _delta(before, iso.execution_metrics()) == {"timeout": 1, "cancelled": 1}


def test_memory_limit_is_its_own_outcome():
    before = iso.execution_metrics()
    with pytest.raises(iso.IsolatedExecutionError):
        iso.run_isolated(lambda: bytearray(600 * 1024 * 1024), timeout=30, memory_limit_mb=128)
    assert sum(_delta(before, iso.execution_metrics()).values()) == 1


def test_unknown_labels_collapse_to_error_and_failures_never_raise(monkeypatch):
    before = iso.execution_metrics()
    iso._record_outcome("something-new")
    assert _delta(before, iso.execution_metrics()) == {"error": 1}
    monkeypatch.setattr(iso, "_METRICS_LOCK", None)
    iso._record_outcome("completed")  # a broken lock is swallowed
    iso._record_queue_wait(1.0)


def test_queue_wait_and_rejection_are_recorded(monkeypatch):
    monkeypatch.setattr(iso, "sibling_signal_protection", lambda environ=None: "serialized")
    before = iso.execution_metrics()["queue_wait"]
    iso._SIBLING_GATE.acquire()
    threading.Timer(0.3, iso._SIBLING_GATE.release).start()
    assert iso.run_isolated(lambda: 1, timeout=20) == 1
    iso._SIBLING_GATE.acquire()
    with pytest.raises(iso.IsolatedExecutionBusy):
        iso.run_isolated(lambda: 1, timeout=0.2)
    iso._SIBLING_GATE.release()
    after = iso.execution_metrics()["queue_wait"]
    assert after["rejected"] - before["rejected"] == 1 and after["count"] - before["count"] == 2 and after["sum"] - before["sum"] >= 0.45


def test_concurrent_calls_reconcile_with_totals():
    before = iso.execution_metrics()
    threads = [threading.Thread(target=lambda: iso.run_isolated(lambda: 1, timeout=30)) for _ in range(12)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert _delta(before, iso.execution_metrics()) == {"completed": 12}
