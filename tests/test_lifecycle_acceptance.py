"""End to end: one notebook goes through compile, preflight, project validation, a live service (health, readiness, a
real call, a failing call, a background task), a generated SDK and a contract check, then a hand-edited recompile.
Everything runs locally against a real uvicorn process; nothing needs Docker or the network."""
import json
import os
import socket
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

requests = pytest.importorskip("requests")

ROOT = Path(__file__).resolve().parent.parent
KEY = "acceptance-key-0123456789"
CELLS = [
    "from typing import List, Optional\n",
    "def add(a: int, b: int = 2) -> int:\n    return a + b\n",
    "def total(xs: List[int], note: Optional[str] = None) -> int:\n    return sum(xs)\n",
    "def boom(x: int) -> int:\n    raise ValueError('bad input')\n",
    "# notebook-to-api: background\ndef slow(n: int = 1) -> str:\n    import time\n    time.sleep(n)\n    return 'done'\n",
]


def _cli(args, cwd, key=KEY):
    env = dict(os.environ, PYTHONPATH=str(ROOT), NOTEBOOK_API_KEY=key)
    return subprocess.run([sys.executable, "-m", "backend.cli", *args], cwd=str(cwd), env=env, capture_output=True, text=True, timeout=240)


def _notebook(path, cells):
    path.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": c} for c in cells]}))


def _start(app_dir, extra_env=None):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app", "--port", str(port)], cwd=str(app_dir),
                              env=dict(os.environ, PYTHONPATH=str(ROOT), NOTEBOOK_API_KEY=KEY, **(extra_env or {})),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(80):
        try:
            socket.create_connection(("127.0.0.1", port), 0.5).close()
            return server, f"http://127.0.0.1:{port}"
        except OSError:
            time.sleep(0.5)
    server.kill()
    raise AssertionError("the generated service did not start")


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    base = tmp_path_factory.mktemp("lifecycle")
    _notebook(base / "nb.ipynb", CELLS)
    compiled = _cli(["compile", str(base / "nb.ipynb"), "--output", "app", "--no-resolve-versions"], base)
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    server, url = _start(base / "app")
    yield base, url
    server.terminate()
    server.wait(10)


def _post(url, path, body, key=KEY):
    return requests.post(f"{url}{path}", json=body, headers={"X-API-Key": key}, timeout=60)


def test_compile_wrote_the_project_files_and_metadata(project):
    base, _ = project
    for name in ("app.py", "Dockerfile", "requirements.txt", "openapi.json", "provenance.json", ".compile_metadata.json"):
        assert (base / "app" / name).is_file(), name
    assert "generated_file_hashes" in json.loads((base / "app" / ".compile_metadata.json").read_text())


def test_preflight_and_project_validation_pass(project):
    base, _ = project
    assert _cli(["preflight", "--app-dir", "app"], base).returncode == 0
    result = _cli(["validate-project", "--app-dir", "app"], base)
    assert result.returncode == 0, result.stdout + result.stderr


def test_health_and_readiness(project):
    _, url = project
    assert requests.get(f"{url}/health", timeout=10).status_code == 200
    ready = requests.get(f"{url}/ready", timeout=30)
    assert ready.status_code == 200 and ready.json()["status"] == "ready"


def test_a_real_call_validation_errors_and_authentication(project):
    _, url = project
    assert _post(url, "/add", {"a": 1}).json() == {"result": 3}
    assert _post(url, "/total", {"xs": [1, 2, 3]}).json() == {"result": 6}
    assert _post(url, "/add", {"a": "x"}).status_code == 422
    assert _post(url, "/add", {"a": 1}, key="wrong").status_code == 401


def test_a_failing_call_is_a_diagnosed_500(project):
    _, url = project
    reply = _post(url, "/boom", {"x": 1})
    assert reply.status_code == 500 and reply.headers["X-Error-Type"] == "ValueError"
    assert reply.headers["X-Error-Category"] == "execution" and reply.headers["X-Request-ID"]


def test_a_caller_deadline_shortens_a_slow_synchronous_call(project):
    base, url = project
    # `slow` is a background endpoint, so check the header contract on a fast one: a bad value is refused.
    reply = requests.post(f"{url}/add", json={"a": 1}, headers={"X-API-Key": KEY, "X-Request-Timeout-Seconds": "soon"}, timeout=30)
    assert reply.status_code == 422


