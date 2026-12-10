"""Runtime state never lives in the repository: nothing under data/ is tracked, it is ignored, and the suite writes elsewhere."""
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
RUNTIME_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm", ".initialized")

pytestmark = pytest.mark.invariant


def _tracked():
    done = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True)
    if done.returncode != 0:
        pytest.skip("not a git checkout")
    return done.stdout.splitlines()


def test_no_runtime_database_or_lock_file_is_tracked():
    offenders = [p for p in _tracked() if p.startswith("data/") or p.endswith(RUNTIME_SUFFIXES)]
    assert not offenders, f"runtime state must not be committed: {offenders}"


def test_the_data_directory_is_ignored():
    _tracked()
    done = subprocess.run(["git", "check-ignore", "data/dashboard_keys.db", "data/compile-slots/slot-0.lock"], cwd=ROOT,
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_the_suite_points_every_service_store_outside_the_repository():
    from backend.runtime.isolated_execution import _service_paths

    keys_db, _, slots = _service_paths(os.environ)  # derived from the governance database's directory unless set explicitly
    for value in (os.environ["NOTEBOOK2API_GOVERNANCE_DATABASE_PATH"], keys_db, slots):
        assert ROOT not in Path(value).resolve().parents, f"a service store points into the repository: {value}"


def test_opening_the_key_store_leaves_the_repository_untouched():
    from backend import dashboard_keys

    before = sorted(p.as_posix() for p in (ROOT / "data").rglob("*")) if (ROOT / "data").exists() else []
    dashboard_keys._connect(create=True).close()
    after = sorted(p.as_posix() for p in (ROOT / "data").rglob("*")) if (ROOT / "data").exists() else []
    assert before == after
    assert dashboard_keys.database_path().exists() and ROOT not in dashboard_keys.database_path().resolve().parents
