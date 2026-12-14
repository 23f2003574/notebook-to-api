"""Signing-key lifecycle and revocation bookkeeping shared by the two JWT token implementations.

Signing key. Both token services used to sign with ``secrets.token_hex(32)`` drawn per process unless a caller
passed a key, so every restart, and every second worker process, silently invalidated all tokens issued before.
The key is now resolved, in order, from the explicit argument, NOTEBOOK_API_JWT_SECRET_KEY, or the file named by
NOTEBOOK_API_JWT_SECRET_KEY_FILE (created atomically with a fresh random key, mode 0600, if it does not exist yet). Keys from
the environment or a file must be at least 32 characters. Only when none is configured is an ephemeral key
generated, and that is logged as a warning.

Revocations. A revoked token id only has to be remembered until the token would have expired anyway; after that
the expiry check rejects it. ``RevocationList`` keeps each id with that expiry and, once it holds more than
NOTEBOOK_API_JWT_REVOCATION_PRUNE_AT entries (default 10000), forgets those whose expiry has passed, so the list is
bounded by the number of revoked tokens that are still unexpired instead of growing for the life of the process.
"""
from __future__ import annotations

import heapq
import logging
import os
import secrets
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Mapping, Optional

from backend.retention import retention_limit

_LOG = logging.getLogger(__name__)

KEY_ENV = "NOTEBOOK_API_JWT_SECRET_KEY"
KEY_FILE_ENV = "NOTEBOOK_API_JWT_SECRET_KEY_FILE"
PRUNE_AT_ENV = "NOTEBOOK_API_JWT_REVOCATION_PRUNE_AT"
REFRESH_MAX_ENV = "NOTEBOOK_API_JWT_REFRESH_TOKENS_MAX"
DEFAULT_MAX_REFRESH_TOKENS = 100_000
MIN_CONFIGURED_KEY_LENGTH = 32


class SigningKeyConfigurationError(ValueError):
    """The configured JWT signing key is unusable. The message never contains the key."""


def resolve_signing_key(explicit: Optional[str], environ: Optional[Mapping[str, str]] = None) -> tuple:
    """(key bytes, source) where source is "argument", "environment", "file" or "ephemeral"."""
    if explicit:
        return explicit.encode("utf-8"), "argument"
    environ = os.environ if environ is None else environ
    value = environ.get(KEY_ENV, "").strip()
    if value:
        _require_strong(value, KEY_ENV)
        return value.encode("utf-8"), "environment"
    path = environ.get(KEY_FILE_ENV, "").strip()
    if path:
        return _key_from_file(Path(path)).encode("utf-8"), "file"
    _LOG.warning(
        "no JWT signing key configured (%s or %s): using an ephemeral key, so tokens will not survive a restart "
        "and will not be accepted by any other worker process", KEY_ENV, KEY_FILE_ENV,
    )
    return secrets.token_hex(32).encode("utf-8"), "ephemeral"


def _require_strong(value: str, where: str) -> None:
    if len(value) < MIN_CONFIGURED_KEY_LENGTH:
        raise SigningKeyConfigurationError(
            f"the JWT signing key from {where} must be at least {MIN_CONFIGURED_KEY_LENGTH} characters"
        )


def _key_from_file(path: Path) -> str:
    if not path.exists():
        _publish_new_key(path)
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise SigningKeyConfigurationError(f"cannot read the JWT signing key file named by {KEY_FILE_ENV}") from exc
    if not value:
        # An emptied file (an operator mistake): never sign with "".
        raise SigningKeyConfigurationError(f"the JWT signing key file named by {KEY_FILE_ENV} is empty")
    _require_strong(value, KEY_FILE_ENV)
    return value


