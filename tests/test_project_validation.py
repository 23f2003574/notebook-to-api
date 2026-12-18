import json
import os
import shutil
import subprocess
import sys

import nbformat
import pytest

from backend.compiler import compile_notebook
from backend.exporters.openapi_exporter import export_openapi_schema
from backend.exporters.sdk_generator import generate_python_sdk
from backend.project_validation import validate_project

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    base = tmp_path_factory.mktemp("vp")
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell("def f(x: int) -> int:\n    return x\n", id="c1")]
    nbformat.write(nb, str(base / "nb.ipynb"))
    out = base / "vpapp"
    compile_notebook(str(base / "nb.ipynb"), str(out))
    export_openapi_schema(str(out / "openapi.json"), "vpapp", format="json", app_dir=str(out))
    (out / "sdk").mkdir()
    generate_python_sdk(str(out / "openapi.json"), str(out / "sdk" / "python_client.py"))
    return out


@pytest.fixture
def copy(project, tmp_path):
    target = tmp_path / "vpapp"
    shutil.copytree(project, target)
    return target


def _status(app_dir, **kw):
    return {c["check"]: c["status"] for c in validate_project(str(app_dir), **kw)}


def test_consistent_project_has_no_failures_and_states_what_it_did_not_run(project):
    checks = validate_project(str(project))
    by = {c["check"]: c for c in checks}
    assert not [c for c in checks if c["status"] == "fail"]
    assert by["provenance"]["status"] == "pass" and by["api-contract"]["status"] == "pass"
    assert by["sdk:python_client.py"]["status"] == "pass" and by["dependency-lock"]["status"] in ("pass", "warn")
    assert by["tool:docker"]["status"] == "skipped" and "NOT verified" in by["tool:docker"]["message"]
    assert by["tool:kubectl"]["status"] == "skipped"


def test_missing_app_fails_alone(tmp_path):
    checks = validate_project(str(tmp_path))
    assert [c["check"] for c in checks] == ["compiled-app"] and checks[0]["status"] == "fail"


def test_edited_requirements_after_compile_fails_the_lock_check(copy):
    with open(copy / "requirements.txt", "a") as handle:
        handle.write("\nextra-package==1.0\n")
    status = _status(copy)
    assert status["dependency-lock"] == "fail" and status["generated-files"] == "warn"


def test_provenance_from_another_compile_fails(copy):
    data = json.loads((copy / "provenance.json").read_text())
    data["artifact_identity"]["sha256"] = "0" * 64
    (copy / "provenance.json").write_text(json.dumps(data))
    assert _status(copy)["provenance"] == "fail"


def test_openapi_file_drifting_from_the_served_schema_fails(copy):
    doc = json.loads((copy / "openapi.json").read_text())
    schema = doc["paths"]["/f"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    schema = doc["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]]
    schema["properties"].pop("x")
    schema["required"] = []
    (copy / "openapi.json").write_text(json.dumps(doc))
    status = _status(copy)
    assert status["api-contract"] == "fail"
    assert status["sdk:python_client.py"] == "fail"  # the client still has the property


def test_no_import_skips_only_the_runtime_comparison(copy):
    assert _status(copy, import_app=False)["api-contract"] == "skipped"


def test_deployment_bundle_error_is_independent_of_the_other_checks(copy):
    (copy / "Dockerfile").unlink()
    status = _status(copy)
    assert status["deployment-bundle"] == "fail" and status["provenance"] == "pass"


def test_cli_json_output_and_exit_codes(project, copy):
    run = lambda *a: subprocess.run([sys.executable, "-m", "backend.cli", "validate-project", *a], capture_output=True, text=True,
                                    env=dict(os.environ, PYTHONPATH=ROOT), timeout=120)
    ok = run("--app-dir", str(project), "--json")
    assert ok.returncode == 0 and json.loads(ok.stdout)["status"] == "passed"
    (copy / "Dockerfile").unlink()
    bad = run("--app-dir", str(copy))
    assert bad.returncode == 1 and "FAIL" in bad.stdout and "NOT ready" in bad.stdout
