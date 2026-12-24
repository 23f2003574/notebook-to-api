"""A failed call through the generated TypeScript client keeps the server's diagnostics headers on the error."""
import json
import os
import shutil
import subprocess

import pytest

from backend.exporters.sdk_generator import generate_typescript_sdk
from tests.live_service import KEY, serving

NODE = shutil.which("node") or ("/opt/node22/bin/node" if os.path.exists("/opt/node22/bin/node") else None)
pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node to run the TypeScript client")

RUNNER = """
import { NotebookAPIClient } from %(sdk)s;
%(stub)s
const client: any = new NotebookAPIClient(process.env.N2A_BASE as string, { apiKey: process.env.N2A_KEY, maxRetries: 0 });
try {
  await client.div({ n: 0 });
  console.log("N2A " + JSON.stringify({ ok: true }));
} catch (error: any) {
  console.log("N2A " + JSON.stringify({ status: error.status, errorType: error.errorType ?? null, errorLocation: error.errorLocation ?? null,
                                         errorCategory: error.errorCategory ?? null, requestId: error.requestId ?? null }));
}
"""


def _run(tmp_path, contract, url, stub=""):
    sdk = tmp_path / "client.ts"
    generate_typescript_sdk(contract, str(sdk))
    runner = tmp_path / "runner.ts"
    runner.write_text(RUNNER % {"sdk": json.dumps("file://" + str(sdk)), "stub": stub})
    proc = subprocess.run([NODE, "--experimental-strip-types", "--no-warnings", str(runner)], capture_output=True, text=True,
                          env={**os.environ, "N2A_BASE": url, "N2A_KEY": KEY}, timeout=300, cwd=tmp_path)
    line = next((x for x in proc.stdout.splitlines() if x.startswith("N2A ")), None)
    assert line, proc.stdout + proc.stderr
    return json.loads(line[4:])


def test_error_carries_type_location_category_and_request_id(tmp_path):
    with serving(tmp_path, "def div(n: int) -> float:\n    return 1 / n\n", NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (url, _):
        error = _run(tmp_path, str(tmp_path / "livesvc" / "openapi.json"), url)
    assert error["status"] == 500 and error["errorType"] == "ZeroDivisionError"
    assert "notebook cell 1, line 2" in error["errorLocation"] and error["errorCategory"] == "execution"
    assert error["requestId"]


def test_missing_headers_leave_the_fields_undefined(tmp_path):
    with serving(tmp_path, "def div(n: int) -> float:\n    return 1 / n\n", NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (url, _):
        contract = str(tmp_path / "livesvc" / "openapi.json")
    stub = 'globalThis.fetch = async () => new Response(JSON.stringify({ detail: "no" }), { status: 400, headers: { "x-error-type": "ValueError" } });'
    error = _run(tmp_path, contract, url, stub)
    assert error == {"status": 400, "errorType": "ValueError", "errorLocation": None, "errorCategory": None, "requestId": None}
