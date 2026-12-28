from typing import Any
import ipaddress
import json
import os
import signal
import threading
import time
import subprocess
import sys
from pathlib import Path
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

from backend.compiler import (
    SHIPPED_DATA_MANIFEST, _find_import_time_hazards, compile_notebook, dotenv_files, find_data_files, find_local_modules, package_name_for_output_dir,
    extract_third_party_imports, read_notebook_env_vars,
)
from backend.parser.ast_parser import PYPI_PACKAGE_NAMES, extract_imports_from_code
from backend.parser.notebook_parser import extract_code_cells, load_notebook
from backend.sibling_notebooks import sibling_notebooks
from backend.inspector import (
    apply_drop_past_sunset, apply_tag_selection, print_compile_summary,
)


def _effective_selection(notebook_path, only, exclude, drop_past_sunset, tags=None):
    """(only, exclude) to actually compile with -- the caller's own
    --only/--exclude, narrowed by apply_tag_selection when --tag is given
    and then adjusted by apply_drop_past_sunset when --drop-past-sunset is
    on, the same order `compile`/`deploy`'s own --tag/--drop-past-sunset
    handling already applies them in (cli.py).

    Both are re-read from the notebook on every call, not resolved once
    at `serve`/`watch` startup: a long-running session can cross a
    function's sunset date (apply_drop_past_sunset's own reason for this
    already), and a save can just as easily add, remove, or move a
    "# notebook-to-api: tag" directive -- resolving --tag only once would
    keep filtering by a tag mapping that's gone stale the moment a
    notebook author edits it, silently dropping or restoring the wrong
    endpoints on the very next recompile instead of matching what a
    fresh `compile --tag` would actually produce from the current file.
    """
    if tags:
        only, exclude = apply_tag_selection(notebook_path, tags, only, exclude)
    if not drop_past_sunset:
        return only, exclude
    return apply_drop_past_sunset(notebook_path, only, exclude)


def check_execution_limit_env(environ=None):
    """Raise ValueError, before anything is compiled or launched, when the
    NOTEBOOK_API_* isolation/limit settings in the environment could not start
    the compiled app.

    `serve` hands this process's environment to the uvicorn child unchanged, so
    the child sees exactly these values; but a bad combination used to surface
    only as an import traceback inside the child, on every hot reload. This
    applies the same check the generated app runs at import
    (backend/runtime/execution_limits.py) so the failure is immediate and clear.
    """
    from backend.runtime.execution_limits import (
        isolation_platform_problem, validate_execution_limits,
    )

    environ = os.environ if environ is None else environ

    def number(name):
        raw = str(environ.get(name, "")).strip()
        if not raw:
            return 0
        try:
            return float(raw)
        except ValueError:
            raise ValueError(f"{name} must be a finite number >= 0 (0 disables it), got {raw!r}") from None

    try:
        import resource  # noqa: F401
        rlimits = True
    except ImportError:
        rlimits = False
    processes = number("NOTEBOOK_API_ISOLATE_MAX_PROCESSES")
    validate_execution_limits(
        timeout_seconds=number("NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS"),
        memory_limit_mb=number("NOTEBOOK_API_ISOLATE_MEMORY_LIMIT_MB"),
        cpu_limit_seconds=number("NOTEBOOK_API_ISOLATE_CPU_LIMIT_SECONDS"),
        isolate=number("NOTEBOOK_API_ISOLATE_EXECUTION") > 0,
        rlimits_supported=rlimits,
        max_processes=int(processes) if processes == int(processes) else processes,
        isolation_problem=isolation_platform_problem(),
        max_file_mb=number("NOTEBOOK_API_ISOLATE_MAX_FILE_MB"),
        max_open_files=number("NOTEBOOK_API_ISOLATE_MAX_OPEN_FILES"),
    )


def run_on_change_hook(on_change):
    """Run `on_change` (a shell command string) via a real shell, letting
    its own stdout/stderr flow straight through to this process' own --
    the same "just let the child inherit our terminal, it's a foreground
    dev workflow" choice `deploy`'s own `docker build`/`docker push`
    subprocess calls already make, rather than capturing and re-printing
    it after the fact.

    Shared by serve_notebook/watch_notebook's own initial compile and
    NotebookChangeHandler's own every-recompile call, so a hook behaves
    identically (the same header/footer, the same "a failing hook is
    reported, never raised") regardless of which one triggered it.

    Never raises: a failing hook (a non-zero exit, or the command itself
    not existing at all) is reported to stdout, exactly like a failing
    compile already is, rather than crashing the whole `serve`/`watch`
    session over a check that's informational, not load-bearing --
    `serve`/`watch`'s entire reason to exist (a live, running dev server
    a developer keeps working against) doesn't stop just because the
    latest save happened to fail its own hook.

    shell=True (not shlex.split + shell=False) deliberately supports a
    caller passing more than one command chained with "&&"/"|" -- the
    exact kind of ad-hoc, one-off check this hook exists for (e.g.
    `--on-change "pytest -x && curl -f localhost:8000/health"`), the
    same tradeoff any other "run a shell command a caller supplies"
    dev-tool feature already accepts.
    """
    print(f"\n🪝 Running on-change hook: {on_change}")

    try:

        result = subprocess.run(on_change, shell=True)

    except Exception as e:

        print(f"🪝 On-change hook failed to start: {e}\n")
        return

    if result.returncode == 0:
        print("🪝 On-change hook succeeded.\n")
    else:
        print(f"🪝 On-change hook exited with code {result.returncode}.\n")


