"""Isolation must not change the HTTP contract of Response objects returned by notebook functions."""
import os

import pytest
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from fastapi.testclient import TestClient

from backend.generator.api_generator import generate_fastapi_code
from tests.test_generator import _register_fake_notebook_module

HEADERS = {"X-API-Key": "notebook-to-api-dev-key"}
pytestmark = pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX isolation")


def plain():
    return PlainTextResponse("hi")


def as_json():
    return JSONResponse({"a": 1}, status_code=201, headers={"X-Custom": "yes"})


def binary():
    return Response(content=bytes(range(256)), media_type="application/octet-stream")


def redirect():
    return RedirectResponse("/elsewhere", status_code=307)


def cookie():
    r = PlainTextResponse("c")
    r.set_cookie("a", "1")
    r.set_cookie("b", "2")
    return r


def stream():
    return StreamingResponse(iter([b"x"]))


def file():
    return FileResponse("/etc/hostname")


def data():
    return {"k": [1, 2, 3]}


async def aplain():
    return PlainTextResponse("async hi")


def forged():
    return {"status_code": 200}


FUNCS = (plain, as_json, binary, redirect, cookie, stream, file, data, aplain, forged)


def _client(monkeypatch, isolate="1"):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_EXECUTION", isolate)
    functions = [{"name": f.__name__, "args": [], "return_type": "str", **({"is_async": True} if f is aplain else {})} for f in FUNCS]
    _register_fake_notebook_module(monkeypatch)
    ns = {"__name__": "generated_app"}
    exec(compile(generate_fastapi_code(functions), "<generated>", "exec"), ns)
    for f in FUNCS:
        setattr(ns["notebook_module"], f.__name__, f)
    return ns, TestClient(ns["app"], raise_server_exceptions=False, follow_redirects=False)


def _post(client, name):
    return client.post(f"/{name}", json={}, headers=HEADERS)


def test_plain_text_is_really_text_plain(monkeypatch):
    _, c = _client(monkeypatch)
    r = _post(c, "plain")
    assert r.status_code == 200 and r.text == "hi" and r.headers["content-type"].startswith("text/plain")


def test_the_isolated_response_matches_the_unisolated_one_for_every_supported_type(monkeypatch):
    _, iso = _client(monkeypatch)
    _, direct = _client(monkeypatch, isolate="0")
    for name in ("plain", "as_json", "binary", "redirect", "cookie", "aplain"):
        a, b = _post(iso, name), _post(direct, name)
        assert (a.status_code, a.content) == (b.status_code, b.content), name
        assert a.headers.get_list("content-type") == b.headers.get_list("content-type"), name


def test_status_and_custom_headers_survive(monkeypatch):
    _, c = _client(monkeypatch)
    r = _post(c, "as_json")
    assert r.status_code == 201 and r.json() == {"a": 1} and r.headers["x-custom"] == "yes"
    assert r.headers["content-type"].startswith("application/json")


def test_binary_bodies_survive_byte_for_byte(monkeypatch):
    _, c = _client(monkeypatch)
    assert _post(c, "binary").content == bytes(range(256))


def test_redirects_keep_status_and_location(monkeypatch):
    _, c = _client(monkeypatch)
    r = _post(c, "redirect")
    assert r.status_code == 307 and r.headers["location"] == "/elsewhere"


def test_repeated_headers_such_as_cookies_survive(monkeypatch):
    _, c = _client(monkeypatch)
    cookies = _post(c, "cookie").headers.get_list("set-cookie")
    assert len(cookies) == 2 and cookies[0].startswith("a=") and cookies[1].startswith("b=")


def test_ordinary_return_values_are_unchanged(monkeypatch):
    _, c = _client(monkeypatch)
    assert _post(c, "data").json() == {"result": {"k": [1, 2, 3]}}


def test_unsupported_response_types_fail_safely(monkeypatch):
    _, c = _client(monkeypatch)
    for name in ("stream", "file"):
        r = _post(c, name)
        assert r.status_code == 500 and "hostname" not in r.text
    assert _post(c, "plain").status_code == 200  # the app keeps serving


def test_a_plain_dict_that_looks_like_a_response_is_just_data(monkeypatch):
    _, c = _client(monkeypatch)
    assert _post(c, "forged").json() == {"result": {"status_code": 200}}


def test_the_restore_step_refuses_unsafe_or_malformed_envelopes(monkeypatch):
    ns, _ = _client(monkeypatch)
    marker = ns["_RESPONSE_MARKER"]
    good = {marker: True, "status_code": 200, "headers": [], "body": ""}
    assert ns["_restore_response"](good).status_code == 200
    for bad in (
        {**good, "status_code": 99}, {**good, "status_code": True}, {**good, "status_code": "200"},
        {**good, "headers": [["X", "a\r\nSet-Cookie: pwned=1"]]}, {**good, "headers": [["Bad:Name", "v"]]},
        {**good, "headers": [["X"]]}, {**good, "headers": [["X", "é"]]}, {**good, "body": "###"},
    ):
        with pytest.raises(Exception):
            ns["_restore_response"](bad)
    assert ns["_restore_response"]({"status_code": 200}) == {"status_code": 200}
