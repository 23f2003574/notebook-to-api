"""DELETE /deploy/history runs under the history locks, keeps the schema version, and leaves the rollback archive alone
unless asked to purge it."""
import json
import threading

import pytest
from fastapi import HTTPException

from backend.routes import upload


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(upload, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(upload, "MAX_DEPLOY_HISTORY_ENTRIES", 3)
    return tmp_path


def _entry(i, tag="app"):
    digest = f"sha256:{i:064x}"
    return {"tag": f"{tag}:{i}", "image_digest": digest, "image_reference": f"r.example/app@{digest}", "deployed_at": f"2026-01-{i + 1:02d}T00:00:00+00:00"}


def _fill(n=8):
    for i in range(n):
        upload._append_deploy_history_entry(_entry(i))


def _clear(**kw):
    return upload.clear_deploy_history.__wrapped__(**kw) if hasattr(upload.clear_deploy_history, "__wrapped__") else upload.clear_deploy_history(**kw)


def test_an_ordinary_clear_keeps_the_schema_version_and_leaves_the_archive(store):
    _fill()
    out = _clear(tag="app:7")
    assert out["deleted_count"] == 1 and out["archive_retained"] == 5 and "archive_deleted_count" not in out
    data = json.loads((store / ".deploy_history.json").read_text())
    assert data["version"] == upload.DEPLOY_HISTORY_VERSION and [e["tag"] for e in data["entries"]] == ["app:5", "app:6"]
    assert len(upload._read_deploy_history(include_archive=True)) == 7  # archived targets still resolve for rollback


def test_clearing_everything_without_the_purge_flag_keeps_archived_rollback_targets(store):
    _fill()
    out = _clear()
    assert out["deleted_count"] == 3 and out["archive_retained"] == 5
    assert not (store / ".deploy_history.json").exists()
    assert [e["tag"] for e in upload._read_deploy_history(include_archive=True)] == [f"app:{i}" for i in range(5)]


def test_purging_the_archive_removes_the_matching_records_as_rollback_targets(store):
    _fill()
    out = _clear(tag="app:0", purge_archive=True)
    assert out["deleted_count"] == 0 and out["archive_deleted_count"] == 1 and out["archive_retained"] == 4
    tags = [e["tag"] for e in upload._read_deploy_history(include_archive=True)]
    assert "app:0" not in tags and len(tags) == 7
    gone = f"sha256:{0:064x}"
    assert all(e["image_digest"] != gone for e in upload._read_deploy_history(include_archive=True))
    full = _clear(purge_archive=True)
    assert full["archive_deleted_count"] == 4 and not (store / ".deploy_history_archive.jsonl").exists()
    assert upload._read_deploy_history(include_archive=True) == []


def test_a_dry_run_changes_nothing_even_with_the_purge_flag(store):
    _fill()
    before = [e["tag"] for e in upload._read_deploy_history(include_archive=True)]
    out = _clear(dry_run=True, purge_archive=True)
    assert out["deleted_count"] == 3 and out["archive_deleted_count"] == 5
    assert [e["tag"] for e in upload._read_deploy_history(include_archive=True)] == before


def test_a_deploy_landing_during_a_clear_is_never_lost(store):
    _fill(4)
    errors = []

    def deploys():
        try:
            for i in range(100, 140):
                upload._append_deploy_history_entry(_entry(i, "late"))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=deploys)
    thread.start()
    cleared = 0
    while thread.is_alive():
        cleared += _clear(tag="never-matches")["deleted_count"]  # a full read-modify-write cycle racing the appends
    thread.join()
    assert not errors and cleared == 0
    tags = {e["tag"] for e in upload._read_deploy_history(include_archive=True)}
    assert {f"late:{i}" for i in range(100, 140)} <= tags  # nothing appended meanwhile was dropped


def test_clear_waits_for_the_history_lock(store):
    _fill()
    done = threading.Event()
    with upload._DEPLOY_HISTORY_LOCK:
        thread = threading.Thread(target=lambda: (_clear(), done.set()))
        thread.start()
        assert not done.wait(0.3)  # blocked while an append (or any writer) holds the lock
    thread.join(10)
    assert done.is_set()


def test_a_failed_rewrite_leaves_the_history_whole(store, monkeypatch):
    _fill()
    before = (store / ".deploy_history.json").read_text()

    def boom(path, payload):
        raise OSError("disk full")

    monkeypatch.setattr(upload, "_write_json_atomically", boom)
    with pytest.raises(OSError):
        _clear(tag="app:7")
    assert (store / ".deploy_history.json").read_text() == before


def test_purging_an_unreadable_archive_is_refused_but_an_ordinary_clear_still_works(store):
    _fill()
    (store / ".deploy_history_archive.jsonl").write_text("not json\n")
    with pytest.raises(HTTPException) as err:
        _clear(purge_archive=True)
    assert err.value.status_code == 500
    assert _clear(tag="app:7")["deleted_count"] == 1
