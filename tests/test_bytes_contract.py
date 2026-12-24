"""Bytes are described as they travel: a bytes, bytearray or binary-file parameter is a base64 string (or data: URI)
in both contracts, and a bytes result is text or a data: URI, never claimed to be base64. A strict client that
trusted `format: byte` on a result would base64-decode UTF-8 text into garbage."""
import base64
import json
import urllib.request

from backend.exporters.openapi_contract import compare_contracts, normalize_schema
from tests.live_service import KEY, serving

CELLS = (
    "import io\nfrom typing import Optional\n",
    "def up(data: bytes, maybe: Optional[bytes] = None, arr: bytearray = b'', f: io.BytesIO = None) -> int:\n    return len(data)\n",
    "def up2(f: io.BytesIO, g: bytes | None, h: bytes = b'ab') -> int:\n    return len(f.read())\n",
    "def text(n: int) -> bytes:\n    return b'hi' * n\n",
    "def png(n: int) -> Optional[bytes]:\n    return b'\\x89PNG\\r\\n\\x1a\\n' + bytes([n])\n",
    "def many(n: int) -> list[bytes]:\n    return [b'a'] * n\n",
)


def _call(url, path, body):
    request = urllib.request.Request(f"{url}{path}", data=json.dumps(body).encode(),
                                     headers={"X-API-Key": KEY, "Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(request, timeout=60).read())["result"]


def _result(doc, path):
    schema = doc["paths"][path]["post"]["responses"]["200"]["content"]["application/json"]["schema"]
    return normalize_schema(doc, schema)["properties"]["result"]


def test_bytes_requests_and_results_are_described_as_sent(tmp_path):
    with serving(tmp_path, *CELLS, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (url, served_path):
        assert _call(url, "/up", {"data": base64.b64encode(b"abc").decode()}) == 3
        assert _call(url, "/up2", {"f": base64.b64encode(b"hello").decode(), "g": None}) == 5
        assert _call(url, "/text", {"n": 2}) == "hihi"  # UTF-8 text, not base64
        assert _call(url, "/png", {"n": 1}).startswith("data:image/png;base64,")
        served = json.loads(open(served_path).read())
    static = json.loads(open(tmp_path / "livesvc" / "openapi.json").read())
    assert not compare_contracts(static, served)
    for doc in (static, served):
        body = normalize_schema(doc, doc["paths"]["/up"]["post"]["requestBody"]["content"]["application/json"]["schema"])
        assert body["properties"]["data"] == {"type": "string", "format": "byte", "contentEncoding": "base64"}
        assert body["properties"]["arr"]["default"] == ""
        assert "format" not in json.dumps(_result(doc, "/text")) and _result(doc, "/text")["type"] == "string"
        assert "byte" not in json.dumps([_result(doc, "/png"), _result(doc, "/many")])
        assert "data: URI" in json.dumps(doc["paths"]["/text"])
    assert "x-unsupported-type" not in json.dumps(static["paths"]["/up"])
