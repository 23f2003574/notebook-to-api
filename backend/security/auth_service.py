from __future__ import annotations

import hashlib
import hmac
import os
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Callable, Optional

from fastapi import APIRouter, Body, HTTPException

from .identity_registry import (
    Identity,
    IdentityAlreadyExistsError,
    IdentityRegistry,
    get_identity_registry,
)

_HASH_ITERATIONS = 100_000

AUTH_TYPES = (
    "Username/Password",
    "API Client",
    "OAuth Provider",
    "Service Account",
)

_SERVICE_AUTH_TYPES = ("API Client", "Service Account")

DEFAULT_MAX_FAILED_ATTEMPTS = 5
# Failures are counted in a fixed window that opens at the first failure; reaching the limit locks the
# identifier for one more window, after which it unlocks by itself. A lock can therefore be caused by anyone
# who knows an identifier, but never permanently.
DEFAULT_LOCKOUT_WINDOW = timedelta(minutes=15)
# Upper bounds on per-identifier failure records and on live sessions, so a stream of made-up identifiers or
# logins cannot grow this process's memory without limit.
DEFAULT_MAX_TRACKED_IDENTIFIERS = 10_000
DEFAULT_SESSION_TTL = timedelta(hours=8)
DEFAULT_MAX_SESSIONS = 10_000

# The only request metadata copied onto a newly created identity: descriptive profile fields. Anything else a
# caller sends (roles, flags such as "admin", an identity_type) is dropped, so a login request cannot grant
# itself attributes that other components might read as privileges.
IDENTITY_METADATA_ATTRIBUTES = frozenset({"email", "full_name", "locale", "timezone", "department"})
_MAX_METADATA_VALUE_LENGTH = 256


def _allowed_identity_attributes(metadata) -> dict:
    if not isinstance(metadata, dict):
        return {}
    return {
        key: value
        for key, value in metadata.items()
        if key in IDENTITY_METADATA_ATTRIBUTES and isinstance(value, str) and len(value) <= _MAX_METADATA_VALUE_LENGTH
    }


def _new_id() -> str:
    return uuid.uuid4().hex


def _hash_secret(secret: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", secret.encode("utf-8"), salt, _HASH_ITERATIONS).hex()


class UnknownProviderError(ValueError):
    pass


class UnknownSessionError(KeyError):
    pass


class AccountLockedError(ValueError):
    pass


class InvalidAuthenticationTypeError(ValueError):
    pass


@dataclass(frozen=True)
class AuthenticationRequest:
    """A request to authenticate a principal against a pluggable provider."""

    auth_type: str
    identifier: str
    secret: str
    metadata: dict


@dataclass(frozen=True)
class AuthenticationResult:
    """The outcome of an authentication attempt."""

    success: bool
    auth_type: Optional[str] = None
    identity_id: Optional[str] = None
    session_token: Optional[str] = None
    message: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "success": self.success,
            "auth_type": self.auth_type,
            "identity_id": self.identity_id,
            "session_token": self.session_token,
            "message": self.message,
        }


class CredentialProvider:
    """Verifies a secret enrolled directly with this provider (password, API key, ...)."""

    def __init__(self, identity_type: str) -> None:
        self.identity_type = identity_type
        self._credentials: dict[str, tuple] = {}
        self._lock = Lock()

    def enroll(self, identifier: str, secret: str) -> None:
        salt = os.urandom(16)
        with self._lock:
            self._credentials[identifier] = (salt, _hash_secret(secret, salt))

    def verify(self, identifier: str, secret: str) -> bool:
        with self._lock:
            record = self._credentials.get(identifier)
        if record is None:
            # Same key-derivation work as a real check, so timing does not reveal which identifiers exist.
            hmac.compare_digest(_hash_secret(secret, _DUMMY_SALT), _DUMMY_HASH)
            return False
        salt, expected_hash = record
        return hmac.compare_digest(_hash_secret(secret, salt), expected_hash)


_DUMMY_SALT = os.urandom(16)
_DUMMY_HASH = _hash_secret(uuid.uuid4().hex, _DUMMY_SALT)


