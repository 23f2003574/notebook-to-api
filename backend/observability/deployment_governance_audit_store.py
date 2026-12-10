"""Durable SQLite storage for the governance audit trail.

The hash chain stays owned by GovernanceAuditService; this module only makes appends durable and
safe across threads and processes. Every append runs in one BEGIN IMMEDIATE transaction that reads
the chain head and writes the next record, so concurrent writers are serialized by SQLite and can
neither reuse a sequence number nor fork the chain. A small meta row remembers the chain head so a
purge (which deletes rows) cannot restart the chain.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

GENESIS_HASH = "0" * 64
_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_records (
    sequence INTEGER PRIMARY KEY,
    action TEXT NOT NULL, actor TEXT NOT NULL, resource TEXT NOT NULL, outcome TEXT NOT NULL,
    occurred_at TEXT NOT NULL, metadata TEXT NOT NULL,
    previous_hash TEXT NOT NULL, record_hash TEXT NOT NULL,
    mac TEXT NOT NULL DEFAULT ''
);
-- Filters (notebook history, action, outcome) page newest-first by sequence: these indexes let
-- SQLite walk only the matching rows instead of scanning the whole history. IF NOT EXISTS makes
-- this also the migration for databases created before the indexes existed.
CREATE INDEX IF NOT EXISTS idx_audit_resource_sequence ON audit_records (resource, sequence);
CREATE INDEX IF NOT EXISTS idx_audit_action_sequence ON audit_records (action, sequence);
CREATE INDEX IF NOT EXISTS idx_audit_outcome_sequence ON audit_records (outcome, sequence);
CREATE TABLE IF NOT EXISTS audit_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1), last_sequence INTEGER NOT NULL, last_hash TEXT NOT NULL,
    purged_through INTEGER NOT NULL DEFAULT 0,
    keyed_from INTEGER NOT NULL DEFAULT 0,
    head_mac TEXT NOT NULL DEFAULT ''
);
"""


class GovernanceAuditStorageError(RuntimeError):
    """The audit storage is misconfigured or unavailable (message is safe to show: no paths)."""

    configuration = False


class GovernanceAuditConfigurationError(GovernanceAuditStorageError):
    """The storage is configured wrongly (as opposed to failing while in use)."""

    configuration = True


