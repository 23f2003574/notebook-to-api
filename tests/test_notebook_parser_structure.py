"""Notebook structure diagnostics, execution-order replay and sandbox path handling in the notebook parser."""
import json

import nbformat
import pytest

from backend.parser import notebook_parser as np_


def _write(tmp_path, data, name="n.ipynb"):
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


@pytest.mark.parametrize("data, fragment", [
    ([1, 2], "top-level value is a list"),
    ({"cells": {"a": 1}}, "'cells' must be a list"),
    ({"cells": [], "metadata": [1]}, "'metadata' must be an object"),
    ({"cells": ["x"]}, "cell 1 must be an object"),
    ({"cells": [{"cell_type": "code", "source": ["ok\n", 3]}]}, "line 2 is int"),
])
def test_structural_faults_are_named(tmp_path, data, fragment):
    assert fragment in np_._notebook_structure_problem(_write(tmp_path, data))


def test_valid_or_unreadable_files_have_no_structural_problem(tmp_path):
    assert np_._notebook_structure_problem(_write(tmp_path, {"cells": [{"cell_type": "code", "source": ["x = 1"]}]})) is None
    assert np_._notebook_structure_problem(_write(tmp_path, {"no": "cells"})) is None
    bad = tmp_path / "bad.ipynb"
    bad.write_text("{not json")
    assert np_._notebook_structure_problem(str(bad)) is None
    assert np_._notebook_structure_problem(str(tmp_path / "missing.ipynb")) is None


def _nb(*cells):
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell(src, execution_count=count) for src, count in cells]
    return nb


def test_cells_run_in_their_recorded_execution_order():
    nb = _nb(("def uses():\n    return helper()", 2), ("def helper():\n    return 1", 1))
    assert [c.splitlines()[0] for c in np_.extract_code_cells(nb)] == ["def helper():", "def uses():"]


def test_partly_run_or_duplicate_counts_keep_file_order():
    for counts in ((None, 1), (1, 1)):
        nb = _nb(("a = 1", counts[0]), ("b = 2", counts[1]))
        assert [c for c in np_.extract_code_cells(nb) if c] == ["a = 1", "b = 2"]


def test_blank_cells_do_not_block_order_replay():
    nb = _nb(("b = 2", 2), ("", None), ("a = 1", 1))
    assert [c for c in np_.extract_code_cells(nb) if c] == ["a = 1", "b = 2"]


def test_sandbox_paths_are_relocated_and_untokenizable_source_is_untouched():
    out = np_.relocate_sandbox_paths("path = '/content/data.csv'\n")
    assert "/content/" not in out and "data.csv" in out
    broken = "x = '/content/a' +\n  (("
    assert np_.relocate_sandbox_paths(broken) == broken
    assert np_.relocate_sandbox_paths("y = 1") == "y = 1"


def test_functions_are_extracted_from_a_notebook_file(tmp_path):
    nb = _nb(("def f(a: int) -> int:\n    return a", 1))
    path = tmp_path / "n.ipynb"
    nbformat.write(nb, str(path))
    assert [f["name"] for f in np_.extract_functions_from_notebook(str(path))] == ["f"]


def test_a_notebook_without_cell_ids_parses_without_the_nbformat_warning(tmp_path):
    import json
    import warnings

    path = tmp_path / "noids.ipynb"
    body = {"cells": [{"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [], "source": "def f(x: int) -> int:\n    return x\n"}],
            "metadata": {}, "nbformat": 4, "nbformat_minor": 5}
    path.write_text(json.dumps(body))
    before = path.read_bytes()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        np_.load_notebook(str(path))
    assert path.read_bytes() == before
