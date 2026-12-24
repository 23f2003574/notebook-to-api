"""A compiled app's identity covers its `%run` notebooks and other runtime files, and validate-project sees edits to them."""
import json

import nbformat

from backend.compiler import compile_notebook_to_api, runtime_files_sha256
from backend.project_validation import validate_project


def write(folder, name, *cells):
    path = folder / name
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell(cell) for cell in cells]
    nbformat.write(nb, path)
    return path


def _compile(tmp_path, shared="FACTOR = 3"):
    write(tmp_path, "shared.ipynb", shared)
    main = write(tmp_path, "main.ipynb", "%run shared.ipynb", "def scale(x: int) -> int:\n    return x * FACTOR")
    app = tmp_path / "app"
    compile_notebook_to_api(str(main), str(app / "app.py"))
    return app


def _metadata(app):
    return json.loads((app / ".compile_metadata.json").read_text())


def _check(app, name):
    return next(c for c in validate_project(str(app), import_app=False) if c["check"] == name)


def test_the_identity_records_the_shipped_run_notebook(tmp_path):
    app = _compile(tmp_path)
    shipped = list((app / "runtime" / "_notebooks").rglob("*.py"))
    assert shipped
    metadata = _metadata(app)
    assert metadata["runtime_files_sha256"] == runtime_files_sha256(str(app)) is not None
    assert metadata["artifact_identity"]["runtime_files_sha256"] == metadata["runtime_files_sha256"]
    assert _check(app, "runtime-files")["status"] == "pass"


def test_a_changed_sibling_notebook_changes_the_artifact_identity(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first = _metadata(_compile(tmp_path / "a"))
    second = _metadata(_compile(tmp_path / "b", shared="FACTOR = 4"))
    assert first["runtime_files_sha256"] != second["runtime_files_sha256"]
    assert first["artifact_identity"]["sha256"] != second["artifact_identity"]["sha256"]


def test_validate_project_fails_when_a_shipped_run_notebook_is_edited(tmp_path):
    app = _compile(tmp_path)
    shipped = next((app / "runtime" / "_notebooks").rglob("*.py"))
    shipped.write_text(shipped.read_text().replace("FACTOR = 3", "FACTOR = 300"))
    check = _check(app, "runtime-files")
    assert check["status"] == "fail" and "_notebooks" in check["message"]


def test_bytecode_does_not_count_and_an_old_record_is_only_a_warning(tmp_path):
    app = _compile(tmp_path)
    cache = app / "runtime" / "_notebooks" / "__pycache__"
    cache.mkdir(exist_ok=True)
    (cache / "x.cpython-311.pyc").write_bytes(b"0")
    assert _check(app, "runtime-files")["status"] == "pass"
    metadata = _metadata(app)
    del metadata["runtime_files_sha256"]
    (app / ".compile_metadata.json").write_text(json.dumps(metadata))
    assert _check(app, "runtime-files")["status"] == "warn"


def test_an_app_without_runtime_extras_has_no_runtime_identity(tmp_path):
    main = write(tmp_path, "solo.ipynb", "def f(x: int) -> int:\n    return x")
    compile_notebook_to_api(str(main), str(tmp_path / "solo" / "app.py"))
    metadata = _metadata(tmp_path / "solo")
    assert metadata["runtime_files_sha256"] is None and "runtime_files_sha256" not in metadata["artifact_identity"]
