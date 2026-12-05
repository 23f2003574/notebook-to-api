"""The default file-size and open-file caps must reach the kernel with no variable exported."""
import json
import os
import subprocess
import sys
import textwrap

import pytest

from backend.compiler import compile_notebook_to_api
from backend.generator import security_profile

pytestmark = pytest.mark.skipif(not hasattr(os, "killpg"), reason="POSIX only")

_SOURCE = textwrap.dedent("""
    import resource
    def limits():
        return {"fsize": resource.getrlimit(resource.RLIMIT_FSIZE)[0], "nofile": resource.getrlimit(resource.RLIMIT_NOFILE)[0]}
""")


def _notebook(tmp_path):
    path = tmp_path / "n.ipynb"
    path.write_text(json.dumps({"cells": [{"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [],
                                           "source": _SOURCE}], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}))
    return path


_DRIVER = """
import importlib, sys
sys.path.insert(0, sys.argv[1])
from fastapi.testclient import TestClient
app = importlib.import_module(sys.argv[2] + ".app").app
r = TestClient(app).post("/limits", json={}, headers={"X-API-Key": "k"})
print("RESULT", r.status_code, r.text)
"""


def _call(tmp_path, **extra):
    nb = _notebook(tmp_path)
    out = tmp_path / "gen_pkg"
    out.mkdir()
    compile_notebook_to_api(str(nb), str(out / "app.py"))
    env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEBOOK_API_")}
    env["NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS"] = "0"
    env.update({"NOTEBOOK_API_KEY": "k"}, **extra)
    run = subprocess.run([sys.executable, "-c", _DRIVER, str(tmp_path), "gen_pkg"], capture_output=True, text=True, env=env, timeout=120)
    line = next((ln for ln in run.stdout.splitlines() if ln.startswith("RESULT")), None)
    assert line, run.stderr[-1500:]
    return json.loads(line.split(" ", 2)[2])["result"]


def test_defaults_reach_the_kernel_when_nothing_is_exported(tmp_path):
    result = _call(tmp_path)
    assert result["fsize"] == 512 * 1024 * 1024
    assert result["nofile"] == 256


def test_explicit_values_override_the_defaults(tmp_path):
    result = _call(tmp_path, NOTEBOOK_API_ISOLATE_MAX_FILE_MB="8", NOTEBOOK_API_ISOLATE_MAX_OPEN_FILES="64")
    assert (result["fsize"], result["nofile"]) == (8 * 1024 * 1024, 64)


def test_zero_keeps_the_documented_opt_out(tmp_path):
    result = _call(tmp_path, NOTEBOOK_API_ISOLATE_MAX_FILE_MB="0", NOTEBOOK_API_ISOLATE_MAX_OPEN_FILES="0")
    assert result["fsize"] in (-1, 2**63 - 1) or result["fsize"] > 512 * 1024 * 1024
    assert result["nofile"] > 256


def test_the_image_bakes_in_the_same_defaults():
    env = security_profile.defaults()
    assert env["NOTEBOOK_API_ISOLATE_MAX_FILE_MB"] == "512"
    assert env["NOTEBOOK_API_ISOLATE_MAX_OPEN_FILES"] == "256"
