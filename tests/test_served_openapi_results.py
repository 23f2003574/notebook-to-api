"""The served /openapi.json types a result the way the compile-time contract does, so the two never drift."""
import json

from backend.exporters.openapi_contract import compare_contracts, normalize_schema
from tests.live_service import serving

CELLS = (
    "from dataclasses import dataclass\nfrom typing import NamedTuple\n"
    "class Pt(NamedTuple):\n    x: int\n    y: int\n"
    "@dataclass\nclass Box:\n    corner: Pt\n    label: str\n"
    "@dataclass\nclass Crate:\n    boxes: list[Box]\n",
    "def pts(n: int) -> list[Pt]:\n    return [Pt(i, i) for i in range(n)]\n",
    "def blob(n: int) -> bytes:\n    return b'x' * n\n",
    "def box(n: int) -> Box:\n    return Box(Pt(n, n), 'b')\n",
    "def crate(n: int) -> Crate:\n    return Crate([Box(Pt(i, i), 'b') for i in range(n)])\n",
)


def _result(doc, path):
    schema = doc["paths"][path]["post"]["responses"]["200"]["content"]["application/json"]["schema"]
    return normalize_schema(doc, schema)["properties"]["result"]


def test_served_result_schemas_are_typed_and_match_the_contract(tmp_path):
    with serving(tmp_path, *CELLS, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (_, served_path):
        served = json.loads(open(served_path).read())
    static = json.loads((tmp_path / "livesvc" / "openapi.json").read_text())
    pts = _result(served, "/pts")
    assert pts["type"] == "array" and pts["items"]["type"] == "object"
    assert set(pts["items"]["properties"]) == {"x", "y"} and pts["items"]["additionalProperties"] is False
    assert _result(served, "/blob") == {"type": "string"}  # text or a data: URI, never claimed to be base64
    assert _result(served, "/box")["properties"]["corner"]["type"] == "object"
    assert _result(served, "/crate")["properties"]["boxes"]["items"]["properties"]["corner"]["type"] == "object"
    drift = [line for line in compare_contracts(static, served) if any(p in line for p in ("/pts", "/blob", "/box", "/crate"))]
    assert not drift, drift
