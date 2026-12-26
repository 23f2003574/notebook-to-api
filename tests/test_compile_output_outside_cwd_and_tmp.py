"""`compile --output <folder>` anywhere: the compile-time import check must read the data files shipped into that folder, so
it runs the notebook instead of reporting a data file as missing (it used to, and exit 0 hid it). Not under /tmp, which
the confined import can always read, and not under the working directory."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from tests.live_service import write_notebook

ROOT = Path(__file__).resolve().parent.parent
CELL = ("print('IMPORT-RAN')\nTEXT = open('data/words.txt').read().strip()\n"
        "def words() -> list[str]:\n    return TEXT.split(',')\n")


def test_the_import_check_sees_shipped_data_in_an_output_folder_outside_the_cwd_and_tmp(tmp_path):
    src = tmp_path / "src"
    (src / "data").mkdir(parents=True)
    (src / "data" / "words.txt").write_text("a,b")
    notebook = write_notebook(src / "nb.ipynb", CELL)
    elsewhere = Path(tempfile.mkdtemp(prefix="n2a-out-", dir=str(ROOT.parent)))  # beside the repository, outside /tmp
    try:
        elsewhere.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("NOTEBOOK_API_", "PYTEST", "COVERAGE"))}
        env["PYTHONPATH"] = str(ROOT)
        run = subprocess.run([sys.executable, "-W", "ignore", "-m", "backend.cli", "compile", str(notebook), "--output",
                              str(elsewhere / "app"), "--no-resolve-versions"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
        text = run.stdout + run.stderr
        assert run.returncode == 0, text
        assert "IMPORT-RAN" in text, text  # the notebook ran during the check
        assert "NOT verified" not in text and "No such file" not in text, text
    finally:
        shutil.rmtree(elsewhere, ignore_errors=True)
