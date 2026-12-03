import importlib
import json
import re
import sys
from pathlib import Path

_YAML_RESERVED_WORDS = {"true", "false", "null", "~", "yes", "no", "on", "off"}

# YAML 1.1's own implicit-typing resolvers (the ones PyYAML's
# SafeLoader -- and, in practice, most other YAML 1.1 parsers a
# generated openapi.yaml might actually be read by, per this module's
# own docstring: "Swagger UI configs, API gateways, codegen" -- apply to
# any unquoted scalar). _needs_yaml_quoting below already catches a
# plain number ("42", "3.14") resolving to int/float instead of the
# string this tool actually means; these two catch the identical class
# of silent type change for a date/timestamp-looking string and a
# sexagesimal ("H:MM:SS"-shaped) one. Confirmed exploitable before this:
# an example payload value of "2024-01-01" (a wholly ordinary value for
# a notebook parameter typed as a date) round-tripped through
# yaml.safe_load as datetime.date(2024, 1, 1), and "12:30:00" as the
# sexagesimal int 45000 -- neither the string this tool's own JSON
# export (openapi.json, unaffected -- JSON has no such implicit typing)
# already reports for the identical value.
#
# Deliberately not a byte-for-byte reproduction of PyYAML's own resolver
# regexes (yaml/resolver.py) -- just the realistic subset an OpenAPI
# example/default value could plausibly be: a plain date, a full
# ISO 8601 timestamp (space or "T" separated, optional fractional
# seconds, optional "Z"/±HH:MM offset), and a colon-separated digit
# group (PyYAML's own sexagesimal int/float resolver, unrelated to
# real-world timestamps but just as silently misinterpreted).
_YAML_TIMESTAMP_RE = re.compile(
    r"^[0-9]{4}-[0-9][0-9]-[0-9][0-9]$"
    r"|^[0-9]{4}-[0-9][0-9]?-[0-9][0-9]?"
    r"(?:[Tt]|[ \t]+)[0-9][0-9]?:[0-9][0-9]:[0-9][0-9](?:\.[0-9]*)?"
    r"(?:[ \t]*(?:Z|[-+][0-9][0-9]?(?::[0-9][0-9])?))?$"
)
_YAML_SEXAGESIMAL_RE = re.compile(r"^[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+(?:\.[0-9_]*)?$")

# PyYAML's own tag:yaml.org,2002:float resolver (yaml/resolver.py) also
# matches a dot-prefixed inf/nan -- "[-+]?\.(?:inf|Inf|INF)" for inf,
# "\.(?:nan|NaN|NAN)" for nan (nan, unlike inf, never takes a sign --
# PyYAML genuinely leaves "-.nan"/"+.nan" as plain strings, confirmed
# against a real yaml.safe_load) -- and its own tag:yaml.org,2002:int
# resolver matches a "0x"/"0b"-prefixed hex/binary int
# ("[-+]?0x[0-9a-fA-F_]+", "[-+]?0b[0-1_]+" -- lowercase prefix only;
# "0X"/"0B" are left as plain strings by PyYAML itself, confirmed the
# same way). Neither is caught by _needs_yaml_quoting's own float(text)
# fallback below -- confirmed exploitable: float(".inf") and
# float("0x1A") both raise ValueError in real Python, so a string
# example/default value shaped like either previously round-tripped
# through yaml.safe_load as inf/26 instead of the string this tool's own
# JSON export (openapi.json, unaffected) already reports for the
# identical value -- the same silent-type-change bug class
# _YAML_TIMESTAMP_RE/_YAML_SEXAGESIMAL_RE above already exist to close.
_YAML_INF_NAN_RE = re.compile(r"^(?:[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$")
_YAML_HEX_OR_BINARY_RE = re.compile(r"^[-+]?0(?:x[0-9a-fA-F_]+|b[0-1_]+)$")


