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


# --- idempotent, bounded archive ---------------------------------------------------------------------------------

def _archive_lines(store):
    path = upload._deploy_history_archive_path()
    return path.read_text().splitlines() if path.exists() else []


def _dated(i, pinned=True):
    return {**_entry(i, pinned), "deployed_at": f"2026-01-01T00:00:{i:02d}+00:00"}


def test_repeated_failed_history_writes_do_not_duplicate_archive_records(store, monkeypatch):
    for i in range(5):
        upload._append_deploy_history_entry(_dated(i))
    real = upload._write_json_atomically
    monkeypatch.setattr(upload, "_write_json_atomically", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    for _ in range(3):
        with pytest.raises(OSError):
            upload._append_deploy_history_entry(_dated(5))
    monkeypatch.setattr(upload, "_write_json_atomically", real)
    lines = _archive_lines(store)
    assert len(lines) == len(set(lines))  # the same record was never written twice
    upload._append_deploy_history_entry(_dated(5))  # the retry that finally succeeds
    tags = [e["tag"] for e in upload._read_deploy_history(include_archive=True)]
    assert tags == [f"app:{i}" for i in range(6)] and len(_archive_lines(store)) == len(set(_archive_lines(store)))


def test_recording_the_same_record_twice_is_a_no_op(store):
    for i in range(3):
        upload._append_deploy_history_entry(_dated(i))
    upload._append_deploy_history_entry(_dated(2))
    assert [e["tag"] for e in upload._read_deploy_history()] == ["app:0", "app:1", "app:2"]


def test_a_crash_between_the_archive_and_the_rewrite_loses_nothing(store, monkeypatch):
    for i in range(5):
        upload._append_deploy_history_entry(_dated(i))
    real = upload._write_json_atomically
    monkeypatch.setattr(upload, "_write_json_atomically", lambda *a, **k: (_ for _ in ()).throw(OSError("killed")))
    with pytest.raises(OSError):
        upload._append_deploy_history_entry(_dated(5))
    monkeypatch.setattr(upload, "_write_json_atomically", real)
    assert [e["tag"] for e in upload._read_deploy_history(include_archive=True)] == [f"app:{i}" for i in range(5)]
    upload._append_deploy_history_entry(_dated(5))
    assert len(upload._read_deploy_history(include_archive=True)) == 6


def test_the_archive_is_bounded_and_keeps_the_newest_records(store, monkeypatch):
    monkeypatch.setattr(upload, "MAX_DEPLOY_ARCHIVE_ENTRIES", 4)
    for i in range(30):
        upload._append_deploy_history_entry(_dated(i))
    archived = upload._read_archive_entries(upload._deploy_history_archive_path())
    assert len(archived) == 4 and [e["tag"] for e in archived] == ["app:21", "app:22", "app:23", "app:24"]
    assert [e["tag"] for e in upload._read_deploy_history()][-1] == "app:29"  # the live history is unaffected
    assert not list(store.glob(".*.part"))


def test_concurrent_appends_neither_lose_nor_duplicate_records(store):
    threads = [threading.Thread(target=upload._append_deploy_history_entry, args=(_dated(i),)) for i in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    everything = upload._read_deploy_history(include_archive=True)
    assert sorted(e["tag"] for e in everything) == sorted(f"app:{i}" for i in range(20))


def test_an_unterminated_last_archive_line_is_a_write_in_progress_not_corruption(store):
    for i in range(6):
        upload._append_deploy_history_entry(_dated(i))
    path = upload._deploy_history_archive_path()
    path.write_text(path.read_text() + '{"tag": "half writ')
    assert [e["tag"] for e in upload._read_deploy_history(include_archive=True)][:3] == ["app:0", "app:1", "app:2"]
    path.write_text("{broken}\n" + path.read_text())
    with pytest.raises(upload.DeployHistoryError):
        upload._read_deploy_history(include_archive=True)


def test_an_archive_written_by_the_previous_version_stays_readable(store):
    upload._deploy_history_archive_path().write_text("".join(json.dumps(_dated(i)) + "\n" for i in range(3)))
    upload._append_deploy_history_entry(_dated(9))
    assert [e["tag"] for e in upload._read_deploy_history(include_archive=True)] == ["app:0", "app:1", "app:2", "app:9"]
