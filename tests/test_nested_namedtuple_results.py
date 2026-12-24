"""A NamedTuple nested in a returned dataclass or model is documented as the object it is sent as, for every client."""
import json

from backend.sdk_compat import check_sdk_compatibility
from tests.live_service import KEY, serving

CELLS = (
    "from dataclasses import dataclass\nfrom typing import NamedTuple, Optional\nfrom pydantic import BaseModel\n"
    "class Pt(NamedTuple):\n    x: int\n    y: int\n"
    "@dataclass\nclass Box:\n    corner: Pt\n    label: str\n"
    "@dataclass\nclass Shelf:\n    boxes: list[Box]\n    spare: Optional[Pt] = None\n"
    "class Pin(BaseModel):\n    at: Pt\n",
    "def box(n: int) -> Box:\n    return Box(Pt(n, n), 'b')\n",
    "def shelf(n: int) -> Shelf:\n    return Shelf([Box(Pt(i, i), 'b') for i in range(n)], Pt(0, 1))\n",
    "def pin(n: int) -> Pin:\n    return Pin(at=Pt(n, 1))\n",
    "def pts(n: int) -> list[Pt]:\n    return [Pt(i, i) for i in range(n)]\n",
    "def top(n: int) -> Pt:\n    return Pt(n, n)\n",
    "def move(b: Box) -> int:\n    return b.corner.x\n",
)


def test_nested_namedtuples_match_the_contract_for_all_clients(tmp_path):
    with serving(tmp_path, *CELLS, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (url, _):
        contract = str(tmp_path / "livesvc" / "openapi.json")
        outcome = check_sdk_compatibility(contract, url, KEY)
    failing = {r["component"]: r["findings"] for r in outcome["components"] if r["status"] not in ("verified", "unsupported")}
    assert not failing, failing
    doc = json.loads(open(contract).read())
    schemas = doc["components"]["schemas"]
    assert schemas["BoxResult"]["properties"]["corner"]["type"] == "object"
    assert schemas["Box"]["properties"]["corner"]["type"] == "array"  # what /move accepts is unchanged
    assert "PinResult" not in schemas  # a pydantic model sends its NamedTuples as arrays itself
    shelf = doc["paths"]["/shelf"]["post"]["responses"]["200"]["content"]["application/json"]["schema"]["properties"]["result"]
    assert shelf["$ref"].endswith("/ShelfResult") and "BoxResult" in json.dumps(schemas["ShelfResult"])


def test_a_model_named_like_the_variant_is_not_overwritten():
    from backend.exporters.static_openapi import result_component_name

    assert result_component_name("Box", {"Box": {}, "BoxResult": {}}) == "BoxResult_"
