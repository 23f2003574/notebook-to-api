"""Constrained pydantic types (conint, confloat, constr, conlist), Field aliases and extra="forbid" are published by the
compile-time contract as the running app publishes them, so the live contract comparison reports no drift."""
import json

import pytest

from backend.exporters.openapi_contract import compare_contracts
from backend.exporters.static_openapi import collect_models, type_schema
from tests.live_service import serving


@pytest.mark.parametrize("annotation, expected", [
    ("conint(ge=1, le=5)", {"type": "integer", "minimum": 1, "maximum": 5}),
    ("pydantic.conint(gt=0)", {"type": "integer", "exclusiveMinimum": 0}),
    ("confloat(ge=0.5, multiple_of=0.5)", {"type": "number", "minimum": 0.5, "multipleOf": 0.5}),
    ("constr(min_length=2, max_length=4, pattern='^[a-z]+$')", {"type": "string", "minLength": 2, "maxLength": 4, "pattern": "^[a-z]+$"}),
    ("conlist(int, min_length=1, max_length=3)", {"type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": 3}),
    ("Optional[conint(le=9)]", {"anyOf": [{"type": "integer", "maximum": 9}, {"type": "null"}]}),
    ("list[constr(min_length=1)]", {"type": "array", "items": {"type": "string", "minLength": 1}})])
def test_constrained_types_carry_their_limits(annotation, expected):
    assert type_schema(annotation) == expected


def test_a_constrained_call_that_is_not_understood_stays_unsupported():
    assert "x-unsupported-type" in type_schema("conlist(int, int)")


MODELS = '''
from pydantic import BaseModel, ConfigDict, Field


class A(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: int = 1


class B(BaseModel):
    model_config = {"extra": "forbid"}
    value: int = 1


class C(BaseModel):
    class Config:
        extra = "forbid"
    value: int = 1


class D(BaseModel):
    model_config = ConfigDict(extra="ignore")
    first_name: str = Field("x", alias="firstName")
    last_name: str = Field(alias="lastName", description="Family name")
'''


def test_extra_forbid_in_each_spelling_and_aliases_are_published():
    models = collect_models([MODELS])
    assert [models[n].get("extra") for n in "ABCD"] == ["forbid", "forbid", "forbid", None]
    from backend.exporters.static_openapi import _model_schema

    schema = _model_schema("D", models["D"], None, models, set())
    assert list(schema["properties"]) == ["firstName", "lastName"] and schema["required"] == ["lastName"]
    assert _model_schema("A", models["A"], None, models, set())["additionalProperties"] is False
    assert "additionalProperties" not in schema


NB = MODELS + '''

from typing import Annotated

from pydantic import conint, conlist, constr


class Limits(BaseModel):
    n: conint(ge=1, le=5) = 2
    s: constr(min_length=2, max_length=4, pattern="^[a-z]+$") = "ab"
    xs: conlist(int, min_length=1) = [1]


def a(x: A, b: B, c: C, d: D) -> D:
    return d


def limits(x: Limits) -> Limits:
    return x
'''


def test_the_static_and_served_contracts_agree(tmp_path):
    with serving(tmp_path, NB, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (_, served):
        static = json.load(open(tmp_path / "livesvc" / "openapi.json"))
        runtime = json.load(open(served))
    assert compare_contracts(static, runtime) == []
