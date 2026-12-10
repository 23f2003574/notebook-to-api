"""POST /api/deploy/rollback points kubernetes.yaml back at a digest a previous push recorded."""
import threading

import pytest
from fastapi import HTTPException

from backend import compiler
from backend.dashboard import required_scope
from backend.routes import upload

OLD = "sha256:" + "a" * 64
NEW = "sha256:" + "b" * 64
REF_OLD = f"registry.example.com/app@{OLD}"
REF_NEW = f"registry.example.com/app@{NEW}"


@pytest.fixture
def world(tmp_path, monkeypatch):
    (tmp_path / "kubernetes.yaml").write_text("image: current\n")
    history = [
        {"image_digest": OLD, "image_reference": REF_OLD, "tag": "app:1", "image_id": "sha256:" + "1" * 64},
        {"image_digest": NEW, "image_reference": REF_NEW, "tag": "app:2"},
        {"image_digest": None, "image_reference": "app:3", "tag": "app:3"},
    ]
    written, docker = [], []
    monkeypatch.setattr(upload, "GENERATED_DIR", str(tmp_path))
    monkeypatch.setattr(upload, "_read_deploy_history", lambda include_archive=False: list(history))
    monkeypatch.setattr(upload, "_append_deploy_history_entry", lambda e: (history.append(e), written.append(e)))
    monkeypatch.setattr(upload, "_dashboard_package_name", lambda d: "app")
    monkeypatch.setattr(compiler, "read_notebook_env_vars", lambda p: [])
    monkeypatch.setattr(compiler, "refresh_generated_files_sha256", lambda p: None)
    available = {"ok": True}

    def fake(args, cwd):
        docker.append(args)
        return type("R", (), {"returncode": 0 if available["ok"] else 1, "stdout": "", "stderr": "manifest unknown"})()

    monkeypatch.setattr(upload, "_run_docker_command", fake)
    return tmp_path, history, written, docker, available


def test_a_confirmed_rollback_pins_the_recorded_digest_and_is_recorded(world):
    path, history, written, docker, _ = world
    out = upload._rollback_deployment({"image_digest": OLD, "confirm": True})
    assert out["kubernetes_manifest_image"] == REF_OLD and out["rolled_back_from"] == "app:3"
    assert f"image: {REF_OLD}" in (path / "kubernetes.yaml").read_text()
    assert written[0]["image_digest"] == OLD and written[0]["rolled_back_from"] == "app:3"
    assert docker == [["docker", "manifest", "inspect", REF_OLD]]


def test_it_needs_confirmation_a_valid_digest_and_a_recorded_one(world):
    path, *_ = world
    before = (path / "kubernetes.yaml").read_text()
    for body, status in (({"image_digest": OLD}, 400), ({"image_digest": "latest", "confirm": True}, 422),
                         ({"image_digest": "sha256:" + "c" * 64, "confirm": True}, 404), (None, 422)):
        with pytest.raises(HTTPException) as err:
            upload._rollback_deployment(body)
        assert err.value.status_code == status
    assert (path / "kubernetes.yaml").read_text() == before


def test_a_missing_image_changes_nothing(world):
    path, history, written, _, available = world
    available["ok"] = False
    with pytest.raises(HTTPException) as err:
        upload._rollback_deployment({"image_digest": OLD, "confirm": True})
    assert err.value.status_code == 409 and "can no longer be found" in err.value.detail
    assert (path / "kubernetes.yaml").read_text() == "image: current\n" and written == []


def test_concurrent_rollbacks_are_serialised(world):
    path, *_ = world
    errors = []

    def go(digest):
        try:
            upload._rollback_deployment({"image_digest": digest, "confirm": True})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=go, args=(d,)) for d in (OLD, NEW) * 3]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    assert (path / "kubernetes.yaml").read_text().strip() in (f"image: {REF_OLD}", f"image: {REF_NEW}") or REF_OLD in (path / "kubernetes.yaml").read_text() or REF_NEW in (path / "kubernetes.yaml").read_text()


def test_only_admin_keys_may_roll_back():
    assert required_scope("POST", "/api/deploy/rollback") == "admin"


def test_a_failure_while_writing_the_manifest_restores_the_previous_one(world, monkeypatch):
    path, history, written, docker, _ = world
    before = (path / "kubernetes.yaml").read_bytes()
    calls = []

    def torn(manifest, *a, **k):
        open(manifest, "w").write("image: half-writ")  # a torn write, then the failure
        raise OSError("disk full")

    monkeypatch.setattr(upload, "generate_kubernetes_manifest", torn)
    monkeypatch.setattr(compiler, "refresh_generated_files_sha256", lambda p: calls.append(p))
    with pytest.raises(HTTPException) as err:
        upload._rollback_deployment({"image_digest": OLD, "confirm": True})
    assert err.value.status_code == 500 and "restored" in err.value.detail and "OSError" in err.value.detail
    assert (path / "kubernetes.yaml").read_bytes() == before
    assert written == [] and len(calls) == 1  # no history entry was recorded; hashes re-synced to the restored file


def test_a_failure_refreshing_hashes_also_restores_the_manifest(world, monkeypatch):
    path, _, written, *_ = world
    before = (path / "kubernetes.yaml").read_bytes()
    state = {"n": 0}

    def flaky(p):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("hash failure")

    monkeypatch.setattr(compiler, "refresh_generated_files_sha256", flaky)
    with pytest.raises(HTTPException, match="restored"):
        upload._rollback_deployment({"image_digest": OLD, "confirm": True})
    assert (path / "kubernetes.yaml").read_bytes() == before and written == []
