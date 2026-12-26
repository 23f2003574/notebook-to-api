import pytest

from backend.compiler import _rewrite_request_time_reads, find_data_files

ONCE = 'P = "data/train.csv"\ntrain = pd.read_csv(P)\n'


def _shipped(tmp_path, *cells):
    (tmp_path / "data").mkdir()
    for name in ("train.csv", "test.csv"):
        (tmp_path / "data" / name).write_text("a\n1\n")
    return list(find_data_files(str(tmp_path / "nb.ipynb"), ["import pandas as pd", *cells]))


def test_same_path_assigned_twice_still_ships(tmp_path):
    assert _shipped(tmp_path, ONCE + ONCE) == ["data/train.csv"]


def test_same_path_assigned_in_two_cells_still_ships(tmp_path):
    assert _shipped(tmp_path, ONCE, ONCE) == ["data/train.csv"]


@pytest.mark.parametrize("rebind", [
    'P = "data/test.csv"', 'P = input()', 'for P in ["x"]: pass', 'import os as P', 'if 1:\n    P = "x"',
])
def test_rebinding_to_something_else_stays_unknown(tmp_path, rebind):
    assert _shipped(tmp_path, ONCE, rebind) == []


def test_every_repeated_assignment_is_redirected():
    cells = ["import pandas as pd", 'P = "d.csv"', 'P = "d.csv"', "def f():\n    return pd.read_csv(P)"]
    out = _rewrite_request_time_reads(cells, {"d.csv": "d.csv"})
    assert out[1] == out[2] == "P = _nb_data_path('d.csv')"