@dataclass
class _FailureRecord:
    count: int
    window_started_at: datetime
    locked_until: Optional[datetime] = None


class OAuthProvider:
    """Verifies externally-issued tokens through a verifier callback that must be supplied explicitly.

    There is no default verifier: until one is configured every token is refused, so the provider can never
    authenticate a caller merely because it sent a non-empty secret. A verifier that raises is treated as a
    refusal too (fail closed).
    """

    identity_type = "user"

    def __init__(self, token_verifier: Optional[Callable[[str, str], bool]] = None) -> None:
        self._token_verifier = token_verifier

    @property
    def configured(self) -> bool:
        return self._token_verifier is not None

    def set_token_verifier(self, token_verifier: Callable[[str, str], bool]) -> None:
        if not callable(token_verifier):
            raise TypeError("token_verifier must be callable")
        self._token_verifier = token_verifier

    def enroll(self, identifier: str, secret: str) -> None:
        pass

    def verify(self, identifier: str, secret: str) -> bool:
        verifier = self._token_verifier
        if verifier is None or not secret:
            return False
        try:
            return verifier(identifier, secret) is True
        except Exception:  # noqa: BLE001 - a broken verifier must refuse, never let the caller in or turn into a 500
            return False


def _provider_configured(provider: object) -> bool:
    return bool(getattr(provider, "configured", True))


