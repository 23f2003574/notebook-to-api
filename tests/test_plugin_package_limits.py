"""Plugin packages are bounded on the way in (decompression bombs) and the way out (symlinks escaping the plugin)."""
import io
import json
import os
import tarfile
import zipfile

import pytest

from backend.plugins import plugin_packaging as packaging
from backend.plugins.plugin_loader import ManifestValidationError, PluginManifest

SERVICE = packaging.PluginPackagingService


def _zip(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def test_a_small_zip_that_expands_past_the_budget_is_refused_before_it_is_read(monkeypatch):
    monkeypatch.setattr(packaging, "MAX_PACKAGE_UNCOMPRESSED_BYTES", 1024 * 1024)
    bomb = _zip({"manifest.json": "{}", "src/big.bin": b"\0" * (8 * 1024 * 1024)})
    assert len(bomb) < 50_000
    with pytest.raises(ManifestValidationError, match="expand"):
        SERVICE._extract_files(bomb, "zip")


def test_a_tar_that_expands_past_the_budget_is_refused(monkeypatch):
    monkeypatch.setattr(packaging, "MAX_PACKAGE_UNCOMPRESSED_BYTES", 1024)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo("src/big.bin")
        info.size = 4096
        archive.addfile(info, io.BytesIO(b"\0" * 4096))
    with pytest.raises(ManifestValidationError, match="expand"):
        SERVICE._extract_files(buffer.getvalue(), "tar.gz")


def test_too_many_members_are_refused(monkeypatch):
    monkeypatch.setattr(packaging, "MAX_PACKAGE_MEMBERS", 3)
    with pytest.raises(ManifestValidationError, match="more than 3 files"):
        SERVICE._extract_files(_zip({f"src/{i}.txt": "x" for i in range(4)}), "zip")


def test_a_normal_package_still_round_trips(tmp_path):
    source = tmp_path / "plug"
    source.mkdir()
    (source / "main.py").write_text("x = 1\n")
    manifest = PluginManifest.from_dict({"name": "demo", "version": "1.0.0", "entry_point": "main"})
    service = SERVICE()
    package = service.package(manifest, str(source))
    assert service.verify(package) is True
    assert service.import_package(package.data, "zip").name == "demo"


def test_a_symlink_out_of_the_plugin_directory_is_not_packed(tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("TOPSECRET")
    source = tmp_path / "plug"
    source.mkdir()
    (source / "main.py").write_text("x = 1\n")
    os.symlink(outside, source / "leak.txt")
    manifest = PluginManifest.from_dict({"name": "demo", "version": "1.0.0", "entry_point": "main"})
    package = SERVICE().package(manifest, str(source))
    assert b"TOPSECRET" not in SERVICE._extract_files(package.data, "zip").get("src/leak.txt", b"")
    assert "src/leak.txt" not in SERVICE._extract_files(package.data, "zip")
