"""A served app's working directory is read-only, yet notebooks write there at import (to_csv("submission.csv"), CatBoost's
catboost_info folder): those writes land in a private scratch folder, shipped data files stay readable, and nothing is
left in the working directory."""
import json
import os
import subprocess
import sys
from pathlib import Path

from tests.live_service import write_notebook

ROOT = Path(__file__).resolve().parent.parent  # read-only inside the sandbox, like a deployed app's working directory

CELLS = (
    "import os\nimport pathlib\n"
    "os.makedirs('catboost_info', exist_ok=True)\n"
    "pathlib.Path('submission.csv').write_text('a,b\\n1,2\\n')\n"
    "WRITTEN = sorted(n for n in os.listdir('.') if n in ('catboost_info', 'submission.csv'))\n"
    "SHIPPED = open('data.txt').read().strip()\n",
    "def seen() -> dict:\n    return {'written': WRITTEN, 'shipped': SHIPPED}\n",
)


def _call(app_dir, package, cwd):
    probe = (
        "import json\nfrom fastapi.testclient import TestClient\n"
        f"from {package}.app import app\n"
        "with TestClient(app) as c:\n"
        "    r = c.post('/seen', json={}, headers={'X-API-Key': 'notebook-to-api-dev-key'})\n"
        "    print(json.dumps([r.status_code, r.json()]))\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEBOOK_API_")}
    env.update(NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS="0", PYTHONPATH=os.pathsep.join([str(ROOT), str(app_dir)]))
    run = subprocess.run([sys.executable, "-W", "ignore", "-c", probe], cwd=cwd, env=env, capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stdout + run.stderr
    return json.loads(run.stdout.strip().splitlines()[-1])


def test_relative_writes_at_import_land_in_scratch_while_shipped_files_stay_readable(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("scratch_cwd")
    for folder in (tmp_path, *tmp_path.parents):  # readable by the unprivileged user a root-run call drops to
        if folder.stat().st_uid == os.getuid() and folder != Path("/"):
            folder.chmod(0o755)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "data.txt").write_text("shipped")
    notebook = write_notebook(tmp_path / "src" / "nb.ipynb", *CELLS)
    compile_script = (f"import sys; sys.path.insert(0, {str(ROOT)!r}); from backend.compiler import compile_notebook; "
                      f"compile_notebook({str(notebook)!r}, {str(tmp_path / 'app_dir' / 'served')!r})")
    compiled = subprocess.run([sys.executable, "-c", compile_script], cwd=str(ROOT), capture_output=True, text=True, timeout=300)
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    before = sorted(os.listdir(ROOT))
    status, body = _call(tmp_path / "app_dir", "served", cwd=str(ROOT))
    assert status == 200 and body["result"] == {"written": ["catboost_info", "submission.csv"], "shipped": "shipped"}, body
    assert sorted(os.listdir(ROOT)) == before  # nothing was written into the working directory


def test_the_scratch_folder_is_removed_when_the_import_ends_even_without_isolation(tmp_path):
    notebook = write_notebook(tmp_path / "nb.ipynb", "import pathlib\npathlib.Path('submission.csv').write_text('x')\n", "def f() -> int:\n    return 1\n")
    compile_script = (f"import sys; sys.path.insert(0, {str(ROOT)!r}); from backend.compiler import compile_notebook; "
                      f"compile_notebook({str(notebook)!r}, {str(tmp_path / 'app_dir' / 'served')!r})")
    assert subprocess.run([sys.executable, "-c", compile_script], cwd=str(ROOT), capture_output=True, timeout=300).returncode == 0
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEBOOK_API_")}
    env.update(NOTEBOOK_API_ISOLATE_EXECUTION="0", NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS="0", TMPDIR=str(scratch),
               PYTHONPATH=os.pathsep.join([str(ROOT), str(tmp_path / "app_dir")]))
    run = subprocess.run([sys.executable, "-W", "ignore", "-c", "import served.app"], cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stdout + run.stderr
    assert [p.name for p in scratch.iterdir() if p.name.startswith("n2a-cwd-")] == []
    assert not (ROOT / "submission.csv").exists()
