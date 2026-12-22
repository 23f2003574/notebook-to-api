"""A live check says what it verified: failing endpoints are not a pass, and sample inputs are valid ones."""
import json
import os
import subprocess
import sys

import pytest
from pydantic import TypeAdapter

from backend.exporters.openapi_contract import check_live_behaviour, schema_violation
from backend.exporters.sdk_conformance import (
    LiveReport,
    NoSample,
    _sample_value,
    check_python_async_sdk_live,
    check_python_sdk_live,
    check_typescript_sdk_live,
)
from tests.live_service import KEY, serving

LIVE = {"python": check_python_sdk_live, "python-async": check_python_async_sdk_live, "typescript": check_typescript_sdk_live}
BROKEN = "def boom(x: int) -> int:\n    raise ValueError('kaboom')\n"
RICH = """
import datetime, uuid, enum
from typing import NamedTuple, Optional
from pydantic import BaseModel, Field
class Point(NamedTuple):
    x: int
    y: float
class Limits(BaseModel):
    n: int = Field(gt=3, lt=9)
    name: str = Field(min_length=4)
class Color(enum.Enum):
    RED = "red"
def day(when: datetime.date, at: datetime.datetime, t: datetime.time) -> str:
    return when.isoformat()
def ident(key: uuid.UUID, raw: bytes) -> str:
    return key.hex + raw.decode()
def pair(p: tuple[int, str], c: Color, maybe: Optional[int]) -> int:
    return p[0]
def limits(m: Limits) -> int:
    return m.n
"""


def _cli(cwd, *args):
    return subprocess.run([sys.executable, "-m", "backend.cli", *args], capture_output=True, text=True, timeout=120, cwd=cwd,
                          env={**os.environ, "NOTEBOOK_API_KEY": KEY, "PYTHONPATH": os.getcwd()})


@pytest.fixture(scope="module")
def broken(tmp_path_factory):
    with serving(tmp_path_factory.mktemp("broken"), BROKEN, package="brokensvc") as running:
        yield running


@pytest.fixture(scope="module")
def rich(tmp_path_factory):
    with serving(tmp_path_factory.mktemp("rich"), RICH + BROKEN, package="richsvc") as running:
        yield running


def _export(contract, language, out):
    result = _cli(os.getcwd(), "export-sdk", "--openapi", contract, "--language", language, "--output", str(out))
    assert result.returncode == 0, result.stderr
    return str(out)


@pytest.mark.parametrize("language", list(LIVE))
def test_a_service_where_every_call_fails_does_not_pass(broken, tmp_path, language):
    url, contract = broken
    out = _export(contract, language, tmp_path / ("c.ts" if language == "typescript" else "c.py"))
    report = LIVE[language](contract, out, url, KEY)
    assert report and "no endpoint could be verified" in report[0] and "/boom" in report.unverified and not report.verified
    result = _cli(tmp_path, "export-sdk", "--openapi", contract, "--language", language, "--output", out, "--verify-live", url)
    assert result.returncode == 1 and "/boom" in result.stderr and "Live check passed" not in result.stdout


def test_check_live_contract_rejects_a_service_where_every_call_fails(broken, tmp_path):
    url, contract = broken
    result = _cli(tmp_path, "check-live-contract", url, "--openapi", contract)
    assert result.returncode == 1 and "no endpoint could be verified" in result.stderr


@pytest.mark.parametrize("language", list(LIVE))
def test_valid_samples_reach_the_functions_and_the_rest_is_listed(rich, tmp_path, language):
    url, contract = rich
    out = _export(contract, language, tmp_path / ("c.ts" if language == "typescript" else "c.py"))
    report = LIVE[language](contract, out, url, KEY)
    assert report == [] and report.verified == ["/day", "/ident", "/limits", "/pair"] and list(report.unverified) == ["/boom"]
    behaviour = check_live_behaviour(contract, url, KEY)
    assert behaviour == [] and behaviour.verified == ["/day", "/ident", "/limits", "/pair"]
    result = _cli(tmp_path, "check-live-contract", url, "--openapi", contract)
    assert result.returncode == 0 and "4 of 5 endpoint(s) verified; NOT verified: /boom" in result.stdout


