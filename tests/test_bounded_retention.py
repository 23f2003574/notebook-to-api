from backend.plugins.event_system import HookEventSystem
from backend.retention import bounded_log, retention_limit


def test_retention_limit_reads_the_environment(monkeypatch):
    monkeypatch.setenv("X_CAP", "5")
    assert retention_limit("X_CAP") == 5
    monkeypatch.setenv("X_CAP", "nonsense")
    assert retention_limit("X_CAP", 7) == 7
    monkeypatch.setenv("X_CAP", "0")
    assert retention_limit("X_CAP", 7) == 7


def test_the_log_keeps_only_the_newest_entries(monkeypatch):
    monkeypatch.setenv("X_CAP", "3")
    log = bounded_log("X_CAP")
    for number in range(10):
        log.append(number)
    assert list(log) == [7, 8, 9]


def test_plugin_event_log_is_bounded(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_PLUGIN_EVENT_LOG_MAX", "4")
    system = HookEventSystem()
    for number in range(50):
        system.emit("custom", {"n": number})
    assert len(system._event_log) == 4
    assert system._event_log[-1].payload == {"n": 49}


def test_gateway_pending_requests_age_out(monkeypatch):
    from backend.gateway.gateway_analytics import GatewayAnalytics

    monkeypatch.setenv("NOTEBOOK_API_GATEWAY_METRICS_MAX", "5")
    analytics = GatewayAnalytics()
    for _ in range(40):
        analytics.record_request("/r", "GET")  # never answered
    assert len(analytics._pending) == 5
