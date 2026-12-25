"""Live checks wait for a background task as long as its own contract lets it run (its timeout plus a margin, with
backoff polling), capped by the caller; a task still running at the cap is unverified, never failed."""
import math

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


def test_a_task_still_running_at_the_cap_is_unverified_not_failed(tmp_path):
    with serving(tmp_path, LONG, "def quick(n: int) -> int:\n    return n\n") as (url, served):
        report = check_live_behaviour(served, url, KEY, task_timeout=0.5)
        assert not list(report), list(report)
        assert "/slow" not in report.verified and "still" in report.unverified["/slow"]
        assert "after 0.5 s" in report.unverified["/slow"]
