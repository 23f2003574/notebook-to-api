"""Bound how many notebook compiles the dashboard runs at once.

A compile imports and analyses notebook code and may build an image, so an unbounded burst of
POST /api/compile requests exhausts CPU, memory and disk. Capacity is NOTEBOOK_API_DASHBOARD_MAX_CONCURRENT_COMPILES
slots (default 4; 0 disables the limit). A slot is an exclusively `flock`ed file in
NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_DIR (default: a per-user directory under the system temp dir), so the limit
holds across every worker process sharing that directory, and the kernel releases a slot when its
holder dies -- a crashed or killed compile can never leak one. A request that finds all slots busy
waits up to NOTEBOOK_API_DASHBOARD_COMPILE_QUEUE_SECONDS (default 10; 0 rejects at once) and then
gets 503 with Retry-After. CompileSlotMiddleware applies the limit to POST /api/compile; a request whose client disconnects while it
waits gives up at once (the stats count it as abandoned). Without fcntl (Windows) the limit is still shared by every worker: slots are leases in a SQLite file, renewed while held and reclaimed when their owner dies or stops renewing."""
from __future__ import annotations

import contextlib
import math
from contextlib import closing
import os
import socket
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException

from backend import compile_cancellation

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

router = APIRouter()
_STATS = {"completed": 0, "rejected": 0, "failed": 0, "abandoned": 0}
_STATS_LOCK = threading.Lock()


def max_concurrent() -> int:
    raw = os.getenv("NOTEBOOK_API_DASHBOARD_MAX_CONCURRENT_COMPILES", "4").strip()
    return int(raw) if raw.isdigit() else 4


def queue_seconds() -> float:
    try:
        return max(0.0, float(os.getenv("NOTEBOOK_API_DASHBOARD_COMPILE_QUEUE_SECONDS", "10")))
    except ValueError:
        return 10.0


def slot_dir() -> Path:
    configured = os.getenv("NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_DIR", "").strip()
    if configured:
        return Path(configured)
    from backend.runtime.isolated_execution import default_compile_slot_dir

    return Path(default_compile_slot_dir())


# Both heavy operations draw on the same capacity: a compile and a deploy build each hold one slot (a deploy never
# acquires a second slot for the compile it does not run, so the two cannot deadlock each other).
SLOT_PATHS = frozenset({"/api/compile", "/api/deploy"})
STOP_WAIT_SECONDS = 60.0  # how long a cancelled compile may take to stop before the slot is released anyway


