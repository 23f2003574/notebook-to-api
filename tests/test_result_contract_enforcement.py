"""The generated app enforces the result contract it publishes: a result that breaks the function's return annotation
is a 500 (ResultContractError, with the failing path) or a failed task, never sent to clients as if it were valid.
NOTEBOOK_API_VALIDATE_RESULTS=0 opts out; correct and coercible results are sent unchanged."""
import json
import time
import urllib.error
import urllib.request

from tests.live_service import KEY, serving

LIES = ("from dataclasses import dataclass\nfrom typing import NamedTuple, Any\nimport decimal, datetime\n\n"
        "@dataclass\nclass Item:\n    name: str\n    qty: int\n\n"
        "class Pt(NamedTuple):\n    x: int\n    y: int\n\n"
        "def lie(n: int) -> int:\n    return 'not an int'\n\n"
        "def nested(n: int) -> list[Item]:\n    return [Item('a', 1), {'name': 'b', 'qty': 'many'}]\n\n"
        "# notebook-to-api: background\ndef lie_bg(n: int) -> int:\n    return 'nope'\n\n"
        "def fine(n: int) -> list[Item]:\n    return [Item('a', n)]\n\n"
        "def coerced(n: int) -> int:\n    return float(n)\n\n"
        "def money(n: int) -> decimal.Decimal:\n    return decimal.Decimal('19.99')\n\n"
        "def raw(n: int) -> bytes:\n    return b'hi'\n\n"
        "def point(n: int) -> Pt:\n    return Pt(n, n)\n\n"
        "def when(n: int) -> datetime.date:\n    return datetime.date(2024, 1, n)\n\n"
        "def nan(n: int) -> float:\n    return float('nan')\n\n"
        "def anything(n: int) -> Any:\n    return {'free': 'form'}\n")


def _post(url, path, body):
    request = urllib.request.Request(url + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"X-API-Key": KEY, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read()), {k.lower(): v for k, v in response.headers.items()}
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read()), {k.lower(): v for k, v in error.headers.items()}


def _task(url, task_id):
    request = urllib.request.Request(f"{url}/tasks/{task_id}", headers={"X-API-Key": KEY})
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        record = json.loads(urllib.request.urlopen(request, timeout=30).read())
        if record["status"] not in ("pending", "processing"):
            return record
        time.sleep(0.2)
    raise AssertionError("task never finished")


def test_results_breaking_their_annotation_are_refused(tmp_path):
    with serving(tmp_path, LIES) as (url, _):
        status, body, headers = _post(url, "/lie", {"n": 1})
        assert status == 500 and "ResultContractError" in body["detail"] and "at $:" in body["detail"]
        assert headers.get("x-error-type") == "ResultContractError"
        assert headers.get("x-error-category") == "result_contract"
        status, body, _ = _post(url, "/nested", {"n": 1})
        assert status == 500 and "$[1].qty" in body["detail"]
        status, body, _ = _post(url, "/lie_bg", {"n": 1})
        record = _task(url, body["task_id"])
        assert record["status"] == "failed" and record["error_type"] == "ResultContractError"

        # Correct, coercible and unmodelled results are sent exactly as before.
        assert _post(url, "/fine", {"n": 2})[:2] == (200, {"result": [{"name": "a", "qty": 2}]})
        assert _post(url, "/coerced", {"n": 2})[:2] == (200, {"result": 2.0})
        assert _post(url, "/money", {"n": 1})[:2] == (200, {"result": 19.99})
        assert _post(url, "/raw", {"n": 1})[:2] == (200, {"result": "hi"})
        assert _post(url, "/point", {"n": 3})[:2] == (200, {"result": {"x": 3, "y": 3}})
        assert _post(url, "/when", {"n": 2})[:2] == (200, {"result": "2024-01-02"})
        assert _post(url, "/nan", {"n": 1})[:2] == (200, {"result": None})
        assert _post(url, "/anything", {"n": 1})[:2] == (200, {"result": {"free": "form"}})


def test_validation_can_be_turned_off(tmp_path):
    with serving(tmp_path, LIES, NOTEBOOK_API_VALIDATE_RESULTS="0") as (url, _):
        assert _post(url, "/lie", {"n": 1})[:2] == (200, {"result": "not an int"})
        status, body, _ = _post(url, "/lie_bg", {"n": 1})
        assert _task(url, body["task_id"])["status"] == "completed"


def test_the_setting_is_documented(tmp_path):
    with serving(tmp_path, "def f(n: int) -> int:\n    return n\n") as _:
        assert "NOTEBOOK_API_VALIDATE_RESULTS" in (tmp_path / "livesvc" / ".env.example").read_text()
        assert "NOTEBOOK_API_VALIDATE_RESULTS" in (tmp_path / "livesvc" / "README.md").read_text()
