"""Archived deployments (pushed, digest-pinned entries that aged out of the live history) can be listed, are marked, and
are the rollback targets the live list no longer shows."""
import json

import pytest

from backend.routes import upload

from tests.test_cli import _json_response, _run_cli, fake_dashboard  # noqa: F401  (fixture)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(upload, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(upload, "MAX_DEPLOY_HISTORY_ENTRIES", 3)
    return tmp_path


def _entry(i, pinned=True):
    digest = f"sha256:{i:064x}"
    return {"deployed_at": f"2026-01-{i + 1:02d}T00:00:00+00:00", "tag": f"app:{i}", "pushed": pinned,
            "image_digest": digest if pinned else None, "image_reference": f"r.example/app@{digest}" if pinned else f"app:{i}"}


def _history(**kwargs):
    return upload.deploy_history_endpoint(**{"limit": None, "offset": 0, "format": "json", **kwargs})


def test_default_listing_is_unchanged_and_omits_the_archive(store):
    for i in range(6):
        upload._append_deploy_history_entry(_entry(i))
    out = _history()
    assert [e["tag"] for e in out["entries"]] == ["app:5", "app:4", "app:3"]
    assert "include_archive" not in out and all("archived" not in e for e in out["entries"])


def test_include_archive_lists_older_entries_marked_and_newest_first(store):
    for i in range(6):
        upload._append_deploy_history_entry(_entry(i))
    out = _history(include_archive=True)
    assert [e["tag"] for e in out["entries"]] == [f"app:{i}" for i in range(5, -1, -1)]
    assert [e["archived"] for e in out["entries"]] == [False] * 3 + [True] * 3
    assert out["archived_count"] == 3 and out["include_archive"] is True


def test_rollback_targets_keep_only_restorable_entries_from_both_sides(store):
    for i in range(8):
        upload._append_deploy_history_entry(_entry(i, pinned=i % 2 == 0))
    out = _history(rollback_targets=True)
    assert [e["tag"] for e in out["entries"]] == ["app:6", "app:4", "app:2", "app:0"]
    assert out["entries"][-1]["archived"] is True and out["entries"][-1]["image_digest"] == f"sha256:{0:064x}"


def test_an_archived_entry_is_a_valid_rollback_selection(store):
    for i in range(6):
        upload._append_deploy_history_entry(_entry(i))
    oldest = f"sha256:{0:064x}"
    assert any(e["image_digest"] == oldest for e in upload._read_deploy_history(include_archive=True))
    assert any(e["image_digest"] == oldest for e in _history(rollback_targets=True)["entries"])


def test_duplicate_archive_lines_are_listed_once(store):
    for i in range(5):
        upload._append_deploy_history_entry(_entry(i))
    archive = upload._deploy_history_archive_path()
    archive.write_text(archive.read_text() * 3)
    out = _history(include_archive=True)
    assert [e["tag"] for e in out["entries"]].count("app:0") == 1


def test_filters_still_apply_and_a_corrupt_archive_is_an_error_not_an_empty_list(store):
    from fastapi import HTTPException

    for i in range(6):
        upload._append_deploy_history_entry(_entry(i))
    assert [e["tag"] for e in _history(include_archive=True, tag="app:0")["entries"]] == ["app:0"]
    upload._deploy_history_archive_path().write_text("{not json\n")
    with pytest.raises(HTTPException) as err:
        _history(include_archive=True)
    assert err.value.status_code == 500
    assert len(_history()["entries"]) == 3  # the live list does not depend on the archive


def test_cli_passes_the_options_and_marks_archived_entries(tmp_path, fake_dashboard):  # noqa: F811
    dashboard_url, handler = fake_dashboard
    handler.responses = [_json_response(200, {
        "status": "success", "include_archive": True, "archived_count": 1, "entry_count": 1,
        "entries": [{"deployed_at": "2026-01-01T00:00:00+00:00", "tag": "app:0", "pushed": True, "archived": True,
                     "source_notebook_filename": "nb.ipynb", "image_digest": "sha256:" + "0" * 64}]})]
    proc = _run_cli(["deploy-history", "--dashboard-url", dashboard_url, "--include-archive", "--rollback-targets"], cwd=tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "[archived]" in proc.stdout and "sha256:" + "0" * 64 in proc.stdout and "1 of them archived" in proc.stdout
    assert "include_archive=true" in handler.requests[0] and "rollback_targets=true" in handler.requests[0]
    assert json.loads(json.dumps(handler.requests))  # recorded
