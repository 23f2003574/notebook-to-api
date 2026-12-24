"""multiple_of limits reach the compile-time openapi.json as multipleOf, as the running app enforces and serves them."""
import json

from backend.exporters.openapi_contract import compare_contracts, normalize_schema
from tests.live_service import serving

CELLS = (
    "from typing import Annotated\nfrom pydantic import BaseModel, Field\nSTEP = 5\n"
    "class Order(BaseModel):\n    qty: int = Field(multiple_of=STEP)\n    size: Annotated[float, Field(multiple_of=0.5, gt=0)]\n",
    "def place(order: Order) -> int:\n    return order.qty\n",
)


def _props(doc):
    body = doc["paths"]["/place"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    return normalize_schema(doc, body)["properties"]["order"]["properties"]


def test_multiple_of_is_in_the_contract_and_matches_the_served_schema(tmp_path):
    with serving(tmp_path, *CELLS, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (_, served_path):
        served = json.loads(open(served_path).read())
    static = json.loads((tmp_path / "livesvc" / "openapi.json").read_text())
    props = _props(static)
    assert props["qty"]["multipleOf"] == 5 and props["size"]["multipleOf"] == 0.5 and props["size"]["exclusiveMinimum"] == 0
    assert _props(served)["qty"]["multipleOf"] == 5
    drift = [line for line in compare_contracts(static, served) if "/place" in line]
    assert not drift, drift
