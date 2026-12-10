"""A truncated, stalled or dripping frame must never hold the parent past the call's deadline."""
import os
import stat
import struct
import threading
import time

import pytest

from backend.plugins import plugin_sandbox as ps
from backend.runtime import isolated_execution as iso

pytestmark = pytest.mark.skipif(not hasattr(os, "killpg"), reason="needs POSIX process groups")


def _write_all(data: bytes) -> None:
    """Write raw bytes to the child's result pipe, found by its Connection object (its descriptor number can be
    anything: a busy parent hands out numbers above 255)."""
    import gc
    from multiprocessing.connection import Connection

    for obj in gc.get_objects():
        if isinstance(obj, Connection) and not obj.closed and obj.writable:
            os.write(obj.fileno(), data)
            return
    raise RuntimeError("no result pipe found")


def _truncated_header():
    _write_all(b"\x00\x00")
    time.sleep(60)


def _truncated_body():
    _write_all(struct.pack("!i", 1000) + b"x" * 10)
    time.sleep(60)


def _drip():
    _write_all(struct.pack("!i", 1000))
    for _ in range(600):
        _write_all(b"x")
        time.sleep(0.1)


def _ok():
    return {"ok": 1}


@pytest.mark.parametrize("attack", [_truncated_header, _truncated_body, _drip])
def test_run_isolated_returns_at_its_timeout_and_reaps_the_child(attack):
    started = time.monotonic()
    with pytest.raises(iso.IsolatedExecutionTimeout):
        iso.run_isolated(attack, timeout=1.5)
    assert time.monotonic() - started < 3.5
    assert not iso._ACTIVE
    assert iso.run_isolated(_ok, timeout=10) == {"ok": 1}  # the next call is unaffected


def test_cancel_during_a_partial_frame():
    cancel = threading.Event()
    threading.Timer(0.8, cancel.set).start()
    started = time.monotonic()
    with pytest.raises(iso.IsolatedExecutionCancelled):
        iso.run_isolated(_truncated_body, timeout=30, cancel_event=cancel)
    assert time.monotonic() - started < 3.5
    assert not iso._ACTIVE


def test_a_started_frame_must_finish_even_without_a_call_deadline(monkeypatch):
    monkeypatch.setattr(iso, "_IPC_FRAME_STALL_SECONDS", 1.0)
    started = time.monotonic()
    with pytest.raises(iso.IsolatedExecutionError):
        iso.run_isolated(_truncated_body, timeout=None)
    assert time.monotonic() - started < 4
    assert not iso._ACTIVE


def test_reader_rejects_eof_inside_a_frame_and_oversize_headers_before_reading():
    import multiprocessing as mp
    r, w = mp.Pipe(duplex=False)
    w.send_bytes(b'{"v":1,"type":"ok","value":1}')
    assert iso._ipc_recv_frame(r)["value"] == 1
    os.write(w.fileno(), struct.pack("!i", 50) + b"abc")
    w.close()
    with pytest.raises(iso._IpcProtocolError):
        iso._ipc_recv_frame(r)
    r2, w2 = mp.Pipe(duplex=False)
    os.write(w2.fileno(), struct.pack("!i", 2**31 - 1))
    with pytest.raises(iso._IpcProtocolError):
        iso._ipc_recv_frame(r2, max_bytes=1024)
    w2.close()
    with pytest.raises(EOFError):
        iso._ipc_recv_frame(r2)


def test_plugin_sandbox_times_out_releases_slots_and_keeps_serving(monkeypatch):
    sandbox = ps.PluginSandbox()
    sandbox.create("p", ps.SandboxPolicy(timeout_seconds=1.5))
    results = []

    def run():
        try:
            sandbox.execute("p", _truncated_body)
        except ps.SandboxTimeoutError as exc:
            results.append(exc)

    threads = [threading.Thread(target=run) for _ in range(4)]  # as many stalled calls as there are slots
    started = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(results) == 4 and time.monotonic() - started < 6
    assert sandbox.stats()["running"] == 0
    assert sandbox.execute("p", _ok) == {"ok": 1}
