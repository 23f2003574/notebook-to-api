"""Vaulted secrets must be tamper-evident and bound to their name and version."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.security import secret_vault, secrets as secrets_module
from backend.security.permissions import PermissionEngine
from backend.security.security_policy import SecurityPolicyEngine
from backend.security.vault_cipher import SecretIntegrityError, decrypt, encrypt, slot


def _vault():
    return secret_vault.SecretVaultService()


def _manager():
    return secrets_module.SecretManagementService(PermissionEngine(), SecurityPolicyEngine())


@pytest.mark.parametrize("factory", [_vault, _manager])
def test_flipped_ciphertext_bit_is_detected_not_returned_as_a_different_value(factory):
    service = factory()
    service.store("db", "API Keys", "AAAA")
    version = service._secrets["db"]["versions"][0]
    tampered = bytearray(version["ciphertext"])
    tampered[0] ^= 1
    version["ciphertext"] = bytes(tampered)
    with pytest.raises(SecretIntegrityError):
        service.retrieve("db")


@pytest.mark.parametrize("factory", [_vault, _manager])
def test_ciphertext_cannot_be_swapped_between_secrets(factory):
    service = factory()
    service.store("low", "API Keys", "public-value")
    service.store("high", "API Keys", "crown-jewels")
    service._secrets["low"]["versions"][0] = dict(service._secrets["high"]["versions"][0])
    with pytest.raises(SecretIntegrityError):
        service.retrieve("low")


@pytest.mark.parametrize("factory", [_vault, _manager])
def test_rotation_round_trips_and_old_version_cannot_replace_the_new_one(factory):
    service = factory()
    service.store("k", "API Keys", "one")
    service.rotate("k", "two")
    assert service.retrieve("k").value == "two"
    versions = service._secrets["k"]["versions"]
    replayed = dict(versions[0])
    replayed["version"] = versions[1]["version"]
    versions[1] = replayed
    with pytest.raises(SecretIntegrityError):
        service.retrieve("k")


def test_truncated_or_wrong_key_material_is_rejected():
    key = b"k" * 32
    nonce, blob = encrypt(key, b"hello", slot("n", 1))
    assert decrypt(key, nonce, blob, slot("n", 1)) == b"hello"
    with pytest.raises(SecretIntegrityError):
        decrypt(key, nonce, blob[:10], slot("n", 1))
    with pytest.raises(SecretIntegrityError):
        decrypt(b"x" * 32, nonce, blob, slot("n", 1))
    with pytest.raises(SecretIntegrityError):
        decrypt(key, nonce, blob, slot("n", 2))


def test_nonces_are_unique_so_equal_values_encrypt_differently():
    key = b"k" * 32
    assert encrypt(key, b"same", b"a")[1] != encrypt(key, b"same", b"a")[1]


def test_api_reports_integrity_failure_without_leaking_material(monkeypatch):
    service = _vault()
    monkeypatch.setattr(secret_vault, "_secret_vault_service", service)
    app = FastAPI()
    app.include_router(secret_vault.router)
    client = TestClient(app)
    service.store("db", "API Keys", "topsecret")
    version = service._secrets["db"]["versions"][0]
    # Flip bits of the first byte (replacing it with a constant left it unchanged one time in 256).
    version["ciphertext"] = bytes([version["ciphertext"][0] ^ 0xFF]) + version["ciphertext"][1:]
    response = client.get("/security/secrets/db")
    assert response.status_code == 500
    assert "topsecret" not in response.text
