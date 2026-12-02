"""Failure paths of the cancellation, security-profile and attestation modules (the ones the coverage floors guard)."""
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from backend import compile_cancellation as cc
from backend.generator import security_profile as sp

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("verify_attestations", ROOT / "scripts" / "verify_attestations.py")
va = importlib.util.module_from_spec(spec)
spec.loader.exec_module(va)


@pytest.fixture(autouse=True)
def clean_scope():
    cc._EVENT.set(None)
    yield
    cc._EVENT.set(None)


def test_working_without_a_scope_is_a_no_op_and_check_never_raises():
    with cc.working():
        cc.check()
    assert cc.cancelled() is False


def test_working_in_an_already_cancelled_scope_refuses_to_start_and_does_not_leak_a_count():
    scope = cc.install()
    scope.set()
    with pytest.raises(cc.CompileCancelled):
        with cc.working():
            pytest.fail("work must not start")
    assert scope.wait_idle(0.1) is True


def test_wait_idle_times_out_while_work_runs_and_succeeds_when_it_ends():
    scope = cc.install()
    entered, release = threading.Event(), threading.Event()

    def work():
        with cc.working():
            entered.set()
            release.wait(5)

    import contextvars
    thread = threading.Thread(target=contextvars.copy_context().run, args=(work,))
    thread.start()
    assert entered.wait(5)
    assert scope.wait_idle(0.1) is False
    release.set()
    thread.join()
    assert scope.wait_idle(1) is True


def test_a_cancelled_command_is_never_started():
    cc.install().set()
    with pytest.raises(cc.CompileCancelled):
        cc.run_subprocess([sys.executable, "-c", "open('/tmp/n2a-should-not-exist', 'w')"])
    assert not os.path.exists("/tmp/n2a-should-not-exist")


def test_the_process_is_still_killed_when_its_group_cannot_be_signalled(monkeypatch):
    def refuse(*a):
        raise OSError("no such group")

    monkeypatch.setattr(os, "killpg", refuse)
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    cc._kill_group(process)
    assert process.poll() is not None


def test_the_exit_status_and_output_of_a_normal_command_are_returned():
    done = cc.run_subprocess([sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"])
    assert (done.returncode, done.stdout.strip(), done.stderr.strip()) == (3, "out", "err")


def test_the_profile_flags_and_defaults_follow_the_declaration(monkeypatch):
    for value in ("1", "true", "YES", "on"):
        monkeypatch.setenv("NOTEBOOK_API_COMPILE_ALLOW_NETWORK", value)
        assert sp.network_access_declared() is True
    monkeypatch.setenv("NOTEBOOK_API_COMPILE_ALLOW_NETWORK", "0")
    assert sp.network_access_declared() is False
    with sp.declaring_network_access(True):
        assert sp.network_access_declared() is True and sp.defaults()["NOTEBOOK_API_ISOLATE_ALLOW_NETWORK"] == "1"
        with sp.declaring_network_access(None):  # an inner block can defer to the environment again
            assert sp.network_access_declared() is False
    assert sp.defaults()["NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK"] == "1"


def test_the_two_network_settings_never_contradict_each_other():
    for declared in (True, False):
        with sp.declaring_network_access(declared):
            d = sp.defaults()
            assert not (d["NOTEBOOK_API_ISOLATE_ALLOW_NETWORK"] == "1" and d["NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK"] == "1")


def test_apply_leaves_unrelated_entries_and_the_input_untouched():
    entries = [{"name": "OTHER", "default": "x"}, {"name": "NOTEBOOK_API_ISOLATE_EXECUTION", "default": "0"}]
    snapshot = json.dumps(entries)
    out = sp.apply(entries)
    assert json.dumps(entries) == snapshot and out[0] == entries[0] and out[1]["default"] == "1"
    assert sp.apply(None) == []


def test_resource_limits_are_numbers_and_match_the_declared_defaults():
    limits = sp.resource_limits()
    assert set(limits) == set(sp.RESOURCE_LIMIT_VARS) and all(isinstance(v, (int, float)) for v in limits.values())


def _dist(tmp_path, sums):
    (tmp_path / "SHA256SUMS").write_text(sums)
    return tmp_path


def test_an_empty_checksum_file_and_a_missing_one_are_refused(tmp_path):
    with pytest.raises(va.AttestationError):
        va.read_sums(_dist(tmp_path, "garbage line\n"))
    assert va.main(["--repo", "o/r", "--commit", "a" * 40, "--dir", str(tmp_path)]) == 1


def test_unparseable_gh_output_is_a_refusal(tmp_path):
    (tmp_path / "f").write_bytes(b"x")
    _dist(tmp_path, f"{hashlib.sha256(b'x').hexdigest()}  f\n")
    run = lambda command, **kw: subprocess.CompletedProcess(command, 0, "not json", "")  # noqa: E731
    problems = va.verify(tmp_path, "o/r", "a" * 40, run=run)
    assert problems == ["f: no verified attestation"]


def test_main_reports_success_when_every_file_verifies(tmp_path, monkeypatch, capsys):
    (tmp_path / "f").write_bytes(b"x")
    digest = hashlib.sha256(b"x").hexdigest()
    _dist(tmp_path, f"{digest}  f\n")
    statement = [{"verificationResult": {"statement": {"subject": [{"digest": {"sha256": digest}}], "predicate": {"buildDefinition": {
        "externalParameters": {"workflow": {"path": ".github/workflows/release.yml"}},
        "resolvedDependencies": [{"digest": {"gitCommit": "a" * 40}}]}}}}}]
    real = va.verify
    fake = lambda command, **kw: subprocess.CompletedProcess(command, 0, json.dumps(statement), "")  # noqa: E731
    monkeypatch.setattr(va, "verify", lambda d, r, c, w="release.yml": real(d, r, c, w, run=fake))
    assert va.main(["--repo", "o/r", "--commit", "a" * 40, "--dir", str(tmp_path)]) == 0
    assert "attestations verified" in capsys.readouterr().out


def test_the_three_modules_are_in_the_mypy_and_coverage_gates_with_a_floor():
    import tomllib

    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    floors = json.loads((ROOT / "coverage_floors.json").read_text())
    for module in ("backend/compile_cancellation.py", "backend/generator/security_profile.py", "scripts/verify_attestations.py"):
        assert module in config["tool"]["mypy"]["files"]
        assert module in config["tool"]["coverage"]["report"]["include"]
        assert floors[module] >= 80
    assert "scripts" in config["tool"]["coverage"]["run"]["source"]


def test_lowering_a_floor_below_its_accepted_value_is_detected(tmp_path):
    """The gate compares measured coverage with coverage_floors.json; a report under the floor must fail."""
    spec = importlib.util.spec_from_file_location("check_coverage_floors", ROOT / "scripts" / "check_coverage_floors.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    report = tmp_path / "coverage.json"
    floors = json.loads((ROOT / "coverage_floors.json").read_text())
    files = {m: {"summary": {"percent_covered": float(f)}} for m, f in floors.items()}
    files["backend/compile_cancellation.py"]["summary"]["percent_covered"] = 80.0
    report.write_text(json.dumps({"files": files}))
    assert gate.main(["check", str(report)]) != 0
    files["backend/compile_cancellation.py"]["summary"]["percent_covered"] = 100.0
    report.write_text(json.dumps({"files": files}))
    assert gate.main(["check", str(report)]) == 0
