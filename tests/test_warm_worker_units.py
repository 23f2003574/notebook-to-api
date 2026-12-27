"""The warm worker's helper functions, called directly (the worker itself runs in a child process)."""
import os
import subprocess
import sys
import time

import pytest

import backend.runtime.isolated_execution as iso


def test_scan_and_restore_put_a_folder_back_exactly(tmp_path):
    root = tmp_path / "scratch"
    (root / "sub").mkdir(parents=True)
    (root / "a.txt").write_text("one")
    (root / "sub" / "b.txt").write_text("two")
    pristine = iso._warm_scan(str(root))
    assert set(pristine) == {"sub", "a.txt", os.path.join("sub", "b.txt")}

    (root / "a.txt").write_text("changed, longer")
    (root / "sub" / "b.txt").unlink()
    (root / "sub" / "new.txt").write_text("added")
    (root / "newdir").mkdir()
    (root / "newdir" / "x").write_text("x")
    (root / "link").symlink_to(root / "a.txt")

    assert iso._warm_restore(str(root), pristine) is True
    assert (root / "a.txt").read_text() == "one"
    assert (root / "sub" / "b.txt").read_text() == "two"
    assert not (root / "sub" / "new.txt").exists()
    assert not (root / "newdir").exists()
    assert not os.path.lexists(root / "link")
    assert iso._warm_scan(str(root)).keys() == pristine.keys()


def test_restore_reports_failure_when_a_big_changed_file_was_not_kept(tmp_path, monkeypatch):
    root = tmp_path / "scratch"
    root.mkdir()
    (root / "big.bin").write_bytes(b"x" * 100)
    monkeypatch.setattr(iso, "_WARM_SNAPSHOT_BYTES", 10)
    pristine = iso._warm_scan(str(root))
    assert pristine["big.bin"][3] is None
    assert iso._warm_restore(str(root), pristine) is True  # unchanged: nothing to put back
    (root / "big.bin").write_bytes(b"y" * 50)
    assert iso._warm_restore(str(root), pristine) is False  # changed and not kept: the worker must stop


def test_scan_and_restore_without_a_folder():
    assert iso._warm_scan(None) == {}
    assert iso._warm_restore(None, {}) is True


def test_new_temp_entries_are_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(iso, "_CALL_TEMP_ROOTS", (str(tmp_path),))
    monkeypatch.setattr(os.path, "isdir", os.path.isdir)
    (tmp_path / "keep").write_text("k")
    before = iso._warm_temp_names()
    assert "keep" in before[str(tmp_path)]
    (tmp_path / "left.txt").write_text("x")
    (tmp_path / "leftdir").mkdir()
    (tmp_path / "leftdir" / "f").write_text("x")
    iso._warm_remove_new_temp_entries(before)
    assert (tmp_path / "keep").exists()
    assert not (tmp_path / "left.txt").exists()
    assert not (tmp_path / "leftdir").exists()


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="needs /proc")
def test_process_table_and_tree_memory_count_descendants():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        deadline = time.monotonic() + 10
        while child.pid not in iso._proc_table() and time.monotonic() < deadline:
            time.sleep(0.05)
        table = iso._proc_table()
        assert table[child.pid][0] == os.getpid()
        assert table[child.pid][2] > 0
        mine = iso._tree_rss_mb(os.getpid())
        assert mine is not None and mine > table[child.pid][2]
        assert iso._tree_rss_mb(child.pid) == pytest.approx(table[child.pid][2], rel=0.5)
        assert iso._tree_rss_mb(2**22 + 12345) is None
    finally:
        child.kill()
        child.wait()


def test_kill_call_ends_the_process_and_ignores_a_gone_one():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    iso._warm_kill_call(child.pid)
    assert child.wait(timeout=10) < 0
    iso._warm_kill_call(child.pid)  # already reaped: no error
