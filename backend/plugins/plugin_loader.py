from __future__ import annotations

import importlib
import json
import logging
import re
import sys
import weakref
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from types import ModuleType
from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException

from .plugin_dependencies import PluginDependencyManager
from .plugin_registry import PluginMetadata, PluginRegistry, get_plugin_registry
from .plugin_sandbox import (
    PluginSandbox,
    SandboxBusyError,
    SandboxIsolationError,
    SandboxProtocolError,
    SandboxFilesystemViolationError,
    SandboxResourceLimitExceededError,
    SandboxTimeoutError,
    UnknownSandboxError,
)

_ENTRY_POINT_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")


class ManifestValidationError(ValueError):
    pass


_LOG = logging.getLogger(__name__)


class PluginLoadError(RuntimeError):
    """A plugin could not be (re)loaded. The message is safe to return to an API client: it names the plugin, the
    entry point and the kind of failure, never the plugin's own exception text or a traceback (those are logged,
    and kept as ``__cause__``)."""

    kind = "load_failed"


class PluginModuleNotFoundError(PluginLoadError):
    """The entry point module itself does not exist."""

    kind = "module_not_found"


class PluginImportExecutionError(PluginLoadError):
    """The entry point module exists but its import-time code raised (including a failing import of its own)."""

    kind = "import_failed"


class PluginSandboxRejectedError(PluginLoadError):
    """The sandboxed trial import was stopped by the sandbox's limits or filesystem policy."""

    kind = "sandbox_rejected"


class PluginAlreadyLoadedError(ValueError):
    pass


class PluginNotLoadedError(KeyError):
    pass


class UnmetDependencyError(RuntimeError):
    pass


def _validate_manifest_fields(data: dict) -> None:
    for field_name in ("name", "version", "entry_point"):
        if not data.get(field_name):
            raise ManifestValidationError(f"manifest is missing required field '{field_name}'")
    entry_point = data["entry_point"]
    if not _ENTRY_POINT_PATTERN.match(entry_point):
        raise ManifestValidationError(f"'{entry_point}' is not a valid entry point")


@dataclass(frozen=True)
class PluginManifest:
    """Declares how a plugin should be discovered and loaded."""

    name: str
    version: str
    entry_point: str
    description: str = ""
    author: str = ""
    tags: tuple = ()

    def __post_init__(self) -> None:
        _validate_manifest_fields(
            {"name": self.name, "version": self.version, "entry_point": self.entry_point}
        )

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "version": self.version,
            "entry_point": self.entry_point,
            "description": self.description,
            "author": self.author,
            "tags": list(self.tags),
        }

    @classmethod
    def from_dict(cls, payload: dict) -> "PluginManifest":
        _validate_manifest_fields(payload)
        return cls(
            name=payload["name"],
            version=payload["version"],
            entry_point=payload["entry_point"],
            description=payload.get("description", ""),
            author=payload.get("author", ""),
            tags=tuple(payload.get("tags", ())),
        )


@dataclass(frozen=True)
class LoadedPlugin:
    """A plugin manifest bound to its imported module."""

    manifest: PluginManifest
    module: ModuleType
    loaded_at: datetime

    def to_dict(self) -> dict:
        return {
            **self.manifest.to_dict(),
            "loaded_at": self.loaded_at.isoformat(),
        }


class _KeyedLock:
    """A lock held for one plugin name or entry point (weak-referenceable, unlike threading.Lock)."""

    __slots__ = ("lock", "__weakref__")

    def __init__(self) -> None:
        self.lock = Lock()


def _import_failure(manifest: "PluginManifest", exc: BaseException, action: str) -> PluginLoadError:
    """Classify an exception raised while importing a plugin, and log it with its traceback for operators."""
    _LOG.warning("plugin %r failed to %s %s", manifest.name, action, manifest.entry_point, exc_info=exc)
    if isinstance(exc, ModuleNotFoundError) and exc.name is not None and (
        manifest.entry_point == exc.name or manifest.entry_point.startswith(exc.name + ".")
    ):
        return PluginModuleNotFoundError(f"plugin entry point '{manifest.entry_point}' was not found")
    return PluginImportExecutionError(
        f"failed to {action} '{manifest.entry_point}': its import raised {type(exc).__name__}"
    )


def _import_entry_point(manifest: "PluginManifest") -> ModuleType:
    try:
        return importlib.import_module(manifest.entry_point)
    except Exception as exc:  # noqa: BLE001 - KeyboardInterrupt/SystemExit still propagate
        raise _import_failure(manifest, exc, "import") from exc


def _probe_import(entry_point: str) -> str:
    """Import `entry_point` (in the sandbox child) and return its name, which is picklable, unlike the module."""
    return importlib.import_module(entry_point).__name__


class _HeldLock:
    """Context manager that keeps its _KeyedLock alive (strongly referenced) while it is held or waited on."""

    __slots__ = ("_keyed",)

    def __init__(self, keyed: _KeyedLock) -> None:
        self._keyed = keyed

    def __enter__(self) -> None:
        self._keyed.lock.acquire()

    def __exit__(self, *exc_info) -> None:
        self._keyed.lock.release()


class PluginLoader:
    """Discovers plugin manifests and loads them into the runtime."""

    def __init__(self, registry: Optional[PluginRegistry] = None) -> None:
        self._registry = registry if registry is not None else get_plugin_registry()
        self._loaded: dict = {}
        self._lock = Lock()
        # Per-name and per-entry-point locks, dropped automatically once no operation holds or awaits them.
        self._name_locks: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
        self._entry_point_locks: weakref.WeakValueDictionary = weakref.WeakValueDictionary()

    def discover(self, directory: str, on_error=None) -> list:
        """The manifests in `directory`. A manifest that cannot be read or is invalid raises ManifestValidationError,
        unless `on_error(path, error)` is given: then that manifest is reported to it and skipped, so one bad file
        does not hide the valid ones next to it."""
        manifests = []
        for manifest_path in sorted(Path(directory).glob("*.plugin.json")):
            try:
                try:
                    data = json.loads(manifest_path.read_text())
                except json.JSONDecodeError as exc:
                    raise ManifestValidationError(f"'{manifest_path}' is not valid JSON") from exc
                except (OSError, UnicodeDecodeError) as exc:
                    raise ManifestValidationError(f"'{manifest_path}' cannot be read: {exc}") from exc
                if not isinstance(data, dict):
                    raise ManifestValidationError(f"'{manifest_path}' must hold a JSON object, not {type(data).__name__}")
                manifests.append(PluginManifest.from_dict(data))
            except ManifestValidationError as exc:
                if on_error is None:
                    raise
                on_error(manifest_path, exc)
        return manifests

    def load(
        self,
        manifest: PluginManifest,
        dependencies: Optional[PluginDependencyManager] = None,
        sandbox: Optional[PluginSandbox] = None,
    ) -> LoadedPlugin:
        """Load a plugin. Loads, reloads and unloads of the same plugin name are serialized (a second concurrent
        load of a name gets PluginAlreadyLoadedError once the first finishes); different plugins still load in
        parallel. A failed load leaves nothing behind: the registry entry and the loaded record are written only
        after the import succeeded."""
        with self._name_lock(manifest.name):
            with self._lock:
                if manifest.name in self._loaded:
                    raise PluginAlreadyLoadedError(manifest.name)
            with self._entry_point_lock(manifest.entry_point):
                module = self._import_checked(manifest, dependencies, sandbox)
            if not self._registry.is_registered(manifest.name, manifest.version):
                self._registry.register(
                    manifest.name,
                    manifest.version,
                    PluginMetadata(
                        description=manifest.description,
                        author=manifest.author,
                        tags=manifest.tags,
                    ),
                )
            loaded = LoadedPlugin(manifest=manifest, module=module, loaded_at=datetime.now(timezone.utc))
            with self._lock:
                self._loaded[manifest.name] = loaded
            return loaded

    def _import_checked(
        self,
        manifest: PluginManifest,
        dependencies: Optional[PluginDependencyManager],
        sandbox: Optional[PluginSandbox],
    ) -> ModuleType:
        if dependencies is not None:
            missing = [
                dependency.depends_on
                for dependency in dependencies.get_dependencies(manifest.name)
                if not self.is_loaded(dependency.depends_on)
            ]
            if missing:
                raise UnmetDependencyError(
                    f"cannot load '{manifest.name}': missing dependencies {missing}"
                )
        if sandbox is not None and self._has_sandbox(sandbox, manifest.name):
            # Run the import (where a plugin's module-level code runs) first in the sandbox's child process, under its
            # timeout/CPU/memory/filesystem policy: a module that hangs, spins or touches forbidden paths is refused
            # there. A module object cannot cross the process boundary, so the checked module is then imported here.
            try:
                sandbox.execute(manifest.name, _probe_import, manifest.entry_point)
            except (
                SandboxTimeoutError,
                SandboxResourceLimitExceededError,
                SandboxFilesystemViolationError,
                SandboxIsolationError,
                SandboxBusyError,
                SandboxProtocolError,
            ) as exc:
                _LOG.warning("sandboxed import of plugin %r (%s) was stopped", manifest.name, manifest.entry_point,
                             exc_info=True)
                raise PluginSandboxRejectedError(
                    f"sandboxed import of '{manifest.entry_point}' failed: {type(exc).__name__}"
                ) from exc
            except Exception as exc:  # noqa: BLE001 - the probe re-raises whatever the module raised
                raise _import_failure(manifest, exc, "import") from exc
        return _import_entry_point(manifest)

    def reload(self, name: str) -> LoadedPlugin:
        """Re-import a loaded plugin. If the new code fails to import, the previous module contents are restored
        (importlib.reload executes into the same module object, so a half-run module would otherwise remain)."""
        with self._name_lock(name):
            with self._lock:
                loaded = self._loaded.get(name)
            if loaded is None:
                raise PluginNotLoadedError(name)
            with self._entry_point_lock(loaded.manifest.entry_point):
                module = loaded.module
                snapshot = dict(module.__dict__)
                try:
                    module = importlib.reload(module)
                except Exception as exc:  # noqa: BLE001 - any import-time failure is a load error
                    loaded.module.__dict__.clear()
                    loaded.module.__dict__.update(snapshot)
                    sys.modules[loaded.manifest.entry_point] = loaded.module
                    raise _import_failure(loaded.manifest, exc, "reload") from exc
            refreshed = LoadedPlugin(
                manifest=loaded.manifest, module=module, loaded_at=datetime.now(timezone.utc)
            )
            with self._lock:
                self._loaded[name] = refreshed
            return refreshed

    def unload(self, name: str) -> None:
        with self._name_lock(name):
            with self._lock:
                if name not in self._loaded:
                    raise PluginNotLoadedError(name)
                del self._loaded[name]

    def _name_lock(self, name: str) -> "_HeldLock":
        return self._keyed(self._name_locks, name)

    def _entry_point_lock(self, entry_point: str) -> "_HeldLock":
        return self._keyed(self._entry_point_locks, entry_point)

    def _keyed(self, table: "weakref.WeakValueDictionary", key: str) -> "_HeldLock":
        # Lock order: a name lock, then an entry-point lock, then self._lock (held only briefly, never while
        # waiting for one of the others).
        with self._lock:
            keyed = table.get(key)
            if keyed is None:
                keyed = _KeyedLock()
                table[key] = keyed
        return _HeldLock(keyed)

    def is_loaded(self, name: str) -> bool:
        with self._lock:
            return name in self._loaded

    def get_loaded(self, name: str) -> Optional[LoadedPlugin]:
        with self._lock:
            return self._loaded.get(name)

    def unload_if_loaded(self, name: str) -> bool:
        """Unload a plugin if it is currently loaded. Returns whether anything was unloaded."""
        with self._name_lock(name):
            with self._lock:
                if name not in self._loaded:
                    return False
                del self._loaded[name]
                return True

    def list_loaded(self) -> list:
        with self._lock:
            return sorted(self._loaded.values(), key=lambda loaded: loaded.manifest.name)

    @staticmethod
    def _has_sandbox(sandbox: PluginSandbox, name: str) -> bool:
        try:
            sandbox.status(name)
        except UnknownSandboxError:
            return False
        return True