def _is_importable(name):
    """Whether `name` is available here. `name` is what requirements.txt lists, which for some libraries is the
    distribution ("scikit-learn") and not the module it is imported as ("sklearn")."""
    import importlib.metadata
    import importlib.util

    modules = [name, *(module for module, package in PYPI_PACKAGE_NAMES.items() if package == name)]
    for module in modules:
        try:
            if importlib.util.find_spec(module) is not None:
                return True
        except (ImportError, ValueError):
            pass
    try:
        importlib.metadata.distribution(name)
    except (importlib.metadata.PackageNotFoundError, ValueError):
        return False
    return True


def warn_missing_notebook_dependencies(notebook_path, output_dir):
    """Print a warning naming the libraries the notebook imports that this
    Python environment can't import, and return their names.

    `serve` runs the compiled app in this environment, so a notebook that
    imports pandas, with pandas not installed here, died inside uvicorn's
    import with a traceback while `serve` kept running as if healthy. Never
    raises: a notebook that can't be read is the compile's problem to report."""
    try:
        cells = extract_code_cells(load_notebook(notebook_path))
        modules = sorted(set(extract_third_party_imports(cells, notebook_path)))
    except Exception:
        return []
    missing = [name for name in modules if not _is_importable(name)]
    if missing:
        print(
            "\n⚠️  This Python environment can't import module(s) the notebook "
            f"uses: {', '.join(missing)}. The app will fail to start until they "
            "are installed: pip install -r "
            f"{Path(output_dir) / 'requirements.txt'}\n"
        )
    return missing


def warn_unset_notebook_env_vars(output_dir, environ=None):
    """Print a warning naming the environment variables the compiled
    notebook reads with no fallback (`os.environ["X"]`, or `os.getenv("X")`
    without a default) that aren't set in this shell, and return their names.

    `serve` runs the app in this process's environment, so a missing API key
    only showed up as a KeyError traceback from uvicorn's import (or as a
    silent None) after the compile had already reported success."""
    environ = os.environ if environ is None else environ
    missing = [
        entry["name"] for entry in read_notebook_env_vars(output_dir)
        if entry["required"] and not environ.get(entry["name"])
    ]
    if missing:
        print(
            "\n⚠️  The notebook reads environment variable(s) with no fallback "
            f"that aren't set in this shell: {', '.join(missing)}. The app will "
            "fail to start or get None until they are set (restart `serve` "
            "after exporting them).\n"
        )
    return missing


def _local_module_change(notebook_path, event_path):
    """The module/package name when `event_path` is a `.py` file beside the
    notebook that the notebook imports, or any `.py` file inside an imported
    local package, else None.

    Compiling copies such modules into the app (see find_local_modules), so
    editing one left the served app on the stale copy until the notebook
    itself happened to be saved. A notebook that can't be read or parsed yet
    (mid-save) is simply not a match.
    """
    if not event_path.endswith(".py"):
        return None

    module_path = Path(event_path).resolve()
    notebook_dir = Path(notebook_path).resolve().parent
    if notebook_dir not in module_path.parents:
        return None

    try:
        imports = {
            name
            for cell in extract_code_cells(load_notebook(notebook_path))
            for name in extract_imports_from_code(cell)
        }
    except Exception:
        return None

    local = find_local_modules(notebook_path, imports)
    for name, source in local.items():
        if not isinstance(source, Path):
            continue
        if source.is_file() and source.resolve() == module_path:
            return name
        if source.is_dir() and source.resolve() in module_path.parents:
            return name
    return None


def extra_watch_directories(notebook_path):
    """[(directory, recursive)] beyond the notebook's own directory that a
    compile copies files from: the subdirectories holding shipped data files
    and `%run` scripts (watched one level) and each imported local package
    (watched recursively). Computed once at startup; empty when the notebook
    can't be read."""
    notebook_dir = Path(notebook_path).resolve().parent
    try:
        cells = extract_code_cells(load_notebook(notebook_path))
        imports = {n for cell in cells for n in extract_imports_from_code(cell)}
        shipped = find_data_files(notebook_path, cells)
        local = find_local_modules(notebook_path, imports)
        siblings = sibling_notebooks(notebook_path, cells, strict=False).paths()
    except Exception:
        return []

    directories: dict[Any, Any] = {path.parent: False for path in siblings if path.parent != notebook_dir}
    for source in shipped.values():
        parent = source.resolve().parent
        if parent != notebook_dir:
            directories.setdefault(parent, False)
    for directory, recursive in _listed_directories(notebook_dir, cells):
        if directory != notebook_dir or recursive:
            directories[directory] = directories.get(directory, False) or recursive
    for source in local.values():
        if isinstance(source, Path) and source.is_dir():
            directories[source.resolve()] = True
    for env_file in dotenv_files(cells, notebook_path):
        parent = env_file.resolve().parent
        if parent != notebook_dir and parent.is_dir():
            directories.setdefault(parent, False)
    recursive_roots = [d for d, recursive in directories.items() if recursive]
    return sorted(
        (directory, recursive) for directory, recursive in directories.items()
        if not any(root in directory.parents for root in recursive_roots)
    )