class AuditKeyring:
    """Keyed integrity (HMAC-SHA256) for the audit chain.

    A plain SHA-256 chain proves records were not changed by accident or in part; anyone who can
    write the database can still rewrite every record and the head and recompute every hash. A
    keyed chain adds a tag only the key holder can compute: each record's `mac` covers its
    record_hash (which covers all its fields and the previous record), and the chain head (last
    sequence and hash, purge point, first keyed sequence) carries its own tag. Rewriting history
    without the key is detected by verification.

    Tags look like "v1:<epoch>:<hex>". The epoch names the key that made the tag: rotate by giving
    the new key a new epoch and listing earlier ones as previous keys, so old records still verify.
    The key itself is never returned, logged or stored."""

    FORMAT = "v1"

    def __init__(self, key: str, epoch: str = "1", previous: "dict[str, str] | None" = None) -> None:
        if len(key) < 16:
            raise GovernanceAuditConfigurationError(
                "NOTEBOOK2API_GOVERNANCE_AUDIT_HMAC_KEY must be at least 16 characters"
            )
        if not epoch or ":" in epoch or len(epoch) > 32:
            raise GovernanceAuditConfigurationError("the audit HMAC key epoch must be 1-32 characters without ':'")
        self._keys = {str(k): v for k, v in (previous or {}).items()}
        self._keys[epoch] = key
        self.epoch = epoch

    def _tag(self, epoch: str, message: str) -> str:
        digest = hmac.new(self._keys[epoch].encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{self.FORMAT}:{epoch}:{digest}"

    def record_mac(self, record_hash: str) -> str:
        return self._tag(self.epoch, f"record|{record_hash}")

    @staticmethod
    def _head_message(last_sequence, last_hash, purged_through, keyed_from) -> str:
        return f"head|{last_sequence}|{last_hash}|{purged_through}|{keyed_from}"

    def head_mac(self, last_sequence, last_hash, purged_through, keyed_from) -> str:
        return self._tag(self.epoch, self._head_message(last_sequence, last_hash, purged_through, keyed_from))

    def _check(self, stored: str, message: str):
        """True (valid), False (invalid) or None (made with a key this keyring does not have)."""
        parts = stored.split(":", 2)
        if len(parts) != 3 or parts[0] != self.FORMAT:
            return False
        if parts[1] not in self._keys:
            return None
        return hmac.compare_digest(stored, self._tag(parts[1], message))

    def checkpoint_mac(self, purged_through, purged_hash) -> str:
        """Tag for the archive checkpoint: the record hash the retained chain continues from."""
        return self._tag(self.epoch, f"checkpoint|{purged_through}|{purged_hash}")

    def check_checkpoint(self, stored: str, purged_through, purged_hash):
        return self._check(stored, f"checkpoint|{purged_through}|{purged_hash}")

    def archive_mac(self, digest: str) -> str:
        return self._tag(self.epoch, f"archive|{digest}")

    def check_archive(self, stored: str, digest: str):
        return self._check(stored, f"archive|{digest}")

    def check_record(self, stored: str, record_hash: str):
        return self._check(stored, f"record|{record_hash}")

    def check_head(self, stored: str, last_sequence, last_hash, purged_through, keyed_from):
        return self._check(stored, self._head_message(last_sequence, last_hash, purged_through, keyed_from))


class SqliteAuditStore:
    def __init__(self, path: str | Path, *, timeout_seconds: float = 30.0,
                 keyring: "AuditKeyring | None" = None, allow_key_loss: bool = False) -> None:
        self.keyring = keyring
        self._allow_key_loss = allow_key_loss
        self._path = Path(path)
        self._timeout = timeout_seconds
        self._local = threading.local()
        self._connections: dict[int, tuple[Any, sqlite3.Connection]] = {}  # id(connection) -> (owning thread, connection)
        self._connections_lock = threading.Lock()
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._initialize()
        except (OSError, sqlite3.Error) as exc:
            raise GovernanceAuditConfigurationError(
                f"governance audit database could not be opened ({type(exc).__name__}); check that "
                "NOTEBOOK2API_GOVERNANCE_DATABASE_PATH points to a writable location"
            ) from None

    def _initialize(self) -> None:
        """Create or upgrade the schema. Several processes may start against one new database at
        the same moment (workers, replicas): switching the journal mode and creating tables can then
        answer "locked" without waiting, so retry until the timeout instead of failing the start."""
        deadline = time.monotonic() + self._timeout
        while True:
            try:
                conn = self._connect()
                conn.execute("PRAGMA journal_mode=WAL")
                conn.executescript(_SCHEMA)
                conn.execute("INSERT OR IGNORE INTO audit_meta (id, last_sequence, last_hash) VALUES (1, 0, ?)", (GENESIS_HASH,))
                self._ensure_columns(conn)
                self._check_key_continuity(conn)
                from backend.persistence.sqlite_integrity import mark_initialized

                mark_initialized(self._path)  # from now on an emptied or vanished audit store is corruption, not a fresh start
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) and "busy" not in str(exc) or time.monotonic() > deadline:
                    raise
                time.sleep(0.05)

    @staticmethod
    def _ensure_columns(conn) -> None:
        """Upgrade a database created by an earlier version (each column is added once, whichever
        process gets there first)."""
        wanted = {
            "audit_meta": {"purged_through": "INTEGER NOT NULL DEFAULT 0", "keyed_from": "INTEGER NOT NULL DEFAULT 0",
                           "head_mac": "TEXT NOT NULL DEFAULT ''",
                           "purged_hash": "TEXT NOT NULL DEFAULT ''", "purged_mac": "TEXT NOT NULL DEFAULT ''"},
            "audit_records": {"mac": "TEXT NOT NULL DEFAULT ''"},
        }
        for table, columns in wanted.items():
            present = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for column, definition in columns.items():
                if column in present:
                    continue
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc):  # another process added it first
                        raise

    def _check_key_continuity(self, conn) -> None:
        """A database that holds keyed records must not silently continue without the key."""
        keyed_from = conn.execute("SELECT keyed_from FROM audit_meta WHERE id = 1").fetchone()[0]
        if keyed_from and self.keyring is None and not self._allow_key_loss:
            raise GovernanceAuditConfigurationError(
                "this audit database is protected by keyed integrity: set "
                "NOTEBOOK2API_GOVERNANCE_AUDIT_HMAC_KEY to the key it was written with (or, if that "
                "key is lost, NOTEBOOK2API_GOVERNANCE_AUDIT_ALLOW_KEY_LOSS=1 to continue without it; "
                "the earlier records can then no longer be verified)"
            )

    def _connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            # One connection per thread (a connection is only ever used by its own thread); check_same_thread is off so
            # the sweep below, or close(), may close the connection of a thread that has finished.
            from backend.persistence.sqlite_integrity import ensure_database_healthy, mark_initialized

            ensure_database_healthy(self._path)
            conn = sqlite3.connect(self._path, timeout=self._timeout, isolation_level=None, check_same_thread=False)
            mark_initialized(self._path)  # no-op until the first write has given the file content
            conn.row_factory = sqlite3.Row
            self._local.conn = conn
            with self._connections_lock:
                self._connections[id(conn)] = (threading.current_thread(), conn)  # not the thread id: those are reused
            self._close_finished_threads()
        return conn

    def _close_finished_threads(self) -> int:
        """Close the connections of threads that have ended (a worker pool that churns threads would otherwise leak one each)."""
        with self._connections_lock:
            dead = [ident for ident, (thread, _) in self._connections.items() if not thread.is_alive()]
            conns = [self._connections.pop(ident)[1] for ident in dead]
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        return len(conns)

    def open_connection_count(self) -> int:
        with self._connections_lock:
            return len(self._connections)

    def close(self) -> None:
        """Close every connection this store opened (all threads). The store reconnects on next use."""
        with self._connections_lock:
            conns = [conn for _, conn in self._connections.values()]
            self._connections.clear()
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        self._local = threading.local()

    def append(self, build: Callable[[int, str], Any]) -> Any:
        """Run build(next_sequence, previous_hash) -> record, and store it atomically."""
        return self._append(build, None)[0]

    def append_once(self, build: Callable[[int, str], Any], action: str, key: str) -> tuple[Any, bool]:
        """Like append, but when a record with this action and idempotency key already exists,
        return (that stored row, False) and write nothing. Checked inside the same transaction, so
        concurrent retries cannot both insert."""
        return self._append(build, (action, key))

    def _append(self, build, dedupe):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if dedupe is not None:
                    found = conn.execute(
                        "SELECT * FROM audit_records WHERE action = ? AND json_extract(metadata, '$.idempotency_key') = ? LIMIT 1",
                        dedupe,
                    ).fetchone()
                    if found is not None:
                        conn.execute("COMMIT")
                        item = dict(found)
                        item.pop("mac", None)
                        item["occurred_at"] = datetime.fromisoformat(item["occurred_at"])
                        item["metadata"] = json.loads(item["metadata"])
                        return item, False
                head = conn.execute(
                    "SELECT last_sequence, last_hash, purged_through, keyed_from FROM audit_meta WHERE id = 1").fetchone()
                if head["keyed_from"] and self.keyring is None and not self._allow_key_loss:
                    raise GovernanceAuditConfigurationError(
                        "this audit database requires its integrity key (NOTEBOOK2API_GOVERNANCE_AUDIT_HMAC_KEY)")
                record = build(head["last_sequence"] + 1, head["last_hash"])
                mac, head_mac, keyed_from = "", "", head["keyed_from"]
                if self.keyring is not None:
                    keyed_from = keyed_from or record.sequence
                    mac = self.keyring.record_mac(record.record_hash)
                    head_mac = self.keyring.head_mac(record.sequence, record.record_hash, head["purged_through"], keyed_from)
                conn.execute(
                    "INSERT INTO audit_records (sequence, action, actor, resource, outcome, occurred_at, metadata,"
                    " previous_hash, record_hash, mac) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (record.sequence, record.action, record.actor, record.resource, record.outcome,
                     record.occurred_at.isoformat(), json.dumps(dict(record.metadata)),
                     record.previous_hash, record.record_hash, mac),
                )
                conn.execute("UPDATE audit_meta SET last_sequence = ?, last_hash = ?, keyed_from = ?, head_mac = ? WHERE id = 1",
                             (record.sequence, record.record_hash, keyed_from, head_mac))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        except sqlite3.Error as exc:
            raise GovernanceAuditStorageError(f"governance audit write failed ({type(exc).__name__})") from None
        return record, True

    def head(self) -> dict:
        """The chain head the store remembers independently of the rows (for detecting lost records)."""
        try:
            return dict(self._connect().execute(
                "SELECT last_sequence, last_hash, purged_through, keyed_from, head_mac, purged_hash, purged_mac "
                "FROM audit_meta WHERE id = 1").fetchone())
        except sqlite3.Error as exc:
            raise GovernanceAuditStorageError(f"governance audit read failed ({type(exc).__name__})") from None

    def rows(self, sequence: int | None = None) -> list[dict]:
        try:
            conn = self._connect()
            if sequence is None:
                cur = conn.execute("SELECT * FROM audit_records ORDER BY sequence")
            else:
                cur = conn.execute("SELECT * FROM audit_records WHERE sequence = ?", (sequence,))
            out = []
            for row in cur.fetchall():
                item = dict(row)
                item.pop("mac", None)
                item["occurred_at"] = datetime.fromisoformat(item["occurred_at"])
                item["metadata"] = json.loads(item["metadata"])
                out.append(item)
            return out
        except sqlite3.Error as exc:
            raise GovernanceAuditStorageError(f"governance audit read failed ({type(exc).__name__})") from None

    def iter_rows(self, batch_size: int = 1000, with_mac: bool = False):
        """Yield every row in ascending sequence order, one keyset batch at a time, so a caller can
        walk an arbitrarily long history with memory bounded by the batch size."""
        after = 0
        while True:
            try:
                batch = self._connect().execute(
                    "SELECT * FROM audit_records WHERE sequence > ? ORDER BY sequence LIMIT ?",
                    (after, batch_size),
                ).fetchall()
            except sqlite3.Error as exc:
                raise GovernanceAuditStorageError(f"governance audit read failed ({type(exc).__name__})") from None
            if not batch:
                return
            for row in batch:
                item = dict(row)
                if not with_mac:
                    item.pop("mac", None)
                item["occurred_at"] = datetime.fromisoformat(item["occurred_at"])
                item["metadata"] = json.loads(item["metadata"])
                yield item
            after = batch[-1]["sequence"]

    def search(self, query) -> list[dict]:
        """Newest-first rows matching an AuditQuery, filtered and limited inside SQLite."""
        clauses, params = [], []
        for column, value in (("action", query.action), ("actor", query.actor),
                              ("resource", query.resource), ("outcome", query.outcome)):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        if query.resources is not None:
            clauses.append("resource IN (" + ",".join("?" * len(query.resources)) + ")")
            params.extend(query.resources)
        if query.before_sequence is not None:
            clauses.append("sequence < ?")
            params.append(query.before_sequence)
        if query.action_prefix is not None:
            escaped = query.action_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append("action LIKE ? ESCAPE '\\'")
            params.append(escaped + "%")
        sql = "SELECT * FROM audit_records"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY sequence DESC LIMIT ?"
        try:
            out = []
            for row in self._connect().execute(sql, (*params, query.limit)).fetchall():
                item = dict(row)
                item.pop("mac", None)
                item["occurred_at"] = datetime.fromisoformat(item["occurred_at"])
                item["metadata"] = json.loads(item["metadata"])
                out.append(item)
            return out
        except sqlite3.Error as exc:
            raise GovernanceAuditStorageError(f"governance audit read failed ({type(exc).__name__})") from None

    def clear(self) -> int:
        """Delete every row but keep the chain head, so a purge cannot restart the chain."""
        try:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                removed = conn.execute("DELETE FROM audit_records").rowcount
                conn.execute("UPDATE audit_meta SET purged_through = last_sequence, purged_hash = last_hash WHERE id = 1")
                if self.keyring is not None:
                    meta = conn.execute("SELECT last_sequence, last_hash, purged_through, keyed_from FROM audit_meta WHERE id = 1").fetchone()
                    if meta["keyed_from"]:
                        conn.execute("UPDATE audit_meta SET head_mac = ?, purged_mac = ? WHERE id = 1", (self.keyring.head_mac(
                            meta["last_sequence"], meta["last_hash"], meta["purged_through"], meta["keyed_from"]),
                            self.keyring.checkpoint_mac(meta["purged_through"], meta["last_hash"])))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            return removed
        except sqlite3.Error as exc:
            raise GovernanceAuditStorageError(f"governance audit purge failed ({type(exc).__name__})") from None

    def prune_through(self, sequence: int, record_hash: str) -> int:
        """Delete records 1..`sequence` (those still stored) and remember `record_hash` -- the hash of
        record `sequence` -- as the checkpoint the retained chain continues from, in one transaction.
        Refuses unless that record exists with that hash and a newer record remains, so the chain
        always keeps at least its newest record. Returns how many rows were removed."""
        try:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                meta = conn.execute(
                    "SELECT last_sequence, last_hash, purged_through, keyed_from FROM audit_meta WHERE id = 1").fetchone()
                row = conn.execute("SELECT record_hash FROM audit_records WHERE sequence = ?", (sequence,)).fetchone()
                if (row is None or row["record_hash"] != record_hash or sequence <= meta["purged_through"]
                        or sequence >= meta["last_sequence"]):
                    raise GovernanceAuditStorageError(
                        "the audit checkpoint does not match a stored record that can be pruned")
                removed = conn.execute("DELETE FROM audit_records WHERE sequence <= ?", (sequence,)).rowcount
                head_mac = purged_mac = ""
                if self.keyring is not None and meta["keyed_from"]:
                    head_mac = self.keyring.head_mac(meta["last_sequence"], meta["last_hash"], sequence, meta["keyed_from"])
                    purged_mac = self.keyring.checkpoint_mac(sequence, record_hash)
                conn.execute(
                    "UPDATE audit_meta SET purged_through = ?, purged_hash = ?, purged_mac = ?, "
                    "head_mac = CASE WHEN ? != '' THEN ? ELSE head_mac END WHERE id = 1",
                    (sequence, record_hash, purged_mac, head_mac, head_mac))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            return removed
        except sqlite3.Error as exc:
            raise GovernanceAuditStorageError(f"governance audit prune failed ({type(exc).__name__})") from None

    def count(self) -> int:
        return self._connect().execute("SELECT COUNT(*) FROM audit_records").fetchone()[0]


