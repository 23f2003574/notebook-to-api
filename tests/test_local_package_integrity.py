"""Shipped local packages are hashed into the build identity and re-checked, so a swapped copy is detected."""
import json
import subprocess
import sys

from backend.project_validation import validate_project
from tests.test_local_package_shipping import _compile, _project


def _status(app, name):
    for check in validate_project(str(app), import_app=False):
        if check["check"] == name:
            return check["status"], check["message"]
    return None, ""


def test_identity_records_hashes_and_a_modified_copy_fails_validation(tmp_path):
    assert _compile(tmp_path, _project(tmp_path, "!pip install ./localpkg\n")).returncode == 0
    app = tmp_path / "app"
    identity = json.loads((app / "provenance.json").read_text())["artifact_identity"]
    assert set(identity["local_packages_sha256"]) == {"localpkg"}
    assert _status(app, "local-packages")[0] == "pass"
    (app / "local_packages" / "localpkg" / "localpkg" / "__init__.py").write_text("VALUE = 666\n")
    status, text = _status(app, "local-packages")
    assert status == "fail" and "localpkg" in text


def test_shipped_copy_installs_from_the_recorded_files(tmp_path):
    assert _compile(tmp_path, _project(tmp_path, "!pip install ./localpkg\n")).returncode == 0
    target = tmp_path / "site"
    done = subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "--target", str(target),
                           str(tmp_path / "app" / "local_packages" / "localpkg")], capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stdout + done.stderr
    assert (target / "localpkg" / "__init__.py").read_text() == "VALUE = 41\n"


def test_an_index_pin_for_a_shipped_package_name_is_flagged(tmp_path):
    assert _compile(tmp_path, _project(tmp_path, "!pip install ./localpkg\n")).returncode == 0
    app = tmp_path / "app"
    (app / "requirements.txt").write_text((app / "requirements.txt").read_text() + "localpkg==9.9\n")
    status, text = _status(app, "local-package-names")
    assert status == "fail" and "index" in text