_plugin_loader = PluginLoader()


def get_plugin_loader() -> PluginLoader:
    return _plugin_loader


from backend.plugins.plugin_security import check_entry_point  # noqa: E402

router = APIRouter(prefix="/plugins", tags=["plugins-loader"])


@router.post("/load", status_code=201)
def load_plugin_endpoint(
    payload: dict = Body(default={}),
    loader: PluginLoader = Depends(get_plugin_loader),
) -> dict:
    try:
        manifest = PluginManifest.from_dict(payload)
    except ManifestValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    check_entry_point(manifest.entry_point)
    try:
        loaded = loader.load(manifest)
    except PluginAlreadyLoadedError as exc:
        raise HTTPException(status_code=409, detail=f"'{exc}' is already loaded")
    except PluginLoadError as exc:
        raise HTTPException(status_code=422, detail={"message": str(exc), "kind": exc.kind}) from None
    return loaded.to_dict()


@router.post("/reload/{plugin}")
def reload_plugin_endpoint(
    plugin: str,
    loader: PluginLoader = Depends(get_plugin_loader),
) -> dict:
    try:
        loaded = loader.reload(plugin)
    except PluginNotLoadedError:
        raise HTTPException(status_code=404, detail="plugin is not loaded")
    except PluginLoadError as exc:
        raise HTTPException(status_code=422, detail={"message": str(exc), "kind": exc.kind}) from None
    return loaded.to_dict()


@router.post("/unload/{plugin}", status_code=204)
def unload_plugin_endpoint(
    plugin: str,
    loader: PluginLoader = Depends(get_plugin_loader),
) -> None:
    try:
        loader.unload(plugin)
    except PluginNotLoadedError:
        raise HTTPException(status_code=404, detail="plugin is not loaded")


@router.get("/loaded")
def list_loaded_plugins_endpoint(
    loader: PluginLoader = Depends(get_plugin_loader),
) -> list:
    return [loaded.to_dict() for loaded in loader.list_loaded()]
