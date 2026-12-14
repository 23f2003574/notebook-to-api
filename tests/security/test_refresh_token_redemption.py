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


def _issue_cost(manager, user_id, n=400):
    import time

    started = time.perf_counter()
    for _ in range(n):
        manager.issue(user_id)
    return (time.perf_counter() - started) / n


def test_issuing_does_not_slow_down_as_live_refresh_tokens_accumulate(auth):
    user = auth.register("ada", "pw")
    manager = JWTTokenManager(auth)
    for _ in range(1_000):
        manager.issue(user.user_id)
    small = min(_issue_cost(manager, user.user_id) for _ in range(3))
    for _ in range(30_000):
        manager.issue(user.user_id)
    large = min(_issue_cost(manager, user.user_id) for _ in range(3))
    # A full scan per issue made this about 30 times slower at 31k live tokens than at 1k.
    assert large < small * 5, (small, large)


def test_live_refresh_tokens_are_capped_and_evicted_ones_cannot_be_redeemed(auth, monkeypatch):
    from backend.security.jwt_manager import UnknownRefreshTokenError

    monkeypatch.setenv("NOTEBOOK_API_JWT_REFRESH_TOKENS_MAX", "3")
    user = auth.register("ada", "pw")
    manager = JWTTokenManager(auth)
    issued = [manager.issue(user.user_id)[1].token for _ in range(5)]
    assert len(manager._refresh_tokens) == 3
    for evicted in issued[:2]:
        with pytest.raises(UnknownRefreshTokenError):
            manager.refresh(evicted)
    access, rotated = manager.refresh(issued[-1])
    with pytest.raises(UnknownRefreshTokenError):
        manager.refresh(issued[-1])  # a redeemed token stays single-use
    assert rotated.token in manager._refresh_tokens


def test_the_service_store_is_capped_too(auth, monkeypatch):
    from backend.security.jwt_service import JWTTokenService, UnknownRefreshTokenError

    monkeypatch.setenv("NOTEBOOK_API_JWT_REFRESH_TOKENS_MAX", "2")
    user = auth.register("ada", "pw")
    service = JWTTokenService(auth)
    tokens = [service.issue(user.user_id).refresh_token for _ in range(4)]
    assert len(service._refresh_tokens) == 2
    with pytest.raises(UnknownRefreshTokenError):
        service.refresh(tokens[0])
    assert service.refresh(tokens[-1]).refresh_token


def test_redeemed_tokens_do_not_grow_the_expiry_index_without_bound(auth):
    user = auth.register("ada", "pw")
    manager = JWTTokenManager(auth)
    for _ in range(5_000):
        manager.refresh(manager.issue(user.user_id)[1].token)
    store = manager._refresh_tokens
    assert len(store._heap) <= 2 * len(store) + 1025


def test_concurrent_issue_redeem_and_revoke_redeem_each_token_at_most_once(auth):
    import threading

    user = auth.register("ada", "pw")
    manager = JWTTokenManager(auth)
    tokens = [manager.issue(user.user_id)[1].token for _ in range(300)]
    redeemed, lock = [], threading.Lock()

    def redeem(chunk):
        for token in chunk:
            try:
                manager.refresh(token)
                with lock:
                    redeemed.append(token)
            except Exception:  # noqa: BLE001 - lost the race or revoked: expected
                pass
            manager.issue(user.user_id)

    def revoke(chunk):
        for token in chunk:
            manager.revoke(refresh_token=token)

    threads = [threading.Thread(target=redeem, args=(tokens,)) for _ in range(3)]
    threads.append(threading.Thread(target=revoke, args=(tokens[::2],)))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(redeemed) == len(set(redeemed))
