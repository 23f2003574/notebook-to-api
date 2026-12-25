"""`name = functools.partial(f, <literals>)` of an annotated notebook function, and `name = inst.method` of a
top-level instance of a notebook class, become endpoints taking only the parameters left open (no `self`), in the
in-process and the isolated mode alike. Lambdas and partials that cannot be read statically are still diagnosed."""
import json
import urllib.request

import pytest

from backend.exporters.openapi_contract import compare_contracts
from backend.parser.ast_parser import (bound_callable_functions, extract_functions_from_code,
                                       extract_skipped_functions_from_code)
from tests.live_service import KEY, serving

NOTEBOOK = ("import functools\nfrom functools import partial\n\n"
            "def scale(k: int, x: int) -> int:\n    return k * x\n\n"
            "def fmt(x: int, sep: str = '-', width: int = 3) -> str:\n    return sep * width + str(x)\n\n"
            "double = functools.partial(scale, 2)\n"
            "dashes = partial(fmt, width=5)\n"
            "triple = lambda x: x * 3\n"
            "factor = 4\nquad = functools.partial(scale, factor)\n\n"
            "class Calc:\n    def __init__(self):\n        self.base = 10\n\n"
            "    def add(self, x: int) -> int:\n        return self.base + x\n\n"
            "    @staticmethod\n    def helper(x: int) -> int:\n        return x\n\n"
            "calc = Calc()\nplus = calc.add\n")


def _post(url, path, body):
    request = urllib.request.Request(url + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"X-API-Key": KEY, "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read())


def test_bound_callables_are_read_from_the_source():
    functions = extract_functions_from_code(NOTEBOOK)
    derived = {info["name"]: info for info in bound_callable_functions([NOTEBOOK], functions)}
    assert set(derived) == {"double", "dashes", "plus", "triple"}
    assert [a["name"] for a in derived["double"]["args"]] == ["x"] and "triple" in derived  # a lambda is served too
    assert [a["name"] for a in derived["dashes"]["args"]] == ["x", "sep"]
    assert [a["name"] for a in derived["plus"]["args"]] == ["x"] and derived["plus"]["return_type"] == "int"
    skipped = {entry["name"]: entry["reason"] for entry in extract_skipped_functions_from_code(NOTEBOOK)}
    assert "triple" not in skipped and "partial" in skipped["quad"]
    assert "double" not in skipped and "dashes" not in skipped


def test_a_later_rebinding_wins():
    cells = [NOTEBOOK, "double = 5\n"]
    names = {info["name"] for info in bound_callable_functions(cells, extract_functions_from_code(NOTEBOOK))}
    assert "double" not in names and "plus" in names
    # a keyword-bound parameter before one still passed by position cannot be called positionally
    code = "from functools import partial\ndef f(a: int, b: int) -> int:\n    return a + b\ng = partial(f, a=1)\n"
    assert bound_callable_functions([code], extract_functions_from_code(code)) == []


@pytest.mark.parametrize("isolated", ["0", "1"])
def test_the_endpoints_work_and_match_the_contract(tmp_path, isolated):
    with serving(tmp_path, NOTEBOOK, NOTEBOOK_API_ISOLATE_EXECUTION=isolated,
                 NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (url, served_path):
        assert _post(url, "/double", {"x": 5}) == {"result": 10}
        assert _post(url, "/dashes", {"x": 1}) == {"result": "-----1"}
        assert _post(url, "/plus", {"x": 5}) == {"result": 15}
        served = json.loads(open(served_path).read())
        static = json.loads((tmp_path / "livesvc" / "openapi.json").read_text())
        assert compare_contracts(static, served) == []
        body = served["paths"]["/plus"]["post"]["requestBody"]["content"]["application/json"]["schema"]
        body = served["components"]["schemas"][body["$ref"].rsplit("/", 1)[1]] if "$ref" in body else body
        assert list(body["properties"]) == ["x"]
        assert "/triple" in served["paths"] and "/quad" not in served["paths"]
