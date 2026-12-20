"""`compile` inspects the notebook once and shares the result with the summary and the gates (it used to inspect twice,
which doubled the cost of compiling a large notebook)."""
import json
import sys

import pytest

from backend import cli, inspector


def _notebook(path, functions):
    cells = [{"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
              "source": f"def f{i}(x: int) -> int:\n    return x + {i}\n"} for i in range(functions)]
    path.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": cells}))


@pytest.mark.parametrize("functions", [3, 40])
def test_a_plain_compile_inspects_the_notebook_once(tmp_path, monkeypatch, functions):
    nb = tmp_path / "nb.ipynb"
    _notebook(nb, functions)
    calls = []
    real = inspector.inspect_notebook_data

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(cli, "inspect_notebook_data", counting)
    monkeypatch.setattr(inspector, "inspect_notebook_data", counting)
    monkeypatch.setattr(sys, "argv", ["notebook-to-api", "compile", str(nb), "--output", str(tmp_path / "out"),
                                      "--no-resolve-versions", "--allow-import-errors"])
    try:
        cli.main()
    except SystemExit as exit_:
        assert exit_.code in (0, None)
    assert len(calls) == 1
    assert (tmp_path / "out" / "app.py").is_file()


def test_print_compile_summary_uses_the_data_it_is_given(tmp_path, capsys):
    nb = tmp_path / "nb.ipynb"
    _notebook(nb, 2)
    data = inspector.inspect_notebook_data(notebook_path=str(nb), output_dir=str(tmp_path))
    inspector.print_compile_summary(str(nb), str(tmp_path), data=data)
    assert "f0" in capsys.readouterr().out
