"""A notebook that `%run`s or imports another notebook ships it, runs it in order and names it when something is wrong."""
import importlib
import json
import os
import subprocess
import sys

import nbformat
import pytest
from fastapi.testclient import TestClient

from backend.compiler import compile_notebook_to_api, extract_third_party_imports
from backend.inspector import inspect_notebook_data
from backend.parser.notebook_parser import extract_code_cells, load_notebook
from backend.sibling_notebooks import NotebookDependencyError, run_targets, sibling_notebooks


def write(folder, name, *cells):
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell(cell) for cell in cells]
    nbformat.write(nb, path)
    return path


@pytest.fixture
def build(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    names = []

    def compile_and_open(notebook):
        name = f"sib_{tmp_path.name.replace('-', '_')}_{len(names)}"
        names.append(name)
        compile_notebook_to_api(str(notebook), str(tmp_path / name / "app.py"))
        importlib.invalidate_caches()
        return tmp_path / name, TestClient(importlib.import_module(f"{name}.app").app, headers={"x-api-key": "notebook-to-api-dev-key"})

    yield compile_and_open
    for module in [m for m in sys.modules if m.split(".")[0] in names or m in ("helper", "deep", "util")]:
        del sys.modules[module]


def test_run_magic_executes_the_other_notebook_in_place(tmp_path, build):
    write(tmp_path, "shared.ipynb", "BASE = BASE + 1", "def scale(x):\n    return x * FACTOR * BASE")
    main = write(tmp_path, "main.ipynb", "BASE = 1\nFACTOR = 10", "%run shared.ipynb\nBASE = BASE * 5",
                 "def total(x: int) -> int:\n    return scale(x)")
    out, client = build(main)
    assert client.post("/total", json={"x": 3}).json()["result"] == 3 * 10 * 10
    assert "/scale" not in client.get("/openapi.json").json()["paths"]  # a dependency's functions are not endpoints
    shipped = (out / "runtime" / "_notebooks" / "shared.py").read_text()
    assert "# --- from shared.ipynb, code cell 2 ---" in shipped


def test_import_of_a_sibling_notebook_ships_it_as_a_module(tmp_path, build):
    write(tmp_path, "helper.ipynb", "%matplotlib inline\nimport util", "def double(x):\n    return util.TWO * x")
    (tmp_path / "util.py").write_text("TWO = 2\n")
    main = write(tmp_path, "main.ipynb", "from helper import double", "def twice(x: int) -> int:\n    return double(x)")
    out, client = build(main)
    assert client.post("/twice", json={"x": 4}).json()["result"] == 8
    requirements = (out / "requirements.txt").read_text()
    assert "helper" not in requirements and "util" not in requirements


def test_nested_run_and_import_with_spaces_and_folders(tmp_path, build):
    write(tmp_path, "lib/deep one.ipynb", "DEPTH = 3")
    write(tmp_path, "lib/mid.ipynb", '%run "lib/deep one.ipynb"', "import helper\nMID = DEPTH + helper.value()")
    write(tmp_path, "helper.ipynb", "%run lib/konst.ipynb", "def value():\n    return KONST")
    write(tmp_path, "lib/konst.ipynb", "KONST = 100")
    main = write(tmp_path, "main.ipynb", "%run ./lib/mid.ipynb", "def depth() -> int:\n    return MID")
    _, client = build(main)
    assert client.post("/depth", json={}).json()["result"] == 103


def test_a_later_compile_drops_notebooks_it_no_longer_runs(tmp_path):
    write(tmp_path, "shared.ipynb", "A = 1")
    main = write(tmp_path, "main.ipynb", "%run shared.ipynb", "def f() -> int:\n    return 1")
    compile_notebook_to_api(str(main), str(tmp_path / "out_app" / "app.py"))
    assert (tmp_path / "out_app/runtime/_notebooks/shared.py").is_file()
    write(tmp_path, "main.ipynb", "def f() -> int:\n    return 1")
    compile_notebook_to_api(str(main), str(tmp_path / "out_app" / "app.py"))
    assert not (tmp_path / "out_app/runtime/_notebooks").exists()


def test_the_isolated_server_runs_the_sibling_notebook(tmp_path):
    write(tmp_path, "shared.ipynb", "def scale(x):\n    return x * 7")
    main = write(tmp_path, "main.ipynb", "%run shared.ipynb", "def total(x: int) -> int:\n    return scale(x)")
    compile_notebook_to_api(str(main), str(tmp_path / "iso_app" / "app.py"))
    code = ("from fastapi.testclient import TestClient\nfrom iso_app.app import app\n"
            "with TestClient(app, headers={'x-api-key': 'notebook-to-api-dev-key'}) as c:\n"
            "    print(c.post('/total', json={'x': 6}).text)\n")
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=tmp_path, timeout=120,
                          env={**os.environ, "NOTEBOOK_API_ISOLATE_EXECUTION": "1", "PYTHONPATH": str(tmp_path)})
    assert json.loads(proc.stdout.strip().splitlines()[-1])["result"] == 42, proc.stderr[-2000:]


