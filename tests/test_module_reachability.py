"""The reachability analysis (scripts/module_reachability.py) on synthetic trees and on this repository."""
import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from scripts import module_reachability as mr

pytestmark = pytest.mark.invariant  # repository contract: run by the CI invariants job and scripts/preflight.py

ROOT = Path(__file__).resolve().parent.parent
ENTRY = ("backend.cli",)


def _tree(tmp_path, files):
    for name, source in files.items():
        path = tmp_path / "backend" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source))
    (tmp_path / "backend" / "__init__.py").touch()
    return tmp_path


def test_a_deliberately_unreferenced_module_is_reported(tmp_path):
    root = _tree(tmp_path, {"cli.py": "from backend import used\n", "used.py": "", "dead.py": "VALUE = 1\n"})
    assert mr.unwired(root, ENTRY) == ["backend.dead"]
    assert mr.analyze(root, ENTRY)["backend.used"] == "static"


def test_dynamic_and_registered_modules_are_accepted_but_labelled_dynamic(tmp_path):
    root = _tree(tmp_path, {
        "cli.py": """
            import importlib
            plugin = importlib.import_module("backend.loaded")
            __import__("backend.legacy", fromlist=["x"])
            REGISTRY = {"entry_point": "backend.registered"}
            from backend import pkg
        """,
        "loaded.py": "", "legacy.py": "", "registered.py": "",
        "pkg/__init__.py": "import importlib\nimportlib.import_module('.sibling', __package__)\n",
        "pkg/sibling.py": "", "dead.py": "",
    })
    kinds = mr.analyze(root, ENTRY)
    assert {k: kinds[k] for k in ("backend.loaded", "backend.legacy", "backend.registered", "backend.pkg.sibling")} == {
        "backend.loaded": "dynamic", "backend.legacy": "dynamic", "backend.registered": "dynamic", "backend.pkg.sibling": "dynamic"}
    assert mr.unwired(root, ENTRY) == ["backend.dead"]


def test_names_built_at_run_time_are_not_trusted(tmp_path):
    root = _tree(tmp_path, {"cli.py": "import importlib\nname = 'x'\nimportlib.import_module(f'backend.{name}')\nimportlib.import_module('backend.' + name)\n", "x.py": ""})
    assert mr.unwired(root, ENTRY) == ["backend.x"]


def test_a_module_reached_only_through_an_unwired_one_is_still_unwired(tmp_path):
    root = _tree(tmp_path, {"cli.py": "", "island.py": "from backend import leaf\n", "leaf.py": ""})
    assert mr.unwired(root, ENTRY) == ["backend.island", "backend.leaf"]


def test_exported_generator_modules_and_what_they_import_are_wired(tmp_path):
    root = _tree(tmp_path, {
        "cli.py": "", "generator/__init__.py": '_EXPORTS = {"Thing": "thing_module"}\n',
        "generator/thing_module.py": "from backend import engine\n", "engine.py": "",
    })
    kinds = mr.analyze(root, ENTRY)
    assert kinds["backend.generator.thing_module"] == "exported" and kinds["backend.engine"] == "static"


def test_the_report_is_reproducible_and_free_of_machine_paths(tmp_path):
    first, second = mr.report(ROOT), mr.report(ROOT)
    assert first == second and str(ROOT) not in first
    data = json.loads(first)
    assert sum(data["counts"].values()) == len(data["modules"]) and data["counts"].get("unwired", 0) == 0
    assert list(data["modules"]) == sorted(data["modules"])


def test_the_command_line_exits_non_zero_only_when_something_is_unwired(tmp_path):
    clean = subprocess.run([sys.executable, str(ROOT / "scripts" / "module_reachability.py"), "--unwired", "--root", str(ROOT)],
                           capture_output=True, text=True, cwd=ROOT)
    assert clean.returncode == 0 and clean.stdout.strip() == ""


def test_this_repository_has_no_unwired_module_and_the_dynamic_edges_are_real():
    kinds = mr.analyze(ROOT)
    assert [m for m, k in kinds.items() if k == "unwired"] == []
    # every module labelled dynamic is genuinely named by a literal dynamic import or registry string somewhere
    mods = mr.discover_modules(ROOT)
    known = set(mods)
    named = set().union(*(mr.dynamic_imports(p, m, known) for m, p in mods.items()))
    for module, kind in kinds.items():
        if kind == "dynamic":
            assert module in named or any(module.startswith(n + ".") for n in named) or module.rpartition(".")[0] in named
