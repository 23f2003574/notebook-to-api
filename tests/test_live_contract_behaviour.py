"""`check-live-contract` calls a running service and compares the answers with its OpenAPI contract."""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from backend.exporters.openapi_contract import schema_violation

ROOT = Path(__file__).resolve().parent.parent
CELLS = ["from typing import Optional, List\n",
         "def café(x: int, class_: str = 'a') -> dict:\n    return {'x': x, 'c': class_}\n",
         "def total(xs: List[int], note: Optional[str] = None) -> int:\n    return sum(xs)\n",
         "def boom(x: int) -> int:\n    raise ValueError('bad')\n"]


def _run(args, cwd, key="live-key"):
    env = dict(os.environ, PYTHONPATH=str(ROOT), NOTEBOOK_API_KEY=key)
    return subprocess.run([sys.executable, "-m", "backend.cli", *args], cwd=str(cwd), env=env, capture_output=True, text=True, timeout=180)


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    pytest.importorskip("httpx")
    base = tmp_path_factory.mktemp("contract")
    nb = base / "nb.ipynb"
    nb.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": c} for c in CELLS]}))
    assert _run(["compile", str(nb), "--output", "app", "--no-resolve-versions"], base).returncode == 0
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app", "--port", str(port)], cwd=str(base / "app"),
                              env=dict(os.environ, PYTHONPATH=str(ROOT), NOTEBOOK_API_KEY="live-key"),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        try:
            socket.create_connection(("127.0.0.1", port), 0.5).close()
            break
        except OSError:
            time.sleep(0.5)
    yield base, f"http://127.0.0.1:{port}"
    server.terminate()
    server.wait(10)


def test_the_running_service_behaves_as_its_contract_documents(live):
    base, url = live
    result = _run(["check-live-contract", url, "--app-dir", "app"], base)
    assert result.returncode == 0, result.stderr
    assert "Live contract check passed" in result.stdout


def test_a_response_that_breaks_the_documented_schema_is_reported(live):
    base, url = live
    spec = json.loads((base / "app" / "openapi.json").read_text())
    spec["paths"]["/total"]["post"]["responses"]["200"]["content"]["application/json"]["schema"] = {
        "type": "object", "properties": {"result": {"type": "string"}}, "required": ["result"]}
    (base / "drifted.json").write_text(json.dumps(spec))
    result = _run(["check-live-contract", url, "--openapi", "drifted.json"], base)
    assert result.returncode == 1 and "POST /total" in result.stderr and "expected string, got int" in result.stderr


def test_a_missing_route_or_wrong_key_is_reported(live):
    base, url = live
    spec = json.loads((base / "app" / "openapi.json").read_text())
    spec["paths"]["/gone"] = {"post": {"responses": {"200": {"description": "ok"}}}}
    (base / "extra.json").write_text(json.dumps(spec))
    result = _run(["check-live-contract", url, "--openapi", "extra.json"], base)
    assert result.returncode == 1 and "POST /gone: answered 404" in result.stderr
    assert _run(["check-live-contract", url, "--app-dir", "app"], base, key="wrong").returncode == 1


def test_schema_violation_keywords():
    doc = {}
    assert schema_violation(doc, {"type": "integer"}, 3) is None
    assert "expected integer" in schema_violation(doc, {"type": "integer"}, True)
    assert schema_violation(doc, {"anyOf": [{"type": "string"}, {"type": "null"}]}, None) is None
    assert "required property 'a'" in schema_violation(doc, {"type": "object", "required": ["a"]}, {})
    assert "[1]" in schema_violation(doc, {"type": "array", "items": {"type": "integer"}}, [1, "x"])
    assert schema_violation(doc, {}, object()) is None


def test_service_routes_and_background_task_lifecycle_are_checked(tmp_path):
    """/health, /ready, /metrics, /tasks, /auth, /cache, the key gate and a background task run to completion."""
    pytest.importorskip("httpx")
    nb = tmp_path / "nb.ipynb"
    cells = ["# notebook-to-api: background\ndef work(n: int = 1) -> int:\n    return n + 1\n"]
    nb.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": c} for c in cells]}))
    assert _run(["compile", str(nb), "--output", "app", "--no-resolve-versions"], tmp_path).returncode == 0
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app", "--port", str(port)], cwd=str(tmp_path / "app"),
                              env=dict(os.environ, PYTHONPATH=str(ROOT), NOTEBOOK_API_KEY="live-key"),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                socket.create_connection(("127.0.0.1", port), 0.5).close()
                break
            except OSError:
                time.sleep(0.5)
        url = f"http://127.0.0.1:{port}"
        from backend.exporters.openapi_contract import check_live_behaviour
        assert check_live_behaviour(str(tmp_path / "app" / "openapi.json"), url, "live-key") == []
        # A client holding the wrong key is told the service rejected it.
        assert check_live_behaviour(str(tmp_path / "app" / "openapi.json"), url, "other-key")
    finally:
        server.terminate()
        server.wait(10)