def _needs_yaml_quoting(text):
    if text == "" or text != text.strip():
        return True
    if text.lower() in _YAML_RESERVED_WORDS:
        return True
    # "=" is reserved on its own (YAML's "default value"/merge-key tag,
    # `tag:yaml.org,2002:value`) -- a bare "=" scalar raises a
    # ConstructorError on load rather than silently changing type like
    # the cases above, but the fix is identical: quote it.
    if text[0] in "!&*-?:,[]{}#|>'\"%@`=":
        return True
    if ": " in text or text.endswith(":") or " #" in text:
        return True
    if (
        _YAML_TIMESTAMP_RE.match(text) or _YAML_SEXAGESIMAL_RE.match(text)
        or _YAML_INF_NAN_RE.match(text) or _YAML_HEX_OR_BINARY_RE.match(text)
    ):
        return True
    # A plain (unquoted) YAML scalar cannot contain a literal newline,
    # carriage return, or tab without a block-scalar indicator ("|"/">")
    # or explicit quoting -- written out raw, an embedded newline here
    # doesn't get escaped, it becomes an actual line break in the file,
    # so whatever follows it reads as a new, keyless (invalid) entry
    # instead of a continuation of this scalar's value. Multi-line
    # content is entirely realistic here, not just a theoretical edge
    # case: a notebook parameter default like
    # `def f(text: str = "line1\nline2")` flows straight into this same
    # scalar's example value in the exported schema.
    if any(c in text for c in ("\n", "\r", "\t")):
        return True
    try:
        float(text)
        return True
    except ValueError:
        return False


