"""The call timeout covers the wait for the serialized-call slot: past it the call is refused, nothing is started."""
import threading
import time

import pytest

from backend.runtime import isolated_execution as iso


@pytest.fixture
def serialized(monkeypatch):
    monkeypatch.setattr(iso, "sibling_signal_protection", lambda environ=None: "serialized")
    iso._SIBLING_GATE.acquire()  # held by a "long call"
    yield
    try:
        iso._SIBLING_GATE.release()
    except RuntimeError:
        pass


def test_a_waiting_call_is_refused_at_its_deadline_and_starts_nothing(serialized, monkeypatch):
    started = []
    monkeypatch.setattr(iso, "_run_isolated", lambda *a, **k: started.append(1))
    began = time.monotonic()
    with pytest.raises(iso.IsolatedExecutionBusy) as exc:
        iso.run_isolated(lambda: 1, timeout=1.0)
    assert 0.9 <= time.monotonic() - began < 1.6 and started == [] and exc.value.retry_after == 1
    assert iso._SIBLING_GATE.locked()  # the refused caller released nothing it never took


def test_the_gate_is_usable_after_a_refusal(serialized):
    with pytest.raises(iso.IsolatedExecutionBusy):
        iso.run_isolated(lambda: 1, timeout=0.2)
    iso._SIBLING_GATE.release()
    assert iso.run_isolated(lambda: 7, timeout=20) == 7


def test_the_run_gets_only_the_budget_left_after_queueing(monkeypatch):
    monkeypatch.setattr(iso, "sibling_signal_protection", lambda environ=None: "serialized")
    seen = {}
    monkeypatch.setattr(iso, "_run_isolated", lambda f, a, k, **o: seen.update(o) or "ok")
    iso._SIBLING_GATE.acquire()
    threading.Timer(0.5, iso._SIBLING_GATE.release).start()
    assert iso.run_isolated(lambda: 1, timeout=2.0) == "ok"
    assert 1.0 < seen["timeout"] < 1.6


def test_concurrent_waiters_all_time_out_cleanly(serialized):
    results = []

    def call():
        try:
            iso.run_isolated(lambda: 1, timeout=0.3)
        except iso.IsolatedExecutionBusy:
            results.append("busy")

    threads = [threading.Thread(target=call) for _ in range(8)]
    [t.start() for t in threads]
    [t.join(5) for t in threads]
    assert results == ["busy"] * 8


def test_no_timeout_means_no_deadline(serialized):
    threading.Timer(0.3, iso._SIBLING_GATE.release).start()
    assert iso.run_isolated(lambda: 3, timeout=None) == 3


def test_generated_app_maps_busy_to_503_with_retry_after():
    from backend.generator import api_generator
    import inspect
    src = inspect.getsource(api_generator)
    assert "except IsolatedExecutionBusy" in src and "'Retry-After': str(exc.retry_after)" in src
