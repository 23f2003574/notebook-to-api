import os
import subprocess
import sys

import nbformat
import pytest

from backend.cli import _describe_cli_error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run(cwd, *args):
    return subprocess.run([sys.executable, "-m", "backend.cli", *args], cwd=cwd, capture_output=True, text=True,
                          env=dict(os.environ, PYTHONPATH=ROOT), timeout=120)


def test_missing_app_dir_says_what_to_run(tmp_path):
    r = _run(tmp_path, "export-sdk", "--app-dir", "missing")
    assert r.returncode == 1
    assert "No such file or directory: 'missing/openapi.json'" in r.stderr  # original text kept
    assert "Hint:" in r.stderr and "compile <notebook.ipynb> --output missing" in r.stderr and "--app-dir" in r.stderr


def test_missing_notebook_names_path_and_cwd(tmp_path):
    r = _run(tmp_path, "inspect", "nope.ipynb")
    assert r.returncode == 1 and "nope.ipynb" in r.stderr and str(tmp_path) in r.stderr


def test_invalid_sdk_output_location_explains_the_file_in_the_way(tmp_path):
    (tmp_path / "openapi.json").write_text('{"openapi": "3.1.0", "info": {"title": "t", "version": "1"}, "paths": {}}')
    (tmp_path / "afile").write_text("x")
    r = _run(tmp_path, "export-sdk", "--openapi", "openapi.json", "--output", "afile/out.py")
    assert r.returncode == 1 and "Hint:" in r.stderr and "afile" in r.stderr and "file where a directory is needed" in r.stderr


def test_describe_error_variants(tmp_path):
    assert "Permission denied" in _describe_cli_error(PermissionError(13, "Permission denied", "/root/x"))
    assert "directory where a file is needed" in _describe_cli_error(IsADirectoryError(21, "Is a directory", "/tmp"))
    assert "does not exist" in _describe_cli_error(FileNotFoundError(2, "No such file or directory", "/nonexistent_zz/a/b"))
    assert _describe_cli_error(ValueError("bad")) == "bad"  # non-filesystem errors unchanged
    assert _describe_cli_error(OSError("no path")) == "no path"


def test_successful_command_is_unchanged(tmp_path):
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell("def f(x: int) -> int:\n    return x\n")]
    nbformat.write(nb, str(tmp_path / "n.ipynb"))
    r = _run(tmp_path, "validate", "n.ipynb")
    assert r.returncode in (0, 1, 2) and "Hint:" not in r.stderr
