"""A compile is reported reproducible only when requirements.txt is a complete hash lock the image enforces."""
import json

from backend import compiler

H = "sha256:" + "a" * 64
H2 = "sha256:" + "b" * 64


def _out(tmp_path, requirements, dockerfile="RUN pip install --no-cache-dir -r requirements.txt\n"):
    (tmp_path / "requirements.txt").write_text(requirements)
    (tmp_path / "Dockerfile").write_text(dockerfile)
    return str(tmp_path)


def test_floating_requirements_are_unpinned(tmp_path):
    lock = compiler.dependency_lock_state(_out(tmp_path, "fastapi\nrequests==2.0.0\n"))
    assert (lock["state"], lock["reproducible"], lock["direct_versions_pinned"]) == ("unpinned", False, False)
    assert lock["unpinned"] == ["fastapi"]


def test_direct_version_pins_without_hashes_are_not_reproducible(tmp_path):
    lock = compiler.dependency_lock_state(_out(tmp_path, "fastapi==0.1\nrequests==2.0.0\n"))
    assert (lock["state"], lock["reproducible"], lock["direct_versions_pinned"]) == ("version_pinned", False, True)
    assert lock["unhashed"] == ["fastapi", "requests"]


def test_a_partly_hashed_file_is_not_a_lock(tmp_path):
    text = f"a==1 \\\n    --hash={H}\nb==2\n"
    assert compiler.dependency_lock_state(_out(tmp_path, text))["state"] == "version_pinned"


def test_hashes_the_image_does_not_enforce_are_not_reproducible(tmp_path):
    text = f"a==1 \\\n    --hash={H} \\\n    --hash={H2}\n"
    lock = compiler.dependency_lock_state(_out(tmp_path, text))
    assert (lock["state"], lock["reproducible"]) == ("hashes_not_enforced", False)


def test_a_complete_enforced_hash_lock_is_reproducible_for_its_target(tmp_path):
    text = f"a==1 \\\n    --hash={H} \\\n    --hash={H2}\nb==2 \\\n    --hash={H}\n"
    lock = compiler.dependency_lock_state(_out(tmp_path, text, "RUN pip install --no-cache-dir --require-hashes -r requirements.txt\n"))
    assert (lock["state"], lock["reproducible"]) == ("hash_locked", True)
    assert lock["target"]["resolved_for"] == "compiling host" and lock["target"]["python"]


def test_no_dependencies_is_trivially_reproducible(tmp_path):
    assert compiler.dependency_lock_state(_out(tmp_path, "# nothing\n"))["reproducible"] is True


def test_a_hash_lock_made_by_the_compiler_is_recognised_and_recorded(tmp_path):
    out = _out(tmp_path, "tabulate==0.9.0\n")
    (tmp_path / compiler.COMPILE_METADATA_FILENAME).write_text(json.dumps({"requirements_resolution": {"reproducible": True}}))
    compiler.lock_requirements_with_hashes(str(tmp_path / "requirements.txt"), resolver=lambda reqs: [("tabulate", "0.9.0", "a" * 64)])
    compiler.require_hashes_in_dockerfile(str(tmp_path / "Dockerfile"))
    assert compiler.refresh_dependency_lock_metadata(out) is True
    meta = json.loads((tmp_path / compiler.COMPILE_METADATA_FILENAME).read_text())
    assert meta["dependency_lock"]["state"] == "hash_locked"
    assert meta["requirements_resolution"]["reproducible"] is True


def test_a_failed_resolution_cannot_produce_a_reproducible_claim(tmp_path):
    out = _out(tmp_path, "tabulate\n")
    (tmp_path / compiler.COMPILE_METADATA_FILENAME).write_text(json.dumps({"requirements_resolution": {"status": "unresolved", "reproducible": False}}))
    assert compiler.refresh_dependency_lock_metadata(out) is True
    meta = json.loads((tmp_path / compiler.COMPILE_METADATA_FILENAME).read_text())
    assert meta["requirements_resolution"]["reproducible"] is False and meta["dependency_lock"]["state"] == "unpinned"


def test_the_dashboard_summary_carries_the_lock_state(tmp_path):
    from backend.routes.upload import _dependency_pin_summary

    summary = _dependency_pin_summary(_out(tmp_path, "tabulate==0.9.0\n"))
    assert summary["lock"]["state"] == "version_pinned" and summary["lock"]["reproducible"] is False
