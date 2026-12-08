"""Generated apps export request latency as a real Prometheus histogram (buckets, count, sum), overall and by route."""
import importlib
import re
import sys
import threading

import nbformat
import pytest
from fastapi.testclient import TestClient

from backend.compiler import compile_notebook

SOURCE = "def add(a: int, b: int = 2) -> int:\n    return a + b\n\ndef neg(x: float) -> float:\n    return -x\n"
KEY = {"X-API-Key": "histogram-test-key-123456"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell(SOURCE)]
    nbformat.write(nb, str(tmp_path / "n.ipynb"))
    compile_notebook(str(tmp_path / "n.ipynb"), str(tmp_path / "out"))
    monkeypatch.setenv("NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS", "0")
    monkeypatch.setenv("NOTEBOOK_API_KEY", "histogram-test-key-123456")
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_EXECUTION", "0")
    monkeypatch.syspath_prepend(str(tmp_path))
    before = set(sys.modules)
    yield TestClient(importlib.import_module("out.app").app)
    for name in set(sys.modules) - before:
        del sys.modules[name]


def _series(text, family, labels=""):
    pattern = re.compile(rf'^{family}_bucket\{{{re.escape(labels)}le="([^"]+)"\}} (\d+)$', re.M)
    buckets = [(le, int(n)) for le, n in pattern.findall(text)]
    count = int(re.search(rf"^{family}_count{{?{re.escape(labels.rstrip(','))}}}? (\d+)$", text, re.M).group(1))
    total = float(re.search(rf"^{family}_sum{{?{re.escape(labels.rstrip(','))}}}? ([0-9.e+-]+)$", text, re.M).group(1))
    return buckets, count, total


def test_histogram_is_cumulative_with_inf_count_and_sum(client):
    for i in range(5):
        client.post("/add", json={"a": i}, headers=KEY)
    text = client.get("/metrics/prometheus", headers=KEY).text
    assert "# TYPE notebook_api_http_request_latency_ms histogram" in text
    buckets, count, total = _series(text, "notebook_api_http_request_latency_ms")
    values = [n for _, n in buckets]
    assert values == sorted(values) and buckets[-1][0] == "+Inf" and buckets[-1][1] == count >= 5 and total > 0
    assert [le for le, _ in buckets[:-1]] == sorted((le for le, _ in buckets[:-1]), key=float)


def test_routes_are_distinguishable_and_counts_match_requests(client):
    for _ in range(3):
        client.post("/add", json={"a": 1}, headers=KEY)
    client.post("/neg", json={"x": 1.5}, headers=KEY)
    text = client.get("/metrics/prometheus", headers=KEY).text
    assert _series(text, "notebook_api_endpoint_latency_ms", 'route="/add",')[1] == 3
    assert _series(text, "notebook_api_endpoint_latency_ms", 'route="/neg",')[1] == 1
    assert 'notebook_api_endpoint_requests_total{route="/add"} 3' in text  # the existing counters are unchanged
    assert "notebook_api_http_request_duration_ms_sum" in text


def test_unknown_paths_share_one_series_not_one_per_url(client):
    for i in range(4):
        client.get(f"/nope-{i}", headers=KEY)
    text = client.get("/metrics/prometheus", headers=KEY).text
    assert 'route="(unmatched)"' in text and "nope-" not in text


def test_concurrent_requests_are_all_counted(client):
    threads = [threading.Thread(target=lambda: [client.post("/add", json={"a": 1}, headers=KEY) for _ in range(10)]) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    text = client.get("/metrics/prometheus", headers=KEY).text
    assert _series(text, "notebook_api_endpoint_latency_ms", 'route="/add",')[1] == 40
