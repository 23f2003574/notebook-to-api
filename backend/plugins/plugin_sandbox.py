from __future__ import annotations

import builtins
import os
import resource
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from fastapi import APIRouter, Body, Depends, HTTPException


# Guards process-wide monkeypatching of builtins.open (see _restrict_filesystem).
# builtins.open is global state, not thread-local, so only one
# filesystem-restricted execution may be in flight across the whole process
# at a time; this lock serializes them rather than letting them corrupt
# each other's restrictions.


class SandboxAlreadyExistsError(ValueError):
    pass


class UnknownSandboxError(KeyError):
    pass


class SandboxTimeoutError(TimeoutError):
    pass


class SandboxResourceLimitExceededError(RuntimeError):
    pass


class SandboxFilesystemViolationError(PermissionError):
    pass


class SandboxIsolationError(RuntimeError):
    pass


class SandboxBusyError(RuntimeError):
    pass


@dataclass(frozen=True)
class SandboxPolicy:
    """Resource and access limits applied to a plugin's sandboxed execution.

    Every execution runs in its own forked child process, so the limits are
    enforced on that process alone: ``timeout_seconds`` kills it, ``max_cpu_seconds``
    is an RLIMIT_CPU hard stop plus a post-run check, ``max_memory_mb`` is an
    RLIMIT_AS cap, and ``allowed_paths`` restricts ``open()`` inside the child
    only. The child also gets the notebook-call confinement (root dropped, secrets
    scrubbed, descriptors closed, Landlock/network when enabled); with
    ``require_isolation`` it fails closed (SandboxIsolationError) when Landlock or
    network blocking cannot be enforced. The ``open()`` patch is only
    defence in depth (native code can bypass ``open()``), never the boundary. Results cross the process boundary as bounded JSON (never pickle): they must be None, bool, int,
    float, str, list or dict-with-str-keys; exceptions arrive as a type name and message.
    """

    timeout_seconds: float = 5.0
    max_cpu_seconds: Optional[float] = None
    max_memory_mb: Optional[float] = None
    allowed_paths: tuple = ()
    require_isolation: bool = False  # fail closed unless Landlock + network blocking can be enforced in the child

    def __post_init__(self) -> None:
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if self.max_cpu_seconds is not None and self.max_cpu_seconds <= 0:
            raise ValueError("max_cpu_seconds must be positive")
        if self.max_memory_mb is not None and self.max_memory_mb <= 0:
            raise ValueError("max_memory_mb must be positive")

    def to_dict(self) -> dict:
        return {
            "timeout_seconds": self.timeout_seconds,
            "max_cpu_seconds": self.max_cpu_seconds,
            "max_memory_mb": self.max_memory_mb,
            "allowed_paths": list(self.allowed_paths),
            "require_isolation": self.require_isolation,
        }


@dataclass(frozen=True)
class Sandbox:
    """A created isolation context for a single plugin."""

    plugin: str
    policy: SandboxPolicy
    created_at: datetime

    def to_dict(self) -> dict:
        return {
            "plugin": self.plugin,
            "policy": self.policy.to_dict(),
            "created_at": self.created_at.isoformat(),
        }


def _restricted_open(allowed_paths: tuple, original_open: Callable) -> Callable:
    resolved_allowed = [str(Path(path).resolve()) for path in allowed_paths]

    def restricted_open(file, *args, **kwargs):
        try:
            target = str(Path(file).resolve())
        except TypeError:
            target = None  # a file descriptor: nothing to check by path
        if target is not None and not any(
            target == allowed or target.startswith(allowed + os.sep) for allowed in resolved_allowed
        ):
            raise SandboxFilesystemViolationError(f"access to '{file}' is not permitted by sandbox policy")
        return original_open(file, *args, **kwargs)

    return restricted_open


