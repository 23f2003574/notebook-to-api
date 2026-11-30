"""Compiling writes openapi.json from the analysed signatures, so SDK and OpenAPI export need no notebook libraries."""
import json
import subprocess
import sys
from pathlib import Path

import nbformat
import pytest

from backend.compiler import compile_notebook
from backend.exporters.static_openapi import build_static_openapi, type_schema

ROOT = Path(__file__).resolve().parent.parent
CODE = '''import numpy as np
import pandas as pd

def add(a: int, b: int = 2) -> int:
    """Add two numbers.

    Longer text."""
    return a + b

def stats(values: list[float], label: str | None = None, table: pd.DataFrame = None) -> dict[str, float]:
    return {}
'''


@pytest.fixture
def compiled(tmp_path):
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell(CODE))
    path = tmp_path / "nb.ipynb"
    path.write_text(nbformat.writes(nb))
    out = tmp_path / "out"
    compile_notebook(str(path), str(out))
    return out


def test_compile_writes_a_deterministic_contract(compiled, tmp_path):
    first = (compiled / "openapi.json").read_text()
    nb = next(tmp_path.glob("*.ipynb"))
    other = tmp_path / "other"
    compile_notebook(str(nb), str(other))
    assert (other / "openapi.json").read_text() == first
    doc = json.loads(first)
    add = doc["paths"]["/add"]["post"]
    assert add["operationId"] == "add" and add["summary"] == "Add two numbers."
    body = add["requestBody"]["content"]["application/json"]["schema"]
    assert body["required"] == ["a"] and body["properties"]["b"] == {"type": "integer", "default": 2}
    assert doc["info"]["x-generated-by"] == "compile-time analysis"


def test_types_are_translated_and_unsupported_ones_are_flagged_not_dropped(compiled):
    props = json.loads((compiled / "openapi.json").read_text())["paths"]["/stats"]["post"]["requestBody"][
        "content"]["application/json"]["schema"]["properties"]
    assert props["values"] == {"type": "array", "items": {"type": "number"}}
    assert props["label"] == {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None}
    assert props["table"]["x-unsupported-type"] == "pd.DataFrame"
    seen = set()
    type_schema("pd.DataFrame", seen)
    assert seen == {"pd.DataFrame"}
    assert build_static_openapi([{"name": "f", "args": [{"name": "x", "type": "Foo"}], "return_type": "Foo"}])[1] == ["Foo"]


def test_sdk_and_openapi_export_work_without_the_notebook_libraries(compiled, tmp_path):
    """numpy/pandas are imported by the notebook; the export must not import it (no executed generated code)."""
    marker = tmp_path / "executed"
    runtime = compiled / "runtime" / "notebook_module.py"
    runtime.write_text(f"open({str(marker)!r}, 'w').write('x')\n" + runtime.read_text())
    env_cmd = [sys.executable, "-m", "backend.cli"]
    sdk = subprocess.run(env_cmd + ["export-sdk", "--app-dir", str(compiled), "--output", str(tmp_path / "client.py")],
                         cwd=ROOT, capture_output=True, text=True)
    assert sdk.returncode == 0, sdk.stderr
    assert "def add(" in (tmp_path / "client.py").read_text()
    assert not marker.exists()


@pytest.fixture
def clean_modules():
    before = set(sys.modules)
    yield
    for name in set(sys.modules) - before:
        del sys.modules[name]


def test_export_openapi_falls_back_to_the_stored_contract_when_a_library_is_missing(compiled, tmp_path, clean_modules):
    from backend.exporters import openapi_exporter

    from backend.compiler import package_name_for_output_dir

    out = tmp_path / "exported.json"
    openapi_exporter.export_openapi_schema(str(out), package_name_for_output_dir(str(compiled)), app_dir=str(compiled))
    assert json.loads(out.read_text()) == json.loads((compiled / "openapi.json").read_text())


def test_a_foreign_openapi_file_is_never_mistaken_for_the_compile_time_contract(tmp_path):
    from backend.exporters.openapi_exporter import _compile_time_schema

    (tmp_path / "openapi.json").write_text(json.dumps({"openapi": "3.1.0", "info": {"title": "x"}, "paths": {}}))
    assert _compile_time_schema(str(tmp_path)) is None and _compile_time_schema(None) is None
