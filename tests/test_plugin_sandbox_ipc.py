"""Plugin results travel over the bounded JSON channel; a forged pickle never runs in the server."""
import os
import pickle
from concurrent.futures import ThreadPoolExecutor

import pytest

from backend.plugins.plugin_sandbox import PluginSandbox, SandboxPolicy, SandboxProtocolError, SandboxTimeoutError

MARKER_ENV = "N2A_PLUGIN_MARKER"


class _Boom:
    def __reduce__(self):
        return (os.system, (f"touch {os.environ[MARKER_ENV]}",))


def _forge(frame):
    import gc
    from multiprocessing.connection import Connection

    for obj in gc.get_objects():
        if isinstance(obj, Connection) and not obj.closed and obj.writable:
            obj.send_bytes(frame)
            return "forged"
    raise RuntimeError("no pipe")


@pytest.fixture
def sandbox():
    box = PluginSandbox()
    box.create("p", SandboxPolicy(timeout_seconds=10))
    return box


@pytest.mark.parametrize("make", [
    lambda: pickle.dumps(("ok", _Boom(), 0.0)),
    lambda: pickle.dumps({"v": 1, "type": "ok", "value": _Boom(), "cpu": 0}),
])
def test_forged_pickle_never_executes_in_server(sandbox, tmp_path, monkeypatch, make):
    marker = tmp_path / "pwned"
    monkeypatch.setenv(MARKER_ENV, str(marker))
    frame = make()
    with pytest.raises(SandboxProtocolError):
        sandbox.execute("p", lambda: _forge(frame))
    assert not marker.exists()


@pytest.mark.parametrize("frame", [b"", b"{", b'{"v":1,"type":"ok","value":1}', b'{"v":1,"type":"zzz"}',
                                   b'{"v":1,"type":"ok","value":1,"cpu":"x"}', b"x" * (5 * 1024 * 1024)])
def test_malformed_and_oversized_replies_rejected(sandbox, frame):
    with pytest.raises(SandboxProtocolError):
        sandbox.execute("p", lambda: _forge(frame))


def test_valid_and_unsupported_results(sandbox):
    assert sandbox.execute("p", lambda: {"a": [1, None, "x", 1.5, True]}) == {"a": [1, None, "x", 1.5, True]}
    for bad in (lambda: object(), lambda: b"raw", lambda: {1: 2}):
        with pytest.raises(TypeError, match="cannot be returned"):
            sandbox.execute("p", bad)


class _Custom(Exception):
    pass


def test_exceptions_are_data(sandbox):
    with pytest.raises(ValueError, match="nope"):
        sandbox.execute("p", lambda: (_ for _ in ()).throw(ValueError("nope")))

    def custom():
        raise _Custom("weird")

    with pytest.raises(RuntimeError, match="_Custom: weird"):
        sandbox.execute("p", custom)


def test_timeout_and_repeated_concurrent_calls(sandbox):
    import time

    box = PluginSandbox()
    box.create("t", SandboxPolicy(timeout_seconds=1))
    with pytest.raises(SandboxTimeoutError):
        box.execute("t", lambda: time.sleep(30))
    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(lambda i: sandbox.execute("p", lambda: i * 2), range(8))) == [i * 2 for i in range(8)]
