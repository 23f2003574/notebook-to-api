from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from threading import Lock
from typing import Callable, Optional

from fastapi import APIRouter, Body, HTTPException, Query

from .audit_retention import (
    AuditCheckpoint,
    HashChainLog,
    JsonlAuditArchive,
    archive_from_environment,
    chain_is_intact,
    verify_archived_chain,
)

MAX_EVENTS_ENV = "NOTEBOOK_API_SECURITY_AUDIT_LOGGER_MAX"

EVENT_TYPES = ("Authentication", "Authorization", "API Key", "Secret Access", "Session")
SEVERITY_LEVELS = ("Info", "Warning", "Critical")

_GENESIS_HASH = "0" * 64


def _new_id() -> str:
    return uuid.uuid4().hex


def _compute_hash(
    sequence: int,
    event_id: str,
    event_type: str,
    actor: str,
    resource: str,
    action: str,
    outcome: str,
    severity: str,
    timestamp: datetime,
    details: dict,
    previous_hash: str,
) -> str:
    payload = {
        "sequence": sequence,
        "event_id": event_id,
        "event_type": event_type,
        "actor": actor,
        "resource": resource,
        "action": action,
        "outcome": outcome,
        "severity": severity,
        "timestamp": timestamp.isoformat(),
        "details": details,
        "previous_hash": previous_hash,
    }
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class InvalidEventTypeError(ValueError):
    pass


class InvalidSeverityError(ValueError):
    pass


class UnknownEventError(KeyError):
    pass


@dataclass(frozen=True)
class AuditEvent:
    """An immutable, hash-chained record of a security-sensitive event."""

    event_id: str
    sequence: int
    event_type: str
    actor: str
    resource: str
    action: str
    outcome: str
    severity: str
    details: dict
    timestamp: datetime
    previous_hash: str
    record_hash: str

    def to_dict(self) -> dict:
        return {
            "event_id": self.event_id,
            "sequence": self.sequence,
            "event_type": self.event_type,
            "actor": self.actor,
            "resource": self.resource,
            "action": self.action,
            "outcome": self.outcome,
            "severity": self.severity,
            "details": dict(self.details),
            "timestamp": self.timestamp.isoformat(),
            "previous_hash": self.previous_hash,
            "record_hash": self.record_hash,
        }


@dataclass(frozen=True)
class AuditFilter:
    """A set of filter criteria for narrowing down recorded audit events."""

    event_type: Optional[str] = None
    actor: Optional[str] = None
    resource: Optional[str] = None
    severity: Optional[str] = None
    since: Optional[datetime] = None
    until: Optional[datetime] = None

    def matches(self, event: AuditEvent) -> bool:
        if self.event_type is not None and event.event_type != self.event_type:
            return False
        if self.actor is not None and event.actor != self.actor:
            return False
        if self.resource is not None and event.resource != self.resource:
            return False
        if self.severity is not None and event.severity != self.severity:
            return False
        if self.since is not None and event.timestamp < self.since:
            return False
        if self.until is not None and event.timestamp > self.until:
            return False
        return True