def _listed_directories(notebook_dir, cells):
    """[(directory, recursive)] for the existing folders the notebook's
    top-level directory listings cover (`os.listdir("data")`,
    `glob.glob("imgs/**/*.png")`): the pattern's fixed leading part, watched
    recursively when the pattern descends with "**" or a wildcard folder --
    plus the folders a read names whole (`load_model("saved_model")`),
    always watched recursively. A
    file added there is shipped by the next compile, but only an event from
    a watched folder triggers one -- and an empty folder ships nothing, so
    the shipped-file parents alone never covered it."""
    found = []
    for hazard in _find_import_time_hazards(cells):
        if hazard["kind"] in ("file_read", "request_read") and "*" not in hazard["path"]:
            # A read naming a whole folder (`load_model("saved_model")`)
            # ships everything under it, so a file added anywhere inside --
            # or to it while still empty -- changes what the app ships.
            directory = (notebook_dir / hazard["path"]).resolve()
            inside = notebook_dir == directory or notebook_dir in directory.parents
            if inside and directory != notebook_dir and directory.is_dir():
                found.append((directory, True))
            continue
        # f-string reads like f"data/{city}.csv" ship their pattern's matches.
        if hazard["kind"] not in ("dir_read", "request_read", "file_read"):
            continue
        parts = Path(hazard["path"]).parts
        fixed = []
        for part in parts:
            if any(ch in part for ch in "*?["):
                break
            fixed.append(part)
        directory = (notebook_dir.joinpath(*fixed)).resolve()
        if notebook_dir != directory and notebook_dir not in directory.parents:
            continue
        if directory.is_dir():
            found.append((directory, len(parts) - len(fixed) > 1))
    return found


def _departed_data_file(notebook_path, output_dir, event_path):
    """The relative name when `event_path` -- just deleted or renamed away --
    is a data file the last compile shipped into `output_dir` (per its
    shipped-data manifest), else None. The deleted file's runtime copy is
    only removed by a compile, so without this the served app kept serving
    it until the notebook itself was saved."""
    notebook_dir = Path(notebook_path).resolve().parent
    path = Path(event_path).resolve()
    if notebook_dir not in path.parents or path.exists():
        return None
    manifest = Path(output_dir) / "runtime" / SHIPPED_DATA_MANIFEST
    try:
        shipped = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    relative = path.relative_to(notebook_dir).as_posix()
    return relative if isinstance(shipped, list) and relative in shipped else None


def _dotenv_change(notebook_path, event_path):
    """The relative name when `event_path` is a .env file the notebook
    loads (see dotenv_files), else None. Its variable names go into the
    compiled .env.example and docker-compose.yml, which only a recompile
    refreshes."""
    path = Path(event_path).resolve()
    notebook_dir = Path(notebook_path).resolve().parent
    try:
        cells = extract_code_cells(load_notebook(notebook_path))
        loaded = dotenv_files(notebook_path=notebook_path, code_cells=cells)
    except Exception:
        return None
    for candidate in loaded:
        if candidate.resolve() == path:
            try:
                return path.relative_to(notebook_dir).as_posix()
            except ValueError:
                return path.name
    return None


def _shipped_data_change(notebook_path, event_path):
    """The relative name when `event_path` is a data file or `%run` script
    beside the notebook that a compile copies into the app (see
    find_data_files), else None.

    The copy in the app's runtime directory is only refreshed by a compile,
    so editing `sales.csv` left the served app on the old data until the
    notebook itself was saved.
    """
    path = Path(event_path).resolve()
    notebook_dir = Path(notebook_path).resolve().parent
    if notebook_dir not in path.parents:
        return None

    try:
        cells = extract_code_cells(load_notebook(notebook_path))
        if path.suffix == ".ipynb":
            depends = path in sibling_notebooks(notebook_path, cells, strict=False).paths()
            return path.relative_to(notebook_dir).as_posix() if depends else None
        shipped = find_data_files(notebook_path, cells)
    except Exception:
        return None

    for relative, source in shipped.items():
        if source.resolve() == path:
            return relative
    return None


