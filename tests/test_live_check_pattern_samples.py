"""Live checks build a sample for a regex-constrained string from the pattern itself (literals, classes, \\d \\w \\s,
minimum quantifiers, groups, the first branch of an alternation), always confirmed with re.fullmatch; the contract's
own examples come first. Lookarounds and backreferences stay unverified, with the reason."""
import re

import pytest

from backend.exporters.openapi_contract import check_live_behaviour
from backend.exporters.sdk_conformance import NoSample, _sample_value, pattern_sample
from tests.live_service import KEY, serving


@pytest.mark.parametrize("pattern", [
    r"^[A-Z]{3}-\d{4}$", r"(foo|bar)+baz", r"^\w+@\w+\.com$", r"[^0-9]{2,}", r"^\s?x*$", r"(?:ab){2}c?",
    r"^[a-f0-9]{8}-[a-f0-9]{4}$", r"v\d+\.\d+\.\d+", r"^(?P<k>[a-z]+)=(?P<v>\d+)$", r"[.]{1}[\w-]+",
])
def test_pattern_samples_fully_match(pattern):
    assert re.fullmatch(pattern, pattern_sample(pattern))


@pytest.mark.parametrize("pattern, reason", [(r"a(?=b)b", "lookaround"), (r"(?<!x)y", "lookaround"), (r"(a)\1", "backreference")])
def test_unsupported_constructs_say_why(pattern, reason):
    with pytest.raises(NoSample, match=reason):
        pattern_sample(pattern)


def test_examples_come_before_built_samples_and_must_fit():
    schema = {"type": "string", "pattern": r"^[A-Z]{3}$", "examples": ["bad", "XYZ"], "example": "ABC"}
    assert _sample_value({}, schema) == "XYZ"
    assert _sample_value({}, {"type": "string", "pattern": r"^[A-Z]{3}$", "example": "QRS"}) == "QRS"
    assert _sample_value({}, {"type": "integer", "minimum": 5, "examples": [1, 7]}) == 7
    assert _sample_value({}, {"type": "string", "pattern": r"^[A-Z]{3}$"}) == "AAA"
    with pytest.raises(NoSample, match="length"):
        _sample_value({}, {"type": "string", "pattern": r"^\d{4}$", "maxLength": 2})


def test_a_pattern_constrained_model_endpoint_is_verified(tmp_path):
    notebook = ("from pydantic import BaseModel, Field\nfrom datetime import date\n\n"
                "class Req(BaseModel):\n    code: str = Field(pattern=r'^[A-Z]{3}-\\d{4}$')\n"
                "    tags: list[str] = Field(min_length=2)\n    when: date\n    ratio: float = Field(gt=0, lt=1)\n\n"
                "def submit(r: Req) -> str:\n    return r.code\n\n"
                "def ahead(s: str = None) -> str:\n    return s\n")
    with serving(tmp_path, notebook) as (url, served):
        report = check_live_behaviour(served, url, KEY)
        assert "/submit" in report.verified and not list(report), (list(report), report.unverified)
