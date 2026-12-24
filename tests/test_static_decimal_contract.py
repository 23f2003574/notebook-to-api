"""A Decimal inside a pydantic model that is only ever returned is a string in the compile-time contract, as pydantic
sends it and the running app publishes it; a required one is not nullable. Models a request also sends, dataclasses
and TypedDicts keep number-or-string."""
import json
import urllib.request

from backend.exporters.openapi_contract import compare_contracts
from tests.live_service import KEY, serving

CELLS = (
    "from dataclasses import dataclass\nfrom decimal import Decimal\nfrom typing import Optional\nfrom pydantic import BaseModel\n",
    "class Bill(BaseModel):\n    total: Decimal\n    tip: Optional[Decimal] = None\n    parts: list[Decimal] = []\n",
    "class Price(BaseModel):\n    amount: Decimal\n",
    "@dataclass\nclass Row:\n    value: Decimal\n",
    "def bill(n: int) -> Bill:\n    return Bill(total=Decimal(n) / 4, parts=[Decimal('1.5')])\n",
    "def echo(p: Price) -> Price:\n    return p\n",
    "def row(n: int) -> Row:\n    return Row(Decimal(n))\n",
)


def test_decimals_in_returned_pydantic_models_are_strings(tmp_path):
    with serving(tmp_path, *CELLS, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (url, served_path):
        request = urllib.request.Request(f"{url}/bill", data=b'{"n": 1}',
                                         headers={"X-API-Key": KEY, "Content-Type": "application/json"})
        sent = json.loads(urllib.request.urlopen(request, timeout=60).read())["result"]
        row = urllib.request.Request(f"{url}/row", data=b'{"n": 2}', headers={"X-API-Key": KEY, "Content-Type": "application/json"})
        assert json.loads(urllib.request.urlopen(row, timeout=60).read())["result"] == {"value": 2}  # a dataclass sends a number
        served = json.loads(open(served_path).read())
    static = json.loads(open(tmp_path / "livesvc" / "openapi.json").read())
    bill = static["components"]["schemas"]["Bill"]["properties"]
    assert sent["total"] == "0.25" and sent["parts"] == ["1.5"]
    assert bill["total"] == {"type": "string"}
    assert bill["tip"]["anyOf"] == [{"type": "string"}, {"type": "null"}]
    assert bill["parts"]["items"] == {"type": "string"}
    assert {"type": "number"} in static["components"]["schemas"]["Price"]["properties"]["amount"]["anyOf"]
    assert "pydantic-decimal" not in json.dumps(static)
    assert not compare_contracts(static, served)
