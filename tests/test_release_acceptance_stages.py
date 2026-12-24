"""Release acceptance, stage by stage: one deterministic project goes through validation, provenance, compilation,
serving, failure diagnostics, cleanup, SDK compatibility, deployment checks and regeneration. Every check names its
lifecycle stage, so a red run says which stage broke. Real generated app, real uvicorn, no network or Docker."""
import glob
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

requests = pytest.importorskip("requests")

from tests.test_lifecycle_acceptance import KEY, ROOT, _cli, _notebook, _post, _start  # noqa: E402

MAIN = [
    "import tempfile\n%run helper.ipynb\n",
    "def add(a: int, b: int = 2) -> int:\n    return a + HELPER + b\n",
    "def scratch(n: int) -> int:\n    open(tempfile.mkdtemp(prefix='acceptance_') + '/f', 'w').write('x' * n)\n    return n\n",
    "def boom(x: int) -> int:\n    return 1 // x\n",
]
HELPER = ["HELPER = 0\n"]


def stage(name, condition, detail=""):
    assert condition, f"[stage: {name}] {detail}"


@pytest.fixture(scope="module")
def lifecycle(tmp_path_factory):
    base = tmp_path_factory.mktemp("stages")
    _notebook(base / "nb.ipynb", MAIN)
    _notebook(base / "helper.ipynb", HELPER)
    pkg = base / "localpkg"
    (pkg / "localpkg").mkdir(parents=True)
    (pkg / "localpkg" / "__init__.py").write_text("V = 1\n")
    (pkg / "setup.py").write_text("from setuptools import setup\nsetup(name='localpkg', version='0.1', packages=['localpkg'])\n")
    compiled = _cli(["compile", "nb.ipynb", "--output", "app", "--no-resolve-versions"], base)
    stage("compilation", compiled.returncode == 0, compiled.stdout + compiled.stderr)
    (base / "tmp").mkdir()
    server, url = _start(base / "app", {"TMPDIR": str(base / "tmp"), "NOTEBOOK_API_ISOLATE_EXECUTION": "1", "NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES": "0", "NOTEBOOK_API_ALLOWED_ORIGINS": "https://app.example.com"})
    yield base, url
    server.terminate()
    server.wait(10)


def test_ingestion_and_validation_stages_are_all_reported(lifecycle):
    base, _ = lifecycle
    result = _cli(["validate", "nb.ipynb", "--json", "--check-imports"], base)
    report = json.loads(result.stdout)
    stages = {s["stage"]: s["status"] for s in report["stages"]}
    stage("validation", result.returncode == 0 and report["verification"] == "verified", json.dumps(stages))
    stage("dependency-resolution", stages["notebook_dependencies"] == "passed", json.dumps(report["stages"]))
    stage("sandbox-import", stages["sandbox_import"] == "passed", json.dumps(report["stages"]))
    graph = next(s for s in report["stages"] if s["stage"] == "notebook_dependencies")["graph"]
    stage("dependency-resolution", graph == {"nb.ipynb": ["helper.ipynb"]}, str(graph))


def test_an_unverifiable_validation_is_never_called_verified(lifecycle):
    base, _ = lifecycle
    report = json.loads(_cli(["validate", "nb.ipynb", "--json", "--static-only"], base).stdout)
    stage("validation", report["verification"] == "partial", "an import stage that did not run must leave the result partial")


def test_serving_readiness_and_endpoint_results(lifecycle):
    _, url = lifecycle
    ready = requests.get(f"{url}/ready", timeout=30)
    stage("readiness", ready.status_code == 200, ready.text[:300])
    stage("endpoint-execution", _post(url, "/add", {"a": 1}).json() == {"result": 3})


def test_failure_diagnostics_name_the_notebook_line(lifecycle):
    _, url = lifecycle
    reply = _post(url, "/boom", {"x": 0})
    stage("diagnostics", reply.status_code == 500 and reply.headers.get("X-Error-Location", "").startswith("notebook_module.py:"),
          str(dict(reply.headers)))


def test_calls_leave_no_scratch_directories_behind(lifecycle):
    base, url = lifecycle
    pattern = os.path.join(str(base / "tmp"), "n2a-call-*")
    before = set(glob.glob(pattern))
    for _ in range(3):
        stage("resource-cleanup", _post(url, "/scratch", {"n": 100}).json() == {"result": 100})
    stage("resource-cleanup", set(glob.glob(pattern)) == before)


def test_sdk_and_contract_compatibility(lifecycle):
    base, url = lifecycle
    result = _cli(["check-sdk-compat", url, "--app-dir", "app", "--json"], base)
    statuses = {c["component"]: c["status"] for c in json.loads(result.stdout)["components"]}
    stage("sdk-conformance", result.returncode == 0 and statuses["python"] == "verified" and statuses["openapi_http"] == "verified", str(statuses))


def test_deployment_and_project_checks(lifecycle):
    base, _ = lifecycle
    stage("deployment-configuration", _cli(["preflight", "--app-dir", "app"], base).returncode == 0)
    validated = _cli(["validate-project", "--app-dir", "app"], base)
    stage("project-validation", validated.returncode == 0, validated.stdout + validated.stderr)


def test_project_regeneration_is_compatibility_checked(lifecycle):
    base, _ = lifecycle
    first = _cli(["compile-project", "nb.ipynb", "--output", "proj", "--no-resolve-versions"], base)
    stage("regeneration", first.returncode == 0, first.stdout + first.stderr)
    manifest = json.loads((base / "proj" / "project.json").read_text())
    manifest["schema_version"] = 99
    (base / "proj" / "project.json").write_text(json.dumps(manifest))
    again = _cli(["compile-project", "nb.ipynb", "--output", "proj", "--no-resolve-versions"], base)
    stage("regeneration", again.returncode == 2 and "newer" in again.stderr, again.stdout + again.stderr)
