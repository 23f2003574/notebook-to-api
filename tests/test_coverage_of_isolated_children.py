"""Code that runs in forked isolated children is measured, and the floors only ever rise."""
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

from backend.runtime import isolated_execution as iso

ROOT = Path(__file__).resolve().parent.parent
FLOORS = json.loads((ROOT / "coverage_floors.json").read_text())
PREVIOUS = {  # the floors recorded before this one; a floor is only ever raised
    "backend/auth_metrics.py": 99, "backend/dashboard.py": 92, "backend/dashboard_compile_slots.py": 94,
    "backend/dashboard_keys.py": 93, "backend/dashboard_rate_limit.py": 79, "backend/generator/api_generator.py": 97,
    "backend/generator/docker_generator.py": 98, "backend/generator/kubernetes_generator.py": 97,
    "backend/generator/sbom_generator.py": 99, "backend/runtime/execution_limits.py": 97,
    "backend/runtime/isolated_execution.py": 66, "backend/serve.py": 94,
}


def test_no_floor_was_lowered_or_dropped():
    assert set(PREVIOUS) <= set(FLOORS)
    assert [p for p, v in PREVIOUS.items() if FLOORS[p] < v] == []
    assert FLOORS["backend/runtime/isolated_execution.py"] >= 69


def test_lines_executed_only_in_a_forked_child_appear_in_the_coverage_data(tmp_path):
    """Run an isolated-execution test under the repository's own coverage configuration, as CI does."""
    env = {**os.environ, "COVERAGE_FILE": str(tmp_path / ".coverage")}
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--cov", "--cov-fail-under=0", "--cov-report=",
         f"--cov-report=json:{tmp_path / 'c.json'}", "tests/test_isolated_worker.py"],
        cwd=ROOT, env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout[-800:]
    report = json.loads((tmp_path / "c.json").read_text())["files"]["backend/runtime/isolated_execution.py"]
    source = (ROOT / "backend/runtime/isolated_execution.py").read_text().splitlines()
    sweep = next(i for i, line in enumerate(source, 1) if "os.closerange(start, fd)" in line)  # runs only in the child
    assert sweep in report["executed_lines"]


def test_without_coverage_loaded_nothing_extra_is_kept_open(monkeypatch):
    monkeypatch.delitem(sys.modules, "coverage", raising=False)
    assert iso._coverage_descriptors() == []


def test_only_coverage_data_files_are_kept_while_measuring(tmp_path):
    handle = open(tmp_path / ".coverage.test", "w")
    other = open(tmp_path / "notes.txt", "w")
    try:
        import coverage  # noqa: F401 - the module's presence is what enables the sweep exemption
        kept = iso._coverage_descriptors()
        assert handle.fileno() in kept and other.fileno() not in kept
    finally:
        handle.close()
        other.close()


def test_a_worker_saves_coverage_before_its_abrupt_exit(monkeypatch):
    saved = []

    class Current:
        def stop(self):
            saved.append("stop")

        def save(self):
            saved.append("save")

    import types

    fake = types.SimpleNamespace(Coverage=types.SimpleNamespace(current=lambda: Current()))
    monkeypatch.setitem(sys.modules, "coverage", fake)
    assert iso._save_coverage() is True and saved == ["stop", "save"]
    fake.Coverage.current = lambda: None
    assert iso._save_coverage() is False
    monkeypatch.delitem(sys.modules, "coverage")
    assert iso._save_coverage() is False


def test_saving_coverage_never_raises_into_the_worker(monkeypatch):
    import types

    def boom():
        raise RuntimeError("data file locked")

    monkeypatch.setitem(sys.modules, "coverage", types.SimpleNamespace(Coverage=types.SimpleNamespace(current=boom)))
    assert iso._save_coverage() is False


def test_a_child_whose_isolation_cannot_be_set_up_never_runs_the_code(tmp_path, monkeypatch):
    marker = tmp_path / "ran"

    def refuse():
        raise iso.IsolatedExecutionError("cannot hide the service storage")

    monkeypatch.setattr(iso, "hide_protected_paths", refuse)

    def user_code():
        marker.write_text("ran")
        return 1

    with __import__("pytest").raises(iso.IsolatedExecutionError, match="cannot hide"):
        iso.run_isolated(user_code, timeout=20)
    assert not marker.exists()
