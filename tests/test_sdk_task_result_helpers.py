"""Generated SDKs give each background endpoint a typed `<op>_result` helper: it submits, waits, and returns only the
task's result, or raises TaskFailedError carrying the task_id, error, error_type and error_location."""
import json
import os
import shutil
import subprocess

import pytest

from backend.exporters.sdk_generator import generate_python_sdk, generate_typescript_sdk
from tests.live_service import KEY, serving

CELLS = ("from dataclasses import dataclass\n@dataclass\nclass Total:\n    total: int\n",
         "# notebook-to-api: background\ndef add_up(items: list[int]) -> Total:\n    if not items:\n"
         "        raise ValueError('nothing to add')\n    return Total(sum(items))\n")
NODE_BIN = "/opt/node22/bin"


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    base = tmp_path_factory.mktemp("sdk_task_result")
    with serving(base, *CELLS) as (url, served):
        yield base, url, served


def test_python_result_helper_returns_the_result_or_raises(live):
    base, url, served = live
    generate_python_sdk(served, str(base / "client.py"))
    source = (base / "client.py").read_text()
    assert "def add_up_result(self, payload: AddUpRequest" in source and "-> TotalType:" in source.split("def add_up_result")[1].split("\n")[0]
    namespace: dict = {}
    exec(compile(source, "client.py", "exec"), namespace)
    client = namespace["NotebookAPIClient"](url, api_key=KEY)
    assert client.add_up_result({"items": [1, 2, 3]}, poll_interval=0.05, timeout=20) == {"total": 6}
    with pytest.raises(namespace["TaskFailedError"]) as caught:
        client.add_up_result({"items": []}, poll_interval=0.05, timeout=20)
    failure = caught.value
    assert failure.status == "failed" and failure.task_id and failure.error_type == "ValueError"
    assert "nothing to add" in failure.error and failure.error_location and "cell" in failure.error_location.lower()
    assert failure.record["task_id"] == failure.task_id


def test_result_helper_name_never_shadows_a_notebook_endpoint(tmp_path):
    spec = {"openapi": "3.1.0", "info": {"title": "t", "version": "1"}, "paths": {
        "/job": {"post": {"operationId": "job", "x-notebook-to-api-async": True, "responses": {}}},
        "/job_result": {"post": {"operationId": "job_result", "responses": {}}}}}
    (tmp_path / "o.json").write_text(json.dumps(spec))
    generate_python_sdk(str(tmp_path / "o.json"), str(tmp_path / "c.py"))
    source = (tmp_path / "c.py").read_text()
    assert "def job_result(" in source and "def job_result_2(" in source


TS_SCRIPT = """
declare const process: any;
import { NotebookAPIClient, TaskFailedError } from "./typescript_client";
const [url, key] = process.argv.slice(2);
async function main() {
  const client = new NotebookAPIClient(url, { apiKey: key, maxRetries: 0 });
  const out: Record<string, unknown> = {};
  const total: number = (await client.add_up_result({ items: [1, 2, 3] }, undefined, { pollIntervalMs: 50 })).total;
  out.total = total;
  try {
    await client.add_up_result({ items: [] }, undefined, { pollIntervalMs: 50 });
    out.failed = "no error";
  } catch (e) {
    const f = e as TaskFailedError;
    out.failed = { isTaskFailed: e instanceof TaskFailedError, status: f.status, errorType: f.errorType,
                   hasId: !!f.taskId, hasLocation: !!f.errorLocation, error: f.error };
  }
  console.log(JSON.stringify(out));
}
main().catch((e) => { console.error(e); process.exit(1); });
"""


@pytest.mark.skipif(not (shutil.which("tsc") or os.path.exists(NODE_BIN + "/tsc")), reason="needs tsc and node")
def test_typescript_result_helper_returns_the_result_or_throws(live):
    base, url, served = live
    env = {**os.environ, "PATH": NODE_BIN + ":" + os.environ.get("PATH", "")}
    ts_dir = base / "ts"
    ts_dir.mkdir(exist_ok=True)
    generate_typescript_sdk(served, str(ts_dir / "typescript_client.ts"))
    (ts_dir / "main.ts").write_text(TS_SCRIPT, encoding="utf-8")
    compiled = subprocess.run(["tsc", "--strict", "--target", "es2022", "--module", "commonjs", "--lib", "es2022,dom",
                               "--skipLibCheck", "--outDir", str(ts_dir / "js"), str(ts_dir / "main.ts")],
                              capture_output=True, text=True, timeout=180, env=env)
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    ran = subprocess.run(["node", str(ts_dir / "js" / "main.js"), url, KEY], capture_output=True, text=True, timeout=60, env=env)
    assert ran.returncode == 0, ran.stderr
    out = json.loads(ran.stdout.strip().splitlines()[-1])
    assert out["total"] == 6
    failed = out["failed"]
    assert failed["isTaskFailed"] and failed["status"] == "failed" and failed["errorType"] == "ValueError"
    assert failed["hasId"] and failed["hasLocation"] and "nothing to add" in failed["error"]
