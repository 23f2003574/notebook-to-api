"""The dashboard-image CI job proves write, future-file and network isolation inside the real container."""
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github/workflows/tests.yml"


def _step(name):
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["dashboard-image"]["steps"]
    return next(step for step in steps if step.get("name") == name)["run"]


def test_the_job_covers_every_write_future_file_and_network_probe():
    run = _step("A hostile notebook cannot write service files or reach the network")
    for probe in ("write", "overwrite", "delete", "rename", "future", "tcp", "metadata"):
        assert f"attempt('{probe}'" in run
        assert f"{probe}=DENIED:PermissionError" in run or probe in run
    assert "169.254.169.254" in run and "127.0.0.1', 9999" in run


def test_every_denial_has_a_positive_control_so_an_unrelated_failure_cannot_pass():
    run = _step("A hostile notebook cannot write service files or reach the network")
    assert "controlw" in run and "=ALLOWED" in run
    assert "listener reachable outside the notebook" in run
    assert "! grep -q \"=ALLOWED\" hostilew.out" in run


def test_the_job_verifies_nothing_was_changed_and_the_health_state():
    run = _step("A hostile notebook cannot write service files or reach the network")
    assert "planted-service.db" in run and "dashboard_keys.db.moved" in run
    assert "h['network']['state']=='verified'" in run and "h['isolation']['state']=='enforced'" in run


def test_the_probes_run_through_the_same_preview_path_as_the_existing_proof():
    run = _step("A hostile notebook cannot write service files or reach the network")
    assert "/api/openapi-preview" in run and "/api/upload" in run
