"""Without fcntl the compile-slot limit still holds across worker processes."""
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

from backend import dashboard_compile_slots as slots

ROOT = str(Path(__file__).resolve().parent.parent)
WORKER = """
import os, sys, time
from backend import dashboard_compile_slots as slots
log, rounds, hold = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
for _ in range(rounds):
    with slots.acquire():
        with open(log, "a") as f: f.write(f"{time.time()} +\\n")
        time.sleep(hold)
        with open(log, "a") as f: f.write(f"{time.time()} -\\n")
"""
HOLDER = """
import sys, time
from backend import dashboard_compile_slots as slots
slot = slots._try_lock(1)
print("held" if slot else "busy", flush=True)
time.sleep(60)
"""


@pytest.fixture(autouse=True)
def lease_backend(monkeypatch, tmp_path):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_BACKEND", "lease")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_QUEUE_SECONDS", "0")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_MAX_CONCURRENT_COMPILES", "2")
    monkeypatch.setattr(slots, "fcntl", None)  # the platform has no fcntl
    return tmp_path


def _env(extra=None):
    return {**os.environ, "NOTEBOOK_API_DASHBOARD_COMPILE_QUEUE_SECONDS": "60", **(extra or {})}


def _max_overlap(log):
    events = sorted((float(t), s) for t, s in (line.split() for line in Path(log).read_text().splitlines()))
    live = peak = 0
    for _, sign in events:
        live += 1 if sign == "+" else -1
        peak = max(peak, live)
    return peak, len(events) // 2


def test_the_backend_is_the_lease_one_and_needs_no_fcntl():
    assert slots.backend() == "lease"
    with slots.acquire():
        assert slots.in_use() == 1


def test_processes_never_exceed_the_limit_together(lease_backend):
    log = lease_backend / "log"
    procs = [subprocess.Popen([sys.executable, "-c", WORKER, str(log), "4", "0.08"], cwd=ROOT, env=_env()) for _ in range(6)]
    assert all(p.wait(timeout=120) == 0 for p in procs)
    peak, entries = _max_overlap(log)
    assert entries == 24 and 1 <= peak <= 2  # six workers, four compiles each, never more than two at once


