"""The contract says what a NaN or infinite float result becomes: in OpenAPI, in every SDK, and in a live check."""
import copy
import json
import subprocess
import sys

import pytest

from backend.exporters.async_python_sdk import generate_python_async_sdk
from backend.exporters.non_finite import _nb_non_finite_results
from backend.exporters.openapi_contract import check_live_behaviour, compare_contracts
from backend.exporters.sdk_conformance import (
    check_python_async_sdk_live,
    check_python_sdk_live,
    check_typescript_sdk_live,
)
from backend.exporters.sdk_generator import generate_python_sdk, generate_typescript_sdk
from tests.live_service import KEY, serving

SOURCE = """
from dataclasses import dataclass
from typing import TypedDict
@dataclass
class Point:
    v: float
    n: int
@dataclass
class Wrap:
    p: Point
@dataclass
class Stats:
    mean: float
class Row(TypedDict):
    v: float
NAN = float("nan")
def plain(x: float) -> float:
    return NAN
def nested(x: int) -> dict[str, list[float]]:
    return {"a": [1.0, NAN, float("inf")]}
def pair(x: int) -> tuple[float, int]:
    return (float("-inf"), 1)
def echo(p: Point) -> Point:
    return Point(NAN, p.n)
def wrapped(x: int) -> Wrap:
    return Wrap(Point(NAN, 1))
def stats(x: int) -> Stats:
    return Stats(NAN)
def row(x: int) -> Row:
    return {"v": NAN}
def count(x: int) -> int:
    return x
"""
NULL = {"type": "null"}
WORDS = {"type": "string", "enum": ["NaN", "Infinity", "-Infinity"]}


@pytest.fixture(scope="module", params=["null", "string", "strict"])
def service(request, tmp_path_factory):
    base = tmp_path_factory.mktemp(f"nf_{request.param}")
    with serving(base, SOURCE, package=f"nf_{request.param}", NOTEBOOK_API_NON_FINITE=request.param) as (url, contract):
        yield request.param, url, contract, base / f"nf_{request.param}"


def _result(doc, path):
    return doc["paths"][path]["post"]["responses"]["200"]["content"]["application/json"]["schema"]["properties"]["result"]


def test_the_served_schema_follows_the_policy_at_any_depth(service):
    mode, _, contract, app = service
    doc = json.loads(open(contract).read())
    number = {"anyOf": [{"type": "number"}, NULL if mode == "null" else WORDS]} if mode != "strict" else {"type": "number"}
    assert _result(doc, "/plain") == number
    assert _result(doc, "/nested") == {"type": "object", "additionalProperties": {"type": "array", "items": number}}
    assert _result(doc, "/pair")["prefixItems"] == [number, {"type": "integer"}]
    assert _result(doc, "/count") == {"type": "integer"}
    schemas = doc["components"]["schemas"]

    def field(name, prop):
        return {k: v for k, v in schemas[name]["properties"][prop].items() if k != "title"}

    assert field("Stats", "mean") == number and field("Row", "v") == number  # results only: changed where they are
    assert field("Point", "v") == {"type": "number"}  # an input too: the request keeps a plain number
    if mode == "strict":
        assert "PointOutput" not in schemas
    else:
        assert field("PointOutput", "v") == number and field("PointOutput", "n") == {"type": "integer"}
        assert _result(doc, "/echo") == {"$ref": "#/components/schemas/PointOutput"}
        assert schemas["Wrap"]["properties"]["p"]["$ref"].endswith("/PointOutput")
    if mode == "null":  # the app's default is what `compile` writes
        assert compare_contracts(json.loads((app / "openapi.json").read_text()), doc) == []


