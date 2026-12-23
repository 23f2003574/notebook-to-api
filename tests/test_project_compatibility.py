"""compile-project refuses, before changing anything, to regenerate a project it cannot safely rewrite."""
import json

from backend.project_compile import SCHEMA_VERSION, compile_project
from tests.test_compile_project_protection import _nb, _run


def _snapshot(folder):
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def test_a_new_project_records_its_schema_and_generator_version(tmp_path):
    out = tmp_path / "proj"
    assert _run(_nb(tmp_path, "a.ipynb"), out=out) == 0
    project = json.loads((out / "project.json").read_text())
    assert project["schema_version"] == SCHEMA_VERSION and project["generator_version"]


def test_a_newer_schema_is_refused_with_nothing_changed(tmp_path, capsys):
    out = tmp_path / "proj"
    nb = _nb(tmp_path, "a.ipynb")
    assert _run(nb, out=out) == 0
    project = json.loads((out / "project.json").read_text())
    project["schema_version"] = SCHEMA_VERSION + 1
    (out / "project.json").write_text(json.dumps(project))
    before = _snapshot(out)
    assert _run(nb, _nb(tmp_path, "b.ipynb"), out=out) == 2
    assert "newer" in capsys.readouterr().err and _snapshot(out) == before


def test_a_project_from_a_newer_generator_is_not_downgraded(tmp_path, capsys):
    out = tmp_path / "proj"
    nb = _nb(tmp_path, "a.ipynb")
    assert _run(nb, out=out) == 0
    project = json.loads((out / "project.json").read_text())
    project["generator_version"] = "999.0.0"
    (out / "project.json").write_text(json.dumps(project))
    before = _snapshot(out)
    assert _run(nb, out=out) == 2
    assert "downgrade" in capsys.readouterr().err and _snapshot(out) == before


def test_an_older_project_without_versions_upgrades_safely(tmp_path):
    out = tmp_path / "proj"
    nb = _nb(tmp_path, "a.ipynb")
    assert _run(nb, out=out) == 0
    project = json.loads((out / "project.json").read_text())
    del project["schema_version"], project["generator_version"]
    (out / "project.json").write_text(json.dumps(project))
    assert _run(nb, out=out) == 0
    assert json.loads((out / "project.json").read_text())["schema_version"] == SCHEMA_VERSION
