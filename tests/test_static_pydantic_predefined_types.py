"""pydantic's predefined types (PositiveInt, NonNegativeFloat, StrictStr, conset, HttpUrl, ...) are published by the
compile-time contract as pydantic describes them, instead of as an unconstrained value."""
import json

import pytest

from backend.exporters.openapi_contract import compare_contracts
from backend.exporters.static_openapi import type_schema
from tests.live_service import serving


@pytest.mark.parametrize("annotation, expected", [
    ("PositiveInt", {"type": "integer", "exclusiveMinimum": 0}), ("pydantic.NegativeInt", {"type": "integer", "exclusiveMaximum": 0}),
    ("NonNegativeInt", {"type": "integer", "minimum": 0}), ("NonPositiveFloat", {"type": "number", "maximum": 0}),
    ("PositiveFloat", {"type": "number", "exclusiveMinimum": 0}), ("StrictStr", {"type": "string"}),
    ("StrictBool", {"type": "boolean"}), ("Optional[StrictInt]", {"anyOf": [{"type": "integer"}, {"type": "null"}]}),
    ("list[PositiveInt]", {"type": "array", "items": {"type": "integer", "exclusiveMinimum": 0}}),
    ("conset(str, min_length=1)", {"type": "array", "items": {"type": "string"}, "uniqueItems": True, "minItems": 1}),
    ("confrozenset(int, max_length=3)", {"type": "array", "items": {"type": "integer"}, "uniqueItems": True, "maxItems": 3}),
    ("HttpUrl", {"type": "string", "maxLength": 2083, "minLength": 1, "format": "uri"})])
def test_predefined_types_have_their_pydantic_schema(annotation, expected):
    assert type_schema(annotation) == expected


def test_a_model_of_the_notebook_with_the_same_name_wins():
    models = {"PositiveInt": {"kind": "pydantic", "fields": []}}
    assert type_schema("PositiveInt", None, models, set()).get("$ref") == "#/components/schemas/PositiveInt"


NB = """
from typing import Optional

from pydantic import BaseModel, HttpUrl, NonNegativeFloat, PositiveInt, StrictStr, conset


class Item(BaseModel):
    id: PositiveInt = 1
    score: NonNegativeFloat = 0.0
    name: StrictStr = "n"
    tags: conset(str) = set()
    url: Optional[HttpUrl] = None


def keep(x: Item, count: PositiveInt = 3) -> Item:
    return x
"""


def test_the_static_and_served_contracts_agree(tmp_path):
    with serving(tmp_path, NB, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (_, served):
        static = json.load(open(tmp_path / "livesvc" / "openapi.json"))
        runtime = json.load(open(served))
    assert compare_contracts(static, runtime) == []
