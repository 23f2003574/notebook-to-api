"""POST /api/compile resolves and pins versions by default, like `compile` on the command line."""
import os

import nbformat
import pytest
from fastapi.testclient import TestClient

from backend import compiler
from backend.dashboard import app
from backend.routes.upload import GENERATED_DIR, UPLOAD_DIR

client = TestClient(app)
NAME = "resolve_default_probe.ipynb"


@pytest.fixture(autouse=True)
def notebook():
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell("import tabulate\ndef table(a: int) -> str:\n    return tabulate.tabulate([[a]])\n"))
    path = os.path.join(UPLOAD_DIR, NAME)
    nbformat.write(nb, path)
    yield
    os.path.exists(path) and os.remove(path)


@pytest.fixture
def resolver(monkeypatch):
    calls = []

    def fake(requirements):
        calls.append(list(requirements))
        return {"tabulate": "0.9.0"}

    monkeypatch.setattr(compiler, "pip_dry_run_resolver", fake)
    monkeypatch.delenv("NOTEBOOK_API_RESOLVE_VERSIONS", raising=False)
    return calls


def _pins(response):
    assert response.status_code == 200, response.text
    return response.json()["dependency_pins"]


def test_a_compile_without_the_option_resolves_and_pins(resolver):
    pins = _pins(client.post("/api/compile", json={"notebook_path": NAME}))
    assert resolver, "the resolver was never asked"
    assert any(line.startswith("tabulate==0.9.0") for line in pins["pinned"])
    assert pins["resolution"]["status"] == "resolved"
    assert "tabulate==0.9.0" in open(os.path.join(GENERATED_DIR, "requirements.txt")).read()


def test_an_explicit_false_keeps_the_floating_compatibility_path(resolver):
    pins = _pins(client.post("/api/compile", json={"notebook_path": NAME, "resolve_versions": False}))
    assert not resolver and pins.get("resolution") is None


def test_the_environment_switch_turns_the_default_off(resolver, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_RESOLVE_VERSIONS", "0")
    _pins(client.post("/api/compile", json={"notebook_path": NAME}))
    assert not resolver


def test_a_non_boolean_option_is_still_rejected(resolver):
    assert client.post("/api/compile", json={"notebook_path": NAME, "resolve_versions": "yes"}).status_code == 400


def test_a_resolver_failure_is_reported_not_hidden(monkeypatch):
    def broken(requirements):
        raise compiler.VersionResolutionError("offline")

    monkeypatch.setattr(compiler, "pip_dry_run_resolver", broken)
    monkeypatch.delenv("NOTEBOOK_API_RESOLVE_VERSIONS", raising=False)
    pins = _pins(client.post("/api/compile", json={"notebook_path": NAME}))
    assert pins["resolution"]["status"] == "unresolved" and pins["resolution"]["reproducible"] is False
    assert any(line.startswith("tabulate") for line in pins["unpinned"])
    refused = client.post("/api/compile", json={"notebook_path": NAME, "require_pinned": True})
    assert refused.status_code == 422


def test_the_dashboard_and_the_cli_share_one_default():
    assert compiler.resolve_versions_enabled(None, {}) is True
