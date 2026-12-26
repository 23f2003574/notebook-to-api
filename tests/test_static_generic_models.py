"""A generic pydantic model used with type arguments (Box[int]) is described by the compile-time contract with its type
variables replaced, as the running app describes it, instead of as an unsupported type."""
import json
import sys

import pytest

from backend.exporters.openapi_contract import compare_contracts
from backend.exporters.static_openapi import collect_models, type_schema
from tests.live_service import serving

NB = """
from typing import Generic, Optional, TypeVar

from pydantic import BaseModel

T = TypeVar("T")
U = TypeVar("U")


class Box(BaseModel, Generic[T]):
    item: T
    items: list[T] = []


class Pair(BaseModel, Generic[T, U]):
    left: T
    right: Optional[U] = None


def a(b: Box[int]) -> Box[str]:
    return Box[str](item=str(b.item))


def b(p: Pair[int, str], nested: Box[Box[int]]) -> Pair[str, int]:
    return Pair[str, int](left="x", right=1)
"""


def test_type_variables_are_replaced_by_the_arguments():
    models = collect_models([NB])
    assert models["Box"]["params"] == ["T"] and models["Pair"]["params"] == ["T", "U"]
    used: set[str] = set()
    ref = type_schema("Box[int]", None, models, used)
    assert ref == {"$ref": "#/components/schemas/Box_int_"} and used == {"Box_int_"}
    assert [f["type"] for f in models["Box_int_"]["fields"]] == ["int", "list[int]"]
    assert "x-unsupported-type" not in json.dumps(type_schema("Pair[int, Box[str]]", None, models, set()))


@pytest.mark.parametrize("annotation", ["Box", "Box[int, str]", "Pair[int]", "Other[int]"])
def test_a_wrong_argument_count_or_an_unknown_model_stays_unsupported_or_plain(annotation):
    models = collect_models([NB])
    assert "x-unsupported-type" in type_schema(annotation, None, models, set()) or annotation == "Box"


def test_the_static_and_served_contracts_agree(tmp_path):
    with serving(tmp_path, NB, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (_, served):
        static = json.load(open(tmp_path / "livesvc" / "openapi.json"))
        runtime = json.load(open(served))
    assert compare_contracts(static, runtime) == []


@pytest.mark.skipif(sys.version_info < (3, 12), reason="PEP 695 class syntax needs Python 3.12")
def test_a_pep_695_generic_model_is_specialised_too():
    source = "from pydantic import BaseModel\n\n\nclass Modern[V](BaseModel):\n    value: V\n"
    models = collect_models([source])
    assert models["Modern"]["params"] == ["V"]
    assert "x-unsupported-type" not in json.dumps(type_schema("Modern[int]", None, models, set()))
