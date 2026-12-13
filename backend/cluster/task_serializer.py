from __future__ import annotations

import base64
import binascii
import hashlib
import json
import struct
import zlib
from dataclasses import dataclass
from typing import Optional

from fastapi import APIRouter, HTTPException

from backend.retention import retention_limit

SCHEMA_VERSION = "1.0"
SUPPORTED_FORMATS = ("json", "msgpack", "binary")

# Limits on what a task envelope may make this process allocate. The data arrives from the network, so a
# declared length, a compressed stream or a nesting level is checked before it is trusted.
MAX_ENCODED_BYTES_ENV = "NOTEBOOK_API_TASK_MAX_ENCODED_BYTES"
MAX_DECODED_BYTES_ENV = "NOTEBOOK_API_TASK_MAX_DECODED_BYTES"
MAX_DEPTH_ENV = "NOTEBOOK_API_TASK_MAX_DEPTH"
MAX_ITEMS_ENV = "NOTEBOOK_API_TASK_MAX_ITEMS"
DEFAULT_MAX_ENCODED_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_DECODED_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_DEPTH = 64
DEFAULT_MAX_ITEMS = 100_000
_MAX_ENVELOPE_FIELD_LENGTH = 1024


class TaskDecodingError(ValueError):
    """The serialized task is malformed or exceeds a decoding limit. Safe to show to the client."""


@dataclass(frozen=True)
class DecodingLimits:
    """Upper bounds applied while decoding an untrusted task body."""

    max_encoded_bytes: int = DEFAULT_MAX_ENCODED_BYTES
    max_decoded_bytes: int = DEFAULT_MAX_DECODED_BYTES
    max_depth: int = DEFAULT_MAX_DEPTH
    max_items: int = DEFAULT_MAX_ITEMS

    @classmethod
    def from_environment(cls) -> "DecodingLimits":
        return cls(
            max_encoded_bytes=retention_limit(MAX_ENCODED_BYTES_ENV, DEFAULT_MAX_ENCODED_BYTES),
            max_decoded_bytes=retention_limit(MAX_DECODED_BYTES_ENV, DEFAULT_MAX_DECODED_BYTES),
            max_depth=retention_limit(MAX_DEPTH_ENV, DEFAULT_MAX_DEPTH),
            max_items=retention_limit(MAX_ITEMS_ENV, DEFAULT_MAX_ITEMS),
        )


@dataclass(frozen=True)
class SerializationMetadata:
    """Describes how a task was encoded and how to verify it wasn't corrupted in transit."""

    format: str
    schema_version: str
    checksum: str
    size_bytes: int

    def to_dict(self) -> dict:
        return {
            "format": self.format,
            "schema_version": self.schema_version,
            "checksum": self.checksum,
            "size_bytes": self.size_bytes,
        }


