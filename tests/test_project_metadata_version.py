"""Generated projects record a metadata format version; recompiling a newer project is refused, older ones upgrade."""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _compile(nb, out, cwd):
    return subprocess.run([sys.executable, "-m", "backend.cli", "compile", str(nb), "--output", str(out), "--no-resolve-versions"],
                          cwd=str(cwd), env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin", "HOME": str(cwd)},
                          capture_output=True, text=True, timeout=180)


def _nb(path):
    path.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": "def f(x: int) -> int:\n    return x\n"}]}))
    return path


def test_metadata_records_versions_and_newer_projects_are_refused(tmp_path):
    nb = _nb(tmp_path / "nb.ipynb")
    assert _compile(nb, tmp_path / "app", tmp_path).returncode == 0
    meta_path = tmp_path / "app" / ".compile_metadata.json"
    meta = json.loads(meta_path.read_text())
    assert meta["metadata_schema_version"] == 1 and meta["generator_version"]

    meta["metadata_schema_version"] = 99
    meta["generator_version"] = "9.9.9"
    meta_path.write_text(json.dumps(meta))
    refused = _compile(nb, tmp_path / "app", tmp_path)
    assert refused.returncode != 0
    assert "9.9.9" in refused.stderr and "Upgrade" in refused.stderr
    assert json.loads(meta_path.read_text())["metadata_schema_version"] == 99  # untouched

    del meta["metadata_schema_version"]  # a project from before versioning (an older generator) upgrades in place
    meta["generator_version"] = "0.0.1"
    meta_path.write_text(json.dumps(meta))
    assert _compile(nb, tmp_path / "app", tmp_path).returncode == 0
    assert json.loads(meta_path.read_text())["metadata_schema_version"] == 1
