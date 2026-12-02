"""Compilation is deterministic by default: the output directory and the clock never reach the generated artifacts."""
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import nbformat
import pytest
from fastapi.testclient import TestClient

from backend import compiler
from backend.dashboard import app
from backend.routes.upload import GENERATED_DIR, UPLOAD_DIR

ROOT = Path(__file__).resolve().parent.parent
BODY = "def add(a: int, b: int) -> int:\n    return a + b\n"
ENV = {k: v for k, v in os.environ.items() if k not in {"NOTEBOOK_API_DETERMINISTIC", "SOURCE_DATE_EPOCH"}}
ENV.update(NOTEBOOK_API_RESOLVE_VERSIONS="0", PYTHONPATH=str(ROOT))


def _notebook(tmp_path, body=BODY, name="nb.ipynb"):
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell(body))
    path = tmp_path / name
    path.write_text(nbformat.writes(nb))
    return path


def _cli(nb, out, *extra, env=None):
    done = subprocess.run([sys.executable, "-m", "backend.cli", "compile", str(nb), "--output", str(out), *extra],
                          capture_output=True, text=True, cwd=ROOT, env=env or ENV, timeout=240)
    assert done.returncode == 0, done.stderr + done.stdout
    return json.loads((Path(out) / ".compile_metadata.json").read_text())


def _files(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file() and p.name != ".compile_metadata.json" and "__pycache__" not in p.parts}


def test_two_directories_and_two_times_give_byte_identical_artifacts_with_no_flag(tmp_path):
    nb = _notebook(tmp_path)
    first = _cli(nb, tmp_path / "zz_first_dir")
    time.sleep(1.2)
    second = _cli(nb, tmp_path / "yy_second_dir")
    assert _files(tmp_path / "zz_first_dir") == _files(tmp_path / "yy_second_dir")
    assert first["generated_files_sha256"] == second["generated_files_sha256"]
    assert first["artifact_identity"]["sha256"] == second["artifact_identity"]["sha256"]
    assert first["deterministic"] is True and first["package_name"] == "notebook_app"


def test_no_temporary_directory_name_or_path_appears_in_any_generated_file(tmp_path):
    nb = _notebook(tmp_path)
    out = tmp_path / "zz_unique_output_dir_name"
    _cli(nb, out)
    for path in out.rglob("*"):
        if path.is_file() and path.name != ".compile_metadata.json" and "__pycache__" not in path.parts:
            text = path.read_bytes().decode("utf-8", "replace")
            assert "zz_unique_output_dir_name" not in text, path.name
            assert str(tmp_path) not in text, path.name
    assert "COPY . notebook_app/" in (out / "Dockerfile").read_text()


def test_volatile_facts_stay_in_the_metadata_and_out_of_the_identity(tmp_path):
    meta = _cli(_notebook(tmp_path), tmp_path / "o")
    assert meta["compiled_at"] and Path(meta["source_notebook"]).is_absolute()  # traceability is kept
    identity = meta["artifact_identity"]
    assert set(identity) == {"generated_files_sha256", "source_notebook_sha256", "dependency_lock_sha256", "generator_version", "sha256"}
    volatile = [meta["compiled_at"], meta["source_notebook"], str(tmp_path)]
    assert not any(v in json.dumps(identity) for v in volatile)


def test_a_changed_notebook_changes_the_identity(tmp_path):
    a = _cli(_notebook(tmp_path, name="a.ipynb"), tmp_path / "a")
    b = _cli(_notebook(tmp_path, BODY + "\ndef sub(a: int, b: int) -> int:\n    return a - b\n", "b.ipynb"), tmp_path / "b")
    assert a["artifact_identity"]["sha256"] != b["artifact_identity"]["sha256"]
    assert a["generated_files_sha256"] != b["generated_files_sha256"]


def test_a_changed_dependency_lock_changes_the_identity(tmp_path):
    out = tmp_path / "o"
    before = _cli(_notebook(tmp_path), out)["artifact_identity"]
    (out / "requirements.txt").write_text((out / "requirements.txt").read_text() + "tabulate==0.9.0\n")
    compiler.refresh_dependency_lock_metadata(str(out))
    after = json.loads((out / ".compile_metadata.json").read_text())["artifact_identity"]
    assert after["dependency_lock_sha256"] != before["dependency_lock_sha256"] and after["sha256"] != before["sha256"]


def test_a_new_generator_version_changes_the_identity(tmp_path, monkeypatch):
    out = tmp_path / "o"
    before = _cli(_notebook(tmp_path), out)["artifact_identity"]["sha256"]
    monkeypatch.setattr(compiler, "generator_version", lambda: "99.0.0")
    compiler.refresh_dependency_lock_metadata(str(out))
    assert json.loads((out / ".compile_metadata.json").read_text())["artifact_identity"]["sha256"] != before


def test_the_legacy_opt_out_keeps_naming_the_package_after_the_directory(tmp_path):
    nb = _notebook(tmp_path)
    legacy = _cli(nb, tmp_path / "legacy_pkg", "--no-deterministic")
    assert legacy["deterministic"] is False and "package_name" not in legacy
    assert "legacy_pkg" in (tmp_path / "legacy_pkg" / "Dockerfile").read_text()
    env_off = _cli(nb, tmp_path / "env_pkg", env={**ENV, "NOTEBOOK_API_DETERMINISTIC": "0"})
    assert env_off["deterministic"] is False
    assert _files(tmp_path / "legacy_pkg") != _files(tmp_path / "env_pkg")  # the directory name is in the files


def test_an_explicit_package_name_is_used_and_recorded(tmp_path):
    meta = _cli(_notebook(tmp_path), tmp_path / "o", "--package-name", "my_service")
    assert meta["package_name"] == "my_service" and "my_service" in (tmp_path / "o" / "Dockerfile").read_text()


def test_source_date_epoch_fixes_the_compile_time(tmp_path):
    meta = _cli(_notebook(tmp_path), tmp_path / "o", env={**ENV, "SOURCE_DATE_EPOCH": "1700000000"})
    assert meta["compiled_at"].startswith("2023-11-14T22:13:20")


def test_the_dashboard_compiles_deterministically_unless_told_otherwise(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_RESOLVE_VERSIONS", "0")
    client = TestClient(app)
    name = "deterministic_default_probe.ipynb"
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell(BODY))
    path = os.path.join(UPLOAD_DIR, name)
    nbformat.write(nb, path)
    try:
        assert client.post("/api/compile", json={"notebook_path": name}).status_code == 200
        meta = json.loads(Path(GENERATED_DIR, ".compile_metadata.json").read_text())
        assert meta["deterministic"] is True and meta["package_name"] == "notebook_app"
        assert client.post("/api/compile", json={"notebook_path": name, "deterministic": False}).status_code == 200
        assert json.loads(Path(GENERATED_DIR, ".compile_metadata.json").read_text())["deterministic"] is False
        assert client.post("/api/compile", json={"notebook_path": name, "deterministic": "yes"}).status_code == 400
    finally:
        os.path.exists(path) and os.remove(path)


def test_the_library_default_follows_the_same_contract():
    assert compiler.deterministic_enabled(None, {}) is True
    assert compiler.deterministic_enabled(None, {"NOTEBOOK_API_DETERMINISTIC": "off"}) is False
    assert compiler.deterministic_enabled(False, {}) is False