def _publish_new_key(path: Path) -> None:
    """Create the key file with a complete key, atomically. The key is written and fsynced to a private temporary
    file in the same directory, then hard-linked to the final name, which fails if the name already exists. So the
    final file is never observable empty or half-written, an existing key is never replaced, and when several
    processes start together exactly one key wins and every process reads that one."""
    try:
        descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    except OSError as exc:
        raise SigningKeyConfigurationError(f"cannot create the JWT signing key file named by {KEY_FILE_ENV}") from exc
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:  # mkstemp creates it with mode 0600
            handle.write(secrets.token_hex(32) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            return  # another process published first: use its key
        _fsync_directory(path.parent)
    except OSError as exc:
        raise SigningKeyConfigurationError(f"cannot create the JWT signing key file named by {KEY_FILE_ENV}") from exc
    finally:
        try:
            os.unlink(temporary)
        except OSError:
            pass


def _fsync_directory(directory: Path) -> None:
    try:
        descriptor = os.open(directory, os.O_RDONLY)
    except OSError:
        return  # not supported here (for example on some platforms); the file itself is already durable
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


class RevocationList:
    """Revoked token ids, each kept until the token's own expiry has passed. Not thread-safe: callers hold a lock.

    Expired entries are only swept once the list outgrows its prune threshold, never on every call: a revoked id
    must stay known for as long as any caller may still validate that token at a time before its expiry.
    """

    def __init__(self, prune_at: Optional[int] = None) -> None:
        self.prune_at = prune_at or retention_limit(PRUNE_AT_ENV, 10_000)
        self._expiry: dict = {}
        self._heap: list = []

    def add(self, token_id: str, expires_at: datetime, *, now: datetime) -> None:
        previous = self._expiry.get(token_id)
        if previous is None or expires_at > previous:
            self._expiry[token_id] = expires_at
            heapq.heappush(self._heap, (expires_at, token_id))
        if len(self._heap) > self.prune_at:
            self.prune(now)

    def __contains__(self, token_id: str) -> bool:
        return token_id in self._expiry

    def prune(self, now: datetime) -> int:
        """Forget revocations of tokens that expired before ``now``. Returns how many were forgotten."""
        forgotten = 0
        while self._heap and self._heap[0][0] <= now:
            expires_at, token_id = heapq.heappop(self._heap)
            if self._expiry.get(token_id) == expires_at:
                del self._expiry[token_id]
                forgotten += 1
        return forgotten

    def __len__(self) -> int:
        return len(self._expiry)


class RefreshTokenStore:
    """Live refresh tokens, expired in amortised time and capped in number. Not thread-safe: callers hold a lock.

    Each token is indexed by its expiry in a heap, so pruning only looks at tokens that have actually expired instead
    of scanning the whole table on every issue. At most ``max_tokens`` (NOTEBOOK_API_JWT_REFRESH_TOKENS_MAX, default
    100000) are live; past that the token closest to expiry is evicted, and an evicted token, like an expired, redeemed
    or revoked one, is simply unknown and can never be redeemed again.
    """

    def __init__(self, max_tokens: Optional[int] = None) -> None:
        self.max_tokens = max_tokens or retention_limit(REFRESH_MAX_ENV, DEFAULT_MAX_REFRESH_TOKENS)
        self._records: dict = {}
        self._heap: list = []
        self.evicted = 0
        self.expired = 0

    def add(self, token: str, record: dict, *, now: datetime) -> None:
        self.prune(now)
        self._records[token] = record
        heapq.heappush(self._heap, (record["expires_at"], token))
        while len(self._records) > self.max_tokens:
            self._drop_next(count_as="evicted")
        if len(self._heap) > 2 * len(self._records) + 1024:
            # Entries for redeemed or revoked tokens linger in the heap until their expiry; rebuild so it stays
            # proportional to the live tokens.
            self._heap = [(record["expires_at"], token) for token, record in self._records.items()]
            heapq.heapify(self._heap)

    def prune(self, now: datetime) -> int:
        """Forget tokens that expired at or before ``now``. Touches only expired heap entries."""
        dropped = 0
        while self._heap and self._heap[0][0] <= now:
            if self._drop_next(count_as="expired"):
                dropped += 1
        return dropped

    def _drop_next(self, *, count_as: str) -> bool:
        expires_at, token = heapq.heappop(self._heap)
        record = self._records.get(token)
        if record is None or record["expires_at"] != expires_at:
            return False  # already redeemed or revoked
        del self._records[token]
        setattr(self, count_as, getattr(self, count_as) + 1)
        return True

    def pop(self, token: str, default=None):
        return self._records.pop(token, default)

    def __contains__(self, token: str) -> bool:
        return token in self._records

    def __len__(self) -> int:
        return len(self._records)
