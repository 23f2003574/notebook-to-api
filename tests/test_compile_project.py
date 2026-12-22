"""compile-project: one service per notebook, an index, a Compose file, failures isolated."""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _nb(path, source):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source}]}))
    return path


def _run(args, cwd):
    return subprocess.run([sys.executable, "-m", "backend.cli", "compile-project", *args], cwd=str(cwd), capture_output=True, text=True,
                          env=dict(os.environ, PYTHONPATH=str(ROOT)), timeout=300)


def test_each_notebook_gets_its_own_service_and_one_failure_does_not_stop_the_rest(tmp_path):
    _nb(tmp_path / "nbs" / "Sales Report.ipynb", "def total(x: int) -> int:\n    return x\n")
    _nb(tmp_path / "nbs" / "prices.ipynb", "def double(x: int) -> int:\n    return x * 2\n")
    _nb(tmp_path / "nbs" / "broken.ipynb", "raise RuntimeError(\"boom\")\ndef f(x: int) -> int:\n    return x\n")
    result = _run([str(tmp_path / "nbs"), "--output", "proj", "--no-resolve-versions", "--json"], tmp_path)
    assert result.returncode == 1, result.stderr
    summary = json.loads(result.stdout)
    by_name = {s["name"]: s for s in summary["services"]}
    assert by_name["sales-report"]["status"] == "compiled" and by_name["sales-report"]["endpoints"] == ["/total"]
    assert by_name["prices"]["status"] == "compiled"
    assert by_name["broken"]["status"] == "failed" and by_name["broken"]["error"]
    proj = tmp_path / "proj"
    assert (proj / "sales-report" / "app.py").is_file() and (proj / "prices" / "Dockerfile").is_file()
    compose = (proj / "docker-compose.yml").read_text()
    assert "build: ./prices" in compose and "PRICES_PORT:-8001}:8000" in compose and "SALES_REPORT_PORT:-8002}:8000" in compose and "broken" not in compose
    assert json.loads((proj / "project.json").read_text())["services"][0]["name"] == "broken"


def test_duplicate_names_are_refused(tmp_path):
    _nb(tmp_path / "a" / "same.ipynb", "def f(x: int) -> int:\n    return x\n")
    _nb(tmp_path / "b" / "same.ipynb", "def g(x: int) -> int:\n    return x\n")
    result = _run([str(tmp_path / "a" / "same.ipynb"), str(tmp_path / "b" / "same.ipynb"), "--output", "proj"], tmp_path)
    assert result.returncode == 2 and "both compile into 'same'" in result.stderr
    assert not (tmp_path / "proj").exists()
