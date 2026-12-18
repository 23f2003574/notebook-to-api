import importlib
import json
import os
import shutil
import sys

import nbformat
import pytest
from fastapi.testclient import TestClient

from backend.compiler import compile_notebook, deterministic_compilation

SOURCE = "def f(x: int) -> int:\n    return x\n"


def _compile(tmp_path, name, source=SOURCE, where="a"):
    folder = tmp_path / where
    folder.mkdir(exist_ok=True)
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell(source, id="cell-1")]
    nbformat.write(nb, str(folder / "analysis.ipynb"))
    out = folder / name
    with deterministic_compilation():
        compile_notebook(str(folder / "analysis.ipynb"), str(out))
    return out


def test_provenance_file_has_identity_without_paths_or_time(tmp_path):
    out = _compile(tmp_path, "provapp")
    text = (out / "provenance.json").read_text()
    data = json.loads(text)
    identity = data["artifact_identity"]
    assert len(identity["sha256"]) == 64 and len(identity["source_notebook_sha256"]) == 64
    assert data["source_notebook_name"] == "analysis.ipynb"
    assert str(tmp_path) not in text and "compiled_at" not in text
    assert identity == json.loads((out / ".compile_metadata.json").read_text())["artifact_identity"]


def test_same_inputs_give_identical_provenance_and_changed_source_changes_it(tmp_path):
    first = _compile(tmp_path, "provapp", where="a")
    second = _compile(tmp_path, "provapp", where="b")
    assert (first / "provenance.json").read_bytes() == (second / "provenance.json").read_bytes()
    third = _compile(tmp_path, "provapp", source=SOURCE + "\n# changed\n", where="c")
    assert (third / "provenance.json").read_bytes() != (first / "provenance.json").read_bytes()


def test_running_service_reports_its_provenance(tmp_path, monkeypatch):
    out = _compile(tmp_path, "provrun")
    monkeypatch.syspath_prepend(str(tmp_path / "a"))
    for name in [m for m in sys.modules if m.startswith("provrun")]:
        del sys.modules[name]
    info = TestClient(importlib.import_module("provrun.app").app).get("/info").json()
    assert info["provenance"] == json.loads((out / "provenance.json").read_text())


def test_missing_provenance_file_is_not_fatal(tmp_path, monkeypatch):
    out = _compile(tmp_path, "provgone")
    (out / "provenance.json").unlink()
    monkeypatch.syspath_prepend(str(tmp_path / "a"))
    for name in [m for m in sys.modules if m.startswith("provgone")]:
        del sys.modules[name]
    assert TestClient(importlib.import_module("provgone.app").app).get("/info").json()["provenance"] is None


def test_docker_image_leaves_out_the_metadata_file_with_the_local_path(tmp_path):
    out = _compile(tmp_path, "provdocker")
    ignored = (out / ".dockerignore").read_text().splitlines()
    assert ".compile_metadata.json" in ignored and "provenance.json" not in ignored
    assert str(tmp_path) in (out / ".compile_metadata.json").read_text()  # why it must stay out of the image