class AuthenticationService:
    """Verifies user and service identity across pluggable providers and issues sessions."""

    def __init__(
        self,
        identity_registry: Optional[IdentityRegistry] = None,
        *,
        max_failed_attempts: int = DEFAULT_MAX_FAILED_ATTEMPTS,
        lockout_window: timedelta = DEFAULT_LOCKOUT_WINDOW,
        max_tracked_identifiers: int = DEFAULT_MAX_TRACKED_IDENTIFIERS,
        session_ttl: timedelta = DEFAULT_SESSION_TTL,
        max_sessions: int = DEFAULT_MAX_SESSIONS,
    ) -> None:
        if max_failed_attempts < 1 or max_tracked_identifiers < 1 or max_sessions < 1:
            raise ValueError("limits must be positive")
        if lockout_window <= timedelta(0) or session_ttl <= timedelta(0):
            raise ValueError("lockout_window and session_ttl must be positive")
        self._identity_registry = identity_registry or get_identity_registry()
        self._max_failed_attempts = max_failed_attempts
        self._lockout_window = lockout_window
        self._max_tracked_identifiers = max_tracked_identifiers
        self._session_ttl = session_ttl
        self._max_sessions = max_sessions
        self._providers: dict[str, object] = {
            "Username/Password": CredentialProvider("user"),
            "API Client": CredentialProvider("api_client"),
            "Service Account": CredentialProvider("service_account"),
            "OAuth Provider": OAuthProvider(),
        }
        # Both are kept oldest-first so the bound evicts the stalest entries.
        self._sessions: OrderedDict[str, tuple] = OrderedDict()
        self._failed_attempts: OrderedDict[str, _FailureRecord] = OrderedDict()
        # Attempts admitted but not yet verified, per identifier. Admission counts them against the lockout limit,
        # so parallel guesses cannot all pass one stale check while the slow key derivation runs unlocked.
        self._in_flight: dict[str, int] = {}
        self._lock = Lock()

    def register_provider(self, auth_type: str, provider: object) -> None:
        with self._lock:
            self._providers[auth_type] = provider

    def _require_provider(self, auth_type: str):
        provider = self._providers.get(auth_type)
        if provider is None:
            raise UnknownProviderError(f"unknown auth provider '{auth_type}'")
        return provider

    def enroll_credentials(self, auth_type: str, identifier: str, secret: str) -> None:
        self._require_provider(auth_type).enroll(identifier, secret)

    def providers(self) -> list:
        return [
            {
                "auth_type": auth_type,
                "identity_type": provider.identity_type,
                "configured": _provider_configured(provider),
            }
            for auth_type, provider in sorted(self._providers.items())
        ]

    def verify_credentials(self, auth_type: str, identifier: str, secret: str) -> bool:
        return self._require_provider(auth_type).verify(identifier, secret)

    def authenticate(
        self, request: AuthenticationRequest, *, timestamp: Optional[datetime] = None
    ) -> AuthenticationResult:
        provider = self._require_provider(request.auth_type)
        if not _provider_configured(provider):
            # Not a wrong secret, so it neither counts towards a lockout nor creates anything.
            return AuthenticationResult(
                success=False,
                auth_type=request.auth_type,
                message=f"auth provider '{request.auth_type}' is not configured",
            )

        now = timestamp or datetime.now(timezone.utc)
        with self._lock:
            record = self._current_failures(request.identifier, now)
            if record is not None and record.locked_until is not None:
                raise AccountLockedError(request.identifier)
            failures = record.count if record is not None else 0
            in_flight = self._in_flight.get(request.identifier, 0)
            if failures + in_flight >= self._max_failed_attempts:
                # Every remaining attempt in this window is already being verified: admitting another could let
                # more guesses through than the lockout allows.
                raise AccountLockedError(request.identifier)
            self._in_flight[request.identifier] = in_flight + 1

        verified = False
        try:
            verified = provider.verify(request.identifier, request.secret)
        finally:
            with self._lock:
                self._release_attempt(request.identifier)
                if verified:
                    self._failed_attempts.pop(request.identifier, None)
                else:
                    self._record_failure(request.identifier, now)
        if not verified:
            return AuthenticationResult(
                success=False, auth_type=request.auth_type, message="invalid credentials"
            )

        identity = self._identity_registry.find_by_display_name(request.identifier)
        if identity is None:
            try:
                identity = self._identity_registry.register_identity(
                    request.identifier,
                    provider.identity_type,
                    attributes=_allowed_identity_attributes(request.metadata),
                    timestamp=timestamp,
                )
            except IdentityAlreadyExistsError:
                # A concurrent first login for the same identifier registered it first.
                identity = self._identity_registry.find_by_display_name(request.identifier)
                if identity is None:
                    raise

        token = _new_id()
        with self._lock:
            self._store_session(
                token, {"identity_id": identity.identity_id, "auth_type": request.auth_type}, now
            )
        return AuthenticationResult(
            success=True,
            auth_type=request.auth_type,
            identity_id=identity.identity_id,
            session_token=token,
        )

    def authenticate_service(
        self,
        client_id: str,
        client_secret: str,
        *,
        auth_type: str = "API Client",
        timestamp: Optional[datetime] = None,
    ) -> AuthenticationResult:
        if auth_type not in _SERVICE_AUTH_TYPES:
            raise InvalidAuthenticationTypeError(
                f"'{auth_type}' is not a service authentication type"
            )
        request = AuthenticationRequest(
            auth_type=auth_type, identifier=client_id, secret=client_secret, metadata={}
        )
        return self.authenticate(request, timestamp=timestamp)

    def failed_attempts(self, identifier: str, *, timestamp: Optional[datetime] = None) -> int:
        now = timestamp or datetime.now(timezone.utc)
        with self._lock:
            record = self._current_failures(identifier, now)
            return record.count if record is not None else 0

    def is_locked(self, identifier: str, *, timestamp: Optional[datetime] = None) -> bool:
        now = timestamp or datetime.now(timezone.utc)
        with self._lock:
            record = self._current_failures(identifier, now)
            return record is not None and record.locked_until is not None

    def tracked_identifier_count(self) -> int:
        with self._lock:
            return len(self._failed_attempts)

    def session_count(self) -> int:
        with self._lock:
            return len(self._sessions)

    def logout(self, session_token: str) -> None:
        with self._lock:
            if session_token not in self._sessions:
                raise UnknownSessionError(session_token)
            del self._sessions[session_token]

    def verify_session(self, session_token: str, *, timestamp: Optional[datetime] = None) -> dict:
        now = timestamp or datetime.now(timezone.utc)
        with self._lock:
            entry = self._sessions.get(session_token)
            if entry is not None and now >= entry[1]:
                del self._sessions[session_token]
                entry = None
        if entry is None:
            raise UnknownSessionError(session_token)
        return dict(entry[0])

    # --- the callers below hold self._lock ---

    def _current_failures(self, identifier: str, now: datetime) -> Optional[_FailureRecord]:
        """The identifier's failure record, or None once its window (and any lock) has passed."""
        record = self._failed_attempts.get(identifier)
        if record is None:
            return None
        if record.locked_until is not None:
            if now < record.locked_until:
                return record
        elif now < record.window_started_at + self._lockout_window:
            return record
        del self._failed_attempts[identifier]
        return None

    def _release_attempt(self, identifier: str) -> None:
        remaining = self._in_flight.get(identifier, 0) - 1
        if remaining > 0:
            self._in_flight[identifier] = remaining
        else:
            self._in_flight.pop(identifier, None)

    def _record_failure(self, identifier: str, now: datetime) -> None:
        record = self._current_failures(identifier, now)
        if record is None:
            record = _FailureRecord(count=0, window_started_at=now)
            self._failed_attempts[identifier] = record
        record.count += 1
        if record.count >= self._max_failed_attempts and record.locked_until is None:
            record.locked_until = now + self._lockout_window
        self._failed_attempts.move_to_end(identifier)
        self._prune_failures(now)

    def _prune_failures(self, now: datetime) -> None:
        if len(self._failed_attempts) <= self._max_tracked_identifiers:
            return
        for identifier in list(self._failed_attempts):
            self._current_failures(identifier, now)  # drops it when it has lapsed
        # Still over: forget the oldest records that are not locks first, so a flood of made-up identifiers
        # cannot be used to clear an active lock; only then the oldest locks.
        excess = len(self._failed_attempts) - self._max_tracked_identifiers
        for identifier in [key for key, value in self._failed_attempts.items() if value.locked_until is None]:
            if excess <= 0:
                break
            del self._failed_attempts[identifier]
            excess -= 1
        while excess > 0:
            self._failed_attempts.popitem(last=False)
            excess -= 1

    def _store_session(self, token: str, session: dict, now: datetime) -> None:
        for existing in [key for key, (_, expires_at) in self._sessions.items() if now >= expires_at]:
            del self._sessions[existing]
        self._sessions[token] = (session, now + self._session_ttl)
        while len(self._sessions) > self._max_sessions:
            self._sessions.popitem(last=False)


