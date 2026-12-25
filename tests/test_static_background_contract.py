"""The compile-time contract of a background (task_id) endpoint says what the served app says: it is asynchronous,
takes ?callback_url=, names its eventual result schema, and the /tasks/{task_id} poll is there. So clients built
from the compile-time contract poll for the result instead of returning the enqueue acknowledgement."""
import json

from backend.exporters.openapi_contract import compare_contracts
from backend.exporters.sdk_generator import generate_python_sdk, generate_typescript_sdk
from backend.exporters.static_openapi import build_static_openapi, collect_models
from tests.live_service import serving

CELLS = ("from dataclasses import dataclass\n@dataclass\nclass R:\n    n: int\n",
         "# notebook-to-api: background\ndef slow(n: int) -> R:\n    return R(n)\n",
         "def fast(n: int) -> int:\n    return n\n")


def _static():
    functions = [{"name": "slow", "args": [{"name": "n", "type": "int"}], "return_type": "R"},
                 {"name": "fast", "args": [{"name": "n", "type": "int"}], "return_type": "int"}]
    document, _ = build_static_openapi(functions, models=collect_models([CELLS[0]]), background={"slow"})
    return document


def test_static_background_operation_carries_the_served_markers():
    document = _static()
    slow = document["paths"]["/slow"]["post"]
    assert slow["x-notebook-to-api-async"] is True
    assert "x-notebook-to-api-result-schema" in slow
    assert [p["name"] for p in slow["parameters"]] == ["callback_url"]
    assert "get" in document["paths"]["/tasks/{task_id}"]
    fast = document["paths"]["/fast"]["post"]
    assert "x-notebook-to-api-async" not in fast and "parameters" not in fast


def test_no_tasks_path_without_a_background_endpoint():
    document, _ = build_static_openapi([{"name": "fast", "args": [], "return_type": "int"}])
    assert "/tasks/{task_id}" not in document["paths"]


def test_sdks_built_from_the_compile_time_contract_poll_for_background_results(tmp_path):
    spec = tmp_path / "openapi.json"
    spec.write_text(json.dumps(_static()))
    python = tmp_path / "client.py"
    typescript = tmp_path / "client.ts"
    generate_python_sdk(str(spec), str(python))
    generate_typescript_sdk(str(spec), str(typescript))
    py, ts = python.read_text(), typescript.read_text()
    assert "def slow_and_wait" in py and "callback_url" in py
    assert "slowAndWait" in ts or "slow_and_wait" in ts
    assert "callback_url" in ts


def test_compiled_background_contract_matches_the_served_one(tmp_path):
    with serving(tmp_path, *CELLS) as (_url, served_path):
        served = json.loads(open(served_path).read())
    static = json.loads((tmp_path / "livesvc" / "openapi.json").read_text())
    assert static["paths"]["/slow"]["post"]["x-notebook-to-api-async"] is True
    assert compare_contracts(static, served) == []
