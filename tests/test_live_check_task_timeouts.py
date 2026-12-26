"""Live checks wait for a background task as long as its own contract lets it run (its timeout plus a margin, with
backoff polling), capped by the caller; a task still running at the cap is unverified, never failed."""
import json
import math
import time

import pytest

from backend.exporters import openapi_contract
from backend.exporters.openapi_contract import check_live_behaviour, task_wait_seconds
from tests.live_service import KEY, serving

SLOW = ("import time\n\n# notebook-to-api: timeout 60\n# notebook-to-api: background\n"
        "def slow(n: int) -> int:\n    time.sleep(2.5)\n    return n\n")

# Far longer than the cap below plus the time the earlier endpoint calls take on a slow runner, so the task is
# still running when the cap is reached (the cap's clock starts when polling starts).
LONG = SLOW.replace("2.5", "12")


@pytest.mark.parametrize("declared, cap, expected", [
    (60, None, 70.0), (60, 600, 70.0), (60, 5, 5.0), (1, None, 11.0),
    (None, None, 30.0), ("60", None, 30.0), (True, None, 30.0), (-5, None, 30.0), (0, None, 30.0),
    (math.inf, None, 30.0), (math.nan, None, 30.0), (None, 3, 3.0), (60, 0, 70.0),
])
def test_the_wait_follows_the_operation_timeout_with_a_deterministic_fallback(declared, cap, expected):
    operation = {} if declared is None else {"x-notebook-to-api-timeout-seconds": declared}
    assert task_wait_seconds(operation, cap) == expected
    assert task_wait_seconds(None) == 30.0


def test_a_task_longer_than_the_old_fixed_wait_is_verified(tmp_path, monkeypatch):
    # The fallback (no declared timeout) shortened below the task's run time proves the declared timeout is used.
    monkeypatch.setattr(openapi_contract, "TASK_WAIT_FALLBACK_SECONDS", 1.0)
    with serving(tmp_path, SLOW) as (url, served):
        report = check_live_behaviour(served, url, KEY)
        assert "/slow" in report.verified and not list(report), (list(report), report.unverified)


def _stub_service(tmp_path, poll_delay):
    """A tiny service with one background endpoint whose task never finishes; its status poll answers after `poll_delay`."""
    import http.server
    import threading
    import time

    class Handler(http.server.BaseHTTPRequestHandler):
        def _send(self, body):
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self._send({"task_id": "t1", "status": "processing"})

        def do_GET(self):
            if self.path.startswith("/tasks/t1"):
                time.sleep(poll_delay)
            self._send({"status": "processing"})

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    doc = {"openapi": "3.1.0", "paths": {"/slow": {"post": {"x-notebook-to-api-timeout-seconds": 60, "responses": {"200": {"description": "ok"}}}}}}
    path = tmp_path / "openapi.json"
    path.write_text(json.dumps(doc))
    return server, str(path)


@pytest.mark.parametrize("poll_delay", [0.0, 3.0], ids=["answers-polls", "slow-to-answer-polls"])
def test_a_task_still_running_at_the_cap_is_unverified_not_failed(tmp_path, poll_delay):
    server, path = _stub_service(tmp_path, poll_delay)
    try:
        started = time.monotonic()
        report = check_live_behaviour(path, f"http://127.0.0.1:{server.server_address[1]}", KEY, task_timeout=0.5)
    finally:
        server.shutdown()
    assert not [f for f in report if "/slow" in f], list(report)
    assert "/slow" not in report.verified and "still" in report.unverified["/slow"]
    assert "after 0.5 s" in report.unverified["/slow"]
    assert time.monotonic() - started < 2.9 + poll_delay + 5  # the cap, not the task or a stalled poll, ends the wait
