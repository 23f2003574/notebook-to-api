"""Rotating a session's tokens must retire the old access token and never outlive termination."""

from datetime import datetime, timedelta, timezone

import pytest

from backend.security.authentication import AuthenticationManager
from backend.security.jwt_service import JWTTokenService, TokenRevokedError
from backend.security.session_manager import SessionManager, SessionTerminatedError

NOW = datetime(2026, 7, 27, 18, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def parts():
    auth = AuthenticationManager()
    user_id = auth.register("alice", "hunter2", timestamp=NOW).user_id
    jwt = JWTTokenService(authentication_manager=auth, secret_key="k")
    return SessionManager(jwt_service=jwt, idle_timeout=timedelta(minutes=30)), jwt, user_id


def test_old_access_token_is_revoked_after_refresh(parts):
    manager, jwt, user_id = parts
    session = manager.create(user_id, roles=["viewer"], timestamp=NOW)
    refreshed = manager.refresh(session.metadata.session_id, timestamp=NOW + timedelta(minutes=1))
    with pytest.raises(TokenRevokedError):
        jwt.validate(session.access_token, timestamp=NOW + timedelta(minutes=1))
    assert jwt.validate(refreshed.access_token, timestamp=NOW + timedelta(minutes=1)).roles == ("viewer",)
    assert manager.session_roles(session.metadata.session_id, timestamp=NOW + timedelta(minutes=1)) == ("viewer",)


def test_termination_during_rotation_does_not_leave_live_tokens(parts, monkeypatch):
    manager, jwt, user_id = parts
    session = manager.create(user_id, timestamp=NOW)
    session_id = session.metadata.session_id
    real_refresh = jwt.refresh
    issued = {}

    def refresh_then_terminate(token, *, timestamp=None):
        result = real_refresh(token, timestamp=timestamp)
        issued["token"] = result
        manager.terminate(session_id, timestamp=timestamp)
        return result

    monkeypatch.setattr(jwt, "refresh", refresh_then_terminate)
    with pytest.raises(SessionTerminatedError):
        manager.refresh(session_id, timestamp=NOW + timedelta(minutes=1))
    with pytest.raises(TokenRevokedError):
        jwt.validate(issued["token"].access_token, timestamp=NOW + timedelta(minutes=1))
    assert session_id not in manager._active_tokens


def test_repeated_refresh_keeps_working_with_the_rotated_pair(parts):
    manager, jwt, user_id = parts
    session = manager.create(user_id, timestamp=NOW)
    first = manager.refresh(session.metadata.session_id, timestamp=NOW + timedelta(minutes=1))
    second = manager.refresh(session.metadata.session_id, timestamp=NOW + timedelta(minutes=2))
    assert second.access_token != first.access_token
    with pytest.raises(TokenRevokedError):
        jwt.validate(first.access_token, timestamp=NOW + timedelta(minutes=2))