class NotebookChangeHandler(FileSystemEventHandler):
    """Watches for changes to the notebook and recompiles when modified.

    Reacts to on_modified (the file's own content is rewritten in place),
    and also on_created and on_moved. Many real-world notebook saves never
    touch the target path with an in-place write at all: they write a new
    temp file and then atomically rename it into place -- the exact same
    write-temp-then-os.replace pattern this project's own POST /api/upload
    endpoint uses (see resolve_upload_path/temp_path in
    backend/routes/upload.py), and one Jupyter's own save mechanism uses
    too, specifically to avoid ever leaving a half-written notebook on
    disk. That rename is delivered by watchdog as a FileMovedEvent (whose
    dest_path is the final notebook path, not src_path) or, on a polling
    fallback observer that can't correlate the two sides of a rename, as a
    separate FileCreatedEvent for the destination. Before this, neither
    was handled at all, so `serve`'s hot recompilation -- the entire
    point of running a live server instead of a plain `compile` -- simply
    never fired for those saves, silently, with no error to indicate
    anything had gone wrong.

    Also reacts to on_deleted, and to on_moved's *src_path* side (the
    notebook itself moving away from the watched path, as opposed to
    dest_path above, something else moving into it) -- both the same
    underlying "the notebook this server is supposed to be watching is no
    longer at that path" condition, just reached by a hard delete instead
    of a rename. Before this, neither was handled at all either: deleting
    or renaming away the notebook mid-`serve` session (e.g. `rm
    notebook.ipynb`, a git checkout/branch switch, an editor's "move to
    trash") printed nothing and raised nothing -- the live uvicorn
    subprocess just kept serving the last successfully compiled app
    forever, with zero indication its source had disappeared, the exact
    same "orphaned compile" state GET/DELETE /api/generated
    (routes/upload.py) already surface and let an operator act on
    dashboard-side, but with no equivalent signal at all on this, the
    CLI's own live-serving side. Recovery already works once this is
    reported: recreating a notebook at the watched path fires on_created,
    which _handle_possible_notebook_change (below) already treats as an
    ordinary change and recompiles from.
    """

    def __init__(
        self, notebook_path, output_dir, only=None, exclude=None,
        debounce_seconds=1.0, on_change=None, drop_past_sunset=False,
        tags=None,
    ):
        """debounce_seconds (default 1.0, previously hardcoded to exactly
        this value with no way to change it) is how long
        _handle_possible_notebook_change (below) waits after the last
        recompile before it will trigger another one. Too short a window
        for an editor that touches a notebook's file more than once per
        logical save (a temp-file-then-rename, followed by a separate
        metadata write, ...) previously had no way to be widened without
        editing this file; too long a window for a fast, direct
        os.replace-style save (the common case this default already
        covers) can now be shortened instead of paying the fixed 1s tax
        on every edit-recompile cycle.

        on_change: An optional shell command (a string, run via a real
        shell -- see run_on_change_hook below) to run after every
        *successful* recompile this handler triggers. Before this, the
        only feedback a live `serve`/`watch` session gave after a save
        was print_compile_summary's own static report of what got
        compiled -- there was no way to also run something that actually
        exercises the freshly compiled app (a test suite, a curl smoke
        check, a linter) without leaving `serve`/`watch` running in one
        terminal and manually re-running that command in another, by
        hand, after every single save.
        """
        self.notebook_path = notebook_path
        self.output_dir = output_dir
        self.only = only
        self.exclude = exclude
        # Re-evaluated on every recompile (see _effective_selection), not
        # once at startup: a long-running serve/watch session can cross a
        # function's sunset date, and a save can add or move one.
        self.drop_past_sunset = drop_past_sunset
        # Also re-evaluated on every recompile, for the identical reason
        # -- see _effective_selection's own docstring.
        self.tags = tags
        self.debounce_seconds = debounce_seconds
        self.on_change = on_change
        self.last_compile_time = time.time()
        # A change that lands inside the debounce window is not dropped: one
        # trailing recompile is scheduled for when the window ends, and runs
        # against whatever the notebook holds *then*. The lock keeps that
        # timer thread and the watchdog thread from compiling at once.
        self._compile_lock = threading.Lock()
        self._pending_recompile = None

    def on_modified(self, event):
        self._handle_possible_notebook_change(event.src_path)

    def on_created(self, event):
        self._handle_possible_notebook_change(event.src_path)

    def on_moved(self, event):
        # dest_path is where the file ends up after the rename -- the path
        # that now matches notebook_path, if anything does. src_path (the
        # temp file's name) is irrelevant here for that check.
        self._handle_possible_notebook_change(event.dest_path)
        # src_path is where the file *used to be* -- if that's the
        # notebook being watched, it just moved away from the path this
        # handler watches, the same "no longer here" condition on_deleted
        # (below) reports for a hard delete instead of a rename.
        self._handle_possible_notebook_departure(event.src_path)
        if not event.src_path.endswith(".ipynb"):
            self._handle_possible_notebook_change(event.src_path)

    def on_deleted(self, event):
        self._handle_possible_notebook_departure(event.src_path)
        if not event.src_path.endswith(".ipynb"):
            # A shipped data file going away (see _departed_data_file).
            self._handle_possible_notebook_change(event.src_path)

    def _handle_possible_notebook_departure(self, event_path):
        # Only react to the notebook file itself disappearing from the
        # watched path -- Path.resolve() works fine here even though
        # event_path (and, on a hard delete, self.notebook_path too) no
        # longer exists on disk: with strict=False (the default), it
        # resolves symlinks/".."/"." as far as it can and appends the
        # rest unchanged, the same non-strict resolution
        # _handle_possible_notebook_change below already relies on.
        if event_path.endswith(".ipynb") and Path(event_path).resolve() == Path(self.notebook_path).resolve():
            print(
                f"\n⚠️  Notebook no longer found at {self.notebook_path} "
                "(deleted or moved). The API server keeps running the "
                "last successfully compiled version -- restore a "
                "notebook at this path to resume hot recompilation.\n"
            )

    def _handle_possible_notebook_change(self, event_path):
        reason = "Notebook changed"
        is_notebook = (
            event_path.endswith(".ipynb")
            and Path(event_path).resolve() == Path(self.notebook_path).resolve()
        )
        if not is_notebook:
            module_name = _local_module_change(self.notebook_path, event_path)
            if module_name is not None:
                reason = f"Local module '{module_name}' changed"
            else:
                data_name = _shipped_data_change(self.notebook_path, event_path)
                if data_name is not None:
                    reason = f"Data file '{data_name}' changed"
                else:
                    departed = _departed_data_file(self.notebook_path, self.output_dir, event_path)
                    if departed is not None:
                        reason = f"Data file '{departed}' removed"
                    else:
                        env_name = _dotenv_change(self.notebook_path, event_path)
                        if env_name is not None:
                            reason = f"Environment file '{env_name}' changed"

        if is_notebook or reason != "Notebook changed":
            current_time = time.time()
            if current_time - self.last_compile_time < self.debounce_seconds:
                remaining = self.debounce_seconds - (current_time - self.last_compile_time)
                # Dropping this event outright (as this used to) left the
                # server running the *previous* save's code until the author
                # happened to save again; schedule one recompile for when the
                # window closes instead, covering every edit made inside it.
                with self._compile_lock:
                    if self._pending_recompile is not None:
                        print(
                            "\n⏳ Notebook changed again -- the recompile already "
                            "scheduled will pick this edit up."
                        )
                        return
                    print(
                        f"\n⏳ Notebook changed within {self.debounce_seconds}s of "
                        f"the last recompile -- recompiling in {remaining:.1f}s."
                    )
                    timer = threading.Timer(remaining, self._run_pending_recompile, args=(reason,))
                    timer.daemon = True
                    self._pending_recompile = timer
                    timer.start()
                return

            self._recompile(reason)

    def _run_pending_recompile(self, reason="Notebook changed"):
        with self._compile_lock:
            self._pending_recompile = None
        self._recompile(reason)

    def _recompile(self, reason="Notebook changed"):
        with self._compile_lock:
            self.last_compile_time = time.time()

            print(f"\n🔄 {reason}. Recompiling API...")

            try:
                only, exclude = _effective_selection(
                    self.notebook_path, self.only, self.exclude,
                    self.drop_past_sunset, tags=self.tags,
                )
                compile_notebook(
                    self.notebook_path, self.output_dir,
                    only=only, exclude=exclude,
                )
                print("✅ Recompilation complete.")
                print_compile_summary(
                    self.notebook_path, self.output_dir,
                    only=only, exclude=exclude,
                )
                if self.on_change:
                    run_on_change_hook(self.on_change)
            except Exception as e:
                print(f"❌ Compilation error: {e}\n")


