"""`export-sdk --verify-live URL` drives the generated client against a running service."""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CELLS = ["from typing import Optional, List\n",
         "def café(x: int, class_: str = 'a') -> dict:\n    return {'x': x, 'c': class_}\n",
         "def total(xs: List[int], note: Optional[str] = None) -> int:\n    return sum(xs)\n"]


def _run(args, cwd, env=None):
    env = dict(os.environ, PYTHONPATH=str(ROOT), **(env or {}))
    return subprocess.run([sys.executable, "-m", "backend.cli", *args], cwd=str(cwd), env=env, capture_output=True, text=True, timeout=180)


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    pytest.importorskip("requests")
    base = tmp_path_factory.mktemp("live")
    nb = base / "nb.ipynb"
    nb.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": c} for c in CELLS]}))
    assert _run(["compile", str(nb), "--output", "app", "--no-resolve-versions"], base).returncode == 0
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = dict(os.environ, NOTEBOOK_API_KEY="live-key", PYTHONPATH=str(ROOT))
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app", "--port", str(port)], cwd=str(base / "app"), env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    for _ in range(60):
        try:
            socket.create_connection(("127.0.0.1", port), 0.5).close()
            break
        except OSError:
            time.sleep(0.5)
    yield base, url
    server.terminate()
    server.wait(10)


def test_the_generated_client_passes_against_the_running_service(live):
    base, url = live
    result = _run(["export-sdk", "--app-dir", "app", "--output", "sdk.py", "--verify-live", url], base, {"NOTEBOOK_API_KEY": "live-key"})
    assert result.returncode == 0, result.stderr
    assert "Live check passed" in result.stdout


def test_a_rejected_api_key_is_reported(live):
    base, url = live
    result = _run(["export-sdk", "--app-dir", "app", "--output", "sdk.py", "--verify-live", url], base, {"NOTEBOOK_API_KEY": "wrong"})
    assert result.returncode == 1 and "HTTP 401" in result.stderr


def test_a_service_without_the_routes_is_reported(live):
    base, url = live
    other = base / "other"
    other.mkdir(exist_ok=True)
    spec = json.loads((base / "app" / "openapi.json").read_text())
    spec["paths"]["/missing"] = {"post": {"requestBody": {"content": {"application/json": {"schema": {"type": "object", "properties": {}}}}}}}
    (other / "openapi.json").write_text(json.dumps(spec))
    result = _run(["export-sdk", "--app-dir", "other", "--output", "other/sdk.py", "--verify-live", url], base, {"NOTEBOOK_API_KEY": "live-key"})
    assert result.returncode == 1 and "/missing" in result.stderr and "HTTP 404" in result.stderr


@pytest.mark.parametrize("language,name", [("python-async", "sdk_async.py"), ("typescript", "sdk.ts")])
def test_async_and_typescript_clients_are_driven_live(live, language, name):
    if language == "python-async":
        pytest.importorskip("httpx")
    else:
        import shutil
        if not shutil.which("node"):
            pytest.skip("node not installed")
    base, url = live
    args = ["export-sdk", "--app-dir", "app", "--language", language, "--output", name, "--verify-live", url]
    good = _run(args, base, {"NOTEBOOK_API_KEY": "live-key"})
    assert good.returncode == 0, good.stderr
    assert "Live check passed" in good.stdout
    bad = _run(args, base, {"NOTEBOOK_API_KEY": "wrong"})
    assert bad.returncode == 1 and "HTTP 401" in bad.stderr, bad.stderr
