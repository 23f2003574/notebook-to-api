"""Deploy history keeps every rollback target, refuses to treat a corrupt file as empty, survives interrupted
writes and concurrent appends, and reads files written before the schema version."""
import json
import threading

import pytest
from fastapi import HTTPException

from backend.routes import upload


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(upload, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(upload, "MAX_DEPLOY_HISTORY_ENTRIES", 5)
    return tmp_path


def _entry(i, pinned=True):
    digest = f"sha256:{i:064x}"
    return {"tag": f"app:{i}", "image_digest": digest if pinned else None,
            "image_reference": f"r.example/app@{digest}" if pinned else f"app:{i}"}


def test_more_than_the_cap_stay_addressable_for_rollback(store):
    for i in range(60):
        upload._append_deploy_history_entry(_entry(i))
    live = upload._read_deploy_history()
    assert len(live) == 5 and live[-1]["tag"] == "app:59"
    everything = upload._read_deploy_history(include_archive=True)
    assert [e["tag"] for e in everything] == [f"app:{i}" for i in range(60)]
    oldest = f"sha256:{0:064x}"
    assert any(e["image_digest"] == oldest for e in everything)


def test_unpinned_entries_age_out_but_pinned_ones_never_do(store):
    for i in range(12):
        upload._append_deploy_history_entry(_entry(i, pinned=i % 2 == 0))
    tags = [e["tag"] for e in upload._read_deploy_history(include_archive=True)]
    assert all(f"app:{i}" in tags for i in range(0, 12, 2))
    assert "app:1" not in tags  # an unpinned entry cannot be rolled back to and ages out


def test_a_corrupt_history_is_an_error_and_is_left_untouched(store):
    path = upload._deploy_history_path()
    path.write_text("{not json")
    with pytest.raises(upload.DeployHistoryError):
        upload._read_deploy_history()
    with pytest.raises(upload.DeployHistoryError):
        upload._append_deploy_history_entry(_entry(1))
    assert path.read_text() == "{not json"
    path.write_text(json.dumps({"entries": "nope"}))
    with pytest.raises(upload.DeployHistoryError, match="expected shape"):
        upload._read_deploy_history()
    with pytest.raises(HTTPException) as err:
        upload._deploy_history_or_http()
    assert err.value.status_code == 500 and "deploy history" in err.value.detail


def test_a_missing_file_is_an_empty_history(store):
    assert upload._read_deploy_history() == []


def test_an_interrupted_write_keeps_the_last_valid_history(store, monkeypatch):
    upload._append_deploy_history_entry(_entry(1))
    before = upload._deploy_history_path().read_bytes()

    def boom(src, dst):
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(upload.os, "replace", boom)
        with pytest.raises(OSError):
            upload._append_deploy_history_entry(_entry(2))
    assert upload._deploy_history_path().read_bytes() == before
    assert not list(store.glob(".*.part"))


def test_concurrent_appends_lose_nothing(store, monkeypatch):
    monkeypatch.setattr(upload, "MAX_DEPLOY_HISTORY_ENTRIES", 1000)
    threads = [threading.Thread(target=upload._append_deploy_history_entry, args=(_entry(i),)) for i in range(40)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(e["tag"] for e in upload._read_deploy_history()) == sorted(f"app:{i}" for i in range(40))


def test_a_file_written_before_the_schema_version_is_read_and_upgraded(store):
    upload._deploy_history_path().write_text(json.dumps({"entries": [_entry(1), _entry(2)]}))
    assert [e["tag"] for e in upload._read_deploy_history()] == ["app:1", "app:2"]
    upload._append_deploy_history_entry(_entry(3))
    saved = json.loads(upload._deploy_history_path().read_text())
    assert saved["version"] == upload.DEPLOY_HISTORY_VERSION and len(saved["entries"]) == 3


def test_rollback_resolves_an_archived_digest_and_reports_corruption(store, monkeypatch):
    for i in range(30):
        upload._append_deploy_history_entry(_entry(i))
    monkeypatch.setattr(upload, "GENERATED_DIR", str(store))
    (store / "kubernetes.yaml").write_text("image: x\n")
    monkeypatch.setattr(upload, "_dashboard_package_name", lambda d: "app")
    monkeypatch.setattr(upload, "_run_docker_command", lambda a, c: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})())
    from backend import compiler
    monkeypatch.setattr(compiler, "read_notebook_env_vars", lambda p: [])
    monkeypatch.setattr(compiler, "refresh_generated_files_sha256", lambda p: None)
    out = upload._rollback_deployment({"image_digest": f"sha256:{3:064x}", "confirm": True})
    assert out["kubernetes_manifest_image"].endswith(f"sha256:{3:064x}")
    upload._deploy_history_path().write_text("garbage")
    with pytest.raises(HTTPException) as err:
        upload._rollback_deployment({"image_digest": f"sha256:{3:064x}", "confirm": True})
    assert err.value.status_code == 409 and "Nothing was changed" in err.value.detail
