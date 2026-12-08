"""export-sdk straight after compile: request models are typed from the compile-time (inline) contract, exactly as from the
runtime-exported one."""
import importlib
import json
import re
import subprocess
import sys
from pathlib import Path

import nbformat
import pytest
from fastapi.testclient import TestClient

from backend.compiler import compile_notebook
from backend.exporters.sdk_generator import _request_body_schema, unsupported_annotations

ROOT = Path(__file__).resolve().parent.parent
NOTEBOOK = '''from enum import Enum
from typing import Optional, List
from datetime import datetime
from uuid import UUID
from pydantic import BaseModel

class Color(Enum):
    RED = "red"
    BLUE = "blue"

class Item(BaseModel):
    name: str
    qty: int = 1

def predict(items: List[Item], color: Color = Color.RED, when: Optional[datetime] = None, ident: UUID = None, scale: float = 1.0) -> float:
    """Predict."""
    return scale

class Opaque:
    pass

def other(x: Opaque) -> int:
    return 1
'''


@pytest.fixture(scope="module")
def compiled(tmp_path_factory):
    base = tmp_path_factory.mktemp("sdk_static")
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell(NOTEBOOK)]
    nbformat.write(nb, str(base / "n.ipynb"))
    compile_notebook(str(base / "n.ipynb"), str(base / "out"))
    return base


def _export(app_dir, language, output):
    return subprocess.run([sys.executable, "-m", "backend.cli", "export-sdk", "--app-dir", str(app_dir), "--language", language, "--output", str(output)],
                          cwd=ROOT, capture_output=True, text=True)


def _runtime_app_dir(compiled, monkeypatch):
    """The same app with its openapi.json replaced by the runtime-exported one (components-based, $ref request bodies)."""
    runtime_dir = compiled / "runtime_copy"
    if not runtime_dir.exists():
        monkeypatch.setenv("NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS", "0")
        monkeypatch.syspath_prepend(str(compiled))
        before = set(sys.modules)
        try:
            document = TestClient(importlib.import_module("out.app").app).get("/openapi.json").json()
        finally:
            for name in set(sys.modules) - before:
                del sys.modules[name]
        runtime_dir.mkdir()
        (runtime_dir / "openapi.json").write_text(json.dumps(document))
    return runtime_dir


def _fields(source, header):
    start = source.index(header)
    end = re.search(r"\n\n|\n\}", source[start:]).start()
    return source[start:start + end]


def test_the_compile_time_contract_is_inline_and_is_now_read(compiled):
    document = json.loads((compiled / "out" / "openapi.json").read_text())
    body = document["paths"]["/predict"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert "$ref" not in body and "properties" in body  # the shape the generators used to ignore
    schema = _request_body_schema(document, document["paths"]["/predict"])
    assert set(schema["properties"]) == {"items", "color", "when", "ident", "scale"} and schema["required"] == ["items"]


def test_typescript_request_is_fully_typed(compiled):
    out = compiled / "client.ts"
    result = _export(compiled / "out", "typescript", out)
    assert result.returncode == 0, result.stderr
    source = out.read_text()
    block = source[source.index("export interface PredictRequest"):].split("}\n", 1)[0]
    assert "[key: string]: unknown" not in block
    assert 'items: ({ "name": string; "qty"?: number })[];' in block or 'items: { "name": string; "qty"?: number }[];' in block
    assert 'color?: "red" | "blue";' in block and "when?: string | null;" in block and "ident?: string | null;" in block and "scale?: number;" in block


@pytest.mark.parametrize("language", ["python", "python-async"])
def test_python_requests_are_fully_typed(compiled, language):
    out = compiled / f"client_{language}.py"
    result = _export(compiled / "out", language, out)
    assert result.returncode == 0, result.stderr
    source = out.read_text()
    block = source[source.index("class PredictRequest"):].split("\n\n", 1)[0]
    assert re.search(r"items: List\[", source) and "\n    items:" in source.split("class PredictRequest")[0].rsplit("class _PredictRequestBase", 1)[-1]
    assert "color: Literal['red', 'blue']" in block
    assert "when: Optional[str]" in block and "scale: float" in block
    compile(source, out.name, "exec")  # the generated client is valid Python


def test_compile_time_and_runtime_contracts_generate_the_same_models(compiled, monkeypatch):
    runtime_dir = _runtime_app_dir(compiled, monkeypatch)
    for language, header in (("typescript", "export interface PredictRequest"), ("python", "class PredictRequest")):
        static_out, runtime_out = compiled / f"s_{language}", compiled / f"r_{language}"
        assert _export(compiled / "out", language, static_out).returncode == 0
        assert _export(runtime_dir, language, runtime_out).returncode == 0
        assert _fields(static_out.read_text(), header) == _fields(runtime_out.read_text(), header)


def test_unsupported_annotations_are_reported_not_silently_untyped(compiled):
    assert unsupported_annotations(compiled / "out" / "openapi.json") == ["Opaque"]
    result = _export(compiled / "out", "typescript", compiled / "warn.ts")
    assert result.returncode == 0 and "x-unsupported-type" in result.stderr and "Opaque" in result.stderr
    assert unsupported_annotations(compiled / "missing.json") == []
