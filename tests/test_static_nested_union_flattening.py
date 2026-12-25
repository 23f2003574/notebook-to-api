"""Optional[Union[A, B]] and unions of unions are one flat anyOf, as the running app publishes them, so the live contract
comparison reports no drift for them."""
import pytest

from backend.exporters.openapi_contract import compare_contracts
from backend.exporters.static_openapi import type_schema
from tests.live_service import serving

INT, STR, NUL = {"type": "integer"}, {"type": "string"}, {"type": "null"}


@pytest.mark.parametrize("annotation, expected", [
    ("Optional[Union[int, str]]", {"anyOf": [INT, STR, NUL]}),
    ("Union[int, Union[str, None]]", {"anyOf": [INT, STR, NUL]}),
    ("Optional[Optional[int]]", {"anyOf": [INT, NUL]}),
    ("list[Optional[Union[int, str]]]", {"type": "array", "items": {"anyOf": [INT, STR, NUL]}}),
    ("Optional[int]", {"anyOf": [INT, NUL]}),
    ("int | str | None", {"anyOf": [INT, STR, NUL]})])
def test_a_union_inside_a_union_is_one_anyof(annotation, expected):
    assert type_schema(annotation) == expected


def test_a_union_member_with_its_own_keywords_is_not_merged():
    # an enum or a limited number carries more than anyOf, so it stays a member of the union
    schema = type_schema("Optional[Literal['a', 'b']]")
    assert schema["anyOf"][0] == {"type": "string", "enum": ["a", "b"]} and schema["anyOf"][1] == NUL


NB = """
from decimal import Decimal
from typing import Mapping, Optional, Sequence, Union


def maybe(x: Optional[Union[int, str]] = None) -> Optional[Union[int, str]]:
    return x


def nested(m: Mapping[str, Sequence[Optional[Decimal]]]) -> dict[str, list[Optional[Decimal]]]:
    return {k: list(v) for k, v in m.items()}


def mixed(x: Union[int, Union[str, float]]) -> Union[Optional[int], Union[str, None]]:
    return x
"""


def test_the_static_and_served_contracts_agree_on_nested_unions(tmp_path):
    import json

    with serving(tmp_path, NB, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (_, served):
        static = json.load(open(tmp_path / "livesvc" / "openapi.json"))
        runtime = json.load(open(served))
    assert compare_contracts(static, runtime) == []
