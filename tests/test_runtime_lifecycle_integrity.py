"""A notebook that writes a fixed /tmp path works on every isolated call, and nothing it leaves there piles up on the host."""
import os
import uuid

import pytest

import backend.runtime.isolated_execution as iso
from backend.runtime.isolated_execution import run_isolated

needs_per_call_user = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() != 0 or not iso.can_drop_privileges({"NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES": "1"}),
    reason="per-call users exist only when the server runs as root and can drop privileges")


def _writer(path):
    def call():
        previous = open(path).read() if os.path.exists(path) else None
        with open(path, "w") as handle:  # the first call's file blocked every later call before
            handle.write(str(os.getuid()))
        return {"uid": os.getuid(), "previous": previous}
    return call


@needs_per_call_user
def test_a_fixed_tmp_path_is_writable_on_every_call_and_removed_after_it(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", "1")
    path = f"/tmp/n2a-fixed-{uuid.uuid4().hex}.json"
    try:
        results = [run_isolated(_writer(path)) for _ in range(3)]
        assert all(r["uid"] >= iso._CALL_UID_BASE for r in results)
        assert len({r["uid"] for r in results}) == 3 and all(r["previous"] is None for r in results)
        assert not os.path.exists(path)
    finally:
        if os.path.exists(path):
            os.unlink(path)


@needs_per_call_user
def test_a_failed_call_also_leaves_no_files_or_folders(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", "1")
    folder = f"/tmp/n2a-fixed-dir-{uuid.uuid4().hex}"

    def fail():
        os.makedirs(os.path.join(folder, "sub"))
        open(os.path.join(folder, "sub", "f"), "w").write("x")
        raise RuntimeError("boom")

    with pytest.raises(iso.IsolatedExecutionError):
        run_isolated(fail)
    assert not os.path.exists(folder)


def test_only_the_calls_own_entries_are_removed(tmp_path, monkeypatch):
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        assert iso._remove_call_user_files(iso._CALL_UID_BASE + 1) == []
        return
    monkeypatch.setattr(iso, "_CALL_TEMP_ROOTS", (str(tmp_path),))
    mine, other = tmp_path / "mine", tmp_path / "other"
    mine.mkdir()
    (mine / "f").write_text("x")
    other.write_text("y")
    uid = iso._CALL_UID_BASE + 424242
    os.chown(mine, uid, uid)
    assert iso._remove_call_user_files(uid) == [str(mine)]
    assert not mine.exists() and other.read_text() == "y"


def test_without_root_nothing_is_removed(monkeypatch, tmp_path):
    monkeypatch.setattr(iso.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(iso, "_CALL_TEMP_ROOTS", (str(tmp_path),))
    (tmp_path / "f").write_text("x")
    assert iso._remove_call_user_files(os.getuid()) == [] and (tmp_path / "f").exists()
