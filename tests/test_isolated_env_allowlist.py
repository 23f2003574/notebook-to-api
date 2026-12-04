"""An isolated child keeps only approved host variables: runtime settings, names the notebook declares, and the
deployment's explicit allow-list. Credentials and unrelated host metadata never arrive."""
import os

import pytest

from backend.runtime import isolated_execution as ie
from backend.runtime.isolated_execution import run_isolated, scrub_service_secrets

HOST = {
    "PATH": "/usr/bin", "HOME": "/home/x", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TMPDIR": "/tmp", "TZ": "UTC",
    "PYTHONHASHSEED": "0", "OMP_NUM_THREADS": "2", "NOTEBOOK_API_ISOLATE_MAX_FILE_MB": "64",
    "CLAUDE_CODE_ACCOUNT_UUID": "uuid", "GITHUB_PAT": "ghp_x", "AWS_SECRET_ACCESS_KEY": "aws", "AWS_ACCESS_KEY_ID": "AKIA",
    "DATABASE_URL": "postgres://u:p@h/db", "CI_JOB_JWT": "jwt", "ANTHROPIC_API_KEY": "sk", "MODEL_NAME": "m1",
    "SOME_HOST_METADATA": "node-17", "NOTEBOOK_API_KEY": "k", "BUN_TLS_EXTRA_DISTRUSTED_KEYS": "x",
}


def _scrubbed(extra=None, declared=(), monkeypatch=None):
    env = {**HOST, **(extra or {})}
    if monkeypatch:
        monkeypatch.setattr(ie, "_DECLARED_ENV", set(declared))
    scrub_service_secrets(env)
    return env


def test_unrelated_host_variables_and_credentials_do_not_reach_notebook_code():
    env = _scrubbed()
    for name in ("CLAUDE_CODE_ACCOUNT_UUID", "GITHUB_PAT", "AWS_SECRET_ACCESS_KEY", "AWS_ACCESS_KEY_ID", "DATABASE_URL", "CI_JOB_JWT",
                 "ANTHROPIC_API_KEY", "MODEL_NAME", "SOME_HOST_METADATA", "NOTEBOOK_API_KEY", "BUN_TLS_EXTRA_DISTRUSTED_KEYS"):
        assert name not in env, name


def test_runtime_locale_temp_and_app_settings_survive():
    env = _scrubbed()
    assert {k: env[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TZ", "PYTHONHASHSEED", "OMP_NUM_THREADS",
                                "NOTEBOOK_API_ISOLATE_MAX_FILE_MB")} == {
        k: HOST[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TZ", "PYTHONHASHSEED", "OMP_NUM_THREADS", "NOTEBOOK_API_ISOLATE_MAX_FILE_MB")}


def test_variables_the_notebook_declares_remain_but_a_declared_credential_does_not(monkeypatch):
    env = _scrubbed(declared=("MODEL_NAME", "AWS_SECRET_ACCESS_KEY"), monkeypatch=monkeypatch)
    assert env["MODEL_NAME"] == "m1" and "AWS_SECRET_ACCESS_KEY" not in env and "SOME_HOST_METADATA" not in env


def test_an_explicit_allow_list_passes_named_variables_including_credentials():
    env = _scrubbed({"NOTEBOOK_API_ISOLATE_ALLOW_ENV": "AWS_SECRET_ACCESS_KEY, SOME_HOST_METADATA"})
    assert env["AWS_SECRET_ACCESS_KEY"] == "aws" and env["SOME_HOST_METADATA"] == "node-17" and "GITHUB_PAT" not in env


def test_a_declared_name_cannot_override_the_apps_own_settings(monkeypatch):
    env = _scrubbed({"NOTEBOOK_API_ISOLATE_MAX_CHILD_PROCESSES": "9"}, declared=("NOTEBOOK_API_ISOLATE_MAX_CHILD_PROCESSES",), monkeypatch=monkeypatch)
    assert env["NOTEBOOK_API_ISOLATE_MAX_CHILD_PROCESSES"] == "9"  # the app's own value, untouched, not notebook-supplied


def test_denylist_mode_is_the_explicit_opt_out():
    env = _scrubbed({"NOTEBOOK_API_ISOLATE_ENV_MODE": "denylist"})
    assert env["SOME_HOST_METADATA"] == "node-17" and env["MODEL_NAME"] == "m1" and "AWS_SECRET_ACCESS_KEY" not in env


def _report():
    raw = b""
    try:
        with open("/proc/self/environ", "rb") as fh:
            raw = fh.read()
    except OSError:
        pass
    return {"env": dict(os.environ), "proc_has_host": b"hostmeta-9731" in raw or b"leaked-token-4417" in raw}


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="needs POSIX process groups")
def test_a_real_child_sees_only_approved_variables_and_proc_environ_is_clean(monkeypatch):
    monkeypatch.setenv("SOME_HOST_METADATA", "hostmeta-9731")
    monkeypatch.setenv("DEPLOY_PAT", "leaked-token-4417")
    monkeypatch.setenv("MODEL_NAME", "declared-one")
    monkeypatch.setenv("LANG", "C.UTF-8")
    monkeypatch.setattr(ie, "_DECLARED_ENV", {"MODEL_NAME"})
    result = run_isolated(_report, timeout=30)
    assert "SOME_HOST_METADATA" not in result["env"] and "DEPLOY_PAT" not in result["env"]
    assert result["env"]["MODEL_NAME"] == "declared-one" and result["env"]["LANG"] == "C.UTF-8"
    assert result["env"].get("PATH") and result["proc_has_host"] is False
    assert os.environ["SOME_HOST_METADATA"] == "hostmeta-9731"  # the service itself is unaffected
