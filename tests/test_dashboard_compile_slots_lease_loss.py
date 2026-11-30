"""A compile stops when it loses its slot lease; oversized bodies and the default slot directory are handled."""
import asyncio
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from backend import dashboard_compile_slots as slots
from backend.runtime import isolated_execution as iso


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_MAX_CONCURRENT_COMPILES", "1")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_QUEUE_SECONDS", "0")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_BACKEND", "lease")
    for key in slots._STATS:
        slots._STATS[key] = 0


def _client(handler):
    app = Starlette(routes=[Route("/api/compile", handler, methods=["POST"])])
    return TestClient(slots.CompileSlotMiddleware(app))


def test_a_compile_is_stopped_when_its_lease_is_lost(monkeypatch, tmp_path):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_LEASE_SECONDS", "0.6")
    finished = []

    async def slow(request):
        try:
            await asyncio.sleep(20)
        finally:
            finished.append("ended")
        return JSONResponse({"ok": True})

    def steal():
        for _ in range(100):
            time.sleep(0.05)
            if (tmp_path / "slots" / "leases.db").exists() and slots.in_use() == 1:
                with sqlite3.connect(tmp_path / "slots" / "leases.db") as conn:
                    conn.execute("DELETE FROM leases")
                return

    threading.Thread(target=steal, daemon=True).start()
    started = time.monotonic()
    response = _client(slow).post("/api/compile", json={})
    assert response.status_code == 503 and "lease was lost" in response.json()["detail"]
    assert time.monotonic() - started < 10 and finished == ["ended"]
    assert slots.in_use() == 0


def test_a_normal_compile_still_completes():
    async def quick(request):
        return JSONResponse({"ok": True})

    assert _client(quick).post("/api/compile", json={}).status_code == 200
    assert slots.stats()["completed"] == 1 and slots.in_use() == 0


def test_an_oversized_compile_body_is_refused_with_413(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_MAX_COMPILE_BODY_BYTES", "64")

    async def quick(request):
        return JSONResponse({"ok": True})

    client = _client(quick)
    assert client.post("/api/compile", content=b"x" * 500).status_code == 413
    assert client.post("/api/compile", json={"a": 1}).status_code == 200
    assert slots.in_use() == 0


def test_retry_after_is_the_time_until_the_soonest_lease_expires(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_LEASE_SECONDS", "30")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_COMPILE_QUEUE_SECONDS", "2")
    handle = slots._try_lock(1)
    try:
        assert 27 <= slots.retry_after_seconds() <= 30
    finally:
        handle.release()
    assert slots.retry_after_seconds() == 2


def test_the_default_slot_directory_is_hidden_from_notebook_code(monkeypatch, tmp_path):
    monkeypatch.delenv("NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_DIR")
    monkeypatch.setenv("NOTEBOOK2API_GOVERNANCE_DATABASE_PATH", str(tmp_path / "data" / "audit.db"))
    default = iso.default_compile_slot_dir()
    assert default == str(tmp_path / "data" / "compile-slots") and str(slots.slot_dir()) == default
    (tmp_path / "data" / "compile-slots").mkdir(parents=True)
    env = {"NOTEBOOK2API_GOVERNANCE_DATABASE_PATH": str(tmp_path / "data" / "audit.db")}
    assert iso.os.path.realpath(default) in iso.protected_paths(env)
    assert str(tmp_path) not in iso.protected_paths(env)
