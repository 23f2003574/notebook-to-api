"""Deployment history pages with a stable cursor: no entry repeats or is skipped when deploys arrive or age out between
requests, a page is bounded, and a bad or mixed-up cursor is a 400."""
import base64
import json

import pytest
from fastapi import HTTPException

from backend.routes import upload

from tests.test_cli import _json_response, _run_cli, fake_dashboard  # noqa: F401  (fixture)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(upload, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(upload, "MAX_DEPLOY_HISTORY_ENTRIES", 50)
    return tmp_path


def _entry(i):
    digest = f"sha256:{i:064x}"
    return {"deployed_at": f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}+00:00", "tag": f"app:{i}", "pushed": True,
            "image_digest": digest, "image_reference": f"r.example/app@{digest}"}


def _page(**kwargs):
    return upload.deploy_history_endpoint(**{"limit": None, "offset": 0, "format": "json", **kwargs})


def _fill(n):
    for i in range(n):
        upload._append_deploy_history_entry(_entry(i))


def test_pages_cover_every_entry_once_newest_first(store):
    _fill(25)
    seen, cursor = [], None
    for _ in range(10):
        out = _page(limit=10, cursor=cursor)
        seen += [e["tag"] for e in out["entries"]]
        cursor = out["next_cursor"]
        if cursor is None:
            break
    assert seen == [f"app:{i}" for i in range(24, -1, -1)]


def test_the_last_page_and_an_unpaged_listing_have_no_next_cursor(store):
    _fill(5)
    assert _page(limit=5)["next_cursor"] is None
    assert "next_cursor" not in _page()
    assert _page(limit=2)["next_cursor"] is not None


def test_a_new_deploy_between_pages_does_not_shift_the_next_page(store):
    _fill(6)
    first = _page(limit=3)
    upload._append_deploy_history_entry(_entry(40))  # offset paging would now repeat app:3
    second = _page(limit=3, cursor=first["next_cursor"])
    assert [e["tag"] for e in first["entries"]] == ["app:5", "app:4", "app:3"]
    assert [e["tag"] for e in second["entries"]] == ["app:2", "app:1", "app:0"]


def test_a_cursor_whose_entry_is_gone_resumes_at_the_next_older_entry(store):
    _fill(6)
    cursor = _page(limit=3)["next_cursor"]  # names app:3
    cursor_entry = _entry(3)
    ghost = dict(cursor_entry, tag="app:gone", image_digest=None, deployed_at="2026-01-01T00:00:02+00:00")
    out = _page(limit=3, cursor=upload._deploy_history_cursor(ghost))
    assert [e["tag"] for e in out["entries"]] == ["app:1", "app:0"]
    assert cursor and [e["tag"] for e in _page(limit=3, cursor=cursor)["entries"]] == ["app:2", "app:1", "app:0"]


def test_pages_work_with_filters_and_the_archive(store, monkeypatch):
    monkeypatch.setattr(upload, "MAX_DEPLOY_HISTORY_ENTRIES", 3)
    _fill(8)
    out = _page(limit=3, include_archive=True)
    assert [e["tag"] for e in out["entries"]] == ["app:7", "app:6", "app:5"]
    rest = _page(limit=10, include_archive=True, cursor=out["next_cursor"])
    assert [e["tag"] for e in rest["entries"]] == [f"app:{i}" for i in range(4, -1, -1)]
    only = _page(limit=1, tag="app:6")
    assert only["next_cursor"] is None


def test_page_size_is_bounded_and_defaults_with_a_cursor(store, monkeypatch):
    monkeypatch.setattr(upload, "MAX_DEPLOY_HISTORY_ENTRIES", 200)
    _fill(60)
    first = _page(limit=1)
    assert len(_page(cursor=first["next_cursor"])["entries"]) == upload.DEFAULT_DEPLOY_HISTORY_PAGE_SIZE
    with pytest.raises(HTTPException) as err:
        _page(limit=upload.MAX_DEPLOY_HISTORY_PAGE_SIZE + 1, cursor=first["next_cursor"])
    assert err.value.status_code == 400


@pytest.mark.parametrize("cursor", ["!!!", "bm90IGpzb24", base64.urlsafe_b64encode(b'{"t": 5, "k": "x"}').decode(),
                                    base64.urlsafe_b64encode(b'{"t": "nope", "k": "x"}').decode()])
def test_a_bad_cursor_is_a_400(store, cursor):
    _fill(2)
    with pytest.raises(HTTPException) as err:
        _page(limit=1, cursor=cursor)
    assert err.value.status_code == 400


def test_cursor_and_offset_cannot_be_combined(store):
    _fill(3)
    cursor = _page(limit=1)["next_cursor"]
    with pytest.raises(HTTPException) as err:
        _page(limit=1, cursor=cursor, offset=1)
    assert err.value.status_code == 400


def test_the_cli_passes_the_cursor_and_prints_how_to_continue(tmp_path, fake_dashboard):  # noqa: F811
    dashboard_url, handler = fake_dashboard
    handler.responses = [_json_response(200, {
        "status": "success", "entry_count": 1, "next_cursor": "NEXTPAGE",
        "entries": [{"deployed_at": "2026-01-01T00:00:00+00:00", "tag": "app:0", "pushed": True}]})]
    proc = _run_cli(["deploy-history", "--dashboard-url", dashboard_url, "--limit", "1", "--cursor", "PREVPAGE"], cwd=tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "cursor=PREVPAGE" in handler.requests[0] and "limit=1" in handler.requests[0]
    assert "--cursor NEXTPAGE" in proc.stdout
