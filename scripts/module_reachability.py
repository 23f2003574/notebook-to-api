"""Which backend modules are reachable, and how.

A module is wired when an entry point (or a public lazy export of `backend.generator`) reaches it through
  * a static import, including imports inside functions and relative imports,
  * a dynamic import whose module name is a literal: importlib.import_module("backend.x"),
    import_module(".x", __package__) or __import__("backend.x"), or
  * a string that is exactly the dotted name of an existing module, which is how registries name what they load
    (a plugin manifest's "entry_point": "backend.plugins.x").
Names built at run time (f-strings, concatenation) cannot be resolved statically and are not counted, so a module
reached only that way is reported as unwired instead of being trusted blindly.

    python scripts/module_reachability.py            # the report, deterministic JSON
    python scripts/module_reachability.py --unwired  # only the unwired module names, one per line (exit 1 if any)
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENTRY_POINTS = (
    "backend.cli", "backend.dashboard", "backend.app", "backend.serve", "backend.compiler",
    "backend.inspector", "backend.dashboard_healthcheck",
)
PACKAGE = "backend"


def discover_modules(root: Path = DEFAULT_ROOT, package: str = PACKAGE) -> dict[str, Path]:
    mods = {}
    for path in sorted((root / package).rglob("*.py")):
        name = ".".join(path.relative_to(root).with_suffix("").parts)
        mods[name[: -len(".__init__")] if name.endswith(".__init__") else name] = path
    return mods


def _package_of(path: Path, module: str) -> str:
    return module if path.name == "__init__.py" else module.rpartition(".")[0]


def static_imports(path: Path, module: str) -> set[str]:
    package = _package_of(path, module)
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = package.split(".")
                parts = parts[: len(parts) - (node.level - 1)]
                base = ".".join(parts + ([base] if base else []))
            found.add(base)
            found.update(f"{base}.{alias.name}" for alias in node.names)
    return found


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


def dynamic_imports(path: Path, module: str, known: set[str]) -> set[str]:
    """Modules named by a literal import_module/__import__ call, or by a string equal to an existing module name."""
    package = _package_of(path, module)
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call) and _call_name(node) in ("import_module", "__import__") and node.args:
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                name = first.value
                if name.startswith("."):  # relative: import_module(".x", __package__ / __name__)
                    anchor = node.args[1] if len(node.args) > 1 else None
                    if isinstance(anchor, ast.Name) and anchor.id in ("__package__", "__name__"):
                        base = package if anchor.id == "__package__" else module
                        dots = len(name) - len(name.lstrip("."))
                        parts = base.split(".")
                        parts = parts[: len(parts) - (dots - 1)]
                        name = ".".join(parts + [name.lstrip(".")])
                    else:
                        continue
                found.add(name)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in known:
            found.add(node.value)
    return found


def exported_generator_roots(root: Path, mods: dict[str, Path]) -> list[str]:
    init = root / PACKAGE / "generator" / "__init__.py"
    if not init.is_file():
        return []
    exported = set(re.findall(r'": "([a-z_0-9]+)"', init.read_text(encoding="utf-8")))
    return [f"{PACKAGE}.generator.{n}" for n in sorted(exported) if f"{PACKAGE}.generator.{n}" in mods]


def analyze(root: Path = DEFAULT_ROOT, entry_points=DEFAULT_ENTRY_POINTS) -> dict[str, str]:
    """{module: "entry" | "exported" | "static" | "dynamic" | "unwired"}.

    "static" and "dynamic" say how the module is first reached: a module reachable through static imports alone
    is "static"; one that needs a dynamic or string reference somewhere on its way is "dynamic"."""
    mods = discover_modules(root)
    known = set(mods)
    static_graph = {m: {i for i in static_imports(p, m) if i in known} for m, p in mods.items()}
    dynamic_graph = {m: {i for i in dynamic_imports(p, m, known) if i in known} for m, p in mods.items()}

    def closure(roots, graphs):
        seen, stack = set(), [r for r in roots if r in known]
        while stack:
            name = stack.pop()
            if name in seen:
                continue
            seen.add(name)
            for graph in graphs:
                stack.extend(graph[name])
            parts = name.split(".")
            stack.extend(".".join(parts[:i]) for i in range(1, len(parts)) if ".".join(parts[:i]) in known)
        return seen

    exported = exported_generator_roots(root, mods)
    roots = list(entry_points) + exported
    static_reach = closure(roots, [static_graph])
    all_reach = closure(roots, [static_graph, dynamic_graph])
    result = {}
    for name, path in mods.items():
        if name in entry_points:
            result[name] = "entry"
        elif name in exported:
            result[name] = "exported"
        elif name in static_reach:
            result[name] = "static"
        elif name in all_reach:
            result[name] = "dynamic"
        elif path.name == "__init__.py" or (name.startswith(f"{PACKAGE}.generator.") and name.rpartition(".")[2] in {e.rpartition(".")[2] for e in exported}):
            result[name] = "static"
        else:
            result[name] = "unwired"
    return result


def unwired(root: Path = DEFAULT_ROOT, entry_points=DEFAULT_ENTRY_POINTS) -> list[str]:
    return sorted(m for m, kind in analyze(root, entry_points).items() if kind == "unwired")


def report(root: Path = DEFAULT_ROOT, entry_points=DEFAULT_ENTRY_POINTS) -> str:
    """Deterministic: sorted keys, no timestamps, no absolute paths."""
    classes = analyze(root, entry_points)
    counts: dict[str, int] = {}
    for kind in classes.values():
        counts[kind] = counts.get(kind, 0) + 1
    return json.dumps({"modules": dict(sorted(classes.items())), "counts": dict(sorted(counts.items()))}, indent=1, sort_keys=True) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--unwired", action="store_true", help="print only unwired modules; exit 1 if there are any")
    args = parser.parse_args(argv)
    if args.unwired:
        names = unwired(args.root)
        print("\n".join(names))
        return 1 if names else 0
    sys.stdout.write(report(args.root))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
