"""Load a notebook module so its top-level code runs only inside the isolated child.

Importing ``runtime/notebook_module.py`` in the server process ran every top-level
statement there, with the service's credentials and its network. This loader keeps
only the declarative part of the notebook in the server -- imports of libraries,
function and class definitions, literal constants -- which the routes and the
OpenAPI schema need. Every other top-level statement (calls, loops, file and
network access, ``if __name__`` blocks, ...) is run inside the forked, confined
child, in the same namespace, immediately before a notebook function executes.
"""
from __future__ import annotations

import ast
import builtins
import functools
import inspect
import os
import sys
import types

_CONFINED_TRUSTED_MODULES = frozenset({
    "typing", "typing_extensions", "dataclasses", "enum", "functools", "collections", "abc",
    "pydantic", "fastapi", "datetime", "decimal", "uuid", "pathlib", "numbers", "annotated_types",
})
_CONFINED_PLAIN_CALLS = frozenset({"int", "float", "str", "bool", "list", "dict", "set", "tuple", "frozenset", "property",
                                   "staticmethod", "classmethod", "object"})


def _confined_trusted_names(tree):
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in _CONFINED_TRUSTED_MODULES:
                    names.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or "").split(".")[0] in _CONFINED_TRUSTED_MODULES:
            names.update(alias.asname or alias.name for alias in node.names)
    return names


def _confined_root(node):
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _confined_expr_ok(node, trusted):
    """No call except to a trusted declarative helper (Field, field, Optional[...], ...)."""
    if node is None:
        return True
    if isinstance(node, (ast.Await, ast.Yield, ast.YieldFrom, ast.NamedExpr)):
        return False
    if isinstance(node, ast.Lambda):
        return all(_confined_expr_ok(d, trusted) for d in node.args.defaults + [d for d in node.args.kw_defaults if d])
    if isinstance(node, ast.Call):
        root = _confined_root(node.func)
        callee_ok = root in trusted or (isinstance(node.func, ast.Name) and node.func.id in _CONFINED_PLAIN_CALLS)
        if not callee_ok:
            return False
    return all(_confined_expr_ok(child, trusted) for child in ast.iter_child_nodes(node))


def _confined_def_ok(node, trusted):
    args = node.args
    exprs = list(node.decorator_list) + list(args.defaults) + [d for d in args.kw_defaults if d]
    exprs += [a.annotation for a in args.posonlyargs + args.args + args.kwonlyargs if a.annotation]
    exprs += [a.annotation for a in (args.vararg, args.kwarg) if a is not None and a.annotation]
    if node.returns is not None:
        exprs.append(node.returns)
    return all(_confined_expr_ok(e, trusted) for e in exprs)


