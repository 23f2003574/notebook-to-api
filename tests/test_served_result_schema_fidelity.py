"""The running app's openapi.json describes the result it really sends: a model whose NamedTuples are sent as objects
gets a <Name>Result component (never the request component of the same name), and PEP 604 unions and PEP 695
aliases are typed instead of left open. The compile-time contract and the served one agree."""
import json
import sys

import pytest

from backend.exporters.openapi_contract import check_live_behaviour, compare_contracts
from backend.exporters.sdk_generator import generate_python_sdk
from tests.live_service import KEY, serving

BOX = ("from typing import NamedTuple, Optional\nfrom dataclasses import dataclass, field\n\n"
       "class Pt(NamedTuple):\n    x: int\n    y: int\n\n"
       "@dataclass\nclass Box:\n    pts: list[Pt]\n    tags: set[str] = field(default_factory=set)\n\n"
       "def box(b: Box) -> Box:\n    return b\n\n"
       "# notebook-to-api: background\ndef bg_box(n: int) -> Box:\n    return Box([Pt(n, n)], {'a'})\n")
UNION = "def either(v: int | str) -> int | str:\n    return v\n\ndef maybe(v: int) -> int | None:\n    return v or None\n"
ALIAS = "type Score = int\ntype Pair = tuple[int, int]\n\ndef score(s: Score, p: Pair) -> Score:\n    return s + p[0]\n"


def _result(document, path):
    return document["paths"][path]["post"]["responses"]["200"]["content"]["application/json"]["schema"]["properties"]["result"]


def _checked(tmp_path, *cells):
    with serving(tmp_path, *cells) as (url, served_path):
        static = json.loads((tmp_path / "livesvc" / "openapi.json").read_text())
        served = json.loads(open(served_path).read())
        assert compare_contracts(static, served) == []
        report = check_live_behaviour(served_path, url, KEY)
        return served, report, served_path


def _bad(report):
    return list(report)  # a LiveReport iterates over its findings


def test_a_model_sent_with_namedtuple_objects_gets_its_own_result_component(tmp_path):
    served, report, served_path = _checked(tmp_path, BOX)
    assert _result(served, "/box") == {"$ref": "#/components/schemas/BoxResult"}
    schemas = served["components"]["schemas"]
    assert schemas["Box"]["properties"]["pts"]["items"] == {"$ref": "#/components/schemas/Pt"}  # the request keeps arrays
    sent_pt = schemas["BoxResult"]["properties"]["pts"]["items"]
    sent_pt = schemas[sent_pt["$ref"].rsplit("/", 1)[1]] if "$ref" in sent_pt else sent_pt
    assert sent_pt["type"] == "object" and set(sent_pt["properties"]) == {"x", "y"}
    background = served["paths"]["/bg_box"]["post"]["x-notebook-to-api-result-schema"]
    assert "Result" in json.dumps(background)
    assert not _bad(report)
    generate_python_sdk(served_path, str(tmp_path / "client.py"))
    client = (tmp_path / "client.py").read_text()
    box_result = client[client.index("class _BoxResultTypeBase"):]
    pts_line = next(line for line in box_result.splitlines() if line.strip().startswith("pts:"))
    assert pts_line.strip() == "pts: List[PtResultType]"
    assert "class PtResultType(TypedDict):\n    x: int\n    y: int" in client


def test_pep604_union_results_are_typed(tmp_path):
    served, report, _ = _checked(tmp_path, UNION)
    assert _result(served, "/either") == {"anyOf": [{"type": "integer"}, {"type": "string"}]}
    assert _result(served, "/maybe") == {"anyOf": [{"type": "integer"}, {"type": "null"}]}
    assert not _bad(report)


@pytest.mark.skipif(sys.version_info < (3, 12), reason="PEP 695 `type` statements need Python 3.12")
def test_pep695_alias_results_are_typed(tmp_path):
    served, report, _ = _checked(tmp_path, ALIAS)
    assert _result(served, "/score") == {"type": "integer"}
    assert not _bad(report)
