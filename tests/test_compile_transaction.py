"""A failed compile leaves the application that was already in the directory byte for byte as it was."""
import hashlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import compile_transaction as ct
from backend import compiler

ROOT = Path(__file__).resolve().parent.parent
GOOD = "def f(x: int) -> int:\n    return x\n"
BROKEN = "x = 1 / 0\ndef g(x: int) -> int:\n    return x\n"


def _nb(path, source):
    path.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source}]}))
    return path


def _tree(directory):
    return {str(p.relative_to(directory)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(Path(directory).rglob("*")) if p.is_file() and "__pycache__" not in p.parts}


def _cli(cwd, *args):
    return subprocess.run([sys.executable, "-m", "backend.cli", "compile", *args, "--output", "app", "--no-resolve-versions"],
                          cwd=cwd, env=dict(os.environ, PYTHONPATH=str(ROOT)), capture_output=True, text=True, timeout=180)


def test_cli_keeps_the_working_app_and_the_hand_edits_when_a_recompile_fails(tmp_path):
    good, bad = _nb(tmp_path / "good.ipynb", GOOD), _nb(tmp_path / "bad.ipynb", BROKEN)
    assert _cli(tmp_path, str(good)).returncode == 0
    (tmp_path / "app" / "README.md").write_text("my notes\n")
    (tmp_path / "app" / "mine.txt").write_text("not generated\n")
    before = _tree(tmp_path / "app")
    failed = _cli(tmp_path, str(bad))
    assert failed.returncode == 1 and "was kept unchanged" in failed.stderr
    after = {k: v for k, v in _tree(tmp_path / "app").items() if not k.startswith(".compile-backups")}
    assert after == before
    assert not list(tmp_path.glob(".n2a-previous-*"))
    # and a later good compile still works, still saving the hand edit first
    assert _cli(tmp_path, str(good)).returncode == 0
    assert "my notes" in "".join(p.read_text() for p in (tmp_path / "app" / ".compile-backups").rglob("README.md"))


def test_a_failed_check_after_the_compile_also_rolls_back(tmp_path):
    good = _nb(tmp_path / "good.ipynb", GOOD)
    assert _cli(tmp_path, str(good)).returncode == 0
    before = _tree(tmp_path / "app")
    unpinned = _nb(tmp_path / "u.ipynb", "# notebook-to-api: requires no-such-dist-n2a\n" + GOOD)
    assert _cli(tmp_path, str(unpinned), "--require-pinned").returncode == 1
    assert _tree(tmp_path / "app") == before


def test_a_first_compile_that_breaks_off_leaves_no_app_behind(tmp_path):
    assert _cli(tmp_path, str(_nb(tmp_path / "bad.ipynb", "%run gone.ipynb"))).returncode == 1
    assert not (tmp_path / "app").exists()


def test_a_first_app_that_fails_a_check_stays_to_be_looked_at(tmp_path):
    """Nothing is lost by keeping it, and the message is about this app; the exit status still says no."""
    assert _cli(tmp_path, str(_nb(tmp_path / "bad.ipynb", BROKEN))).returncode == 1
    assert (tmp_path / "app" / "app.py").is_file() and (tmp_path / "app" / ".compile_metadata.json").is_file()


@pytest.mark.parametrize("per_notebook", [False, True])
def test_dashboard_keeps_the_working_app(per_notebook, monkeypatch):
    import backend.routes.upload as upload
    from backend.dashboard import app

    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_EXECUTION", "1")
    client = TestClient(app, raise_server_exceptions=False)
    name = f"tx_{per_notebook}.ipynb"

    def compile_it(source):
        nb = {"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
            {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source}]}
        client.post("/api/upload?overwrite=true", files={"file": (name, json.dumps(nb), "application/json")})
        return client.post("/api/compile", json={"notebook_path": name, "per_notebook": per_notebook})

    assert compile_it(GOOD).status_code == 200
    directory = Path(upload.GENERATED_APPS_DIR) / upload._notebook_app_id(name) if per_notebook else Path(upload.GENERATED_DIR)
    before = _tree(directory)
    assert compile_it(BROKEN).status_code == 422
    assert _tree(directory) == before


def test_an_interrupted_compile_is_undone_by_the_next_one(tmp_path, capsys):
    out = tmp_path / "app"
    compiler.compile_notebook(str(_nb(tmp_path / "good.ipynb", GOOD)), str(out))
    before = _tree(out)
    directory = os.path.realpath(out)
    ct._take_snapshot(directory, ct._snapshot_path(directory))  # what a killed process leaves behind
    (out / "app.py").write_text("half written")
    with ct.compile_transaction(out):
        assert _tree(out) == before
    assert "was interrupted" in capsys.readouterr().err


def test_transactions_on_one_directory_do_not_interleave(tmp_path):
    out = tmp_path / "app"
    compiler.compile_notebook(str(_nb(tmp_path / "good.ipynb", GOOD)), str(out))
    order, entered = [], threading.Event()

    def second():
        entered.wait(5)
        with ct.compile_transaction(out):
            order.append(("second sees", (out / "app.py").read_text() == original))

    original = (out / "app.py").read_text()
    thread = threading.Thread(target=second)
    thread.start()
    with ct.compile_transaction(out) as transaction:
        entered.set()
        (out / "app.py").write_text("broken")
        thread.join(0.3)
        order.append(("first done", True))
        transaction.fail()
    thread.join(10)
    assert order == [("first done", True), ("second sees", True)]
