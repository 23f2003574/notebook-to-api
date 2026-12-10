"""The generated async Python and TypeScript SDKs against a real generated app over real HTTP (uvicorn subprocess)."""
import asyncio
import json
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import nbformat
import pytest

from backend.compiler import compile_notebook
from backend.exporters.async_python_sdk import generate_python_async_sdk
from backend.exporters.sdk_generator import generate_typescript_sdk

SOURCE = '''
def add(a: int, b: int = 2) -> int:
    return a + b

def boom(x: int) -> int:
    raise ValueError("kaboom")

# notebook-to-api: background
def slow_total(items: list[int]) -> int:
    return sum(items)
'''
KEY = "live-sdk-key-123456"


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    base = tmp_path_factory.mktemp("live_async_ts")
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell(SOURCE))
    nbformat.write(nb, str(base / "nb.ipynb"))
    compile_notebook(str(base / "nb.ipynb"), str(base / "livesvc"))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    env = {"PATH": "/usr/bin:/usr/local/bin", "NOTEBOOK_API_KEY": KEY, "NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS": "0",
           "HOME": str(base), "PYTHONPATH": ":".join(sys.path)}
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "livesvc.app:app", "--port", str(port), "--log-level", "warning"],
                            cwd=base, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    url = f"http://127.0.0.1:{port}"
    try:
        request = urllib.request.Request(f"{url}/openapi.json", headers={"X-API-Key": KEY})
        for _ in range(100):
            try:
                spec = urllib.request.urlopen(request, timeout=1).read().decode()
                break
            except (urllib.error.URLError, OSError):
                time.sleep(0.2)
        else:
            pytest.fail("generated app did not start: " + (proc.stderr.read1(2000).decode() if proc.poll() is not None else "timeout"))
        (base / "openapi.json").write_text(spec, encoding="utf-8")
        yield base, url
    finally:
        proc.terminate()
        proc.wait(10)


@pytest.fixture(scope="module")
def async_client(live):
    pytest.importorskip("httpx")
    base, url = live
    generate_python_async_sdk(str(base / "openapi.json"), str(base / "async_client.py"))
    namespace: dict = {}
    exec(compile((base / "async_client.py").read_text(encoding="utf-8"), "async_client.py", "exec"), namespace)
    return namespace["AsyncNotebookAPIClient"], url


def test_async_client_calls_defaults_and_errors_over_real_http(async_client):
    client_cls, url = async_client

    async def scenario():
        client = client_cls(url, api_key=KEY)
        assert await client.add({"a": 1}) == {"result": 3}
        assert await client.add({"a": 1, "b": 10}) == {"result": 11}
        with pytest.raises(Exception, match="422"):
            await client.add({"a": "x"})
        with pytest.raises(Exception, match="500|kaboom"):
            await client.boom({"x": 1})
        with pytest.raises(Exception, match="401"):
            await client_cls(url, api_key="wrong-key-0000000000").add({"a": 1})

    asyncio.run(scenario())


def test_async_client_runs_a_background_task_to_completion(async_client):
    client_cls, url = async_client

    async def scenario():
        client = client_cls(url, api_key=KEY)
        submitted = await client.slow_total({"items": [1, 2, 3]})
        assert submitted["status"] == "processing"
        done = await client.wait_for_task(submitted["task_id"], poll_interval=0.05, timeout=20)
        assert done["status"] == "completed" and done["result"] == 6

    asyncio.run(scenario())


TS_SCRIPT = """
declare const process: any;
import { NotebookAPIClient } from "./typescript_client";
const [url, key] = process.argv.slice(2);
const out: Record<string, unknown> = {};
async function main() {
  const client = new NotebookAPIClient(url, { apiKey: key, maxRetries: 0 });
  out.add = await client.add({ a: 1 });
  out.addB = await client.add({ a: 1, b: 10 });
  for (const [name, run] of [
    ["invalid", () => client.add({ a: "x" } as any)],
    ["boom", () => client.boom({ x: 1 })],
    ["wrongKey", () => new NotebookAPIClient(url, { apiKey: "wrong-key-0000000000", maxRetries: 0 }).add({ a: 1 })],
  ] as [string, () => Promise<unknown>][]) {
    try { await run(); out[name] = "no error"; } catch (e: any) { out[name] = String(e.message ?? e) + " status=" + e.status; }
  }
  const submitted: any = await client.slow_total({ items: [1, 2, 3] });
  out.submitted = submitted.status;
  out.done = await client.waitForTask(submitted.task_id, { pollIntervalMs: 50, timeoutMs: 20000 });
  console.log(JSON.stringify(out));
}
main().catch((e) => { console.error(e); process.exit(1); });
"""


@pytest.mark.skipif(not (shutil.which("tsc") and shutil.which("node")), reason="needs tsc and node")
def test_typescript_client_compiles_and_talks_to_the_live_app(live):
    base, url = live
    ts_dir = base / "ts"
    ts_dir.mkdir(exist_ok=True)
    generate_typescript_sdk(str(base / "openapi.json"), str(ts_dir / "typescript_client.ts"))
    (ts_dir / "main.ts").write_text(TS_SCRIPT, encoding="utf-8")
    compiled = subprocess.run(["tsc", "--target", "es2022", "--module", "commonjs", "--lib", "es2022,dom", "--skipLibCheck",
                               "--outDir", str(ts_dir / "js"),
                               str(ts_dir / "main.ts")], capture_output=True, text=True, timeout=180)
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    ran = subprocess.run(["node", str(ts_dir / "js" / "main.js"), url, KEY], capture_output=True, text=True, timeout=60)
    assert ran.returncode == 0, ran.stderr
    out = json.loads(ran.stdout.strip().splitlines()[-1])
    assert out["add"] == {"result": 3} and out["addB"] == {"result": 11}
    assert "422" in out["invalid"] and "401" in out["wrongKey"] and ("500" in out["boom"] or "kaboom" in out["boom"])
    assert out["submitted"] == "processing" and out["done"]["status"] == "completed" and out["done"]["result"] == 6
