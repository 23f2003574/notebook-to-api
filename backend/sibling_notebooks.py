"""Notebooks that a notebook depends on: `%run other.ipynb` and `import helper` where helper is helper.ipynb.

* `%run other.ipynb` executes the other notebook's cells in the running notebook's own namespace, at that point, as
  Jupyter does. The compiled app ships the notebook as a Python file and runs it at the same place.
* `import helper` finds helper.py first, then helper/__init__.py, then helper.ipynb, which ships as a module.

Paths are resolved against the compiled notebook's folder, as Jupyter resolves them against its working directory,
and never outside it. Only the compiled notebook's own functions become endpoints; a dependency's functions can be
called from them. A missing, unreadable, out-of-folder or circular `%run` target stops the compile, because the app
would otherwise fail (or silently lack definitions) after it was reported as built.
"""
from __future__ import annotations

import importlib.util
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from backend.parser.ast_parser import extract_imports_from_code, is_parseable_python
from backend.parser.notebook_parser import (
    _in_execution_order,
    _lines_unsafe_for_magic_detection,
    extract_code_cells,
    load_notebook,
    relocate_sandbox_paths,
    strip_magic_commands,
)

RUN_NOTEBOOK_PATTERN = re.compile(
    r"^(?P<indent>[ \t]*)# %run(?:[ \t]+-\w+)*[ \t]+(?:\"(?P<dq>[^\"\n]+\.ipynb)\"|'(?P<sq>[^'\n]+\.ipynb)'|(?P<bare>\S+\.ipynb))(?:[ \t]+.*)?$",
    re.MULTILINE,
)

# Where the shipped `%run` notebooks live inside the app's runtime directory. Rewritten by every compile.
RUN_DIRECTORY = "_notebooks"

RUN_NOTEBOOK_HELPER = f"""\
# %run helper (notebook-to-api): run a shipped notebook in this module's own namespace, as Jupyter does
def _nb_run_notebook(relative):
    import os as _os
    _path = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), {RUN_DIRECTORY!r}, relative)
    with open(_path, encoding="utf-8") as _handle:
        exec(compile(_handle.read(), _path, "exec", dont_inherit=True), globals())

"""


class NotebookDependencyError(ValueError):
    """A `%run` target that cannot be shipped with the app."""


@dataclass
class SiblingNotebooks:
    run: dict[str, Path] = field(default_factory=dict)  # normalized relative path -> notebook, `%run` targets
    modules: dict[str, Path] = field(default_factory=dict)  # import name -> helper.ipynb
    local_files: dict[str, Path] = field(default_factory=dict)  # .py modules and packages only a dependency imports
    cells: list[str] = field(default_factory=list)  # parseable code cells of every notebook above
    edges: dict[str, list[str]] = field(default_factory=dict)  # importer -> notebooks/modules it runs or imports

    def graph(self) -> dict[str, list[str]]:
        """The dependency edges, importers and targets sorted so the same project always gives the same graph."""
        return {importer: sorted(set(targets)) for importer, targets in sorted(self.edges.items())}

    def paths(self) -> list[Path]:
        return list(dict.fromkeys([*self.run.values(), *self.modules.values()]))


def run_target(match: re.Match[str]) -> str:
    return Path(match.group("dq") or match.group("sq") or match.group("bare")).as_posix()


def run_targets(cell: str) -> list[str]:
    """The notebooks a cell `%run`s, in order; text inside multi-line strings is not a magic."""
    if "%run" not in cell:
        return []
    unsafe = _lines_unsafe_for_magic_detection(cell)
    return [run_target(m) for m in RUN_NOTEBOOK_PATTERN.finditer(cell)
            if cell.count("\n", 0, m.start()) + 1 not in unsafe]


def shipped_name(relative: str) -> str:
    return relative.removesuffix(".ipynb") + ".py"


def replace_run_magics(source: str) -> str:
    """`source` with every `# %run x.ipynb` comment turned into the call that runs the shipped copy."""
    if "%run" not in source:
        return source
    unsafe = _lines_unsafe_for_magic_detection(source)

    def call(match: re.Match[str]) -> str:
        if source.count("\n", 0, match.start()) + 1 in unsafe:
            return match.group(0)
        return f"{match.group('indent')}_nb_run_notebook({shipped_name(run_target(match))!r})"

    return RUN_NOTEBOOK_PATTERN.sub(call, source)


def parseable_cells(path: Path) -> list[str]:
    return [cell for cell in extract_code_cells(load_notebook(str(path))) if is_parseable_python(cell)]