def _plugin_child(conn, func: Callable, args: tuple, kwargs: dict, policy: "SandboxPolicy") -> None:
    """Runs in the forked child only: the open() restriction and resource limits are installed in this process, which
    exits when the call ends, so the server's own interpreter state is never touched."""
    from backend.runtime.isolated_execution import _IpcSerializationError, _ipc_harden_child_process, _ipc_send_frame

    try:
        try:
            os.setsid()  # its own process group, so the parent can kill every descendant the plugin starts
        except OSError:
            pass
        if policy.require_isolation:  # this child only (it is a forked process): turn the mandatory controls on
            os.environ["NOTEBOOK_API_ISOLATE_RESTRICT_READS"] = "1"
            os.environ["NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN"] = "1"
            os.environ["NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK"] = "1"
            os.environ.pop("NOTEBOOK_API_ISOLATE_ALLOW_NETWORK", None)
        if policy.allowed_paths:  # the operating system, not just open(), keeps this child inside its allowed paths
            os.environ["NOTEBOOK_API_ISOLATE_RESTRICT_READS"] = "1"
            os.environ["NOTEBOOK_API_ISOLATE_CONFINE_TO"] = os.pathsep.join(str(Path(p).resolve()) for p in policy.allowed_paths)
        # root dropped, signals/filesystem/network confined, service secrets scrubbed, inherited descriptors closed
        _ipc_harden_child_process([conn.fileno()])
        if policy.max_cpu_seconds is not None:
            seconds = max(1, int(policy.max_cpu_seconds) + 1)
            resource.setrlimit(resource.RLIMIT_CPU, (seconds, seconds + 1))  # a hard stop for a runaway loop
        if policy.max_memory_mb is not None:
            limit = int(policy.max_memory_mb * 1024 * 1024)
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        if policy.allowed_paths:
            builtins.open = _restricted_open(policy.allowed_paths, builtins.open)
        before = resource.getrusage(resource.RUSAGE_SELF)
        value = func(*args, **kwargs)
        after = resource.getrusage(resource.RUSAGE_SELF)
        cpu = (after.ru_utime + after.ru_stime) - (before.ru_utime + before.ru_stime)
        try:
            _ipc_send_frame(conn, {"type": "ok", "value": value, "cpu": cpu})
        except _IpcSerializationError as exc:
            raise TypeError(f"plugin result of type {type(value).__name__} cannot be returned from the sandbox: {exc}") from None
    except BaseException as exc:  # noqa: BLE001 - reported to the caller as data, which re-raises a safe equivalent
        try:
            _ipc_send_frame(conn, {"type": "error", "exc_type": type(exc).__name__, "message": str(exc)[:4096]})
        except Exception:  # noqa: BLE001
            pass
    finally:
        conn.close()
        os._exit(0)


class SandboxProtocolError(RuntimeError):
    pass


def _env_number(name: str, default: float, minimum: float) -> float:
    try:
        return max(minimum, float(os.environ.get(name, default)))
    except ValueError:
        return default


# NOTEBOOK_API_PLUGIN_MAX_CONCURRENT: plugin children alive at once (default 4);
# NOTEBOOK_API_PLUGIN_QUEUE_WAIT_SECONDS: longest a call waits for a slot (default 2, shares the call's own deadline);
# NOTEBOOK_API_PLUGIN_MAX_REPLY_BYTES: largest accepted reply frame (default 4 MiB).
MAX_REPLY_BYTES = int(_env_number("NOTEBOOK_API_PLUGIN_MAX_REPLY_BYTES", 4 * 1024 * 1024, 1024))
_SAFE_EXCEPTIONS = {c.__name__: c for c in (
    KeyError, ValueError, TypeError, IndexError, AttributeError, ArithmeticError, ZeroDivisionError, OverflowError,
    LookupError, RuntimeError, NotImplementedError, AssertionError, OSError, FileNotFoundError, PermissionError,
    TimeoutError, UnicodeError, StopIteration, RecursionError, MemoryError,
    SandboxFilesystemViolationError, SandboxResourceLimitExceededError, SandboxTimeoutError,
)}
_SAFE_EXCEPTIONS["IsolatedExecutionError"] = SandboxIsolationError


