"""A service-owned store that does not exist when the child starts is still hidden from it."""
import os
import sqlite3
import sys

import pytest

from backend.generator import dashboard_deployment as dd
from backend.runtime import isolated_execution as iso
from tests.test_isolated_storage_hiding import needs_landlock


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    """Nothing exists yet: separately configured key and rate-limit stores in empty directories."""
    audit = tmp_path / "audit"
    audit.mkdir()
    (audit / "notebook2api.db").write_text("audit")
    for name, value in {
        "NOTEBOOK2API_GOVERNANCE_DATABASE_PATH": audit / "notebook2api.db",
        "NOTEBOOK_API_DASHBOARD_KEYS_DB": tmp_path / "newkeys" / "keys.db",
        "NOTEBOOK_API_DASHBOARD_RATE_LIMIT_DB": tmp_path / "newrate" / "rate.db",
        "NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_DIR": tmp_path / "newslots",
    }.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_HIDE_STORAGE", "1")
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN", "1")
    (tmp_path / "workdir").mkdir()
    (tmp_path / "workdir" / "input.txt").write_text("notebook-input")
    return tmp_path


def test_reservation_creates_owner_only_stores_and_is_idempotent(fresh):
    created = iso.reserve_service_paths()
    assert {os.path.basename(p) for p in created} == {"keys.db", "rate.db", "newslots"}
    assert oct(os.stat(fresh / "newkeys" / "keys.db").st_mode & 0o777) == "0o600"
    assert oct(os.stat(fresh / "newslots").st_mode & 0o777) == "0o700"
    assert iso.reserve_service_paths() == []
    sqlite3.connect(fresh / "newkeys" / "keys.db").execute("CREATE TABLE t (x)")  # an empty file is a usable database


def test_nothing_is_reserved_unless_hiding_is_requested(fresh, monkeypatch):
    monkeypatch.delenv("NOTEBOOK_API_ISOLATE_HIDE_STORAGE")
    monkeypatch.delenv("NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN")
    assert iso.reserve_service_paths() == [] and not (fresh / "newkeys").exists()


def test_a_symlink_alias_is_reserved_at_its_real_location(fresh, monkeypatch):
    (fresh / "real").mkdir()
    os.symlink(fresh / "real", fresh / "alias")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_KEYS_DB", str(fresh / "alias" / "keys.db"))
    iso.reserve_service_paths()
    assert os.path.isfile(fresh / "real" / "keys.db")
    assert os.path.realpath(fresh / "alias" / "keys.db") in iso.protected_paths()


def test_an_unreservable_store_fails_closed_when_hiding_is_required(fresh, monkeypatch):
    blocker = fresh / "file"
    blocker.write_text("x")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_KEYS_DB", str(blocker / "keys.db"))
    with pytest.raises(iso.IsolatedExecutionError, match="cannot reserve"):
        iso.reserve_service_paths()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Landlock is Linux-only")
@needs_landlock
def test_child_cannot_touch_stores_that_did_not_exist_at_startup(fresh):
    base = str(fresh)

    def child():
        out = {}
        for rel in ("newkeys/keys.db", "newrate/rate.db", "newslots/slot-0.lock", "newkeys/keys.db-wal", "newkeys/other.db"):
            for mode in ("rb", "ab", "wb"):
                try:
                    open(os.path.join(base, rel), mode).close()
                    out[f"{rel}:{mode}"] = "ALLOWED"
                except OSError:
                    pass
        for src, dst in (("newkeys/keys.db", "newkeys/moved.db"),):
            try:
                os.rename(os.path.join(base, src), os.path.join(base, dst))
                out["renamed"] = "ALLOWED"
            except OSError:
                pass
        try:
            os.unlink(os.path.join(base, "newrate/rate.db"))
            out["deleted"] = "ALLOWED"
        except OSError:
            pass
        out["input"] = open(os.path.join(base, "workdir/input.txt")).read()
        with open(os.path.join(base, "workdir/output.txt"), "w") as handle:
            handle.write("ok")
        return out

    assert iso.run_isolated(child, timeout=30) == {"input": "notebook-input"}
    assert (fresh / "newkeys" / "keys.db").exists() and (fresh / "newrate" / "rate.db").exists()


def test_generated_deployments_place_the_stores_in_the_data_volume():
    source = open(dd.__file__).read()
    assert dd.RATE_LIMIT_DB.startswith("/data/") and dd.COMPILE_SLOT_DIR.startswith("/data/")
    assert source.count("NOTEBOOK_API_DASHBOARD_RATE_LIMIT_DB") == 3 and source.count("NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_DIR") == 3
