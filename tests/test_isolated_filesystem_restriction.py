"""An isolated call can read only an allow-list and write only to temporary space (Landlock)."""
import os
import sys

import pytest

from backend.runtime import isolated_execution as iso
from backend.runtime.isolated_execution import IsolatedExecutionError, run_isolated

pytestmark = pytest.mark.skipif(not iso.landlock_available(), reason="needs Landlock")


@pytest.fixture(autouse=True)
def restricted(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_RESTRICT_READS", "1")


@pytest.fixture
def base(monkeypatch):
    """A directory outside the temporary directories (which an isolated call may write to)."""
    import shutil
    import tempfile
    path = tempfile.mkdtemp(prefix=".restrict-test-", dir=os.path.expanduser("~"))
    from pathlib import Path
    yield Path(os.path.realpath(path))
    shutil.rmtree(path, ignore_errors=True)


def _try(path, mode="r"):
    try:
        with open(path, mode) as handle:
            return handle.read(8) if "r" in mode else handle.write("x")
    except OSError as exc:
        return f"denied:{type(exc).__name__}"


def test_host_files_and_credentials_are_unreachable(base, monkeypatch):
    secret = base / "home" / ".aws" / "credentials"
    secret.parent.mkdir(parents=True)
    secret.write_text("aws_secret_access_key=abc")
    cwd = base / "work"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    assert run_isolated(_try, ("/etc/passwd",), timeout=30).startswith("denied")
    assert run_isolated(_try, (str(secret),), timeout=30).startswith("denied")


def test_python_imports_and_the_working_directory_still_work(base, monkeypatch):
    (base / "data.txt").write_text("hello")
    monkeypatch.chdir(base)

    def work():
        import decimal, json, ssl  # noqa: E401,F401  (standard library plus compiled extensions)
        import pydantic  # noqa: F401
        return open("data.txt").read()

    assert run_isolated(work, timeout=60) == "hello"


def test_writes_outside_the_temporary_directories_are_denied(base, monkeypatch):
    monkeypatch.chdir(base)
    assert run_isolated(_try, (str(base / "new.txt"), "w"), timeout=30).startswith("denied")
    assert run_isolated(_try, ("/tmp/restricted-write-probe", "w"), timeout=30) == 1
    assert not os.path.exists("/tmp/restricted-write-probe")  # allowed during the call, removed when it ends


def test_extra_directories_are_allowed_explicitly(base, monkeypatch):
    data, other = base / "mnt" / "data", base / "mnt" / "other"
    data.mkdir(parents=True)
    other.mkdir()
    (data / "f.txt").write_text("allowed")
    (other / "f.txt").write_text("nope")
    monkeypatch.chdir("/usr")
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_READ_ALLOW", str(data))
    assert run_isolated(_try, (str(data / "f.txt"),), timeout=30) == "allowed"
    assert run_isolated(_try, (str(other / "f.txt"),), timeout=30).startswith("denied")
    assert run_isolated(_try, (str(data / "f.txt"), "w"), timeout=30).startswith("denied")  # read-only


def test_symlinks_and_traversal_cannot_escape(base, monkeypatch):
    (base / "link").symlink_to("/etc/passwd")
    monkeypatch.chdir(base)
    assert run_isolated(_try, (str(base / "link"),), timeout=30).startswith("denied")
    assert run_isolated(_try, (str(base / ".." / ".." / ".." / "etc" / "passwd"),), timeout=30).startswith("denied")


def test_the_restriction_is_off_unless_enabled(monkeypatch):
    monkeypatch.delenv("NOTEBOOK_API_ISOLATE_RESTRICT_READS")
    assert not run_isolated(_try, ("/etc/passwd",), timeout=30).startswith("denied")


def test_an_unsupported_kernel_fails_closed_only_when_hiding_is_required(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    assert iso.restrict_filesystem({"NOTEBOOK_API_ISOLATE_RESTRICT_READS": "1"}) == []
    with pytest.raises(IsolatedExecutionError, match="cannot restrict"):
        iso.restrict_filesystem({"NOTEBOOK_API_ISOLATE_RESTRICT_READS": "1", "NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN": "1"})
