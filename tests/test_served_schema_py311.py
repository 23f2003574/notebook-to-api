"""Served result schemas holding NamedTuples are typed on every supported Python (3.11 needs typing_extensions'
TypedDict for pydantic), including inside TypedDicts, Optionals and dicts."""
import json

from backend.exporters.openapi_contract import compare_contracts, normalize_schema
from tests.live_service import serving

CELLS = (
    "from dataclasses import dataclass\nfrom typing import NamedTuple, Optional, TypedDict\n"
    "class Pt(NamedTuple):\n    x: int\n    y: int\n"
    "class Row(TypedDict):\n    at: Pt\n    label: str\n"
    "@dataclass\nclass Box:\n    corner: Optional[Pt]\n",
    "def row(n: int) -> Row:\n    return {'at': Pt(n, n), 'label': 'r'}\n",
    "def box(n: int) -> Box:\n    return Box(Pt(n, 1) if n else None)\n",
    "def by_name(n: int) -> dict[str, list[Pt]]:\n    return {'a': [Pt(n, n)]}\n",
)


def _result(doc, path):
    schema = doc["paths"][path]["post"]["responses"]["200"]["content"]["application/json"]["schema"]
    return normalize_schema(doc, schema)["properties"]["result"]


def test_namedtuples_in_typeddicts_optionals_and_dicts_are_served_as_objects(tmp_path):
    with serving(tmp_path, *CELLS, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (_, served_path):
        served = json.loads(open(served_path).read())
    static = json.loads((tmp_path / "livesvc" / "openapi.json").read_text())
    assert _result(served, "/row")["properties"]["at"]["properties"]["x"]["type"] == "integer"
    corner = _result(served, "/box")["properties"]["corner"]
    assert {"type": "null"} in corner["anyOf"] and any(b.get("type") == "object" for b in corner["anyOf"])
    assert _result(served, "/by_name")["additionalProperties"]["items"]["type"] == "object"
    drift = [line for line in compare_contracts(static, served) if any(p in line for p in ("/row", "/box", "/by_name"))]
    assert not drift, drift
