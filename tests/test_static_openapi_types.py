"""The compile-time OpenAPI describes common Python annotations the way the compiled app's own (Pydantic) schema does."""
import importlib
import json
import sys

import nbformat
import pytest
from fastapi.testclient import TestClient

from backend.compiler import compile_notebook
from backend.exporters.static_openapi import build_static_openapi, collect_models, type_schema

NOTEBOOK = '''from enum import Enum, IntEnum, auto
from decimal import Decimal
from uuid import UUID
from datetime import datetime, date, time, timedelta
from typing import Optional, List, Dict
from pydantic import BaseModel

class Color(Enum):
    RED = "red"
    BLUE = "blue"

class Level(IntEnum):
    LOW = 1
    HIGH = 2

class Mode(Enum):
    A = auto()

class Job(BaseModel):
    color: Color = Color.BLUE
    when: Optional[datetime] = None

def f(c: Color = Color.RED, lv: Level = Level.LOW, d: Decimal = Decimal("1.5"), u: Optional[UUID] = None,
      dt: datetime = None, da: date = None, t: time = None, td: timedelta = None, cs: List[Color] = None,
      jobs: List[Job] = None, by: Dict[str, Level] = None) -> Decimal:
    """x"""
    return d

def g(m: Mode) -> int:
    """auto() members have no literal value."""
    return 1
'''
FORMATS = {"dt": "date-time", "da": "date", "t": "time", "td": "duration"}


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    base = tmp_path_factory.mktemp("static_types")
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell(NOTEBOOK)]
    nbformat.write(nb, str(base / "n.ipynb"))
    compile_notebook(str(base / "n.ipynb"), str(base / "out"))
    return base, json.loads((base / "out" / "openapi.json").read_text())


def _props(document, name):
    return document["paths"][f"/{name}"]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]


def test_stdlib_value_types_get_openapi_formats(built):
    props = _props(built[1], "f")
    for name, fmt in FORMATS.items():
        assert props[name] == {"anyOf": [{"type": "string", "format": fmt}, {"type": "null"}], "default": None}
    assert props["u"] == {"anyOf": [{"type": "string", "format": "uuid"}, {"type": "null"}], "default": None}
    assert props["d"] == {"anyOf": [{"type": "number"}, {"type": "string"}], "default": "1.5"}  # the compiled app publishes it as a string too


def test_enums_become_components_with_resolved_defaults_and_collections(built):
    document = built[1]
    schemas = document["components"]["schemas"]
    assert schemas["Color"] == {"type": "string", "enum": ["red", "blue"], "title": "Color"}
    assert schemas["Level"] == {"type": "integer", "enum": [1, 2], "title": "Level"}
    props = _props(document, "f")
    assert props["c"] == {"allOf": [{"$ref": "#/components/schemas/Color"}], "default": "red"}
    assert props["lv"]["default"] == 1
    assert props["cs"]["anyOf"][0]["items"] == {"$ref": "#/components/schemas/Color"}
    assert props["by"]["anyOf"][0]["additionalProperties"] == {"$ref": "#/components/schemas/Level"}
    job = schemas["Job"]["properties"]
    assert job["color"] == {"allOf": [{"$ref": "#/components/schemas/Color"}], "default": "blue"}
    assert job["when"]["anyOf"][0] == {"type": "string", "format": "date-time"}


def test_unsupported_annotations_are_still_flagged_explicitly(built):
    assert _props(built[1], "g")["m"] == {"x-unsupported-type": "Mode"}  # auto() has no literal value to describe
    unsupported = set()
    assert type_schema("pd.DataFrame", unsupported) == {"x-unsupported-type": "pd.DataFrame"} and unsupported == {"pd.DataFrame"}
    assert build_static_openapi([{"name": "f", "args": [{"name": "x", "type": "Foo"}], "return_type": "Foo"}])[1] == ["Foo"]
    assert "Mode" not in collect_models([NOTEBOOK])


def test_dotted_stdlib_annotations_and_a_notebook_class_of_the_same_name():
    assert type_schema("datetime.datetime") == {"type": "string", "format": "date-time"}
    assert type_schema("uuid.UUID") == {"type": "string", "format": "uuid"}
    models = collect_models(["class date(BaseModel):\n    day: int\n"])
    assert type_schema("date", None, models, set()) == {"$ref": "#/components/schemas/date"}  # the notebook's own class wins


def test_compile_time_and_runtime_schemas_agree(built, monkeypatch):
    base, static = built
    monkeypatch.setenv("NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS", "0")
    monkeypatch.syspath_prepend(str(base))
    before = set(sys.modules)
    try:
        runtime = TestClient(importlib.import_module("out.app").app).get("/openapi.json").json()
    finally:
        for name in set(sys.modules) - before:  # leave nothing the next test could import by accident
            del sys.modules[name]
    runtime_props = runtime["components"]["schemas"]["FRequest"]["properties"]
    static_props = _props(static, "f")

    def core(schema):  # the type itself, without titles/descriptions/examples the runtime schema adds
        schema = {k: v for k, v in schema.items() if k not in ("title", "description", "example")}
        if "anyOf" in schema:
            schema["anyOf"] = [core(o) for o in schema["anyOf"]]
        if "allOf" in schema:  # `$ref` + default is wrapped by the static builder, bare in Pydantic's output
            ref = schema.pop("allOf")[0]
            schema = {**ref, **schema}
        if "items" in schema:
            schema["items"] = core(schema["items"])
        return schema

    for name in ("c", "lv", "u", "dt", "da", "t", "td", "cs"):
        assert core(static_props[name]) == core(runtime_props[name]), name
    for enum in ("Color", "Level"):
        assert {k: v for k, v in static["components"]["schemas"][enum].items()} == {k: v for k, v in runtime["components"]["schemas"][enum].items()}