def _yaml_scalar(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    # json.dumps produces a valid YAML double-quoted scalar (JSON string
    # syntax is a subset of YAML's), so it's reused here instead of
    # hand-rolling escaping for quotes/colons/backslashes.
    return json.dumps(text) if _needs_yaml_quoting(text) else text


def _to_yaml(value, indent=0):
    """A minimal, dependency-free YAML serializer for the plain dict/list/
    scalar data an OpenAPI schema (app.openapi()) is made of -- same
    technique already used by the export_service.py modules across
    backend/{ai,security,cluster,storage,observability}, but with scalar
    quoting so URLs and descriptions containing ':' (extremely common in
    an OpenAPI schema) don't produce invalid/ambiguous YAML.
    """
    pad = "  " * indent
    if isinstance(value, dict):
        if not value:
            return f"{pad}{{}}\n"
        lines = []
        for key, val in value.items():
            key_str = _yaml_scalar(key) if isinstance(key, str) else str(key)
            # An *empty* dict/list must still render as an inline "{}"/"[]"
            # mapping/sequence, not fall through to _yaml_scalar (which
            # would stringify it as the text "{}" -- a YAML string, not an
            # empty mapping). OpenAPI schemas are full of these (e.g. an
            # unconstrained `"schema": {}`), so this isn't an edge case.
            if isinstance(val, dict):
                if val:
                    lines.append(f"{pad}{key_str}:")
                    lines.append(_to_yaml(val, indent + 1).rstrip("\n"))
                else:
                    lines.append(f"{pad}{key_str}: {{}}")
            elif isinstance(val, list):
                if val:
                    lines.append(f"{pad}{key_str}:")
                    lines.append(_to_yaml(val, indent).rstrip("\n"))
                else:
                    lines.append(f"{pad}{key_str}: []")
            else:
                lines.append(f"{pad}{key_str}: {_yaml_scalar(val)}")
        return "\n".join(lines) + "\n"
    if isinstance(value, list):
        if not value:
            return f"{pad}[]\n"
        lines = []
        for item in value:
            if isinstance(item, dict) and item:
                item_lines = _to_yaml(item, indent + 1).rstrip("\n").split("\n")
                lines.append(f"{pad}- {item_lines[0].strip()}")
                lines.extend(item_lines[1:])
            elif isinstance(item, list) and item:
                item_lines = _to_yaml(item, indent + 1).rstrip("\n").split("\n")
                lines.append(f"{pad}- {item_lines[0].strip()}")
                lines.extend(item_lines[1:])
            elif isinstance(item, dict):
                lines.append(f"{pad}- {{}}")
            elif isinstance(item, list):
                lines.append(f"{pad}- []")
            else:
                lines.append(f"{pad}- {_yaml_scalar(item)}")
        return "\n".join(lines) + "\n"
    return f"{pad}{_yaml_scalar(value)}\n"


def missing_dependency_hint(exc, package_name, app_dir):
    """Text telling the user to install the notebook's dependencies when
    importing a compiled app failed with a ModuleNotFoundError for one of
    them (not for the app's own package, which is a wrong --app-dir). Empty
    string otherwise. The compiled app imports the notebook's own libraries
    (pandas, ...), which `pip install -r requirements.txt` for this tool
    does not install -- the bare "No module named 'pandas'" gave no hint."""
    missing = getattr(exc, "name", None)
    if not isinstance(exc, ModuleNotFoundError) or not missing:
        return ""
    if missing.split(".")[0] == package_name or app_dir is None:
        return ""
    requirements = Path(app_dir) / "requirements.txt"
    if not requirements.is_file():
        return ""
    return (
        f" -- the compiled app imports the notebook's own dependencies, which "
        f"aren't installed in this Python environment. Install them with: "
        f"pip install -r {requirements}"
    )


_SECRET_ENV_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|DASHBOARD", re.IGNORECASE)
_ISOLATED_SCRIPT = """
import importlib, importlib.util, json, sys
parent, package, out, isolation = sys.argv[1:5]
app_dir = sys.argv[5] if len(sys.argv) > 5 else ""
# Hide the service's own storage (key database, audit database, ...) before the notebook's code runs. The
# module is loaded by path so the child needs no import path into the service's packages; with
# NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN set, failing to hide stops the child before it imports anything.
spec = importlib.util.spec_from_file_location("_n2a_isolation", isolation)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
module.hide_protected_paths()
module.block_network()  # the notebook's import-time code gets no internet sockets either
sys.path.insert(0, parent)
import os
if app_dir and os.path.basename(os.path.abspath(app_dir)) != package:
    import importlib.machinery
    alias = importlib.machinery.ModuleSpec(package, None, is_package=True)
    alias.submodule_search_locations = [os.path.abspath(app_dir)]
    sys.modules[package] = importlib.util.module_from_spec(alias)
schema = importlib.import_module(package + ".app").app.openapi()
with open(out, "w", encoding="utf-8") as handle:
    json.dump(schema, handle)
"""


class OpenAPIBuildBusy(RuntimeError):
    """Every isolated-build slot is taken and none freed up in time (answer 503, retry later)."""


_BUILD_SLOTS = {}


def _build_slot(limit):
    import threading

    if limit not in _BUILD_SLOTS:
        _BUILD_SLOTS[limit] = threading.BoundedSemaphore(limit)
    return _BUILD_SLOTS[limit]


def _child_limits(memory_mb, cpu_seconds):
    """A preexec function applying resource limits in the child (POSIX only; None elsewhere)."""
    try:
        import resource
    except ImportError:
        return None
    if not memory_mb and not cpu_seconds:
        return None

    def apply():
        if memory_mb:
            resource.setrlimit(resource.RLIMIT_AS, (memory_mb * 1024 * 1024,) * 2)
        if cpu_seconds:
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 1))

    return apply