def max_body_bytes() -> int:
    raw = os.getenv("NOTEBOOK_API_DASHBOARD_MAX_COMPILE_BODY_BYTES", "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else 1_048_576


def retry_after_seconds() -> int:
    """Seconds until a slot is expected to free: the soonest lease expiry (lease backend), otherwise the queue time."""
    fallback = max(1, int(queue_seconds()) or 5)
    if backend() != "lease" or not (slot_dir() / "leases.db").exists():
        return fallback
    try:
        with closing(_lease_db()) as conn:
            soonest = conn.execute("SELECT MIN(expires) FROM leases").fetchone()[0]
    except sqlite3.Error:
        return fallback
    return fallback if soonest is None else max(1, math.ceil(soonest - time.time()))


def lease_seconds() -> float:
    try:
        return max(0.5, float(os.getenv("NOTEBOOK_API_DASHBOARD_COMPILE_LEASE_SECONDS", "15")))
    except ValueError:
        return 15.0


def backend() -> str:
    """"flock" (kernel-released file locks) where fcntl exists, otherwise "lease"; the environment variable
    NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_BACKEND=lease forces the portable backend."""
    forced = os.getenv("NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_BACKEND", "").strip().lower()
    return "lease" if fcntl is None or forced == "lease" else "flock"


class _FlockSlot:
    def __init__(self, fd):
        self.fd = fd

    def release(self):
        os.close(self.fd)  # closing the descriptor releases the flock


class _LeaseSlot:
    """A row in the shared lease database, renewed by a heartbeat thread while the slot is held."""

    def __init__(self, token, period):
        self.token, self.period, self._stop = token, period, threading.Event()
        self.lost = False
        threading.Thread(target=self._beat, daemon=True, name="compile-slot-lease").start()

    def _beat(self):
        while not self._stop.wait(self.period / 3):
            try:
                with closing(_lease_db()) as conn:
                    renewed = conn.execute("UPDATE leases SET expires = ? WHERE token = ?",
                                           (time.time() + self.period, self.token)).rowcount
                if not renewed:
                    self.lost = True  # reclaimed (the process was suspended past its lease): another may now hold the slot
                    return
            except sqlite3.Error:
                continue  # the lease is still valid until it expires; try again

    def release(self):
        self._stop.set()
        try:
            with closing(_lease_db()) as conn:
                conn.execute("DELETE FROM leases WHERE token = ?", (self.token,))
        except sqlite3.Error:
            pass  # the lease expires on its own


def _lease_db():
    directory = slot_dir()
    directory.mkdir(parents=True, exist_ok=True)
    from backend.persistence.sqlite_integrity import recover_disposable

    recover_disposable(directory / "leases.db")  # a damaged lease store is moved aside and rebuilt (leases expire anyway)
    conn = sqlite3.connect(directory / "leases.db", timeout=10, isolation_level=None)
    conn.execute("CREATE TABLE IF NOT EXISTS leases (token TEXT PRIMARY KEY, pid INTEGER NOT NULL, host TEXT NOT NULL,"
                 " expires REAL NOT NULL)")
    return conn


def _pid_alive(pid: int) -> bool:
    if not hasattr(os, "kill") or os.name == "nt":
        return True  # cannot tell: the lease expiry reclaims it
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # exists (owned by someone else)
    return True


def _purge_dead(conn) -> None:
    """Drop leases that expired or whose owner process on this host is gone. Runs inside the caller's
    write transaction, so two workers can never both reclaim and both take the same slot."""
    conn.execute("DELETE FROM leases WHERE expires < ?", (time.time(),))
    host = socket.gethostname()
    for token, pid in conn.execute("SELECT token, pid FROM leases WHERE host = ?", (host,)).fetchall():
        if not _pid_alive(pid):
            conn.execute("DELETE FROM leases WHERE token = ?", (token,))


def _try_lease(limit: int):
    with closing(_lease_db()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _purge_dead(conn)
            if conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] >= limit:
                conn.execute("COMMIT")
                return None
            token = uuid.uuid4().hex
            period = lease_seconds()
            conn.execute("INSERT INTO leases VALUES (?,?,?,?)", (token, os.getpid(), socket.gethostname(), time.time() + period))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return _LeaseSlot(token, period)


def _try_lock(limit: int):
    """A slot this call now holds (call .release()), or None when all `limit` slots are busy."""
    if backend() == "lease":
        return _try_lease(limit)
    directory = slot_dir()
    directory.mkdir(parents=True, exist_ok=True)
    for index in range(limit):
        fd = os.open(directory / f"slot-{index}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return _FlockSlot(fd)
        except OSError:
            os.close(fd)
    return None


def in_use(limit: int | None = None) -> int:
    limit = max_concurrent() if limit is None else limit
    if limit <= 0:
        return 0
    if backend() == "lease":
        if not (slot_dir() / "leases.db").exists():
            return 0
        with closing(_lease_db()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            _purge_dead(conn)
            count = conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0]
            conn.execute("COMMIT")
        return count
    held = 0
    for index in range(limit):
        path = slot_dir() / f"slot-{index}.lock"
        if not path.exists():
            continue
        fd = os.open(path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            held += 1
        finally:
            os.close(fd)
    return held


@contextlib.contextmanager
def acquire():
    """Hold one compile slot for the block; raise HTTP 503 when none frees up in time."""
    limit = max_concurrent()
    if limit <= 0:
        yield
        return
    deadline = time.monotonic() + queue_seconds()
    while True:
        handle = _try_lock(limit)
        if handle is not None:
            break
        if time.monotonic() >= deadline:
            with _STATS_LOCK:
                _STATS["rejected"] += 1
            raise HTTPException(503, f"All {limit} compile slots are busy; try again shortly",
                                headers={"Retry-After": str(retry_after_seconds())})
        time.sleep(0.05)
    try:
        yield
    except BaseException:
        with _STATS_LOCK:
            _STATS["failed"] += 1
        raise
    else:
        with _STATS_LOCK:
            _STATS["completed"] += 1
    finally:
        handle.release()


def stats() -> dict:
    limit = max_concurrent()
    with _STATS_LOCK:
        return {"limit": limit, "in_use": in_use(limit), "queue_seconds": queue_seconds(), **_STATS}


@router.get("/api/compile/capacity")
def compile_capacity():
    """Compile slots: the limit, how many are in use now (all workers), and this worker's totals."""
    return stats()


class CompileSlotMiddleware:
    """Pure ASGI middleware that admits at most `max_concurrent()` POST /api/compile requests at a time.

    It sits inside the dashboard's authentication and rate-limit middleware (so only authorized requests
    queue). It buffers the request body, then polls for a slot while listening for the client's
    disconnect, which a plain endpoint behind BaseHTTPMiddleware cannot see: a client that gave up leaves
    the queue at once, and no worker thread is held while a request waits. The slot is held until the
    response has been sent."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        limit = max_concurrent()
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] not in SLOT_PATHS or limit <= 0:
            return await self.app(scope, receive, send)
        import asyncio

        from starlette.responses import JSONResponse

        chunks = []
        received, cap = 0, max_body_bytes()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return self._abandoned()
            received += len(message.get("body", b""))
            if received > cap:
                return await JSONResponse({"detail": f"The compile request is larger than {cap} bytes"},
                                          status_code=413)(scope, receive, send)
            chunks.append(message)
            if not message.get("more_body"):
                break
        deadline = time.monotonic() + queue_seconds()
        while True:
            handle = await asyncio.to_thread(_try_lock, limit) if backend() == "lease" else _try_lock(limit)
            if handle is not None:
                break
            if time.monotonic() >= deadline:
                with _STATS_LOCK:
                    _STATS["rejected"] += 1
                return await JSONResponse({"detail": f"All {limit} compile slots are busy; try again shortly"}, status_code=503,
                                          headers={"Retry-After": str(retry_after_seconds())})(scope, receive, send)
            try:
                message = await asyncio.wait_for(receive(), 0.05)
            except asyncio.TimeoutError:
                continue
            if message["type"] == "http.disconnect":
                return self._abandoned()
        pending = list(chunks)
        status = {"code": 200}

        async def replay():
            return pending.pop(0) if pending else await receive()

        async def watch(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        started = {"sent": False}

        async def tracked(message):
            started["sent"] = started["sent"] or message["type"] == "http.response.start"
            await watch(message)

        cancel_event = compile_cancellation.install()  # inherited by the worker thread of a synchronous endpoint
        task = asyncio.ensure_future(self.app(scope, replay, tracked))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=0.1)
                if getattr(handle, "lost", False) and not task.done():
                    # The lease was reclaimed: another compile may now hold this capacity, so stop this one.
                    cancel_event.set()  # stops the compiler's thread and child processes
                    task.cancel()
                    # A synchronous endpoint's thread cannot be interrupted by task.cancel(); wait until the
                    # work has actually stopped so the capacity is not handed on while it still runs.
                    with contextlib.suppress(BaseException):
                        await task
                    # task.cancel() does not stop a synchronous endpoint's thread: wait until the compile work
                    # has really ended (it checks the event between phases and kills its child processes).
                    await asyncio.to_thread(cancel_event.wait_idle, STOP_WAIT_SECONDS)
                    with _STATS_LOCK:
                        _STATS["failed"] += 1
                    if not started["sent"]:
                        await JSONResponse({"detail": "The compile slot lease was lost; the compile was stopped"},
                                           status_code=503, headers={"Retry-After": "1"})(scope, receive, send)
                    return
            task.result()
            outcome = "failed" if status["code"] >= 400 else "completed"
        except BaseException:
            outcome = "failed"
            task.cancel()
            raise
        finally:
            handle.release()
        with _STATS_LOCK:
            _STATS[outcome] += 1

    @staticmethod
    def _abandoned():
        with _STATS_LOCK:
            _STATS["abandoned"] += 1