def test_a_killed_holder_frees_its_slot_at_once(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_MAX_CONCURRENT_COMPILES", "1")
    holder = subprocess.Popen([sys.executable, "-c", HOLDER], cwd=ROOT, env=_env(), stdout=subprocess.PIPE, text=True)
    assert holder.stdout.readline().strip() == "held"
    assert slots.in_use() == 1
    with pytest.raises(HTTPException):  # the live holder keeps its slot
        with slots.acquire():
            pass
    holder.send_signal(signal.SIGKILL)
    holder.wait(timeout=10)
    assert slots.in_use() == 0
    with slots.acquire():
        assert slots.in_use() == 1


def test_a_lease_that_stops_renewing_expires_even_when_its_host_cannot_be_checked(lease_backend):
    with slots.acquire():
        pass  # creates the table
    conn = sqlite3.connect(lease_backend / "slots" / "leases.db")
    conn.execute("INSERT INTO leases VALUES ('x', 1, 'another-host', ?)", (time.time() + 1.0,))
    conn.commit()
    assert slots.in_use() == 1
    time.sleep(1.2)
    assert slots.in_use() == 0


def test_a_live_holder_keeps_renewing_past_its_lease(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_LEASE_SECONDS", "0.6")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_MAX_CONCURRENT_COMPILES", "1")
    with slots.acquire():
        time.sleep(2.0)  # more than three lease periods
        assert slots.in_use() == 1
        with pytest.raises(HTTPException):
            with slots.acquire():
                pass


def test_concurrent_recovery_after_a_crash_admits_one_at_a_time(lease_backend, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_MAX_CONCURRENT_COMPILES", "1")
    holder = subprocess.Popen([sys.executable, "-c", HOLDER], cwd=ROOT, env=_env(), stdout=subprocess.PIPE, text=True)
    assert holder.stdout.readline().strip() == "held"
    log = lease_backend / "log"
    env = _env({"NOTEBOOK_API_DASHBOARD_MAX_CONCURRENT_COMPILES": "1"})
    procs = [subprocess.Popen([sys.executable, "-c", WORKER, str(log), "3", "0.05"], cwd=ROOT, env=env) for _ in range(5)]
    time.sleep(0.5)
    holder.kill()  # every waiter now races to reclaim the dead holder's slot
    assert all(p.wait(timeout=120) == 0 for p in procs)
    assert _max_overlap(log) == (1, 15)


def test_timeout_and_failure_release_the_lease(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_MAX_CONCURRENT_COMPILES", "1")
    with slots.acquire():
        with pytest.raises(HTTPException) as busy:
            with slots.acquire():
                pass
        assert busy.value.status_code == 503
        assert slots.in_use() == 1  # the rejected wait took nothing
    with pytest.raises(RuntimeError):
        with slots.acquire():
            raise RuntimeError("compile failed")
    assert slots.in_use() == 0


def test_a_client_disconnect_while_queued_takes_no_lease(lease_backend, monkeypatch):
    import asyncio

    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_MAX_CONCURRENT_COMPILES", "1")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_QUEUE_SECONDS", "5")

    async def scenario():
        reached = []

        async def app(scope, receive, send):
            reached.append(1)

        parts = iter([{"type": "http.request", "body": b"{}", "more_body": False}])

        async def receive():
            try:
                return next(parts)
            except StopIteration:
                await asyncio.sleep(0.01)
                return {"type": "http.disconnect"}

        async def send(message):
            pass

        with slots.acquire():  # the only slot is busy, so the request queues and then disconnects
            await slots.CompileSlotMiddleware(app)({"type": "http", "method": "POST", "path": "/api/compile"}, receive, send)
        return reached

    assert asyncio.run(scenario()) == []
    assert slots.in_use() == 0 and slots.stats()["abandoned"] >= 1


def test_invalid_settings_fall_back_to_defaults(monkeypatch, tmp_path):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_QUEUE_SECONDS", "soon")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_LEASE_SECONDS", "forever")
    assert slots.queue_seconds() == 10.0 and slots.lease_seconds() == 15.0
    monkeypatch.delenv("NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_DIR")
    assert slots.slot_dir().name.startswith("notebook2api-compile-slots-")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_MAX_CONCURRENT_COMPILES", "0")
    assert slots.in_use() == 0


def test_a_lease_reclaimed_while_held_is_noticed_by_its_heartbeat(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_LEASE_SECONDS", "0.6")
    slot = slots._try_lock(2)
    with slots._lease_db() as conn:
        conn.execute("DELETE FROM leases")
    deadline = time.time() + 5
    while not slot.lost and time.time() < deadline:
        time.sleep(0.05)
    assert slot.lost
    slot.release()


def test_database_errors_never_leak_a_slot_or_crash_the_heartbeat(monkeypatch):
    slot = slots._try_lock(2)
    real = slots._lease_db
    monkeypatch.setattr(slots, "_lease_db", lambda: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    slot.release()  # the row is left to expire; releasing must not raise
    monkeypatch.setattr(slots, "_lease_db", real)
    assert slots.in_use() == 1  # still recorded, so it can only be reclaimed by expiry, never double-counted
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_LEASE_SECONDS", "0.5")
    beat = slots._LeaseSlot("missing", 0.3)
    monkeypatch.setattr(slots, "_lease_db", lambda: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    time.sleep(0.4)
    assert not beat.lost  # an unreadable database is retried, not treated as a lost lease
    beat.release()


def test_a_failure_while_taking_a_lease_rolls_back(monkeypatch):
    monkeypatch.setattr(slots, "_purge_dead", lambda conn: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        slots._try_lock(2)
    monkeypatch.undo()
    assert slots.in_use() == 0


def test_liveness_checks_cover_every_platform_answer(monkeypatch):
    assert slots._pid_alive(os.getpid()) and not slots._pid_alive(2 ** 22 + 12345)
    monkeypatch.setattr(os, "kill", lambda pid, sig: (_ for _ in ()).throw(PermissionError()))
    assert slots._pid_alive(1)  # exists but belongs to someone else
    monkeypatch.setattr(os, "name", "nt")
    assert slots._pid_alive(2 ** 22 + 12345)  # cannot be probed on this platform: expiry decides


def test_a_failing_compile_through_the_middleware_releases_the_slot(monkeypatch):
    import asyncio

    async def scenario():
        async def app(scope, receive, send):
            raise RuntimeError("compile blew up")

        sent = iter([{"type": "http.request", "body": b"", "more_body": False}])

        async def receive():
            return next(sent)

        with pytest.raises(RuntimeError):
            await slots.CompileSlotMiddleware(app)({"type": "http", "method": "POST", "path": "/api/compile"}, receive,
                                                   lambda message: asyncio.sleep(0))

    asyncio.run(scenario())
    assert slots.in_use() == 0


def test_a_disconnect_before_the_body_is_complete_is_abandoned():
    import asyncio

    async def scenario():
        async def receive():
            return {"type": "http.disconnect"}

        await slots.CompileSlotMiddleware(lambda *a: None)({"type": "http", "method": "POST", "path": "/api/compile"}, receive,
                                                           lambda message: asyncio.sleep(0))

    before = slots.stats()["abandoned"]
    asyncio.run(scenario())
    assert slots.stats()["abandoned"] == before + 1