def test_live_answers_satisfy_the_contract_through_every_client(service, tmp_path):
    mode, url, contract, _ = service
    checks = {"c.py": (generate_python_sdk, check_python_sdk_live), "a.py": (generate_python_async_sdk, check_python_async_sdk_live),
              "c.ts": (generate_typescript_sdk, check_typescript_sdk_live)}
    reports = [check_live_behaviour(contract, url, KEY)]
    for name, (generate, check) in checks.items():
        generate(contract, str(tmp_path / name))
        reports.append(check(contract, str(tmp_path / name), url, KEY))
    for report in reports:
        assert report == []
        if mode == "strict":  # refused with a 500 that names the value: nothing to verify, and said so
            assert report.verified == ["/count"] and "non-finite" in report.unverified["/plain"]
        else:
            assert report.verified == ["/count", "/echo", "/nested", "/pair", "/plain", "/row", "/stats", "/wrapped"]


def test_a_contract_that_promises_plain_numbers_is_caught(service, tmp_path):
    mode, url, contract, _ = service
    if mode == "strict":
        pytest.skip("strict never sends a stand-in")
    doc = json.loads(open(contract).read())
    doc["paths"]["/plain"]["post"]["responses"]["200"]["content"]["application/json"]["schema"]["properties"]["result"] = {"type": "number"}
    (tmp_path / "old.json").write_text(json.dumps(doc))
    found = check_live_behaviour(str(tmp_path / "old.json"), url, KEY)
    assert len(found) == 1 and "POST /plain" in found[0] and "expected number" in found[0]


def test_every_client_types_the_stand_in(service, tmp_path):
    mode, _, contract, _ = service
    generate_python_sdk(contract, str(tmp_path / "c.py"))
    generate_python_async_sdk(contract, str(tmp_path / "a.py"))
    generate_typescript_sdk(contract, str(tmp_path / "c.ts"))
    typescript = (tmp_path / "c.ts").read_text()
    after = typescript.split("interface PlainResponse", 1)[1][:80]
    assert ("number | null" in after) is (mode == "null") and ('"NaN"' in after) is (mode == "string")
    assert "p: Point" not in typescript or mode == "strict" or "null" not in typescript.split("interface EchoRequest", 1)[1][:80]
    for name in ("c.py", "a.py"):
        after = (tmp_path / name).read_text().split("class PlainResponse", 1)[1][:90]
        assert ("Optional[float]" in after) is (mode == "null") and ("NaN" in after) is (mode == "string")
    program = "import ast,sys\n[ast.parse(open(p).read()) for p in sys.argv[1:]]"
    subprocess.run([sys.executable, "-c", program, str(tmp_path / "c.py"), str(tmp_path / "a.py")], check=True)


def test_a_taken_output_name_and_unrelated_routes_are_left_alone():
    number = {"type": "number"}
    holder = {"type": "object", "properties": {"v": number}, "title": "M"}
    operation = {"operationId": "f", "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/M"}}}},
                 "responses": {"200": {"content": {"application/json": {"schema": {"properties": {"result": {"$ref": "#/components/schemas/M"}}}}}}}}
    doc = {"paths": {"/f": {"post": operation}, "/uptime": {"get": {"operationId": "u", "responses": {"200": {"content": {"application/json": {
        "schema": {"properties": {"result": number}}}}}}}}}, "components": {"schemas": {"M": holder, "MOutput": {"type": "integer"}}}}
    before = copy.deepcopy(doc)
    _nb_non_finite_results(doc, "null")
    assert doc["components"]["schemas"]["M"] == before["components"]["schemas"]["M"]
    assert doc["components"]["schemas"]["MOutput"] == {"type": "integer"}
    assert doc["components"]["schemas"]["MOutput_"]["properties"]["v"] == {"anyOf": [number, NULL]}
    assert doc["paths"]["/uptime"] == before["paths"]["/uptime"]
    again = copy.deepcopy(doc)
    assert _nb_non_finite_results(again, "null")["paths"] == doc["paths"]  # applying it twice changes nothing
    assert _nb_non_finite_results(copy.deepcopy(before), "strict") == before
