import nbformat

from backend.inspector import print_compile_summary

COUNTER = "counter = 0\ndef inc() -> int:\n    global counter\n    counter += 1\n    return counter\n"
CONTAINER = "seen = []\ndef log(x: int) -> int:\n    seen.append(x)\n    return len(seen)\n"
PURE = "total = 5\ndef add(x: int) -> int:\n    counter = [1]\n    counter.append(x)\n    return x + total\n"


def _nb(tmp_path, src):
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell(src)]
    path = tmp_path / "nb.ipynb"
    nbformat.write(nb, str(path))
    return path


def test_counter_example_warns_once(tmp_path, capsys):
    print_compile_summary(str(_nb(tmp_path, COUNTER)), str(tmp_path / "o"))
    out = capsys.readouterr().out
    assert "inc: rebinds module-level 'counter'" in out
    assert "NOTEBOOK_API_ISOLATE_EXECUTION=0" in out
    assert out.count("rebinds module-level") == 1


def test_container_mutation_warns(tmp_path, capsys):
    print_compile_summary(str(_nb(tmp_path, CONTAINER)), str(tmp_path / "o"))
    assert "log: mutates module-level 'seen'" in capsys.readouterr().out


def test_pure_and_local_state_do_not_warn(tmp_path, capsys):
    print_compile_summary(str(_nb(tmp_path, PURE)), str(tmp_path / "o"))
    assert "module-level" not in capsys.readouterr().out