def attributed_cells(path: Path, shown: str) -> list[str]:
    """The notebook's cells, each opening with a comment that names the notebook and cell it came from."""
    # Numbered as the notebook numbers its code cells (file order, unparseable ones included), so a failure inside
    # one is reported at the cell and line its author sees (see runtime.isolated_execution._run_notebook_location).
    code = [cell for cell in load_notebook(str(path)).cells if cell.cell_type == "code"]
    number = {id(cell): index for index, cell in enumerate(code, 1)}
    cells = [(number[id(cell)], relocate_sandbox_paths(strip_magic_commands(cell.source))) for cell in _in_execution_order(code)]
    return [f"# --- from {shown}, code cell {index} ---\n{cell}" for index, cell in cells if is_parseable_python(cell)]


def _resolve_run(root: Path, relative: str, importer: str) -> Path:
    where = f"'%run {relative}' in {importer}"
    if Path(relative).is_absolute() or relative.startswith("~") or ".." in Path(relative).parts:
        raise NotebookDependencyError(
            f"{where} points outside the notebook's folder; move that notebook beside this one and use a relative path.")
    resolved = (root / relative).resolve()
    if not resolved.is_relative_to(root):
        raise NotebookDependencyError(f"{where} is a link to a file outside the notebook's folder, which is not shipped.")
    if not resolved.is_file():
        raise NotebookDependencyError(
            f"{where}: that notebook does not exist beside the compiled one ({root}). The app would start without the "
            "code it defines; add the notebook (upload it too, when using the dashboard) or remove the %run line.")
    return resolved


def _is_installed(name: str) -> bool:
    """Python's own import would find a real module of this name: pandas.ipynb is notes about pandas, not pandas."""
    try:
        return name in sys.stdlib_module_names or importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _local_import(root: Path, name: str) -> Path | None:
    kinds = [c for c in (root / f"{name}.py", root / name / "__init__.py", root / f"{name}.ipynb") if c.is_file()]
    if len(kinds) > 1 and any(c.suffix == ".ipynb" for c in kinds) and name not in sys.stdlib_module_names:
        raise NotebookDependencyError(
            f"'import {name}' is ambiguous: " + " and ".join(str(c.relative_to(root)) for c in kinds)
            + " both exist beside the notebook. Rename or remove one so the app imports the code you intend.")
    for candidate in (root / f"{name}.py", root / name / "__init__.py", root / f"{name}.ipynb"):
        if candidate.is_file():
            if candidate.suffix == ".ipynb" and (not candidate.resolve().is_relative_to(root) or _is_installed(name)):
                return None
            return candidate.parent if candidate.name == "__init__.py" else candidate
    return None


def sibling_notebooks(notebook_path, code_cells, strict: bool = True) -> SiblingNotebooks:
    """Every notebook (and the local modules those import) that `code_cells` of `notebook_path` need, transitively.
    `strict=False` skips what cannot be resolved instead of raising, for read-only previews."""
    found = SiblingNotebooks()
    if not notebook_path:
        return found
    main = Path(notebook_path).resolve()
    root = main.parent

    def cells_of(path: Path, shown: str) -> list[str]:
        try:
            return parseable_cells(path)
        except Exception as exc:
            raise NotebookDependencyError(f"{shown}, which this notebook depends on, cannot be read: {exc}") from exc

    def visit(cells: list[str], importer: str, running: tuple[Path, ...], from_main: bool) -> None:
        for cell in cells:
            for relative in run_targets(cell):
                try:
                    path = _resolve_run(root, relative, importer)
                    if path in running:
                        chain = " -> ".join(p.name for p in (*running[running.index(path):], path))
                        raise NotebookDependencyError(f"These notebooks %run each other in a circle: {chain}.")
                    found.edges.setdefault(importer, []).append(relative)
                    nested = cells_of(path, relative)
                    if relative not in found.run:
                        found.run[relative] = path
                        found.cells += nested
                    visit(nested, relative, (*running, path), False)
                except NotebookDependencyError:
                    if strict:
                        raise
            for name in sorted(extract_imports_from_code(cell)):
                if not str(name).isidentifier() or name in found.modules or name in found.local_files:
                    continue
                try:
                    source = _local_import(root, name)
                except NotebookDependencyError:
                    if strict:
                        raise
                    continue
                if source is None or source.resolve() == main or name in sys.stdlib_module_names:
                    continue
                if source.suffix != ".ipynb":
                    if not from_main:
                        found.local_files[name] = source
                    continue
                try:
                    nested = cells_of(source, source.name)
                except NotebookDependencyError:
                    if strict:
                        raise
                    continue
                found.edges.setdefault(importer, []).append(source.name)
                found.modules[name] = source
                found.cells += nested
                visit(nested, source.name, (source.resolve(),), False)

    visit(list(code_cells or []), main.name, (main,), True)
    return found
