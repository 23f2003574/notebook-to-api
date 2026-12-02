"""Generated dependencies are hash-locked by default, from the CLI and the dashboard, with an honest fallback."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import nbformat
import pytest
from fastapi.testclient import TestClient

from backend import compiler
from backend.dashboard import app
from backend.routes.upload import GENERATED_DIR, UPLOAD_DIR

ROOT = Path(__file__).resolve().parent.parent
SHA = "a" * 64


def fake_resolver(reqs, target=None):
    locked = []
    for line in reqs:
        name, version = line.split("==")
        locked.append((compiler._normalized_distribution_name(name), version, SHA))
    locked.append(("starlette", "0.1.0", "b" * 64))  # a transitive dependency nobody listed
    return locked


RUNNER = '''
import sys
from backend import compiler
mode = sys.argv[1]
def fake(reqs, target=None):
    if mode == "fail":
        raise compiler.VersionResolutionError("offline")
    open(sys.argv[2], "w").write("called")
    return [(compiler._normalized_distribution_name(l.split("==")[0]), l.split("==")[1], "a" * 64) for l in reqs] + [("starlette", "0.1.0", "b" * 64)]
compiler.pip_hash_resolver = fake
sys.argv = ["notebook-to-api", "compile", *sys.argv[3:]]
from backend.cli import main
main()
'''


def _notebook(tmp_path):
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n"))
    path = tmp_path / "nb.ipynb"
    nbformat.write(nb, path)
    return str(path)


def _cli(tmp_path, mode, *extra, env=None):
    marker = tmp_path / "resolver_called"
    base = {k: v for k, v in os.environ.items() if k != "NOTEBOOK_API_HASH_LOCK"}
    base.update(PYTHONPATH=str(ROOT), NOTEBOOK_API_RESOLVE_VERSIONS="0", **(env or {}))
    done = subprocess.run([sys.executable, "-c", RUNNER, mode, str(marker), _notebook(tmp_path), "--output", str(tmp_path / "out"), *extra],
                          capture_output=True, text=True, env=base, cwd=ROOT, timeout=240)
    return done, tmp_path / "out", marker


def _meta(out):
    return json.loads((out / compiler.COMPILE_METADATA_FILENAME).read_text())


def test_the_default_cli_compile_is_hash_locked_including_transitive_dependencies(tmp_path):
    done, out, _ = _cli(tmp_path, "ok")
    assert done.returncode == 0, done.stderr + done.stdout
    text = (out / "requirements.txt").read_text()
    assert "starlette==0.1.0" in text and text.count("--hash=sha256:") >= 4
    assert "pip install --no-cache-dir --require-hashes -r requirements.txt" in (out / "Dockerfile").read_text()
    lock = _meta(out)["dependency_lock"]
    assert lock["state"] == "hash_locked" and lock["reproducible"] is True and lock["unhashed"] == []
    assert (out / "sbom.cdx.json").is_file()


def test_resolver_failure_keeps_the_build_honestly_version_pinned_and_unchanged(tmp_path):
    done, out, _ = _cli(tmp_path, "fail")
    assert done.returncode == 0, done.stderr
    assert "Could not hash-lock" in done.stdout and "not reproducible" in done.stdout
    assert "--hash=" not in (out / "requirements.txt").read_text() and "--require-hashes" not in (out / "Dockerfile").read_text()
    lock = _meta(out)["dependency_lock"]
    assert lock["state"] == "version_pinned" and lock["reproducible"] is False


def test_an_explicit_require_hashes_still_fails_the_compile_when_no_lock_can_be_made(tmp_path):
    done, _, _ = _cli(tmp_path, "fail", "--require-hashes")
    assert done.returncode == 1 and "--require-hashes" in done.stdout


def test_the_compatibility_switches_skip_the_resolution_entirely(tmp_path):
    done, out, marker = _cli(tmp_path, "ok", "--no-require-hashes")
    assert done.returncode == 0 and not marker.exists() and "--hash=" not in (out / "requirements.txt").read_text()
    second = tmp_path / "second"
    second.mkdir()
    done, out, marker = _cli(second, "ok", env={"NOTEBOOK_API_HASH_LOCK": "0"})
    assert done.returncode == 0 and not marker.exists()


def test_a_failure_while_locking_leaves_no_half_locked_application(tmp_path, monkeypatch):
    from backend.generator.sbom_generator import SBOMError

    out = tmp_path / "o"
    nb = _notebook(tmp_path)
    compiler.compile_notebook(nb, str(out))
    before = {n: (out / n).read_bytes() for n in ("requirements.txt", "Dockerfile")}
    monkeypatch.setattr(compiler, "pip_hash_resolver", fake_resolver)
    monkeypatch.setattr("backend.generator.sbom_generator.write_sbom", lambda *a, **k: (_ for _ in ()).throw(SBOMError("boom")))
    with pytest.raises(compiler.VersionResolutionError):
        compiler.apply_hash_lock(str(out))
    assert {n: (out / n).read_bytes() for n in before} == before
    assert _meta(out)["dependency_lock"]["state"] != "hash_locked"


def test_a_partial_lock_is_never_reported_as_reproducible(tmp_path, monkeypatch):
    out = tmp_path / "o"
    compiler.compile_notebook(_notebook(tmp_path), str(out))
    monkeypatch.setattr(compiler, "pip_hash_resolver", lambda reqs, target=None: [("fastapi", "1.0", SHA)])  # misses the rest
    with pytest.raises(compiler.VersionResolutionError):
        compiler.apply_hash_lock(str(out))
    assert compiler.dependency_lock_state(str(out))["reproducible"] is False


# --- dashboard -----------------------------------------------------------------------------------------------
client = TestClient(app)
NAME = "hash_lock_default_probe.ipynb"


@pytest.fixture
def dashboard_notebook(monkeypatch):
    monkeypatch.delenv("NOTEBOOK_API_HASH_LOCK", raising=False)
    monkeypatch.setenv("NOTEBOOK_API_RESOLVE_VERSIONS", "0")
    nb = nbformat.v4.new_notebook()
    nb.cells.append(nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n"))
    path = os.path.join(UPLOAD_DIR, NAME)
    nbformat.write(nb, path)
    yield
    os.path.exists(path) and os.remove(path)


def _compile(**extra):
    return client.post("/api/compile", json={"notebook_path": NAME, **extra})


def test_the_dashboard_compile_is_hash_locked_by_default(dashboard_notebook, monkeypatch):
    monkeypatch.setattr(compiler, "pip_hash_resolver", fake_resolver)
    r = _compile()
    assert r.status_code == 200, r.text
    pins = r.json()["dependency_pins"]
    assert pins["hash_lock"] == {"status": "locked"} and pins["lock"]["state"] == "hash_locked"
    assert "starlette==0.1.0" in Path(GENERATED_DIR, "requirements.txt").read_text()
    assert _meta(Path(GENERATED_DIR))["dependency_lock"]["reproducible"] is True


def test_the_dashboard_reports_the_weaker_state_when_resolution_fails(dashboard_notebook, monkeypatch):
    def broken(reqs, target=None):
        raise compiler.VersionResolutionError("offline")

    monkeypatch.setattr(compiler, "pip_hash_resolver", broken)
    pins = _compile().json()["dependency_pins"]
    assert pins["hash_lock"]["status"] == "unavailable" and "offline" in pins["hash_lock"]["reason"]
    assert pins["lock"]["state"] == "version_pinned" and pins["lock"]["reproducible"] is False


def test_the_dashboard_options_are_honoured(dashboard_notebook, monkeypatch):
    called = []
    monkeypatch.setattr(compiler, "pip_hash_resolver", lambda reqs, target=None: called.append(1) or fake_resolver(reqs))
    assert _compile(hash_lock=False).json()["dependency_pins"]["hash_lock"] == {"status": "disabled"} and not called
    monkeypatch.setattr(compiler, "pip_hash_resolver", lambda reqs, target=None: (_ for _ in ()).throw(compiler.VersionResolutionError("x")))
    assert _compile(hash_lock=True).status_code == 422
    assert _compile(hash_lock="yes").status_code == 400


def test_the_environment_switch_disables_the_dashboard_default(dashboard_notebook, monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_HASH_LOCK", "off")
    assert _compile().json()["dependency_pins"]["hash_lock"] == {"status": "disabled"}


def test_the_default_is_on_and_the_flag_wins():
    assert compiler.hash_lock_enabled(None, {}) is True
    assert compiler.hash_lock_enabled(None, {"NOTEBOOK_API_HASH_LOCK": "0"}) is False
    assert compiler.hash_lock_enabled(True, {"NOTEBOOK_API_HASH_LOCK": "0"}) is True
    assert re.search(r"--require-hashes", (ROOT / "backend" / "cli.py").read_text())
