"""verify-reproducible: is a build a function of its inputs alone?

The notebook (or every notebook of a folder, as compile-project builds it) is compiled twice, a moment apart, with the
same SOURCE_DATE_EPOCH: once where it is, and once from a new folder holding only copies of the inputs this tool knows
it uses: data files, `%run` scripts and notebooks, imported local modules, `pip install ./pkg` packages and the
variable names in .env. Every generated file is compared byte for byte, so an input that was not copied, or that
changed meanwhile, shows up as a difference instead of being assumed away.

An input the notebook reads but the build does not contain (missing, outside the folder, too large) makes the verdict
"incomplete": two builds may well agree, but neither holds what the app needs.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from backend.project_compile import _collect, _compile_error

NOT_COMPARED = (".compile_metadata.json: source_notebook, the notebook's own absolute path",
                ".compile_metadata.json: the text of each validation message (it can name machine-specific paths)",
                "project.json: the folder part of each notebook's path")


def project_inputs(notebook: Path) -> tuple[dict[str, Path], list[dict[str, str]]]:
    """({path relative to the notebook's folder: file or folder}, [{"input", "reason"}] of what a build leaves out)."""
    from backend import compiler
    from backend.parser.ast_parser import extract_imports_from_code, is_parseable_python
    from backend.parser.notebook_parser import extract_code_cells, load_notebook
    from backend.sibling_notebooks import sibling_notebooks

    root = notebook.resolve().parent
    own = [cell for cell in extract_code_cells(load_notebook(str(notebook))) if is_parseable_python(cell)]
    siblings = sibling_notebooks(notebook, own)
    cells = [*own, *siblings.cells]
    inputs: dict[str, Path] = {notebook.name: notebook.resolve()}
    inputs.update({relative: Path(source) for relative, source in compiler.find_data_files(str(notebook), cells).items()})
    imports = {name for cell in own for name in extract_imports_from_code(cell)}
    local = [path for path in compiler.find_local_modules(str(notebook), imports).values() if isinstance(path, Path)]
    plan = compiler.plan_local_packages(compiler.pip_install_option_report(cells)["local_paths"], str(notebook))
    env_files = compiler.dotenv_files(cells, str(notebook))
    for path in [*local, *siblings.local_files.values(), *siblings.paths(), *(source for _, source in plan["ship"]), *env_files]:
        if path.exists():
            # `%run lib/x.ipynb` may go through a link inside the folder; the name the notebook uses is kept below.
            inputs[os.path.relpath(path, root)] = path
    inputs.update(siblings.run)
    omitted = [{"input": message, "reason": "local package"} for severity, message in plan["problems"] if severity == "error"]
    for hazard in compiler._find_import_time_hazards(cells, str(notebook)):
        if hazard.get("reason") and hazard["reason"] != "not_redirectable":
            omitted.append({"input": str(hazard.get("path")), "reason": str(hazard["reason"])})
    return inputs, [dict(item) for item in {tuple(sorted(o.items())): o for o in omitted}.values()]


def _copy(inputs: dict[str, Path], target: Path) -> None:
    """Only the names in a .env file reach a build, so its values are never copied out of the notebook's folder."""
    for relative, source in sorted(inputs.items()):
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, destination, dirs_exist_ok=True, symlinks=True, ignore=shutil.ignore_patterns("__pycache__", ".git"))
        elif source.name.startswith(".env"):
            lines = source.read_text(encoding="utf-8", errors="replace").splitlines()
            destination.write_text("\n".join(line.split("=", 1)[0] + "=" for line in lines if "=" in line and not line.lstrip().startswith("#")) + "\n", encoding="utf-8")
        else:
            destination.write_bytes(source.read_bytes())


def _tree(output: Path) -> dict[str, str]:
    files = {}
    for path in sorted(output.rglob("*")):
        if not path.is_file():
            continue
        data = path.read_bytes()
        if path.name == ".compile_metadata.json":
            metadata = json.loads(data)
            metadata.pop("source_notebook", None)
            for entry in metadata.get("validation") or []:
                if isinstance(entry, dict):
                    entry.pop("message", None)
            data = json.dumps(metadata, sort_keys=True).encode()
        elif path == output / "project.json":
            project = json.loads(data)
            for service in project.get("services", []):
                service["notebook"] = os.path.basename(service["notebook"])
            data = json.dumps(project, sort_keys=True).encode()
        files[path.relative_to(output).as_posix()] = hashlib.sha256(data).hexdigest()
    return files


def _digests(inputs: dict[str, Path]) -> dict[str, str]:
    found = {}
    for relative, source in inputs.items():
        for path in sorted(source.rglob("*")) if source.is_dir() else [source]:
            if path.is_file() and "__pycache__" not in path.parts and ".git" not in path.parts:
                found[os.path.join(relative, path.relative_to(source).as_posix()) if source.is_dir() else relative] = \
                    hashlib.sha256(path.read_bytes()).hexdigest()
    return found


def verify_reproducible(notebook: str, epoch: int = 0, json_output: bool = False, resolve_versions: bool = False) -> int:
    """See the module text. `resolve_versions` also lets both compiles ask the package index for versions, so the
    verdict covers dependencies this machine does not have installed. Exit 0 reproducible, 1 differs or incomplete,
    2 unusable (nothing to compile, or a compile failed)."""
    source = Path(notebook)
    notebooks, problems = _collect([notebook])
    if problems:
        for problem in problems:
            print(f"✗ {problem}", file=sys.stderr)
        return 2
    folder = notebooks[0].resolve().parent
    inputs: dict[str, Path] = {}
    omitted: list[dict[str, str]] = []
    try:
        for item in notebooks:
            found, left_out = project_inputs(item)
            inputs.update(found)
            omitted += [entry for entry in left_out if entry not in omitted]
        before = _digests(inputs)
    except (OSError, ValueError) as exc:
        print(f"✗ the inputs of {notebook} cannot be read: {exc}", file=sys.stderr)
        return 2
    env = {**os.environ, "SOURCE_DATE_EPOCH": str(epoch), "NOTEBOOK_API_DETERMINISTIC": "1",
           "PYTHONPATH": str(Path(__file__).resolve().parent.parent) + os.pathsep + os.environ.get("PYTHONPATH", "")}
    trees = []
    with tempfile.TemporaryDirectory() as scratch:
        for index in (1, 2):
            work = Path(scratch) / f"run{index}"
            work.mkdir()
            place = folder
            if index == 2:
                time.sleep(1.1)  # the clock moves between the compiles; the output must not
                place = work / "inputs"
                _copy(inputs, place)
            command = ["compile-project", str(place)] if source.is_dir() else ["compile", str(place / notebooks[0].name)]
            proc = subprocess.run([sys.executable, "-m", "backend.cli", *command, "--output", str(work / "out"),
                                   "--resolve-versions" if resolve_versions else "--no-resolve-versions"],
                                  capture_output=True, text=True, env=env, cwd=str(work))
            if proc.returncode != 0:
                where = "in place" if index == 1 else "from a copy of its inputs"
                print(f"✗ the compile {where} failed: {_compile_error(proc.stdout, proc.stderr)}", file=sys.stderr)
                return 2
            trees.append(_tree(work / "out"))
    first, second = trees
    differing = sorted(name for name in set(first) | set(second) if first.get(name) != second.get(name))
    after = _digests(inputs)
    changed = sorted(name for name in set(before) | set(after) if before.get(name) != after.get(name))
    status = "differs" if differing or changed else "incomplete" if omitted else "reproducible"
    if json_output:
        print(json.dumps({"status": status, "files": len(first), "differing": differing, "inputs": sorted(before), "omitted_inputs": omitted,
                          "inputs_changed_meanwhile": changed, "not_compared": list(NOT_COMPARED),
                          "versions": "resolved from the package index" if resolve_versions else "as installed on this machine",
                          "source_date_epoch": epoch}, indent=2))
        return 0 if status == "reproducible" else 1
    for name in differing:
        print(f"  - {name} differs", file=sys.stderr)
    for name in changed:
        print(f"  - the input {name} changed while this ran", file=sys.stderr)
    for entry in omitted:
        print(f"  - the build does not contain {entry['input']} ({entry['reason']})", file=sys.stderr)
    if status == "differs":
        print("✗ Not reproducible: two compiles of the same inputs disagree.", file=sys.stderr)
    elif status == "incomplete":
        print(f"✗ Cannot be called reproducible: {len(first)} generated files are byte-identical, but the notebook reads "
              "inputs that are not part of the build.", file=sys.stderr)
    else:
        print(f"Reproducible: {len(first)} generated files are byte-identical across two compiles, one of them from a copy of the "
              f"{len(before)} input file(s) (SOURCE_DATE_EPOCH={epoch}; dependency versions "
              f"{'resolved from the package index' if resolve_versions else 'as installed on this machine'}).")
    return 0 if status == "reproducible" else 1
