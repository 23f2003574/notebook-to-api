"""Security regressions checked over HTTP, through the routers, with parallel clients.

The unit tests next to this file call the services directly; these go through the route handlers (status codes,
bodies, the lockout and replay answers a client actually sees) so a wrapper that swallowed or remapped an error
would fail here.
"""
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.security import auth_service, authentication, jwt_service
from backend.security.auth_service import AuthenticationService, IdentityRegistry
from backend.security.authentication import AuthenticationManager
from backend.security.jwt_service import JWTTokenService


def _parallel(count, call):
    barrier, results = threading.Barrier(count), []

    def run(index):
        barrier.wait()
        results.append(call(index))

    threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


@pytest.fixture
def client(monkeypatch):
    manager = AuthenticationManager()
    manager.register("ada", "pw")
    monkeypatch.setattr(authentication, "_authentication_manager", manager)
    monkeypatch.setattr(jwt_service, "_jwt_token_service", JWTTokenService(manager))
    service = AuthenticationService(IdentityRegistry(), max_failed_attempts=3)
    service.enroll_credentials("Username/Password", "bob", "correct-horse")
    monkeypatch.setattr(auth_service, "_authentication_service", service)
    app = FastAPI()
    app.include_router(jwt_service.router)
    app.include_router(auth_service.router)
    return TestClient(app)


def test_a_refresh_token_works_once_over_http_even_when_replayed_in_parallel(client):
    issued = client.post("/security/token", json={"username": "ada", "password": "pw"}).json()
    replies = _parallel(16, lambda _: client.post("/security/token/refresh", json={"refresh_token": issued["refresh_token"]}).status_code)
    assert sorted(replies) == [200] + [404] * 15


def test_the_rotated_refresh_token_works_and_the_spent_one_stays_dead(client):
    issued = client.post("/security/token", json={"username": "ada", "password": "pw"}).json()
    rotated = client.post("/security/token/refresh", json={"refresh_token": issued["refresh_token"]})
    assert rotated.status_code == 200
    assert client.post("/security/token/refresh", json={"refresh_token": rotated.json()["refresh_token"]}).status_code == 200
    assert client.post("/security/token/refresh", json={"refresh_token": issued["refresh_token"]}).status_code == 404


def test_parallel_wrong_passwords_over_http_lock_the_account_after_the_limit(client):
    login = lambda secret: client.post("/security/auth/login", json={
        "auth_type": "Username/Password", "identifier": "bob", "secret": secret}).status_code
    replies = _parallel(30, lambda i: login(f"wrong-{i}"))
    assert replies.count(401) <= 3 and replies.count(423) >= 27
    assert login("correct-horse") == 423  # the right password does not unlock a locked account
