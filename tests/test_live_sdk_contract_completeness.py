"""A NamedTuple result is documented as the object the app really returns, and live summaries count broken endpoints."""
import json

from backend.exporters.sdk_conformance import LiveReport
from backend.exporters.static_openapi import type_schema
from tests.live_service import KEY, serving

STATS = ("from typing import NamedTuple\n"
         "class Stats(NamedTuple):\n    mean: float\n    n: int\n    label: str = 'x'\n"
         "def stats(k: int) -> Stats:\n    return Stats(1.5, k)\n"
         "def combine(s: Stats) -> int:\n    return s.n\n")


def test_a_namedtuple_result_is_documented_as_the_object_it_is_sent_as(tmp_path):
    from backend.exporters.openapi_contract import check_live_behaviour

    with serving(tmp_path, STATS) as (url, _):
        contract = str(tmp_path / "livesvc" / "openapi.json")  # the compiled contract the SDKs are generated from
        doc = json.loads(open(contract).read())
        result = doc["paths"]["/stats"]["post"]["responses"]["200"]["content"]["application/json"]["schema"]["properties"]["result"]
        assert result["type"] == "object" and result["required"] == ["mean", "n", "label"] and not result["additionalProperties"]
        parameter = json.dumps(doc["paths"]["/combine"]["post"]["requestBody"])
        assert "prefixItems" in parameter or "$ref" in parameter  # what it accepts is unchanged
        report = check_live_behaviour(contract, url, KEY)
        assert "/stats" in report.verified and not [f for f in report if "/stats" in f], list(report)


def test_the_input_shape_of_a_namedtuple_stays_an_array():
    models = {"Stats": {"kind": "namedtuple", "fields": [{"name": "a", "type": "int", "required": True}]}}
    assert type_schema("Stats", set(), models, set())["type"] == "array"


def test_the_summary_counts_endpoints_that_broke_the_contract():
    report = LiveReport()
    report.verified.append("/ok")
    report.fail("/bad", "/bad: returned a body that breaks the documented schema")
    report.fail("/bad", "/bad: second finding")
    report.unverified["/slow"] = "HTTP 500 on the sample input"
    summary = report.summary()
    assert summary.startswith("1 of 3 endpoint(s) verified") and "1 answered against the contract: /bad" in summary
    assert len(report) == 2
