"""Failed-authentication counters and security log events for the management dashboard.

The dashboard's middleware records here; GET /api/metrics/prometheus exposes the totals.
Only counts, a client address and a reason are kept -- never the key that was tried.
"""
import json
import logging
import threading

_LOCK = threading.Lock()
_TOTALS = {"failures": 0, "throttled": 0, "lockouts": 0, "denied": 0, "expired_keys": 0}


def reset():
    with _LOCK:
        for key in _TOTALS:
            _TOTALS[key] = 0


def totals():
    with _LOCK:
        return dict(_TOTALS)


def _log(event, client, **fields):
    logging.getLogger("uvicorn.error").warning(
        "security_event %s", json.dumps({"event": event, "service": "dashboard", "client": client, **fields}, sort_keys=True)
    )


def record_failure(client, reason, window_count, limit):
    """One rejected key. `window_count` is this client's failures in the current window (0 when the
    throttle is off) and `limit` the configured maximum; logs the first failure of a window and the
    moment the client is locked out."""
    with _LOCK:
        _TOTALS["failures"] += 1
        if reason == "expired_key":
            _TOTALS["expired_keys"] += 1
        if limit > 0 and window_count == limit:
            _TOTALS["lockouts"] += 1
    if window_count <= 1:
        _log("auth_failure", client, reason=reason)
    if limit > 0 and window_count == limit:
        _log("auth_lockout", client, limit_per_minute=limit)


def record_denied(client, key_name, key_scope, needed):
    """An authenticated request refused because the key's scope is too narrow (names, never values)."""
    with _LOCK:
        _TOTALS["denied"] += 1
    _log("auth_denied", client, key=key_name, scope=key_scope, required=needed)


def record_throttled():
    with _LOCK:
        _TOTALS["throttled"] += 1


def prometheus_text():
    totals_now = totals()
    text = ""
    for metric, help_text, key in (
        ("notebook_to_api_dashboard_auth_failures_total", "Requests rejected for a missing or invalid dashboard key.", "failures"),
        ("notebook_to_api_dashboard_auth_throttled_total", "Requests refused with 429 because their client had too many failed attempts.", "throttled"),
        ("notebook_to_api_dashboard_auth_lockouts_total", "Times a client reached the failed-authentication limit.", "lockouts"),
        ("notebook_to_api_dashboard_auth_denied_total", "Authenticated requests refused with 403 because the key's scope was too narrow.", "denied"),
        ("notebook_to_api_dashboard_auth_expired_keys_total", "Requests rejected because the key presented has expired (also counted in the failures total).", "expired_keys"),
    ):
        text += f"# HELP {metric} {help_text}\n# TYPE {metric} counter\n{metric} {totals_now[key]}\n"
    from backend import dashboard_rate_limit

    status = dashboard_rate_limit.auth_store_status()
    for metric, help_text, kind, value in (
        ("notebook_to_api_dashboard_auth_store_degraded_total", "Requests that met a missing or unusable shared failed-authentication store.", "counter", status["degraded_events"]),
        ("notebook_to_api_dashboard_auth_store_ready", "1 when the shared failed-authentication store is configured and usable, else 0.", "gauge", int(status["state"] == "shared")),
    ):
        text += f"# HELP {metric} {help_text}\n# TYPE {metric} {kind}\n{metric} {value}\n"
    from backend.runtime import isolated_execution

    network = isolated_execution.verified_network_status()
    metric = "notebook_to_api_dashboard_network_isolation_verified"
    text += (f"# HELP {metric} 1 when a probe process proved that isolated notebook code cannot open network sockets, else 0.\n"
             f"# TYPE {metric} gauge\n{metric} {int(network['verified'])}\n")
    return text
