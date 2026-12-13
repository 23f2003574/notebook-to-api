"""Purging old audit events must keep sequence numbers unique and the hash chain verifiable."""

from datetime import datetime, timedelta, timezone

from backend.security.audit_logger import SecurityAuditLogger

BASE = datetime(2026, 7, 1, tzinfo=timezone.utc)


def record(logger, day, actor="a"):
    return logger.record("Authentication", actor, "res", "login", timestamp=BASE + timedelta(days=day))


def test_sequence_numbers_are_never_reused_after_a_purge():
    logger = SecurityAuditLogger()
    for day in range(4):
        record(logger, day)
    assert logger.purge(before=BASE + timedelta(days=1, hours=1)) == 2
    fresh = record(logger, 10)
    sequences = [event.sequence for event in logger.query()]
    assert fresh.sequence == 4
    assert len(sequences) == len(set(sequences)) and sequences == sorted(sequences)


def test_chain_still_verifies_after_purge_and_new_events():
    logger = SecurityAuditLogger()
    for day in range(5):
        record(logger, day)
    assert logger.verify() is True
    logger.purge(before=BASE + timedelta(days=2, hours=1))
    assert logger.verify() is True
    record(logger, 20)
    assert logger.verify() is True
    assert logger.count() == 3


def test_purge_only_removes_a_contiguous_prefix_so_the_chain_is_not_broken():
    logger = SecurityAuditLogger()
    record(logger, 5)
    record(logger, 1)  # older timestamp recorded later (clock skew / backdated entry)
    record(logger, 6)
    assert logger.purge(before=BASE + timedelta(days=3)) == 0
    assert logger.count() == 3 and logger.verify() is True


def test_verify_detects_tampering_with_a_retained_event():
    logger = SecurityAuditLogger()
    for day in range(3):
        record(logger, day)
    logger.purge(before=BASE + timedelta(days=1, hours=1))
    victim = logger._chain.events[0]
    logger._chain.events[0] = type(victim)(**{**victim.__dict__, "actor": "mallory"})
    assert logger.verify() is False


def test_purging_everything_then_recording_continues_the_chain():
    logger = SecurityAuditLogger()
    for day in range(3):
        record(logger, day)
    assert logger.purge(before=BASE + timedelta(days=100)) == 3
    event = record(logger, 101)
    assert event.sequence == 3
    assert logger.verify() is True