@pytest.mark.parametrize("language", list(LIVE))
def test_a_reply_that_breaks_the_documented_schema_is_a_finding(rich, tmp_path, language):
    url, contract = rich
    out = _export(contract, language, tmp_path / ("c.ts" if language == "typescript" else "c.py"))
    doc = json.loads(open(contract).read())
    doc["paths"]["/day"]["post"]["responses"]["200"]["content"]["application/json"]["schema"] = {
        "type": "object", "properties": {"result": {"type": "integer"}}, "required": ["result"]}
    (tmp_path / "drifted.json").write_text(json.dumps(doc))
    found = LIVE[language](str(tmp_path / "drifted.json"), out, url, KEY)
    assert len(found) == 1 and "/day" in found[0] and "expected integer, got str" in found[0]


def test_a_client_file_without_a_suffix_can_be_driven(rich, tmp_path):
    url, contract = rich
    result = _cli(tmp_path, "export-sdk", "--openapi", contract, "--output", "client", "--verify-live", url)
    assert result.returncode == 0, result.stderr


def test_nothing_to_call_is_not_a_pass():
    assert "nothing was verified" in LiveReport().close()[0]


@pytest.mark.parametrize("schema, python_type", [
    ({"type": "string", "format": "date"}, "date"), ({"type": "string", "format": "date-time"}, "datetime"),
    ({"type": "string", "format": "time"}, "time"), ({"type": "string", "format": "duration"}, "timedelta"),
])
def test_format_samples_parse(schema, python_type):
    import datetime

    TypeAdapter(getattr(datetime, python_type)).validate_python(_sample_value({}, schema))


@pytest.mark.parametrize("schema, valid", [
    ({"type": "integer", "minimum": 5}, lambda v: v >= 5), ({"type": "integer", "maximum": -3}, lambda v: v <= -3),
    ({"type": "integer", "exclusiveMinimum": 3, "exclusiveMaximum": 5}, lambda v: v == 4),
    ({"type": "integer", "minimum": 5, "multipleOf": 4}, lambda v: v == 8),
    ({"type": "number", "exclusiveMinimum": 0, "maximum": 0.5}, lambda v: 0 < v <= 0.5),
    ({"type": "string", "minLength": 3, "maxLength": 3}, lambda v: len(v) == 3),
    ({"type": "array", "items": {"type": "integer"}, "minItems": 2, "uniqueItems": True}, lambda v: len(set(v)) == 2),
    ({"type": "array", "prefixItems": [{"type": "integer"}, {"type": "string"}], "minItems": 2}, lambda v: v == [0, "a"]),
    ({"type": ["string", "null"]}, lambda v: v == "a"),
    ({"anyOf": [{"type": "null"}, {"type": "boolean"}]}, lambda v: v is False),
])
def test_samples_respect_the_schema(schema, valid):
    sample = _sample_value({}, schema)
    assert valid(sample) and schema_violation({}, schema, sample) is None


@pytest.mark.parametrize("schema", [
    {"type": "integer", "minimum": 5, "maximum": 4}, {"type": "string", "pattern": "^[A-Z]{2}-\\d{9}$"},
    {"x-unsupported-type": "complex"}, {"$ref": "#/components/schemas/Loop"},
])
def test_inputs_that_cannot_be_made_up_are_not_blamed_on_the_service(schema):
    doc = {"components": {"schemas": {"Loop": {"type": "object", "required": ["next"], "properties": {"next": {"$ref": "#/components/schemas/Loop"}}}}}}
    with pytest.raises(NoSample):
        _sample_value(doc, schema)


def test_tuples_and_open_objects_are_checked_item_by_item():
    pair = {"type": "array", "prefixItems": [{"type": "integer"}, {"type": "string"}], "minItems": 2, "maxItems": 2}
    assert schema_violation({}, pair, [1, "a"]) is None
    assert "[1]" in schema_violation({}, pair, [1, 2]) and "outside" in schema_violation({}, pair, [1])
    assert "$.k" in schema_violation({}, {"type": "object", "additionalProperties": {"type": "integer"}}, {"k": "x"})


@pytest.mark.parametrize("language", ["python", "python-async"])
def test_a_client_whose_library_is_missing_is_reported_not_raised(broken, tmp_path, language):
    out = tmp_path / "c.py"
    out.write_text('ENDPOINT_METHODS = {"/boom": "boom"}\nraise ImportError("pip install something")\n')
    report = LIVE[language](broken[1], str(out), broken[0], KEY)
    assert "cannot be run here: pip install something" in report[0]