def _parse_reply(message: dict) -> tuple:
    """Validate the child's reply and return (kind, value, cpu); errors become plain exception instances, never code."""
    from backend.runtime.isolated_execution import _IpcProtocolError

    kind = message.get("type")
    if kind == "ok" and set(message) == {"v", "type", "value", "cpu"}:
        cpu = message["cpu"]
        if isinstance(cpu, bool) or not isinstance(cpu, (int, float)):
            raise _IpcProtocolError("invalid cpu")
        return "ok", message["value"], float(cpu)
    if kind == "error" and set(message) == {"v", "type", "exc_type", "message"} \
            and isinstance(message["exc_type"], str) and isinstance(message["message"], str):
        cls = _SAFE_EXCEPTIONS.get(message["exc_type"])
        text = message["message"]
        exc = cls(text) if cls is not None else RuntimeError(f"{message['exc_type'][:100]}: {text}")
        return "error", exc, 0.0
    raise _IpcProtocolError("unexpected reply")


def _reserve_protected_paths() -> None:
    """Create the service stores' placeholders here, in the server, before any fork: the child gives up root first, after
    which it can no longer create them, and the ruleset that hides them can only cover paths that exist."""
    from backend.runtime import isolated_execution as ie

    try:
        ie.reserve_service_paths({**os.environ, "NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN": "1"})
    except ie.IsolatedExecutionError as exc:
        raise SandboxIsolationError(str(exc)) from None


def _run_in_child(func: Callable, args: tuple, kwargs: dict, policy: "SandboxPolicy"):
    """Run `func` in a forked child with the policy's limits. The child is killed and reaped when the timeout passes, so a
    stuck plugin cannot outlive its call or hold any state in the server process."""
    import multiprocessing
    import signal

    ctx = multiprocessing.get_context("fork")
    if policy.require_isolation:
        _reserve_protected_paths()
    parent, child = ctx.Pipe(duplex=False)
    from backend.runtime.isolated_execution import _FORK_LOCK, _kill_process_group, _IpcDeadlineError, _IpcProtocolError, _ipc_recv_frame

    proc = ctx.Process(target=_plugin_child, args=(child, func, args, kwargs, policy), daemon=True)
    with _FORK_LOCK:  # one fork or reap at a time with run_isolated: Process.start() reaps every finished child
        proc.start()
    child.close()
    deadline = time.monotonic() + policy.timeout_seconds
    try:
        if not parent.poll(policy.timeout_seconds):
            raise SandboxTimeoutError(f"execution exceeded {policy.timeout_seconds}s timeout")
        try:
            kind, value, cpu = _parse_reply(_ipc_recv_frame(parent, MAX_REPLY_BYTES, deadline))
        except _IpcDeadlineError:
            raise SandboxTimeoutError(f"execution exceeded {policy.timeout_seconds}s timeout") from None
        except _IpcProtocolError:
            raise SandboxProtocolError("the plugin sent an invalid reply") from None
        except EOFError:  # the child died without answering: killed by a limit or crashed
            proc.join(1)
            if proc.exitcode in (-signal.SIGXCPU, -signal.SIGKILL):
                raise SandboxResourceLimitExceededError("the plugin was stopped by a resource limit (CPU or memory)") from None
            raise RuntimeError(f"the plugin process ended unexpectedly (exit code {proc.exitcode})") from None
    finally:
        parent.close()
        _kill_process_group(proc.pid, wait_seconds=5.0)  # the plugin's own subprocesses die with it
        with _FORK_LOCK:
            if proc.is_alive():
                proc.kill()
            proc.join(5)
    if kind == "error":
        if isinstance(value, MemoryError):
            raise SandboxResourceLimitExceededError("the plugin exceeded its memory limit") from None
        raise value
    if policy.max_cpu_seconds is not None and cpu > policy.max_cpu_seconds:
        raise SandboxResourceLimitExceededError(
            f"execution used {cpu:.3f}s CPU, exceeding limit of {policy.max_cpu_seconds}s"
        )
    return value


def _isolation_probe(inside: str, outside: str, outside_dir: str) -> dict:
    """Runs in the plugin child: tries what a confined plugin must not be able to do, and what it must."""
    import socket

    from backend.runtime import isolated_execution as ie

    def can(action) -> bool:
        try:
            action()
            return True
        except Exception:  # noqa: BLE001 - any failure means the action was not possible
            return False

    def read(path):
        with open(path) as handle:
            handle.read()

    return {"uid": os.getuid(), "euid": os.geteuid(), "caps": ie._effective_caps(),
            "read_inside": can(lambda: read(inside)), "read_outside": can(lambda: read(outside)),
            "write_outside": can(lambda: open(os.path.join(outside_dir, "probe-write"), "w").close()),
            "socket": can(lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM).close())}


