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
    assert pristine["big.bin"][2] is None
    assert iso._warm_restore(str(root), pristine) is True  # unchanged: nothing to put back
    (root / "big.bin").write_bytes(b"y" * 50)
    assert iso._warm_restore(str(root), pristine) is False  # changed and not kept: the worker must stop


def test_restore_is_not_fooled_by_size_time_type_or_permissions(tmp_path):
    root = tmp_path / "scratch"
    (root / "sub").mkdir(parents=True)
    (root / "kept.txt").symlink_to("a.txt")
    for name in ("a.txt", "b.txt", "c.txt", "sub/d.txt"):
        (root / name).write_text("original")
    pristine = iso._warm_scan(str(root))
    times = (root / "a.txt").stat()

    (root / "a.txt").write_text("HACKED!!")
    os.utime(root / "a.txt", ns=(times.st_atime_ns, times.st_mtime_ns))  # same size, same modification time
    (root / "b.txt").unlink()
    (root / "b.txt").symlink_to("/etc/hostname")
    (root / "c.txt").chmod(0)
    (root / "kept.txt").unlink()
    (root / "kept.txt").symlink_to("/etc/hostname")
    (root / "sub" / "d.txt").unlink()
    (root / "sub").rmdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("stays")
    (root / "sub").symlink_to(outside)
    (root / "locked").mkdir()
    (root / "locked" / "x").write_text("x")
    (root / "locked").chmod(0)

    assert iso._warm_restore(str(root), pristine) is True
    assert iso._warm_scan(str(root)).keys() == pristine.keys()
    assert [(root / name).read_text() for name in ("a.txt", "b.txt", "c.txt", "sub/d.txt")] == ["original"] * 4
    assert not (root / "b.txt").is_symlink() and not (root / "sub").is_symlink()
    assert os.readlink(root / "kept.txt") == "a.txt"
    assert (outside / "precious").read_text() == "stays"  # a link is removed, never what it points to


def test_a_big_file_changed_with_its_time_put_back_is_noticed(tmp_path, monkeypatch):
    (tmp_path / "big.bin").write_bytes(b"x" * 100)
    monkeypatch.setattr(iso, "_WARM_SNAPSHOT_BYTES", 10)
    pristine = iso._warm_scan(str(tmp_path))
    times = (tmp_path / "big.bin").stat()
    time.sleep(0.05)
    (tmp_path / "big.bin").write_bytes(b"y" * 100)
    os.utime(tmp_path / "big.bin", ns=(times.st_atime_ns, times.st_mtime_ns))
    assert iso._warm_restore(str(tmp_path), pristine) is False


def test_scan_and_restore_without_a_folder():
    assert iso._warm_scan(None) == {}
    assert iso._warm_restore(None, {}) is True


def test_new_temp_entries_are_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(iso, "_CALL_TEMP_ROOTS", (str(tmp_path),))
    monkeypatch.setattr(iso, "_PRIVATE_TEMP_MODE", "overlay")  # this worker's own view of the shared folder (see the test below)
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


def test_helpers_survive_folders_and_entries_that_vanish_or_refuse(tmp_path, monkeypatch):
    gone = str(tmp_path / "gone")
    import tempfile

    monkeypatch.setattr(iso, "_CALL_TEMP_ROOTS", (gone, str(tmp_path)))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))  # the shared folders are all under tmp_path
    assert gone not in iso._warm_temp_names()  # a temp folder that does not exist is skipped

    def refuse(path):
        raise PermissionError(path)

    (tmp_path / "left.txt").write_text("x")
    monkeypatch.setattr(os, "unlink", refuse)
    iso._warm_remove_new_temp_entries({str(tmp_path): set(), gone: set()})  # cannot remove: carries on
    assert (tmp_path / "left.txt").exists()
    monkeypatch.undo()

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "f").write_text("x")
    real_lstat = os.lstat
    monkeypatch.setattr(os, "lstat", lambda p, *a, **k: (_ for _ in ()).throw(OSError("gone")) if str(p).endswith("f") else real_lstat(p, *a, **k))
    assert "f" not in iso._warm_scan(str(scratch))  # a file that vanishes mid-scan is left out
    monkeypatch.undo()

    pristine = iso._warm_scan(str(scratch))
    (scratch / "extra").write_text("y")
    monkeypatch.setattr(os, "unlink", refuse)
    assert iso._warm_restore(str(scratch), pristine) is False  # an added file that cannot be removed: the worker stops


def test_process_table_is_empty_when_proc_cannot_be_listed(monkeypatch):
    real = os.listdir
    monkeypatch.setattr(os, "listdir", lambda p="/": (_ for _ in ()).throw(OSError("no /proc")) if p == "/proc" else real(p))
    assert iso._proc_table() == {}


def test_new_entries_in_a_shared_temp_root_are_left_alone_unless_the_worker_owns_the_uid_or_the_root_is_private(tmp_path, monkeypatch):
    shared, own = tmp_path / "shared", tmp_path / "own"
    shared.mkdir()
    own.mkdir()
    monkeypatch.setattr(iso, "_CALL_TEMP_ROOTS", (str(shared),))
    monkeypatch.setattr(iso, "_warm_scratch_root", lambda: str(own))
    before = iso._warm_temp_names()
    (shared / "neighbour.txt").write_text("another process of the same user")
    (own / "from-the-call.txt").write_text("the worker's own scratch folder")

    monkeypatch.setattr(iso, "_PRIVATE_TEMP_MODE", "journal")  # the real, shared directory
    iso._warm_remove_new_temp_entries(before)
    assert (shared / "neighbour.txt").exists()  # nothing ties it to the call: never guessed at
    assert not (own / "from-the-call.txt").exists()  # the worker's own folder is its to clean

    iso._warm_remove_new_temp_entries(before, server_uid=os.getuid() + 1)  # the worker runs as a uid of its own: what it owns is the calls'
    assert not (shared / "neighbour.txt").exists()

    (shared / "later.txt").write_text("x")
    monkeypatch.setattr(iso, "_PRIVATE_TEMP_MODE", "overlay")  # private to this worker: nobody else can see or lose it
    iso._warm_remove_new_temp_entries(before)
    assert not (shared / "later.txt").exists()
