"""A generated application is isolated and network-blocked by default; networking is an explicit, recorded opt-out."""
import json
import os
import subprocess
import sys

import nbformat
import pytest

from backend import compiler
from backend.generator import security_profile
from backend.generator.api_generator import GENERATED_APP_ENV_VARS
from backend.generator.docker_generator import dockerfile_content, docker_compose_content, env_example_content
from backend.generator.kubernetes_generator import kubernetes_manifest_content

LIMITS = {"NOTEBOOK_API_ISOLATE_MAX_FILE_MB": "512", "NOTEBOOK_API_ISOLATE_MAX_OPEN_FILES": "256",
          "NOTEBOOK_API_ISOLATE_MAX_CHILD_PROCESSES": "256",
          "NOTEBOOK_API_ISOLATE_RESTRICT_READS": "1",
          "NOTEBOOK_API_ISOLATE_REQUIRE_UNPRIVILEGED_CHILD": "1",
          "NOTEBOOK_API_ISOLATE_REQUIRE_RESTRICTED_READS": "1",
          "NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS": "1"}  # baked into the image
SECURE = {"NOTEBOOK_API_ISOLATE_EXECUTION": "1", "NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK": "1",
          "NOTEBOOK_API_ISOLATE_ALLOW_NETWORK": "0", **LIMITS}
OPT_OUT = {"NOTEBOOK_API_ISOLATE_EXECUTION": "1", "NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK": "0",
           "NOTEBOOK_API_ISOLATE_ALLOW_NETWORK": "1", **LIMITS}


@pytest.fixture(autouse=True)
def no_ambient_declaration(monkeypatch):
    monkeypatch.delenv("NOTEBOOK_API_COMPILE_ALLOW_NETWORK", raising=False)


def _notebook(path, code="def add(a: int, b: int) -> int:\n    return a + b\n"):
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell(code))
    nbformat.write(nb, path)
    return str(path)


def test_the_default_profile_isolates_and_requires_the_network_block():
    assert security_profile.defaults() == SECURE
    profile = security_profile.profile()
    assert {k: profile[k] for k in ("isolated_execution", "network", "network_declared", "require_network_block")} == {
        "isolated_execution": True, "network": "denied", "network_declared": False, "require_network_block": True}
    assert profile["resource_limits"] == {"memory_mb": 0, "memory_headroom_mb": 1024, "cpu_seconds": 120, "max_concurrent_calls": 8,
                                          "max_open_files": 256, "max_file_mb": 512, "max_child_processes": 256}


def test_dockerfile_compose_kubernetes_and_env_example_carry_the_secure_settings():
    assert all(f"ENV {k}={v}" in dockerfile_content("app") for k, v in SECURE.items())
    compose = docker_compose_content("app", GENERATED_APP_ENV_VARS)
    kube = kubernetes_manifest_content("app", GENERATED_APP_ENV_VARS)
    example = env_example_content(GENERATED_APP_ENV_VARS)
    for name, value in SECURE.items():
        assert f"{name}=${{{name}:-{value}}}" in compose
        assert f'name: {name}\n              value: "{value}"' in kube
        assert name in example


def test_the_declared_opt_out_changes_every_generated_file():
    with security_profile.declaring_network_access(True):
        assert security_profile.profile()["network"] == "allowed"
        assert all(f"ENV {k}={v}" in dockerfile_content("app") for k, v in OPT_OUT.items())
        compose = docker_compose_content("app", GENERATED_APP_ENV_VARS)
        assert "NOTEBOOK_API_ISOLATE_ALLOW_NETWORK=${NOTEBOOK_API_ISOLATE_ALLOW_NETWORK:-1}" in compose
        assert "NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK=${NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK:-0}" in compose
    assert security_profile.defaults() == SECURE  # the declaration does not leak out of the block


def test_networking_is_never_inferred_from_the_notebooks_imports(tmp_path):
    out = tmp_path / "out"
    compiler.compile_notebook(_notebook(tmp_path / "n.ipynb", "import requests\ndef f(u: str) -> int:\n    return 1\n"), str(out))
    metadata = json.loads((out / compiler.COMPILE_METADATA_FILENAME).read_text())
    assert metadata["security_profile"]["network"] == "denied"
    assert "ENV NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK=1" in (out / "Dockerfile").read_text()


def test_a_compile_records_and_generates_the_profile(tmp_path):
    secure, opted = tmp_path / "secure", tmp_path / "opted"
    nb = _notebook(tmp_path / "n.ipynb")
    compiler.compile_notebook(nb, str(secure))
    with security_profile.declaring_network_access(True):
        compiler.compile_notebook(nb, str(opted))
    meta = lambda d: json.loads((d / compiler.COMPILE_METADATA_FILENAME).read_text())["security_profile"]  # noqa: E731
    assert meta(secure)["require_network_block"] is True and meta(opted)["network_declared"] is True
    app = next((secure / n for n in os.listdir(secure) if n.endswith(".py") and "isolat" not in n and "ISOLATE_EXECUTION" in (secure / n).read_text()), None)
    assert app is not None
    text = app.read_text()
    assert '_NETWORK_DEFAULTS["NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK"] = os.getenv("NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK", "1")' in text
    assert '"NOTEBOOK_API_ISOLATE_EXECUTION", "1"' in text
    assert "docker-compose.yml" in os.listdir(secure) and "ALLOW_NETWORK:-0" in (secure / "docker-compose.yml").read_text()
    assert "ALLOW_NETWORK:-1" in (opted / "docker-compose.yml").read_text()


def test_the_cli_flag_declares_the_requirement(tmp_path):
    out = tmp_path / "cli"
    env = {**os.environ, "NOTEBOOK_API_RESOLVE_VERSIONS": "0"}
    done = subprocess.run([sys.executable, "-m", "backend.cli", "compile", _notebook(tmp_path / "n.ipynb"), "--output", str(out),
                           "--allow-network"], capture_output=True, text=True, env=env)
    assert done.returncode == 0, done.stderr
    assert json.loads((out / compiler.COMPILE_METADATA_FILENAME).read_text())["security_profile"]["network"] == "allowed"


def test_the_environment_variable_declares_the_requirement(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_COMPILE_ALLOW_NETWORK", "1")
    assert security_profile.defaults() == OPT_OUT


def test_apply_never_mutates_the_shared_list():
    before = json.dumps(GENERATED_APP_ENV_VARS, sort_keys=True)
    with security_profile.declaring_network_access(True):
        security_profile.apply(GENERATED_APP_ENV_VARS)
    assert json.dumps(GENERATED_APP_ENV_VARS, sort_keys=True) == before
