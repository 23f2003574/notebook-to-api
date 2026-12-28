"""Landlock isolation is only reported, and only trusted, once every rule is installed and the paths are really denied."""
import os
import sys

import pytest

from backend.runtime import isolated_execution as iso
from tests.test_isolated_storage_hiding import layout, needs_landlock  # noqa: F401 - layout is a fixture

pytestmark = [pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Landlock is Linux-only"), needs_landlock]


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(iso, "_HIDDEN", None)


def _marker_func(path):
    def func():
        open(path, "w").write("ran")
        return open(str(path) + ".in").read() if os.path.exists(str(path) + ".in") else "ran"
    return func


@pytest.mark.parametrize("breakage", ["unopenable", "unsupported_rights"])
def test_a_rule_that_cannot_be_installed_stops_required_isolation_before_any_code_runs(layout, monkeypatch, breakage):  # noqa: F811
    real = iso._landlock_rules
    bad = (str(layout / "does-not-exist"), 0x7) if breakage == "unopenable" else (str(layout / "scratch.txt"), 0xFFFF)
    monkeypatch.setattr(iso, "_landlock_rules", lambda protected: real(protected) + [bad])
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN", "1")
    marker = layout / "ran.txt"
    with pytest.raises(iso.IsolatedExecutionError, match="Landlock rules could not be installed"):
        iso.run_isolated(_marker_func(str(marker)), timeout=30)
    assert not marker.exists()  # the notebook function never started


def test_without_the_requirement_a_partial_ruleset_is_not_applied_and_the_state_says_so(layout, monkeypatch, caplog):  # noqa: F811
    real = iso._landlock_rules
    monkeypatch.setattr(iso, "_landlock_rules", lambda protected: real(protected) + [(str(layout / "gone"), 0x7)])

    def child():
        return iso.hide_protected_paths(), open(str(layout / "data" / "audit.db")).read()

    hidden, audit = iso.run_isolated(child, timeout=30)
    assert hidden == [] and audit == "audit-secret"  # nothing was hidden, and nothing claims otherwise
    monkeypatch.setattr(iso, "_landlock_rules", real)


def test_a_complete_ruleset_hides_the_paths_and_ordinary_files_still_work(layout, monkeypatch):  # noqa: F811
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN", "1")

    def child():
        denied = False
        try:
            open(str(layout / "data" / "audit.db")).read()
        except PermissionError:
            denied = True
        return denied, open(str(layout / "sub" / "ok.txt")).read(), iso.hide_protected_paths()

    denied, sibling, hidden = iso.run_isolated(child, timeout=30)
    assert denied and sibling == "sibling"
    assert os.path.realpath(layout / "data" / "audit.db") in hidden


def test_a_path_that_stays_readable_after_enforcement_is_refused(layout, monkeypatch):  # noqa: F811
    real_open = os.open
    seen = {}

    def lying_open(path, flags, *a, **k):  # after enforcement the kernel would deny this; make the check see an open
        if str(path).endswith("audit.db") and flags == os.O_RDONLY and seen.get("armed"):
            return real_open("/dev/null", os.O_RDONLY)
        return real_open(path, flags, *a, **k)

    monkeypatch.setattr(os, "open", lying_open)
    seen["armed"] = True
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN", "1")
    with pytest.raises(iso.IsolatedExecutionError, match="still readable"):
        iso.run_isolated(lambda: "ran", timeout=30)


def test_another_calls_private_folder_that_vanished_is_skipped_not_fatal(layout, monkeypatch):  # noqa: F811
    # Parallel isolated calls remove their n2a-* folders at any moment; a rule for one that is gone grants nothing.
    real = iso._landlock_rules
    monkeypatch.setattr(iso, "_landlock_rules", lambda protected: real(protected) + [(str(layout / "n2a-call-gone"), 0x7)])
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN", "1")

    def child():
        try:
            open(str(layout / "data" / "audit.db")).read()
        except PermissionError:
            return "denied"
        return "readable"

    assert iso.run_isolated(child, timeout=30) == "denied"


def test_a_sibling_listed_a_moment_ago_and_removed_since_needs_no_rule(layout, monkeypatch):  # noqa: F811
    """Landlock rules only grant access, so a folder the walk listed that is gone when its rule is installed (another process
    removed it, as pytest does with old temp folders) needs none. Isolation must still be fully enforced."""
    import shutil

    real = iso._landlock_rules
    (layout / "data" / "elsewhere").mkdir()  # a sibling of the protected audit database, so the walk lists it
    def listed_then_removed(protected):
        rules = real(protected)
        victim = str(layout / "data" / "elsewhere")
        assert any(path == victim for path, _ in rules)  # it really was listed
        shutil.rmtree(victim)  # in the isolated child, between listing the folder and installing its rule
        return rules

    monkeypatch.setattr(iso, "_landlock_rules", listed_then_removed)
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN", "1")

    def child():
        try:
            open(str(layout / "data" / "audit.db")).read()
            return "readable"
        except PermissionError:
            return "denied"

    assert iso.run_isolated(child, timeout=30) == "denied"  # no 'rules could not be installed', and the database is hidden
    assert not (layout / "data" / "elsewhere").exists()  # the sibling really was removed along the way


def test_a_listed_path_that_still_exists_but_cannot_be_covered_still_fails_closed(layout, monkeypatch):  # noqa: F811
    real = iso._landlock_rules

    def with_a_rule_the_kernel_refuses(protected):
        rules = real(protected)
        rules.append((str(layout / "scratch.txt"), 0xFFFF))  # exists, rights it cannot take
        return rules

    monkeypatch.setattr(iso, "_landlock_rules", with_a_rule_the_kernel_refuses)
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN", "1")
    with pytest.raises(iso.IsolatedExecutionError, match="Landlock rules could not be installed"):
        iso.run_isolated(lambda: "ran", timeout=30)
