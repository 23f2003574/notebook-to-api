"""Stopping a real `serve`: however it is asked, no traceback, nothing left running and the port free again."""
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import nbformat
import pytest

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(not hasattr(os, "killpg") or not os.path.isdir("/proc"), reason="needs process groups and /proc")


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _in_folder(folder):
    """The processes whose working directory or command line is in `folder`."""
    found = []
    for name in os.listdir("/proc"):
        if name.isdigit() and int(name) != os.getpid():
            try:
                with open(f"/proc/{name}/cmdline", "rb") as handle:
                    line = handle.read()
                if line and (str(folder).encode() in line or os.readlink(f"/proc/{name}/cwd").startswith(str(folder))):
                    found.append(line.replace(b"\0", b" ").decode(errors="replace"))
            except OSError:
                pass
    return found


@pytest.mark.parametrize("presses,number", [(1, "SIGINT"), (2, "SIGINT"), (1, "SIGTERM"), (1, "SIGHUP")])
def test_serve_stops_without_a_traceback_and_leaves_nothing_behind(tmp_path, presses, number):
    """A second Ctrl+C printed a traceback and left the server itself running, so the next `serve` found the port taken."""
    port = _free_port()
    notebook = tmp_path / "nb.ipynb"
    notebook.write_text(nbformat.writes(nbformat.v4.new_notebook(cells=[
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b")])), encoding="utf-8")
    log = tmp_path / "serve.log"
    with open(log, "w") as out:
        process = subprocess.Popen(
            [sys.executable, "-m", "backend.cli", "serve", str(notebook), "--output", str(tmp_path / "out"), "--port", str(port)],
            cwd=ROOT, stdout=out, stderr=subprocess.STDOUT, start_new_session=True,  # its group is what a terminal would signal
            env={**os.environ, "PYTHONUNBUFFERED": "1"})
    try:
        deadline = time.monotonic() + 90
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5).read()
                break
            except OSError:
                assert process.poll() is None and time.monotonic() < deadline, log.read_text()
                time.sleep(0.1)
        for _ in range(presses):
            os.killpg(process.pid, getattr(signal, number))
            time.sleep(0.15)
        process.wait(timeout=30)
        text = log.read_text()
        assert "Traceback" not in text and "Server stopped" in text, text
        deadline = time.monotonic() + 10
        while _in_folder(tmp_path) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert _in_folder(tmp_path) == []
        with socket.socket() as probe:
            assert probe.connect_ex(("127.0.0.1", port)) != 0
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
