"""Refresh-token redemption must be single-use, role-preserving and user-aware."""

import threading
from datetime import datetime, timedelta, timezone

import pytest

from backend.security.authentication import AuthenticationManager, UnknownUserError
from backend.security.jwt_manager import JWTTokenManager, UnknownRefreshTokenError
from backend.security.jwt_service import JWTTokenService
from backend.security.jwt_service import UnknownRefreshTokenError as ServiceUnknownRefreshTokenError


@pytest.fixture
def auth() -> AuthenticationManager:
    return AuthenticationManager()


def test_refresh_preserves_the_roles_of_the_original_token(auth):
    user = auth.register("ada", "pw")
    manager = JWTTokenManager(auth)
    access, refresh = manager.issue(user.user_id, roles=["admin"])
    new_access, new_refresh = manager.refresh(refresh.token)
    assert new_access.roles == ("admin",)
    assert manager.validate(new_access.token).roles == ("admin",)
    # and the rotated refresh token keeps them for the next hop
    assert manager.refresh(new_refresh.token)[0].roles == ("admin",)


def test_concurrent_redemption_of_one_refresh_token_succeeds_once(auth):
    user = auth.register("ada", "pw")
    manager = JWTTokenManager(auth)
    _, refresh = manager.issue(user.user_id)
    barrier = threading.Barrier(8)
    outcomes = []

    def redeem():
        barrier.wait()
        try:
            manager.refresh(refresh.token)
            outcomes.append("ok")
        except UnknownRefreshTokenError:
            outcomes.append("rejected")

    threads = [threading.Thread(target=redeem) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert outcomes.count("ok") == 1


def test_service_concurrent_redemption_succeeds_once(auth):
    user = auth.register("ada", "pw")
    service = JWTTokenService(auth)
    token = service.issue(user.user_id, roles=["viewer"])
    barrier = threading.Barrier(8)
    outcomes = []

    def redeem():
        barrier.wait()
        try:
            service.refresh(token.refresh_token)
            outcomes.append("ok")
        except ServiceUnknownRefreshTokenError:
            outcomes.append("rejected")

    threads = [threading.Thread(target=redeem) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert outcomes.count("ok") == 1


def test_refresh_is_refused_for_a_user_that_no_longer_exists(auth):
    user = auth.register("ada", "pw")
    manager = JWTTokenManager(auth)
    _, refresh = manager.issue(user.user_id)
    with auth._lock:
        del auth._users[user.user_id]
    with pytest.raises(UnknownUserError):
        manager.refresh(refresh.token)
    with pytest.raises(UnknownRefreshTokenError):
        manager.refresh(refresh.token)


def test_expired_refresh_tokens_are_pruned_on_the_next_issue(auth):
    user = auth.register("ada", "pw")
    manager = JWTTokenManager(auth)
    past = datetime.now(timezone.utc) - timedelta(days=30)
    for _ in range(5):
        manager.issue(user.user_id, timestamp=past)
    assert len(manager._refresh_tokens) == 5
    manager.issue(user.user_id)
    assert len(manager._refresh_tokens) == 1
