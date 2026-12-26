"""The compile-time import probe lets the notebook write only to its own scratch directory, so a top-level write beside
a notebook compiled from under /tmp fails at compile time as it would in the read-only image."""
import os
import subprocess
import sys
from pathlib import Path

from tests.live_service import write_notebook

ROOT = Path(__file__).resolve().parent.parent


def _compile(folder, *cells):
    write_notebook(folder / "nb.ipynb", *cells)
    env = {"PATH": os.environ["PATH"], "HOME": str(folder), "PYTHONPATH": str(ROOT), "NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES": "0"}
    return subprocess.run([sys.executable, "-m", "backend.cli", "compile", "nb.ipynb", "--output", "out"],
                          cwd=folder, env=env, capture_output=True, text=True, timeout=300)


def test_a_top_level_relative_write_goes_to_scratch_not_beside_the_notebook_under_tmp(tmp_path):
    assert str(tmp_path.resolve()).startswith(("/tmp/", "/var/tmp/"))
    run = _compile(tmp_path, "import os\nos.makedirs('outdir', exist_ok=True)\n", "def f(n: int) -> int:\n    return n\n")
    assert run.returncode == 0, run.stdout + run.stderr
    assert not (tmp_path / "outdir").exists()  # the probe wrote nothing beside the notebook
    absolute = _compile(tmp_path, f"import os\nos.makedirs({str(tmp_path / 'outdir')!r}, exist_ok=True)\n", "def f(n: int) -> int:\n    return n\n")
    assert absolute.returncode == 0 and "PermissionError" in absolute.stdout + absolute.stderr and "line 2" in absolute.stdout + absolute.stderr
    assert not (tmp_path / "outdir").exists()


def test_tempfile_use_still_passes(tmp_path):
    run = _compile(tmp_path, "import tempfile, os\nWORK = tempfile.mkdtemp()\nopen(os.path.join(WORK, 'x'), 'w').write('1')\n",
                   "def f(n: int) -> int:\n    return n\n")
    assert run.returncode == 0, run.stdout + run.stderr
