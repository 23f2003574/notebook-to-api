"""A timedelta(...) or b"..." default is published by the compile-time contract exactly as the running app serves it,
so the live contract comparison does not report drift for it."""
import json

import pytest

from backend.exporters.openapi_contract import compare_contracts
from backend.exporters.static_openapi import _constructor_default
from tests.live_service import serving

NB = """
import datetime as dt
from datetime import timedelta

from pydantic import BaseModel


class Job(BaseModel):
    every: timedelta = timedelta(days=1, hours=2)


def wait(t: dt.timedelta = dt.timedelta(seconds=5), short: timedelta = timedelta(milliseconds=1500)) -> float:
    return t.total_seconds() + short.total_seconds()


def schedule(job: Job, tag: bytes = b"hi") -> Job:
    return job
"""


@pytest.mark.parametrize("expression, expected", [
    ("timedelta(seconds=5)", "PT5S"), ("dt.timedelta(hours=1)", "PT1H"), ("timedelta(days=1, hours=2)", "P1DT2H"),
    ("timedelta(minutes=1, seconds=30)", "PT1M30S"), ("timedelta(milliseconds=1500)", "PT1.5S"), ("timedelta(0)", "PT0S"),
    ("b'abc'", "abc"), ("b\"x y\"", "x y")])
def test_literal_timedelta_and_bytes_defaults_are_published_as_the_app_serves_them(expression, expected):
    assert _constructor_default(expression) == (True, expected)


@pytest.mark.parametrize("expression", ["timedelta(seconds=n)", "timedelta(seconds=True)", "timedelta(foo=1)", "b'\\xff'", "timedelta(*[1])"])
def test_a_computed_or_unrepresentable_default_stays_unpublished(expression):
    assert _constructor_default(expression) == (False, None)


def test_the_static_and_served_contracts_agree_on_these_defaults(tmp_path):
    with serving(tmp_path, NB, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (url, served):
        static = json.load(open(tmp_path / "livesvc" / "openapi.json"))
        runtime = json.load(open(served))
    body = static["paths"]["/wait"]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]
    assert body["t"]["default"] == "PT5S" and body["short"]["default"] == "PT1.5S"
    tag = static["paths"]["/schedule"]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]["tag"]
    assert tag["default"] == "hi"
    assert static["components"]["schemas"]["Job"]["properties"]["every"]["default"] == "P1DT2H"
    assert compare_contracts(static, runtime) == []
