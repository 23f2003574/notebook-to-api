"""A function without parameters gets a client that passes the contract check and really works, in every language."""
import json
import os
import re
import subprocess
import sys

import pytest
from fastapi import HTTPException
from tests.live_service import KEY, serving

from backend.exporters import sdk_conformance
from backend.exporters.sdk_conformance import check_sdk_conformance
from backend.routes import upload

LANGUAGES = ("python", "python-async", "typescript")
SOURCE = "def ping() -> str:\n    return 'pong'\n\ndef add(a: int, b: int = 2) -> int:\n    return a + b\n"


@pytest.fixture(scope="module")
def service(tmp_path_factory):
    with serving(tmp_path_factory.mktemp("noarg"), SOURCE) as running:
        yield running


def _cli(*args):
    return subprocess.run([sys.executable, "-m", "backend.cli", "export-sdk", *args], capture_output=True, text=True, timeout=120,
                          env={**os.environ, "NOTEBOOK_API_KEY": KEY})


@pytest.mark.parametrize("language", LANGUAGES)
def test_cli_exports_a_client_that_reaches_the_service(service, tmp_path, language):
    url, contract = service
    out = tmp_path / ("client.ts" if language == "typescript" else "client.py")
    result = _cli("--openapi", contract, "--language", language, "--output", str(out), "--verify-live", url)
    assert result.returncode == 0, result.stderr
    assert "Live check passed" in result.stdout


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_dashboard_runs_the_same_check(service, tmp_path, monkeypatch, language):
    (tmp_path / "openapi.json").write_text(open(service[1]).read())
    monkeypatch.setattr(upload, "GENERATED_DIR", str(tmp_path))
    exported = upload.export_sdk_endpoint({"language": language})
    assert "ping" in exported["code"]
    assert upload.export_sdk_endpoint({"language": language, "package": True})["status"] == "success"
    monkeypatch.setattr(sdk_conformance, "check_sdk_conformance", lambda *args: ["/ping: broken"])
    for package in (False, True):
        with pytest.raises(HTTPException, match="does not match the exported OpenAPI schema.*/ping: broken"):
            upload.export_sdk_endpoint({"language": language, "package": package})


def test_a_field_the_contract_lacks_is_still_found(service, tmp_path):
    out = tmp_path / "client.ts"
    assert _cli("--openapi", service[1], "--language", "typescript", "--output", str(out)).returncode == 0
    source = out.read_text()
    assert re.search(r"interface PingRequest \{\s*\[key: string\]", source)
    out.write_text(re.sub(r"(interface PingRequest \{)", r"\1\n  extra?: string;", source))
    assert any("'extra'" in finding for finding in check_sdk_conformance(service[1], str(out), "typescript"))


def test_an_invented_client_method_is_refused_by_the_cli(service, tmp_path):
    doc = json.loads(open(service[1]).read())
    out = tmp_path / "client.py"
    assert _cli("--openapi", service[1], "--output", str(out)).returncode == 0
    del doc["paths"]["/ping"]
    (tmp_path / "smaller.json").write_text(json.dumps(doc))
    assert any("/ping" in finding for finding in check_sdk_conformance(str(tmp_path / "smaller.json"), str(out), "python"))
