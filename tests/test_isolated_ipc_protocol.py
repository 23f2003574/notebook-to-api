"""The child's result channel is a bounded JSON protocol; nothing the child writes is ever unpickled."""
import multiprocessing as mp
import os
import pickle

import pytest

from backend.runtime import isolated_execution as proto
from backend.runtime.isolated_execution import IsolatedExecutionError, run_isolated

MARKER_ENV = "N2A_PICKLE_MARKER"


class _Boom:
    def __reduce__(self):
        return (os.system, (f"touch {os.environ[MARKER_ENV]}",))


def _forge(frame: bytes):
    """Runs in the child: write a raw frame straight onto the inherited result pipe."""
    import gc
    from multiprocessing.connection import Connection

    for obj in gc.get_objects():
        if isinstance(obj, Connection) and not obj.closed and obj.writable:
            obj.send_bytes(frame)
            return "forged"
    raise RuntimeError("no result pipe found")


def _pickle_attack():
    return _forge(pickle.dumps(("ok", _Boom())))


def _pickle_in_json_attack():
    return _forge(pickle.dumps({"v": 1, "type": "ok", "value": _Boom()}))


@pytest.mark.parametrize("attack", [_pickle_attack, _pickle_in_json_attack])
def test_forged_pickle_never_runs_in_parent(attack, tmp_path, monkeypatch):
    marker = tmp_path / "pwned"
    monkeypatch.setenv(MARKER_ENV, str(marker))
    with pytest.raises(IsolatedExecutionError):
        run_isolated(attack, timeout=20)
    assert not marker.exists()


def _oversized():
    return _forge(b"x" * (proto._IPC_MAX_FRAME_BYTES + 10))


def _raw(data):
    return lambda: _forge(data)


def test_oversized_frame_rejected():
    with pytest.raises(IsolatedExecutionError, match="invalid message"):
        run_isolated(_oversized, timeout=20)


@pytest.mark.parametrize("data", [b"", b"{", b'{"v":1,"type":"ok","value":NaN}', b'{"v":2,"type":"ok","value":1}',
                                  b'{"v":1,"type":"evil"}', b'{"v":1,"type":"ok"}', b'[1]', b'{"v":1,"type":"ok","value":1,"x":2}'])
def test_malformed_frames_rejected(data):
    import functools

    with pytest.raises(IsolatedExecutionError, match="invalid message"):
        run_isolated(functools.partial(_forge, data), timeout=20)


def _ok_value():
    return {"a": [1, 2.5, "s", None, True], "t": (1, 2)}


def test_supported_values_round_trip():
    assert run_isolated(_ok_value, timeout=20) == {"a": [1, 2.5, "s", None, True], "t": [1, 2]}


@pytest.mark.parametrize("value", [object(), b"bytes", {1: 2}, {1, 2}, float("nan")])
def test_unsupported_values_are_an_error_not_pickle(value):
    with pytest.raises(IsolatedExecutionError, match="_IpcSerializationError|serialized"):
        run_isolated(lambda: value, timeout=20)


def _raises():
    raise ValueError("bad input")


def test_exception_is_data():
    with pytest.raises(IsolatedExecutionError, match="ValueError: bad input"):
        run_isolated(_raises, timeout=20)


def test_truncated_frame_is_controlled_failure():
    r, w = mp.Pipe(duplex=False)
    w.send_bytes(b'{"v":1')
    w.close()
    with pytest.raises(proto._IpcProtocolError):
        proto._ipc_recv_frame(r)


def test_decode_bounds_and_parse():
    with pytest.raises(proto._IpcProtocolError):
        proto._ipc_decode_frame(b"{" * 10, 5)
    assert proto._ipc_parse_child_message(proto._ipc_decode_frame(proto._ipc_encode_frame({"type": "ok", "value": 1}))) == ("ok", 1)
    with pytest.raises(proto._IpcSerializationError):
        proto._ipc_encode_frame({"type": "ok", "value": [[]] and ("x",) * 3 and object()})
    deep = []
    for _ in range(100):
        deep = [deep]
    with pytest.raises(proto._IpcSerializationError):
        proto._ipc_encode_frame({"type": "ok", "value": deep})