def run_isolation_probe() -> dict:
    """Start one real child through _run_in_child under a strict policy confined to a canary directory. Returns what it saw
    ({"ran": True, ...}) or {"ran": False, "reason": "unavailable"|"failed"}; no host paths or error text are returned."""
    import shutil
    import tempfile

    base = tempfile.mkdtemp(prefix="n2a-probe-")
    try:
        os.chmod(base, 0o755)  # a dropped (unprivileged) child must be able to reach the canaries, so only the policy can deny them
        allowed, outside_dir = os.path.join(base, "allowed"), os.path.join(base, "outside")
        for directory in (allowed, outside_dir):
            os.mkdir(directory, 0o755)
        inside, outside = os.path.join(allowed, "in"), os.path.join(outside_dir, "out")
        for path in (inside, outside):
            with open(path, "w") as handle:
                handle.write("canary")
            os.chmod(path, 0o644)
        policy = SandboxPolicy(timeout_seconds=20, allowed_paths=(allowed,), require_isolation=True)
        try:
            return {"ran": True, **_run_in_child(_isolation_probe, (inside, outside, outside_dir), {}, policy)}
        except SandboxIsolationError:
            return {"ran": False, "reason": "unavailable"}
        except Exception:  # noqa: BLE001 - reported as a failed probe, never raised out of readiness
            return {"ran": False, "reason": "failed"}
    finally:
        shutil.rmtree(base, ignore_errors=True)


_PROBE_CACHE: dict = {"key": None, "at": 0.0, "result": None}
_PROBE_LOCK = threading.Lock()


def _cached_probe(refresh: bool = False) -> dict:
    ttl = _env_number("NOTEBOOK_API_PLUGIN_PROBE_TTL_SECONDS", 60.0, 0.0)
    key = (os.getpid(), os.getuid(), os.getcwd())  # a new process, identity or working directory is never served a stale result
    with _PROBE_LOCK:
        cached = _PROBE_CACHE
        if not refresh and cached["key"] == key and time.monotonic() - cached["at"] < ttl:
            return cached["result"]
        result = run_isolation_probe()
        cached.update(key=key, at=time.monotonic(), result=result)
        return result


def _controls_from_probe(probe: dict, landlock: bool, seccomp: bool) -> dict:
    def control(state: str, available: bool) -> dict:
        return {"state": state, "verified": state == "verified", "available": available}

    if not probe.get("ran"):
        state = probe.get("reason", "failed")
        return {"filesystem": control(state, landlock), "network": control(state, seccomp), "identity": control(state, True)}
    fs_ok = probe["read_inside"] and not probe["read_outside"] and not probe["write_outside"]
    unprivileged = probe["uid"] != 0 and probe["euid"] != 0 and not probe["caps"]
    return {"filesystem": control("verified" if fs_ok else "failed", landlock),
            "network": control("failed" if probe["socket"] else "verified", seccomp),
            "identity": control("verified" if unprivileged else "failed", True)}



