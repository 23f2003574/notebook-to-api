"""Isolated notebook code cannot read the service's own credentials."""
import os

import pytest

from backend.runtime.isolated_execution import run_isolated, scrub_service_secrets

pytestmark = pytest.mark.skipif(not hasattr(os, "fork"), reason="isolation needs fork")


def _read(name):
    return os.environ.get(name)


@pytest.fixture
def env(monkeypatch):
    for k, v in {
        "NOTEBOOK_API_KEY": "svc-key", "NOTEBOOK_API_WEBHOOK_SECRET": "hook",
        "NOTEBOOK_API_DASHBOARD_KEY": "dash", "NOTEBOOK_API_PORT": "8000",
        "NOTEBOOK_API_MAX_TASKS": "5", "OPENAI_API_KEY": "mine", "PLAIN": "x", "TOKENIZERS_PARALLELISM": "false",
    }.items():
        monkeypatch.setenv(k, v)


@pytest.mark.parametrize("name", ["NOTEBOOK_API_KEY", "NOTEBOOK_API_WEBHOOK_SECRET", "NOTEBOOK_API_DASHBOARD_KEY"])
def test_service_credentials_are_hidden_in_child(env, name):
    assert run_isolated(_read, (name,), timeout=10) is None
    assert os.environ[name]  # the parent is unaffected


@pytest.mark.parametrize("name,value", [("NOTEBOOK_API_PORT", "8000"), ("NOTEBOOK_API_MAX_TASKS", "5"),
                                        ("TOKENIZERS_PARALLELISM", "false")])
def test_other_variables_are_kept(env, monkeypatch, name, value):
    from backend.runtime import isolated_execution as ie

    monkeypatch.setattr(ie, "_NOTEBOOK_API_PUBLIC", {"NOTEBOOK_API_PORT", "NOTEBOOK_API_MAX_TASKS"})  # documented settings
    assert run_isolated(_read, (name,), timeout=10) == value


def test_an_undocumented_server_setting_is_removed_even_when_it_is_not_credential_named(env):
    assert run_isolated(_read, ("NOTEBOOK_API_PORT",), timeout=10) is None


def test_an_unapproved_plain_variable_is_removed_in_allowlist_mode(env):
    assert run_isolated(_read, ("PLAIN",), timeout=10) is None


def test_allowlisted_variable_remains_readable(env, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_ALLOW_ENV", "NOTEBOOK_API_WEBHOOK_SECRET, OTHER")
    assert run_isolated(_read, ("NOTEBOOK_API_WEBHOOK_SECRET",), timeout=10) == "hook"
    assert run_isolated(_read, ("NOTEBOOK_API_KEY",), timeout=10) is None


def test_subprocesses_started_by_notebook_code_inherit_the_scrubbed_environment(env):
    import subprocess
    import sys

    def spawn():
        return subprocess.run([sys.executable, "-c", "import os;print(os.environ.get('NOTEBOOK_API_KEY'))"],
                              capture_output=True, text=True).stdout.strip()

    assert run_isolated(spawn, (), timeout=20) == "None"


def test_scrub_returns_removed_names_for_a_plain_mapping(monkeypatch):
    from backend.runtime import isolated_execution as ie

    monkeypatch.setattr(ie, "_NOTEBOOK_API_PUBLIC", {"NOTEBOOK_API_TASK_TTL_SECONDS"})
    env = {"NOTEBOOK_API_KEY": "a", "NOTEBOOK_API_TASK_TTL_SECONDS": "1", "NOTEBOOK_API_ISOLATE_ALLOW_ENV": "NOTEBOOK_API_KEY2",
           "NOTEBOOK_API_KEY2": "b"}
    assert scrub_service_secrets(env) == ["NOTEBOOK_API_KEY"]
    assert "NOTEBOOK_API_TASK_TTL_SECONDS" in env and "NOTEBOOK_API_KEY2" in env


@pytest.mark.parametrize("name", ["OPENAI_API_KEY", "SOME_SECRET_TOKEN", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY",
                                  "DB_PASSWORD", "STRIPE_APIKEY", "gcp_credentials", "SSH_PRIVATE_KEY"])
def test_any_credential_named_host_variable_is_hidden(env, monkeypatch, name):
    monkeypatch.setenv(name, "hostvalue")
    assert run_isolated(_read, (name,), timeout=10) is None
    assert os.environ[name] == "hostvalue"


@pytest.mark.parametrize("name", ["TOKENIZERS_PARALLELISM", "KEYBOARD_LAYOUT", "MONKEY", "PATH", "HOME", "LANG"])
def test_names_that_only_contain_a_credential_word_are_kept(name):
    from backend.runtime.isolated_execution import _is_service_secret

    assert not _is_service_secret(name)


def test_the_host_allow_list_passes_a_chosen_credential_through(env, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_ALLOW_ENV", "OPENAI_API_KEY")
    assert run_isolated(_read, ("OPENAI_API_KEY",), timeout=10) == "mine"


def test_the_dashboard_smoke_test_environment_uses_the_same_rule(monkeypatch):
    from backend.routes import upload

    for name in ("OPENAI_API_KEY", "SOME_SECRET_TOKEN", "NOTEBOOK_API_DASHBOARD_PORT"):
        monkeypatch.setenv(name, "v")
    result = upload._smoke_test_environment()
    assert "OPENAI_API_KEY" not in result and "SOME_SECRET_TOKEN" not in result
    assert "PATH" in result
