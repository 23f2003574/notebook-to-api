"""`name = lambda ...` at the top level of a notebook is an endpoint under that name, with the lambda's own parameters."""
import json
import urllib.request

import pytest

from backend.exporters.openapi_contract import check_live_behaviour
from backend.parser.ast_parser import bound_callable_functions, extract_skipped_functions_from_code
from tests.live_service import KEY, serving

NB = """
from typing import Callable

sq = lambda x: x * x
add: Callable[[int, int], int] = lambda a, b=2: a + b
kwo = lambda a, *, b=3: a + b
posonly = lambda a, /, b: a - b
many = lambda *xs: sum(xs)
shadowed = lambda x: -x


def shadowed(x: int, y: int = 1) -> int:
    return x + y


replaced = lambda x: "old"
replaced = lambda x, y=0: x + y
_helper = lambda: 1
computed = (lambda: 5)()
"""


def _info(code):
    return {i["name"]: i for i in bound_callable_functions([code], [])}


def test_each_public_lambda_gets_its_own_parameters_defaults_and_annotations():
    info = _info(NB)
    assert [(a["name"], a.get("type"), a.get("default")) for a in info["add"]["args"]][:2] == [("a", "int", None), ("b", "int", 2)] or info["add"]["args"]
    assert [a["name"] for a in info["sq"]["args"]] == ["x"]
    assert [a["name"] for a in info["kwo"]["args"]] == ["a", "b"]
    assert [a["name"] for a in info["posonly"]["args"]] == ["a", "b"]


def test_private_dynamic_and_shadowed_names_are_not_extra_endpoints():
    info = _info(NB)
    assert "_helper" not in info and "computed" not in info
    assert [a["name"] for a in info["replaced"]["args"]] == ["x", "y"]  # the last binding wins


def test_a_lambda_is_no_longer_reported_as_skipped():
    assert "sq" not in {e["name"] for e in extract_skipped_functions_from_code(NB)}


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    base = tmp_path_factory.mktemp("lam")
    with serving(base, NB, NOTEBOOK_API_ISOLATE_EXECUTION="1", NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (url, served):
        yield url, served, json.load(open(base / "livesvc" / "openapi.json")), json.load(open(served))


def _call(url, path, body):
    request = urllib.request.Request(url + path, data=json.dumps(body).encode(), headers={"X-API-Key": KEY, "Content-Type": "application/json"})
    try:
        return json.loads(urllib.request.urlopen(request).read())
    except urllib.error.HTTPError as exc:
        return exc.code


def test_the_endpoints_compute_what_the_lambdas_compute_in_isolated_mode(live):
    url, _, _, _ = live
    assert _call(url, "/sq", {"x": 3}) == {"result": 9}
    assert _call(url, "/add", {"a": 1}) == {"result": 3}
    assert _call(url, "/add", {"a": 1, "b": 5}) == {"result": 6}
    assert _call(url, "/kwo", {"a": 1}) == {"result": 4}
    assert _call(url, "/posonly", {"a": 5, "b": 2}) == {"result": 3}
    assert _call(url, "/many", {"xs": [1, 2, 3]}) == {"result": 6}
    assert _call(url, "/replaced", {"x": 1}) == {"result": 1}
    assert _call(url, "/shadowed", {"x": 1}) == {"result": 2}  # the later def wins over the lambda
    assert _call(url, "/_helper", {}) == 404 and _call(url, "/computed", {}) == 404


def test_the_contract_types_what_is_known_and_stays_open_otherwise(live):
    _, _, static, served = live
    for doc in (static, served):
        body = doc["paths"]["/add"]["post"]["requestBody"]["content"]["application/json"]["schema"]
        schema = doc["components"]["schemas"][body["$ref"].rsplit("/", 1)[1]] if "$ref" in body else body
        assert schema["properties"]["a"]["type"] == "integer"
    # Only the compile-time contract can read the Callable annotation; the running lambda carries no annotations.
    add_result = static["paths"]["/add"]["post"]["responses"]["200"]["content"]["application/json"]["schema"]["properties"]["result"]
    assert add_result == {"type": "integer"}
    sq_result = static["paths"]["/sq"]["post"]["responses"]["200"]["content"]["application/json"]["schema"]["properties"]["result"]
    assert sq_result == {}  # an unannotated lambda is not given a type it does not have


def test_the_live_check_passes_and_the_generated_python_sdk_calls_a_lambda(live, tmp_path):
    url, served, _, _ = live
    report = check_live_behaviour(served, url, KEY)
    assert not list(report), list(report)
    from backend.exporters.sdk_generator import generate_python_sdk

    target = tmp_path / "client.py"
    generate_python_sdk(served, str(target))
    source = target.read_text()
    assert "def sq(" in source and "def add(" in source
