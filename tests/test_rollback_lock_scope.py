"""Registry and cluster calls of a rollback run outside COMPILE_LOCK; the target is re-checked under the lock."""
import threading
import time

import pytest
from fastapi import HTTPException

from backend import compiler
from backend.routes import upload

DIGEST = "sha256:" + "a" * 64
REF = f"registry.example.com/app@{DIGEST}"
BODY = {"image_digest": DIGEST, "confirm": True}


@pytest.fixture
def world(tmp_path, monkeypatch):
    (tmp_path / "kubernetes.yaml").write_text("image: current\n")
    history = [{"image_digest": DIGEST, "image_reference": REF, "tag": "app:1"}]
    monkeypatch.setenv("NOTEBOOK_API_K8S_ROLLBACK_TARGETS", "-/prod/app")
    monkeypatch.setattr(upload, "GENERATED_DIR", str(tmp_path))
    monkeypatch.setattr(upload, "_read_deploy_history", lambda include_archive=False: list(history))
    monkeypatch.setattr(upload, "_append_deploy_history_entry", lambda e: history.append(e))
    monkeypatch.setattr(upload, "_dashboard_package_name", lambda d: "app")
    monkeypatch.setattr(compiler, "read_notebook_env_vars", lambda p: [])
    monkeypatch.setattr(compiler, "refresh_generated_files_sha256", lambda p: None)
    return tmp_path, history


def _docker(returncode=0, gate=None, entered=None):
    def run(args, cwd):
        if entered:
            entered.set()
        if gate:
            assert gate.wait(10)
        return type("R", (), {"returncode": returncode, "stdout": "", "stderr": "unreachable"})()
    return run


def test_a_slow_registry_check_does_not_block_a_compile(world, monkeypatch):
    gate, entered = threading.Event(), threading.Event()
    monkeypatch.setattr(upload, "_run_docker_command", _docker(gate=gate, entered=entered))
    worker = threading.Thread(target=upload._rollback_deployment, args=(dict(BODY),))
    worker.start()
    assert entered.wait(10)
    assert upload.COMPILE_LOCK.acquire(timeout=2), "the registry check holds the compile lock"
    upload.COMPILE_LOCK.release()
    gate.set()
    worker.join(10)
    assert not worker.is_alive()


def test_locks_are_released_after_a_registry_failure_or_timeout(world, monkeypatch):
    monkeypatch.setattr(upload, "_run_docker_command", _docker(returncode=1))
    with pytest.raises(HTTPException) as err:
        upload._rollback_deployment(dict(BODY))
    assert err.value.status_code == 409

    def timeout(args, cwd):
        raise HTTPException(status_code=504, detail="timed out")

    monkeypatch.setattr(upload, "_run_docker_command", timeout)
    with pytest.raises(HTTPException):
        upload._rollback_deployment(dict(BODY))
    for lock in (upload.COMPILE_LOCK, upload._ROLLBACK_LOCK):
        assert lock.acquire(timeout=1)
        lock.release()


def test_concurrent_rollbacks_never_overlap_on_the_cluster(world, monkeypatch):
    monkeypatch.setattr(upload, "_run_docker_command", _docker())
    active, peak, lock = [0], [0], threading.Lock()

    def kubectl(args, cwd, timeout=None):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
        return type("R", (), {"returncode": 0, "stdout": "app", "stderr": ""})()

    monkeypatch.setattr(upload, "_run_kubectl", kubectl)
    body = {**BODY, "cluster": {"namespace": "prod", "deployment": "app"}}
    threads = [threading.Thread(target=upload._rollback_deployment, args=(dict(body),)) for _ in range(4)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert peak[0] == 1


def test_a_target_that_vanishes_during_the_check_is_rejected_and_nothing_is_written(world, monkeypatch):
    path, history = world

    def remove_target(args, cwd):
        history.clear()  # the history changed while the registry was being asked
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(upload, "_run_docker_command", remove_target)
    with pytest.raises(HTTPException) as err:
        upload._rollback_deployment(dict(BODY))
    assert err.value.status_code == 404
    assert (path / "kubernetes.yaml").read_text() == "image: current\n"


def test_a_target_whose_reference_changed_is_rejected_under_the_lock(world, monkeypatch):
    path, history = world

    def swap_reference(args, cwd):
        history[0] = {**history[0], "image_reference": f"other.example.com/app@{DIGEST}"}
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(upload, "_run_docker_command", swap_reference)
    with pytest.raises(HTTPException) as err:
        upload._rollback_deployment(dict(BODY))
    assert err.value.status_code == 409 and (path / "kubernetes.yaml").read_text() == "image: current\n"
