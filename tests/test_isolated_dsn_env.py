"""Connection strings, DSNs and the server's own NOTEBOOK_API_* settings never reach notebook code by accident."""
import os

import pytest

from backend.runtime import isolated_execution as ie

SECRET_NAMES = [
    "NOTEBOOK_API_ADMIN_DSN", "NOTEBOOK_API_DB_URL", "NOTEBOOK_API_BROKER_URI", "NOTEBOOK_API_PG_CONN", "NOTEBOOK_API_AUTH_HEADER",
    "NOTEBOOK_API_SESSION_STORE", "NOTEBOOK_API_COOKIE_JAR", "NOTEBOOK_API_PRIVATE_PEM", "NOTEBOOK_API_NEW_THING",
    "SENTRY_DSN", "DB_CONNECTION_STRING", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "OPENAI_API_KEY", "DB_PASSWORD", "SESSION_KEY",
]
PUBLIC = ["NOTEBOOK_API_ALLOWED_ORIGINS", "NOTEBOOK_API_MAX_REQUEST_BYTES", "NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB", "PATH", "LANG", "OMP_NUM_THREADS"]


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(ie, "_NOTEBOOK_API_PUBLIC", {"NOTEBOOK_API_ALLOWED_ORIGINS", "NOTEBOOK_API_MAX_REQUEST_BYTES"})
    monkeypatch.setattr(ie, "_DECLARED_ENV", {"MODEL_URL", "NOTEBOOK_API_DECLARED"})
    return {name: "v" for name in SECRET_NAMES + PUBLIC + ["MODEL_URL", "NOTEBOOK_API_DECLARED"]}


@pytest.mark.parametrize("mode", ["allowlist", "denylist"])
def test_credential_like_names_are_hidden_in_both_modes(env, mode):
    env["NOTEBOOK_API_ISOLATE_ENV_MODE"] = mode
    for name in SECRET_NAMES:
        assert ie._is_hidden_env(name, env), name


@pytest.mark.parametrize("mode", ["allowlist", "denylist"])
def test_documented_non_secret_settings_and_runtime_names_stay(env, mode):
    env["NOTEBOOK_API_ISOLATE_ENV_MODE"] = mode
    for name in PUBLIC:
        assert not ie._is_hidden_env(name, env), name


def test_a_variable_the_notebook_declares_by_name_stays_but_never_a_server_setting(env):
    assert not ie._is_hidden_env("MODEL_URL", env)
    assert ie._is_hidden_env("NOTEBOOK_API_DECLARED", env)  # a declaration cannot expose the server's namespace


def test_an_operator_can_pass_a_named_variable_through(env):
    env["NOTEBOOK_API_ISOLATE_ALLOW_ENV"] = "SENTRY_DSN,NOTEBOOK_API_ADMIN_DSN"
    assert not ie._is_hidden_env("SENTRY_DSN", env) and not ie._is_hidden_env("NOTEBOOK_API_ADMIN_DSN", env)
    assert ie._is_hidden_env("DB_PASSWORD", env)


def test_denylist_mode_withholds_a_connection_string_with_a_password_whatever_it_is_called(env):
    env.update({"NOTEBOOK_API_ISOLATE_ENV_MODE": "denylist", "WAREHOUSE": "postgres://user:hunter2@db:5432/x", "PLAIN_URL": "https://example.org/x"})
    assert ie._is_hidden_env("WAREHOUSE", env) and not ie._is_hidden_env("PLAIN_URL", env)
    assert not ie._is_hidden_env("MODEL_URL", {**env, "MODEL_URL": "https://u:p@h/x"})  # declared by the notebook: its own


def _child_view():
    return {k: v for k, v in os.environ.items() if k.startswith("NOTEBOOK_API_ADMIN") or k in ("SENTRY_DSN", "PATH")}


def test_the_original_leak_is_closed_in_a_real_child_and_in_proc_environ(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ADMIN_DSN", "postgres://admin:pw@db/x")
    monkeypatch.setenv("SENTRY_DSN", "https://key@sentry.example/1")
    seen = ie.run_isolated(_child_view, timeout=30)
    assert "NOTEBOOK_API_ADMIN_DSN" not in seen and "SENTRY_DSN" not in seen and "PATH" in seen

    def proc_environ():
        try:
            with open("/proc/self/environ", "rb") as fh:
                return fh.read().decode("latin-1")
        except PermissionError:  # the confinement may deny it outright (Landlock): nothing leaks either way
            return ""

    raw = ie.run_isolated(proc_environ, timeout=30)
    assert "postgres://admin:pw@db/x" not in raw and "sentry.example" not in raw
