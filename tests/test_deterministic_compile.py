"""--deterministic: the same notebook compiles to byte-identical files whatever the directory is called or when."""
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

import nbformat
import pytest

from backend.compiler import compile_notebook, deterministic_compilation, package_name_for_output_dir

ROOT = Path(__file__).resolve().parent.parent


def _notebook(tmp_path, body="def add(a: int, b: int) -> int:\n    return a + b\n"):
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell(body))
    path = tmp_path / "nb.ipynb"
    path.write_text(nbformat.writes(nb))
    return path


def _files(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file() and p.name != ".compile_metadata.json" and "__pycache__" not in p.parts}


def _compile(nb, out, **kwargs):
    with deterministic_compilation(**kwargs):
        compile_notebook(str(nb), str(out))
    return json.loads((out / ".compile_metadata.json").read_text())


def test_two_directories_and_two_times_give_identical_files_and_hash(tmp_path):
    nb = _notebook(tmp_path)
    first = _compile(nb, tmp_path / "zeta_build")
    time.sleep(1.1)
    second = _compile(nb, tmp_path / "omega")
    assert _files(tmp_path / "zeta_build") == _files(tmp_path / "omega")
    assert first["generated_files_sha256"] == second["generated_files_sha256"]
    assert first["compiled_at"] != second["compiled_at"]  # volatile facts live only in the metadata
    assert first["deterministic"] is True and first["package_name"] == "notebook_app"


def test_no_output_directory_name_or_path_leaks_into_a_generated_file(tmp_path):
    nb = _notebook(tmp_path)
    _compile(nb, tmp_path / "very_distinctive_dirname")
    for path in (tmp_path / "very_distinctive_dirname").rglob("*"):
        if path.is_file() and path.name != ".compile_metadata.json":
            text = path.read_text(errors="ignore")
            assert "very_distinctive_dirname" not in text and str(tmp_path) not in text, path.name


def test_a_changed_notebook_changes_the_hash(tmp_path):
    first = _compile(_notebook(tmp_path), tmp_path / "a")
    second = _compile(_notebook(tmp_path, "def add(a: int, b: int) -> int:\n    return a - b\n"), tmp_path / "b")
    assert first["generated_files_sha256"] != second["generated_files_sha256"]


def test_without_the_mode_the_directory_name_is_still_the_package(tmp_path):
    out = tmp_path / "plain_dir"
    compile_notebook(str(_notebook(tmp_path)), str(out))
    assert "plain_dir" in (out / "app.py").read_text() and json.loads(
        (out / ".compile_metadata.json").read_text())["deterministic"] is False


def test_a_custom_package_name_is_recorded_and_used_by_later_commands(tmp_path):
    out = tmp_path / "wherever"
    _compile(_notebook(tmp_path), out, package_name="my_service")
    assert package_name_for_output_dir(str(out)) == "my_service"
    assert "my_service" in (out / "Dockerfile").read_text()


@pytest.fixture
def clean_modules():
    before = set(sys.modules)
    yield
    for name in set(sys.modules) - before:
        del sys.modules[name]


def test_the_compiled_app_still_exports_its_schema_from_a_differently_named_directory(tmp_path, clean_modules):
    from backend.exporters.openapi_exporter import export_openapi_schema

    out = tmp_path / "not_called_app"
    _compile(_notebook(tmp_path), out)
    target = tmp_path / "schema.json"
    export_openapi_schema(str(target), package_name_for_output_dir(str(out)), app_dir=str(out))
    assert "/add" in json.loads(target.read_text())["paths"]


def test_source_date_epoch_sets_the_compile_time_in_deterministic_mode_only(tmp_path, monkeypatch):
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1700000000")
    assert _compile(_notebook(tmp_path), tmp_path / "x")["compiled_at"].startswith("2023-11-14T22:13:20")
    plain = tmp_path / "plain"
    compile_notebook(str(_notebook(tmp_path)), str(plain))
    assert not json.loads((plain / ".compile_metadata.json").read_text())["compiled_at"].startswith("2023-11-14")


def test_the_cli_flags_compile_deterministically(tmp_path):
    nb = _notebook(tmp_path)
    hashes = []
    for name in ("one", "two"):
        done = subprocess.run([sys.executable, "-m", "backend.cli", "compile", str(nb), "--output", str(tmp_path / name),
                               "--deterministic", "--no-resolve-versions"], cwd=ROOT, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        hashes.append(json.loads((tmp_path / name / ".compile_metadata.json").read_text())["generated_files_sha256"])
    assert hashes[0] == hashes[1]
    done = subprocess.run([sys.executable, "-m", "backend.cli", "compile", str(nb), "--output", str(tmp_path / "three"),
                           "--package-name", "svc", "--no-resolve-versions"], cwd=ROOT, capture_output=True, text=True)
    assert done.returncode == 0 and json.loads((tmp_path / "three" / ".compile_metadata.json").read_text())["package_name"] == "svc"
