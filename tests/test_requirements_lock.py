"""The platform's own dependencies are installed from a lock that pins every package with its hashes."""
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
pytestmark = pytest.mark.invariant  # repository contract: run by the CI invariants job and scripts/preflight.py

ROOT = Path(__file__).resolve().parent.parent
LOCKS = ("requirements.lock", "requirements-dev.lock")
ENTRY = re.compile(r"^([A-Za-z0-9_.-]+)==([^\s;]+)")


def _entries(name):
    """{package: (version, [hashes])} of a lock file."""
    out, current = {}, None
    for line in (ROOT / name).read_text().splitlines():
        if ENTRY.match(line):
            current = ENTRY.match(line).group(1).lower().replace("_", "-")
            out[current] = (ENTRY.match(line).group(2), [])
        elif "--hash=sha256:" in line and current:
            out[current][1].append(re.search(r"sha256:([0-9a-f]{64})", line).group(1))
    return out


def _names(path):
    return {re.split(r"[=<>\[; ]", line.strip())[0].lower().replace("_", "-") for line in (ROOT / path).read_text().splitlines()
            if line.strip() and not line.startswith(("#", "-"))}


@pytest.mark.parametrize("name", LOCKS)
def test_every_entry_is_pinned_and_hashed(name):
    entries = _entries(name)
    assert entries
    assert [p for p, (_, hashes) in entries.items() if not hashes] == []
    text = (ROOT / name).read_text()
    assert not [l for l in text.splitlines() if l and not l.startswith((" ", "#", "--")) and not ENTRY.match(l)]


def test_the_lock_is_fresh_against_the_inputs_and_the_constraints():
    runtime, dev = _entries("requirements.lock"), _entries("requirements-dev.lock")
    assert _names("requirements.txt") <= set(runtime)
    assert _names("requirements-dev.txt") - {"r"} <= set(dev) | {"requirements.txt"}
    assert set(runtime) <= set(dev)  # the dev lock includes the runtime one
    for line in (ROOT / "constraints.txt").read_text().splitlines():
        match = ENTRY.match(line)
        if match:
            package = match.group(1).lower().replace("_", "-")
            for entries in (runtime, dev):
                if package in entries:
                    assert entries[package][0] == match.group(2), f"{package}: regenerate the lock (see README)"


def test_ci_and_the_dashboard_image_install_from_the_lock_with_hash_checking():
    workflow = (ROOT / ".github/workflows/tests.yml").read_text()
    assert "-c constraints.txt" not in workflow
    assert workflow.count("--require-hashes -r requirements") >= 5
    image = (ROOT / "backend/generator/dashboard_deployment.py").read_text()
    assert "pip install --no-cache-dir --require-hashes -r requirements.lock" in image


def _wheel(directory):
    import base64
    import hashlib

    name = "lockdemo-1.0-py3-none-any.whl"
    files = {"lockdemo/__init__.py": b"VALUE = 1\n",
             "lockdemo-1.0.dist-info/METADATA": b"Metadata-Version: 2.1\nName: lockdemo\nVersion: 1.0\n",
             "lockdemo-1.0.dist-info/WHEEL": b"Wheel-Version: 1.0\nGenerator: t\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
    record = "".join(f"{n},sha256={base64.urlsafe_b64encode(hashlib.sha256(d).digest()).rstrip(b'=').decode()},{len(d)}\n"
                     for n, d in files.items()) + "lockdemo-1.0.dist-info/RECORD,,\n"
    path = directory / name
    with zipfile.ZipFile(path, "w") as z:
        for n, d in files.items():
            z.writestr(n, d)
        z.writestr("lockdemo-1.0.dist-info/RECORD", record)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _install(tmp_path, requirement):
    lock = tmp_path / "t.lock"
    lock.write_text(requirement)
    return subprocess.run([sys.executable, "-m", "pip", "install", "--dry-run", "--no-index", "--find-links", str(tmp_path),
                           "--require-hashes", "-r", str(lock)], capture_output=True, text=True, timeout=120)


def test_pip_installs_the_right_hash_and_rejects_tampered_or_unlisted_packages(tmp_path):
    digest = _wheel(tmp_path)
    assert _install(tmp_path, f"lockdemo==1.0 \\\n    --hash=sha256:{digest}\n").returncode == 0
    tampered = _install(tmp_path, f"lockdemo==1.0 \\\n    --hash=sha256:{'0' * 64}\n")
    assert tampered.returncode != 0 and "HASH" in tampered.stderr.upper()
    unhashed = _install(tmp_path, "lockdemo==1.0\n")
    assert unhashed.returncode != 0 and "hash" in unhashed.stderr.lower()


def _load_tool():
    import importlib.util
    spec = importlib.util.spec_from_file_location("lock_requirements", ROOT / "scripts/lock_requirements.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _copy_inputs(tmp_path):
    import shutil
    for name in ("requirements.txt", "requirements-dev.txt", "constraints.txt", *LOCKS):
        shutil.copy(ROOT / name, tmp_path / name)
    return tmp_path


def test_the_committed_locks_pass_the_freshness_check():
    assert _load_tool().check(ROOT) == []


def test_a_stale_or_unhashed_lock_is_reported(tmp_path):
    tool, root = _load_tool(), _copy_inputs(tmp_path)
    (root / "requirements.txt").write_text((root / "requirements.txt").read_text() + "brand-new-package\n")
    assert any("brand-new-package" in p for p in tool.check(root))
    _copy_inputs(tmp_path)  # restore
    text = (root / "constraints.txt").read_text().replace("fastapi==0.162.2", "fastapi==0.0.1")
    (root / "constraints.txt").write_text(text)
    assert any("fastapi" in p and "constraints.txt" in p for p in tool.check(root))
    _copy_inputs(tmp_path)
    lock = (root / "requirements.lock").read_text()
    (root / "requirements.lock").write_text(re.sub(r"\n\s+--hash=sha256:[0-9a-f]{64}( \\)?", "", lock, count=0))
    assert any("no hashes" in p for p in tool.check(root))


def test_regeneration_uses_hashes_constraints_and_no_version_drift():
    command = _load_tool().compile_command("requirements.txt", "requirements.lock")
    assert "--generate-hashes" in command and command[command.index("-c") + 1] == "constraints.txt"
    assert command[-2:] == ["requirements.lock", "requirements.txt"] or command[-1] == "requirements.txt"


def test_check_mode_runs_from_the_command_line():
    done = subprocess.run([sys.executable, "scripts/lock_requirements.py", "--check"], cwd=ROOT, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout
