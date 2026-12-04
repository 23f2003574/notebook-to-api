"""Secret-bearing files that end up beside a compiled app (an operator's `.env`, private keys, credential stores) are
never listed, bundled or previewed through the API, for any key scope; placeholders and the app itself still are."""
import io
import json
import zipfile

import pytest
from fastapi.testclient import TestClient

from backend import dashboard
from backend.inspector import is_secret_bearing_file
from backend.routes import upload

SECRET = "real-secret-value-4417"
KEY = "readkey-0123456789"
HIDDEN = [".env", ".env.production", "runtime/.env", "runtime/.env.local", "prod.env", "secrets.json", "credentials.yaml", "key.pem",
          "deploy/server.key", "id_rsa", ".netrc", ".npmrc", "store.p12", "api.secrets", "KEY.PEM", ".ENV"]
SERVED = ["app.py", "Dockerfile", ".env.example", "runtime/.env.sample", "requirements.txt", "README.md", "keys.md"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    gen = tmp_path / "generated"
    for name in HIDDEN:
        path = gen / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"TOKEN={SECRET}\n")
    for name in SERVED:
        path = gen / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("placeholder=changeme\n")
    (tmp_path / "outside.env").write_text(f"TOKEN={SECRET}\n")
    monkeypatch.setattr(upload, "GENERATED_DIR", str(gen))
    monkeypatch.delenv("NOTEBOOK_API_DASHBOARD_KEY", raising=False)
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_RATE_LIMIT_PER_MINUTE", "0")
    monkeypatch.setenv("NOTEBOOK_API_DASHBOARD_KEYS", f"reader:{KEY}:read,boss:adminkey-0123456789:admin")
    return TestClient(dashboard.app)


@pytest.mark.parametrize("key", [KEY, "adminkey-0123456789"])
@pytest.mark.parametrize("name", HIDDEN)
def test_preview_refuses_secret_bearing_files_for_every_scope(client, key, name):
    r = client.get(f"/api/generated/{name}", headers={"X-API-Key": key})
    assert r.status_code == 404 and SECRET not in r.text


@pytest.mark.parametrize("variant", ["%2eenv", "runtime/../.env", "%2e%2e/outside.env", "runtime/%2e%2e/.env", "./.env", "runtime//.env", "..%2foutside.env"])
def test_encoded_nested_and_traversal_variants_never_return_the_secret(client, variant):
    r = client.get(f"/api/generated/{variant}", headers={"X-API-Key": KEY})
    assert SECRET not in r.text and r.status_code in (400, 404)


@pytest.mark.parametrize("name", SERVED)
def test_legitimate_artifacts_remain_readable(client, name):
    r = client.get(f"/api/generated/{name}", headers={"X-API-Key": KEY})
    assert r.status_code == 200 and "changeme" in r.text


def test_listing_and_download_leave_secret_files_out(client):
    listing = client.get("/api/generated", headers={"X-API-Key": KEY})
    assert listing.status_code == 200 and SECRET not in listing.text
    names = json.loads(listing.text)
    flat = json.dumps(names)
    assert all(h.lower() not in flat.lower() for h in (".env.production", "key.pem", "secrets.json", "id_rsa"))
    assert ".env.example" in flat
    bundle = client.get("/api/download", headers={"X-API-Key": KEY})
    assert bundle.status_code == 200
    members = zipfile.ZipFile(io.BytesIO(bundle.content)).namelist()
    assert not any(is_secret_bearing_file(m.rsplit("/", 1)[-1]) for m in members)
    assert {"app.py", ".env.example", "runtime/.env.sample"} <= set(members)
    archive = zipfile.ZipFile(io.BytesIO(bundle.content))
    assert all(SECRET.encode() not in archive.read(m) for m in members)


@pytest.mark.parametrize("name,expected", [(".env", True), (".env.example", False), (".env.local", True), ("a.env", True), ("server.pem", True),
                                           ("id_rsa", True), ("id_rsa.pub", False), ("secrets.yaml", True), ("secretary.py", False),
                                           ("app.py", False), ("keys.md", False), ("requirements.txt", False), ("credentials", True)])
def test_the_name_rule(name, expected):
    assert is_secret_bearing_file(name) is expected
