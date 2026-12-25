"""Generated SDKs take raw binary values for bytes parameters (also inside models): the Python client accepts bytes,
the TypeScript client Uint8Array / Blob, both still accept base64 or a data: URI, and each ships a decode helper."""
import json
import os
import shutil
import subprocess

import pytest

from backend.exporters.sdk_generator import generate_python_sdk, generate_typescript_sdk
from tests.live_service import KEY, serving

CELLS = ("from pydantic import BaseModel\nclass Upload(BaseModel):\n    name: str\n    data: bytes\n",
         "import hashlib\ndef digest(raw: bytes, upload: Upload) -> str:\n"
         "    return hashlib.sha256(raw).hexdigest()[:12] + ':' + upload.name + ':' + hashlib.sha256(upload.data).hexdigest()[:12]\n")
RAW, INNER = bytes(range(256)), b"\xff\x00\xfe binary"
NODE_BIN = "/opt/node22/bin"


def _expected():
    import hashlib

    return hashlib.sha256(RAW).hexdigest()[:12] + ":f:" + hashlib.sha256(INNER).hexdigest()[:12]


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    base = tmp_path_factory.mktemp("sdk_binary")
    with serving(base, *CELLS) as (url, served):
        yield base, url, served


def test_python_client_sends_raw_bytes_and_base64(live):
    base, url, served = live
    generate_python_sdk(served, str(base / "client.py"))
    source = (base / "client.py").read_text()
    assert "Union[bytes, str]" in source
    namespace: dict = {}
    exec(compile(source, "client.py", "exec"), namespace)
    client = namespace["NotebookAPIClient"](url, api_key=KEY)
    assert client.digest({"raw": RAW, "upload": {"name": "f", "data": INNER}})["result"] == _expected()
    encoded = namespace["encode_binary"](RAW)
    as_uri = "data:application/octet-stream;base64," + namespace["encode_binary"](INNER)
    assert client.digest({"raw": encoded, "upload": {"name": "f", "data": as_uri}})["result"] == _expected()
    decode = namespace["decode_binary"]
    assert decode(encoded) == RAW and decode(as_uri) == INNER and decode("data:,a%20b") == b"a b"
    with pytest.raises(ValueError):
        decode("not base64!")


TS_SCRIPT = """
declare const process: any;
import { NotebookAPIClient, decodeBinary, encodeBinary } from "./typescript_client";
const [url, key] = process.argv.slice(2);
async function main() {
  const client = new NotebookAPIClient(url, { apiKey: key, maxRetries: 0 });
  const raw = new Uint8Array(256).map((_, i) => i);
  const inner = new Uint8Array([0xff, 0x00, 0xfe, 0x20, 0x62, 0x69, 0x6e, 0x61, 0x72, 0x79]);
  const out: Record<string, unknown> = {};
  out.typed = ((await client.digest({ raw, upload: { name: "f", data: inner } })) as any).result;
  out.blob = ((await client.digest({ raw: new Blob([raw]), upload: { name: "f", data: new Blob([inner]) } })) as any).result;
  const asText = (await encodeBinary(inner)) as string;
  out.text = ((await client.digest({ raw: (await encodeBinary(raw)) as string,
                                     upload: { name: "f", data: "data:application/octet-stream;base64," + asText } })) as any).result;
  out.roundTrip = Array.from(decodeBinary("data:application/octet-stream;base64," + asText)).join(",") === Array.from(inner).join(",");
  try { decodeBinary("not base64!"); out.rejects = false; } catch { out.rejects = true; }
  console.log(JSON.stringify(out));
}
main().catch((e) => { console.error(e); process.exit(1); });
"""


@pytest.mark.skipif(not (shutil.which("tsc") or os.path.exists(NODE_BIN + "/tsc")), reason="needs tsc and node")
def test_typescript_client_sends_uint8array_blob_and_base64(live):
    base, url, served = live
    env = {**os.environ, "PATH": NODE_BIN + ":" + os.environ.get("PATH", "")}
    ts_dir = base / "ts"
    ts_dir.mkdir(exist_ok=True)
    generate_typescript_sdk(served, str(ts_dir / "typescript_client.ts"))
    assert "Uint8Array | Blob | string" in (ts_dir / "typescript_client.ts").read_text()
    (ts_dir / "main.ts").write_text(TS_SCRIPT, encoding="utf-8")
    compiled = subprocess.run(["tsc", "--strict", "--target", "es2022", "--module", "commonjs", "--lib", "es2022,dom",
                               "--skipLibCheck", "--outDir", str(ts_dir / "js"), str(ts_dir / "main.ts")],
                              capture_output=True, text=True, timeout=180, env=env)
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    ran = subprocess.run(["node", str(ts_dir / "js" / "main.js"), url, KEY], capture_output=True, text=True, timeout=60, env=env)
    assert ran.returncode == 0, ran.stderr
    out = json.loads(ran.stdout.strip().splitlines()[-1])
    assert out == {"typed": _expected(), "blob": _expected(), "text": _expected(), "roundTrip": True, "rejects": True}
