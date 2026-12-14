"""Bounded, still-verifiable retention for the in-memory hash-chained security audit logs.

An audit log that keeps every event grows without limit; one that simply drops old events breaks its own hash
chain, because the oldest retained event names a predecessor that is gone. ``HashChainLog`` keeps a contiguous
suffix of the chain plus a checkpoint (the hash and sequence number where the retained suffix begins), so the
chain stays verifiable after eviction, and sequence numbers are never reused.

Evicted events are not discarded silently: they are handed to an ``archive`` callable first when one is
configured (and kept while it fails, up to twice the limit), and every eviction is counted and logged.

With NOTEBOOK_API_SECURITY_AUDIT_ARCHIVE_DIR set, the services archive to ``JsonlAuditArchive``: an append-only,
mode-0600 JSON Lines file per log and process start, fsynced before the events leave memory. The archived records
and the retained events together form one chain from genesis, checked by ``verify_archived_chain`` while streaming
the file (it is never loaded whole).
"""
from __future__ import annotations

import json
import logging
import os
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from typing import Callable, Iterator, Mapping, Optional

from backend.retention import retention_limit

_LOG = logging.getLogger(__name__)

DEFAULT_MAX_AUDIT_EVENTS = 100_000
ARCHIVE_DIR_ENV = "NOTEBOOK_API_SECURITY_AUDIT_ARCHIVE_DIR"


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
        self.dropped_unarchived = 0  # evicted while archiving kept failing: counted, never silent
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
                self.dropped_unarchived += excess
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


class JsonlAuditArchive:
    """Append-only JSON Lines archive for evicted audit events, used as a ``HashChainLog`` archive callable.

    Each call appends one line per event (``event.to_dict()``) with a single O_APPEND write and fsyncs before
    returning, so events only leave memory once they are durable; a failure raises, and the log keeps the events.
    A line cut short by a crash is trimmed when an archive for the same log starts, so a file never ends mid-record.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.archived = 0
        self.failures = 0
        for existing in self.path.parent.glob(f"{self.path.name.split('-', 1)[0]}*.jsonl"):
            _trim_partial_tail(existing)

    def __call__(self, events: list) -> None:
        data = b"".join(json.dumps(event.to_dict(), sort_keys=True).encode("utf-8") + b"\n" for event in events)
        try:
            descriptor = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(descriptor, view):]
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except OSError:
            self.failures += 1
            raise
        self.archived += len(events)

    def records(self) -> Iterator[dict]:
        if not self.path.exists():
            return
        with open(self.path, encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    yield json.loads(line)

    def status(self) -> dict:
        return {"path": str(self.path), "archived": self.archived, "failures": self.failures}


def _trim_partial_tail(path: Path) -> None:
    try:
        with open(path, "rb+") as handle:
            size = handle.seek(0, os.SEEK_END)
            if size == 0:
                return
            handle.seek(size - 1)
            if handle.read(1) == b"\n":
                return
            position = size
            while position > 0:  # walk back to the last complete line
                step = min(4096, position)
                handle.seek(position - step)
                chunk = handle.read(step)
                newline = chunk.rfind(b"\n")
                if newline != -1:
                    handle.truncate(position - step + newline + 1)
                    break
                position -= step
            else:
                handle.truncate(0)
        _LOG.warning("%s ended with a partially written record; it was trimmed", path)
    except OSError:
        _LOG.error("could not check %s for a partially written record", path, exc_info=True)


def archive_from_environment(name: str, environ: Optional[Mapping[str, str]] = None) -> Optional[JsonlAuditArchive]:
    """The archive for log ``name`` when NOTEBOOK_API_SECURITY_AUDIT_ARCHIVE_DIR is set, else None. Every process
    start gets its own file, since each starts a new chain."""
    environ = os.environ if environ is None else environ
    directory = environ.get(ARCHIVE_DIR_ENV, "").strip()
    if not directory:
        return None
    started = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return JsonlAuditArchive(Path(directory) / f"{name}-{started}-{os.getpid()}.jsonl")


def verify_archived_chain(
    archive: JsonlAuditArchive,
    events: list,
    anchor_hash: str,
    first_sequence: int,
    genesis_hash: str,
    rehash: Callable[[object, str], str],
    load: Callable[[dict], object],
) -> bool:
    """True when the archived records chain from genesis without gaps and end exactly where the retained events
    begin (their checkpoint), and the retained events chain from there."""
    previous_hash, expected_sequence = genesis_hash, 0
    for record in archive.records():
        event = load(record)
        if event.sequence != expected_sequence or event.previous_hash != previous_hash:
            return False
        if event.record_hash != rehash(event, previous_hash):
            return False
        previous_hash, expected_sequence = event.record_hash, expected_sequence + 1
    if (previous_hash, expected_sequence) != (anchor_hash, first_sequence):
        return False
    return chain_is_intact(events, anchor_hash, first_sequence, rehash)
