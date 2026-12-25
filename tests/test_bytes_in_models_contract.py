"""Bytes inside request and result models travel as top-level bytes do: a request field takes base64 or a data: URI
(and, as before, plain text that is neither), a result field is UTF-8 text or a data: URI, never a 500, and the
compile-time contract describes both exactly as the running app serves them."""
import base64
import json
import urllib.request

from backend.exporters.openapi_contract import compare_contracts
from backend.sdk_compat import check_sdk_compatibility
from tests.live_service import KEY, serving

CELLS = (
    "from dataclasses import dataclass\nfrom typing import Optional\nfrom pydantic import BaseModel, ConfigDict\n",
    "class Blob(BaseModel):\n    data: bytes\n    note: Optional[str] = None\n",
    "class Bundle(BaseModel):\n    blobs: list[Blob] = []\n    maybe: Optional[bytes] = None\n    parts: list[bytes] = []\n"
    "    named: dict[str, bytes] = {}\n",
    "class Native(BaseModel):\n    model_config = ConfigDict(val_json_bytes='base64')\n    data: bytes\n",
    "@dataclass\nclass Packet:\n    raw: bytes\n    extra: Optional[bytes] = None\n",
    "def echo(b: Blob) -> int:\n    return len(b.data)\n",
    "def bundle(b: Bundle) -> str:\n    return repr(([x.data for x in b.blobs], b.maybe, b.parts, b.named))\n",
    "def packet(p: Packet) -> str:\n    return p.raw.hex() + '|' + (p.extra.hex() if p.extra else '-')\n",
    "def native(n: Native) -> str:\n    return n.data.hex()\n",
    "def give(n: int) -> Blob:\n    return Blob(data=b'\\xff\\xfe' if n else b'text')\n",
    "def roundtrip(b: Blob) -> Blob:\n    return b\n",
    "def give_packet(n: int) -> Packet:\n    return Packet(b'\\x89PNG\\r\\n\\x1a\\n' + bytes([n]), b'ok')\n",
    "def top(data: bytes) -> int:\n    return len(data)\n",
)
B64 = base64.b64encode(b"hi").decode()  # "aGk="


def _call(url, path, body):
    request = urllib.request.Request(f"{url}/{path}", data=json.dumps(body).encode(),
                                     headers={"X-API-Key": KEY, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"null")


def test_bytes_inside_models_are_decoded_sent_and_described_consistently(tmp_path):
    with serving(tmp_path, *CELLS, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (url, served_path):
        assert _call(url, "echo", {"b": {"data": B64}}) == (200, {"result": 2})  # base64, decoded once
        assert _call(url, "echo", {"b": {"data": "data:image/png;base64," + B64}}) == (200, {"result": 2})
        assert _call(url, "echo", {"b": {"data": "hello!"}}) == (200, {"result": 6})  # plain text, as before
        bundle = {"blobs": [{"data": B64}], "maybe": B64, "parts": [B64, "data:;base64,AAE="], "named": {"k": B64}}
        assert _call(url, "bundle", {"b": bundle})[1]["result"] == repr(([b"hi"], b"hi", [b"hi", b"\x00\x01"], {"k": b"hi"}))
        assert _call(url, "bundle", {"b": {}})[1]["result"] == repr(([], None, [], {}))
        assert _call(url, "packet", {"p": {"raw": "AAE="}}) == (200, {"result": "0001|-"})  # a dataclass too
        assert _call(url, "native", {"n": {"data": base64.b64encode(B64.encode()).decode()}})[1]["result"] == B64.encode().hex()
        assert _call(url, "give", {"n": 0}) == (200, {"result": {"data": "text", "note": None}})
        assert _call(url, "give", {"n": 1}) == (200, {"result": {"data": "data:application/octet-stream;base64,//4=", "note": None}})
        assert _call(url, "roundtrip", {"b": {"data": B64}})[1]["result"]["data"] == "hi"
        assert _call(url, "give_packet", {"n": 1})[1]["result"]["raw"].startswith("data:image/png;base64,")
        assert _call(url, "top", {"data": "not base64!"})[0] == 422  # top-level parameters stay strict
        contract = str(tmp_path / "livesvc" / "openapi.json")
        outcome = check_sdk_compatibility(contract, url, KEY)
        served = json.loads(open(served_path).read())
    static = json.load(open(contract))
    assert not compare_contracts(static, served)
    failing = {r["component"]: r["findings"] for r in outcome["components"] if r["status"] not in ("verified", "unsupported")}
    assert not failing, failing
    for doc in (static, served):
        schemas = doc["components"]["schemas"]
        assert schemas["Blob"]["properties"]["data"]["contentEncoding"] == "base64"  # what a request sends
        sent = schemas["BlobOutput"]["properties"]["data"]  # what a result holds
        assert sent["type"] == "string" and "format" not in sent and "data: URI" in sent["description"]
        assert "binary" not in json.dumps(doc) and "octet-stream\"" not in json.dumps(doc)
