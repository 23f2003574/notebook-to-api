"""`check-sdk-compat` drives a real generated app through the contract and every generated client."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from backend.sdk_compat import classify
from backend.exporters.sdk_conformance import LiveReport
from tests.live_service import KEY, serving

ROOT = str(Path(__file__).resolve().parent.parent)
SOURCE = '''
import datetime, uuid
def add(a: int, b: int = 1) -> int:
    return a + b
def stamp() -> str:
    return "x"
def ratio(x: float) -> float:
    return x / 2
'''
BROKEN = "def add(a: int) -> int:\n    raise RuntimeError('down')\ndef stamp() -> str:\n    raise RuntimeError('down')\n"


def _run(url, contract):
    env = {**os.environ, "NOTEBOOK_API_KEY": KEY, "PYTHONPATH": ROOT}
    r = subprocess.run([sys.executable, "-W", "ignore", "-m", "backend.cli", "check-sdk-compat", url, "--openapi", contract, "--json"],
                       capture_output=True, text=True, timeout=600, env=env)
    return r.returncode, json.loads(r.stdout)


def test_classify():
    ok = LiveReport(); ok.verified.append("/a")
    dead = LiveReport(); dead.unverified["/a"] = "HTTP 500"; dead.close()
    bad = LiveReport(); bad.append("POST /a: 200 body breaks the documented schema"); bad.verified.append("/b")
    assert [classify(ok), classify(dead), classify(bad)] == ["verified", "endpoint_failure", "contract_mismatch"]


def test_healthy_service_is_verified_through_every_client(tmp_path):
    with serving(tmp_path, SOURCE) as (url, contract):
        code, result = _run(url, contract)
    statuses = {c["component"]: c["status"] for c in result["components"]}
    assert statuses["openapi_http"] == statuses["python"] == statuses["python-async"] == "verified", result
    assert statuses["typescript"] == ("verified" if shutil.which("node") else "unsupported")
    assert code == 0 and result["overall"] in ("verified", "partial")


def test_a_service_failing_every_endpoint_cannot_pass(tmp_path):
    with serving(tmp_path, BROKEN) as (url, contract):
        code, result = _run(url, contract)
    assert code == 1 and result["overall"] == "failed"
    assert {c["status"] for c in result["components"] if c["component"] != "typescript"} == {"endpoint_failure"}
