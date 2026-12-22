"""Build the generated image, run it as a container and drive it through its real HTTP surface.

Needs a running Docker daemon and is skipped without one (CI's docker-smoke job runs it). Covers what the static
Dockerfile tests cannot: the image builds from the generated files alone, the container becomes healthy and ready,
the live contract check passes against it, a background task completes, and the task record survives a container
restart on the volume the Dockerfile declares.
"""
import json
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _docker_available():
    return bool(shutil.which("docker")) and subprocess.run(["docker", "info"], capture_output=True).returncode == 0


pytestmark = pytest.mark.skipif(not _docker_available(), reason="needs a running Docker daemon")

CELLS = ["def add(a: int, b: int) -> int:\n    return a + b\n",
         "# notebook-to-api: background\ndef slow(n: int = 1) -> int:\n    return n * 2\n"]


def _get(url, key):
    request = urllib.request.Request(url, headers={"X-API-Key": key})
    with urllib.request.urlopen(request, timeout=10) as reply:
        return json.loads(reply.read())


def _wait_ready(url, key, seconds=120):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            if _get(url + "/ready", key).get("status") == "ready":
                return
        except Exception:  # noqa: BLE001 - not up yet
            time.sleep(1)
    raise AssertionError("the container never became ready")


def test_generated_image_runs_passes_the_live_contract_and_keeps_tasks_across_a_restart(tmp_path):
    nb = tmp_path / "nb.ipynb"
    nb.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": c} for c in CELLS]}))
    app = tmp_path / "app"
    subprocess.run([sys.executable, "-m", "backend.cli", "compile", str(nb), "--output", str(app)], cwd=ROOT, check=True,
                   capture_output=True, timeout=300)
    tag = "n2a-it-" + uuid.uuid4().hex[:8]
    name, volume, key = tag, tag + "-data", "it-key-" + uuid.uuid4().hex
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    try:
        subprocess.run(["docker", "build", "-t", tag, str(app)], check=True, capture_output=True, timeout=1500)
        subprocess.run(["docker", "volume", "create", volume], check=True, capture_output=True)
        subprocess.run(["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8000", "-e", f"NOTEBOOK_API_KEY={key}",
                        "-e", "NOTEBOOK_API_ALLOWED_ORIGINS=http://localhost",  # the image refuses to start without it
                        "-v", f"{volume}:/data", tag], check=True, capture_output=True)
        _wait_ready(url, key)

        from backend.exporters.openapi_contract import check_live_behaviour
        assert check_live_behaviour(str(app / "openapi.json"), url, key) == []

        import httpx
        started = httpx.post(url + "/slow", json={"n": 4}, headers={"X-API-Key": key}).json()
        task_id = started["task_id"]
        for _ in range(60):
            record = _get(f"{url}/tasks/{task_id}", key)
            if record["status"] == "completed":
                break
            time.sleep(0.5)
        assert record["status"] == "completed"

        subprocess.run(["docker", "restart", name], check=True, capture_output=True, timeout=120)
        _wait_ready(url, key)
        assert _get(f"{url}/tasks/{task_id}", key)["status"] == "completed"
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        subprocess.run(["docker", "volume", "rm", volume], capture_output=True)
        subprocess.run(["docker", "rmi", "-f", tag], capture_output=True)
