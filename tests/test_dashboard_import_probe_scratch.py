"""POST /api/compile probes the notebook's import with only its scratch directory writable, as `compile` does."""
import json
import os
import threading

from fastapi.testclient import TestClient

from backend.dashboard import app
from backend.validation_stages import scratch_only_probe

client = TestClient(app, raise_server_exceptions=False)
FN = "def f(x: int) -> int:\n    return x\n"


def _compile(name, source):
    nb = {"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source}]}
    client.post("/api/upload?overwrite=true", files={"file": (name, json.dumps(nb), "application/json")})
    return client.post("/api/compile", json={"notebook_path": name})


def test_a_top_level_write_beside_the_working_directory_is_rejected_with_its_cell_and_line(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_EXECUTION", "1")
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", "0")
    from backend.compiler import compile_notebook
    from backend.routes.upload import _run_compile_smoke_test
    from tests.live_service import write_notebook

    outdir = str(tmp_path / "outdir")  # absolute: a relative write lands in the notebook's private scratch folder, which is allowed
    notebook = write_notebook(tmp_path / "nb.ipynb", f"import os\nos.makedirs({outdir!r}, exist_ok=True)\n", FN)
    compile_notebook(str(notebook), str(tmp_path / "probe_app"))
    monkeypatch.chdir(tmp_path)  # a dashboard started from a folder under /tmp, as a CLI compile there
    verdict = _run_compile_smoke_test("probe_app", str(tmp_path), str(tmp_path / "probe_app"))
    assert verdict["passed"] is False and "PermissionError" in verdict["detail"], verdict
    assert "line 2" in verdict["detail"] and not (tmp_path / "outdir").exists()
    assert "NOTEBOOK_API_ISOLATE_SCRATCH_ONLY" not in os.environ


def test_tempfile_still_works(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_EXECUTION", "1")
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", "0")
    source = "import os, tempfile\nW = tempfile.mkdtemp()\nopen(os.path.join(W, 'x'), 'w').write('1')\n" + FN
    assert _compile("uses_tempfile.ipynb", source).status_code == 200


def test_overlapping_probes_keep_the_setting_until_the_last_ends_and_restore_it(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_SCRATCH_ONLY", "0")
    inside, release = threading.Event(), threading.Event()

    def other_probe():
        with scratch_only_probe():
            inside.set()
            release.wait(10)

    worker = threading.Thread(target=other_probe)
    with scratch_only_probe():
        worker.start()
        inside.wait(10)
    assert os.environ["NOTEBOOK_API_ISOLATE_SCRATCH_ONLY"] == "1"  # the other probe is still running
    release.set()
    worker.join(10)
    assert os.environ["NOTEBOOK_API_ISOLATE_SCRATCH_ONLY"] == "0"


def test_no_usable_temp_folder_still_confines_the_probe(monkeypatch):
    # The dashboard image runs read-only, and its probe child may find no temp folder it can write to at all.
    import tempfile

    from backend.runtime import isolated_execution as ie

    def no_temp():
        raise FileNotFoundError(2, "No usable temporary directory found")

    monkeypatch.setattr(tempfile, "gettempdir", no_temp)
    _, writable = ie.readable_roots({**__import__("os").environ, "NOTEBOOK_API_ISOLATE_SCRATCH_ONLY": "1"})
    assert "/tmp" not in writable and "/var/tmp" not in writable
