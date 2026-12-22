"""compile-project never replaces files it did not write, keeps hand edits, and reports what it leaves behind."""
import json
from pathlib import Path

import pytest

from backend import project_compile
from backend.project_compile import _compile_error, _service_name, compile_project

GOOD = "def total(x: int) -> int:\n    return x\n"


def _nb(folder, name, source=GOOD):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source}]}))
    return path


def _run(*paths, out):
    return compile_project([str(p) for p in paths], str(out), resolve_versions=False)


@pytest.mark.parametrize("name, content", [
    ("docker-compose.yml", "services:\n  db:\n    image: postgres\n"),
    ("project.json", '{"name": "my-frontend", "services": "none"}'),
    (".env.example", "MY=1\n"),
])
def test_foreign_files_stop_the_run_before_anything_changes(tmp_path, capsys, name, content):
    out = tmp_path / "proj"
    out.mkdir()
    (out / name).write_text(content)
    assert _run(_nb(tmp_path, "a.ipynb"), out=out) == 2
    assert name in capsys.readouterr().err
    assert [p.name for p in out.iterdir()] == [name] and (out / name).read_text() == content


def test_a_project_from_before_the_marker_is_recompiled(tmp_path):
    out = tmp_path / "proj"
    out.mkdir()
    (out / "project.json").write_text(json.dumps({"services": [{"name": "a", "notebook": "a.ipynb", "directory": "a", "status": "compiled"}]}))
    (out / "docker-compose.yml").write_text("# One service per notebook. Host ports are assigned\nservices:\n")
    assert _run(_nb(tmp_path, "a.ipynb"), out=out) == 0
    (out / "docker-compose.yml").unlink()
    (out / "project.json").write_text(json.dumps({"services": [{"name": "a", "notebook": "a.ipynb", "directory": "a", "status": "compiled"}]}))
    (out / "docker-compose.yml").write_text("services:\n  mine: {}\n")
    assert _run(_nb(tmp_path, "a.ipynb"), out=out) == 2


def test_hand_edits_are_copied_before_regenerating(tmp_path, capsys):
    out, notebook = tmp_path / "proj", _nb(tmp_path, "a.ipynb")
    assert _run(notebook, out=out) == 0
    assert _run(notebook, out=out) == 0
    assert not (out / ".compile-backups").exists()  # unchanged files are not "edited"
    compose = out / "docker-compose.yml"
    compose.write_text(compose.read_text() + "# my note\n")
    assert _run(notebook, out=out) == 0
    saved = list((out / ".compile-backups").glob("*/docker-compose.yml"))
    assert len(saved) == 1 and saved[0].read_text().endswith("# my note\n")
    assert "my note" not in compose.read_text() and "edited by hand" in capsys.readouterr().err


def test_a_linked_compose_file_is_never_written_through(tmp_path):
    out, notebook = tmp_path / "proj", _nb(tmp_path, "a.ipynb")
    assert _run(notebook, out=out) == 0
    outside = tmp_path / "outside.yml"
    outside.write_text("mine\n")
    (out / "docker-compose.yml").unlink()
    (out / "docker-compose.yml").symlink_to(outside)
    assert _run(notebook, out=out) == 0
    assert outside.read_text() == "mine\n" and not (out / "docker-compose.yml").is_symlink()


def test_the_real_error_is_reported_and_the_last_working_service_stays(tmp_path):
    out = tmp_path / "proj"
    broken = _nb(tmp_path / "nbs", "a.ipynb")
    other = _nb(tmp_path / "nbs", "b.ipynb")
    assert _run(broken, other, out=out) == 0
    app = (out / "a" / "app.py").read_text()
    _nb(tmp_path / "nbs", "a.ipynb", 'raise RuntimeError("boom")\n' + GOOD)
    assert _run(broken, other, out=out) == 1
    entry = json.loads((out / "project.json").read_text())["services"][0]
    assert "RuntimeError: boom" in entry["error"] and "API key" not in entry["error"]
    assert entry["previous_version_kept"] is True and (out / "a" / "app.py").read_text() == app
    assert "build: ./a" in (out / "docker-compose.yml").read_text()


def test_error_extraction_ignores_notices():
    assert _compile_error("✗ Notebook cannot be imported: ValueError: x\n", "Using the built-in default API key\n") == "Notebook cannot be imported: ValueError: x"
    assert _compile_error("", "Traceback\nKeyError: 'a'\nnotice\n") == "KeyError: 'a'"
    assert "run `compile`" in _compile_error("", "notice\n")


def test_names_without_an_ascii_form_do_not_collide(tmp_path):
    assert _service_name(Path("Sales Report.ipynb")) == "sales-report"
    assert _service_name(Path("Résumé.ipynb")) == "resume"
    names = {_service_name(Path(f"{stem}.ipynb")) for stem in ("売上", "価格", "売上 2024", "価格 2024", "!!!")}
    assert len(names) == 5 and all(n.isascii() for n in names)
    out = tmp_path / "proj"
    assert _run(_nb(tmp_path, "売上.ipynb"), _nb(tmp_path, "価格.ipynb"), out=out) == 0
    assert len(json.loads((out / "project.json").read_text())["services"]) == 2


def test_folders_of_removed_notebooks_are_reported_and_kept(tmp_path, capsys):
    out = tmp_path / "proj"
    a, b = _nb(tmp_path, "a.ipynb"), _nb(tmp_path, "b.ipynb")
    assert _run(a, b, out=out) == 0
    for _ in range(2):  # reported on every run, not only the first
        capsys.readouterr()
        assert _run(a, out=out) == 0
        assert str(out / "b") in capsys.readouterr().err
    project = json.loads((out / "project.json").read_text())
    assert project["stale"] == [{"directory": "b", "notebook": str(b)}]
    assert (out / "b" / "app.py").is_file() and "./b" not in (out / "docker-compose.yml").read_text()
    assert _run(a, b, out=out) == 0
    assert json.loads((out / "project.json").read_text())["stale"] == []


def test_a_foreign_service_folder_is_refused_and_untouched(tmp_path):
    out = tmp_path / "proj"
    (out / "a").mkdir(parents=True)
    (out / "a" / "app.py").write_text("mine\n")
    assert _run(_nb(tmp_path, "a.ipynb"), out=out) == 1
    assert (out / "a" / "app.py").read_text() == "mine\n"
    entry = json.loads((out / "project.json").read_text())["services"][0]
    assert "app.py" in entry["error"] and entry["previous_version_kept"] is False
    assert project_compile._previous_project(out)["generator"] == project_compile.GENERATOR
