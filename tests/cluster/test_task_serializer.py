import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.cluster.task_serializer import (
    SerializationMetadata,
    SerializedTask,
    TaskSerializationEngine,
    SUPPORTED_FORMATS,
    router as task_serializer_router,
)


@pytest.fixture
def engine() -> TaskSerializationEngine:
    return TaskSerializationEngine()


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(task_serializer_router)
    return TestClient(app)


SAMPLE_PAYLOAD = {
    "notebook": "analysis.ipynb",
    "cell_count": 12,
    "timeout_seconds": 30.5,
    "retry": True,
    "tags": ["gpu", "batch"],
    "options": {"verbose": False, "seed": None},
}


@pytest.mark.parametrize("format", SUPPORTED_FORMATS)
def test_serialize_round_trips_through_deserialize(engine: TaskSerializationEngine, format: str):
    task = engine.serialize("job-1", "parse", SAMPLE_PAYLOAD, priority=5, policy="priority", format=format)

    body = engine.deserialize(task)

    assert body["job_id"] == "job-1"
    assert body["capability"] == "parse"
    assert body["priority"] == 5
    assert body["policy"] == "priority"
    assert body["payload"] == SAMPLE_PAYLOAD


def test_serialize_produces_metadata(engine: TaskSerializationEngine):
    task = engine.serialize("job-1", "parse", {"a": 1})

    assert isinstance(task.metadata, SerializationMetadata)
    assert task.metadata.format == "json"
    assert task.metadata.schema_version == "1.0"
    assert task.metadata.size_bytes == len(task.data)


def test_serialize_is_deterministic(engine: TaskSerializationEngine):
    first = engine.serialize("job-1", "parse", SAMPLE_PAYLOAD)
    second = engine.serialize("job-1", "parse", SAMPLE_PAYLOAD)

    assert first.data == second.data
    assert first.metadata.checksum == second.metadata.checksum


def test_serialize_rejects_unsupported_format(engine: TaskSerializationEngine):
    with pytest.raises(ValueError):
        engine.serialize("job-1", "parse", {}, format="xml")


def test_encode_decode_json_round_trip(engine: TaskSerializationEngine):
    data = engine.encode("json", SAMPLE_PAYLOAD)

    assert engine.decode("json", data) == SAMPLE_PAYLOAD


def test_encode_decode_msgpack_round_trip(engine: TaskSerializationEngine):
    data = engine.encode("msgpack", SAMPLE_PAYLOAD)

    assert engine.decode("msgpack", data) == SAMPLE_PAYLOAD


def test_encode_decode_binary_round_trip(engine: TaskSerializationEngine):
    data = engine.encode("binary", SAMPLE_PAYLOAD)

    assert engine.decode("binary", data) == SAMPLE_PAYLOAD


def test_binary_format_is_compressed_smaller_than_json_for_repetitive_payload(engine: TaskSerializationEngine):
    repetitive = {"chunks": ["x" * 200] * 20}

    json_data = engine.encode("json", repetitive)
    binary_data = engine.encode("binary", repetitive)

    assert len(binary_data) < len(json_data)


def test_deserialize_detects_tampered_data(engine: TaskSerializationEngine):
    task = engine.serialize("job-1", "parse", {"a": 1})
    tampered = SerializedTask(
        job_id=task.job_id,
        capability=task.capability,
        priority=task.priority,
        policy=task.policy,
        payload=task.payload,
        metadata=task.metadata,
        data=task.data + b"\x00",
    )

    with pytest.raises(ValueError):
        engine.deserialize(tampered)


def test_deserialize_detects_mismatched_envelope(engine: TaskSerializationEngine):
    task = engine.serialize("job-1", "parse", {"a": 1})
    mismatched = SerializedTask(
        job_id="job-2",
        capability=task.capability,
        priority=task.priority,
        policy=task.policy,
        payload=task.payload,
        metadata=task.metadata,
        data=task.data,
    )

    with pytest.raises(ValueError):
        engine.deserialize(mismatched)


