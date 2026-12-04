"""The randomized-order job runs on pull requests, and the shared audit service keeps one identity across resets."""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def test_the_randomized_order_workflow_runs_on_pull_requests_and_prints_its_seed():
    text = (ROOT / ".github" / "workflows" / "randomized-order.yml").read_text()
    triggers = text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert re.search(r"^  pull_request:", triggers, re.M), "the randomized job must run on pull requests"
    assert re.search(r"^  push:\n    branches:\n      - main", triggers, re.M), "work pushed straight to main must be shuffled too"
    assert "--shuffle=" in text and "GITHUB_STEP_SUMMARY" in text and "shuffle-seed" in text


def test_resetting_the_audit_service_keeps_the_instance_every_singleton_holds(monkeypatch, tmp_path):
    from backend.observability.deployment_governance_audit import get_audit_service, reset_audit_service
    from backend.observability.deployment_governance_audit_trail import get_audit_trail_service

    held = get_audit_service()
    trail = get_audit_trail_service()
    monkeypatch.setenv("NOTEBOOK2API_GOVERNANCE_DATABASE_PATH", str(tmp_path / "audit.db"))
    try:
        reset_audit_service()
        assert get_audit_service() is held and trail._audit_service is get_audit_service()
        held.purge()
    finally:
        monkeypatch.delenv("NOTEBOOK2API_GOVERNANCE_DATABASE_PATH")
        reset_audit_service()
    assert get_audit_service() is held
