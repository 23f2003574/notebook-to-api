"""Load a notebook module so its top-level code runs only inside the isolated child.

Importing ``runtime/notebook_module.py`` in the server process ran every top-level
statement there, with the service's credentials and its network. This loader keeps
only the declarative part of the notebook in the server -- imports of libraries,
function and class definitions, literal constants -- which the routes and the
OpenAPI schema need. Every other top-level statement (calls, loops, file and
network access, ``if __name__`` blocks, ...) is run inside the forked, confined
child, in the same namespace, immediately before a notebook function executes.

The split must not change what the notebook computes. A declaration that reads a value the
deferred code may have changed is deferred with it, and a name bound again after deferred
code ran is replayed in the notebook's own order (see ``_confined_reads`` and ``timeline``).
"""
from __future__ import annotations

import ast
import builtins
import functools
import importlib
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


def _confined_star_names(module):
    """What `from module import *` binds, for a trusted (standard or declarative) module."""
    try:
        loaded = importlib.import_module(module)
    except (ImportError, ValueError):
        return set()
    return set(getattr(loaded, "__all__", None) or (n for n in vars(loaded) if not n.startswith("_")))


def _confined_trusted_names(tree):
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in _CONFINED_TRUSTED_MODULES:
                    names.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or "").split(".")[0] in _CONFINED_TRUSTED_MODULES:
            for alias in node.names:
                names.update(_confined_star_names(node.module) if alias.name == "*" else {alias.asname or alias.name})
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
    if type(node).__name__ == "TypeAlias":  # `type Rows = list[float]` (Python 3.12)
        return _confined_expr_ok(node.value, trusted)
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


_CONFINED_PURE_CALLS = _CONFINED_PLAIN_CALLS | {"print", "display", "len", "sum", "min", "max", "abs", "round", "sorted", "range",
                                                "enumerate", "zip", "repr", "type", "isinstance", "any", "all", "open"}


def _confined_nodes(node, bodies=False):
    """The nodes evaluated when `node` runs: not a function's or lambda's body, unless `bodies`."""
    yield node
    children = list(ast.iter_child_nodes(node))
    if not bodies and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        children = [*getattr(node, "decorator_list", []), *node.args.defaults, *[d for d in node.args.kw_defaults if d]]
    for child in children:
        yield from _confined_nodes(child, bodies)


def _confined_reads(node, bodies=False):
    return {n.id for n in _confined_nodes(node, bodies) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}


def _confined_binds(stmt):
    """Names a top-level statement binds or deletes."""
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {stmt.name}
    names = set()
    for node in _confined_nodes(stmt):
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            names.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names |= _confined_star_names(getattr(node, "module", None) or "") if alias.name == "*" else {(alias.asname or alias.name).split(".")[0]}
    return names


def _confined_reachable(value):
    """ids of the mutable objects inside `value`; None when there are too many to follow."""
    seen, queue = set(), [value]
    while queue:
        item = queue.pop()
        if id(item) in seen or isinstance(item, (str, bytes, int, float, complex, type, types.ModuleType, types.FunctionType, type(None))):
            continue
        if len(seen) > 5000:
            return None
        if not isinstance(item, (tuple, frozenset)):
            seen.add(id(item))
        if isinstance(item, dict):
            queue.extend(item.values())
        elif isinstance(item, (list, tuple, set, frozenset)):
            queue.extend(item)
        else:
            queue.extend((getattr(item, "__dict__", None) or {}).values())
    return seen


