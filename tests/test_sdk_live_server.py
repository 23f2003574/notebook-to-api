"""The generated Python SDK against a real generated app over real HTTP (uvicorn subprocess, real `requests`)."""
import socket
import subprocess
import sys
import time

import nbformat
import pytest

from backend.compiler import compile_notebook
from backend.exporters.sdk_generator import generate_python_sdk

pytest.importorskip("requests")
SOURCE = '''
def add(a: int, b: int = 2) -> int:
    return a + b

def boom(x: int) -> int:
    raise ValueError("kaboom")

# notebook-to-api: background
def bg_boom(x: int) -> int:
    raise ValueError("bg kaboom")

# notebook-to-api: background
def slow_total(items: list[int]) -> int:
    return sum(items)
'''
KEY = "live-sdk-key-123456"


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    base = tmp_path_factory.mktemp("live")
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell(SOURCE))
    nbformat.write(nb, str(base / "nb.ipynb"))
    compile_notebook(str(base / "nb.ipynb"), str(base / "livesvc"))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    env = {"PATH": "/usr/bin:/usr/local/bin", "NOTEBOOK_API_KEY": KEY, "NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS": "0",
           "HOME": str(base), "PYTHONPATH": ":".join(sys.path)}
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "livesvc.app:app", "--port", str(port), "--log-level", "warning"],
                            cwd=base, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        import requests

        for _ in range(100):
            try:
                if requests.get(f"http://127.0.0.1:{port}/openapi.json", headers={"X-API-Key": KEY}, timeout=1).ok:
                    break
            except requests.RequestException:
                time.sleep(0.2)
        else:
            pytest.fail("generated app did not start: " + (proc.stderr.read1(2000).decode() if proc.poll() is not None else "timeout"))
        spec = requests.get(f"http://127.0.0.1:{port}/openapi.json", headers={"X-API-Key": KEY}, timeout=5).text
        (base / "openapi.json").write_text(spec, encoding="utf-8")
        generate_python_sdk(str(base / "openapi.json"), str(base / "client.py"))
        namespace: dict = {}
        exec(compile((base / "client.py").read_text(encoding="utf-8"), "client.py", "exec"), namespace)
        yield namespace["NotebookAPIClient"], f"http://127.0.0.1:{port}"
    finally:
        proc.terminate()
        proc.wait(10)


def test_calls_and_defaults_over_real_http(live):
    client_cls, url = live
    client = client_cls(url, api_key=KEY)
    assert client.add({"a": 1}) == {"result": 3}
    assert client.add({"a": 1, "b": 10}) == {"result": 11}


def test_wrong_and_missing_keys_are_401(live):
    client_cls, url = live
    for key in ("wrong-key-0000000000", None):
        with pytest.raises(Exception) as err:
            client_cls(url, api_key=key).add({"a": 1})
        assert "401" in str(err.value)


def test_validation_and_function_errors_are_surfaced(live):
    client_cls, url = live
    client = client_cls(url, api_key=KEY)
    with pytest.raises(Exception, match="422"):
        client.add({"a": "x"})
    with pytest.raises(Exception, match="500|kaboom"):
        client.boom({"x": 1})


def test_background_task_over_real_http(live):
    client_cls, url = live
    client = client_cls(url, api_key=KEY)
    submitted = client.slow_total({"items": [1, 2, 3]})
    assert submitted["status"] == "processing"
    done = client.wait_for_task(submitted["task_id"], poll_interval=0.05, timeout=20)
    assert done["status"] == "completed" and done["result"] == 6


def test_failed_background_task_is_reported_not_hung(live):
    client_cls, url = live
    client = client_cls(url, api_key=KEY)
    submitted = client.bg_boom({"x": 1})
    try:
        done = client.wait_for_task(submitted["task_id"], poll_interval=0.05, timeout=20)
    except Exception as exc:  # raising is acceptable; it must name the failure rather than time out
        assert "timed out" not in str(exc).lower()
    else:
        assert done["status"] == "failed"
