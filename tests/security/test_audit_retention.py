"""Bounded retention of the security audit logs and secret access logs, without breaking the hash chain."""
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from backend.security.audit_logger import SecurityAuditLogger
from backend.security.audit_logs import AuditLogService
from backend.security.audit_retention import AuditCheckpoint
from backend.security.secret_vault import SecretVaultService

T0 = datetime(2026, 12, 13, 9, 0, tzinfo=timezone.utc)

SERVICES = [
    pytest.param(lambda **kw: AuditLogService(**kw), "Authentication", id="audit_logs"),
    pytest.param(lambda **kw: SecurityAuditLogger(**kw), "Authentication", id="audit_logger"),
]


def _record(service, event_type, index):
    return service.record(event_type, f"actor-{index}", "resource", "login", timestamp=T0 + timedelta(seconds=index))


@pytest.mark.parametrize("make, event_type", SERVICES)
def test_the_log_is_capped_and_still_verifies(make, event_type):
    service = make(max_events=10)

    events = [_record(service, event_type, index) for index in range(25)]

    retained = service.query()
    assert len(retained) == 10
    assert [event.sequence for event in retained] == list(range(15, 25))
    assert service.verify() is True
    status = service.retention_status()
    assert status["evicted"] == 15 and status["first_sequence"] == 15 and status["limit"] == 10
    assert status["anchor_hash"] == events[14].record_hash


@pytest.mark.parametrize("make, event_type", SERVICES)
def test_sequences_are_never_reused_after_purge_and_eviction(make, event_type):
    service = make(max_events=5)
    for index in range(8):
        _record(service, event_type, index)
    service.purge(before=T0 + timedelta(seconds=6))

    new = _record(service, event_type, 100)

    assert new.sequence == 8
    assert [event.sequence for event in service.query()] == [6, 7, 8]
    assert service.verify() is True


@pytest.mark.parametrize("make, event_type", SERVICES)
def test_tampering_with_a_retained_event_or_the_checkpoint_is_detected(make, event_type):
    service = make(max_events=4)
    for index in range(6):
        _record(service, event_type, index)
    good = service.checkpoint()

    assert service.verify(good) is True
    assert service.verify(AuditCheckpoint(anchor_hash="f" * 64, first_sequence=good.first_sequence, evicted=0)) is False
    assert service.verify(AuditCheckpoint(anchor_hash=good.anchor_hash, first_sequence=0, evicted=0)) is False

    service._chain.anchor_hash = "0" * 64  # a corrupted in-memory checkpoint
    assert service.verify() is False
    service._chain.anchor_hash = good.anchor_hash

    victim = service._chain.events[1]
    service._chain.events[1] = replace(victim, actor="mallory")
    assert service.verify() is False


@pytest.mark.parametrize("make, event_type", SERVICES)
def test_dropping_an_event_from_the_middle_is_detected(make, event_type):
    service = make(max_events=50)
    for index in range(5):
        _record(service, event_type, index)

    del service._chain.events[2]

    assert service.verify() is False


@pytest.mark.parametrize("make, event_type", SERVICES)
def test_evicted_events_are_archived_before_they_are_dropped(make, event_type):
    archived = []
    service = make(max_events=3, archive=archived.extend)

    for index in range(7):
        _record(service, event_type, index)

    assert [event.sequence for event in archived] == [0, 1, 2, 3]
    assert [event.sequence for event in service.query()] == [4, 5, 6]
    assert service.verify() is True


@pytest.mark.parametrize("make, event_type", SERVICES)
def test_a_failing_archive_keeps_events_until_twice_the_limit(make, event_type):
    def broken(batch):
        raise OSError("archive offline")

    service = make(max_events=3, archive=broken)
    for index in range(6):
        _record(service, event_type, index)
    assert len(service.query()) == 6  # nothing lost while the archive is failing

    _record(service, event_type, 6)
    assert len(service.query()) == 3  # a hard cap still applies
    assert service.verify() is True


@pytest.mark.parametrize("make, event_type", SERVICES)
def test_concurrent_appends_and_purges_keep_the_chain_intact(make, event_type):
    service = make(max_events=200)
    stop = threading.Event()

    def writer(offset):
        for index in range(300):
            _record(service, event_type, offset + index)

    def purger():
        while not stop.is_set():
            service.purge(before=T0 + timedelta(seconds=150))

    threads = [threading.Thread(target=writer, args=(offset,)) for offset in (0, 1000, 2000)]
    cleaner = threading.Thread(target=purger)
    cleaner.start()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    stop.set()
    cleaner.join()

    assert len(service.query()) <= 200
    assert service.verify() is True
    assert service.retention_status()["evicted"] + len(service.query()) == 900


@pytest.mark.parametrize("make, event_type", SERVICES)
def test_export_after_retention_matches_the_retained_events(make, event_type):
    service = make(max_events=4)
    for index in range(9):
        _record(service, event_type, index)

    exported = service.export()

    assert [entry["sequence"] for entry in exported] == [5, 6, 7, 8]


def test_the_limit_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_SECURITY_AUDIT_LOG_MAX", "2")
    monkeypatch.setenv("NOTEBOOK_API_SECURITY_AUDIT_LOGGER_MAX", "3")

    assert AuditLogService().retention_status()["limit"] == 2
    assert SecurityAuditLogger().retention_status()["limit"] == 3


def test_secret_access_logs_are_bounded_but_counts_stay_exact(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_SECRET_ACCESS_LOG_MAX", "5")
    vault = SecretVaultService()
    vault.store("db", "API Keys", "value", timestamp=T0)

    for index in range(20):
        entry = vault.retrieve("db", timestamp=T0 + timedelta(seconds=index))

    assert len(vault.access_log("db")) == 5
    assert entry.metadata.access_count == 20
    assert vault.access_counts("db") == {"store": 1, "retrieve": 20}


def test_logs_of_destroyed_secrets_are_kept_for_a_bounded_number_of_names(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_SECRET_RETIRED_LOGS_MAX", "3")
    vault = SecretVaultService()
    for index in range(6):
        vault.store(f"s{index}", "API Keys", "v", timestamp=T0)
        vault.destroy(f"s{index}", timestamp=T0)

    assert [vault.access_log(f"s{index}") != [] for index in range(6)] == [False, False, False, True, True, True]
    assert vault.access_log("s5")[-1]["action"] == "destroy"

    vault.store("s3", "API Keys", "again", timestamp=T0)  # back in use: no longer a retired log
    for index in range(6, 9):
        vault.store(f"s{index}", "API Keys", "v", timestamp=T0)
        vault.destroy(f"s{index}", timestamp=T0)
    assert vault.access_log("s3") != []