def _confined_keep(node, trusted, local_modules):
    """Whether a top-level statement is declarative and may run in the server."""
    if isinstance(node, ast.Import):
        return all(a.name.split(".")[0] not in local_modules for a in node.names)
    if isinstance(node, ast.ImportFrom):
        return node.level == 0 and (node.module or "").split(".")[0] not in local_modules
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return _confined_def_ok(node, trusted)
    if isinstance(node, ast.ClassDef):
        parts = list(node.decorator_list) + list(node.bases) + [k.value for k in node.keywords]
        return all(_confined_expr_ok(e, trusted) for e in parts) and all(_confined_class_stmt_ok(s, trusted) for s in node.body)
    if isinstance(node, (ast.Assign, ast.AnnAssign)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        simple = all(isinstance(t, ast.Name) or (isinstance(t, (ast.Tuple, ast.List)) and all(isinstance(e, ast.Name) for e in t.elts))
                     for t in targets)
        parts = [node.value] if node.value is not None else []
        if isinstance(node, ast.AnnAssign):
            parts.append(node.annotation)
        return simple and all(_confined_expr_ok(e, trusted) for e in parts)
    if isinstance(node, ast.Expr):
        return isinstance(node.value, ast.Constant)
    if isinstance(node, ast.Pass):
        return True
    if isinstance(node, ast.If):
        return (_confined_expr_ok(node.test, trusted)
                and all(_confined_keep(s, trusted, local_modules) for s in node.body + node.orelse))
    if isinstance(node, ast.Try):
        inner = node.body + node.orelse + node.finalbody + [s for h in node.handlers for s in h.body]
        return (all(_confined_expr_ok(h.type, trusted) for h in node.handlers)
                and all(_confined_keep(s, trusted, local_modules) for s in inner))
    return False


def _confined_class_stmt_ok(node, trusted):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return _confined_def_ok(node, trusted)
    if isinstance(node, ast.ClassDef):
        return _confined_keep(node, trusted, frozenset())
    return isinstance(node, (ast.Assign, ast.AnnAssign, ast.Expr, ast.Pass)) and _confined_keep(node, trusted, frozenset())


class _ConfinedState:
    def __init__(self, path, namespace, pending, flags, server_pid):
        self.path, self.namespace, self.pending, self.flags, self.server_pid = path, namespace, pending, flags, server_pid
        self.initialized = False

    def initialize(self):
        """Run the notebook's non-declarative top-level code. Only ever inside the isolated child."""
        if self.initialized:
            return
        if os.getpid() == self.server_pid:
            raise RuntimeError("notebook top-level code may only run inside the isolated child, not in the server process")
        self.initialized = True
        sys.argv = sys.argv[:1]
        for stmt in self.pending:
            code = compile(ast.Module(body=[stmt], type_ignores=[]), self.path, "exec", flags=self.flags, dont_inherit=True)
            exec(code, self.namespace)  # noqa: S102 - confined: runs only after the child's sandbox is applied


def _confined_wrap(func, state):
    if inspect.iscoroutinefunction(func):
        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            state.initialize()
            return await func(*args, **kwargs)
    else:
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            state.initialize()
            return func(*args, **kwargs)
    return wrapper


def describe_top_level(source, local_modules=frozenset()):
    """How many top-level statements load in the server (declarations) versus run only in the isolated child."""
    tree = ast.parse(source)
    trusted = _confined_trusted_names(tree)
    kept = sum(1 for stmt in tree.body if _confined_keep(stmt, trusted, local_modules))
    return {"declarations_in_server": kept, "statements_run_in_isolated_child": len(tree.body) - kept}


def load_confined_notebook(path, module_name):
    """Return a module holding the notebook's declarations; its functions initialise the rest in the child."""
    path = os.fspath(path)
    with open(path, encoding="utf-8") as handle:
        source = handle.read()
    tree = ast.parse(source, path)
    trusted = _confined_trusted_names(tree)
    here = os.path.dirname(os.path.abspath(path))
    local_modules = frozenset(
        {n[:-3] for n in os.listdir(here) if n.endswith(".py")} | {n for n in os.listdir(here) if os.path.isdir(os.path.join(here, n))}
    ) - {"notebook_module"}
    module = types.ModuleType(module_name)
    module.__file__ = path
    module.__dict__["__builtins__"] = builtins
    sys.modules[module_name] = module
    flags = 0
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__":
            import __future__
            for alias in stmt.names:
                flags |= getattr(__future__, alias.name).compiler_flag
    pending, functions = [], []
    for stmt in tree.body:
        if not _confined_keep(stmt, trusted, local_modules):
            pending.append(stmt)
            continue
        try:
            exec(compile(ast.Module(body=[stmt], type_ignores=[]), path, "exec", flags=flags, dont_inherit=True), module.__dict__)
        except ImportError:
            raise
        except Exception:  # noqa: BLE001 - depends on code that only runs in the child
            pending.append(stmt)
            continue
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.append(stmt.name)
    state = _ConfinedState(path, module.__dict__, pending, flags, os.getpid())
    for name in functions:
        original = module.__dict__.get(name)
        if callable(original):
            module.__dict__[name] = _confined_wrap(original, state)
    deferred = [s.name for s in pending if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    module.__dict__["_nb_confined_state"] = state
    module.__dict__["_nb_confined_deferred_definitions"] = deferred
    return module
