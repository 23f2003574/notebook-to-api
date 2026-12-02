"""Ratchet against placeholder modules whose every function returns a literal.

A module whose functions have no control flow, no assignment and no calls beyond building dataclasses of
literals computes nothing: it reports fixed values (a fixed model name, four `True` flags). 192 such modules
and their only consumer's delegating methods were removed; the ones listed in
tests/constant_return_modules_baseline.txt still have a caller and may only be deleted or given real logic.
A new one fails here, and so does a baseline entry that is gone or no longer constant."""
import ast
from pathlib import Path
import pytest
pytestmark = pytest.mark.invariant  # repository contract: run by the CI invariants job and scripts/preflight.py

ROOT = Path(__file__).resolve().parent.parent
BASELINE = Path(__file__).with_name("constant_return_modules_baseline.txt")
ALLOWED_IMPORTS = {"dataclasses", "typing", "__future__", "enum"}
CONTROL_FLOW = (ast.If, ast.For, ast.While, ast.Try, ast.With, ast.Assign, ast.AugAssign, ast.AnnAssign,
                ast.ListComp, ast.DictComp, ast.SetComp, ast.GeneratorExp)


def _literal(node, local):
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_literal(e, local) for e in node.elts)
    if isinstance(node, ast.Dict):
        return all(k is not None and _literal(k, local) and _literal(v, local) for k, v in zip(node.keys, node.values))
    if isinstance(node, ast.UnaryOp):
        return _literal(node.operand, local)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in local:
        return all(_literal(a, local) for a in node.args) and all(_literal(k.value, local) for k in node.keywords)
    return False


def is_constant_return_module(source: str) -> bool:
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(a.name.split(".")[0] not in ALLOWED_IMPORTS for a in node.names):
            return False
        if isinstance(node, ast.ImportFrom) and (node.level or (node.module or "").split(".")[0] not in ALLOWED_IMPORTS):
            return False
    local = {n.name for n in tree.body if isinstance(n, ast.ClassDef)}
    functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    if not functions or any(isinstance(x, CONTROL_FLOW) for f in functions for x in ast.walk(f)):
        return False
    returns = [r for f in functions for r in ast.walk(f) if isinstance(r, ast.Return)]
    return bool(returns) and all(r.value is not None and _literal(r.value, local) for r in returns)


def constant_return_modules():
    found = []
    for path in sorted((ROOT / "backend").rglob("*.py")):
        if path.name != "__init__.py" and is_constant_return_module(path.read_text(encoding="utf-8")):
            found.append(".".join(path.relative_to(ROOT).with_suffix("").parts))
    return found


def _baseline():
    return [line.strip() for line in BASELINE.read_text().splitlines() if line.strip() and not line.startswith("#")]


def test_no_new_constant_return_module():
    new = sorted(set(constant_return_modules()) - set(_baseline()))
    assert not new, f"these modules only return literals; give them real logic or do not add them: {new}"


def test_baseline_only_shrinks():
    stale = sorted(set(_baseline()) - set(constant_return_modules()))
    assert not stale, f"remove these deleted or no-longer-constant modules from constant_return_modules_baseline.txt: {stale}"


def test_the_detector_tells_placeholders_from_real_logic():
    placeholder = ("from dataclasses import dataclass\n@dataclass\nclass R:\n    ok: bool\n"
                   "class E:\n    def generate(self):\n        return R(ok=True)\n")
    assert is_constant_return_module(placeholder)
    assert not is_constant_return_module("def f(x):\n    if x:\n        return 1\n    return 2\n")
    assert not is_constant_return_module("def f(x):\n    return x + 1\n")
    assert not is_constant_return_module("import os\ndef f():\n    return 'x'\n")
    assert not is_constant_return_module("from .other import thing\ndef f():\n    return 'x'\n")
    assert not is_constant_return_module("def f():\n    y = 1\n    return 1\n")
    assert not is_constant_return_module("X = 1\n")


def test_the_removed_clusters_are_gone():
    assert not (ROOT / "backend/generator/autonomous_reliability.py").exists()
    assert not (ROOT / "backend/marketplace/marketplace_control_plane.py").exists()
    assert not (ROOT / "backend/workflow/workflow_policy_engine.py").exists()


def test_the_facade_keeps_no_attribute_for_a_removed_engine():
    text = (ROOT / "backend/generator/pipeline_schema_generator.py").read_text()
    for name in ("AutonomousReliabilityEngine", "MarketplaceControlPlane", "WorkflowPolicyEngine"):
        assert name not in text
