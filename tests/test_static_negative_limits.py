"""Negative limits reach the compile-time schema the way the running app publishes them: literal ones, named
constants, on parameters, model fields and Annotated results alike, and the contract checker finds no drift."""
import json

from backend.exporters.openapi_contract import compare_contracts, normalize_schema
from tests.live_service import serving

CELLS = (
    "from typing import Annotated\nfrom pydantic import BaseModel, Field\nLOWEST = -10\n",
    "class Reading(BaseModel):\n    celsius: float = Field(ge=-273.15, le=+1000)\n    offset: int = Field(gt=LOWEST, lt=-1)\n",
    "def clamp(x: Annotated[int, Field(ge=-5, le=5)] = -2) -> Annotated[int, Field(ge=LOWEST)]:\n    return max(-5, min(5, x))\n",
    "def record(r: Reading) -> Reading:\n    return r\n",
)


def test_negative_limits_are_in_the_compile_time_schema(tmp_path):
    with serving(tmp_path, *CELLS, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (_, served_path):
        served = json.loads(open(served_path).read())
    static = json.loads(open(tmp_path / "livesvc" / "openapi.json").read())
    reading = normalize_schema(static, {"$ref": "#/components/schemas/Reading"})["properties"]
    assert reading["celsius"]["minimum"] == -273.15 and reading["celsius"]["maximum"] == 1000
    assert reading["offset"]["exclusiveMinimum"] == -10 and reading["offset"]["exclusiveMaximum"] == -1
    body = static["paths"]["/clamp"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    x = normalize_schema(static, body)["properties"]["x"]
    assert (x["minimum"], x["maximum"], x["default"]) == (-5, 5, -2)
    assert not compare_contracts(static, served)
