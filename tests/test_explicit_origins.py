"""The secure profile requires explicit CORS origins: a generated app refuses to start with every origin allowed, the
Kubernetes manifest never ships "*", and /config reports the requirement."""
import subprocess
import sys

import pytest

from backend.generator.api_generator import generate_fastapi_code
from backend.generator.kubernetes_generator import generate_kubernetes_manifest
from backend.generator import security_profile

FUNCTIONS = [{"name": "add", "args": [], "return_type": "int"}]


def _import(tmp_path, **env):
    import os

    import nbformat

    from backend.compiler import compile_notebook

    out = tmp_path / "gen"
    if not out.exists():
        nb = nbformat.v4.new_notebook()
        nb.cells = [nbformat.v4.new_code_cell("def add() -> int:\n    return 1\n")]
        nbformat.write(nb, str(tmp_path / "nb.ipynb"))
        compile_notebook(str(tmp_path / "nb.ipynb"), str(out))
    clean = {k: v for k, v in os.environ.items() if not k.startswith("NOTEBOOK_API_")}
    clean.update({"NOTEBOOK_API_ISOLATE_EXECUTION": "0", "PYTHONPATH": os.pathsep.join([str(tmp_path), *sys.path])})
    return subprocess.run([sys.executable, "-c", "import gen.app"], cwd=tmp_path, env={**clean, **env}, capture_output=True, text=True)


def test_the_secure_profile_compiles_the_requirement_in():
    assert security_profile.defaults()["NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS"] == "1"
    code = generate_fastapi_code(FUNCTIONS)
    assert 'REQUIRE_EXPLICIT_ORIGINS = _env_flag("NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS", "false")' in code
    assert "'require_explicit_origins': REQUIRE_EXPLICIT_ORIGINS," in code


@pytest.mark.parametrize("origins", [None, "", " , ", "*", "https://a.example,*"])
def test_an_open_or_unset_origin_list_stops_the_app(tmp_path, origins):
    result = _import(tmp_path, NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS="1", **({} if origins is None else {"NOTEBOOK_API_ALLOWED_ORIGINS": origins}))
    assert result.returncode != 0 and "NOTEBOOK_API_ALLOWED_ORIGINS must list" in result.stderr


def test_explicit_origins_start_and_the_opt_out_allows_every_origin(tmp_path):
    assert _import(tmp_path, NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS="1", NOTEBOOK_API_ALLOWED_ORIGINS="https://app.example.com").returncode == 0
    assert _import(tmp_path, NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS="0").returncode == 0
    assert _import(tmp_path).returncode == 0  # a direct run keeps the app's own default


def test_the_kubernetes_manifest_never_ships_a_wildcard(tmp_path, monkeypatch):
    def origin_line(path):
        text = path.read_text().splitlines()
        i = next(n for n, line in enumerate(text) if "name: NOTEBOOK_API_ALLOWED_ORIGINS" in line)
        return text[i + 1].strip()

    from backend.generator.api_generator import GENERATED_APP_ENV_VARS

    monkeypatch.delenv("NOTEBOOK_API_ALLOWED_ORIGINS", raising=False)
    out = tmp_path / "k.yaml"
    generate_kubernetes_manifest(str(out), "app", GENERATED_APP_ENV_VARS)
    assert origin_line(out) == 'value: ""'
    assert "*" not in out.read_text().split("NOTEBOOK_API_ALLOWED_ORIGINS")[1].split("- name")[0]
    monkeypatch.setenv("NOTEBOOK_API_ALLOWED_ORIGINS", "*")
    generate_kubernetes_manifest(str(out), "app", GENERATED_APP_ENV_VARS)
    assert origin_line(out) == 'value: ""'
    monkeypatch.setenv("NOTEBOOK_API_ALLOWED_ORIGINS", "https://app.example.com")
    generate_kubernetes_manifest(str(out), "app", GENERATED_APP_ENV_VARS)
    assert "https://app.example.com" in origin_line(out)
    assert 'REQUIRE_EXPLICIT_ORIGINS' in out.read_text()


def test_the_deployment_artifacts_switch_the_requirement_on(tmp_path, monkeypatch):
    import nbformat

    from backend.compiler import compile_notebook

    monkeypatch.delenv("NOTEBOOK_API_ALLOWED_ORIGINS", raising=False)
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell("def add() -> int:\n    return 1\n")]
    nbformat.write(nb, str(tmp_path / "nb.ipynb"))
    compile_notebook(str(tmp_path / "nb.ipynb"), str(tmp_path / "out"))
    for name in ("Dockerfile", "docker-compose.yml", "kubernetes.yaml", ".env.example"):
        assert "NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS" in (tmp_path / "out" / name).read_text(), name
