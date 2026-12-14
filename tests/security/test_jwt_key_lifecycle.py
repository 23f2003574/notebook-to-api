"""JWT signing keys can be configured and persisted; revocations are forgotten once their tokens expire."""
import os
import stat
import threading
from datetime import datetime, timedelta, timezone

import pytest

from backend.security.authentication import AuthenticationManager
from backend.security.jwt_manager import JWTRevokedError, JWTTokenManager
from backend.security.jwt_service import JWTTokenService, TokenRevokedError
from backend.security.jwt_support import (
    RevocationList,
    SigningKeyConfigurationError,
    resolve_signing_key,
)

STRONG = "k" * 40


@pytest.fixture
def user_id():
    manager = AuthenticationManager()
    return manager, manager.register("alice", "hunter2-hunter2").user_id


def test_an_explicit_key_wins_then_the_environment_then_the_file(tmp_path):
    key_file = tmp_path / "jwt.key"
    key_file.write_text("f" * 40 + "\n")

    assert resolve_signing_key("explicit", {}) == (b"explicit", "argument")
    assert resolve_signing_key(None, {"NOTEBOOK_API_JWT_SECRET_KEY": STRONG}) == (STRONG.encode(), "environment")
    assert resolve_signing_key(None, {"NOTEBOOK_API_JWT_SECRET_KEY_FILE": str(key_file)}) == (b"f" * 40, "file")


def test_without_configuration_the_key_is_ephemeral_and_says_so(caplog):
    key, source = resolve_signing_key(None, {})

    assert source == "ephemeral" and len(key) == 64
    assert "ephemeral" in caplog.text


def test_a_missing_key_file_is_created_once_private_and_reused(tmp_path):
    key_file = tmp_path / "jwt.key"
    environ = {"NOTEBOOK_API_JWT_SECRET_KEY_FILE": str(key_file)}

    first, _ = resolve_signing_key(None, environ)
    second, _ = resolve_signing_key(None, environ)

    assert first == second
    assert stat.S_IMODE(os.stat(key_file).st_mode) == 0o600


def test_concurrent_first_starts_agree_on_one_key(tmp_path):
    environ = {"NOTEBOOK_API_JWT_SECRET_KEY_FILE": str(tmp_path / "jwt.key")}
    keys, barrier = [], threading.Barrier(8)

    def start():
        barrier.wait()
        keys.append(resolve_signing_key(None, environ)[0])

    threads = [threading.Thread(target=start) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(keys) == 8 and len(set(keys)) == 1


def _start_process(path, barrier, results):
    barrier.wait()
    try:
        results.put(("ok", resolve_signing_key(None, {"NOTEBOOK_API_JWT_SECRET_KEY_FILE": path})[0]))
    except Exception as exc:  # noqa: BLE001 - reported to the parent as a failed start
        results.put((type(exc).__name__, b""))


def test_concurrently_starting_processes_never_read_an_empty_key(tmp_path):
    import multiprocessing

    context = multiprocessing.get_context("fork")
    failures, disagreements = 0, 0
    for trial in range(200):
        path = str(tmp_path / f"jwt-{trial}.key")
        barrier, results = context.Barrier(8), context.Queue()
        processes = [context.Process(target=_start_process, args=(path, barrier, results)) for _ in range(8)]
        for process in processes:
            process.start()
        outcomes = [results.get(timeout=30) for _ in processes]
        for process in processes:
            process.join()
        failures += sum(1 for status, _ in outcomes if status != "ok")
        disagreements += len({key for _, key in outcomes}) != 1
    assert (failures, disagreements) == (0, 0)
    leftovers = [name for name in os.listdir(tmp_path) if name.endswith(".tmp")]
    assert leftovers == []


def test_an_existing_key_file_is_never_replaced(tmp_path):
    path = tmp_path / "jwt.key"
    path.write_text("k" * 40 + "\n", encoding="utf-8")
    assert resolve_signing_key(None, {"NOTEBOOK_API_JWT_SECRET_KEY_FILE": str(path)})[0] == b"k" * 40
    assert path.read_text(encoding="utf-8") == "k" * 40 + "\n"


def test_a_malformed_key_file_fails_closed_without_revealing_it(tmp_path):
    path = tmp_path / "jwt.key"
    path.write_text("tooshort-secret\n", encoding="utf-8")
    with pytest.raises(SigningKeyConfigurationError) as raised:
        resolve_signing_key(None, {"NOTEBOOK_API_JWT_SECRET_KEY_FILE": str(path)})
    assert "tooshort-secret" not in str(raised.value)


@pytest.mark.parametrize(
    "environ",
    [
        {"NOTEBOOK_API_JWT_SECRET_KEY": "short"},
        {"NOTEBOOK_API_JWT_SECRET_KEY_FILE": "/nonexistent-dir-for-jwt/key"},
    ],
)
def test_weak_or_unusable_configuration_fails_closed(environ):
    with pytest.raises(SigningKeyConfigurationError) as info:
        resolve_signing_key(None, environ)
    assert "short" not in str(info.value)


def test_an_empty_key_file_is_refused(tmp_path):
    key_file = tmp_path / "jwt.key"
    key_file.write_text("")

    with pytest.raises(SigningKeyConfigurationError, match="empty"):
        resolve_signing_key(None, {"NOTEBOOK_API_JWT_SECRET_KEY_FILE": str(key_file)})


def test_tokens_survive_a_restart_with_a_persistent_key(user_id, monkeypatch, tmp_path):
    authentication, uid = user_id
    monkeypatch.setenv("NOTEBOOK_API_JWT_SECRET_KEY_FILE", str(tmp_path / "jwt.key"))

    access, _ = JWTTokenManager(authentication).issue(uid)
    restarted = JWTTokenManager(authentication)  # a new process reading the same key file

    assert restarted.signing_key_source == "file"
    assert restarted.validate(access.token).subject == uid

    token = JWTTokenService(authentication).issue(uid).access_token
    assert JWTTokenService(authentication).validate(token).subject == uid


def test_revocation_list_forgets_only_expired_tokens_once_over_its_threshold():
    now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    revoked = RevocationList(prune_at=5)
    for index in range(5):
        revoked.add(f"old-{index}", now - timedelta(minutes=1), now=now)
    assert len(revoked) == 5  # nothing is swept below the threshold

    revoked.add("live", now + timedelta(minutes=10), now=now)

    assert len(revoked) == 1
    assert "live" in revoked and "old-0" not in revoked


@pytest.mark.parametrize("make, error", [
    (lambda auth: JWTTokenManager(auth, secret_key=STRONG), JWTRevokedError),
    (lambda auth: JWTTokenService(auth, secret_key=STRONG), TokenRevokedError),
])
def test_revoked_tokens_stay_rejected_and_the_list_stays_bounded(user_id, monkeypatch, make, error):
    authentication, uid = user_id
    monkeypatch.setenv("NOTEBOOK_API_JWT_REVOCATION_PRUNE_AT", "20")
    service = make(authentication)
    past = datetime.now(timezone.utc) - timedelta(days=1)

    def issue(timestamp=None):
        issued = service.issue(uid, timestamp=timestamp)
        return issued[0].token if isinstance(issued, tuple) else issued.access_token

    for _ in range(100):
        service.revoke(access_token=issue(past)) if isinstance(service, JWTTokenManager) else service.revoke(issue(past))
    live = issue()
    service.revoke(access_token=live) if isinstance(service, JWTTokenManager) else service.revoke(live)

    assert service.revoked_count() <= 21
    with pytest.raises(error):
        service.validate(live)
