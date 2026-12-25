"""A dict whose keys are enums, Literals, UUIDs or dates publishes the keys' schema as propertyNames, as the running app
does, so the live contract comparison reports no drift for it."""
import json

import pytest

from backend.exporters.openapi_contract import compare_contracts
from backend.exporters.static_openapi import type_schema
from tests.live_service import serving


@pytest.mark.parametrize("annotation, names", [
    ("dict[uuid.UUID, int]", {"format": "uuid"}), ("dict[date, int]", {"format": "date"}),
    ("Dict[datetime.datetime, int]", {"format": "date-time"}), ("dict[Literal['p', 'q'], int]", {"enum": ["p", "q"]}),
    ("Mapping[Literal[1, 2], str]", {"enum": [1, 2]})])
def test_key_schemas_become_property_names(annotation, names):
    assert type_schema(annotation)["propertyNames"] == names
    assert type_schema(annotation)["type"] == "object"


@pytest.mark.parametrize("annotation", ["dict[str, int]", "dict[int, int]", "dict[float, int]", "dict[tuple[int, int], int]", "dict[Opaque, int]", "dict[str]"])
def test_plain_and_unknown_keys_add_nothing(annotation):
    assert "propertyNames" not in type_schema(annotation)


def test_an_enum_key_names_the_enum_schema():
    models = {"Color": {"kind": "enum", "json_type": "string", "members": {"red": "red", "blue": "blue"}}}
    used: set[str] = set()
    schema = type_schema("dict[Color, int]", None, models, used)
    assert schema["propertyNames"] == {"$ref": "#/components/schemas/Color"} and used == {"Color"}


NB = """
import datetime as dt
import enum
import uuid
from typing import Literal


class Color(str, enum.Enum):
    red = "red"
    blue = "blue"


class Level(enum.IntEnum):
    low = 1
    high = 2


def paint(x: dict[Color, int]) -> dict[Color, int]:
    return x


def levels(x: dict[Level, list[Level]]) -> dict[Level, int]:
    return {k: 1 for k in x}


def ids(x: dict[uuid.UUID, int], d: dict[dt.date, int], t: dict[dt.datetime, int], lit: dict[Literal["p", "q"], int]) -> dict[dt.date, int]:
    return d


def plain(x: dict[int, str], y: dict[float, str], z: dict[str, str]) -> dict[int, str]:
    return x
"""


def test_the_static_and_served_contracts_agree(tmp_path):
    with serving(tmp_path, NB, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (_, served):
        static = json.load(open(tmp_path / "livesvc" / "openapi.json"))
        runtime = json.load(open(served))
    assert compare_contracts(static, runtime) == []