DEFAULT_DEV_API_KEY = "notebook-to-api-dev-key"  # the generated app's public built-in key


def _has_configured_api_key(environ):
    """True when NOTEBOOK_API_KEY holds at least one real key: not blank, not only commas and
    spaces, and not the public built-in default."""
    keys = [part.strip() for part in environ.get("NOTEBOOK_API_KEY", "").split(",")]
    return any(key and key != DEFAULT_DEV_API_KEY for key in keys)


def _is_loopback_host(host):
    name = str(host).strip().strip("[]")
    if name.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def resolve_bind_host(host=None, environ=None):
    """The interface `serve` binds to. With no explicit host: every interface only when a real
    NOTEBOOK_API_KEY is configured, otherwise 127.0.0.1, because the built-in default key is
    public. An explicit non-loopback host without a real key is refused, never silently
    downgraded; an explicit loopback host is always allowed."""
    environ = os.environ if environ is None else environ
    configured = _has_configured_api_key(environ)
    if host is None:
        return "0.0.0.0" if configured else "127.0.0.1"
    if configured or _is_loopback_host(host):
        return host
    raise ValueError(
        f"Refusing to serve on {str(host)!r} without an API key: the generated app would accept "
        "the public built-in key from any machine that can reach it. Set NOTEBOOK_API_KEY to a "
        "secret value, or use --host 127.0.0.1."
    )


