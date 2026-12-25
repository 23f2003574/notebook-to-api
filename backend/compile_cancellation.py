"""Cooperative cancellation of a compile that runs in a worker thread.

Cancelling the asyncio task that wraps a synchronous endpoint does not stop its thread. The compile-slot
middleware therefore installs a cancellation event in a context variable (worker threads inherit it) and
sets it when the slot lease is lost. The compiler checks it between phases and `run_subprocess` kills the
child process group of a long-running command, so the work really stops before the slot is released."""
import contextlib
import contextvars
import os
import signal
import subprocess
import threading
import time

_EVENT: contextvars.ContextVar = contextvars.ContextVar("compile_cancel_event", default=None)


class CompileCancelled(BaseException):
    """The compile was stopped because its slot lease was lost. A BaseException so that the compiler's
    "offline must not break the compile" handlers cannot swallow it; the compile's own cleanup still runs."""


class CancelScope(threading.Event):
    """The cancellation event of one request, which also counts the compile work still running under it."""

    def __init__(self):
        super().__init__()
        self._idle = threading.Condition()
        self._active = 0

    def wait_idle(self, timeout=None) -> bool:
        """Block until no compile work runs under this scope (True), or the timeout passes (False)."""
        with self._idle:
            return self._idle.wait_for(lambda: self._active == 0, timeout)


def install() -> CancelScope:
    """A new cancellation scope for the current context (and the threads started from it)."""
    scope = CancelScope()
    _EVENT.set(scope)
    return scope


@contextlib.contextmanager
def working():
    """Mark compile work as running under the current scope, so a cancelling caller can wait for it to stop.
    Raises CompileCancelled at once when the scope is already cancelled."""
    scope = _EVENT.get()
    if not isinstance(scope, CancelScope):
        yield
        return
    with scope._idle:
        scope._active += 1
    try:
        check()
        yield
    finally:
        with scope._idle:
            scope._active -= 1
            scope._idle.notify_all()


def cancelled() -> bool:
    event = _EVENT.get()
    return bool(event and event.is_set())


def check() -> None:
    if cancelled():
        raise CompileCancelled("the compile slot lease was lost; the compile was stopped")


def current_scope():
    """The cancellation event of the current context (to hand to a watcher thread), or None."""
    return _EVENT.get()


def _kill_group(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (OSError, AttributeError):
        process.kill()
    process.wait()


def run_subprocess(command, timeout=None, **kwargs):
    """subprocess.run(capture_output=True, text=True) that is killed, with its whole process group, as soon as
    the compile is cancelled. Raises subprocess.TimeoutExpired like subprocess.run."""
    check()
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               start_new_session=hasattr(os, "setsid"), **kwargs)
    result: dict = {}

    def pump():
        result["out"] = process.communicate()

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    deadline = None if timeout is None else time.monotonic() + timeout
    while reader.is_alive():
        reader.join(0.05)
        if cancelled():
            _kill_group(process)
            reader.join()
            raise CompileCancelled("the compile slot lease was lost; the compile was stopped")
        if deadline is not None and time.monotonic() > deadline:
            _kill_group(process)
            reader.join()
            raise subprocess.TimeoutExpired(command, timeout)
    out, err = result.get("out", ("", ""))
    return subprocess.CompletedProcess(command, process.returncode, out, err)
