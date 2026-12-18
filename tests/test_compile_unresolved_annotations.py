import nbformat

from backend.inspector import print_compile_summary


def _out(tmp_path, capsys, *cells):
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell(c) for c in cells]
    path = tmp_path / "nb.ipynb"
    nbformat.write(nb, str(path))
    print_compile_summary(str(path), str(tmp_path / "o"))
    return capsys.readouterr().out


def test_undefined_string_annotation_names_cell_function_and_name(tmp_path, capsys):
    out = _out(tmp_path, capsys, "x = 1", "def f(a: 'Undefined') -> int:\n    return 1\n")
    assert "Cell 2, f: the parameter 'a' annotation uses 'Undefined'" in out
    assert "accepted unvalidated" in out


def test_forward_reference_to_a_later_class_is_fine(tmp_path, capsys):
    out = _out(tmp_path, capsys, "def f(a: 'Item') -> int:\n    return 1\n", "from pydantic import BaseModel\nclass Item(BaseModel):\n    n: int\n")
    assert "annotation uses" not in out


def test_nested_and_typing_constructs(tmp_path, capsys):
    out = _out(tmp_path, capsys, "from typing import Optional, List, Dict\n\ndef f(a: Optional[List['Missing']], b: Dict[str, 'int'], c: 'list[str]' = None) -> 'Optional[Gone]':\n    return None\n")
    assert "uses 'Missing'" in out and "return annotation uses 'Gone'" in out
    assert "uses 'int'" not in out and "uses 'list'" not in out and "uses 'str'" not in out
    assert out.count("annotation uses") == 2


def test_undefined_unquoted_name_and_returns(tmp_path, capsys):
    out = _out(tmp_path, capsys, "def f(a: np.ndarray) -> int:\n    return 1\n")
    assert "uses 'np'" in out


def test_star_import_and_clean_notebook_are_silent(tmp_path, capsys):
    assert "annotation uses" not in _out(tmp_path, capsys, "from os.path import *\ndef f(a: 'Whatever') -> int:\n    return 1\n")
    assert "annotation uses" not in _out(tmp_path, capsys, "import numpy as np\ndef f(a: np.ndarray, b: int = 1) -> float:\n    return 1.0\n")
