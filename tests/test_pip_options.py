"""`!pip install` options are carried to requirements.txt or reported, never silently dropped."""
import json

import pytest

from backend.compiler import (
    VersionResolutionError, compile_notebook, dependency_reproducibility_findings, lock_requirements_with_hashes,
    pip_install_option_report, pip_option_lines, redact_index_url,
)


def report(line):
    return pip_install_option_report([f"# !pip install {line}\n"])


def test_index_url_and_extra_index_url_are_carried_in_order():
    r = report("--index-url https://x.example/simple --extra-index-url=https://y.example/simple foo")
    assert pip_option_lines(r) == ["--index-url https://x.example/simple", "--extra-index-url https://y.example/simple"]
    assert r["findings"] == []
    assert report("-i https://x.example/simple foo")["index_urls"] == ["https://x.example/simple"]


def test_multiple_package_cells_share_one_index_and_duplicates_collapse():
    r = pip_install_option_report(["# !pip install --extra-index-url https://y/s a\n", "# !pip install --extra-index-url https://y/s b\n"])
    assert r["extra_index_urls"] == ["https://y/s"]


def test_conflicting_index_urls_warn_and_last_wins():
    r = pip_install_option_report(["# !pip install --index-url https://a/s x\n", "# !pip install --index-url https://b/s y\n"])
    assert r["index_urls"] == ["https://b/s"] and any("more than one --index-url" in f[2] for f in r["findings"])


@pytest.mark.parametrize("line,needle", [
    ("-r requirements.txt", "-r requirements.txt"),
    ("--requirement=reqs.txt", "reqs.txt"),
    ("-c constraints.txt foo", "constraints.txt"),
    ("./wheel.whl", "local path"),
    ("--pre foo", "--pre"),
    ("--no-deps foo", "--no-deps"),
    ("--index-url file:///tmp/x foo", "not an http(s) URL"),
])
def test_unrepresentable_instructions_are_reported(line, needle):
    assert any(needle in f[2] for f in report(line)["findings"]), report(line)


def test_malformed_pip_command_is_reported():
    r = report("foo 'unbalanced")
    assert r["findings"] and r["findings"][0][0] == "error"


def test_ordinary_installs_have_no_findings():
    assert report("-q --upgrade pandas==2.0.0 numpy")["findings"] == []
    assert report("-e git+https://github.com/o/r.git#egg=r")["findings"] == []


def test_credentials_are_redacted_everywhere():
    assert redact_index_url("https://u:tok@x.example/simple") == "https://***@x.example/simple"
    r = report("--extra-index-url https://u:tok@x.example/simple -f https://u:tok@h.example/f foo")
    assert "tok" not in json.dumps(r["findings"])
    notes = dependency_reproducibility_findings(["# !pip install --index-url https://u:tok@x.example/simple foo\n"])
    assert "tok" not in json.dumps(notes) and any("not hash-locked" in n[2] for n in notes)


def test_requirements_txt_starts_with_the_index_and_keeps_packages(tmp_path):
    nb = tmp_path / "nb.ipynb"
    src = "# !pip install --index-url https://x.example/simple foo\ndef f(x: int) -> int:\n    return x\n"
    nb.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": src}]}))
    out = tmp_path / "out"
    compile_notebook(str(nb), str(out))
    lines = (out / "requirements.txt").read_text().splitlines()
    assert lines[0] == "--index-url https://x.example/simple" and "foo" in lines


def test_hash_lock_refuses_a_custom_index_without_leaking_credentials(tmp_path):
    path = tmp_path / "requirements.txt"
    path.write_text("--index-url https://u:tok@x.example/simple\nfoo==1.0\n")
    with pytest.raises(VersionResolutionError) as exc:
        lock_requirements_with_hashes(str(path), resolver=lambda *a, **k: [])
    assert "custom package index" in str(exc.value) and "tok" not in str(exc.value)
    assert path.read_text().startswith("--index-url")


def test_local_directories_are_collected_for_shipping_not_warned_about():
    r = report("-e ./pkg")
    assert r["local_paths"] == ["./pkg"] and not r["findings"]
    assert report("./other foo")["local_paths"] == ["./other"]
    assert report("-e git+https://h/r.git#egg=x")["local_paths"] == []