_authentication_service = AuthenticationService()


def get_authentication_service() -> AuthenticationService:
    return _authentication_service


router = APIRouter(prefix="/security/auth", tags=["security-auth-service"])


@router.post("/login")
def login_endpoint(payload: dict = Body(default={})) -> dict:
    request = AuthenticationRequest(
        auth_type=payload.get("auth_type", ""),
        identifier=payload.get("identifier", ""),
        secret=payload.get("secret", ""),
        metadata=payload.get("metadata", {}),
    )
    try:
        result = get_authentication_service().authenticate(request)
    except UnknownProviderError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except AccountLockedError as exc:
        raise HTTPException(status_code=423, detail=f"account '{exc}' is locked")
    if not result.success:
        raise HTTPException(status_code=401, detail=result.message)
    return result.to_dict()


@router.post("/logout")
def logout_endpoint(payload: dict = Body(default={})) -> dict:
    try:
        get_authentication_service().logout(payload.get("session_token", ""))
    except UnknownSessionError:
        raise HTTPException(status_code=404, detail="unknown session")
    return {"success": True}


@router.post("/verify")
def verify_endpoint(payload: dict = Body(default={})) -> dict:
    try:
        session = get_authentication_service().verify_session(payload.get("session_token", ""))
    except UnknownSessionError:
        raise HTTPException(status_code=404, detail="unknown session")
    return {"valid": True, **session}


@router.get("/providers")
def list_providers_endpoint() -> list:
    return get_authentication_service().providers()