class PluginSandbox:
    """Runs plugin code with a timeout, CPU budget, and filesystem allowlist.

    Each call runs in a forked child (see SandboxPolicy), so a stuck plugin is killed
    at its timeout and cannot hold locks, threads or interpreter patches in the server.
    """

    def __init__(self) -> None:
        self._sandboxes: dict = {}
        self._lock = threading.Lock()
        self._max_concurrent = max(1, int(_env_number("NOTEBOOK_API_PLUGIN_MAX_CONCURRENT", 4, 1)))
        self._queue_wait = _env_number("NOTEBOOK_API_PLUGIN_QUEUE_WAIT_SECONDS", 2.0, 0.0)
        self._slots = threading.BoundedSemaphore(self._max_concurrent)
        self._counters = {"running": 0, "waiting": 0, "rejected": 0, "completed": 0}

    def stats(self) -> dict:
        """Admission-control snapshot for operators: capacity, in-flight and queued calls, and rejections."""
        with self._lock:
            return {"max_concurrent": self._max_concurrent, "queue_wait_seconds": self._queue_wait, **self._counters}

    def create(self, plugin: str, policy: Optional[SandboxPolicy] = None) -> Sandbox:
        policy = policy or SandboxPolicy()
        with self._lock:
            entry = self._sandboxes.get(plugin)
            if entry is not None and not entry["destroyed"]:
                raise SandboxAlreadyExistsError(plugin)
            sandbox = Sandbox(plugin=plugin, policy=policy, created_at=datetime.now(timezone.utc))
            self._sandboxes[plugin] = {"sandbox": sandbox, "destroyed": False, "execution_count": 0}
        return sandbox

    def destroy(self, plugin: str) -> None:
        with self._lock:
            entry = self._sandboxes.get(plugin)
            if entry is None or entry["destroyed"]:
                raise UnknownSandboxError(plugin)
            entry["destroyed"] = True

    def status(self, plugin: str) -> dict:
        with self._lock:
            entry = self._sandboxes.get(plugin)
        if entry is None:
            raise UnknownSandboxError(plugin)
        return {
            "plugin": plugin,
            "status": "destroyed" if entry["destroyed"] else "active",
            "created_at": entry["sandbox"].created_at.isoformat(),
            "execution_count": entry["execution_count"],
            "policy": entry["sandbox"].policy.to_dict(),
            "allowed_paths_enforcement": self._allowed_paths_enforcement(entry["sandbox"].policy),
        }

    @staticmethod
    def _allowed_paths_enforcement(policy: SandboxPolicy) -> str:
        """"os" when the kernel (Landlock) confines the child to allowed_paths, "python-only" when only open() is patched in
        the child (native code and os.open can bypass that), "none" when the policy lists no paths."""
        if not policy.allowed_paths:
            return "none"
        from backend.runtime import isolated_execution as ie

        return "os" if ie.landlock_available() else "python-only"

    def isolation_report(self, refresh: bool = False) -> dict:
        """What isolation plugin children really get on this host, per control. A control is "verified" only when a real
        child, started through the same path as plugin calls under a strict policy, was seen to be confined (never because
        a flag is set or the kernel merely offers the feature); "failed" means the probe saw the control not holding;
        "unavailable" means a mandatory control could not be applied here. `available` is what the kernel offers. The
        probe's result is cached for NOTEBOOK_API_PLUGIN_PROBE_TTL_SECONDS (default 60). `ready` is False when any active
        sandbox with require_isolation=True needs a control that is not verified (`degraded` names them)."""
        from backend.runtime import isolated_execution as ie

        controls = _controls_from_probe(_cached_probe(refresh), landlock=ie.landlock_available(),
                                        seccomp=bool(ie.verified_network_status().get("seccomp_available")))
        with self._lock:
            strict = sorted(name for name, entry in self._sandboxes.items()
                            if not entry["destroyed"] and entry["sandbox"].policy.require_isolation)
        degraded = [name for name, control in controls.items() if not control["verified"]] if strict else []
        return {"ready": not degraded, "state": "degraded" if degraded else "ok", "degraded": degraded,
                "strict_sandboxes": len(strict), "controls": controls}

    def execute(self, plugin: str, func: Callable, *args, **kwargs):
        with self._lock:
            entry = self._sandboxes.get(plugin)
        if entry is None or entry["destroyed"]:
            raise UnknownSandboxError(plugin)
        policy = entry["sandbox"].policy

        deadline = time.monotonic() + policy.timeout_seconds  # one budget for waiting for a slot and for running
        with self._lock:
            self._counters["waiting"] += 1
        try:
            admitted = self._slots.acquire(timeout=min(self._queue_wait, policy.timeout_seconds))
        finally:
            with self._lock:
                self._counters["waiting"] -= 1
        if not admitted:
            with self._lock:
                self._counters["rejected"] += 1
            raise SandboxBusyError(f"too many plugin executions in flight (limit {self._max_concurrent})")
        with self._lock:
            self._counters["running"] += 1
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SandboxTimeoutError(f"execution exceeded {policy.timeout_seconds}s timeout while waiting for capacity")
            result = _run_in_child(func, args, kwargs, replace(policy, timeout_seconds=remaining))
        finally:
            with self._lock:
                self._counters["running"] -= 1
                self._counters["completed"] += 1
            self._slots.release()

        with self._lock:
            entry["execution_count"] += 1

        return result