@dataclass(frozen=True)
class SerializedTask:
    """A job packaged for transport: a routable envelope plus its encoded, checksummed body."""

    job_id: str
    capability: str
    priority: int
    policy: str
    payload: dict
    metadata: SerializationMetadata
    data: bytes

    def to_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "capability": self.capability,
            "priority": self.priority,
            "policy": self.policy,
            "payload": self.payload,
            "metadata": self.metadata.to_dict(),
            "data": base64.b64encode(self.data).decode("ascii"),
        }

    @classmethod
    def from_dict(cls, raw: dict, *, limits: Optional["DecodingLimits"] = None) -> "SerializedTask":
        """Rebuild an envelope from its JSON form, rejecting any field of the wrong type or size."""
        limits = limits or DecodingLimits()
        if not isinstance(raw, dict):
            raise TaskDecodingError("serialized task must be a JSON object")
        metadata = _require(raw, "metadata", dict)
        payload = raw.get("payload", {})
        if not isinstance(payload, dict):
            raise TaskDecodingError("field 'payload' must be an object")
        priority = raw.get("priority", 0)
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise TaskDecodingError("field 'priority' must be an integer")
        policy = raw.get("policy", "least_loaded")
        if policy is not None and not isinstance(policy, str):
            raise TaskDecodingError("field 'policy' must be a string")
        size_bytes = _require(metadata, "size_bytes", int)
        if isinstance(size_bytes, bool) or size_bytes < 0:
            raise TaskDecodingError("field 'metadata.size_bytes' must be a non-negative integer")
        encoded = _require(raw, "data", str)
        # base64 inflates by 4/3; refuse before decoding rather than after allocating the bytes.
        if len(encoded) > (limits.max_encoded_bytes * 4) // 3 + 4:
            raise TaskDecodingError(f"serialized task data exceeds {limits.max_encoded_bytes} bytes")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise TaskDecodingError("field 'data' is not valid base64") from exc
        return cls(
            job_id=_require_text(raw, "job_id"),
            capability=_require_text(raw, "capability"),
            priority=priority,
            policy=policy,
            payload=payload,
            metadata=SerializationMetadata(
                format=_require_text(metadata, "format", "metadata."),
                schema_version=_require_text(metadata, "schema_version", "metadata."),
                checksum=_require_text(metadata, "checksum", "metadata."),
                size_bytes=size_bytes,
            ),
            data=data,
        )


def _require(mapping: dict, key: str, kind: type, prefix: str = ""):
    if key not in mapping:
        raise TaskDecodingError(f"missing field '{prefix}{key}'")
    value = mapping[key]
    if not isinstance(value, kind):
        raise TaskDecodingError(f"field '{prefix}{key}' must be of type {kind.__name__}")
    return value


def _require_text(mapping: dict, key: str, prefix: str = "") -> str:
    value = _require(mapping, key, str, prefix)
    if len(value) > _MAX_ENVELOPE_FIELD_LENGTH:
        raise TaskDecodingError(f"field '{prefix}{key}' exceeds {_MAX_ENVELOPE_FIELD_LENGTH} characters")
    return value


