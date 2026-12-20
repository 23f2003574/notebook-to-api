"""`preflight` checks the values of the app's NOTEBOOK_API_* settings, not only the files."""
import json
import subprocess
import sys
from pathlib import Path

from backend.deployment_preflight import parse_env_file, preflight_environment

ROOT = Path(__file__).resolve().parent.parent


def _codes(values):
    return [(f["severity"], f["code"], f["message"]) for f in preflight_environment(values)]


def test_valid_values_produce_no_findings():
    assert _codes({"NOTEBOOK_API_MAX_REQUEST_BYTES": "1048576", "NOTEBOOK_API_NON_FINITE": "strict",
                   "NOTEBOOK_API_DECIMAL_AS_STRING": "yes", "NOTEBOOK_API_KEY": "x" * 32, "OTHER": "ignored"}) == []


def test_invalid_numbers_flags_and_enums_are_errors_naming_the_setting():
    found = _codes({"NOTEBOOK_API_MAX_REQUEST_BYTES": "ten", "NOTEBOOK_API_TASK_TTL_SECONDS": "-5",
                    "NOTEBOOK_API_DECIMAL_AS_STRING": "maybe", "NOTEBOOK_API_NON_FINITE": "drop"})
    assert [f[0] for f in found] == ["error"] * 4
    text = " ".join(f[2] for f in found)
    for name in ("MAX_REQUEST_BYTES", "TASK_TTL_SECONDS", "DECIMAL_AS_STRING", "NON_FINITE"):
        assert name in text


def test_a_mistyped_name_is_a_warning_with_a_suggestion_and_secrets_are_never_echoed():
    found = _codes({"NOTEBOOK_API_NON_FINITE_": "null", "NOTEBOOK_API_MAX_REQUEST_BYTE": "5"})
    assert all(f[0] == "warning" and f[1] == "unknown-setting" for f in found)
    assert "did you mean NOTEBOOK_API_MAX_REQUEST_BYTES" in found[1][2] or "did you mean" in found[0][2]
    secret = preflight_environment({"NOTEBOOK_API_KEY_ROTATION": "s3cret-value"})
    assert "s3cret-value" not in json.dumps(secret)


def test_dotenv_parsing(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# c\nexport NOTEBOOK_API_NON_FINITE='string'\nNOTEBOOK_API_TASK_TTL_SECONDS=60\n\nbroken line\n")
    assert parse_env_file(str(env)) == {"NOTEBOOK_API_NON_FINITE": "string", "NOTEBOOK_API_TASK_TTL_SECONDS": "60"}


def test_the_preflight_command_fails_on_an_invalid_env_file(tmp_path):
    nb = tmp_path / "nb.ipynb"
    nb.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": "def f(x: int) -> int:\n    return x\n"}]}))
    env = {"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin"}
    run = lambda *a: subprocess.run([sys.executable, "-m", "backend.cli", *a], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=180)
    assert run("compile", str(nb), "--output", "app", "--no-resolve-versions").returncode == 0
    (tmp_path / "bad.env").write_text("NOTEBOOK_API_MAX_REQUEST_BYTES=lots\nNOTEBOOK_API_KEY=topsecretvalue\n")
    result = run("preflight", "--app-dir", "app", "--env-file", "bad.env")
    assert result.returncode == 1 and "NOTEBOOK_API_MAX_REQUEST_BYTES" in result.stdout and "topsecretvalue" not in result.stdout