def _in_container(environ) -> bool:
    import os

    return bool(environ.get("KUBERNETES_SERVICE_HOST")) or os.path.exists("/.dockerenv")


def audit_storage_status(environ=None) -> dict:
    """Describe (without paths or credentials) whether audit storage is configured and durable.

    "durable" is only True for sqlite whose directory is not on a container's ephemeral layer. In a
    container the data directory must be a mounted volume; set NOTEBOOK2API_GOVERNANCE_VOLUME_PERSISTENT=1
    to assert that it is (the generated compose and Kubernetes files do)."""
    import os
    import tempfile

    environ = os.environ if environ is None else environ
    backend = environ.get("NOTEBOOK2API_GOVERNANCE_PERSISTENCE_BACKEND", "").strip().lower() or "memory"
    production = environ.get("NOTEBOOK2API_ENVIRONMENT", "").strip().lower() in {"production", "prod"}
    issues: list[str] = []
    if backend != "sqlite":
        issues.append("audit records are process-local and are lost on restart")
        return {"backend": backend, "durable": False, "production": production, "issues": issues, "keyed": False}
    path = Path(environ.get("NOTEBOOK2API_GOVERNANCE_DATABASE_PATH", "data/notebook2api.db")).resolve()
    asserted = environ.get("NOTEBOOK2API_GOVERNANCE_VOLUME_PERSISTENT", "").strip().lower() in {"1", "true", "yes"}
    if not asserted:
        tmp_roots = {Path(tempfile.gettempdir()).resolve(), Path("/tmp"), Path("/var/tmp")}
        if any(root == path or root in path.parents for root in tmp_roots):
            issues.append("the audit database is in a temporary directory")
        elif _in_container(environ):
            try:
                probe = path.parent
                while not probe.exists() and probe != probe.parent:
                    probe = probe.parent
                if os.stat(probe).st_dev == os.stat("/").st_dev:
                    issues.append(
                        "the audit database is on the container's ephemeral filesystem; mount a volume "
                        "there and set NOTEBOOK2API_GOVERNANCE_VOLUME_PERSISTENT=1"
                    )
            except OSError:
                pass
    keyed = bool(environ.get("NOTEBOOK2API_GOVERNANCE_AUDIT_HMAC_KEY", "").strip())
    return {"backend": backend, "durable": not issues, "production": production, "issues": issues, "keyed": keyed}


def validate_audit_storage_for_startup(environ=None) -> dict:
    """Fail fast on unusable production audit storage; otherwise return audit_storage_status()."""
    from .deployment_governance_audit import build_audit_service_from_env

    status = audit_storage_status(environ)
    # Refuse non-durable production storage before touching it: nothing should be created there.
    if status["production"] and status["backend"] == "sqlite" and not status["durable"]:
        raise GovernanceAuditConfigurationError(
            "production audit storage is not durable: " + "; ".join(status["issues"])
        )
    build_audit_service_from_env(environ)  # raises GovernanceAuditStorageError when misconfigured
    return status