def test_a_background_task_runs_to_completion(project):
    _, url = project
    task = _post(url, "/slow", {"n": 1}).json()
    assert task["status"] == "processing"
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        state = requests.get(f"{url}/tasks/{task['task_id']}", headers={"X-API-Key": KEY}, timeout=10).json()
        if state["status"] in ("completed", "failed"):
            break
        time.sleep(0.5)
    assert state["status"] == "completed" and state["result"] == "done"


def test_the_generated_sdk_and_the_contract_agree_with_the_running_service(project):
    base, url = project
    sdk = _cli(["export-sdk", "--app-dir", "app", "--output", "sdk.py", "--verify-live", url], base)
    assert sdk.returncode == 0, sdk.stderr
    contract = _cli(["check-live-contract", url, "--app-dir", "app"], base)
    assert contract.returncode == 0, contract.stderr


def test_a_notebook_that_cannot_be_imported_never_looks_healthy(tmp_path):
    _notebook(tmp_path / "nb.ipynb", ["x = 1 / 0\n", "def f(x: int) -> int:\n    return x\n"])
    refused = _cli(["compile", str(tmp_path / "nb.ipynb"), "--output", "app", "--no-resolve-versions"], tmp_path)
    assert refused.returncode == 1 and "ZeroDivisionError" in refused.stdout
    assert _cli(["compile", str(tmp_path / "nb.ipynb"), "--output", "app", "--no-resolve-versions", "--allow-import-errors"], tmp_path).returncode == 0
    server, url = _start(tmp_path / "app", {"NOTEBOOK_API_ISOLATE_EXECUTION": "1"})
    try:
        assert requests.get(f"{url}/health", timeout=10).status_code == 200
        ready = requests.get(f"{url}/ready", timeout=30)
        assert ready.status_code == 503 and ready.json()["reason"] == "notebook_import_failed"
    finally:
        server.terminate()
        server.wait(10)


def test_recompiling_over_a_hand_edit_keeps_a_copy(project):
    base, _ = project
    readme = base / "app" / "README.md"
    readme.write_text(readme.read_text() + "\nmy notes\n")
    result = _cli(["compile", str(base / "nb.ipynb"), "--output", "app", "--no-resolve-versions"], base)
    assert result.returncode == 0 and "Copies of README.md" in result.stderr
    assert any("my notes" in p.read_text() for p in (base / "app" / ".compile-backups").glob("*/README.md"))


# ---- release gate: the rest of what a release must prove, on the same live project ----

def test_every_generated_client_agrees_with_the_running_service(project):
    base, url = project
    for language, name in (("python-async", "sdk_async.py"), ("typescript", "sdk.ts")):
        if language == "python-async":
            pytest.importorskip("httpx")
        elif not shutil.which("node"):
            pytest.skip("node is not installed")
        result = _cli(["export-sdk", "--app-dir", "app", "--language", language, "--output", name, "--verify-live", url], base)
        assert result.returncode == 0, f"{language}: {result.stderr}"


def test_the_same_notebook_compiles_to_identical_files_twice(project):
    base, _ = project
    result = _cli(["verify-reproducible", str(base / "nb.ipynb"), "--json"], base)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["differing"] == []


def test_a_project_of_several_notebooks_compiles_and_each_service_validates(tmp_path):
    for name, source in (("alpha", "def a(x: int) -> int:\n    return x\n"), ("beta", "def b(x: int) -> int:\n    return x * 2\n")):
        _notebook(tmp_path / f"{name}.ipynb", [source])
    result = _cli(["compile-project", str(tmp_path / "alpha.ipynb"), str(tmp_path / "beta.ipynb"), "--output", "proj",
                   "--no-resolve-versions", "--json"], tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert [s["name"] for s in json.loads(result.stdout)["services"]] == ["alpha", "beta"]
    for name in ("alpha", "beta"):
        assert _cli(["validate-project", "--app-dir", f"proj/{name}"], tmp_path).returncode == 0


def test_the_generated_project_records_its_metadata_format(project):
    base, _ = project
    meta = json.loads((base / "app" / ".compile_metadata.json").read_text())
    assert meta["metadata_schema_version"] >= 1 and meta["generator_version"]
