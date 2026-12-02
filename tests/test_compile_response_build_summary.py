"""POST /api/compile reports what the build recorded, and carries the networking declaration through."""
import json
import os

import nbformat
import pytest
from fastapi.testclient import TestClient

from backend.dashboard import app
from backend.routes import upload as upload_module
from backend.routes.upload import UPLOAD_DIR

client = TestClient(app)
NAME = "build_summary_probe.ipynb"


@pytest.fixture(autouse=True)
def notebook(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_RESOLVE_VERSIONS", "0")
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n"))
    path = os.path.join(UPLOAD_DIR, NAME)
    nbformat.write(nb, path)
    yield
    os.path.exists(path) and os.remove(path)


def _compile(**extra):
    r = client.post("/api/compile", json={"notebook_path": NAME, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def test_the_response_carries_the_recorded_build_with_the_secure_default():
    build = _compile()["build"]
    assert build["security_profile"]["isolated_execution"] is True
    assert build["security_profile"]["network"] == "denied" and build["security_profile"]["network_declared"] is False
    assert build["security_profile"]["resource_limits"]["cpu_seconds"] == 120
    assert build["deterministic"] is True and len(build["artifact_identity"]["sha256"]) == 64
    assert build["dependency_lock"]["state"] in {"version_pinned", "hash_locked", "unpinned", "no_dependencies", "hashes_not_enforced"}


def test_allow_network_is_carried_through_and_recorded():
    build = _compile(allow_network=True)["build"]
    assert build["security_profile"]["network"] == "allowed" and build["security_profile"]["network_declared"] is True
    assert build["security_profile"]["require_network_block"] is False


def test_the_summary_is_what_the_metadata_file_says_not_a_default(tmp_path):
    (tmp_path / ".compile_metadata.json").write_text(json.dumps({
        "security_profile": {"network": "allowed"}, "deterministic": False, "unrelated": "x", "source_notebook": "/secret/path"}))
    summary = upload_module._build_summary(str(tmp_path))
    assert summary == {"security_profile": {"network": "allowed"}, "deterministic": False}  # no source paths leak


def test_a_missing_or_unreadable_metadata_file_gives_an_empty_summary(tmp_path):
    assert upload_module._build_summary(str(tmp_path)) == {}
    (tmp_path / ".compile_metadata.json").write_text("{not json")
    assert upload_module._build_summary(str(tmp_path)) == {}


def test_a_non_boolean_allow_network_is_refused():
    assert client.post("/api/compile", json={"notebook_path": NAME, "allow_network": "yes"}).status_code == 400
