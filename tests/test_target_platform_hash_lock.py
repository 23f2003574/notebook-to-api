"""The hash lock describes the image's Python and platform, not the machine that ran the compile."""
import json
import subprocess

import pytest

from backend import compile_cancellation, compiler
from backend.compiler import VersionResolutionError, target_environment


def _capture(monkeypatch, returncode=0, stderr=""):
    seen = {}

    def fake(command, timeout=None, **kw):
        seen["command"] = list(command)
        report = command[command.index("--report") + 1]
        with open(report, "w") as f:
            json.dump({"install": [{"metadata": {"name": "Tabulate", "version": "0.9.0"},
                                    "download_info": {"archive_info": {"hashes": {"sha256": "a" * 64}}}}]}, f)
        return subprocess.CompletedProcess(command, returncode, "", stderr)

    monkeypatch.setattr(compile_cancellation, "run_subprocess", fake)
    return seen


def test_the_resolver_receives_the_target_python_platform_architecture_and_abi(monkeypatch):
    seen = _capture(monkeypatch)
    compiler.pip_hash_resolver(["tabulate==0.9.0"], target=target_environment("linux/arm64", "3.11"))
    command = seen["command"]
    assert command[command.index("--python-version") + 1] == "3.11"
    assert command[command.index("--abi") + 1] == "cp311" and command[command.index("--implementation") + 1] == "cp"
    platforms = [command[i + 1] for i, a in enumerate(command) if a == "--platform"]
    assert platforms and all(p.endswith("_aarch64") for p in platforms) and "manylinux_2_28_aarch64" in platforms
    assert "--only-binary=:all:" in command and "--target" in command


def test_amd64_resolves_for_x86_64_wheels(monkeypatch):
    seen = _capture(monkeypatch)
    compiler.pip_hash_resolver(["tabulate==0.9.0"], target=target_environment("linux/amd64"))
    assert all(a.endswith("_x86_64") for i, a in enumerate(seen["command"]) if i and seen["command"][i - 1] == "--platform")


def test_without_a_target_pip_resolves_for_the_running_interpreter(monkeypatch):
    seen = _capture(monkeypatch)
    compiler.pip_hash_resolver(["tabulate==0.9.0"])
    assert "--platform" not in seen["command"] and "--python-version" not in seen["command"]


def test_a_library_without_a_wheel_for_the_target_is_an_explicit_error_not_a_host_fallback(monkeypatch):
    _capture(monkeypatch, returncode=1, stderr="ERROR: No matching distribution found for foo==1")
    with pytest.raises(VersionResolutionError, match=r"linux/arm64.*no wheel|cannot resolve a hash lock for linux/arm64"):
        compiler.pip_hash_resolver(["foo==1"], target=target_environment("linux/arm64"))


def test_unsupported_platforms_are_refused():
    for bad in ("windows/amd64", "linux/riscv64", "darwin/arm64"):
        with pytest.raises(VersionResolutionError, match="unsupported target platform"):
            target_environment(bad)


def test_the_default_target_is_linux_on_the_hosts_architecture_and_not_explicit():
    target = target_environment()
    assert target.docker_platform.startswith("linux/") and target.explicit is False
    assert target.as_dict()["resolved_for"] == "compiling host's architecture"


def test_lock_dockerfile_and_metadata_name_the_same_target(tmp_path):
    (tmp_path / "requirements.txt").write_text("tabulate==0.9.0\n")
    (tmp_path / "Dockerfile").write_text("FROM python:3.11-slim\nRUN pip install --no-cache-dir -r requirements.txt\n")
    (tmp_path / compiler.COMPILE_METADATA_FILENAME).write_text("{}")
    target = target_environment("linux/arm64", "3.11")
    compiler.lock_requirements_with_hashes(str(tmp_path / "requirements.txt"),
                                           resolver=lambda reqs, target=None: [("tabulate", "0.9.0", "a" * 64)], target=target)
    compiler.require_hashes_in_dockerfile(str(tmp_path / "Dockerfile"), target=target)
    compiler.refresh_dependency_lock_metadata(str(tmp_path), target)
    assert "linux/arm64, Python 3.11" in (tmp_path / "requirements.txt").read_text()
    assert "FROM --platform=linux/arm64 python:3.11-slim" in (tmp_path / "Dockerfile").read_text()
    lock = json.loads((tmp_path / compiler.COMPILE_METADATA_FILENAME).read_text())["dependency_lock"]
    assert lock["state"] == "hash_locked" and lock["target"]["platform"] == "linux/arm64" and lock["target"]["abi"] == "cp311"


def test_a_hostless_target_leaves_the_dockerfile_platform_alone(tmp_path):
    (tmp_path / "Dockerfile").write_text("FROM python:3.11-slim\nRUN pip install --no-cache-dir -r requirements.txt\n")
    compiler.require_hashes_in_dockerfile(str(tmp_path / "Dockerfile"), target=target_environment())
    assert "--platform" not in (tmp_path / "Dockerfile").read_text()


def test_the_cli_exposes_the_flag():
    import backend.cli as cli

    assert "--target-platform" in open(cli.__file__).read()