_plugin_sandbox = PluginSandbox()


def get_plugin_sandbox() -> PluginSandbox:
    return _plugin_sandbox


def get_plugin_loader_dependency():
    """Resolves the active PluginLoader for the sandbox execute endpoint.

    This indirection (rather than importing get_plugin_loader directly at
    module scope) breaks an import cycle with plugin_loader.py, which
    imports this module to route imports through a sandbox. It must be a
    distinct, importable, overridable callable — FastAPI's
    dependency_overrides keys on the exact object passed to Depends(), so a
    test overriding get_plugin_loader alone would not affect this endpoint.
    """
    from .plugin_loader import get_plugin_loader

    return get_plugin_loader()


router = APIRouter(prefix="/plugins/sandbox", tags=["plugins-sandbox"])


@router.post("", status_code=201)
def create_sandbox_endpoint(
    payload: dict = Body(default={}),
    sandbox: PluginSandbox = Depends(get_plugin_sandbox),
) -> dict:
    plugin = payload.get("plugin", "")
    if not plugin:
        raise HTTPException(status_code=422, detail="plugin is required")
    policy_payload = payload.get("policy") or {}
    try:
        policy = SandboxPolicy(
            timeout_seconds=policy_payload.get("timeout_seconds", 5.0),
            max_cpu_seconds=policy_payload.get("max_cpu_seconds"),
            max_memory_mb=policy_payload.get("max_memory_mb"),
            allowed_paths=tuple(policy_payload.get("allowed_paths", ())),
            require_isolation=bool(policy_payload.get("require_isolation", False)),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    try:
        created = sandbox.create(plugin, policy)
    except SandboxAlreadyExistsError as exc:
        raise HTTPException(status_code=409, detail=f"sandbox for '{exc}' already exists")
    return created.to_dict()


@router.post("/{plugin}/execute")
def execute_sandbox_endpoint(
    plugin: str,
    payload: dict = Body(default={}),
    sandbox: PluginSandbox = Depends(get_plugin_sandbox),
    loader=Depends(get_plugin_loader_dependency),
) -> dict:
    loaded = loader.get_loaded(plugin)
    if loaded is None:
        raise HTTPException(status_code=404, detail="plugin is not loaded")
    entry_point = getattr(loaded.module, "main", None)
    if entry_point is None or not callable(entry_point):
        raise HTTPException(status_code=422, detail="plugin does not expose a callable 'main' entry point")
    try:
        result = sandbox.execute(plugin, entry_point, **payload.get("kwargs", {}))
    except UnknownSandboxError:
        raise HTTPException(status_code=404, detail="no sandbox exists for plugin")
    except SandboxTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc))
    except SandboxResourceLimitExceededError as exc:
        raise HTTPException(status_code=429, detail=str(exc))
    except SandboxFilesystemViolationError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except (SandboxIsolationError, SandboxBusyError) as exc:
        raise HTTPException(status_code=503, detail=str(exc), headers={"Retry-After": "1"} if isinstance(exc, SandboxBusyError) else None) from exc
    return {"plugin": plugin, "result": result}


@router.delete("/{plugin}", status_code=204)
def destroy_sandbox_endpoint(
    plugin: str,
    sandbox: PluginSandbox = Depends(get_plugin_sandbox),
) -> None:
    try:
        sandbox.destroy(plugin)
    except UnknownSandboxError:
        raise HTTPException(status_code=404, detail="no sandbox exists for plugin")


@router.get("/isolation")
def sandbox_isolation_endpoint(sandbox: PluginSandbox = Depends(get_plugin_sandbox)) -> dict:
    report = sandbox.isolation_report()
    if not report["ready"]:
        raise HTTPException(status_code=503, detail=report)
    return report


@router.get("")
def sandbox_capacity_endpoint(sandbox: PluginSandbox = Depends(get_plugin_sandbox)) -> dict:
    return sandbox.stats()


@router.get("/{plugin}")
def get_sandbox_status_endpoint(
    plugin: str,
    sandbox: PluginSandbox = Depends(get_plugin_sandbox),
) -> dict:
    try:
        return sandbox.status(plugin)
    except UnknownSandboxError:
        raise HTTPException(status_code=404, detail="no sandbox exists for plugin")
