"""Expiry timestamps without a UTC offset must not break key validation."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.security import api_key_manager as manager_module
from backend.security import api_keys as keys_module
from backend.security.api_keys import APIKeyExpiredError, parse_expiry
from backend.security.authentication import AuthenticationManager
from backend.security.permission_engine import PermissionEngine
from backend.security.secret_vault import SecretVaultService
from backend.security.rbac import RoleBasedAccessControl


def test_parse_expiry_normalises_naive_and_offset_values_to_utc():
    assert parse_expiry("2030-01-01T00:00:00") == datetime(2030, 1, 1, tzinfo=timezone.utc)
    assert parse_expiry("2030-01-01T05:30:00+05:30") == datetime(2030, 1, 1, tzinfo=timezone.utc)
    assert parse_expiry(None) is None and parse_expiry("") is None
    with pytest.raises(ValueError):
        parse_expiry("next tuesday")


def test_key_with_naive_future_expiry_validates():
    auth = AuthenticationManager()
    user = auth.register("ada", "pw")
    manager = keys_module.APIKeyManager(auth)
    future = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=1)
    key = manager.create(user.user_id, "ci", expires_at=future)
    assert manager.validate(key.secret).key_id == key.metadata.key_id


def test_key_with_naive_past_expiry_reports_expired_not_a_type_error():
    auth = AuthenticationManager()
    user = auth.register("ada", "pw")
    manager = keys_module.APIKeyManager(auth)
    past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
    key = manager.create(user.user_id, "ci", expires_at=past)
    with pytest.raises(APIKeyExpiredError):
        manager.validate(key.secret)


def test_scoped_key_manager_accepts_naive_expiry():
    manager = manager_module.APIKeyManager(
        PermissionEngine(RoleBasedAccessControl()), SecretVaultService()
    )
    future = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=1)
    key = manager.create_key("svc", "ci", expires_at=future)
    assert manager.validate_key(key.secret).expires_at.tzinfo is not None


def test_endpoints_reject_malformed_expiry_with_422(monkeypatch):
    auth = AuthenticationManager()
    user = auth.register("ada", "pw")
    monkeypatch.setattr(keys_module, "_api_key_manager", keys_module.APIKeyManager(auth))
    monkeypatch.setattr(
        manager_module,
        "_api_key_manager",
        manager_module.APIKeyManager(PermissionEngine(RoleBasedAccessControl()), SecretVaultService()),
    )
    app = FastAPI()
    app.include_router(keys_module.router)
    client = TestClient(app)
    v2 = FastAPI()
    v2.include_router(manager_module.router)
    v2_client = TestClient(v2)
    bad = client.post("/security/api-keys", json={"user_id": user.user_id, "name": "n", "expires_at": "garbage"})
    assert bad.status_code == 422
    ok = client.post(
        "/security/api-keys",
        json={"user_id": user.user_id, "name": "n", "expires_at": "2999-01-01T00:00:00"},
    )
    assert ok.status_code == 200
    assert v2_client.post(
        "/security/api-keys", json={"identity": "svc", "name": "n", "expires_at": "garbage"}
    ).status_code == 422
    assert v2_client.post(
        "/security/api-keys", json={"identity": "svc", "name": "n", "expires_at": "2999-01-01T00:00:00"}
    ).status_code == 200
