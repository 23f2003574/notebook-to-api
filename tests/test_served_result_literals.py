"""Literal results and Annotated result limits are served as the compile-time contract states them, nested and
optional ones included, and every generated client still verifies against the running app."""
import json

from backend.exporters.openapi_contract import compare_contracts, normalize_schema
from backend.sdk_compat import check_sdk_compatibility
from tests.live_service import KEY, serving

CELLS = (
    "from typing import Annotated, Literal, Optional\nfrom pydantic import Field\n",
    "def lit(k: int) -> Literal['a', 'b']:\n    return 'a' if k else 'b'\n",
    "def ann(n: int) -> Annotated[int, Field(ge=0, le=100)]:\n    return abs(n) % 100\n",
    "def opt_lit(k: int) -> Optional[Literal[1, 2]]:\n    return 1 if k else None\n",
    "def many(n: int) -> list[Annotated[float, Field(gt=0)]]:\n    return [1.5] * abs(n)\n",
)


def _result(doc, path):
    schema = doc["paths"][path]["post"]["responses"]["200"]["content"]["application/json"]["schema"]
    return normalize_schema(doc, schema)["properties"]["result"]


def test_literal_and_annotated_results_are_served_as_compiled(tmp_path):
    with serving(tmp_path, *CELLS, NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (url, served_path):
        contract = str(tmp_path / "livesvc" / "openapi.json")
        outcome = check_sdk_compatibility(contract, url, KEY)
        served = json.loads(open(served_path).read())
    failing = {r["component"]: r["findings"] for r in outcome["components"] if r["status"] not in ("verified", "unsupported")}
    assert not failing, failing
    assert _result(served, "/lit") == {"type": "string", "enum": ["a", "b"]}
    assert _result(served, "/ann") == {"type": "integer", "minimum": 0, "maximum": 100}
    assert {"type": "number", "exclusiveMinimum": 0} in _result(served, "/many")["items"]["anyOf"]
    assert {"type": "null"} in _result(served, "/opt_lit")["anyOf"]
    static = json.loads(open(contract).read())
    assert not compare_contracts(static, served)
