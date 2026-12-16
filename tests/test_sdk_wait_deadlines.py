"""Generated SDK task waits measure their deadline on a monotonic clock, never sleep past it, and (TypeScript)
stop pausing as soon as the caller aborts."""
import json
import shutil
import subprocess
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from backend.exporters.sdk_generator import generate_python_sdk, generate_typescript_sdk

SCHEMA = {
    "openapi": "3.0.0",
    "info": {"title": "t", "version": "1"},
    "paths": {"/train_model": {"post": {"operationId": "train_model"}}},
}


def _python_client(tmp_path, monkeypatch, payload=None):
    schema = tmp_path / "openapi.json"
    schema.write_text(json.dumps(SCHEMA))
    output = tmp_path / "client.py"
    generate_python_sdk(str(schema), str(output))

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return payload or {"status": "processing"}

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.get = lambda url, headers=None, timeout=None: FakeResponse()
    monkeypatch.setitem(sys.modules, "requests", fake_requests)
    namespace = {}
    exec(compile(output.read_text(encoding="utf-8"), str(output), "exec"), namespace)
    return namespace, namespace["NotebookAPIClient"]("http://localhost:8000")


def test_python_wait_never_sleeps_past_its_deadline(tmp_path, monkeypatch):
    namespace, client = _python_client(tmp_path, monkeypatch)
    started = time.monotonic()

    with pytest.raises(TimeoutError):
        client.wait_for_task("abc", poll_interval=30, timeout=0.3)

    # It used to sleep a full 30-second poll interval before reporting a 0.3-second timeout.
    assert time.monotonic() - started < 5


def test_python_wait_is_unaffected_by_wall_clock_jumps(tmp_path, monkeypatch):
    namespace, client = _python_client(tmp_path, monkeypatch)
    jumps = iter([0.0, 10_000.0, -10_000.0] * 1000)
    real_time = namespace["time"].time
    # A wall clock that leaps forward and back by hours on every read.
    monkeypatch.setattr(namespace["time"], "time", lambda: real_time() + next(jumps))
    started = time.monotonic()

    with pytest.raises(TimeoutError):
        client.wait_for_task("abc", poll_interval=0.05, timeout=0.5)

    elapsed = time.monotonic() - started
    assert 0.45 <= elapsed < 5  # neither cut short by the forward jump nor stretched by the backward one


def test_python_wait_still_returns_a_finished_task(tmp_path, monkeypatch):
    namespace, client = _python_client(tmp_path, monkeypatch, payload={"status": "completed", "result": 1})

    assert client.wait_for_task("abc", poll_interval=30, timeout=5) == {"status": "completed", "result": 1}


def test_async_python_wait_never_sleeps_past_its_deadline(tmp_path):
    pytest.importorskip("httpx")
    import asyncio

    from backend.exporters.async_python_sdk import generate_python_async_sdk

    schema = tmp_path / "openapi.json"
    schema.write_text(json.dumps(SCHEMA))
    generate_python_async_sdk(str(schema), str(tmp_path / "async_client.py"))
    source = (tmp_path / "async_client.py").read_text()
    assert "time.time()" not in source.split("async def wait_for_task", 1)[1].split("\n    async def ", 1)[0]
    namespace = {}
    exec(compile(source, "async_client.py", "exec"), namespace)
    client = namespace["AsyncNotebookAPIClient"]("http://localhost:8000")

    async def processing(task_id):
        return {"status": "processing"}

    client.get_task = processing
    started = time.monotonic()

    async def wait():
        with pytest.raises(TimeoutError):
            await client.wait_for_task("abc", poll_interval=30, timeout=0.3)

    asyncio.run(wait())
    assert time.monotonic() - started < 5


def test_generated_sources_use_monotonic_clocks(tmp_path):
    schema = tmp_path / "openapi.json"
    schema.write_text(json.dumps(SCHEMA))
    generate_python_sdk(str(schema), str(tmp_path / "client.py"))
    generate_typescript_sdk(str(schema), str(tmp_path / "client.ts"))
    python_source = (tmp_path / "client.py").read_text()
    ts_source = (tmp_path / "client.ts").read_text()

    wait_body = python_source.split("def wait_for_task", 1)[1].split("\n    def ", 1)[0]
    assert "time.time()" not in wait_body and "time.monotonic()" in wait_body
    ts_wait = ts_source.split("async waitForTask", 1)[1].split("\n  async ", 1)[0]
    assert "Date.now()" not in ts_wait and "performance.now()" in ts_wait


@pytest.mark.skipif(not (shutil.which("tsc") and shutil.which("node")), reason="needs tsc and node")
def test_typescript_wait_respects_its_deadline_and_aborts_mid_pause(tmp_path):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"status": "processing"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    schema = tmp_path / "openapi.json"
    schema.write_text(json.dumps(SCHEMA))
    generate_typescript_sdk(str(schema), str(tmp_path / "typescript_client.ts"))
    (tmp_path / "main.ts").write_text(
        'import { NotebookAPIClient } from "./typescript_client";\n'
        "declare const process: any;\n"
        "async function main() {\n"
        "  const client = new NotebookAPIClient(process.argv[2], { apiKey: \"k\" });\n"
        "  let started = performance.now();\n"
        "  let timeout: any = null;\n"
        "  try { await client.waitForTask(\"t\", { pollIntervalMs: 30000, timeoutMs: 300 }); }\n"
        "  catch (e: any) { timeout = { isTimeout: e.isTimeout === true, ms: performance.now() - started }; }\n"
        "  const controller = new AbortController();\n"
        "  setTimeout(() => controller.abort(), 200);\n"
        "  started = performance.now();\n"
        "  let abortedAfter = -1;\n"
        "  try { await client.waitForTask(\"t\", { pollIntervalMs: 30000, timeoutMs: 60000, signal: controller.signal }); }\n"
        "  catch (e: any) { abortedAfter = performance.now() - started; }\n"
        "  console.log(JSON.stringify({ timeout, abortedAfter }));\n"
        "}\n"
        "main().catch((e) => { console.error(e); process.exit(1); });\n"
    )
    try:
        compiled = subprocess.run(
            ["tsc", "--target", "es2022", "--module", "commonjs", "--lib", "es2022,dom", "--skipLibCheck",
             "--outDir", str(tmp_path / "js"), str(tmp_path / "main.ts")],
            capture_output=True, text=True, timeout=180,
        )
        assert compiled.returncode == 0, compiled.stdout + compiled.stderr
        ran = subprocess.run(
            ["node", str(tmp_path / "js" / "main.js"), f"http://127.0.0.1:{server.server_port}"],
            capture_output=True, text=True, timeout=60,
        )
    finally:
        server.shutdown()
    assert ran.returncode == 0, ran.stderr
    out = json.loads(ran.stdout.strip().splitlines()[-1])
    assert out["timeout"]["isTimeout"] is True
    assert out["timeout"]["ms"] < 5000  # not a full 30-second poll interval
    assert 0 <= out["abortedAfter"] < 5000  # the abort ended the pause instead of waiting it out