class _ConfinedTaint:
    """Names whose value in the server may differ from the notebook's, because deferred code binds or mutates them."""

    def __init__(self, tree, namespace):
        self.namespace, self.names, self.assigned = namespace, set(), set()
        self.definitions = {}
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                globals_ = {n for node in ast.walk(stmt) if isinstance(node, ast.Global) for n in node.names}
                reads, changed = self.definitions.get(stmt.name, (set(), set()))
                self.definitions[stmt.name] = (reads | _confined_reads(stmt, bodies=True), changed | globals_)

    def defer(self, stmt):
        """Record what running `stmt` later leaves different."""
        call = stmt.value if isinstance(stmt, ast.Expr) else None
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "_n2a_run_top_level_await":
            for inner in ast.parse(call.args[0].value).body:  # the compiler quotes `rows = await fetch()` as text
                self.defer(inner)
            return
        self.names |= _confined_binds(stmt)
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        nodes = list(_confined_nodes(stmt))
        mentioned, queue = set(), list(_confined_reads(stmt))
        while queue:  # through the notebook functions it may call, to the globals they touch
            name = queue.pop()
            if name in mentioned:
                continue
            mentioned.add(name)
            if name in self.definitions:
                reads, changed = self.definitions[name]
                queue.extend(reads)
                self.names |= changed
        for node in nodes:  # `Config.size = 7`, `Config.setup()`: the class itself is what changes
            target = node.func if isinstance(node, ast.Call) else node
            stored = isinstance(node, (ast.Attribute, ast.Subscript)) and not isinstance(node.ctx, ast.Load)
            if stored or (isinstance(node, ast.Call) and isinstance(target, ast.Attribute)):
                root = target
                while isinstance(root, (ast.Attribute, ast.Subscript)):
                    root = root.value
                if isinstance(root, ast.Name) and (stored or root.id in self.definitions):
                    self.names.add(root.id)
        impure = any(
            (isinstance(n, ast.Call) and not (isinstance(n.func, ast.Name) and n.func.id in _CONFINED_PURE_CALLS and n.func.id not in self.definitions))
            or isinstance(n, ast.AugAssign)
            or (isinstance(n, (ast.Attribute, ast.Subscript)) and not isinstance(n.ctx, ast.Load)) for n in nodes)
        if not impure:
            return
        mentioned |= _confined_binds(stmt)
        touched: set[int] = set()
        for name in mentioned & self.assigned:
            found = _confined_reachable(self.namespace.get(name))
            if found is None:
                self.names |= self.assigned
                return
            touched |= found
        if touched:
            for name in self.assigned - self.names:
                found = _confined_reachable(self.namespace.get(name))
                if found is None or found & touched:
                    self.names.add(name)

    def keep(self, stmt, binds):
        self.names -= binds
        if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom)):
            self.assigned |= binds

    def affects(self, stmt):
        """Whether `stmt` would compute another value now than in the notebook's order. A class stays in the server
        (the schema needs it), except a plain one, whose attributes are only read by notebook code."""
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            return False
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):  # its defaults are computed when `def` runs
            defaults = stmt.args.defaults + [d for d in stmt.args.kw_defaults if d]
            return bool(self.names and set().union(*(_confined_reads(d) for d in defaults)) & self.names)
        if isinstance(stmt, ast.ClassDef) and (stmt.bases or stmt.decorator_list):
            return False
        return bool(self.names and _confined_reads(stmt) & self.names)


class _ConfinedState:
    def __init__(self, path, namespace, pending, flags, server_pid):
        # `pending` is the notebook's timeline from its first deferred statement on: a statement to run, or the
        # (name, value) that a declaration already run in the server binds at that point.
        self.path, self.namespace, self.pending, self.flags, self.server_pid = path, namespace, pending, flags, server_pid
        self.rewind = {}  # names a later declaration bound again: the value deferred code before it must see
        self.originals = {}  # the functions the server holds wrapped, by name
        self.initialized = False

    def initialize(self):
        """Run the notebook's non-declarative top-level code. Only ever inside the isolated child."""
        if self.initialized:
            return
        if os.getpid() == self.server_pid:
            raise RuntimeError("notebook top-level code may only run inside the isolated child, not in the server process")
        self.initialized = True
        if self.namespace["__name__"] in sys.modules:
            _confined_packages(self.path, self.namespace["__name__"])
        sys.argv = sys.argv[:1]
        for name, original in self.originals.items():
            # From here on the notebook's own functions, not the server's wrappers: a recursive one went through its
            # wrapper on every level and hit the recursion limit at half the depth it reaches in the notebook.
            if getattr(self.namespace.get(name), "__wrapped__", None) is original:
                self.namespace[name] = original
        self.namespace.update(self.rewind)
        for stmt in self.pending:
            if isinstance(stmt, tuple):
                self.namespace[stmt[0]] = stmt[1]
                continue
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


class _ConfinedDefault:
    """Stands in the server for a parameter default only the isolated child can compute."""

    def __repr__(self):
        return "<computed by the notebook>"


_CONFINED_DEFAULT = _ConfinedDefault()


def _confined_stub(name, state):
    """The server's stand-in for a function whose own `def` runs in the child (`@retry(3)`, `n=os.cpu_count()`)."""
    def stub(*args, **kwargs):
        state.initialize()
        function = state.namespace[name]
        if function is stub:
            raise NameError(f"the notebook did not define {name!r}")
        if any(value is _CONFINED_DEFAULT for value in args):
            parameters = list(inspect.signature(function).parameters.values())
            args = tuple(parameters[i].default if value is _CONFINED_DEFAULT else value for i, value in enumerate(args))
        return function(*args, **{key: value for key, value in kwargs.items() if value is not _CONFINED_DEFAULT})

    stub.__name__ = stub.__qualname__ = name
    stub._nb_confined_stub = True  # type: ignore[attr-defined]
    return stub


