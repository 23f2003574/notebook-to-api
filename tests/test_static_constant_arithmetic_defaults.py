"""A default written as arithmetic on literals (60 * 5, 1 << 40, "a" + "b") is published by the compile-time contract with
the value the running app serves, so the live contract comparison does not report drift for it."""
import json

import pytest

from backend.exporters.openapi_contract import compare_contracts
from backend.exporters.static_openapi import _constructor_default
from tests.live_service import serving


@pytest.mark.parametrize("expression, expected", [
    ("60 * 5", 300), ("1 << 40", 1099511627776), ("-(2 * 3.5)", -7.0), ("2 ** 10", 1024), ("10 // 3", 3), ("10 % 4", 2),
    ("1 / 4", 0.25), ("'ab' + 'cd'", "abcd"), ("3 - 5", -2), ("2 ** 0.5", 2 ** 0.5), ("+4", 4), ("60 * 60 * 24", 86400)])
def test_literal_arithmetic_is_folded(expression, expected):
    assert _constructor_default(expression) == (True, expected)


@pytest.mark.parametrize("expression", [
    "1 / 0", "2 ** 10000", "1 << 100000", "x * 2", "60 * n", "'a' * 3", "'a' + 1", "True + 1", "(1, 2) + (3,)", "10 ** 400 * 1.0",
    "1e308 * 10", "len('ab') * 2", "-'a'", "abs(-3)"])
def test_anything_else_stays_unpublished(expression):
    assert _constructor_default(expression) == (False, None)


NB = """
from pydantic import BaseModel


class Limits(BaseModel):
    window: int = 60 * 60
    ratio: float = 1 / 4


def keep(limits: Limits) -> Limits:
    return limits


def fetch(timeout: int = 60 * 5, big: int = 1 << 40, tag: str = "a" + "b", scale: float = -(2 * 3.5)) -> int:
    return timeout
"""


def test_the_static_and_served_contracts_agree_on_these_defaults(tmp_path):
    with serving(tmp_path, NB, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (_, served):
        static = json.load(open(tmp_path / "livesvc" / "openapi.json"))
        runtime = json.load(open(served))
    props = static["paths"]["/fetch"]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]
    assert (props["timeout"]["default"], props["big"]["default"], props["tag"]["default"], props["scale"]["default"]) == (300, 1 << 40, "ab", -7.0)
    assert static["components"]["schemas"]["Limits"]["properties"]["window"]["default"] == 3600
    assert [f for f in compare_contracts(static, runtime) if "fetch" in f and "request" in f] == []
