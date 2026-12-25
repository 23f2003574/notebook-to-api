"""A union of models declared with Field(discriminator=...) is published as oneOf plus a discriminator mapping, as the
running app publishes it, so the live contract comparison reports no drift for it."""
import json

from backend.exporters.openapi_contract import compare_contracts
from backend.exporters.static_openapi import _discriminated, collect_models, type_schema
from tests.live_service import serving

NB = """
from typing import Annotated, Literal, Optional, Union

from pydantic import BaseModel, Field


class Cat(BaseModel):
    pet: Literal["cat"] = "cat"
    lives: int = 9


class Dog(BaseModel):
    pet: Literal["dog", "hound"] = "dog"
    bark: bool = True


class Owner(BaseModel):
    pet: Union[Cat, Dog] = Field(discriminator="pet")


class Plain(BaseModel):
    pet: Union[Cat, Dog]


def adopt(owner: Owner, other: Annotated[Union[Cat, Dog], Field(discriminator="pet")], plain: Plain) -> Owner:
    return owner
"""


def test_the_discriminator_maps_every_literal_value_to_its_model():
    models = collect_models([NB])
    schema = _discriminated(type_schema("Union[Cat, Dog]", None, models, set()), "pet", models)
    assert schema == {"oneOf": [{"$ref": "#/components/schemas/Cat"}, {"$ref": "#/components/schemas/Dog"}],
                      "discriminator": {"propertyName": "pet", "mapping": {
                          "cat": "#/components/schemas/Cat", "dog": "#/components/schemas/Dog", "hound": "#/components/schemas/Dog"}}}


def test_a_union_that_cannot_be_resolved_stays_a_plain_union():
    models = collect_models([NB])
    union = type_schema("Union[Cat, Dog]", None, models, set())
    assert _discriminated(union, "missing", models) == union  # no such field
    assert _discriminated({"anyOf": [{"type": "integer"}, {"type": "string"}]}, "pet", models) == {"anyOf": [{"type": "integer"}, {"type": "string"}]}
    assert "discriminator" not in str(type_schema("Optional[Union[Cat, Dog]]", None, models, set()))


def test_a_model_field_and_an_annotated_parameter_are_discriminated_but_a_plain_union_is_not():
    models = collect_models([NB])
    used: set[str] = set()
    assert "discriminator" in type_schema("Annotated[Union[Cat, Dog], Field(discriminator='pet')]", None, models, used)
    from backend.exporters.static_openapi import _model_schema

    assert "discriminator" in _model_schema("Owner", models["Owner"], None, models, used)["properties"]["pet"]
    assert "oneOf" not in _model_schema("Plain", models["Plain"], None, models, used)["properties"]["pet"]


def test_the_static_and_served_contracts_agree(tmp_path):
    with serving(tmp_path, NB, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (_, served):
        static = json.load(open(tmp_path / "livesvc" / "openapi.json"))
        runtime = json.load(open(served))
    assert compare_contracts(static, runtime) == []
