"""release-check drives each generated client against the running app, and says when one could not be run."""
import os
import shutil

import pytest

from backend import release_check as rc
from tests.live_service import write_notebook

NODE = shutil.which("node") or ("/opt/node22/bin/node" if os.path.exists("/opt/node22/bin/node") else None)


def _sdk(outcome):
    return {s["stage"]: s for s in outcome["stages"] if s["stage"].startswith("sdk_")}


@pytest.fixture
def notebook(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", "0")
    return str(write_notebook(tmp_path / "nb.ipynb", "def add(a: int, b: int) -> int:\n    return a + b\n"))


@pytest.mark.skipif(NODE is None, reason="needs Node for the TypeScript client")
def test_every_client_is_verified_against_the_running_app(notebook, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", os.path.dirname(NODE) + os.pathsep + os.environ["PATH"])
    sdk = _sdk(rc.release_check(notebook, str(tmp_path / "app")))
    assert {name: s["status"] for name, s in sdk.items()} == {"sdk_python": "passed", "sdk_python_async": "passed", "sdk_typescript": "passed"}


def test_typescript_without_node_is_not_run_never_passed(notebook, tmp_path, monkeypatch):
    monkeypatch.setattr("backend.sdk_compat.shutil.which", lambda name: None)
    outcome = rc.release_check(notebook, str(tmp_path / "app"))
    sdk = _sdk(outcome)
    assert sdk["sdk_typescript"]["status"] == "not_run" and "node" in sdk["sdk_typescript"]["message"]
    assert sdk["sdk_python"]["status"] == "passed" and outcome["status"] == "passed"


def test_a_client_mismatch_fails_the_release(notebook, tmp_path, monkeypatch):
    def broken(contract, url, key, include_http=True):
        assert include_http is False  # the endpoints were already driven directly by live_contract
        return {"overall": "failed", "components": [
            {"component": "python", "status": "contract_mismatch", "summary": "0 of 1 verified", "findings": ["POST /add: bad"]}]}

    monkeypatch.setattr("backend.sdk_compat.check_sdk_compatibility", broken)
    outcome = rc.release_check(notebook, str(tmp_path / "app"))
    sdk = _sdk(outcome)
    assert outcome["status"] == "failed" and sdk["sdk_python"]["status"] == "failed" and "POST /add" in sdk["sdk_python"]["message"]
    assert sdk["sdk_python"]["code"] == "sdk_contract_mismatch" and sdk["sdk_typescript"]["status"] == "not_run"