def _kill_leftover_session(pid):
    """End what is left of the server's process group once uvicorn itself is gone (the server its reloader started, had the
    reloader been killed), so nothing keeps the port."""
    if isinstance(pid, int) and pid > 1 and hasattr(os, "killpg"):
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def serve_notebook(
    notebook_path, output_dir="generated", port=8000, host=None,
    only=None, exclude=None, debounce_seconds=1.0, on_change=None, drop_past_sunset=False,
    tags=None,
):
    """
    Serve a notebook as a live API with hot recompilation.

    Watches the notebook for changes and automatically recompiles and
    hot-reloads the API server.

    Args:
        notebook_path: Path to the notebook file
        output_dir: Output directory for generated API (default: "generated")
        port: Port to run the API server on (default: 8000). Configurable
            so more than one notebook can be served at once -- the port
            was previously hardcoded, making that impossible without
            editing this file.
        host: Interface the API server binds to (default: "0.0.0.0" when NOTEBOOK_API_KEY is set to a
            real key, otherwise "127.0.0.1"; see resolve_bind_host).
            Previously hardcoded to "0.0.0.0" with no way to override it
            -- unlike the dashboard API server, whose bind host is
            configurable via NOTEBOOK_API_DASHBOARD_HOST for the exact
            same reason (see dashboard_host() in backend/dashboard.py):
            binding every interface is the right default for most local
            dev use, but not for a developer who wants this dev server
            reachable only from localhost (e.g. 127.0.0.1), not the whole
            LAN, without editing this file to find out that was even
            possible.
        only: Comma-free list of function names to expose as endpoints,
            excluding every other one -- the same --only compile_notebook
            already accepts. Previously unavailable here at all: `compile`
            and `deploy` could already restrict which functions become
            endpoints, but `serve` (and `watch`, below) had no equivalent,
            recompiling every function into an endpoint on every save
            with no way to iterate on just a subset -- e.g. to keep a
            slow or still-broken function's own endpoint out of a live
            dev server without deleting it from the notebook outright.
        exclude: The complementary --exclude compile_notebook already
            accepts -- every function except the named ones. Mutually
            exclusive with `only` (see _filter_functions_by_name,
            backend/compiler.py).
        debounce_seconds: How long NotebookChangeHandler waits after the
            last recompile before triggering another one (default 1.0)
            -- see its own docstring for why this is configurable.
        on_change: An optional shell command run (via run_on_change_hook
            above) after the initial compile and after every subsequent
            successful recompile -- see NotebookChangeHandler's own
            docstring for exactly what this is for and why it didn't
            exist before.
        tags: Comma-free list of OpenAPI tags (see apply_tag_selection,
            backend/inspector.py) -- only functions tagged with one of
            these become endpoints, combined with `only`/`exclude` the
            same way `compile --tag`'s already does. Previously
            unavailable here at all, unlike `compile`/`deploy`/
            `curl-preview`/`postman-preview`, which already let a caller
            narrow to just the endpoints carrying a given tag (e.g.
            iterating on just a notebook's "Inference" endpoints without
            also recompiling its "Training" ones on every save) -- `serve`
            and `watch` (below) had no equivalent, and re-resolved on
            every recompile exactly like `drop_past_sunset` already is
            (see _effective_selection's own docstring for why).
    """

    host_defaulted = host is None
    host = resolve_bind_host(host)
    check_execution_limit_env()

    # Initial compilation
    print("📝 Initial compilation...")
    initial_only, initial_exclude = _effective_selection(
        notebook_path, only, exclude, drop_past_sunset, tags=tags,
    )
    compile_notebook(
        notebook_path, output_dir, only=initial_only, exclude=initial_exclude,
    )
    print("✅ Initial compilation complete.")
    print_compile_summary(
        notebook_path, output_dir, only=initial_only, exclude=initial_exclude,
    )
    warn_missing_notebook_dependencies(notebook_path, output_dir)
    warn_unset_notebook_env_vars(output_dir)
    if on_change:
        run_on_change_hook(on_change)

    # Set up file watcher
    observer = Observer()
    handler = NotebookChangeHandler(
        notebook_path, output_dir, only=only, exclude=exclude,
        debounce_seconds=debounce_seconds, on_change=on_change,
        drop_past_sunset=drop_past_sunset, tags=tags,
    )

    # Watch the directory containing the notebook
    notebook_dir = Path(notebook_path).parent.resolve()
    observer.schedule(handler, path=str(notebook_dir), recursive=False)
    for extra_dir, recursive in extra_watch_directories(notebook_path):
        observer.schedule(handler, path=str(extra_dir), recursive=recursive)
    observer.start()

    # "0.0.0.0" isn't itself a browsable address -- show "localhost" for
    # the common default (every interface, reachable via localhost too)
    # and the actual configured host otherwise, so a caller who bound to
    # a specific interface sees the address that will actually work.
    display_host = "localhost" if host_defaulted or host == "0.0.0.0" else host

    print("🚀 Starting API server with hot reload...\n")
    print(f"📍 API: http://{display_host}:{port}")
    print(f"📍 Docs: http://{display_host}:{port}/docs")
    print(f"📍 Watch: {Path(notebook_path).resolve()}\n")
    print("Press Ctrl+C to stop.\n")

    # Start Uvicorn server with reload
    package_name = package_name_for_output_dir(output_dir)
    if package_name != Path(output_dir).resolve().name:
        raise RuntimeError(
            f"This app was compiled with the fixed package name {package_name!r} (--deterministic), which uvicorn "
            f"can only import from a directory of that name. Serve it from a directory called {package_name!r}, "
            "or run it from its Docker image."
        )

    # package_name is only output_dir's *basename* (e.g. "built" for
    # --output subdir/built) -- "{package_name}.app:app" below is only
    # importable by a process whose own cwd has package_name as a direct
    # child. Without an explicit cwd here, this subprocess inherited
    # whatever directory `notebook-to-api serve` itself happened to be
    # invoked from, which only ever matched by coincidence for the
    # documented default (--output "generated", a direct child of the
    # typical invocation directory). Confirmed exploitable for anything
    # else: `serve nb.ipynb --output subdir/built` compiled cleanly (compile_notebook
    # doesn't care about cwd), but the uvicorn subprocess crashed
    # immediately with "ModuleNotFoundError: No module named 'built'" --
    # "built" was never a direct child of the invocation directory, only
    # of "subdir/". That raw crash then got mis-reported one layer up:
    # the poll() loop below (see its own comment) already detects *that*
    # the subprocess exited, but folds every cause into the same "a
    # common cause is another process already listening on that port"
    # RuntimeError, actively misleading for this one.
    #
    # Setting cwd to output_dir's own parent directory makes package_name
    # a direct child of it again, regardless of how many path segments
    # --output has or whether it's relative or absolute -- and is a
    # complete no-op for the documented default: Path("generated").resolve().parent
    # is exactly the original invocation directory, identical to the
    # previous unset-cwd behavior.
    #
    # --reload-dir is a separate fix, for a distinct problem: uvicorn's
    # own --reload watcher, when no --reload-dir is given, defaults to
    # watching `Path.cwd()` recursively (confirmed against the installed
    # uvicorn's own Config.__init__: reload_dirs falls back to
    # [Path.cwd()] whenever it ends up empty) -- and cwd here is
    # output_dir's *parent*, not output_dir itself, since that's what the
    # import-resolution fix just above needs it to be. Without this,
    # `serve`'s uvicorn subprocess watched the *entire* invocation
    # directory tree for the documented default (--output "generated",
    # whose parent is the project root) -- every unrelated file in the
    # project, not just the compiled app -- triggering a spurious restart
    # on a totally unrelated edit (e.g. a test file, a doc, anything under
    # the same tree) and paying the filesystem-watch cost of a
    # potentially large, unrelated directory tree for no benefit. The
    # notebook-source watcher (NotebookChangeHandler's own Observer,
    # scheduled on just notebook_dir above) was already correctly scoped
    # this way; uvicorn's own reload watcher had no equivalent scoping
    # until now. Explicitly pointing it at output_dir itself (resolved,
    # independent of cwd) narrows it to exactly the compiled app's own
    # files, regardless of how many path segments --output has.
    # The app's OpenAPI "servers" entry (what Swagger UI's "Try it out" sends
    # requests to) defaults to http://localhost:8000, so `serve --port 9000`
    # showed /docs whose every "Try it out" call went to the wrong port. Point
    # it at the port actually served, unless the user set it themselves.
    server_env = dict(os.environ)
    if not server_env.get("NOTEBOOK_API_PUBLIC_URL"):
        public_host = "localhost" if host_defaulted or str(host) in ("", "0.0.0.0", "::") else str(host)
        if ":" in public_host:
            public_host = f"[{public_host}]"
        server_env["NOTEBOOK_API_PUBLIC_URL"] = f"http://{public_host}:{port}"

    server_process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            f"{package_name}.app:app",
            "--reload",
            "--reload-dir",
            str(Path(output_dir).resolve()),
            "--host",
            str(host),
            "--port",
            str(port),
        ],
        cwd=str(Path(output_dir).resolve().parent),
        env=server_env,
        # Its own session, so that Ctrl+C in the terminal reaches only this process, which then stops the server in order.
        # uvicorn's reloader otherwise died at a second Ctrl+C with a traceback and left the server it had started running.
        start_new_session=True,
    )

    # Only Ctrl+C (SIGINT -> KeyboardInterrupt) reached the shutdown path
    # below. `docker stop`, systemd, `kill` and CI timeouts send SIGTERM,
    # whose default action ends this process on the spot -- leaving the
    # uvicorn child orphaned and still holding the port, so the next
    # `serve` died with "address already in use". Route SIGTERM through the
    # same graceful shutdown. Signal handlers can only be installed from the
    # main thread, so skip it elsewhere.
    previous_sigterm = previous_sigint = previous_sighup = None
    if threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGTERM"):

        def _raise_keyboard_interrupt(signum, frame):
            raise KeyboardInterrupt

        previous_sigterm = signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)
        if hasattr(signal, "SIGHUP") and signal.getsignal(signal.SIGHUP) == signal.SIG_DFL:  # the terminal was closed; nohup ignores it
            previous_sighup = signal.signal(signal.SIGHUP, _raise_keyboard_interrupt)

    try:
        while True:

            # subprocess.Popen doesn't raise or notify anything when the
            # process it started exits on its own -- without polling it
            # here, a uvicorn that dies immediately (most commonly:
            # another process already has `port` bound) left this loop
            # sleeping forever, looking like a healthy running server with
            # no indication anything had gone wrong, until the user
            # eventually gave up and hit Ctrl+C themselves.
            exit_code = server_process.poll()

            if exit_code is not None:

                observer.stop()
                observer.join()

                raise RuntimeError(
                    f"The API server exited unexpectedly (exit code "
                    f"{exit_code}) while serving on port {port}. Check the "
                    "output above for the underlying error -- a common "
                    "cause is another process already listening on that "
                    "port."
                )

            time.sleep(1)

    except KeyboardInterrupt:
        # A second Ctrl+C, an ordinary impatient habit, interrupted this very block and ended in a traceback, possibly
        # before the server was stopped. The wait below is bounded, so there is nothing left to interrupt.
        if threading.current_thread() is threading.main_thread():
            previous_sigint = signal.signal(signal.SIGINT, signal.SIG_IGN)
        print("\n\n🛑 Shutting down...")
        observer.stop()
        server_process.terminate()

        try:

            server_process.wait(timeout=5)

        except subprocess.TimeoutExpired:

            # terminate() sends SIGTERM once, with no escalation -- a
            # child uvicorn that doesn't exit within 5s (an in-flight
            # long-running request, a slow debugger attach, a loaded
            # system, or a process that simply ignores SIGTERM) left this
            # wait() raising TimeoutExpired unhandled, which propagated
            # straight out of Ctrl+C's own documented graceful-shutdown
            # path -- the one mechanism `serve --help` tells a user to
            # rely on -- as a raw traceback instead of the "✅ Server
            # stopped." this block already prints for the common case.
            # Worse, observer.join() below (guaranteeing the notebook-
            # watcher thread has actually stopped, not just been asked
            # to) never ran either, since it sits after this whole
            # try/except, unreached by an exception escaping this block --
            # leaving the uvicorn subprocess potentially still running,
            # orphaned, after the CLI process itself had already crashed.
            # SIGKILL (unlike SIGTERM) can't be ignored or delayed by the
            # target process, so the unconditional wait() right after it
            # is bounded in practice, the same escalation any real
            # process supervisor (systemd, Docker, ...) already applies
            # after a SIGTERM grace period expires.
            print(
                "⚠️  API server did not stop within 5s after SIGTERM -- "
                "forcing it to stop.\n"
            )
            server_process.kill()
            server_process.wait()

        _kill_leftover_session(server_process.pid)
        print("✅ Server stopped.\n")

    finally:
        for number, previous in (("SIGTERM", previous_sigterm), ("SIGINT", previous_sigint), ("SIGHUP", previous_sighup)):
            if previous is not None:
                signal.signal(getattr(signal, number), previous)

    observer.join()


