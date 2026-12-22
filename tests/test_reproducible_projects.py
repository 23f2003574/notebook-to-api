"""verify-reproducible covers everything a build uses, and never vouches for a build whose inputs were left out."""
import json

import pytest

from backend import reproducibility
from backend.reproducibility import project_inputs, verify_reproducible
from tests.live_service import write_notebook

FN = "def f(x: int) -> int:\n    return x"


def _verify(capsys, path, **options):
    capsys.readouterr()
    code = verify_reproducible(str(path), json_output=True, **options)
    out = capsys.readouterr()
    return code, json.loads(out.out) if out.out.strip() else out.err


def _full(folder):
    (folder / "data").mkdir(parents=True)
    (folder / "data" / "rows.csv").write_text("a,b\n1,2\n")
    (folder / "util.py").write_text("ONE = 1\n")
    (folder / "setup_nb.py").write_text("S = 1\n")
    (folder / ".env").write_text("# note\nAPI_TOKEN=very-secret-value\n")
    package = folder / "mypkg"
    (package / "mypkg_mod").mkdir(parents=True)
    (package / "pyproject.toml").write_text('[project]\nname = "mypkg"\nversion = "1"\ndependencies = []\n')
    (package / "mypkg_mod" / "__init__.py").write_text("P = 1\n")
    write_notebook(folder / "shared.ipynb", "K = 2")
    write_notebook(folder / "helper.ipynb", "import deep_mod\nH = 3")
    (folder / "deep_mod.py").write_text("D = 1\n")
    return write_notebook(folder / "main.ipynb", "!pip install ./mypkg", "%run shared.ipynb\n%run setup_nb.py",
                          "import util, helper\nfrom dotenv import load_dotenv\nload_dotenv()", "rows = open('data/rows.csv').read()", FN)


def test_every_kind_of_input_is_copied_and_the_build_is_reproducible(tmp_path, capsys):
    code, report = _verify(capsys, _full(tmp_path / "p"))
    assert code == 0, report
    assert report["status"] == "reproducible" and report["differing"] == [] and report["omitted_inputs"] == []
    assert set(report["inputs"]) == {"main.ipynb", "shared.ipynb", "helper.ipynb", "deep_mod.py", "util.py", "setup_nb.py", ".env",
                                     "data/rows.csv", "mypkg/pyproject.toml", "mypkg/mypkg_mod/__init__.py"}
    assert report["not_compared"] and report["versions"] == "as installed on this machine"


def test_secret_values_are_not_copied(tmp_path):
    inputs, _ = project_inputs(_full(tmp_path / "p"))
    reproducibility._copy(inputs, tmp_path / "copy")
    assert (tmp_path / "copy" / ".env").read_text() == "API_TOKEN=\n"


def test_an_input_the_copy_lacks_shows_up_as_a_difference(tmp_path, capsys, monkeypatch):
    notebook = _full(tmp_path / "p")
    real = project_inputs
    monkeypatch.setattr(reproducibility, "project_inputs", lambda nb: (
        {k: v for k, v in real(nb)[0].items() if k != "data/rows.csv"}, []))
    code, report = _verify(capsys, notebook)
    assert code != 0 and (isinstance(report, str) or "runtime/data/rows.csv" in report["differing"])


@pytest.mark.parametrize("cell, expected", [
    ("rows = open('gone.csv').read()", "gone.csv"), ("rows = open('../outside.csv').read()", "../outside.csv"),
])
def test_missing_and_outside_inputs_are_never_called_reproducible(tmp_path, capsys, cell, expected):
    (tmp_path / "outside.csv").write_text("x\n")
    notebook = write_notebook(tmp_path / "p" / "main.ipynb", cell, FN)
    code, report = _verify(capsys, notebook)
    assert code == 1 and report["status"] == "incomplete" and [o["input"] for o in report["omitted_inputs"]] == [expected]
    assert verify_reproducible(str(notebook)) == 1
    out = capsys.readouterr()
    assert expected in out.err and "Reproducible:" not in out.out


def test_a_folder_is_verified_as_a_whole_project(tmp_path, capsys):
    folder = tmp_path / "p"
    write_notebook(folder / "a.ipynb", "rows = open('rows.csv').read()", FN)
    write_notebook(folder / "b.ipynb", "%run a.ipynb", "def g(x: int) -> int:\n    return x")
    (folder / "rows.csv").write_text("1\n")
    code, report = _verify(capsys, folder)
    assert code == 0, report
    assert set(report["inputs"]) == {"a.ipynb", "b.ipynb", "rows.csv"} and report["files"] > 20


def test_a_build_that_depends_on_something_else_differs(tmp_path, capsys, monkeypatch):
    notebook = write_notebook(tmp_path / "p" / "main.ipynb", FN)
    trees = iter([{"app.py": "1", "README.md": "2"}, {"app.py": "1", "README.md": "3"}])
    monkeypatch.setattr(reproducibility, "_tree", lambda output: next(trees))
    code, report = _verify(capsys, notebook)
    assert code == 1 and report["status"] == "differs" and report["differing"] == ["README.md"]


def test_a_missing_sibling_notebook_is_named(tmp_path, capsys):
    code, message = _verify(capsys, write_notebook(tmp_path / "main.ipynb", "%run gone.ipynb", FN))
    assert code == 2 and "gone.ipynb" in message
