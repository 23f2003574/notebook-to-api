"""`serve` never opens a public listener that only the public built-in API key protects."""
import json
import os
import subprocess
import sys

import pytest

from backend import serve

REAL = {"NOTEBOOK_API_KEY": "a-real-secret-key"}


@pytest.mark.parametrize("env", [{}, {"NOTEBOOK_API_KEY": ""}, {"NOTEBOOK_API_KEY": "  "}, {"NOTEBOOK_API_KEY": " , "},
                                 {"NOTEBOOK_API_KEY": "notebook-to-api-dev-key"}])
def test_no_real_key_defaults_to_loopback(env):
    assert serve.resolve_bind_host(None, env) == "127.0.0.1"


def test_a_real_key_keeps_the_all_interfaces_default():
    assert serve.resolve_bind_host(None, REAL) == "0.0.0.0"
    assert serve.resolve_bind_host(None, {"NOTEBOOK_API_KEY": "notebook-to-api-dev-key, real-one"}) == "0.0.0.0"


@pytest.mark.parametrize("host", ["0.0.0.0", "", "::", "192.168.1.10", "example.com"])
def test_explicit_public_host_without_a_real_key_is_refused(host):
    with pytest.raises(ValueError, match="NOTEBOOK_API_KEY"):
        serve.resolve_bind_host(host, {})
    with pytest.raises(ValueError):
        serve.resolve_bind_host(host, {"NOTEBOOK_API_KEY": "notebook-to-api-dev-key"})


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.5", "::1", "[::1]", "localhost"])
def test_explicit_loopback_host_needs_no_key(host):
    assert serve.resolve_bind_host(host, {}) == host


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10"])
def test_explicit_public_host_with_a_real_key_is_allowed(host):
    assert serve.resolve_bind_host(host, REAL) == host


def test_the_refusal_never_echoes_a_key():
    with pytest.raises(ValueError) as info:
        serve.resolve_bind_host("0.0.0.0", {"NOTEBOOK_API_KEY": "notebook-to-api-dev-key"})
    assert "notebook-to-api-dev-key" not in str(info.value)


def _cli(args, tmp_path, key=None):
    env = {k: v for k, v in os.environ.items() if k != "NOTEBOOK_API_KEY"}
    if key is not None:
        env["NOTEBOOK_API_KEY"] = key
    env["PYTHONPATH"] = os.getcwd()
    return subprocess.run([sys.executable, "-m", "backend.cli", *args], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)


def test_cli_serve_refuses_a_public_host_without_a_key_before_compiling(tmp_path):
    nb = tmp_path / "nb.ipynb"
    nb.write_text(json.dumps({"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}))
    done = _cli(["serve", str(nb), "--host", "0.0.0.0", "--output", str(tmp_path / "gen")], tmp_path)
    assert done.returncode != 0
    assert "NOTEBOOK_API_KEY" in done.stdout + done.stderr
    assert not (tmp_path / "gen").exists()


def test_watch_has_no_listener_to_expose(tmp_path):
    done = _cli(["watch", "x.ipynb", "--host", "0.0.0.0"], tmp_path)
    assert done.returncode != 0 and "unrecognized arguments" in done.stderr