def isolated_openapi_schema(app_dir, package_name, timeout=None, max_bytes=None):
    """The compiled app's OpenAPI schema, built in a child process.

    Importing a compiled app runs the notebook's top-level code, so a server that handles uploaded
    notebooks must not do it in its own process: the child gets no stdin, an environment without
    secret-looking names, its own process group (killed and reaped on timeout) and bounded output.
    """
    import os

    timeout = float(os.getenv("NOTEBOOK_API_OPENAPI_TIMEOUT_SECONDS", "30")) if timeout is None else timeout
    max_bytes = int(os.getenv("NOTEBOOK_API_OPENAPI_MAX_BYTES", str(8 * 1024 * 1024))) if max_bytes is None else max_bytes
    app_path = Path(app_dir).resolve()
    if not (app_path / "app.py").is_file():
        raise ModuleNotFoundError(f"No compiled app found in {app_dir!r} (resolved {app_path})")
    environment = {k: v for k, v in os.environ.items() if not _SECRET_ENV_NAME.search(k)}
    # This child is itself confined (hidden storage, no network, limits) and exists to run the notebook's top-level
    # code, so the app must load it here rather than defer it to a per-call child.
    environment["NOTEBOOK_API_ISOLATE_EXECUTION"] = "0"
    # The child's environment has its credential-named variables removed, and those name some of the paths to
    # hide, so the parent resolves them and hands the child the absolute list.
    from backend.runtime import isolated_execution as isolation

    isolation.reserve_service_paths()
    hidden = [p for p in environment.get("NOTEBOOK_API_ISOLATE_HIDE_PATHS", "").split(os.pathsep) if p.strip()]
    environment["NOTEBOOK_API_ISOLATE_HIDE_PATHS"] = os.pathsep.join(hidden + isolation.protected_paths())

    def _number(name, default):
        try:
            return max(int(float(os.getenv(name, str(default)))), 0)
        except ValueError:
            return default

    # Bounded like the dashboard's other child processes: a few at a time, each with a CPU
    # limit and an optional memory limit, so a burst of previews cannot exhaust the host.
    slots = _number("NOTEBOOK_API_OPENAPI_MAX_CONCURRENT", 2) or 2
    memory_mb = _number("NOTEBOOK_API_OPENAPI_MEMORY_LIMIT_MB", 0)
    cpu_seconds = _number("NOTEBOOK_API_OPENAPI_CPU_LIMIT_SECONDS", 60)
    slot = _build_slot(slots)
    if not slot.acquire(timeout=timeout):
        raise OpenAPIBuildBusy(f"{slots} OpenAPI builds are already running; try again shortly")
    try:
        return _run_isolated(app_path, package_name, environment, timeout, max_bytes, _child_limits(memory_mb, cpu_seconds))
    finally:
        slot.release()


def _run_isolated(app_path, package_name, environment, timeout, max_bytes, preexec):
    import os
    import signal
    import subprocess
    import sys
    import tempfile

    from backend.runtime import isolated_execution

    isolation_file = isolated_execution.__file__
    with tempfile.TemporaryDirectory(prefix="n2a_openapi_") as scratch:
        out, err = Path(scratch) / "schema.json", Path(scratch) / "stderr.txt"
        with open(err, "wb") as err_file:
            process = subprocess.Popen(
                [sys.executable, "-c", _ISOLATED_SCRIPT, str(app_path.parent), package_name, str(out), isolation_file,
                 str(app_path) if __import__("backend.compiler", fromlist=["x"])._recorded_package_name(str(app_path)) == package_name else ""],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err_file,
                cwd=str(app_path.parent), env=environment, start_new_session=True,
                preexec_fn=preexec,
            )
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except OSError:
                    process.kill()
                process.wait()
                raise RuntimeError(f"Building the OpenAPI schema did not finish within {timeout:g} seconds; "
                                   "set NOTEBOOK_API_OPENAPI_TIMEOUT_SECONDS to allow longer") from None
            finally:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except OSError:
                    pass
        if process.returncode != 0:
            tail = err.read_bytes()[-1500:].decode("utf-8", "replace").strip().splitlines()
            raise RuntimeError("The compiled app failed to import: " + (tail[-1] if tail else f"exit status {process.returncode}"))
        if not out.is_file() or out.stat().st_size > max_bytes:
            raise RuntimeError(f"The OpenAPI schema is missing or larger than {max_bytes} bytes")
        return json.loads(out.read_text(encoding="utf-8"))