def _confined_method_stub(name, method, state):
    """A stub for `name = inst.method`, carrying the method's signature without `self` (and its annotations), so the
    server's request model and result schema see what the bound method takes and returns."""
    stub = _confined_stub(name, state)
    if inspect.isfunction(method):
        try:
            signature = inspect.signature(method)
            stub.__signature__ = signature.replace(parameters=list(signature.parameters.values())[1:])  # type: ignore[attr-defined]
        except (TypeError, ValueError):
            pass
        try:  # resolved here, in the notebook's namespace, since the stub's own globals are this loader's
            import typing

            hints = typing.get_type_hints(method, include_extras=True)
        except Exception:  # noqa: BLE001 - an annotation only the child can resolve leaves the result open
            hints = {}
        stub.__annotations__ = {key: value for key, value in hints.items() if key != "self"}
    return stub


def describe_top_level(source, local_modules=frozenset()):
    """How many top-level statements load in the server (declarations) versus run only in the isolated child."""
    tree = ast.parse(source)
    trusted = _confined_trusted_names(tree)
    kept = sum(1 for stmt in tree.body if _confined_keep(stmt, trusted, local_modules))
    return {"declarations_in_server": kept, "statements_run_in_isolated_child": len(tree.body) - kept}


def _confined_packages(path, module_name):
    """Make the packages of `module_name` importable when the app was not started as one (`uvicorn app:app`): pickle, and
    so joblib and process pools, import a notebook class or function by its module's full name. Only in the child: in the server these packages would
    answer for another app of the same name."""
    folder = os.path.dirname(os.path.abspath(path))
    child, package = sys.modules[module_name], module_name.rpartition(".")[0]
    while package:
        parent = sys.modules.get(package)
        if parent is None:  # one already there may belong to another app: left as it is
            parent = sys.modules[package] = types.ModuleType(package)
            parent.__path__ = [folder]
            setattr(parent, module_name.rpartition(".")[2], child)
        folder, child, module_name, package = os.path.dirname(folder), parent, package, package.rpartition(".")[0]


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
    pending, functions = [], {}
    state = _ConfinedState(path, module.__dict__, pending, flags, os.getpid())
    taint = _ConfinedTaint(tree, module.__dict__)
    for stmt in tree.body:
        if not _confined_keep(stmt, trusted, local_modules) or taint.affects(stmt):
            pending.append(stmt)
            taint.defer(stmt)
            continue
        binds = _confined_binds(stmt)
        before = {name: module.__dict__[name] for name in binds if name in module.__dict__} if pending else {}
        try:
            exec(compile(ast.Module(body=[stmt], type_ignores=[]), path, "exec", flags=flags, dont_inherit=True), module.__dict__)
        except ImportError:
            raise
        except Exception:  # noqa: BLE001 - depends on code that only runs in the child
            pending.append(stmt)
            taint.defer(stmt)
            continue
        taint.keep(stmt, binds)
        if pending:
            for name, value in before.items():
                state.rewind.setdefault(name, value)
            pending.extend((name, module.__dict__[name]) for name in sorted(binds) if name in module.__dict__)
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions[stmt.name] = module.__dict__.get(stmt.name)
    wrappers = {}
    for name, original in functions.items():
        if callable(original) and module.__dict__.get(name) is original:
            state.originals[name] = original
            wrappers[name] = module.__dict__[name] = _confined_wrap(original, state)
    instances = {}  # `inst = Class(...)` run in the child: which notebook class each instance is
    for item in pending:  # the last binding of a name wins, as in the notebook
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            module.__dict__[item.name] = _confined_stub(item.name, state)
        elif isinstance(item, ast.Assign) and all(isinstance(t, ast.Name) for t in item.targets):
            value = item.value
            if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and isinstance(module.__dict__.get(value.func.id), type):
                instances.update({t.id: module.__dict__[value.func.id] for t in item.targets})
            elif isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name) and value.value.id in instances:
                # `name = inst.method`: an endpoint bound to a method of an instance only the child builds.
                method = getattr(instances[value.value.id], value.attr, None)
                for target in item.targets:
                    module.__dict__[target.id] = _confined_method_stub(target.id, method, state)
        elif isinstance(item, tuple):
            # The last binding wins: an earlier one (a lambda the notebook's own `def` of the same name replaced) must
            # not overwrite the server's wrapper of that function, so the wrapper is put back when its turn comes.
            module.__dict__[item[0]] = wrappers[item[0]] if state.originals.get(item[0]) is item[1] else item[1]
    deferred = [s.name for s in pending if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    module.__dict__["_nb_confined_state"] = state
    module.__dict__["_nb_confined_deferred_definitions"] = deferred
    return module
