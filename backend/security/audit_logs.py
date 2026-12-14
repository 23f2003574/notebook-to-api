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

MAX_EVENTS_ENV = "NOTEBOOK_API_SECURITY_AUDIT_LOG_MAX"

EVENT_TYPES = ("Authentication", "Authorization", "Session", "API Key", "Configuration")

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
        "timestamp": timestamp.isoformat(),
        "details": details,
        "previous_hash": previous_hash,
    }
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class InvalidEventTypeError(ValueError):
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
            "details": dict(self.details),
            "timestamp": self.timestamp.isoformat(),
            "previous_hash": self.previous_hash,
            "record_hash": self.record_hash,
        }


@dataclass(frozen=True)
class AuditQuery:
    """A set of filter criteria for narrowing down recorded audit events."""

    event_type: Optional[str] = None
    actor: Optional[str] = None
    resource: Optional[str] = None
    action: Optional[str] = None
    since: Optional[datetime] = None
    until: Optional[datetime] = None

    def matches(self, event: AuditEvent) -> bool:
        if self.event_type is not None and event.event_type != self.event_type:
            return False
        if self.actor is not None and event.actor != self.actor:
            return False
        if self.resource is not None and event.resource != self.resource:
            return False
        if self.action is not None and event.action != self.action:
            return False
        if self.since is not None and event.timestamp < self.since:
            return False
        if self.until is not None and event.timestamp > self.until:
            return False
        return True


class AuditLogService:
    """Records immutable, hash-chained audit events and supports querying and verification."""

    def __init__(
        self, *, max_events: Optional[int] = None, archive: Optional[Callable[[list], None]] = None
    ) -> None:
        # Bounded (NOTEBOOK_API_SECURITY_AUDIT_LOG_MAX, default 100000): the oldest events are evicted (handed to
        # `archive` first, if given) and the chain stays verifiable from the retained checkpoint.
        self._chain = HashChainLog(
            name="security audit log", genesis_hash=_GENESIS_HASH, limit_env=MAX_EVENTS_ENV,
            max_events=max_events, archive=archive if archive is not None else archive_from_environment("security-audit-log"),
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
        details: Optional[dict] = None,
        timestamp: Optional[datetime] = None,
    ) -> AuditEvent:
        if event_type not in EVENT_TYPES:
            raise InvalidEventTypeError(f"unknown event type '{event_type}'")
        now = timestamp or datetime.now(timezone.utc)
        details = dict(details or {})
        with self._lock:
            sequence = self._chain.take_sequence()
            previous_hash = self._chain.tail_hash()
            event_id = _new_id()
            record_hash = _compute_hash(
                sequence, event_id, event_type, actor, resource, action, outcome, now, details, previous_hash
            )
            event = AuditEvent(
                event_id=event_id,
                sequence=sequence,
                event_type=event_type,
                actor=actor,
                resource=resource,
                action=action,
                outcome=outcome,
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

    def query(self, query: Optional[AuditQuery] = None) -> list:
        query = query or AuditQuery()
        with self._lock:
            events = list(self._chain.events)
        return [event for event in events if query.matches(event)]

    def count(self, query: Optional[AuditQuery] = None) -> int:
        return len(self.query(query))

    def export(self, query: Optional[AuditQuery] = None) -> list:
        return [event.to_dict() for event in self.query(query)]

    def purge(self, *, before: datetime) -> int:
        """Drop the oldest events recorded before ``before`` (a contiguous prefix only, so the chain stays
        verifiable from the new checkpoint)."""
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
        """True when the retained events chain, contiguously numbered, from the retention checkpoint (or from
        ``checkpoint``, e.g. one recorded earlier and kept elsewhere, which must then match)."""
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
        event.timestamp,
        event.details,
        previous_hash,
    )


_audit_log_service = AuditLogService()


def get_audit_log_service() -> AuditLogService:
    return _audit_log_service


router = APIRouter(prefix="/security", tags=["security-audit"])


@router.post("/audit")
def record_event_endpoint(payload: dict = Body(default={})) -> dict:
    try:
        event = get_audit_log_service().record(
            payload.get("event_type", ""),
            payload.get("actor", ""),
            payload.get("resource", ""),
            payload.get("action", ""),
            outcome=payload.get("outcome", "success"),
            details=payload.get("details"),
        )
    except InvalidEventTypeError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return event.to_dict()


@router.get("/audit")
def query_events_endpoint(
    event_type: Optional[str] = Query(default=None),
    actor: Optional[str] = Query(default=None),
    resource: Optional[str] = Query(default=None),
) -> list:
    query = AuditQuery(event_type=event_type, actor=actor, resource=resource)
    return get_audit_log_service().export(query)


@router.get("/audit/{event_id}")
def get_event_endpoint(event_id: str) -> dict:
    try:
        event = get_audit_log_service().get(event_id)
    except UnknownEventError:
        raise HTTPException(status_code=404, detail="unknown audit event")
    return event.to_dict()
