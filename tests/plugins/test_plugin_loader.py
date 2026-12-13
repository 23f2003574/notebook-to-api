import json
import sys
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.plugins.plugin_dependencies import PluginDependencyManager
from backend.plugins.plugin_loader import (
    LoadedPlugin,
    ManifestValidationError,
    PluginAlreadyLoadedError,
    PluginLoadError,
    PluginLoader,
    PluginManifest,
    PluginNotLoadedError,
    UnmetDependencyError,
    get_plugin_loader,
    router as plugin_loader_router,
)
from backend.plugins.plugin_registry import PluginRegistry, get_plugin_registry
from backend.plugins.plugin_sandbox import PluginSandbox, SandboxPolicy


def _unique_module_name() -> str:
    return f"sample_plugin_{uuid.uuid4().hex}"


@pytest.fixture
def plugin_module(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    # Avoid stale __pycache__ bytecode being reused when a test rewrites the
    # source file and reloads within the same filesystem mtime tick.
    monkeypatch.setattr(sys, "dont_write_bytecode", True)

    def _write(value: int = 1) -> str:
        module_name = _unique_module_name()
        (tmp_path / f"{module_name}.py").write_text(f"VALUE = {value}\n")
        return module_name

    return _write


@pytest.fixture
def registry() -> PluginRegistry:
    return PluginRegistry()


@pytest.fixture
def loader(registry: PluginRegistry) -> PluginLoader:
    return PluginLoader(registry)


@pytest.fixture
def client(loader: PluginLoader, registry: PluginRegistry) -> TestClient:
    app = FastAPI()
    app.include_router(plugin_loader_router)
    app.dependency_overrides[get_plugin_loader] = lambda: loader
    app.dependency_overrides[get_plugin_registry] = lambda: registry
    return TestClient(app)


def test_manifest_rejects_missing_fields():
    with pytest.raises(ManifestValidationError):
        PluginManifest.from_dict({"name": "sample", "version": "1.0.0"})


def test_manifest_rejects_invalid_entry_point():
    with pytest.raises(ManifestValidationError):
        PluginManifest.from_dict(
            {"name": "sample", "version": "1.0.0", "entry_point": "not a module!"}
        )


def test_discover_finds_manifests(tmp_path):
    (tmp_path / "sample.plugin.json").write_text(
        json.dumps({"name": "sample", "version": "1.0.0", "entry_point": "sample_plugin"})
    )
    (tmp_path / "other.plugin.json").write_text(
        json.dumps({"name": "other", "version": "1.0.0", "entry_point": "other_plugin"})
    )

    manifests = PluginLoader().discover(str(tmp_path))

    assert [manifest.name for manifest in manifests] == ["other", "sample"]


def test_discover_rejects_invalid_manifest(tmp_path):
    (tmp_path / "broken.plugin.json").write_text(json.dumps({"name": "broken"}))

    with pytest.raises(ManifestValidationError):
        PluginLoader().discover(str(tmp_path))


def test_load_imports_module_and_registers(loader: PluginLoader, registry: PluginRegistry, plugin_module):
    module_name = plugin_module(value=42)
    manifest = PluginManifest(name="sample", version="1.0.0", entry_point=module_name)

    loaded = loader.load(manifest)

    assert isinstance(loaded, LoadedPlugin)
    assert loaded.module.VALUE == 42
    assert registry.is_registered("sample", "1.0.0")


def test_load_twice_raises(loader: PluginLoader, plugin_module):
    module_name = plugin_module()
    manifest = PluginManifest(name="sample", version="1.0.0", entry_point=module_name)
    loader.load(manifest)

    with pytest.raises(PluginAlreadyLoadedError):
        loader.load(manifest)


def test_load_with_unmet_dependency_raises(loader: PluginLoader, plugin_module):
    module_name = plugin_module()
    manifest = PluginManifest(name="app", version="1.0.0", entry_point=module_name)
    dependencies = PluginDependencyManager()
    dependencies.add_dependency("app", "auth-plugin")

    with pytest.raises(UnmetDependencyError):
        loader.load(manifest, dependencies=dependencies)


def test_load_with_satisfied_dependency_succeeds(loader: PluginLoader, plugin_module):
    auth_module = plugin_module()
    app_module = plugin_module()
    dependencies = PluginDependencyManager()
    dependencies.add_dependency("app", "auth-plugin")

    loader.load(PluginManifest(name="auth-plugin", version="1.0.0", entry_point=auth_module))
    loaded = loader.load(
        PluginManifest(name="app", version="1.0.0", entry_point=app_module), dependencies=dependencies
    )

    assert isinstance(loaded, LoadedPlugin)


def test_load_uses_sandbox_when_one_exists_for_plugin(loader: PluginLoader, plugin_module):
    module_name = plugin_module()
    sandbox = PluginSandbox()
    sandbox.create("sample", SandboxPolicy(timeout_seconds=2.0))

    loaded = loader.load(
        PluginManifest(name="sample", version="1.0.0", entry_point=module_name), sandbox=sandbox
    )

    assert isinstance(loaded, LoadedPlugin)
    assert sandbox.status("sample")["execution_count"] == 1


def test_load_without_matching_sandbox_loads_normally(loader: PluginLoader, plugin_module):
    module_name = plugin_module()
    sandbox = PluginSandbox()
    sandbox.create("some-other-plugin")

    loaded = loader.load(
        PluginManifest(name="sample", version="1.0.0", entry_point=module_name), sandbox=sandbox
    )

    assert isinstance(loaded, LoadedPlugin)


def test_load_wraps_sandbox_timeout_as_plugin_load_error(loader: PluginLoader, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    module_name = f"slow_import_plugin_{uuid.uuid4().hex}"
    (tmp_path / f"{module_name}.py").write_text("import time\ntime.sleep(1.0)\nVALUE = 1\n")
    sandbox = PluginSandbox()
    sandbox.create("sample", SandboxPolicy(timeout_seconds=0.05))

    with pytest.raises(PluginLoadError):
        loader.load(
            PluginManifest(name="sample", version="1.0.0", entry_point=module_name), sandbox=sandbox
        )


def test_reload_picks_up_source_changes(loader: PluginLoader, plugin_module, tmp_path):
    module_name = plugin_module(value=1)
    manifest = PluginManifest(name="sample", version="1.0.0", entry_point=module_name)
    loaded = loader.load(manifest)
    assert loaded.module.VALUE == 1

    (tmp_path / f"{module_name}.py").write_text("VALUE = 2\n")
    reloaded = loader.reload("sample")

    assert reloaded.module.VALUE == 2
    assert reloaded.loaded_at >= loaded.loaded_at


def test_reload_unloaded_plugin_raises(loader: PluginLoader):
    with pytest.raises(PluginNotLoadedError):
        loader.reload("does-not-exist")


def test_unload_removes_from_loaded_list(loader: PluginLoader, plugin_module):
    module_name = plugin_module()
    manifest = PluginManifest(name="sample", version="1.0.0", entry_point=module_name)
    loader.load(manifest)

    loader.unload("sample")

    assert loader.is_loaded("sample") is False
    with pytest.raises(PluginNotLoadedError):
        loader.unload("sample")


def test_list_loaded_returns_all_loaded_plugins(loader: PluginLoader, plugin_module):
    first = plugin_module()
    second = plugin_module()
    loader.load(PluginManifest(name="first", version="1.0.0", entry_point=first))
    loader.load(PluginManifest(name="second", version="1.0.0", entry_point=second))

    names = [loaded.manifest.name for loaded in loader.list_loaded()]

    assert names == ["first", "second"]


def test_api_load_then_list(client: TestClient, plugin_module):
    module_name = plugin_module()

    response = client.post(
        "/plugins/load",
        json={"name": "sample", "version": "1.0.0", "entry_point": module_name},
    )
    assert response.status_code == 201

    listed = client.get("/plugins/loaded")
    assert listed.status_code == 200
    assert [item["name"] for item in listed.json()] == ["sample"]


def test_api_load_invalid_manifest_returns_422(client: TestClient):
    response = client.post("/plugins/load", json={"name": "sample"})

    assert response.status_code == 422


def test_api_reload_unloaded_returns_404(client: TestClient):
    response = client.post("/plugins/reload/does-not-exist")

    assert response.status_code == 404


def test_api_unload_removes_plugin(client: TestClient, plugin_module):
    module_name = plugin_module()
    client.post(
        "/plugins/load",
        json={"name": "sample", "version": "1.0.0", "entry_point": module_name},
    )

    response = client.post("/plugins/unload/sample")
    assert response.status_code == 204

    assert client.get("/plugins/loaded").json() == []


# --- every import failure is a structured plugin load error ---

import logging

from backend.plugins.plugin_loader import (
    PluginImportExecutionError,
    PluginModuleNotFoundError,
)


@pytest.fixture
def module_with_source(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)

    def _write(source: str) -> str:
        name = _unique_module_name()
        (tmp_path / f"{name}.py").write_text(source)
        return name

    return _write


@pytest.mark.parametrize(
    "source, error",
    [
        ("raise RuntimeError('secret-token-123 leaked in a message')\n", "RuntimeError"),
        ("def broken(:\n", "SyntaxError"),
        ("import module_that_does_not_exist_anywhere_123\n", "ModuleNotFoundError"),
        ("VALUE = 1 / 0\n", "ZeroDivisionError"),
    ],
)
def test_import_time_failures_become_plugin_import_errors(loader, module_with_source, source, error, caplog):
    name = module_with_source(source)

    with caplog.at_level(logging.WARNING, logger="backend.plugins.plugin_loader"):
        with pytest.raises(PluginImportExecutionError) as info:
            loader.load(PluginManifest(name="sample", version="1.0.0", entry_point=name))

    assert info.value.kind == "import_failed"
    assert error in str(info.value)
    assert "secret-token-123" not in str(info.value)  # the plugin's own message is not echoed
    assert type(info.value.__cause__).__name__ == error  # but kept for diagnostics
    assert any(record.exc_info for record in caplog.records)  # and logged with its traceback
    assert not loader.is_loaded("sample")


def test_a_missing_entry_point_module_is_reported_as_not_found(loader):
    with pytest.raises(PluginModuleNotFoundError) as info:
        loader.load(PluginManifest(name="ghost", version="1.0.0", entry_point="no_such_plugin_module_xyz.sub"))

    assert info.value.kind == "module_not_found"
    assert not loader.is_loaded("ghost")


def test_a_reload_whose_new_code_raises_keeps_the_previous_module(loader, plugin_module, tmp_path):
    name = plugin_module(value=1)
    loader.load(PluginManifest(name="sample", version="1.0.0", entry_point=name))
    (tmp_path / f"{name}.py").write_text("raise ValueError('half-written plugin')\n")

    with pytest.raises(PluginImportExecutionError, match="ValueError"):
        loader.reload("sample")

    assert loader.get_loaded("sample").module.VALUE == 1


def test_api_import_failure_is_a_422_with_a_stable_kind(client, module_with_source, monkeypatch):
    name = module_with_source("raise RuntimeError('boom')\n")
    monkeypatch.setenv("NOTEBOOK2API_PLUGIN_MODULE_PREFIXES", name)

    response = client.post("/plugins/load", json={"name": "bad", "version": "1.0.0", "entry_point": name})

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "message": f"failed to import '{name}': its import raised RuntimeError",
        "kind": "import_failed",
    }


def test_api_invalid_manifest_and_missing_module_are_distinguished(client, monkeypatch):
    monkeypatch.setenv("NOTEBOOK2API_PLUGIN_MODULE_PREFIXES", "no_such_plugin_module_xyz")

    invalid = client.post("/plugins/load", json={"name": "x", "version": "1.0.0", "entry_point": "not valid!"})
    missing = client.post(
        "/plugins/load", json={"name": "x", "version": "1.0.0", "entry_point": "no_such_plugin_module_xyz"}
    )

    assert invalid.status_code == 422
    assert isinstance(invalid.json()["detail"], str)
    assert missing.status_code == 422
    assert missing.json()["detail"]["kind"] == "module_not_found"


def test_process_control_exceptions_are_not_converted(loader, module_with_source):
    name = module_with_source("raise KeyboardInterrupt\n")

    with pytest.raises(KeyboardInterrupt):
        loader.load(PluginManifest(name="ctrl-c", version="1.0.0", entry_point=name))


# --- concurrent load, reload and unload of a plugin are serialized ---

import threading
import time


def _run_together(*targets):
    barrier = threading.Barrier(len(targets))
    errors = []

    def wrap(target):
        def run():
            barrier.wait()
            try:
                target()
            except Exception as exc:  # noqa: BLE001 - collected for the assertions
                errors.append(exc)
        return run

    threads = [threading.Thread(target=wrap(target)) for target in targets]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return errors


def test_concurrent_loads_of_one_plugin_import_once(loader, module_with_source, tmp_path):
    counter = tmp_path / "imports.txt"
    name = module_with_source(
        "import time, pathlib\n"
        f"p = pathlib.Path({str(counter)!r})\n"
        "p.write_text(p.read_text() + 'x' if p.exists() else 'x')\n"
        "time.sleep(0.05)\n"
    )
    manifest = PluginManifest(name="sample", version="1.0.0", entry_point=name)

    errors = _run_together(*[lambda: loader.load(manifest)] * 8)

    assert len(errors) == 7
    assert all(isinstance(error, PluginAlreadyLoadedError) for error in errors)
    assert counter.read_text() == "x"
    assert loader.is_loaded("sample")


def test_different_plugins_load_in_parallel(loader, module_with_source):
    names = [module_with_source("import time\ntime.sleep(0.4)\n") for _ in range(4)]
    started = time.monotonic()

    errors = _run_together(*[
        (lambda n=n, i=i: loader.load(PluginManifest(name=f"p{i}", version="1.0.0", entry_point=n)))
        for i, n in enumerate(names)
    ])

    assert errors == []
    assert len(loader.list_loaded()) == 4
    assert time.monotonic() - started < 1.2  # not 4 x 0.4s one after another


def test_a_failed_load_leaves_no_registry_entry(loader, registry, module_with_source):
    name = module_with_source("raise RuntimeError('boom')\n")

    with pytest.raises(PluginLoadError):
        loader.load(PluginManifest(name="broken", version="1.0.0", entry_point=name))

    assert not loader.is_loaded("broken")
    assert not registry.is_registered("broken", "1.0.0")


def test_load_racing_reload_and_unload_keeps_a_consistent_record(loader, plugin_module):
    name = plugin_module(value=1)
    manifest = PluginManifest(name="sample", version="1.0.0", entry_point=name)
    loader.load(manifest)

    for _ in range(20):
        errors = _run_together(
            lambda: loader.reload("sample"),
            lambda: loader.reload("sample"),
            lambda: loader.unload_if_loaded("sample"),
            lambda: loader.load(manifest),
        )
        assert all(isinstance(error, (PluginAlreadyLoadedError, PluginNotLoadedError)) for error in errors)
        loaded = loader.get_loaded("sample")
        assert loaded is None or loaded.module.VALUE == 1
        if loaded is None:
            loader.load(manifest)


def test_a_failed_reload_restores_the_previous_module_contents(loader, module_with_source, tmp_path):
    name = module_with_source("VALUE = 1\ndef hook():\n    return 'v1'\n")
    loader.load(PluginManifest(name="sample", version="1.0.0", entry_point=name))
    (tmp_path / f"{name}.py").write_text("VALUE = 2\ndef hook():\n    return 'v2'\nraise RuntimeError('half done')\n")

    with pytest.raises(PluginLoadError):
        loader.reload("sample")

    module = loader.get_loaded("sample").module
    assert module.VALUE == 1
    assert module.hook() == "v1"
    assert sys.modules[name] is module
