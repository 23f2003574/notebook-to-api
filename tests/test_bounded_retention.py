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


def test_logging_middleware_entries_are_bounded(monkeypatch):
    from backend.gateway.middleware import LoggingMiddleware

    monkeypatch.setenv("NOTEBOOK_API_GATEWAY_MIDDLEWARE_LOG_MAX", "6")
    log = LoggingMiddleware()
    for number in range(100):
        log.entries.append({"phase": "before", "n": number})
    assert len(log.entries) == 6 and log.entries[-1]["n"] == 99


def test_cluster_analytics_records_are_bounded(monkeypatch):
    from backend.cluster.cluster_analytics import ClusterAnalyticsService

    monkeypatch.setenv("NOTEBOOK_API_CLUSTER_ANALYTICS_MAX", "4")
    service = ClusterAnalyticsService()
    for number in range(30):
        service.record("cap", worker_count=1, active_jobs=number, queue_depth=0)
    records = service.list_records("cap")
    assert len(records) == 4 and records[-1].active_jobs == 29


def test_fault_tolerance_plans_are_bounded(monkeypatch):
    from backend.cluster.fault_tolerance import FaultToleranceManager

    monkeypatch.setenv("NOTEBOOK_API_CLUSTER_HISTORY_MAX", "3")
    service = FaultToleranceManager(None, None, None, None)
    for number in range(20):
        service._plans.append(number)
    assert list(service._plans) == [17, 18, 19]
