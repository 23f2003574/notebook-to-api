"""Field(examples=[...]) and Field(json_schema_extra={...}) are published beside the field's schema, as the running app
does, and a bytes or set() default inside a model is published too; the live contract comparison reports no drift."""
import json

from backend.exporters.openapi_contract import compare_contracts
from backend.exporters.static_openapi import _model_schema, collect_models
from tests.live_service import serving

NB = """
from pydantic import BaseModel, Field


class Doc(BaseModel):
    name: str = Field("n", examples=["a", "b"])
    kind: str = Field("k", json_schema_extra={"x-origin": "form", "deprecated_hint": 1})
    raw: bytes = b"ab"
    tags: set[str] = set()
    computed: str = Field("c", examples=[str(1)], json_schema_extra=dict(a=1))


def keep(doc: Doc) -> Doc:
    return doc
"""


def test_examples_and_literal_extras_are_published_and_computed_ones_are_not():
    models = collect_models([NB])
    properties = _model_schema("Doc", models["Doc"], None, models, set())["properties"]
    assert properties["name"]["examples"] == ["a", "b"]
    assert properties["kind"]["x-origin"] == "form" and properties["kind"]["deprecated_hint"] == 1
    assert properties["raw"]["default"] == "ab" and properties["tags"]["default"] == []
    assert "examples" not in properties["computed"] and "a" not in properties["computed"]


def test_the_static_and_served_contracts_agree(tmp_path):
    simple = NB.replace('    computed: str = Field("c", examples=[str(1)], json_schema_extra=dict(a=1))\n', "")
    with serving(tmp_path, simple, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (_, served):
        static = json.load(open(tmp_path / "livesvc" / "openapi.json"))
        runtime = json.load(open(served))
    assert compare_contracts(static, runtime) == []