def test_timeout_still_controlled():
    import time

    with pytest.raises(IsolatedExecutionError):
        run_isolated(lambda: time.sleep(30), timeout=1)


def test_concurrent_executions():
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(lambda _: run_isolated(_ok_value, timeout=30)["a"][0], range(4))) == [1] * 4


def _big():
    return "x" * 5000


def test_result_limit_is_configurable_and_reported_clearly(monkeypatch):
    assert proto._ipc_max_result_bytes({}) == proto._IPC_MAX_FRAME_BYTES
    assert proto._ipc_max_result_bytes({"NOTEBOOK_API_ISOLATE_MAX_RESULT_BYTES": "junk"}) == proto._IPC_MAX_FRAME_BYTES
    assert proto._ipc_max_result_bytes({"NOTEBOOK_API_ISOLATE_MAX_RESULT_BYTES": "1"}) == 1024
    assert proto._ipc_max_result_bytes({"NOTEBOOK_API_ISOLATE_MAX_RESULT_BYTES": "9" * 20}) == 256 * 1024 * 1024
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_MAX_RESULT_BYTES", "2048")
    with pytest.raises(IsolatedExecutionError, match="too large.*limit 2048"):
        run_isolated(_big, timeout=20)
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_MAX_RESULT_BYTES", "65536")
    assert len(run_isolated(_big, timeout=20)) == 5000


def test_protocol_rejects_unrepresentable_and_invalid_frames():
    for bad in (float("inf"), {1: "x"}, {"k": object()}):
        with pytest.raises(proto._IpcSerializationError):
            proto._ipc_encode_frame({"type": "ok", "value": bad})
    with pytest.raises(proto._IpcSerializationError, match="too large"):
        proto._ipc_encode_frame({"type": "ok", "value": "x" * 100}, max_bytes=50)
    for message in ({"type": "started", "rss": "big"}, {"type": "started", "rss": True}, {"type": "error", "message": 5},
                    {"type": "ok", "value": 1, "extra": 1}, {"type": "started"}, {}):
        with pytest.raises(proto._IpcProtocolError):
            proto._ipc_parse_child_message({"v": 1, **message})
    assert proto._ipc_parse_child_message({"v": 1, "type": "started", "rss": None}) == ("started", None)
    assert proto._ipc_parse_child_message({"v": 1, "type": "error", "message": "m"}) == ("error", "m")
    with pytest.raises(proto._IpcProtocolError):
        proto._ipc_decode_frame(b'\xff\xfe')


def _duplicate_started_then_result():
    import functools

    return _forge(proto._ipc_encode_frame({"type": "started", "rss": None})) or functools.partial


def test_a_child_cannot_smuggle_extra_frames_ahead_of_its_result():
    with pytest.raises(IsolatedExecutionError, match="invalid message"):
        run_isolated(_duplicate_started_then_result, timeout=20)


def _exit_without_answer():
    os._exit(3)


def test_child_that_dies_without_a_result_is_a_controlled_error():
    with pytest.raises(IsolatedExecutionError, match="exited without result"):
        run_isolated(_exit_without_answer, timeout=20)


def test_cancellation_stops_a_running_child_and_leaves_no_process():
    import threading
    import time

    from backend.runtime.isolated_execution import IsolatedExecutionCancelled

    event = threading.Event()
    threading.Timer(0.5, event.set).start()
    began = time.monotonic()
    with pytest.raises(IsolatedExecutionCancelled):
        run_isolated(lambda: time.sleep(30), timeout=60, cancel_event=event)
    assert time.monotonic() - began < 10
    assert [c for c in mp.active_children() if c.is_alive()] == []


def test_result_channel_descriptors_are_closed_after_each_call():
    def open_fds():
        return len(os.listdir("/proc/self/fd"))

    run_isolated(_ok_value, timeout=20)
    before = open_fds()
    for _ in range(5):
        run_isolated(_ok_value, timeout=20)
        with pytest.raises(IsolatedExecutionError):
            run_isolated(_oversized, timeout=20)
    assert open_fds() <= before