class TaskSerializationEngine:
    """Packages dispatch jobs into a transportable envelope and reconstructs them on the other end."""

    def __init__(self, limits: Optional[DecodingLimits] = None) -> None:
        self._limits = limits

    @property
    def limits(self) -> DecodingLimits:
        # Read lazily so an operator's environment override applies without re-importing the module.
        return self._limits if self._limits is not None else DecodingLimits.from_environment()

    def encode(self, format: str, body: dict) -> bytes:
        if format == "json":
            return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if format == "msgpack":
            return _msgpack_encode(body)
        if format == "binary":
            return zlib.compress(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        raise ValueError(f"unsupported serialization format '{format}'; expected one of {SUPPORTED_FORMATS}")

    def decode(self, format: str, data: bytes) -> dict:
        """Decode an untrusted body. Every malformed or oversized input raises TaskDecodingError."""
        if format not in SUPPORTED_FORMATS:
            raise ValueError(f"unsupported serialization format '{format}'; expected one of {SUPPORTED_FORMATS}")
        limits = self.limits
        if len(data) > limits.max_encoded_bytes:
            raise TaskDecodingError(f"serialized task data exceeds {limits.max_encoded_bytes} bytes")
        if format == "msgpack":
            value = _MsgpackDecoder(data, limits).decode()
        else:
            raw = _bounded_decompress(data, limits.max_decoded_bytes) if format == "binary" else data
            if len(raw) > limits.max_decoded_bytes:
                raise TaskDecodingError(f"decoded task data exceeds {limits.max_decoded_bytes} bytes")
            value = _bounded_json_loads(raw, limits)
        if not isinstance(value, dict):
            raise TaskDecodingError("decoded task body must be an object")
        return value

    def serialize(
        self,
        job_id: str,
        capability: str,
        payload: Optional[dict] = None,
        *,
        priority: int = 0,
        policy: str = "least_loaded",
        format: str = "json",
    ) -> SerializedTask:
        if format not in SUPPORTED_FORMATS:
            raise ValueError(f"unsupported serialization format '{format}'; expected one of {SUPPORTED_FORMATS}")

        body = {
            "job_id": job_id,
            "capability": capability,
            "priority": priority,
            "policy": policy,
            "payload": payload or {},
        }
        data = self.encode(format, body)
        metadata = SerializationMetadata(
            format=format,
            schema_version=SCHEMA_VERSION,
            checksum=hashlib.sha256(data).hexdigest(),
            size_bytes=len(data),
        )
        return SerializedTask(
            job_id=job_id,
            capability=capability,
            priority=priority,
            policy=policy,
            payload=payload or {},
            metadata=metadata,
            data=data,
        )

    def deserialize(self, task: SerializedTask) -> dict:
        if task.metadata.schema_version != SCHEMA_VERSION:
            raise ValueError(f"unsupported schema version '{task.metadata.schema_version}'")

        actual_checksum = hashlib.sha256(task.data).hexdigest()
        if actual_checksum != task.metadata.checksum:
            raise ValueError("checksum mismatch: serialized task data may be corrupted")

        body = self.decode(task.metadata.format, task.data)
        for attr in ("job_id", "capability", "priority", "policy"):
            if body.get(attr) != getattr(task, attr):
                raise ValueError(f"envelope field '{attr}' does not match encoded payload")
        return body


# --- minimal MessagePack codec (subset: nil, bool, int, float, str, bytes, list, dict) ---


def _msgpack_encode(value) -> bytes:
    if value is None:
        return b"\xc0"
    if value is False:
        return b"\xc2"
    if value is True:
        return b"\xc3"
    if isinstance(value, int):
        return _msgpack_encode_int(value)
    if isinstance(value, float):
        return b"\xcb" + struct.pack(">d", value)
    if isinstance(value, str):
        return _msgpack_encode_str(value)
    if isinstance(value, bytes):
        return _msgpack_encode_bytes(value)
    if isinstance(value, (list, tuple)):
        return _msgpack_encode_array(value)
    if isinstance(value, dict):
        return _msgpack_encode_map(value)
    raise TypeError(f"unsupported type for msgpack encoding: {type(value)!r}")


def _msgpack_encode_int(n: int) -> bytes:
    if 0 <= n <= 127:
        return struct.pack("B", n)
    if -32 <= n < 0:
        return struct.pack("b", n)
    return b"\xd3" + struct.pack(">q", n)


def _msgpack_encode_str(value: str) -> bytes:
    encoded = value.encode("utf-8")
    length = len(encoded)
    if length < 32:
        return struct.pack("B", 0xA0 | length) + encoded
    if length < 256:
        return b"\xd9" + struct.pack("B", length) + encoded
    if length < 65536:
        return b"\xda" + struct.pack(">H", length) + encoded
    return b"\xdb" + struct.pack(">I", length) + encoded


def _msgpack_encode_bytes(value: bytes) -> bytes:
    length = len(value)
    if length < 256:
        return b"\xc4" + struct.pack("B", length) + value
    if length < 65536:
        return b"\xc5" + struct.pack(">H", length) + value
    return b"\xc6" + struct.pack(">I", length) + value


def _msgpack_encode_array(items) -> bytes:
    length = len(items)
    if length < 16:
        header = struct.pack("B", 0x90 | length)
    elif length < 65536:
        header = b"\xdc" + struct.pack(">H", length)
    else:
        header = b"\xdd" + struct.pack(">I", length)
    return header + b"".join(_msgpack_encode(item) for item in items)


def _msgpack_encode_map(mapping: dict) -> bytes:
    items = sorted(mapping.items(), key=lambda pair: pair[0])
    length = len(items)
    if length < 16:
        header = struct.pack("B", 0x80 | length)
    elif length < 65536:
        header = b"\xde" + struct.pack(">H", length)
    else:
        header = b"\xdf" + struct.pack(">I", length)
    body = b"".join(_msgpack_encode(key) + _msgpack_encode(val) for key, val in items)
    return header + body


def _bounded_decompress(data: bytes, max_output: int) -> bytes:
    """Inflate `data`, refusing (before allocating it) any output larger than `max_output` bytes."""
    inflater = zlib.decompressobj()
    try:
        out = inflater.decompress(data, max_output + 1)
    except zlib.error as exc:
        raise TaskDecodingError("serialized task data is not a valid zlib stream") from exc
    if len(out) > max_output or inflater.unconsumed_tail:
        raise TaskDecodingError(f"decompressed task data exceeds {max_output} bytes")
    if not inflater.eof:
        raise TaskDecodingError("serialized task data is a truncated zlib stream")
    if inflater.unused_data:
        raise TaskDecodingError("trailing bytes after the zlib stream")
    return out


def _bounded_json_loads(raw: bytes, limits: DecodingLimits):
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TaskDecodingError("serialized task data is not valid UTF-8") from exc
    # json's C decoder recurses once per nesting level: count the depth up front so a deeply nested document
    # is refused instead of reaching the interpreter's recursion limit.
    _check_json_depth(text, limits.max_depth)
    try:
        value = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise TaskDecodingError("serialized task data is not valid JSON") from exc
    _check_items(value, limits.max_items)
    return value


def _check_json_depth(text: str, max_depth: int) -> None:
    depth = 0
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > max_depth:
                raise TaskDecodingError(f"serialized task data nests deeper than {max_depth} levels")
        elif char in "]}":
            depth -= 1


def _check_items(value, max_items: int) -> None:
    count = 0
    stack = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            count += len(current)
            stack.extend(current.values())
        elif isinstance(current, list):
            count += len(current)
            stack.extend(current)
        if count > max_items:
            raise TaskDecodingError(f"serialized task data holds more than {max_items} elements")


class _MsgpackDecoder:
    """Decodes the MessagePack subset above, checking every declared length against the bytes actually present
    and bounding depth, total element count and decoded size."""

    def __init__(self, data: bytes, limits: DecodingLimits) -> None:
        self._data = data
        self._limits = limits
        self._items = 0
        self._decoded_bytes = 0

    def decode(self):
        value, offset = self._decode_at(0, 0)
        if offset != len(self._data):
            raise TaskDecodingError("trailing bytes after msgpack value")
        return value

    def _need(self, offset: int, size: int) -> None:
        if size < 0 or offset + size > len(self._data):
            raise TaskDecodingError("truncated msgpack data")

    def _unpack(self, fmt: str, offset: int):
        size = struct.calcsize(fmt)
        self._need(offset, size)
        (value,) = struct.unpack_from(fmt, self._data, offset)
        return value, offset + size

    def _take(self, offset: int, length: int) -> tuple:
        self._need(offset, length)
        self._decoded_bytes += length
        if self._decoded_bytes > self._limits.max_decoded_bytes:
            raise TaskDecodingError(f"decoded task data exceeds {self._limits.max_decoded_bytes} bytes")
        return self._data[offset : offset + length], offset + length

    def _text(self, offset: int, length: int) -> tuple:
        raw, offset = self._take(offset, length)
        try:
            return raw.decode("utf-8"), offset
        except UnicodeDecodeError as exc:
            raise TaskDecodingError("msgpack string is not valid UTF-8") from exc

    def _count(self, offset: int, length: int, per_item: int) -> None:
        # Every element needs at least one byte, so a declared length longer than what is left is a lie.
        self._need(offset, length * per_item)
        self._items += length
        if self._items > self._limits.max_items:
            raise TaskDecodingError(f"serialized task data holds more than {self._limits.max_items} elements")

    def _decode_at(self, offset: int, depth: int):
        self._need(offset, 1)
        prefix = self._data[offset]
        offset += 1

        if prefix == 0xC0:
            return None, offset
        if prefix == 0xC2:
            return False, offset
        if prefix == 0xC3:
            return True, offset
        if prefix <= 0x7F:
            return prefix, offset
        if prefix >= 0xE0:
            return prefix - 256, offset
        if prefix == 0xD3:
            return self._unpack(">q", offset)
        if prefix == 0xCB:
            return self._unpack(">d", offset)
        if 0xA0 <= prefix <= 0xBF:
            return self._text(offset, prefix & 0x1F)
        if prefix in _STR_LENGTHS:
            length, offset = self._unpack(_STR_LENGTHS[prefix], offset)
            return self._text(offset, length)
        if prefix in _BIN_LENGTHS:
            length, offset = self._unpack(_BIN_LENGTHS[prefix], offset)
            return self._take(offset, length)
        if 0x90 <= prefix <= 0x9F:
            return self._array(offset, prefix & 0x0F, depth)
        if prefix in _ARRAY_LENGTHS:
            length, offset = self._unpack(_ARRAY_LENGTHS[prefix], offset)
            return self._array(offset, length, depth)
        if 0x80 <= prefix <= 0x8F:
            return self._map(offset, prefix & 0x0F, depth)
        if prefix in _MAP_LENGTHS:
            length, offset = self._unpack(_MAP_LENGTHS[prefix], offset)
            return self._map(offset, length, depth)
        raise TaskDecodingError(f"unsupported msgpack prefix byte: {prefix:#x}")

    def _enter(self, depth: int) -> int:
        if depth + 1 > self._limits.max_depth:
            raise TaskDecodingError(f"serialized task data nests deeper than {self._limits.max_depth} levels")
        return depth + 1

    def _array(self, offset: int, length: int, depth: int):
        depth = self._enter(depth)
        self._count(offset, length, 1)
        items = []
        for _ in range(length):
            value, offset = self._decode_at(offset, depth)
            items.append(value)
        return items, offset

    def _map(self, offset: int, length: int, depth: int):
        depth = self._enter(depth)
        self._count(offset, length, 2)
        result: dict = {}
        for _ in range(length):
            key, offset = self._decode_at(offset, depth)
            if not isinstance(key, (str, int, float, bool, bytes)) and key is not None:
                raise TaskDecodingError("msgpack map keys must be scalars")
            value, offset = self._decode_at(offset, depth)
            result[key] = value
        return result, offset


_STR_LENGTHS = {0xD9: "B", 0xDA: ">H", 0xDB: ">I"}
_BIN_LENGTHS = {0xC4: "B", 0xC5: ">H", 0xC6: ">I"}
_ARRAY_LENGTHS = {0xDC: ">H", 0xDD: ">I"}
_MAP_LENGTHS = {0xDE: ">H", 0xDF: ">I"}


def _msgpack_decode(data: bytes, limits: Optional[DecodingLimits] = None):
    return _MsgpackDecoder(data, limits or DecodingLimits()).decode()


_task_serialization_engine = TaskSerializationEngine()


def get_task_serialization_engine() -> TaskSerializationEngine:
    return _task_serialization_engine


router = APIRouter(prefix="/cluster/tasks", tags=["task-serializer"])


@router.post("/serialize")
def serialize_endpoint(payload: dict) -> dict:
    try:
        task = _task_serialization_engine.serialize(
            job_id=payload["job_id"],
            capability=payload["capability"],
            payload=payload.get("payload", {}),
            priority=payload.get("priority", 0),
            policy=payload.get("policy", "least_loaded"),
            format=payload.get("format", "json"),
        )
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return task.to_dict()


@router.post("/deserialize")
def deserialize_endpoint(payload: dict) -> dict:
    engine = _task_serialization_engine
    try:
        task = SerializedTask.from_dict(payload, limits=engine.limits)
        body = engine.deserialize(task)
    except ValueError as exc:
        # TaskDecodingError and the engine's own checks (schema version, checksum, envelope mismatch) carry
        # messages written for the client; nothing else is allowed to surface as a 500.
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return body


@router.get("/formats")
def list_formats_endpoint() -> list:
    return list(SUPPORTED_FORMATS)
