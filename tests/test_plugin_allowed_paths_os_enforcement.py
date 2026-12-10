"""A plugin policy's allowed_paths is enforced by the kernel (Landlock), not only by patching open() in the child."""
import ctypes
import os
import shutil
import subprocess
import tempfile

import pytest

from backend.plugins import plugin_sandbox as ps
from backend.runtime import isolated_execution as ie

pytestmark = pytest.mark.skipif(not ie.landlock_available(), reason="needs Landlock")


@pytest.fixture
def area(monkeypatch):
    base = tempfile.mkdtemp(dir=os.path.expanduser("~"))
    roots = [r for group in ie.readable_roots(os.environ) for r in group]
    if any(os.path.realpath(base).startswith(os.path.realpath(r) + os.sep) for r in roots):
        shutil.rmtree(base)
        pytest.skip("the home directory is inside a default readable root on this host")
    allowed, outside = os.path.join(base, "allowed"), os.path.join(base, "outside")
    os.mkdir(allowed)
    os.mkdir(outside)
    for directory, name in ((allowed, "in.txt"), (outside, "out.txt")):
        with open(os.path.join(directory, name), "w") as handle:
            handle.write("data")
    os.symlink(outside, os.path.join(allowed, "escape"))
    yield allowed, outside
    shutil.rmtree(base, ignore_errors=True)


def _run(allowed, func, **policy):
    sandbox = ps.PluginSandbox()
    sandbox.create("p", ps.SandboxPolicy(timeout_seconds=15, allowed_paths=(allowed,), **policy))
    return sandbox.execute("p", func), sandbox


def _try(action):
    try:
        return action()
    except OSError as exc:
        return f"denied:{exc.errno}"
    except Exception as exc:  # noqa: BLE001
        return f"denied:{type(exc).__name__}"


def test_allowed_files_stay_readable_and_writable(area):
    allowed, _ = area

    def work():
        with open(os.path.join(allowed, "in.txt")) as handle:
            text = handle.read()
        with open(os.path.join(allowed, "new.txt"), "w") as handle:
            handle.write("x")
        return text

    assert _run(allowed, work)[0] == "data"


def test_every_route_to_an_outside_file_is_denied_by_the_os(area):
    allowed, outside = area
    target = os.path.join(outside, "out.txt")

    def attempts():
        def os_open():
            fd = os.open(target, os.O_RDONLY)
            return os.read(fd, 10)

        def ctypes_open():
            return ctypes.CDLL(None, use_errno=True).open(target.encode(), 0)

        def via_subprocess():
            done = subprocess.run(["cat", target], capture_output=True, timeout=10)
            return done.stdout if done.returncode == 0 else f"denied:{done.returncode}"

        return {
            "open": _try(lambda: open(target).read()),
            "os.open": _try(os_open),
            "ctypes": _try(ctypes_open),
            "subprocess": _try(via_subprocess),
            "symlink": _try(lambda: open(os.path.join(allowed, "escape", "out.txt")).read()),
            "write": _try(lambda: open(os.path.join(outside, "w.txt"), "w").write("x")),
            "tmp": _try(lambda: open("/tmp/plugin-escape-probe", "w").write("x")),
        }

    results, _ = _run(allowed, attempts)
    assert all(str(v).startswith("denied") or v == -1 for v in results.values()), results


def test_the_status_reports_the_enforcement_honestly(area, monkeypatch):
    allowed, _ = area
    _, sandbox = _run(allowed, lambda: 1)
    assert sandbox.status("p")["allowed_paths_enforcement"] == "os"
    monkeypatch.setattr(ie, "landlock_available", lambda: False)
    assert sandbox.status("p")["allowed_paths_enforcement"] == "python-only"
    sandbox.create("q", ps.SandboxPolicy())
    assert sandbox.status("q")["allowed_paths_enforcement"] == "none"


def test_confinement_drops_the_temporary_directories_and_cwd_from_the_roots(area):
    allowed, _ = area
    read, write = ie.readable_roots({**os.environ, "NOTEBOOK_API_ISOLATE_CONFINE_TO": allowed})
    assert os.path.realpath(allowed) in write
    assert not {"/tmp", "/var/tmp", "/dev/shm"} & set(read + write)


def test_without_landlock_strict_mode_fails_closed_and_lenient_mode_reports_python_only(area, monkeypatch):
    allowed, _ = area
    env = {"NOTEBOOK_API_ISOLATE_RESTRICT_READS": "1", "NOTEBOOK_API_ISOLATE_CONFINE_TO": allowed}
    monkeypatch.setattr("sys.platform", "win32")  # stands in for a host that cannot enforce Landlock
    assert ie.restrict_filesystem(env) == []  # lenient: nothing enforced (the status then says "python-only")
    with pytest.raises(ie.IsolatedExecutionError):
        ie.restrict_filesystem({**env, "NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN": "1"})
