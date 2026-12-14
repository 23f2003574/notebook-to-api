"""A server that drips bytes just under the per-read timeout must not hold a URL import open indefinitely."""
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import backend.routes.upload as upload_routes
from backend.dashboard import app

SAMPLE = (Path(__file__).resolve().parents[1] / "notebooks" / "sample.ipynb").read_bytes()


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if self.path.startswith("/drip"):
            self.end_headers()
            try:
                for _ in range(60):  # one byte every 0.4 s: never idle for a whole 1 s read timeout
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    time.sleep(0.4)
            except OSError:
                pass  # the importer gave up and closed the connection
            return
        self.send_header("Content-Length", str(len(SAMPLE)))
        self.end_headers()
        self.wfile.write(SAMPLE)


@pytest.fixture
def server(monkeypatch, tmp_path):
    (tmp_path / "uploads").mkdir()
    monkeypatch.setattr(upload_routes, "UPLOAD_DIR", str(tmp_path / "uploads"))
    # Loopback is refused by the SSRF guard; only this test's own server is let through.
    monkeypatch.setattr(upload_routes, "_import_ip_is_unsafe", lambda address: address != "127.0.0.1")
    monkeypatch.setattr(upload_routes, "URL_IMPORT_TIMEOUT_SECONDS", 1.0)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


def test_a_drip_feeding_server_is_cut_off_at_the_total_deadline(server, monkeypatch):
    monkeypatch.setattr(upload_routes, "URL_IMPORT_TOTAL_SECONDS", 3.0, raising=False)
    started = time.monotonic()
    response = TestClient(app).post("/api/notebooks/import-url", json={"url": f"{server}/drip/a.ipynb"})
    elapsed = time.monotonic() - started
    assert response.status_code == 504
    assert "NOTEBOOK_API_URL_IMPORT_TOTAL_SECONDS" in response.json()["detail"]
    assert 2.5 <= elapsed < 6, elapsed


def test_a_normal_import_still_succeeds_under_the_deadline(server, monkeypatch):
    monkeypatch.setattr(upload_routes, "URL_IMPORT_TOTAL_SECONDS", 3.0, raising=False)
    response = TestClient(app).post("/api/notebooks/import-url", json={"url": f"{server}/ok/a.ipynb"})
    assert response.status_code in (200, 201), response.text


def test_a_batch_shares_one_budget_instead_of_one_per_entry(server, monkeypatch):
    monkeypatch.setattr(upload_routes, "URL_IMPORT_TOTAL_SECONDS", 30.0)
    monkeypatch.setattr(upload_routes, "URL_IMPORT_BATCH_TOTAL_SECONDS", 3.0)
    entries = [{"url": f"{server}/drip/{name}.ipynb"} for name in ("a", "b", "c")]
    started = time.monotonic()
    response = TestClient(app).post("/api/notebooks/import-url-batch", json={"entries": entries})
    elapsed = time.monotonic() - started
    assert elapsed < 6, elapsed
    body = response.json()
    assert [result["status"] for result in body["results"]] == ["error"] * 3, body


def test_the_deadlines_are_published_in_the_runtime_config():
    config = TestClient(app).get("/api/config").json()
    assert config["url_import_total_seconds"] == upload_routes.URL_IMPORT_TOTAL_SECONDS
    assert config["url_import_batch_total_seconds"] == upload_routes.URL_IMPORT_BATCH_TOTAL_SECONDS