def _compile_time_schema(app_dir):
    """The openapi.json written at compile time in `app_dir` (marked x-generated-by), else None."""
    if not app_dir:
        return None
    try:
        document = json.loads((Path(app_dir) / "openapi.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    from backend.exporters.static_openapi import GENERATED_BY

    return document if isinstance(document, dict) and document.get("info", {}).get("x-generated-by") == GENERATED_BY else None


def export_openapi_schema(output_path="generated/openapi.json", package_name="generated", format="json", app_dir=None, isolated=False):
    """Export the FastAPI OpenAPI schema to a JSON or YAML file.

    Parameters
    ----------
    output_path: str, optional
        Destination path for the OpenAPI schema file. Defaults to
        ``generated/openapi.json``.
    package_name: str, optional
        The package the compiled app was written to (see
        backend.compiler.package_name_for_output_dir). Must match
        whatever --output directory was used to compile the notebook, or
        this silently imports whatever "generated.app" *does* happen to
        already be importable elsewhere on sys.path -- confirmed: with a
        custom --output, this previously exported the schema for a stale,
        unrelated, already-imported app instead of the one just compiled.

        Imported dynamically (not at module load time) both so a custom
        package_name can be honored, and to preserve the existing lazy-
        import behavior this module already relied on (see the comment in
        cli.py about not re-executing a compiled notebook's top-level
        code as a side effect of unrelated commands).
    format: str, optional
        Either "json" (default) or "yaml". YAML is the format most
        OpenAPI tooling (Swagger UI configs, API gateways, codegen)
        actually expects; JSON-only export was the only option before.
    app_dir: str, optional
        The directory the app was compiled into. Its parent is put on
        sys.path for the import (and removed again), so an --app-dir
        outside the current working directory -- ../build, /srv/apps/nb --
        imports instead of failing with "No module named '<package>'".
    """
    if isolated:
        schema = isolated_openapi_schema(app_dir or package_name, package_name)
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as f:
            if format == "yaml":
                f.write(_to_yaml(schema))
            else:
                json.dump(schema, f, indent=2)
        print(f"OpenAPI schema written to {output_path}")
        return

    if app_dir and not (Path(app_dir) / "app.py").is_file():
        raise FileNotFoundError(
            f"No compiled app found in '{app_dir}' (no app.py there). Compile "
            f"a notebook into it first (`compile <notebook.ipynb> --output "
            f"{app_dir}`) or point --app-dir at the directory you compiled into."
        )

    parent_dir = str(Path(app_dir).resolve().parent) if app_dir else None
    path_added = parent_dir is not None and parent_dir not in sys.path

    if path_added:
        sys.path.insert(0, parent_dir)

    try:
        if app_dir:
            from backend.compiler import ensure_package_alias

            ensure_package_alias(package_name, app_dir)
        module = importlib.import_module(f"{package_name}.app")
        schema = module.app.openapi()
    except ModuleNotFoundError as exc:
        hint = missing_dependency_hint(exc, package_name, app_dir)
        if not hint:
            raise
        stored = _compile_time_schema(app_dir)
        if stored is not None:
            # The notebook's libraries are missing here, but compiling stored its contract: use that.
            Path(output_path).parent.mkdir(parents=True, exist_ok=True)
            with open(output_path, "w", encoding="utf-8") as f:
                f.write(_to_yaml(stored) if format == "yaml" else json.dumps(stored, indent=2))
            print(f"OpenAPI schema written to {output_path} from the compile-time contract "
                  f"(the notebook's libraries are not installed here, so the running app's own schema is unavailable).")
            return
        raise ModuleNotFoundError(f"{exc}{hint}", name=exc.name) from exc
    except KeyError as exc:
        # Importing the app runs the notebook's top-level code, so a required
        # `os.environ["X"]` that is not set here ends as a bare traceback
        # ending "KeyError: 'X'", saying nothing about what to do.
        from backend.compiler import read_notebook_env_vars

        name = exc.args[0] if exc.args else None
        required = [
            entry["name"] for entry in read_notebook_env_vars(app_dir or package_name)
            if entry["required"]
        ]
        if name not in required:
            raise
        raise RuntimeError(
            f"Importing the compiled app failed: the notebook requires the "
            f"environment variable {name}, which is not set. Set it (for "
            f"example `export {name}=...`) and run the export again. Required "
            f"variables: {', '.join(required)}."
        ) from exc
    finally:
        if path_added:
            sys.path.remove(parent_dir)

    Path(output_path).parent.mkdir(parents=True, exist_ok=True)

    with open(output_path, "w", encoding="utf-8") as f:
        if format == "yaml":
            f.write(_to_yaml(schema))
        else:
            json.dump(schema, f, indent=2)

    print(f"OpenAPI schema written to {output_path}")