def test_deserialize_rejects_unsupported_schema_version(engine: TaskSerializationEngine):
    task = engine.serialize("job-1", "parse", {"a": 1})
    old_schema = SerializedTask(
        job_id=task.job_id,
        capability=task.capability,
        priority=task.priority,
        policy=task.policy,
        payload=task.payload,
        metadata=SerializationMetadata(
            format=task.metadata.format,
            schema_version="0.1",
            checksum=task.metadata.checksum,
            size_bytes=task.metadata.size_bytes,
        ),
        data=task.data,
    )

    with pytest.raises(ValueError):
        engine.deserialize(old_schema)


def test_serialized_task_to_dict_and_from_dict_round_trip(engine: TaskSerializationEngine):
    task = engine.serialize("job-1", "parse", SAMPLE_PAYLOAD, format="msgpack")

    restored = SerializedTask.from_dict(task.to_dict())

    assert restored == task
    assert engine.deserialize(restored)["payload"] == SAMPLE_PAYLOAD


def test_api_serialize(client: TestClient):
    response = client.post(
        "/cluster/tasks/serialize",
        json={"job_id": "job-1", "capability": "parse", "payload": {"a": 1}},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["job_id"] == "job-1"
    assert body["metadata"]["format"] == "json"


def test_api_serialize_missing_field_returns_422(client: TestClient):
    response = client.post("/cluster/tasks/serialize", json={"capability": "parse"})

    assert response.status_code == 422


def test_api_serialize_unsupported_format_returns_422(client: TestClient):
    response = client.post(
        "/cluster/tasks/serialize",
        json={"job_id": "job-1", "capability": "parse", "format": "xml"},
    )

    assert response.status_code == 422


def test_api_deserialize_round_trips_serialize_response(client: TestClient):
    serialize_response = client.post(
        "/cluster/tasks/serialize",
        json={"job_id": "job-1", "capability": "parse", "payload": {"a": 1}, "format": "msgpack"},
    )

    response = client.post("/cluster/tasks/deserialize", json=serialize_response.json())

    assert response.status_code == 200
    assert response.json()["payload"] == {"a": 1}


def test_api_deserialize_detects_tampered_data(client: TestClient):
    serialized = client.post(
        "/cluster/tasks/serialize",
        json={"job_id": "job-1", "capability": "parse"},
    ).json()
    serialized["data"] = serialized["data"][:-2] + ("AA" if serialized["data"][-2:] != "AA" else "BB")

    response = client.post("/cluster/tasks/deserialize", json=serialized)

    assert response.status_code == 422


def test_api_formats(client: TestClient):
    response = client.get("/cluster/tasks/formats")

    assert response.status_code == 200
    assert response.json() == list(SUPPORTED_FORMATS)


# --- bounded, defensive decoding of untrusted task envelopes ---

import base64 as _b64
import hashlib as _hashlib
import zlib as _zlib

from backend.cluster.task_serializer import DecodingLimits, TaskDecodingError, _msgpack_encode


def _envelope(fmt: str, body: bytes, **overrides) -> dict:
    envelope = {
        "job_id": "job-1",
        "capability": "parse",
        "priority": 0,
        "policy": "least_loaded",
        "metadata": {
            "format": fmt,
            "schema_version": "1.0",
            "checksum": _hashlib.sha256(body).hexdigest(),
            "size_bytes": len(body),
        },
        "data": _b64.b64encode(body).decode("ascii"),
    }
    envelope.update(overrides)
    return envelope


@pytest.mark.parametrize(
    "fmt, data",
    [
        ("msgpack", b"\x92\x01"),  # array of two, only one element present
        ("msgpack", b"\xdb\xff\xff\xff\xff"),  # str32 whose declared length exceeds the buffer
        ("msgpack", b"\xdd\xff\xff\xff\xff\xc0"),  # array32 declaring four billion elements
        ("msgpack", b"\xd3\x00\x01"),  # int64 with two of its eight bytes
        ("msgpack", b"\x91" * 5000 + b"\xc0"),  # 5000 levels of nesting
        ("msgpack", b"\x81\x90\x01"),  # a map whose key is an (unhashable) array
        ("msgpack", b"\xa2\xff\xfe"),  # invalid UTF-8 in a string
        ("msgpack", b""),
        ("binary", b"not zlib at all"),
        ("binary", _zlib.compress(b'{"job_id": "job-1"}')[:-4]),  # truncated stream
        ("json", b"[" * 5000 + b"]" * 5000),
        ("json", b"\xff\xfe"),
    ],
)
def test_malformed_task_data_is_a_422_not_a_500(fmt: str, data: bytes):
    app = FastAPI()
    app.include_router(task_serializer_router)
    client = TestClient(app, raise_server_exceptions=False)

    response = client.post("/cluster/tasks/deserialize", json=_envelope(fmt, data))

    assert response.status_code == 422, response.text
    assert "Traceback" not in response.text


@pytest.mark.parametrize(
    "overrides",
    [
        {"metadata": 5},
        {"metadata": {"format": "json"}},
        {"data": 7},
        {"data": "!!!not-base64!!!"},
        {"priority": "high"},
        {"payload": []},
        {"job_id": None},
        {"job_id": "j" * 5000},
    ],
)
def test_malformed_envelope_fields_are_a_422(overrides: dict):
    app = FastAPI()
    app.include_router(task_serializer_router)
    client = TestClient(app, raise_server_exceptions=False)

    response = client.post("/cluster/tasks/deserialize", json=_envelope("json", b"{}", **overrides))

    assert response.status_code == 422, response.text


def test_a_decompression_bomb_is_refused_before_it_is_inflated():
    limits = DecodingLimits(max_decoded_bytes=1024 * 1024)
    engine = TaskSerializationEngine(limits)
    bomb = _zlib.compress(b'"' + b"0" * (64 * 1024 * 1024) + b'"', 9)

    with pytest.raises(TaskDecodingError, match="exceeds"):
        engine.decode("binary", bomb)


def test_encoded_input_over_the_limit_is_refused():
    engine = TaskSerializationEngine(DecodingLimits(max_encoded_bytes=16))

    with pytest.raises(TaskDecodingError, match="exceeds 16 bytes"):
        engine.decode("json", b'{"padding": "' + b"x" * 64 + b'"}')
    with pytest.raises(TaskDecodingError, match="exceeds 16 bytes"):
        SerializedTask.from_dict(_envelope("json", b"x" * 64), limits=engine.limits)


def test_element_count_and_depth_limits_apply_to_every_format():
    engine = TaskSerializationEngine(DecodingLimits(max_items=10, max_depth=3))
    wide = {"items": list(range(50))}
    deep = {"a": {"b": {"c": {"d": 1}}}}

    for fmt in SUPPORTED_FORMATS:
        with pytest.raises(TaskDecodingError, match="more than 10 elements"):
            engine.decode(fmt, engine.encode(fmt, wide))
        with pytest.raises(TaskDecodingError, match="deeper than 3"):
            engine.decode(fmt, engine.encode(fmt, deep))


def test_a_non_object_body_is_rejected():
    engine = TaskSerializationEngine()

    with pytest.raises(TaskDecodingError, match="must be an object"):
        engine.decode("msgpack", _msgpack_encode([1, 2, 3]))


def test_limits_can_be_raised_from_the_environment(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_TASK_MAX_ITEMS", "3")
    engine = TaskSerializationEngine()

    with pytest.raises(TaskDecodingError, match="more than 3 elements"):
        engine.decode("json", b'{"a": [1, 2, 3]}')


@pytest.mark.parametrize("format", SUPPORTED_FORMATS)
def test_valid_tasks_still_round_trip_over_http(format: str):
    app = FastAPI()
    app.include_router(task_serializer_router)
    client = TestClient(app)
    task = TaskSerializationEngine().serialize("job-9", "parse", SAMPLE_PAYLOAD, format=format)

    response = client.post("/cluster/tasks/deserialize", json=task.to_dict())

    assert response.status_code == 200
    assert response.json()["payload"] == SAMPLE_PAYLOAD
