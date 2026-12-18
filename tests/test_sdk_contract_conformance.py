import json
import os
import subprocess
import sys

import pytest

from backend.exporters import sdk_generator as sg
from backend.exporters.async_python_sdk import generate_python_async_sdk
from backend.exporters.sdk_conformance import check_sdk_conformance

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _contract(**over):
    body = {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "string"}}, "required": ["a"]}
    paths = {
        "/one": {"post": {"requestBody": {"content": {"application/json": {"schema": over.get("one", body)}}}}},
        "/two": {"post": {"requestBody": {"content": {"application/json": {"schema": {"type": "object", "properties": {"x": {"type": "number"}}}}}}}},
    }
    return {"openapi": "3.1.0", "info": {"title": "t", "version": "1"}, "paths": paths,
            "components": {"securitySchemes": {"K": {"type": "apiKey", "in": "header", "name": "X-API-Key"}}}}


def _write(tmp_path, doc, name="openapi.json"):
    path = tmp_path / name
    path.write_text(json.dumps(doc))
    return str(path)


@pytest.mark.parametrize("language", ["python", "python-async", "typescript"])
def test_generated_clients_conform_to_their_contract(tmp_path, language):
    spec = _write(tmp_path, _contract())
    out = str(tmp_path / ("c.ts" if language == "typescript" else "c.py"))
    {"python": sg.generate_python_sdk, "python-async": generate_python_async_sdk, "typescript": sg.generate_typescript_sdk}[language](spec, out)
    assert check_sdk_conformance(spec, out, "typescript" if language == "typescript" else "python") == []


def test_python_client_diverging_from_a_changed_contract_is_reported(tmp_path):
    spec = _write(tmp_path, _contract())
    out = str(tmp_path / "c.py")
    sg.generate_python_sdk(spec, out)
    changed = _contract(one={"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "string"}, "c": {"type": "number"}}, "required": ["a", "b"]})
    changed["paths"]["/three"] = {"post": {"requestBody": {"content": {"application/json": {"schema": {"type": "object"}}}}}}
    del changed["paths"]["/two"]
    findings = check_sdk_conformance(_write(tmp_path, changed, "new.json"), out, "python")
    text = "\n".join(findings)
    assert "/three is in the contract but the client has no method" in text
    assert "method two() for /two, which the contract does not define" in text
    assert "property 'c' is missing from OneRequest" in text
    assert "'b' is required by the contract but optional in OneRequest" in text


def test_typescript_required_drift_and_auth_header(tmp_path):
    spec = _write(tmp_path, _contract())
    out = tmp_path / "c.ts"
    sg.generate_typescript_sdk(spec, str(out))
    text = out.read_text().replace("a: number", "a?: number", 1).replace("X-API-Key", "X-Other")
    out.write_text(text)
    findings = "\n".join(check_sdk_conformance(spec, str(out), "typescript"))
    assert "'a' is required by the contract but optional in OneRequest" in findings
    assert "X-API-Key header, which the client never sends" in findings


def test_client_without_the_mapping_table_cannot_be_certified(tmp_path):
    spec = _write(tmp_path, _contract())
    out = tmp_path / "c.py"
    out.write_text("class NotebookAPIClient:\n    pass\n")
    assert "no ENDPOINT_METHODS table" in check_sdk_conformance(spec, str(out), "python")[0]


def test_cli_export_sdk_passes_and_a_broken_table_is_caught(tmp_path):
    spec = _write(tmp_path, _contract())
    env = dict(os.environ, PYTHONPATH=ROOT)
    ok = subprocess.run([sys.executable, "-m", "backend.cli", "export-sdk", "--openapi", spec, "--output", str(tmp_path / "ok.py")],
                        capture_output=True, text=True, env=env, timeout=60)
    assert ok.returncode == 0, ok.stderr
    # a generator regression is simulated by a table that names a method the client lacks
    from backend.exporters import sdk_conformance
    src = (tmp_path / "ok.py").read_text().replace('"/two": "two"', '"/two": "twoo"').replace("'/two': 'two'", "'/two': 'twoo'")
    (tmp_path / "bad.py").write_text(src)
    assert any("twoo()" in f for f in sdk_conformance.check_sdk_conformance(spec, str(tmp_path / "bad.py"), "python"))
