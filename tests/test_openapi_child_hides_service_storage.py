"""The OpenAPI preview imports the notebook's code in a child; that child must not reach service storage."""
import sqlite3
import sys

import pytest
from fastapi.testclient import TestClient

from backend import dashboard
from backend.exporters.openapi_exporter import isolated_openapi_schema
from tests.test_isolated_storage_hiding import needs_landlock

pytestmark = [pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Landlock is Linux-only"), needs_landlock]

APP = '''
import os
from fastapi import FastAPI

def probe(path):
    try:
        return "LEAKED" if b"CANARY-SECRET" in open(path, "rb").read() else "EMPTY"
    except Exception as exc:
        return "DENIED:" + type(exc).__name__

for alias, target in {aliases!r}.items():
    try:
        os.symlink(target, alias)
    except OSError:
        pass
app = FastAPI(title=" ".join(f"{{name}}={{probe(path)}}" for name, path in {probes!r}.items()))
'''


@pytest.fixture
def service(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    keys = data / "dashboard_keys.db"
    sqlite3.connect(keys).executescript("CREATE TABLE canary (secret TEXT); INSERT INTO canary VALUES ('CANARY-SECRET-0001');")
    readable = tmp_path / "readable.db"
    readable.write_bytes(b"CANARY-SECRET readable control")
    (data / "notebook2api.db").write_text("audit")
    (tmp_path / "scratch").mkdir()
    monkeypatch.setenv("NOTEBOOK2API_GOVERNANCE_DATABASE_PATH", str(data / "notebook2api.db"))
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_HIDE_STORAGE", "1")
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN", "1")
    return tmp_path, keys, readable


def _titles(tmp_path, probes, aliases):
    package = tmp_path / "build" / "hostile_pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "app.py").write_text(APP.format(probes=probes, aliases=aliases))
    return isolated_openapi_schema(package, "hostile_pkg")["info"]["title"]


def test_the_child_cannot_read_the_key_database_directly_or_through_a_symlink(service):
    tmp_path, keys, readable = service
    alias = tmp_path / "scratch" / "alias.db"  # a directory the child may write to
    title = _titles(tmp_path, {"direct": str(keys), "alias": str(alias)}, {str(alias): str(keys)})
    assert title == "direct=DENIED:PermissionError alias=DENIED:PermissionError"


def test_the_probe_does_see_a_readable_file_so_denial_is_meaningful(service):
    tmp_path, keys, readable = service
    alias = tmp_path / "scratch" / "alias2.db"
    assert _titles(tmp_path, {"direct": str(readable), "alias": str(alias)}, {str(alias): str(readable)}) == "direct=LEAKED alias=LEAKED"


def test_an_ordinary_notebook_still_previews_through_the_same_isolation(service, monkeypatch, tmp_path):
    import nbformat

    from backend.routes import upload

    monkeypatch.setattr(upload, "UPLOAD_DIR", str(tmp_path / "up"))
    monkeypatch.setattr(upload, "GENERATED_DIR", str(tmp_path / "gen"))
    monkeypatch.setattr(upload, "GENERATED_APPS_DIR", str(tmp_path / "apps"))
    monkeypatch.setenv("NOTEBOOK2API_GOVERNANCE_PERSISTENCE_BACKEND", "memory")
    for name in ("NOTEBOOK_API_DASHBOARD_KEY", "NOTEBOOK_API_DASHBOARD_KEYS_FILE", "NOTEBOOK_API_DASHBOARD_KEYS"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "up").mkdir()
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n"))
    nbformat.write(nb, tmp_path / "up" / "keep.ipynb")
    response = TestClient(dashboard.app).post("/api/openapi-preview", json={"notebook_path": "keep.ipynb"})
    assert response.status_code == 200, response.text
    print(list(response.json())[:6])
    assert "add" in response.text
