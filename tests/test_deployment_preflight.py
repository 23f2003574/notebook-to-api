import json
import os
import re
import shutil
import subprocess
import sys

import nbformat
import pytest

from backend.compiler import compile_notebook
from backend.deployment_preflight import preflight

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope="module")
def bundle(tmp_path_factory):
    base = tmp_path_factory.mktemp("pf")
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell("def f(x: int) -> int:\n    return x\n")]
    nbformat.write(nb, str(base / "nb.ipynb"))
    compile_notebook(str(base / "nb.ipynb"), str(base / "app"))
    return base / "app"


@pytest.fixture
def copy(bundle, tmp_path):
    target = tmp_path / "copy"
    shutil.copytree(bundle, target)
    return target


def _codes(app_dir, severity=None):
    return {f["code"] for f in preflight(str(app_dir)) if severity in (None, f["severity"])}


def _edit(path, old, new):
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))


def test_freshly_compiled_bundle_has_no_errors(bundle):
    assert _codes(bundle, "error") == set()
    assert "secret-not-defined" in _codes(bundle)  # a real, actionable warning


def test_missing_files_are_reported(copy):
    (copy / "Dockerfile").unlink()
    (copy / "runtime" / "notebook_module.py").unlink()
    found = {(f["file"], f["code"]) for f in preflight(str(copy))}
    assert ("Dockerfile", "missing-file") in found
    assert (os.path.join("runtime", "notebook_module.py"), "missing-file") in found


def test_port_mismatch_between_image_compose_and_kubernetes(copy):
    _edit(copy / "Dockerfile", "EXPOSE 8000", "EXPOSE 9000")
    _edit(copy / "kubernetes.yaml", "containerPort: 8000", "containerPort: 7000")
    messages = " ".join(f["message"] for f in preflight(str(copy)) if f["code"] == "port-mismatch")
    assert "EXPOSE 9000" in messages and "containerPort 7000" in messages


def test_probe_pointing_at_an_unserved_route(copy):
    _edit(copy / "kubernetes.yaml", "path: /ready", "path: /readyz")
    found = [f for f in preflight(str(copy)) if f["code"] == "probe-route-missing"]
    assert found and "/readyz" in found[0]["message"]


def test_hash_locked_install_with_unlocked_requirements(copy):
    with open(copy / "Dockerfile", "a") as handle:  # a build with network access emits this flag itself
        handle.write("\nRUN pip install --require-hashes -r requirements.txt\n")
    (copy / "requirements.txt").write_text("fastapi==0.1.0\n")
    assert "unlocked-requirements" in _codes(copy, "error")


def test_invalid_yaml_and_undefined_secret(copy):
    (copy / "docker-compose.yml").write_text("services: [unclosed\n")
    assert "invalid-yaml" in _codes(copy, "error")
    assert any("kubectl create secret" in f["message"] for f in preflight(str(copy)) if f["code"] == "secret-not-defined")


def test_cli_exit_codes_and_json(bundle, copy):
    run = lambda *a: subprocess.run([sys.executable, "-m", "backend.cli", "preflight", *a], capture_output=True, text=True,
                                    env=dict(os.environ, PYTHONPATH=ROOT), timeout=60)
    ok = run("--app-dir", str(bundle), "--json")
    assert ok.returncode == 0 and json.loads(ok.stdout)["status"] == "passed"
    _edit(copy / "Dockerfile", "EXPOSE 8000", "EXPOSE 9000")
    bad = run("--app-dir", str(copy))
    assert bad.returncode == 1 and "Preflight FAILED" in bad.stdout and "did not build an image" in bad.stdout
    assert run("--app-dir", str(copy / "nope")).returncode == 1
