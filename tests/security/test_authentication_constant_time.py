"""Credential checks must not leak through comparison or lookup timing."""

import hmac

from backend.security import authentication
from backend.security.authentication import AuthenticationManager


def test_known_and_unknown_users_cost_one_password_hash_each(monkeypatch):
    manager = AuthenticationManager()
    manager.register("ada", "correct horse")
    calls = []
    real = authentication._hash_password
    monkeypatch.setattr(
        authentication, "_hash_password", lambda password, salt: calls.append(salt) or real(password, salt)
    )
    assert manager.authenticate("ada", "wrong") is False
    assert manager.authenticate("ghost", "wrong") is False
    assert len(calls) == 2, "an unknown username must still pay for a password hash"


def test_hash_comparison_is_constant_time(monkeypatch):
    manager = AuthenticationManager()
    manager.register("ada", "correct horse")
    compared = []
    real = hmac.compare_digest
    monkeypatch.setattr(
        authentication.hmac, "compare_digest", lambda a, b: compared.append((a, b)) or real(a, b)
    )
    assert manager.authenticate("ada", "correct horse") is True
    assert manager.authenticate("ada", "nope") is False
    assert len(compared) == 2


def test_unknown_user_never_authenticates_even_with_empty_password():
    manager = AuthenticationManager()
    assert manager.authenticate("ghost", "") is False
    assert manager.login("ghost", "x").success is False