class SecurityAuditLogger:
    """Records immutable, hash-chained security events with actor/resource tracking."""

    def __init__(
        self, *, max_events: Optional[int] = None, archive: Optional[Callable[[list], None]] = None
    ) -> None:
        # Bounded (NOTEBOOK_API_SECURITY_AUDIT_LOGGER_MAX, default 100000). Sequence numbers are never reused and
        # the newest evicted or purged event's hash anchors the chain of what remains, so it stays verifiable.
        self._chain = HashChainLog(
            name="security audit logger", genesis_hash=_GENESIS_HASH, limit_env=MAX_EVENTS_ENV,
            max_events=max_events, archive=archive if archive is not None else archive_from_environment("security-audit-logger"),
        )
        self._lock = Lock()

    def record(
        self,
        event_type: str,
        actor: str,
        resource: str,
        action: str,
        *,
        outcome: str = "success",
        severity: str = "Info",
        details: Optional[dict] = None,
        timestamp: Optional[datetime] = None,
    ) -> AuditEvent:
        if event_type not in EVENT_TYPES:
            raise InvalidEventTypeError(f"unknown event type '{event_type}'")
        if severity not in SEVERITY_LEVELS:
            raise InvalidSeverityError(f"unknown severity '{severity}'")
        now = timestamp or datetime.now(timezone.utc)
        details = dict(details or {})
        with self._lock:
            sequence = self._chain.take_sequence()
            previous_hash = self._chain.tail_hash()
            event_id = _new_id()
            record_hash = _compute_hash(
                sequence,
                event_id,
                event_type,
                actor,
                resource,
                action,
                outcome,
                severity,
                now,
                details,
                previous_hash,
            )
            event = AuditEvent(
                event_id=event_id,
                sequence=sequence,
                event_type=event_type,
                actor=actor,
                resource=resource,
                action=action,
                outcome=outcome,
                severity=severity,
                details=details,
                timestamp=now,
                previous_hash=previous_hash,
                record_hash=record_hash,
            )
            self._chain.append(event)
        return event

    def get(self, event_id: str) -> AuditEvent:
        with self._lock:
            event = self._chain.by_id.get(event_id)
        if event is None:
            raise UnknownEventError(event_id)
        return event

    def query(self, filter_: Optional[AuditFilter] = None) -> list:
        filter_ = filter_ or AuditFilter()
        with self._lock:
            events = list(self._chain.events)
        return [event for event in events if filter_.matches(event)]

    def count(self, filter_: Optional[AuditFilter] = None) -> int:
        return len(self.query(filter_))

    def export(self, filter_: Optional[AuditFilter] = None) -> list:
        return [event.to_dict() for event in self.query(filter_)]

    def purge(self, *, before: datetime) -> int:
        """Drop the oldest events recorded before ``before``.

        Only a contiguous prefix of the log is removed. Deleting events from the middle would
        break the hash chain irrecoverably, so the first event that is not older than the
        cut-off ends the purge. The chain stays verifiable from the retained anchor.
        """
        with self._lock:
            return self._chain.purge_before(before)

    def checkpoint(self) -> AuditCheckpoint:
        with self._lock:
            return self._chain.checkpoint()

    def retention_status(self) -> dict:
        with self._lock:
            archive = self._chain.archive
            return {"retained": len(self._chain.events), "limit": self._chain.limit,
                    "dropped_unarchived": self._chain.dropped_unarchived,
                    "archive": archive.status() if isinstance(archive, JsonlAuditArchive) else None,
                    **self._chain.checkpoint().to_dict()}

    def verify_archive(self) -> bool:
        """Verify the whole history: the archived events (streamed from the archive file) and the retained ones as
        one chain from genesis. False when no file archive is configured."""
        archive = self._chain.archive
        if not isinstance(archive, JsonlAuditArchive):
            return False
        with self._lock:
            events, anchor_hash, first_sequence = self._chain.snapshot()
        return verify_archived_chain(archive, events, anchor_hash, first_sequence, _GENESIS_HASH, _rehash, _load_event)

    def verify(self, checkpoint: Optional[AuditCheckpoint] = None) -> bool:
        """True when every retained event still chains, contiguously numbered, from the retention checkpoint
        (or from ``checkpoint``, which must then match it) and hashes correctly."""
        with self._lock:
            events, anchor_hash, first_sequence = self._chain.snapshot()
        if checkpoint is not None and (checkpoint.anchor_hash, checkpoint.first_sequence) != (anchor_hash, first_sequence):
            return False
        return chain_is_intact(events, anchor_hash, first_sequence, _rehash)


def _load_event(record: dict) -> AuditEvent:
    values = {field.name: record[field.name] for field in fields(AuditEvent)}
    values["timestamp"] = datetime.fromisoformat(values["timestamp"])
    return AuditEvent(**values)


def _rehash(event: AuditEvent, previous_hash: str) -> str:
    return _compute_hash(
        event.sequence,
        event.event_id,
        event.event_type,
        event.actor,
        event.resource,
        event.action,
        event.outcome,
        event.severity,
        event.timestamp,
        event.details,
        previous_hash,
    )


_security_audit_logger = SecurityAuditLogger()


def get_security_audit_logger() -> SecurityAuditLogger:
    return _security_audit_logger


router = APIRouter(prefix="/security/audit", tags=["security-audit-logger"])


@router.post("")
def record_event_endpoint(payload: dict = Body(default={})) -> dict:
    try:
        event = get_security_audit_logger().record(
            payload.get("event_type", ""),
            payload.get("actor", ""),
            payload.get("resource", ""),
            payload.get("action", ""),
            outcome=payload.get("outcome", "success"),
            severity=payload.get("severity", "Info"),
            details=payload.get("details"),
        )
    except InvalidEventTypeError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except InvalidSeverityError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return event.to_dict()


@router.get("")
def query_events_endpoint(
    event_type: Optional[str] = Query(default=None),
    actor: Optional[str] = Query(default=None),
    resource: Optional[str] = Query(default=None),
    severity: Optional[str] = Query(default=None),
) -> list:
    filter_ = AuditFilter(event_type=event_type, actor=actor, resource=resource, severity=severity)
    return get_security_audit_logger().export(filter_)


@router.get("/{event_id}")
def get_event_endpoint(event_id: str) -> dict:
    try:
        event = get_security_audit_logger().get(event_id)
    except UnknownEventError:
        raise HTTPException(status_code=404, detail="unknown audit event")
    return event.to_dict()


@router.post("/export")
def export_events_endpoint(payload: dict = Body(default={})) -> list:
    filter_ = AuditFilter(
        event_type=payload.get("event_type"),
        actor=payload.get("actor"),
        resource=payload.get("resource"),
        severity=payload.get("severity"),
    )
    return get_security_audit_logger().export(filter_)
