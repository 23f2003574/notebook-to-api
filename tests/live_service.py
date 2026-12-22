"""Test helper: compile a notebook from source and run the generated app for real under uvicorn."""
import contextlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

KEY = "live-service-key-0123456789"


def write_notebook(path, *cells):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": cell} for cell in cells]}))
    return path


@contextlib.contextmanager
def serving(base, *cells, package="livesvc", **settings):
    """(url, path of the served openapi.json) of the compiled app, running until the block ends."""
    from backend.compiler import compile_notebook

    compile_notebook(str(write_notebook(base / "nb.ipynb", *cells)), str(base / package))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {"PATH": os.environ["PATH"], "HOME": str(base), "PYTHONPATH": os.pathsep.join(p for p in sys.path if p),
           "NOTEBOOK_API_KEY": KEY, "NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS": "0", **settings}
    log = base / "server.log"
    with log.open("w") as handle:
        server = subprocess.Popen([sys.executable, "-m", "uvicorn", f"{package}.app:app", "--port", str(port), "--log-level", "warning"],
                                  cwd=base, env=env, stdout=handle, stderr=handle)
    url = f"http://127.0.0.1:{port}"
    try:
        request = urllib.request.Request(f"{url}/openapi.json", headers={"X-API-Key": KEY})
        for _ in range(200):
            try:
                spec = urllib.request.urlopen(request, timeout=2).read()
                break
            except (urllib.error.URLError, OSError):
                if server.poll() is not None:
                    break
                time.sleep(0.2)
        else:
            spec = b""
        assert server.poll() is None and spec, log.read_text()
        contract = base / "openapi.json"
        contract.write_bytes(spec)
        yield url, str(contract)
    finally:
        server.terminate()
        server.wait(30)