def test_dependencies_of_sibling_notebooks_are_the_apps(tmp_path):
    write(tmp_path, "helper.ipynb", "import requests\nimport other_unknown_lib")
    main = write(tmp_path, "main.ipynb", "import helper", "def f() -> int:\n    return 1")
    cells = extract_code_cells(load_notebook(str(main)))
    assert set(extract_third_party_imports(cells, str(main))) == {"requests", "other_unknown_lib"}
    assert "helper" not in inspect_notebook_data(str(main))["dependencies"]


@pytest.mark.parametrize("cells, others, message", [
    (["%run gone.ipynb"], {}, "gone.ipynb"),
    (["%run ../outside.ipynb"], {}, "outside the notebook's folder"),
    (["%run /etc/outside.ipynb"], {}, "outside the notebook's folder"),
    (["%run a.ipynb"], {"a.ipynb": "%run b.ipynb", "b.ipynb": "%run a.ipynb"}, "a.ipynb -> b.ipynb -> a.ipynb"),
    (["%run main.ipynb"], {}, "circle"),
])
def test_unusable_run_targets_stop_the_compile(tmp_path, cells, others, message):
    write(tmp_path.parent, "outside.ipynb", "SECRET = 1")
    for name, cell in others.items():
        write(tmp_path, name, cell)
    main = write(tmp_path, "main.ipynb", *cells, "def f() -> int:\n    return 1")
    with pytest.raises(NotebookDependencyError, match=message):
        compile_notebook_to_api(str(main), str(tmp_path / "bad_app" / "app.py"))
    assert not (tmp_path / "bad_app").exists()
    inspect_notebook_data(str(main))  # a preview still works


def test_a_link_out_of_the_folder_is_refused(tmp_path):
    secret = write(tmp_path, "private/secret.ipynb", "SECRET = 1")
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "link.ipynb").symlink_to(secret)
    main = write(tmp_path / "work", "main.ipynb", "%run link.ipynb")
    with pytest.raises(NotebookDependencyError, match="link to a file outside"):
        sibling_notebooks(main, extract_code_cells(load_notebook(str(main))))


def test_import_cycles_end_and_installed_modules_win(tmp_path):
    write(tmp_path, "a_nb.ipynb", "import b_nb")
    write(tmp_path, "b_nb.ipynb", "import a_nb")
    write(tmp_path, "requests.ipynb", "print('notes about requests')")
    found = sibling_notebooks(tmp_path / "main.ipynb", ["import a_nb, requests, json"])
    assert set(found.modules) == {"a_nb", "b_nb"}


def test_text_in_a_string_is_not_a_magic():
    assert run_targets('DOC = """\n# %run other.ipynb\n"""') == []


def test_compile_project_services_carry_their_siblings(tmp_path):
    from backend.project_compile import compile_project

    write(tmp_path, "shared.ipynb", "def scale(x):\n    return x * 7")
    main = write(tmp_path, "main.ipynb", "%run shared.ipynb", "def total(x: int) -> int:\n    return scale(x)")
    assert compile_project([str(main)], str(tmp_path / "proj"), resolve_versions=False) == 0
    assert (tmp_path / "proj/main/runtime/_notebooks/shared.py").is_file()
