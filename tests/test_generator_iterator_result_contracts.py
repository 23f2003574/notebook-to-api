"""A generator's items are collected into one JSON array, so Iterator/Generator/AsyncIterator/AsyncGenerator results
are described as arrays of their yield type in the compile-time contract and by the running app, and still validate."""
import json
import urllib.request

import pytest

from backend.exporters.openapi_contract import check_live_behaviour
from backend.exporters.static_openapi import type_schema
from tests.live_service import KEY, serving

NB = """
from typing import AsyncGenerator, AsyncIterator, Generator, Iterator

from pydantic import BaseModel


class M(BaseModel):
    a: int


def it(n: int) -> Iterator[int]:
    yield from range(n)


def ge(n: int) -> Generator[str, None, None]:
    for i in range(n):
        yield str(i)


async def ai(n: int) -> AsyncIterator[M]:
    for i in range(n):
        yield M(a=i)


async def ag(n: int) -> AsyncGenerator[int, None]:
    for i in range(n):
        yield i


async def literal_yields(n: int):
    yield 1
    yield 2


def nested(n: int) -> Iterator[list[int]]:
    yield [n]


class Opaque:
    pass


def unsupported(n: int) -> Iterator[Opaque]:
    yield Opaque()
"""


def _result(doc, path):
    return doc["paths"][path]["post"]["responses"]["200"]["content"]["application/json"]["schema"]["properties"]["result"]


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    base = tmp_path_factory.mktemp("gen")
    with serving(base, NB, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (url, served):
        yield url, served, json.load(open(base / "livesvc" / "openapi.json")), json.load(open(served))


def _call(url, path, body):
    request = urllib.request.Request(url + path, data=json.dumps(body).encode(), headers={"X-API-Key": KEY, "Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(request).read())


@pytest.mark.parametrize("annotation, items", [
    ("Iterator[int]", {"type": "integer"}), ("Generator[str, None, None]", {"type": "string"}),
    ("AsyncIterator[int]", {"type": "integer"}), ("AsyncGenerator[float, None]", {"type": "number"}),
    ("typing.Iterator[list[int]]", {"type": "array", "items": {"type": "integer"}})])
def test_the_static_schema_is_an_array_of_the_yield_type(annotation, items):
    assert type_schema(annotation) == {"type": "array", "items": items}


@pytest.mark.parametrize("path, items", [
    ("/it", {"type": "integer"}), ("/ge", {"type": "string"}), ("/ag", {"type": "integer"}),
    ("/ai", {"$ref": "#/components/schemas/M"}), ("/nested", {"type": "array", "items": {"type": "integer"}})])
def test_static_and_served_describe_the_same_array(live, path, items):
    _, _, static, served = live
    assert _result(static, path) == {"type": "array", "items": items}
    assert _result(served, path) == {"type": "array", "items": items}


def test_an_unannotated_async_generator_is_an_array_like_a_sync_one(live):
    _, _, static, served = live
    assert _result(static, "/literal_yields")["type"] == "array" and _result(served, "/literal_yields")["type"] == "array"


def test_an_unsupported_yield_type_stays_honestly_unconstrained(live):
    _, _, static, _ = live
    assert _result(static, "/unsupported") == {"type": "array", "items": {"x-unsupported-type": "Opaque"}}


def test_the_results_are_the_collected_items_and_pass_the_live_check(live):
    url, served, _, _ = live
    assert _call(url, "/it", {"n": 3}) == {"result": [0, 1, 2]}
    assert _call(url, "/ai", {"n": 2}) == {"result": [{"a": 0}, {"a": 1}]}
    assert _call(url, "/ag", {"n": 2}) == {"result": [0, 1]}
    assert _call(url, "/literal_yields", {"n": 1}) == {"result": [1, 2]}
    report = check_live_behaviour(served, url, KEY)
    assert not list(report), list(report)
    assert {"/it", "/ge", "/ai", "/ag"} <= set(report.verified)
