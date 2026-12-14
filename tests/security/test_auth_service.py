from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.security.auth_service import (
    AccountLockedError,
    AuthenticationRequest,
    AuthenticationResult,
    AuthenticationService,
    InvalidAuthenticationTypeError,
    OAuthProvider,
    UnknownProviderError,
    UnknownSessionError,
    router as auth_service_router,
)
from backend.security.identity_registry import IdentityRegistry

BASE_TIME = datetime(2026, 8, 7, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def identity_registry() -> IdentityRegistry:
    return IdentityRegistry()


@pytest.fixture
def service(identity_registry: IdentityRegistry) -> AuthenticationService:
    return AuthenticationService(identity_registry=identity_registry, max_failed_attempts=3)


def test_authenticate_succeeds_with_enrolled_credentials(service: AuthenticationService):
    service.enroll_credentials("Username/Password", "alice", "hunter2")

    result = service.authenticate(
        AuthenticationRequest(
            auth_type="Username/Password", identifier="alice", secret="hunter2", metadata={}
        ),
        timestamp=BASE_TIME,
    )

    assert isinstance(result, AuthenticationResult)
    assert result.success is True
    assert result.identity_id is not None
    assert result.session_token is not None


def test_authenticate_reuses_identity_across_logins(service: AuthenticationService):
    service.enroll_credentials("Username/Password", "alice", "hunter2")
    request = AuthenticationRequest(
        auth_type="Username/Password", identifier="alice", secret="hunter2", metadata={}
    )

    first = service.authenticate(request, timestamp=BASE_TIME)
    second = service.authenticate(request, timestamp=BASE_TIME)

    assert first.identity_id == second.identity_id
    assert first.session_token != second.session_token


def test_authenticate_invalid_credentials_fails(service: AuthenticationService):
    service.enroll_credentials("Username/Password", "alice", "hunter2")

    result = service.authenticate(
        AuthenticationRequest(
            auth_type="Username/Password", identifier="alice", secret="wrong", metadata={}
        )
    )

    assert result.success is False
    assert result.session_token is None


def test_authenticate_unknown_provider_raises(service: AuthenticationService):
    with pytest.raises(UnknownProviderError):
        service.authenticate(
            AuthenticationRequest(auth_type="Carrier Pigeon", identifier="x", secret="y", metadata={})
        )


def test_failed_attempts_tracked_and_reset_on_success(service: AuthenticationService):
    service.enroll_credentials("Username/Password", "alice", "hunter2")
    bad_request = AuthenticationRequest(
        auth_type="Username/Password", identifier="alice", secret="wrong", metadata={}
    )
    service.authenticate(bad_request)
    service.authenticate(bad_request)

    assert service.failed_attempts("alice") == 2

    good_request = AuthenticationRequest(
        auth_type="Username/Password", identifier="alice", secret="hunter2", metadata={}
    )
    service.authenticate(good_request)

    assert service.failed_attempts("alice") == 0


def test_account_locked_after_max_failed_attempts(service: AuthenticationService):
    service.enroll_credentials("Username/Password", "alice", "hunter2")
    bad_request = AuthenticationRequest(
        auth_type="Username/Password", identifier="alice", secret="wrong", metadata={}
    )
    for _ in range(3):
        service.authenticate(bad_request)

    with pytest.raises(AccountLockedError):
        service.authenticate(bad_request)


def test_authenticate_service_accepts_api_client(service: AuthenticationService):
    service.enroll_credentials("API Client", "client-1", "secret-1")

    result = service.authenticate_service("client-1", "secret-1")

    assert result.success is True
    assert result.auth_type == "API Client"


def test_authenticate_service_rejects_non_service_type(service: AuthenticationService):
    with pytest.raises(InvalidAuthenticationTypeError):
        service.authenticate_service("alice", "hunter2", auth_type="Username/Password")


def test_oauth_provider_uses_pluggable_verifier(service: AuthenticationService):
    service.register_provider("OAuth Provider", OAuthProvider(lambda identifier, token: token == "valid-token"))

    result = service.authenticate(
        AuthenticationRequest(
            auth_type="OAuth Provider", identifier="alice", secret="valid-token", metadata={}
        )
    )

    assert result.success is True


def test_verify_credentials_checks_provider_directly(service: AuthenticationService):
    service.enroll_credentials("Username/Password", "alice", "hunter2")

    assert service.verify_credentials("Username/Password", "alice", "hunter2") is True
    assert service.verify_credentials("Username/Password", "alice", "wrong") is False


def test_logout_ends_session(service: AuthenticationService):
    service.enroll_credentials("Username/Password", "alice", "hunter2")
    result = service.authenticate(
        AuthenticationRequest(
            auth_type="Username/Password", identifier="alice", secret="hunter2", metadata={}
        )
    )

    service.logout(result.session_token)

    with pytest.raises(UnknownSessionError):
        service.verify_session(result.session_token)


def test_logout_unknown_session_raises(service: AuthenticationService):
    with pytest.raises(UnknownSessionError):
        service.logout("does-not-exist")


def test_providers_lists_registered_provider_names(service: AuthenticationService):
    auth_types = {entry["auth_type"] for entry in service.providers()}

    assert auth_types == {"Username/Password", "API Client", "OAuth Provider", "Service Account"}


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(auth_service_router)
    return TestClient(app)


def test_api_login_success(client: TestClient):
    from backend.security.auth_service import get_authentication_service

    get_authentication_service().enroll_credentials("Username/Password", "authsvc-login-alice", "hunter2")

    response = client.post(
        "/security/auth/login",
        json={"auth_type": "Username/Password", "identifier": "authsvc-login-alice", "secret": "hunter2"},
    )

    assert response.status_code == 200
    assert response.json()["success"] is True


def test_api_login_invalid_credentials_returns_401(client: TestClient):
    response = client.post(
        "/security/auth/login",
        json={"auth_type": "Username/Password", "identifier": "nobody", "secret": "wrong"},
    )

    assert response.status_code == 401


def test_api_login_unknown_provider_returns_422(client: TestClient):
    response = client.post(
        "/security/auth/login",
        json={"auth_type": "Carrier Pigeon", "identifier": "x", "secret": "y"},
    )

    assert response.status_code == 422


def test_api_logout(client: TestClient):
    from backend.security.auth_service import get_authentication_service

    get_authentication_service().enroll_credentials("Username/Password", "authsvc-logout-alice", "hunter2")
    login_response = client.post(
        "/security/auth/login",
        json={"auth_type": "Username/Password", "identifier": "authsvc-logout-alice", "secret": "hunter2"},
    )
    session_token = login_response.json()["session_token"]

    response = client.post("/security/auth/logout", json={"session_token": session_token})

    assert response.status_code == 200
    assert response.json()["success"] is True


def test_api_logout_unknown_session_returns_404(client: TestClient):
    response = client.post("/security/auth/logout", json={"session_token": "does-not-exist"})

    assert response.status_code == 404


def test_api_verify_valid_session(client: TestClient):
    from backend.security.auth_service import get_authentication_service

    get_authentication_service().enroll_credentials("Username/Password", "authsvc-verify-alice", "hunter2")
    login_response = client.post(
        "/security/auth/login",
        json={"auth_type": "Username/Password", "identifier": "authsvc-verify-alice", "secret": "hunter2"},
    )
    session_token = login_response.json()["session_token"]

    response = client.post("/security/auth/verify", json={"session_token": session_token})

    assert response.status_code == 200
    assert response.json()["valid"] is True


def test_api_verify_unknown_session_returns_404(client: TestClient):
    response = client.post("/security/auth/verify", json={"session_token": "does-not-exist"})

    assert response.status_code == 404


def test_api_list_providers(client: TestClient):
    response = client.get("/security/auth/providers")

    assert response.status_code == 200
    auth_types = {entry["auth_type"] for entry in response.json()}
    assert "Username/Password" in auth_types
    assert "OAuth Provider" in auth_types


# --- the OAuth provider fails closed ---

from backend.security.identity_registry import IdentityRegistry as _IdentityRegistry


def _oauth_request(secret="any-token", identifier="mallory", metadata=None):
    return AuthenticationRequest(auth_type="OAuth Provider", identifier=identifier, secret=secret, metadata=metadata or {})


def test_oauth_login_is_refused_when_no_verifier_is_configured():
    registry = _IdentityRegistry()
    service = AuthenticationService(registry)

    result = service.authenticate(_oauth_request())

    assert result.success is False
    assert "not configured" in result.message
    assert result.session_token is None
    assert registry.find_by_display_name("mallory") is None
    assert service.failed_attempts("mallory") == 0


def test_oauth_provider_reports_whether_it_is_configured():
    service = AuthenticationService(_IdentityRegistry())
    configured = {entry["auth_type"]: entry["configured"] for entry in service.providers()}
    assert configured["OAuth Provider"] is False
    assert configured["Username/Password"] is True

    service.register_provider("OAuth Provider", OAuthProvider(lambda identifier, token: token == "ok"))
    configured = {entry["auth_type"]: entry["configured"] for entry in service.providers()}
    assert configured["OAuth Provider"] is True


def test_configured_oauth_verifier_decides_and_a_failing_verifier_refuses():
    registry = _IdentityRegistry()
    service = AuthenticationService(registry)
    provider = OAuthProvider()
    provider.set_token_verifier(lambda identifier, token: token == "valid")
    service.register_provider("OAuth Provider", provider)

    assert service.authenticate(_oauth_request("invalid")).success is False
    assert registry.find_by_display_name("mallory") is None
    assert service.authenticate(_oauth_request("valid")).success is True

    def broken(identifier, token):
        raise RuntimeError("identity provider unreachable")

    service.register_provider("OAuth Provider", OAuthProvider(broken))
    assert service.authenticate(_oauth_request("valid", identifier="bob")).success is False
    # A truthy non-True return is not an approval either.
    service.register_provider("OAuth Provider", OAuthProvider(lambda identifier, token: "yes"))
    assert service.authenticate(_oauth_request("valid", identifier="carol")).success is False


def test_set_token_verifier_requires_a_callable():
    with pytest.raises(TypeError):
        OAuthProvider().set_token_verifier("not callable")


def test_login_metadata_cannot_set_privileged_identity_attributes():
    registry = _IdentityRegistry()
    service = AuthenticationService(registry)
    service.register_provider("OAuth Provider", OAuthProvider(lambda identifier, token: True))

    service.authenticate(_oauth_request(metadata={
        "roles": ["admin"], "is_admin": True, "email": "m@example.com", "locale": ["en"], "full_name": "M" * 1000,
    }))

    identity = registry.find_by_display_name("mallory")
    assert identity.metadata.attributes == {"email": "m@example.com"}


def test_oauth_login_endpoint_is_401_without_a_verifier(client):
    response = client.post(
        "/security/auth/login", json={"auth_type": "OAuth Provider", "identifier": "anyone", "secret": "x"}
    )

    assert response.status_code == 401
    assert "not configured" in response.json()["detail"]


def test_concurrent_first_logins_share_one_identity():
    import threading

    registry = _IdentityRegistry()
    service = AuthenticationService(registry)
    service.enroll_credentials("Username/Password", "dora", "pw")
    barrier = threading.Barrier(8)
    results = []

    def login():
        barrier.wait()
        results.append(service.authenticate(
            AuthenticationRequest(auth_type="Username/Password", identifier="dora", secret="pw", metadata={})
        ))

    threads = [threading.Thread(target=login) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert all(result.success for result in results)
    assert len({result.identity_id for result in results}) == 1


# --- lockouts expire, and per-identifier and session state is bounded ---

from datetime import datetime as _dt, timedelta as _td, timezone as _tz

from backend.security.auth_service import CredentialProvider

_T0 = _dt(2026, 12, 13, 12, 0, tzinfo=_tz.utc)


def _pw(identifier: str, secret: str) -> AuthenticationRequest:
    return AuthenticationRequest(auth_type="Username/Password", identifier=identifier, secret=secret, metadata={})


def _locking_service(**kwargs) -> AuthenticationService:
    service = AuthenticationService(
        _IdentityRegistry(), max_failed_attempts=3, lockout_window=_td(minutes=15), **kwargs
    )
    service.enroll_credentials("Username/Password", "victim", "right")
    return service


def test_a_lockout_expires_and_the_right_password_then_works():
    service = _locking_service()
    for minute in range(3):
        assert service.authenticate(_pw("victim", "wrong"), timestamp=_T0 + _td(minutes=minute)).success is False

    with pytest.raises(AccountLockedError):
        service.authenticate(_pw("victim", "right"), timestamp=_T0 + _td(minutes=5))
    assert service.is_locked("victim", timestamp=_T0 + _td(minutes=16))

    result = service.authenticate(_pw("victim", "right"), timestamp=_T0 + _td(minutes=18))
    assert result.success is True
    assert service.failed_attempts("victim", timestamp=_T0 + _td(minutes=18)) == 0


def test_failures_outside_the_window_start_a_new_count():
    service = _locking_service()
    service.authenticate(_pw("victim", "wrong"), timestamp=_T0)
    service.authenticate(_pw("victim", "wrong"), timestamp=_T0 + _td(minutes=1))
    assert service.failed_attempts("victim", timestamp=_T0 + _td(minutes=2)) == 2

    service.authenticate(_pw("victim", "wrong"), timestamp=_T0 + _td(minutes=20))

    assert service.failed_attempts("victim", timestamp=_T0 + _td(minutes=20)) == 1
    assert service.is_locked("victim", timestamp=_T0 + _td(minutes=20)) is False


def test_failure_records_are_bounded_and_lapsed_ones_are_cleaned_up():
    service = _locking_service(max_tracked_identifiers=50)
    for index in range(3):
        service.authenticate(_pw("victim", "wrong"), timestamp=_T0)
    for index in range(500):
        service.authenticate(_pw(f"made-up-{index}", "x"), timestamp=_T0 + _td(seconds=index))

    assert service.tracked_identifier_count() <= 50
    # The flood evicted ordinary failure records, not the active lock.
    assert service.is_locked("victim", timestamp=_T0 + _td(minutes=10))

    service.authenticate(_pw("late", "x"), timestamp=_T0 + _td(hours=2))
    assert service.tracked_identifier_count() <= 50


def test_concurrent_failures_are_all_counted():
    import threading

    service = _locking_service()
    service._max_failed_attempts = 1000
    barrier = threading.Barrier(10)

    def fail():
        barrier.wait()
        for _ in range(20):
            service.authenticate(_pw("victim", "wrong"), timestamp=_T0)

    threads = [threading.Thread(target=fail) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert service.failed_attempts("victim", timestamp=_T0) == 200


def test_credentials_are_compared_in_constant_time(monkeypatch):
    import backend.security.auth_service as module

    calls = []
    real = module.hmac.compare_digest

    def spy(left, right):
        calls.append((left, right))
        return real(left, right)

    monkeypatch.setattr(module.hmac, "compare_digest", spy)
    provider = CredentialProvider("user")
    provider.enroll("alice", "pw")

    assert provider.verify("alice", "pw") is True
    assert provider.verify("alice", "nope") is False
    assert provider.verify("nobody", "pw") is False  # still does the comparison work
    assert len(calls) == 3


def test_sessions_expire_and_are_bounded():
    service = AuthenticationService(_IdentityRegistry(), session_ttl=_td(hours=1), max_sessions=5)
    service.enroll_credentials("Username/Password", "alice", "pw")
    first = service.authenticate(_pw("alice", "pw"), timestamp=_T0).session_token

    assert service.verify_session(first, timestamp=_T0 + _td(minutes=59))["auth_type"] == "Username/Password"
    with pytest.raises(UnknownSessionError):
        service.verify_session(first, timestamp=_T0 + _td(minutes=61))

    tokens = [service.authenticate(_pw("alice", "pw"), timestamp=_T0 + _td(hours=2)).session_token for _ in range(9)]
    assert service.session_count() == 5
    with pytest.raises(UnknownSessionError):
        service.verify_session(tokens[0], timestamp=_T0 + _td(hours=2))
    assert service.verify_session(tokens[-1], timestamp=_T0 + _td(hours=2))


def test_invalid_limits_are_rejected():
    with pytest.raises(ValueError):
        AuthenticationService(_IdentityRegistry(), max_failed_attempts=0)
    with pytest.raises(ValueError):
        AuthenticationService(_IdentityRegistry(), lockout_window=_td(0))


def _parallel_logins(service, secrets_by_thread):
    import threading

    outcomes, barrier = [], threading.Barrier(len(secrets_by_thread))

    def attempt(secret):
        barrier.wait()
        try:
            result = service.authenticate(AuthenticationRequest("Username/Password", "bob", secret, {}))
            outcomes.append("success" if result.success else "invalid")
        except AccountLockedError:
            outcomes.append("locked")

    threads = [threading.Thread(target=attempt, args=(secret,)) for secret in secrets_by_thread]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return outcomes


def test_parallel_guesses_cannot_exceed_the_lockout_limit():
    service = AuthenticationService(IdentityRegistry(), max_failed_attempts=3)
    service.enroll_credentials("Username/Password", "bob", "correct-horse")
    provider = service._require_provider("Username/Password")
    verified, original_verify = [], provider.verify

    def counting_verify(identifier, secret):
        verified.append(secret)
        return original_verify(identifier, secret)

    provider.verify = counting_verify
    outcomes = _parallel_logins(service, [f"wrong-{i}" for i in range(40)])
    assert len(verified) <= 3
    assert outcomes.count("invalid") <= 3
    assert outcomes.count("locked") >= 37
    assert service.is_locked("bob")


def test_correct_password_racing_many_guesses_cannot_bypass_the_lockout():
    service = AuthenticationService(IdentityRegistry(), max_failed_attempts=3)
    service.enroll_credentials("Username/Password", "bob", "correct-horse")
    outcomes = _parallel_logins(service, [f"wrong-{i}" for i in range(39)] + ["correct-horse"])
    assert outcomes.count("invalid") + outcomes.count("success") <= 3
    assert outcomes.count("locked") >= 37


def test_a_verifier_error_releases_its_reserved_attempt():
    service = AuthenticationService(IdentityRegistry(), max_failed_attempts=2)
    service.enroll_credentials("Username/Password", "bob", "pw")
    provider = service._require_provider("Username/Password")
    original_verify = provider.verify
    provider.verify = lambda identifier, secret: (_ for _ in ()).throw(RuntimeError("backend down"))
    with pytest.raises(RuntimeError):
        service.authenticate(AuthenticationRequest("Username/Password", "bob", "pw", {}))
    provider.verify = original_verify
    assert service._in_flight == {}
    # The errored attempt counted as one failure; one attempt is still allowed and succeeds.
    assert service.authenticate(AuthenticationRequest("Username/Password", "bob", "pw", {})).success


def test_reservations_are_per_identifier():
    service = AuthenticationService(IdentityRegistry(), max_failed_attempts=1)
    service.enroll_credentials("Username/Password", "bob", "pw")
    service.enroll_credentials("Username/Password", "eve", "pw2")
    with pytest.raises(AccountLockedError):
        service.authenticate(AuthenticationRequest("Username/Password", "bob", "x", {}))
        service.authenticate(AuthenticationRequest("Username/Password", "bob", "x", {}))
    assert service.authenticate(AuthenticationRequest("Username/Password", "eve", "pw2", {})).success
