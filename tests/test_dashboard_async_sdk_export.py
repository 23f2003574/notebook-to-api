"""POST /api/export-sdk serves the asynchronous Python client the CLI already generated."""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi import HTTPException

from backend.routes import upload

SCHEMA = {
    "openapi": "3.1.0", "info": {"title": "t", "version": "1"},
    "paths": {"/add": {"post": {"operationId": "add", "requestBody": {"required": True, "content": {"application/json": {
        "schema": {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]}}}},
        "responses": {"200": {"description": "ok", "content": {"application/json": {"schema": {
            "type": "object", "properties": {"result": {"type": "integer"}}}}}}}}}},
}


@pytest.fixture
def app_dir(tmp_path, monkeypatch):
    (tmp_path / "openapi.json").write_text(json.dumps(SCHEMA))
    monkeypatch.setattr(upload, "GENERATED_DIR", str(tmp_path))
    return tmp_path


def test_python_async_returns_an_httpx_client_and_writes_it(app_dir):
    result = upload.export_sdk_endpoint({"language": "python-async"})
    assert result["language"] == "python-async" and result["path"].endswith("python_async_client.py")
    code = result["code"]
    compile(code, "client", "exec")
    assert "async def add(" in code and "httpx" in code
    assert (app_dir / "sdk" / "python_async_client.py").read_text() == code


def test_the_existing_formats_are_unchanged(app_dir):
    sync = upload.export_sdk_endpoint({"language": "python"})
    assert "def add(" in sync["code"] and "async def add(" not in sync["code"] and sync["path"].endswith("python_client.py")
    ts = upload.export_sdk_endpoint({"language": "typescript"})
    assert ts["path"].endswith("typescript_client.ts")


def test_unknown_languages_are_refused_naming_the_choices(app_dir):
    with pytest.raises(HTTPException) as refused:
        upload.export_sdk_endpoint({"language": "ruby"})
    assert refused.value.status_code == 400 and "python-async" in refused.value.detail


def test_the_package_export_carries_the_async_client(app_dir):
    result = upload.export_sdk_endpoint({"language": "python-async", "package": True, "package_name": "demo_client"})
    assert any(name.endswith("async_client.py") for name in result["files"])
    assert result["path"].endswith("python-async-package")


def test_the_exported_client_really_calls_the_service_asynchronously(app_dir):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            status, payload = (200, {"result": body["a"] + 1}) if body["a"] != 99 else (503, {"detail": "busy"})
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        namespace = {}
        exec(upload.export_sdk_endpoint({"language": "python-async"})["code"], namespace)  # noqa: S102
        client_class = next(v for k, v in namespace.items() if k.endswith("Client") and isinstance(v, type))

        async def scenario():
            async with client_class(base_url=f"http://127.0.0.1:{server.server_port}", api_key="k") as client:
                assert await client.add({"a": 1}) == {"result": 2}
                assert await asyncio.gather(client.add({"a": 1}), client.add({"a": 2})) == [{"result": 2}, {"result": 3}]
                with pytest.raises(Exception) as failure:
                    await client.add({"a": 99})
                return failure.value

        error = asyncio.run(scenario())
        assert "503" in str(error)
    finally:
        server.shutdown()
