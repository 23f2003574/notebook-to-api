"""compile-project: several notebooks compiled into one project directory.

Design decisions:
* One service per notebook, in its own subdirectory (<output>/<notebook stem>/). Merging notebooks into one app would
  mix their global state, imports, dependency pins and endpoint names; separate services keep each notebook's
  behaviour exactly what `compile` gives it, and each keeps its own image, lock file and metadata.
* Each notebook is compiled by a fresh `compile` subprocess, because the compiler keeps per-process state.
* Two notebooks with the same file name (from different folders) are an error, not silently renamed.
* A failing notebook does not stop the others; every result is reported and the exit status is 1 if any failed.
* project.json lists every service; docker-compose.yml starts them all, host ports 8001, 8002, ... in name order.
* project.json also marks the folder as this command's own. Files of the same names that it did not write stop the run
  before anything changes; ones edited since are copied to .compile-backups/ first.
* Nothing is deleted. A folder whose notebook is no longer given is reported on every run until it is removed by hand.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
from pathlib import Path

GENERATOR = "notebook-to-api compile-project"
PROJECT_FILES = ("docker-compose.yml", ".env.example")


def _collect(paths: list[str]) -> tuple[list[Path], list[str]]:
    found: list[Path] = []
    problems: list[str] = []
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            notebooks = sorted(p for p in path.glob("*.ipynb") if p.is_file())
            if not notebooks:
                problems.append(f"{raw}: no .ipynb files in this folder")
            found += notebooks
        elif path.is_file() and path.suffix == ".ipynb":
            found.append(path)
        else:
            problems.append(f"{raw}: not a notebook file or a folder")
    seen: dict[str, Path] = {}
    unique: list[Path] = []
    for nb in found:
        if nb.resolve() in {p.resolve() for p in unique}:
            continue
        name = _service_name(nb)
        if name in seen:
            problems.append(f"{nb} and {seen[name]} would both compile into '{name}'; rename one")
            continue
        seen[name] = nb
        unique.append(nb)
    return unique, problems


def _service_name(notebook: Path) -> str:
    """Folder and service name: accents are folded (Résumé -> resume). A name with letters that have no ASCII form
    ends in a short hash of the whole name, so two notebooks named in Japanese do not both become 'notebook'."""
    folded = "".join(c for c in unicodedata.normalize("NFKD", notebook.stem) if not unicodedata.combining(c))
    name = re.sub(r"[^a-z0-9]+", "-", folded.lower()).strip("-")
    if name and not any(c.isalnum() and not c.isascii() for c in folded):
        return name
    digest = hashlib.sha256(unicodedata.normalize("NFC", notebook.stem).encode("utf-8")).hexdigest()[:8]
    return f"{name or 'notebook'}-{digest}"


class ForeignProjectError(ValueError):
    """The output folder holds files compile-project would replace but did not write."""


def _previous_project(root: Path) -> dict:
    """project.json of an earlier run ({} when there is none). Raises ForeignProjectError when a file this command
    writes is there but not its own."""
    present = [name for name in ("project.json", *PROJECT_FILES) if os.path.lexists(root / name)]
    if not present:
        return {}
    try:
        previous = json.loads((root / "project.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = None
    services = previous.get("services") if isinstance(previous, dict) else None
    ours = isinstance(previous, dict) and isinstance(services, list) and (
        previous.get("generator") == GENERATOR
        # Written before the marker existed: the same service fields, and nothing else beside them.
        or (set(previous) == {"services"} and all(isinstance(s, dict) and {"name", "notebook", "directory", "status"} <= set(s) for s in services)))
    if not ours or not isinstance(previous, dict):
        raise ForeignProjectError(
            f"{root} already contains {', '.join(present)}, which compile-project would overwrite and did not write "
            "(no project.json of its own). Nothing was changed. Choose a new or empty --output folder, or move those files.")
    if "files" not in previous:
        compose = root / "docker-compose.yml"
        foreign = [name for name in PROJECT_FILES if os.path.lexists(root / name) and not (
            name == "docker-compose.yml" and compose.is_file()
            and compose.read_text(encoding="utf-8", errors="replace").startswith(("# One service per notebook", "services: {}")))]
        if foreign:
            raise ForeignProjectError(f"{root} already contains {', '.join(foreign)}, which compile-project did not write. "
                                      "Nothing was changed. Move the file or choose another --output folder.")
    return previous


def _replace(target: Path, content: str) -> None:
    """Write in one step. A symbolic link is replaced itself; the file it points at is never written."""
    temporary = target.with_name(f".{target.name}.{os.getpid()}.part")
    temporary.write_text(content, encoding="utf-8")
    os.replace(temporary, target)


def _write_project_file(root: Path, name: str, content: str, recorded: dict, backup: Path) -> str | None:
    """Replace a project file in one step; returns its name when a hand-edited version was copied to `backup` first."""
    target = root / name
    saved = None
    if target.is_file():
        current = target.read_bytes()
        if current != content.encode("utf-8") and hashlib.sha256(current).hexdigest() != recorded.get(name, ""):
            if recorded or not current.startswith(b"# One service per notebook"):
                backup.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, backup / name)
                saved = name
    _replace(target, content)
    return saved


def _compile_error(stdout: str, stderr: str) -> str:
    """The line that says why a compile failed. The last line of stderr is often an unrelated notice."""
    lines = [line.strip() for line in (*stderr.splitlines(), *stdout.splitlines())]
    for line in reversed(lines):
        if line.startswith(("✗ ", "Error: ")):
            return line.removeprefix("✗ ").removeprefix("Error: ")[:1000]
    for line in reversed(lines):
        if re.match(r"[A-Za-z_.]*(Error|Exception)\b", line):
            return line[:1000]
    return "compile failed without an error message; run `compile` on this notebook alone to see its output"


def _stale_services(root: Path, previous: dict, current: set[str]) -> list[dict]:
    """Folders an earlier run compiled whose notebook was not given this time."""
    stale = []
    for entry in [*previous.get("services", []), *previous.get("stale", [])]:
        name = entry.get("directory") if isinstance(entry, dict) else None
        if (isinstance(name, str) and re.fullmatch(r"[a-z0-9-]+", name) and name not in current
                and name not in {s["directory"] for s in stale} and (root / name / ".compile_metadata.json").is_file()):
            stale.append({"directory": name, "notebook": str(entry.get("notebook", ""))})
    return stale


def _compose(root: Path, services: list[dict]) -> str:
    """Every service exactly as its own docker-compose.yml runs it, side by side (see compose_project_service)."""
    from backend.generator.docker_generator import compose_project_service

    if not services:
        return "services: {}\n"
    lines = ["# One service per notebook. Host ports are assigned in name order and can be changed with <SERVICE>_PORT.",
             "# Set NOTEBOOK_API_KEY and NOTEBOOK_API_ALLOWED_ORIGINS first; .env.example lists what can be set.", "services:"]
    volumes: list[str] = []
    for index, service in enumerate(services, start=1):
        single = (root / service["directory"] / "docker-compose.yml").read_text(encoding="utf-8")
        body, named = compose_project_service(single, service["name"], service["directory"], 8000 + index)
        lines += body
        volumes += named
    if volumes:
        lines += ["volumes:", *(f"  {name}:" for name in volumes)]
    return "\n".join(lines) + "\n"


def _env_example(services: list[dict]) -> str:
    from backend.generator.docker_generator import compose_variable

    lines = ["# Copy to .env beside docker-compose.yml. These two have no default: docker compose stops until both are set.",
             "# A key you chose, for example from: openssl rand -hex 32", "NOTEBOOK_API_KEY=",
             "# The web origins that may call these APIs, comma-separated, for example https://app.example.com",
             "NOTEBOOK_API_ALLOWED_ORIGINS=", "", "# Host port of each service."]
    for index, service in enumerate(services, start=1):
        lines.append(f"# {compose_variable(service['name'])}_PORT={8000 + index}")
    lines += ["", "# Every other setting is described in each service's own .env.example; one set here applies to all services."]
    return "\n".join(lines) + "\n"


def compile_project(notebooks: list[str], output: str, resolve_versions=None, json_output: bool = False) -> int:
    log = sys.stderr if json_output else sys.stdout
    unique, problems = _collect(notebooks)
    if problems:
        for problem in problems:
            print(f"✗ {problem}", file=sys.stderr)
        return 2
    root = Path(output)
    try:
        if root.exists() and not root.is_dir():
            raise ForeignProjectError(f"{root} is a file, not a folder. Choose another --output.")
        previous = _previous_project(root)
    except ForeignProjectError as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 2
    root.mkdir(parents=True, exist_ok=True)
    services = []
    for nb in sorted(unique, key=_service_name):
        name = _service_name(nb)
        command = [sys.executable, "-m", "backend.cli", "compile", str(nb), "--output", str(root / name)]
        if resolve_versions is not None:
            command.append("--resolve-versions" if resolve_versions else "--no-resolve-versions")
        proc = subprocess.run(command, capture_output=True, text=True, cwd=os.getcwd(),
                              env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent) + os.pathsep + os.environ.get("PYTHONPATH", "")})
        entry = {"name": name, "notebook": str(nb), "directory": name, "status": "compiled" if proc.returncode == 0 else "failed"}
        if proc.returncode != 0:
            entry["error"] = _compile_error(proc.stdout, proc.stderr)
            # A failed compile leaves the last working application in place, so the project can keep serving it.
            entry["previous_version_kept"] = (root / name / "app.py").is_file() and (root / name / ".compile_metadata.json").is_file()
        else:
            try:
                spec = json.loads((root / name / "openapi.json").read_text(encoding="utf-8"))
                entry["endpoints"] = sorted(p for p, m in spec.get("paths", {}).items() if "post" in m and not p.startswith(("/tasks", "/auth", "/cache", "/deprecations", "/metrics")))
            except (OSError, ValueError):
                entry["endpoints"] = []
        print(f"{'✓' if proc.returncode == 0 else '✗'} {name}: {entry['status']}" + (f" ({entry['error']})" if "error" in entry else "")
              + (" The last working version stays in the project." if entry.get("previous_version_kept") else ""), file=log)
        services.append(entry)
    ok = [s for s in services if s["status"] == "compiled"]
    running = [s for s in services if s["status"] == "compiled" or s.get("previous_version_kept")]
    recorded = previous.get("files") if isinstance(previous.get("files"), dict) else {}
    backup = root / ".compile-backups" / datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    contents = {"docker-compose.yml": _compose(root, running), ".env.example": _env_example(running)}
    edited = [name for name in PROJECT_FILES if _write_project_file(root, name, contents[name], recorded, backup)]
    stale = _stale_services(root, previous, {s["directory"] for s in services})
    project = {"generator": GENERATOR, "services": services, "stale": stale,
               "files": {name: hashlib.sha256(text.encode("utf-8")).hexdigest() for name, text in contents.items()}}
    _replace(root / "project.json", json.dumps(project, indent=2) + "\n")
    if edited:
        print(f"Warning: {', '.join(edited)} had been edited by hand and was regenerated; your version is in {backup}.", file=sys.stderr)
    for entry in stale:
        print(f"Warning: {root / entry['directory']} was compiled from {entry['notebook'] or 'a notebook'} by an earlier run and is not part "
              "of this project any more. It is out of docker-compose.yml; delete the folder if you do not need it.", file=sys.stderr)
    if json_output:
        print(json.dumps({"status": "success" if len(ok) == len(services) else "failed", "services": services, "stale": stale}, indent=2))
    else:
        print(f"Project written to {root}: {len(ok)} of {len(services)} notebook(s) compiled. Compose host ports start at 8001.")
    return 0 if len(ok) == len(services) else 1


def verify_reproducible(notebook: str, epoch: int = 0, json_output: bool = False) -> int:
    """Compile `notebook` twice, in two different directories, a moment apart, with the same SOURCE_DATE_EPOCH, and
    compare every generated file byte for byte. The only field allowed to differ is the source notebook's absolute
    path in .compile_metadata.json, which records where the notebook lives. Exit 0 identical, 1 differs, 2 unusable."""
    import tempfile
    import time

    source = Path(notebook)
    if not source.is_file():
        print(f"✗ {notebook}: not a notebook file", file=sys.stderr)
        return 2
    env = {**os.environ, "SOURCE_DATE_EPOCH": str(epoch), "NOTEBOOK_API_DETERMINISTIC": "1",
           "PYTHONPATH": str(Path(__file__).resolve().parent.parent) + os.pathsep + os.environ.get("PYTHONPATH", "")}
    trees = []
    with tempfile.TemporaryDirectory() as scratch:
        for index in (1, 2):
            work = Path(scratch) / f"run{index}"
            work.mkdir()
            local = work / source.name
            local.write_bytes(source.read_bytes())
            proc = subprocess.run([sys.executable, "-m", "backend.cli", "compile", str(local), "--output", str(work / "out"),
                                   "--no-resolve-versions"], capture_output=True, text=True, env=env, cwd=str(work))
            if proc.returncode != 0:
                print(f"✗ compile {index} failed: {(proc.stderr.strip().splitlines() or ['no output'])[-1]}", file=sys.stderr)
                return 2
            files = {}
            for path in sorted((work / "out").rglob("*")):
                if path.is_file():
                    data = path.read_bytes()
                    if path.name == ".compile_metadata.json":
                        meta = json.loads(data)
                        meta.pop("source_notebook", None)
                        data = json.dumps(meta, sort_keys=True).encode()
                    files[path.relative_to(work / "out").as_posix()] = hashlib.sha256(data).hexdigest()
            trees.append(files)
            if index == 1:
                time.sleep(1.1)  # the clock moves between the compiles; the output must not
    first, second = trees
    differing = sorted(name for name in set(first) | set(second) if first.get(name) != second.get(name))
    if json_output:
        print(json.dumps({"status": "reproducible" if not differing else "differs", "files": len(first), "differing": differing}, indent=2))
    elif differing:
        print("✗ Not reproducible; these generated files differ between two compiles:", file=sys.stderr)
        for name in differing:
            print(f"  - {name}", file=sys.stderr)
    else:
        print(f"Reproducible: {len(first)} generated files are byte-identical across two compiles (SOURCE_DATE_EPOCH={epoch}).")
    return 1 if differing else 0
