"""One notebook source is parsed many times during a compile; a SyntaxWarning in it must be reported once."""
import os
import subprocess
import sys
import warnings
from pathlib import Path

import nbformat

from backend.compiler import deduplicated_warnings

ROOT = Path(__file__).resolve().parents[1]


def test_invalid_escape_sequence_is_reported_once_per_location(tmp_path):
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell(
        'import re\ndef f(x: str) -> bool:\n    """check"""\n    return bool(re.match("\\d+", x))\n'
    ))
    nbformat.write(nb, tmp_path / "nb.ipynb")
    done = subprocess.run(
        [sys.executable, "-W", "always", "-m", "backend.cli", "compile", str(tmp_path / "nb.ipynb"), "--output", str(tmp_path / "app")],
        capture_output=True, text=True, cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)})
    assert done.returncode == 0, done.stderr
    # Python 3.12+ raises SyntaxWarning, 3.11 a DeprecationWarning, for the same invalid escape.
    assert done.stderr.count("invalid escape sequence '\\d'") == 1, done.stderr


def test_dedup_hides_only_exact_repeats_and_keeps_filters_and_restores_hook():
    shown = []
    original = warnings.showwarning
    warnings.showwarning = lambda message, category, filename, lineno, file=None, line=None: shown.append(
        (category, str(message), lineno))
    try:
        with deduplicated_warnings():
            for filename in ("<cell>", "<unknown>", "<unknown>"):
                warnings.warn_explicit("bad escape", SyntaxWarning, filename, 4)
            warnings.warn_explicit("bad escape", SyntaxWarning, "<cell>", 9)
            warnings.warn_explicit("other", SyntaxWarning, "<cell>", 4)
            with warnings.catch_warnings():
                warnings.simplefilter("error")
                try:
                    warnings.warn_explicit("fatal", SyntaxWarning, "<cell>", 1)
                except SyntaxWarning:
                    shown.append("raised")
        assert shown == [
            (SyntaxWarning, "bad escape", 4), (SyntaxWarning, "bad escape", 9),
            (SyntaxWarning, "other", 4), "raised",
        ]
    finally:
        warnings.showwarning = original
