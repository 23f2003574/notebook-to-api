"""A recompile that overwrites hand-edited generated files keeps a copy of exactly the edited ones."""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FN = "def f(x: int) -> int:\n    return x\n"


def _compile(tmp_path, source=FN):
    nb = tmp_path / "nb.ipynb"
    nb.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source}]}))
    return subprocess.run([sys.executable, "-m", "backend.cli", "compile", str(nb), "--output", "app", "--no-resolve-versions"],
                          cwd=tmp_path, env=dict(os.environ, PYTHONPATH=str(ROOT)), capture_output=True, text=True, timeout=180)


def test_an_edited_file_is_backed_up_before_it_is_overwritten(tmp_path):
    assert _compile(tmp_path).returncode == 0
    metadata = json.loads((tmp_path / "app" / ".compile_metadata.json").read_text())
    assert "Dockerfile" in metadata["generated_file_hashes"] and "app.py" in metadata["generated_file_hashes"]
    dockerfile = tmp_path / "app" / "Dockerfile"
    dockerfile.write_text(dockerfile.read_text() + "\n# my hand edit\n")
    result = _compile(tmp_path)
    assert result.returncode == 0 and "Copies of Dockerfile are in" in result.stderr
    copies = list((tmp_path / "app" / ".compile-backups").glob("*/Dockerfile"))
    assert len(copies) == 1 and "# my hand edit" in copies[0].read_text()
    assert "# my hand edit" not in dockerfile.read_text()
    assert not list((tmp_path / "app" / ".compile-backups").glob("*/app.py"))  # untouched files are not copied


def test_an_unedited_recompile_creates_no_backup_and_no_warning(tmp_path):
    assert _compile(tmp_path).returncode == 0
    result = _compile(tmp_path)
    assert "modified since the last compile" not in result.stderr
    assert not (tmp_path / "app" / ".compile-backups").exists()


def test_backups_are_not_shipped_in_the_image_context(tmp_path):
    assert _compile(tmp_path).returncode == 0
    assert ".compile-backups/" in (tmp_path / "app" / ".dockerignore").read_text()