def watch_notebook(
    notebook_path, output_dir="generated", only=None, exclude=None,
    debounce_seconds=1.0, on_change=None, drop_past_sunset=False,
    tags=None,
):
    """Compile a notebook once, then keep recompiling it on every save --
    without also starting a live API server the way `serve` does.

    serve_notebook (above) already does the "compile once, then recompile
    on every change" half of this as part of running a live dev server,
    reusing the exact same NotebookChangeHandler and Observer -- but a
    developer who only wants fast recompile-on-save feedback while
    iterating on a notebook (confirming each change still compiles
    cleanly, or just watching print_compile_summary's output evolve as
    they edit) had no way to get that without also standing up and
    holding open a uvicorn subprocess bound to a port, which `serve`
    requires whether or not anything is actually calling the API in the
    meantime -- a real cost in a container/CI sandbox with no spare port,
    or simply an extra background process a developer has to remember to
    kill afterward for a workflow that never needed one running at all.

    Args:
        notebook_path: Path to the notebook file.
        output_dir: Output directory for the generated API (default:
            "generated"), same as compile_notebook/serve_notebook.
        only: Same --only compile_notebook/serve_notebook already accept
            -- see serve_notebook's own docstring for why this was
            missing here too before now.
        exclude: Same --exclude compile_notebook/serve_notebook already
            accept. Mutually exclusive with `only`.
        debounce_seconds: Same debounce_seconds serve_notebook already
            accepts -- see NotebookChangeHandler's own docstring.
        on_change: Same on_change serve_notebook already accepts -- see
            NotebookChangeHandler's own docstring for exactly what this
            runs and when.
        tags: Same --tag serve_notebook already accepts -- see its own
            docstring for why this was missing here too before now.
    """

    print("📝 Initial compilation...")
    initial_only, initial_exclude = _effective_selection(
        notebook_path, only, exclude, drop_past_sunset, tags=tags,
    )
    compile_notebook(
        notebook_path, output_dir, only=initial_only, exclude=initial_exclude,
    )
    print("✅ Initial compilation complete.")
    print_compile_summary(
        notebook_path, output_dir, only=initial_only, exclude=initial_exclude,
    )
    if on_change:
        run_on_change_hook(on_change)

    observer = Observer()
    handler = NotebookChangeHandler(
        notebook_path, output_dir, only=only, exclude=exclude,
        debounce_seconds=debounce_seconds, on_change=on_change,
        drop_past_sunset=drop_past_sunset, tags=tags,
    )

    notebook_dir = Path(notebook_path).parent.resolve()
    observer.schedule(handler, path=str(notebook_dir), recursive=False)
    for extra_dir, recursive in extra_watch_directories(notebook_path):
        observer.schedule(handler, path=str(extra_dir), recursive=recursive)
    observer.start()

    print(f"\n👀 Watching {Path(notebook_path).resolve()} for changes.")
    print("Press Ctrl+C to stop.\n")

    try:

        while True:
            time.sleep(1)

    except KeyboardInterrupt:
        print("\n\n🛑 Stopping watch...")
        observer.stop()

    observer.join()
    print("✅ Watch stopped.\n")
