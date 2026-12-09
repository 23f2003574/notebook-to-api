import json
import os
import subprocess
import sys

import pytest


def test_the_sbom_does_not_depend_on_the_output_directory_name(tmp_path):
    notebook = tmp_path / "t.ipynb"
    notebook.write_text(json.dumps({"cells": [{"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [],
                                               "source": "from pydantic import BaseModel\ndef f(x: int) -> int:\n    return x\n"}],
                                    "metadata": {}, "nbformat": 4, "nbformat_minor": 4}))
    sboms = []
    for name in ("first_build", "second_build"):
        out = tmp_path / name
        subprocess.run([sys.executable, "-m", "backend.cli", "compile", str(notebook), "--output", str(out),
                        "--no-resolve-versions", "--deterministic"], check=True, capture_output=True,
                       env={**os.environ, "NOTEBOOK_API_HASH_LOCK": "1"})
        if not (out / "sbom.cdx.json").exists():
            pytest.skip("hash locking needs a package index to resolve against")
        sboms.append((out / "sbom.cdx.json").read_text())
    assert sboms[0] == sboms[1]
    assert "first_build" not in sboms[0]
