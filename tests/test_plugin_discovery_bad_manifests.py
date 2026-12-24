"""One malformed plugin manifest must not stop the dashboard (with the experimental routers) from starting."""
import importlib
import json
import sys

import pytest
from fastapi.testclient import TestClient

from backend.plugins.plugin_loader import ManifestValidationError, PluginLoader

GOOD = {"name": "good-plugin", "version": "1.0.0", "entry_point": "json"}


def _populate(directory):
    (directory / "a.plugin.json").write_text("{bad")
    (directory / "b.plugin.json").write_bytes(b"\xff\xfe")
    (directory / "c.plugin.json").mkdir()
    (directory / "d.plugin.json").write_text("[]")
    (directory / "e.plugin.json").write_text(json.dumps({"name": "no-version"}))
    (directory / "f.plugin.json").write_text(json.dumps(GOOD))


def test_strict_discovery_still_raises_on_a_bad_manifest(tmp_path):
    _populate(tmp_path)
    with pytest.raises(ManifestValidationError):
        PluginLoader().discover(str(tmp_path))


def test_lenient_discovery_reports_each_bad_manifest_and_keeps_the_good_one(tmp_path):
    _populate(tmp_path)
    skipped = []
    manifests = PluginLoader().discover(str(tmp_path), on_error=lambda path, exc: skipped.append(path.name))
    assert [m.name for m in manifests] == ["good-plugin"]
    assert skipped == ["a.plugin.json", "b.plugin.json", "c.plugin.json", "d.plugin.json", "e.plugin.json"]


def test_the_dashboard_starts_with_a_plugins_directory_holding_bad_manifests(tmp_path, monkeypatch):
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    _populate(plugins)
    saved = sys.modules.get("backend.dashboard")
    for name, sub in (("UPLOAD_DIR", "up"), ("GENERATED_DIR", "gen"), ("GENERATED_APPS_DIR", "apps")):
        monkeypatch.setenv(f"NOTEBOOK_API_{name}", str(tmp_path / sub))
    monkeypatch.setenv("NOTEBOOK2API_EXPERIMENTAL_ROUTERS", "1")
    monkeypatch.setenv("NOTEBOOK_API_PLUGINS_DIR", str(plugins))
    sys.modules.pop("backend.dashboard", None)
    try:
        dashboard = importlib.import_module("backend.dashboard")
        assert TestClient(dashboard.app, raise_server_exceptions=False).get("/plugins").status_code == 200
    finally:
        from backend.gateway import get_bootstrap

        if get_bootstrap().is_initialized:  # importing the dashboard with experimental routers starts the gateway
            get_bootstrap().shutdown()
        if saved is not None:
            sys.modules["backend.dashboard"] = saved
        else:
            sys.modules.pop("backend.dashboard", None)
