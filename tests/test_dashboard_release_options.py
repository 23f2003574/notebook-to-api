"""The dashboard's release checks take the CLI's options: "reproducible" runs the reproducibility stage (instead of
reporting it not_run), and several notebooks are released together as a compile-project."""
import json
import time

import pytest

import backend.dashboard_release_tasks as tasks
from tests.test_dashboard_operational_contract import client  # noqa: F401 (fixture)

ADD = "def add(a: int, b: int) -> int:\n    return a + b\n"


def _notebook(path, source):
    path.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source}]}))
    return str(path)


def _finished(task_id, seconds=280):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        task = tasks.get(task_id)
        if task["status"] not in ("running", "cancelling"):
            return task
        time.sleep(0.5)
    raise AssertionError("the release check did not finish")


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_RELEASE_CHECKS_DB", str(tmp_path / "release-checks.db"))
    return tmp_path


def test_reproducible_runs_the_reproducibility_stage(store):
    started = tasks.start([_notebook(store / "rep.ipynb", ADD)], live=False, reproducible=True)
    assert started["reproducible"] is True
    stages = {s["stage"]: s for s in _finished(started["task_id"])["stages"]}
    assert stages["reproducible"]["status"] in ("passed", "failed")
    assert stages["reproducible"]["status"] != "not_run"
    plain = tasks.start([_notebook(store / "plain.ipynb", ADD)], live=False)
    assert {s["stage"]: s for s in _finished(plain["task_id"])["stages"]}["reproducible"]["status"] == "not_run"


def test_the_route_validates_the_options(client):  # noqa: F811
    assert client.post("/api/release-checks", json={"notebook": "x.ipynb", "reproducible": "yes"}).status_code == 400
    assert client.post("/api/release-checks", json={"notebooks": ["a.ipynb", "a.ipynb"]}).status_code == 400
