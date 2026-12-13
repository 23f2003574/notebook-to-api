"""Bounded, still-verifiable retention for the in-memory hash-chained security audit logs.

An audit log that keeps every event grows without limit; one that simply drops old events breaks its own hash
chain, because the oldest retained event names a predecessor that is gone. ``HashChainLog`` keeps a contiguous
suffix of the chain plus a checkpoint (the hash and sequence number where the retained suffix begins), so the
chain stays verifiable after eviction, and sequence numbers are never reused.

Evicted events are not discarded silently: they are handed to an ``archive`` callable first when one is
configured (and kept while it fails, up to twice the limit), and every eviction is counted and logged.
"""
from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from typing import Callable, Optional

from backend.retention import retention_limit

_LOG = logging.getLogger(__name__)

DEFAULT_MAX_AUDIT_EVENTS = 100_000


@dataclass(frozen=True)
class AuditCheckpoint:
    """Where the retained part of a chain starts: the hash it must chain from and its first sequence number."""

    anchor_hash: str
    first_sequence: int
    evicted: int

    def to_dict(self) -> dict:
        return {"anchor_hash": self.anchor_hash, "first_sequence": self.first_sequence, "evicted": self.evicted}


class HashChainLog:
    """Storage for one hash-chained audit log. Not thread-safe: the owning service serializes access."""

    def __init__(
        self,
        *,
        name: str,
        genesis_hash: str,
        limit_env: str,
        max_events: Optional[int] = None,
        archive: Optional[Callable[[list], None]] = None,
    ) -> None:
        self.name = name
        self.limit = max_events if max_events is not None else retention_limit(limit_env, DEFAULT_MAX_AUDIT_EVENTS)
        if self.limit < 1:
            raise ValueError("max_events must be positive")
        self.limit_env = limit_env
        self.archive = archive
        self.events: deque = deque()
        self.by_id: dict = {}
        self.anchor_hash = genesis_hash
        self.first_sequence = 0
        self.next_sequence = 0
        self.evicted = 0
        self._warned = False

    def tail_hash(self) -> str:
        return self.events[-1].record_hash if self.events else self.anchor_hash

    def take_sequence(self) -> int:
        sequence = self.next_sequence
        self.next_sequence += 1
        return sequence

    def append(self, event) -> None:
        self.events.append(event)
        self.by_id[event.event_id] = event
        self._enforce_limit()

    def snapshot(self) -> tuple:
        """(events, anchor_hash, first_sequence) for verification outside the owner's lock."""
        return list(self.events), self.anchor_hash, self.first_sequence

    def checkpoint(self) -> AuditCheckpoint:
        return AuditCheckpoint(anchor_hash=self.anchor_hash, first_sequence=self.first_sequence, evicted=self.evicted)

    def purge_before(self, before: datetime) -> int:
        """Drop the contiguous prefix of events older than ``before`` (never events from the middle)."""
        cut = 0
        for event in self.events:
            if event.timestamp >= before:
                break
            cut += 1
        self._drop_prefix(cut)
        return cut

    def _enforce_limit(self) -> None:
        excess = len(self.events) - self.limit
        if excess <= 0:
            return
        if self.archive is not None:
            batch = list(islice(self.events, 0, excess))
            try:
                self.archive(batch)
            except Exception:  # noqa: BLE001 - keep the events and retry on the next append
                if len(self.events) <= 2 * self.limit:
                    _LOG.error("%s: archiving %d audit events failed; keeping them for now", self.name, excess,
                               exc_info=True)
                    return
                _LOG.critical("%s: archive keeps failing and the log holds twice its limit (%d); dropping the "
                              "oldest %d events", self.name, self.limit, excess, exc_info=True)
        elif not self._warned:
            self._warned = True
            _LOG.warning("%s reached its retention limit of %d events (%s); the oldest are now evicted and only "
                         "their checkpoint is kept", self.name, self.limit, self.limit_env)
        self._drop_prefix(excess)

    def _drop_prefix(self, count: int) -> None:
        if count <= 0:
            return
        last = None
        for _ in range(count):
            last = self.events.popleft()
            self.by_id.pop(last.event_id, None)
        self.anchor_hash = last.record_hash
        self.first_sequence = last.sequence + 1
        self.evicted += count


def chain_is_intact(events: list, anchor_hash: str, first_sequence: int, rehash: Callable[[object, str], str]) -> bool:
    """True when ``events`` chain from ``anchor_hash``, are numbered contiguously from ``first_sequence`` and each
    record hash matches ``rehash(event, previous_hash)``."""
    previous_hash = anchor_hash
    for offset, event in enumerate(events):
        if event.sequence != first_sequence + offset:
            return False
        if event.previous_hash != previous_hash or event.record_hash != rehash(event, previous_hash):
            return False
        previous_hash = event.record_hash
    return True
