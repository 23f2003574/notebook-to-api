"""compile-project: several notebooks compiled into one project directory.

Design decisions:
* One service per notebook, in its own subdirectory (<output>/<notebook stem>/). Merging notebooks into one app would
  mix their global state, imports, dependency pins and endpoint names; separate services keep each notebook's
  behaviour exactly what `compile` gives it, and each keeps its own image, lock file and metadata.
* Each notebook is compiled by a fresh `compile` subprocess, because the compiler keeps per-process state.
* Two notebooks with the same file name (from different folders) are an error, not silently renamed.
* A failing notebook does not stop the others; every result is reported and the exit status is 1 if any failed.
* project.json lists every service; docker-compose.yml starts them all, host ports 8001, 8002, ... in name order.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path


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
    name = re.sub(r"[^a-z0-9]+", "-", notebook.stem.lower()).strip("-")
    return name or "notebook"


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
            entry["error"] = (proc.stderr.strip().splitlines() or proc.stdout.strip().splitlines() or ["compile failed"])[-1][:300]
        else:
            try:
                spec = json.loads((root / name / "openapi.json").read_text(encoding="utf-8"))
                entry["endpoints"] = sorted(p for p, m in spec.get("paths", {}).items() if "post" in m and not p.startswith(("/tasks", "/auth", "/cache", "/deprecations", "/metrics")))
            except (OSError, ValueError):
                entry["endpoints"] = []
        print(f"{'✓' if proc.returncode == 0 else '✗'} {name}: {entry['status']}" + (f" ({entry['error']})" if "error" in entry else ""), file=log)
        services.append(entry)
    ok = [s for s in services if s["status"] == "compiled"]
    (root / "project.json").write_text(json.dumps({"services": services}, indent=2) + "\n", encoding="utf-8")
    (root / "docker-compose.yml").write_text(_compose(root, ok), encoding="utf-8")
    (root / ".env.example").write_text(_env_example(ok), encoding="utf-8")
    if json_output:
        print(json.dumps({"status": "success" if len(ok) == len(services) else "failed", "services": services}, indent=2))
    else:
        print(f"Project written to {root}: {len(ok)} of {len(services)} notebook(s) compiled. Compose host ports start at 8001.")
    return 0 if len(ok) == len(services) else 1


def verify_reproducible(notebook: str, epoch: int = 0, json_output: bool = False) -> int:
    """Compile `notebook` twice, in two different directories, a moment apart, with the same SOURCE_DATE_EPOCH, and
    compare every generated file byte for byte. The only field allowed to differ is the source notebook's absolute
    path in .compile_metadata.json, which records where the notebook lives. Exit 0 identical, 1 differs, 2 unusable."""
    import hashlib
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
