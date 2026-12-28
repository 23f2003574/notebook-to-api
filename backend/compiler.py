import ast

from backend import compile_cancellation
import datetime
import fnmatch
import functools
import contextlib
import copy
import contextvars
import hashlib
import importlib.metadata
import io
import json
import keyword
import os
import re
import shlex
import shutil
import tempfile
import sys
import pathlib
import threading
import time
import tokenize
import warnings
from typing import Any

from pathlib import Path

# sys.stdlib_module_names (Python 3.10+) is the authoritative list of
# standard-library module names. The previous hand-picked set of 12 names
# missed the vast majority of the standard library (asyncio, random,
# logging, subprocess, csv, sqlite3, uuid, hashlib, threading, ...), so any
# notebook using one of them got that name written into requirements.txt
# as if it were a third-party PyPI package. That's not just noise: PyPI
# has real (unofficial, unrelated) packages published under some stdlib
# names -- e.g. `pip install asyncio` installs a bogus package that
# shadows the built-in module -- so this could actively break the
# generated app rather than just add a redundant line.
STANDARD_LIBS = set(sys.stdlib_module_names)

# This tool's own top-level package name -- derived from __name__ (this
# module's own fully-qualified name is "backend.compiler") rather than
# hardcoded, so it can't drift if this package is ever renamed. Used by
# package_name_for_output_dir's own-package collision check below.
THIS_TOOLS_OWN_PACKAGE_NAME = __name__.partition(".")[0]

# This tool's own version -- previously duplicated as two independent
# "0.1.0" string literals (backend/dashboard.py's own FastAPI(version=...)
# and its GET / root endpoint's own "version" field), with nothing
# enforcing they'd ever be bumped together, and no way for the CLI to
# report its own version at all (no --version flag existed, and
# backend/cli.py deliberately never imports from backend.dashboard --
# doing so would drag in that module's own FastAPI app and every
# unrelated subsystem router it mounts, just for a version string).
# backend/compiler.py is the one lightweight module both already import
# from at module level, so this is the one place a caller on either side
# reads it from -- bump this single constant and both dashboard.py's
# responses and the CLI's own --version follow automatically, with no way
# for them to drift out of sync with each other again.
NOTEBOOK_TO_API_VERSION = "0.1.0"

# Ensure project root is in sys.path for proper imports
PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]

if str(PROJECT_ROOT) not in sys.path:
    sys.path.append(str(PROJECT_ROOT))

from backend.sibling_notebooks import (
    RUN_DIRECTORY,
    RUN_NOTEBOOK_HELPER,
    attributed_cells,
    replace_run_magics,
    run_targets,
    shipped_name,
    sibling_notebooks,
)
from backend.parser.notebook_parser import (
    load_notebook,
    extract_code_cells
)

from backend.parser.ast_parser import (
    bound_callable_functions,
    extract_functions_from_code,
    extract_imports_from_code,
    is_parseable_python,
    deduplicate_functions_by_name,
    names_rebound_to_literals,
)

from backend.generator.api_generator import (
    _deprecation_sunset_date,
    GENERATED_APP_ENV_VARS,
    generate_fastapi_code,
    write_generated_api
)

from backend.generator.docker_generator import (
    generate_dockerfile,
    generate_dockerignore,
    generate_gitignore,
    generate_docker_compose,
    generate_env_example,
    generate_readme
)

from backend.generator.kubernetes_generator import (
    generate_kubernetes_manifest,
)


@functools.lru_cache(maxsize=1)
def _installed_packages_distributions():
    """Cached importlib.metadata.packages_distributions() result: a map of
    top-level import name -> list of distribution names that provide it,
    for every distribution installed in the interpreter compiling this
    notebook (e.g. "cv2" -> ["opencv-python"], "fastapi" -> ["fastapi"]).

    Reads each installed distribution's own metadata (effectively its
    top_level.txt) rather than searching sys.path for anything that
    merely happens to be importable right now -- unlike
    importlib.util.find_spec, it can't pick up a local directory that
    just looks like a package. That distinction matters here specifically
    because this tool's own previous output directories (e.g.
    "generated", "test_generated") are exactly that: real, on-disk Python
    packages sitting in this project's own directory tree the moment
    they've been compiled once. Using find_spec instead would have made
    this tool's own documented default, `--output generated`, start
    failing the very next time it ran (see
    _installed_third_party_package_names below, built from this same
    call).

    Cached (this scan costs ~100ms and re-reads every installed
    distribution's metadata each time) since the set of installed
    packages doesn't change over the lifetime of a single compiling
    process -- the CLI's compile/serve/deploy commands each run once per
    process anyway, and the dashboard's compile-on-every-request path
    would otherwise re-pay this cost on every single POST /api/compile.
    Kept as its own function (rather than having each caller below call
    importlib.metadata.packages_distributions() directly) so the
    underlying scan only ever runs once per process no matter how many of
    them need it.
    """
    return importlib.metadata.packages_distributions()


def _installed_third_party_package_names():
    """Top-level import names of every distribution installed in the
    interpreter compiling this notebook (e.g. "fastapi", "numpy",
    "pandas", ...), used by package_name_for_output_dir's collision check
    below.
    """
    return frozenset(_installed_packages_distributions().keys())


# Import names whose PyPI distribution has a *different* name, for when the
# compiling host doesn't have the package installed to read that from (the
# usual case: a dashboard host compiling a data-science notebook whose
# libraries it never installed). Without this, `import sklearn` was written
# to requirements.txt as "sklearn" -- a deprecated stub that makes `pip
# install` fail outright -- and `import PIL`/`cv2`/`bs4`/`yaml` as names that
# don't exist on PyPI at all, failing every `docker build` for the notebook.
KNOWN_IMPORT_TO_DISTRIBUTION = {
    "sklearn": "scikit-learn",
    "skimage": "scikit-image",
    "PIL": "pillow",
    "cv2": "opencv-python",
    "bs4": "beautifulsoup4",
    "yaml": "PyYAML",
    "dotenv": "python-dotenv",
    "dateutil": "python-dateutil",
    "attr": "attrs",
    "jwt": "PyJWT",
    "IPython": "ipython",
    "Bio": "biopython",
    "fitz": "pymupdf",
    "docx": "python-docx",
    "pptx": "python-pptx",
    "git": "GitPython",
    "serial": "pyserial",
    "usb": "pyusb",
    "zmq": "pyzmq",
    # The bare import names below are not the PyPI projects people mean: there
    # is no "socketio"/"engineio"/"paho" at all, and "mysql" and "ffmpeg" are
    # unrelated packages, so a plain `pip install` failed or got the wrong code.
    "socketio": "python-socketio",
    "engineio": "python-engineio",
    "paho": "paho-mqtt",
    "mysql": "mysql-connector-python",
    "ffmpeg": "ffmpeg-python",
    # Likewise `import websocket` is websocket-client, `import cpuinfo` is
    # py-cpuinfo, `import xdg` is pyxdg and `import nmap` is python-nmap.
    "websocket": "websocket-client",
    "cpuinfo": "py-cpuinfo",
    "xdg": "pyxdg",
    "nmap": "python-nmap",
    "Crypto": "pycryptodome",
    "Cryptodome": "pycryptodomex",
    "nacl": "PyNaCl",
    "OpenSSL": "pyOpenSSL",
    "MySQLdb": "mysqlclient",
    "psycopg2": "psycopg2-binary",
    "magic": "python-magic",
    "umap": "umap-learn",
    "win32com": "pywin32",
    # Likewise `import pythoncom` (pywin32, like win32com above), `from past
    # import ...` (future), `import delta` (delta-spark), `import RPi.GPIO`
    # (RPi.GPIO), `import bluetooth` (pybluez), `import surprise`
    # (scikit-surprise) and `import fluidsynth` (pyfluidsynth).
    "pythoncom": "pywin32",
    "pywintypes": "pywin32",
    "past": "future",
    "delta": "delta-spark",
    "RPi": "RPi.GPIO",
    "bluetooth": "pybluez",
    "surprise": "scikit-surprise",
    "fluidsynth": "pyfluidsynth",
    "wx": "wxPython",
    "mpl_toolkits": "matplotlib",
    "pylab": "matplotlib",
    "tensorflow_datasets": "tensorflow-datasets",
    "jose": "python-jose",
    "slugify": "python-slugify",
    "github": "PyGithub",
    "googleapiclient": "google-api-python-client",
    "grpc": "grpcio",
    "pywt": "PyWavelets",
    "faiss": "faiss-cpu",
    # The import name is not the PyPI name: with no entry here the import
    # name itself went into requirements.txt, which either does not exist on
    # PyPI (absl, tabula, camelot, ...) or is an unrelated package (discord,
    # fpdf, igraph), so the generated app's image failed to build or ran the
    # wrong library.
    "absl": "absl-py",
    "discord": "discord.py",
    "tabula": "tabula-py",
    "camelot": "camelot-py",
    "fpdf": "fpdf2",
    "shapefile": "pyshp",
    "igraph": "python-igraph",
    "llama_cpp": "llama-cpp-python",
    "open_clip": "open-clip-torch",
    "spellchecker": "pyspellchecker",
    "memcache": "python-memcached",
    "vlc": "python-vlc",
    "tavily": "tavily-python",
    "sknetwork": "scikit-network",
    "weaviate": "weaviate-client",
    "osgeo": "GDAL",
    "ibis": "ibis-framework",
    "cassandra": "cassandra-driver",
    "corsheaders": "django-cors-headers",
    "kerastuner": "keras-tuner",
    "grpc_status": "grpcio-status",
    "grpc_tools": "grpcio-tools",
    "socks": "PySocks",
    "ruamel": "ruamel.yaml",
    "imblearn": "imbalanced-learn",
    "sksurv": "scikit-survival",
    # The import name is not the PyPI name: `import skbio` is scikit-bio,
    # `import cattr` is cattrs, the win32* modules all ship in pywin32, and
    # gitlab / newspaper / factory are python-gitlab / newspaper3k /
    # factory-boy. Left unmapped each became a requirements.txt line that
    # pip cannot resolve (or resolves to an unrelated project).
    "skbio": "scikit-bio",
    "cattr": "cattrs",
    "win32api": "pywin32",
    "win32con": "pywin32",
    "win32gui": "pywin32",
    "win32file": "pywin32",
    "win32process": "pywin32",
    "win32clipboard": "pywin32",
    "win32event": "pywin32",
    "win32service": "pywin32",
    "win32pipe": "pywin32",
    "gitlab": "python-gitlab",
    "newspaper": "newspaper3k",
    "factory": "factory-boy",
    "skvideo": "scikit-video",
    "cairo": "pycairo",
    "pkg_resources": "setuptools",
    "telegram": "python-telegram-bot",
    "dns": "dnspython",
    "speech_recognition": "SpeechRecognition",
    "ldap": "python-ldap",
    "skopt": "scikit-optimize",
    "bayes_opt": "bayesian-optimization",
    "skfuzzy": "scikit-fuzzy",
    "talib": "TA-Lib",
    "community": "python-louvain",
    "rest_framework": "djangorestframework",
    "kafka": "kafka-python",
    "snowflake": "snowflake-connector-python",
    "OpenGL": "PyOpenGL",
    "whisper": "openai-whisper",
    "Xlib": "python-xlib",
    "jenkins": "python-jenkins",
    "consul": "python-consul",
    "decouple": "python-decouple",
    "gi": "PyGObject",
    "enchant": "pyenchant",
    "pythonjsonlogger": "python-json-logger",
    "snappy": "python-snappy",
    "bson": "pymongo",
    "gridfs": "pymongo",
    "markdown_it": "markdown-it-py",
    "haiku": "dm-haiku",
    "vertexai": "google-cloud-aiplatform",
    # Modules removed from the standard library in Python 3.12 / 3.13. They
    # only reach this table when the compiling interpreter (and so the
    # Docker base image) no longer ships them; on older Pythons they are
    # stdlib and filtered out before here. Bare, they named unrelated or
    # nonexistent PyPI projects.
    "distutils": "setuptools",
    "imp": "zombie-imp",
    "asyncore": "standard-asyncore",
    "asynchat": "standard-asynchat",
    "smtpd": "standard-smtpd",
    "cgi": "legacy-cgi",
    "cgitb": "legacy-cgi",
    "aifc": "standard-aifc",
    "audioop": "standard-audioop",
    "chunk": "standard-chunk",
    "crypt": "standard-crypt",
    "imghdr": "standard-imghdr",
    "mailcap": "standard-mailcap",
    "nntplib": "standard-nntplib",
    "pipes": "standard-pipes",
    "sndhdr": "standard-sndhdr",
    "sunau": "standard-sunau",
    "telnetlib": "standard-telnetlib",
    "uu": "standard-uu",
    "xdrlib": "standard-xdrlib",
}

# Removed from the standard library in Python 3.13 with no PyPI backport at
# all (`pip index versions <name>` finds nothing), so a bare requirement line
# for them made `pip install -r requirements.txt` -- and the Docker build --
# fail outright. They are left out of requirements.txt and reported instead.
STDLIB_REMOVED_WITHOUT_PYPI_BACKPORT = frozenset(
    {"lib2to3", "msilib", "nis", "ossaudiodev", "spwd"}
)


def distribution_name_for_import(import_name):
    """The actual PyPI distribution name that provides `import_name`, if
    it's satisfied by something installed in the environment compiling
    this notebook, else `import_name` unchanged.

    A notebook's own `import` statement names a *module*, not necessarily
    the PyPI *distribution* that provides it -- `pip install <name>` only
    works for the latter, and the two frequently differ: `import cv2` is
    provided by "opencv-python", `import yaml` by "PyYAML", `import
    dateutil` by "python-dateutil", and so on. Before this, write_requirements
    (below) wrote the raw import name straight into requirements.txt
    unchanged, so `pip install -r requirements.txt` -- and from there
    every `deploy`/`docker build` -- failed outright for any notebook
    using one of these: confirmed against this exact environment, a
    notebook doing `import dateutil` (satisfied here by the installed
    "python-dateutil") produced a requirements.txt literally containing
    "dateutil", not a real PyPI package name. _pinned_requirement's own
    importlib.metadata.version() lookup didn't catch this either -- it
    resolves *distribution* names, not import names, so it raised
    PackageNotFoundError for "dateutil" too and silently fell back to
    writing that same wrong, unpinned name, with nothing in the output to
    indicate anything was off.

    _installed_packages_distributions() above is the authoritative
    reverse mapping for this: it reads each installed distribution's own
    metadata to report which top-level import names it actually provides.
    On the rare case more than one installed distribution provides the
    same import name, picks one deterministically (sorted, first). Falls
    back to `import_name` unchanged if it isn't installed here at all --
    preserving _pinned_requirement's own existing fallback for a
    dependency this tool has no way to introspect, rather than guessing
    at a distribution name it can't confirm.
    """
    distributions = _installed_packages_distributions().get(import_name)

    if not distributions:
        # Not installed here: a well-known mismatch is still better than the
        # raw import name, which for these is never a valid PyPI package.
        return KNOWN_IMPORT_TO_DISTRIBUTION.get(import_name, import_name)

    return sorted(distributions)[0]


# Deterministic compilation: the generated files embed the package name (the output directory's name by default),
# so the same notebook compiled into two directories differs. A fixed package name removes that; it is recorded
# in .compile_metadata.json so every later command (export-openapi, serve, ...) imports the app by the same name.
_DETERMINISTIC: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("notebook_to_api_deterministic", default=None)
DETERMINISTIC_PACKAGE_NAME = "notebook_app"  # not "app": that would collide with the generated app.py module


def ensure_package_alias(package_name, app_dir):
    """Make `import <package_name>.app` load from `app_dir` when the directory is not itself called
    <package_name> (a deterministic compile names the package `app` whatever the directory is called)."""
    import importlib.machinery
    import importlib.util

    directory = os.path.abspath(app_dir)
    if os.path.basename(directory) == package_name or _recorded_package_name(directory) != package_name:
        return  # only a directory whose metadata records this package name may answer to it
    existing = sys.modules.get(package_name)
    if existing is not None and list(getattr(existing, "__path__", [])) == [directory]:
        return
    for name in [m for m in sys.modules if m == package_name or m.startswith(package_name + ".")]:
        del sys.modules[name]  # a different app that used the same package name
    spec = importlib.machinery.ModuleSpec(package_name, None, is_package=True)
    spec.submodule_search_locations = [directory]
    sys.modules[package_name] = importlib.util.module_from_spec(spec)


def begin_deterministic_compilation(package_name=None):
    """Compile the following notebooks in this context with a fixed package name (default "app")."""
    state = {"package_name": package_name or DETERMINISTIC_PACKAGE_NAME}
    _DETERMINISTIC.set(state)
    return state


@contextlib.contextmanager
def deterministic_compilation(package_name=None):
    token = _DETERMINISTIC.set({"package_name": package_name or DETERMINISTIC_PACKAGE_NAME})
    try:
        yield
    finally:
        _DETERMINISTIC.reset(token)


def deterministic_enabled(flag=None, environ=None):
    """Whether a compile is deterministic: on by default, so the output directory's name and the compile time never
    reach the generated files. `--no-deterministic` / "deterministic": false / NOTEBOOK_API_DETERMINISTIC=0 keep the
    legacy behaviour (the package is named after the output directory)."""
    if flag is not None:
        return bool(flag)
    raw = (os.environ if environ is None else environ).get("NOTEBOOK_API_DETERMINISTIC", "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def generator_version():
    """The version of the generator that produced an application (part of its build identity)."""
    try:
        from importlib.metadata import version

        return version("notebook-to-api")
    except Exception:  # noqa: BLE001 - running from a checkout that is not installed
        pyproject = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pyproject.toml")
        try:
            with open(pyproject, encoding="utf-8") as f:
                match = re.search(r'^version\s*=\s*"([^"]+)"', f.read(), re.M)
        except OSError:
            match = None
        return match.group(1) if match else "unknown"


def local_package_digests(output_dir):
    """{folder name: sha256 of its files' relative paths and bytes} for each package shipped under local_packages/."""
    root = os.path.join(output_dir, "local_packages")
    digests: dict[str, str] = {}
    if not os.path.isdir(root):
        return digests
    for name in sorted(os.listdir(root)):
        base = os.path.join(root, name)
        if not os.path.isdir(base):
            continue
        digest = hashlib.sha256()
        for folder, dirs, files in os.walk(base):
            dirs.sort()
            for file_name in sorted(files):
                path = os.path.join(folder, file_name)
                digest.update(os.path.relpath(path, base).replace(os.sep, "/").encode("utf-8") + b"\0")
                if os.path.islink(path):
                    digest.update(b"symlink:" + os.readlink(path).encode("utf-8"))
                else:
                    with open(path, "rb") as handle:
                        digest.update(handle.read())
                digest.update(b"\0")
        digests[name] = digest.hexdigest()
    return digests


def runtime_files_sha256(output_dir):
    """One sha256 over every file the compile shipped beside runtime/notebook_module.py and its line map (`%run` notebooks under
    runtime/_notebooks, local modules, data files and their manifest), so an edit to any of them changes the
    artifact's identity. None when there are none; interpreter bytecode is not a build output and is skipped."""
    base = Path(output_dir) / "runtime"
    if not base.is_dir():
        return None
    entries = []
    for folder, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for name in sorted(files):
            path = Path(folder) / name
            relative = path.relative_to(base).as_posix()
            if relative in ("notebook_module.py", "notebook_line_map.json") or name.endswith((".pyc", ".pyo")):
                continue
            content = ("symlink:" + os.readlink(path)).encode("utf-8") if path.is_symlink() else path.read_bytes()
            entries.append(f"{relative}:{hashlib.sha256(content).hexdigest()}\n")
    if not entries:
        return None
    return hashlib.sha256("".join(sorted(entries)).encode("utf-8")).hexdigest()


def _record_artifact_identity(metadata, output_dir):
    """The identity of what was built: everything that may change the generated files and nothing volatile
    (no compile time, no output directory). Source, dependency lock and generator version each change it; the
    directory's name and the clock do not."""
    try:
        with open(os.path.join(output_dir, "requirements.txt"), "rb") as f:
            lock_sha256 = hashlib.sha256(f.read()).hexdigest()
    except OSError:
        lock_sha256 = None
    parts = {
        "generated_files_sha256": metadata.get("generated_files_sha256"),
        "source_notebook_sha256": metadata.get("source_notebook_sha256"),
        "dependency_lock_sha256": lock_sha256,
        "generator_version": generator_version(),
    }
    local_digests = local_package_digests(output_dir)
    if local_digests:
        parts["local_packages_sha256"] = local_digests
    runtime_files = runtime_files_sha256(output_dir)
    metadata["runtime_files_sha256"] = runtime_files
    if runtime_files:
        parts["runtime_files_sha256"] = runtime_files
    canonical = json.dumps(parts, sort_keys=True, separators=(",", ":"))
    metadata["artifact_identity"] = {**parts, "sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest()}


def _write_provenance(metadata, output_dir):
    """provenance.json: what the running service reports at GET /info. Only the artifact identity and the
    notebook's file name -- no compile time, no absolute path (the full metadata file holds those and is kept out of
    the Docker image). Identical inputs write identical bytes."""
    provenance = {
        "artifact_identity": metadata.get("artifact_identity"),
        "source_notebook_name": os.path.basename(str(metadata.get("source_notebook", ""))),
        "dependency_lock_state": (metadata.get("dependency_lock") or {}).get("state"),
        "isolated_execution": (metadata.get("security_profile") or {}).get("isolated_execution"),
    }
    try:
        with open(os.path.join(output_dir, "provenance.json"), "w", encoding="utf-8") as handle:
            json.dump(provenance, handle, indent=2, sort_keys=True)
            handle.write("\n")
    except OSError:
        pass


def _recorded_package_name(output_dir):
    try:
        with open(os.path.join(output_dir, ".compile_metadata.json"), encoding="utf-8") as f:
            name = json.load(f).get("package_name")
    except (OSError, ValueError, AttributeError):
        return None
    return name if isinstance(name, str) and name.isidentifier() else None


def package_name_for_output_dir(output_dir):
    """The generated app imports its runtime module as
    `<package_name>.runtime.notebook_module`, so the output directory's
    basename must double as a valid Python package name. This was
    previously just hardcoded to "generated" everywhere, which silently
    broke the documented --output flag for any other directory: the
    runtime module ended up written to a fixed generated/runtime/ path
    while app.py (written wherever --output pointed) still imported from
    it by the fixed name "generated", regardless of where it actually
    landed on disk.
    """
    # abspath, not just normpath: `--output .` / `--app-dir .` (run from inside
    # the project directory) has the basename "."; the directory's real name
    # is what the generated import uses.
    state = _DETERMINISTIC.get()
    name = (state or {}).get("package_name") or _recorded_package_name(output_dir) or os.path.basename(os.path.abspath(output_dir))

    if not name.isidentifier() or keyword.iskeyword(name):
        raise ValueError(
            f"Output directory {output_dir!r} (basename {name!r}) can't be "
            "used as a Python package name for the generated app's "
            "`import <name>.runtime.notebook_module` statement. Choose an "
            "--output directory whose final path segment is a valid Python "
            "identifier (letters, digits, underscores; not starting with a "
            "digit; not a reserved keyword like 'import')."
        )

    # Confirmed exploitable: `--output json` (or os/sys/time/re/... --
    # any real standard-library module name, already collected in
    # STANDARD_LIBS above for the identical name-collision hazard in
    # write_requirements) compiled without error, but the generated
    # app.py's `import json.runtime.notebook_module as notebook_module`
    # statement then resolved to the real, already-imported stdlib `json`
    # module instead of the locally compiled package -- Python's import
    # system finds and caches a standard-library module ahead of same-
    # named packages under the working directory. This isn't just a
    # cosmetic naming clash: `python -m uvicorn json.app:app` (what
    # `serve`, the generated Dockerfile's CMD, and any real deployment
    # all run) fails outright with "No module named 'json.app'" -- the
    # generated app is entirely unusable, with the failure only ever
    # surfacing later, disconnected from the --output choice that
    # actually caused it, and looking like a packaging bug rather than a
    # bad directory name.
    if name in STANDARD_LIBS:
        raise ValueError(
            f"Output directory {output_dir!r} (basename {name!r}) collides "
            f"with the Python standard library module {name!r} -- the "
            f"generated app's `import {name}.runtime.notebook_module` "
            "statement would resolve to that standard-library module "
            "instead of the locally compiled package. Choose a different "
            "--output directory whose final path segment isn't a standard "
            "library module name."
        )

    # Same import-shadowing hazard as the standard-library check above,
    # but for this tool's own top-level package -- the one this very
    # function (backend/compiler.py) lives inside. Confirmed exploitable:
    # `--output backend` passed the isidentifier()/keyword/STANDARD_LIBS
    # checks fine and compiled without error, but the generated app.py's
    # `import backend.runtime.notebook_module` statement would then
    # resolve to this tool's own real "backend" package instead of the
    # locally compiled one. Neither check above catches this: "backend"
    # isn't a standard-library module, and
    # importlib.metadata.packages_distributions() (used by the
    # already-installed-package check just below) doesn't know about it
    # either -- this project was never `pip install`ed, so it has no
    # distribution metadata of its own, the identical reason this tool's
    # own prior --output dirs like "generated" don't trip that check (see
    # _installed_third_party_package_names's own docstring). Unlike an
    # ordinary third-party package, though, this collision isn't merely
    # *possible* -- backend/compiler.py (this very module) is part of the
    # "backend" package, so it is unconditionally already imported and in
    # sys.modules by the time this function ever runs, in every single
    # invocation of this tool: the CLI, the dashboard, and any process
    # that has imported backend.compiler at all. Checked here, ahead of
    # the installed-third-party-package scan below, since it's a plain
    # string comparison against a known constant rather than needing that
    # scan's own ~100ms metadata read to answer a question this already
    # answers for free.
    if name == THIS_TOOLS_OWN_PACKAGE_NAME:
        raise ValueError(
            f"Output directory {output_dir!r} (basename {name!r}) collides "
            f"with this tool's own top-level package {name!r} -- the "
            f"generated app's `import {name}.runtime.notebook_module` "
            "statement would resolve to this tool's own package instead of "
            "the locally compiled one. Choose a different --output "
            "directory whose final path segment isn't this tool's own "
            "package name."
        )

    # Same import-shadowing hazard as the standard-library check above,
    # but for an already-installed *third-party* package rather than one
    # built into the interpreter. Confirmed exploitable: `--output
    # fastapi` (or numpy/pandas/httpx/... any package actually `pip
    # install`ed in the compiling environment, discovered via
    # _installed_third_party_package_names() above) compiled without
    # error, but the generated app.py's `import
    # fastapi.runtime.notebook_module` statement then resolved to the
    # real installed `fastapi` package instead of the locally compiled
    # one -- reproduced against a real `python -m uvicorn fastapi.app:app`,
    # which fails outright with "Could not import module 'fastapi.app'"
    # since the real package has no such submodule. It's worse still when
    # the notebook itself imports the same package: the runtime module's
    # own `import fastapi` (or whichever package collided) would then
    # resolve to the local, generated package -- which has none of the
    # real library's actual content -- breaking the notebook's own code,
    # not just app.py's outer import.
    if name in _installed_third_party_package_names():
        raise ValueError(
            f"Output directory {output_dir!r} (basename {name!r}) collides "
            f"with the already-installed Python package {name!r} -- the "
            f"generated app's `import {name}.runtime.notebook_module` "
            "statement would resolve to that installed package instead of "
            "the locally compiled one. Choose a different --output "
            "directory whose final path segment isn't an installed "
            "package name."
        )

    return name


def _imported_top_level_modules(code_cells):
    """The top-level module name of every absolute import in `code_cells`."""
    names: set[str] = set()
    for cell in code_cells:
        try:
            tree = ast.parse(cell)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name.partition(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.add(node.module.partition(".")[0])
    return names


JUPYTER_BUILTIN_STUBS = {
    "display": (
        "def display(*objs, **kwargs):\n"
        "    return None\n"
    ),
    "get_ipython": (
        "def get_ipython():\n"
        "    return None\n"
    ),
}


def _jupyter_builtin_prelude(combined_code):
    """Stub definitions for the Jupyter-only builtins `combined_code` calls
    but never defines or imports.

    `display(df)` and `get_ipython()` are injected into a notebook's
    namespace by IPython, so they exist in Jupyter and nowhere else: a
    notebook that used either at top level (an ordinary `display(df)` to
    inspect a frame, or the idiomatic `if get_ipython() is not None:` guard)
    raised NameError the moment the compiled app imported its runtime
    module, taking every endpoint down. display() becomes a no-op and
    get_ipython() returns None -- IPython's own "not running under IPython"
    answer, so such guards take their non-IPython branch. A notebook that
    defines or imports either name itself is left untouched. Where the stubs
    go -- after any `from __future__` imports, which must stay first in the
    module -- is _with_jupyter_prelude's job.
    """
    try:
        tree = ast.parse(combined_code)
    except SyntaxError:
        return ""

    # First line each name is bound / used. A binding only counts if it comes
    # before the first use: `display(df)` in an early cell followed by a later
    # `from IPython.display import display` worked in Jupyter (the builtin
    # covered the early call) but raised NameError once compiled.
    bound: dict[str, int] = {}
    used: dict[str, int] = {}

    def note(table, name, node):
        line = getattr(node, "lineno", 0)
        if name not in table or line < table[name]:
            table[name] = line

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            note(bound, node.name, node)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                note(bound, (alias.asname or alias.name).split(".")[0], node)
        elif isinstance(node, ast.Name):
            note(used if isinstance(node.ctx, ast.Load) else bound, node.id, node)
        elif isinstance(node, ast.arg):
            note(bound, node.arg, node)

    stubs = [
        stub for name, stub in JUPYTER_BUILTIN_STUBS.items()
        if name in used and (name not in bound or used[name] < bound[name])
    ]
    if not stubs:
        return ""
    return "# Jupyter built-ins, stubbed outside Jupyter (notebook-to-api)\n" + "\n".join(stubs) + "\n\n"


_IPYTHON_SHELL_METHODS = frozenset({
    "run_line_magic", "run_cell_magic", "magic", "system", "getoutput", "run_cell",
})


def _neutralize_ipython_shell_calls(combined_code):
    """`combined_code` with each `get_ipython().run_line_magic(...)` (and
    `.run_cell_magic` / `.magic` / `.system` / `.getoutput` / `.run_cell`)
    call replaced by `None`, keeping the line count.

    That is how `jupytext` / `nbconvert --to python` write `%matplotlib
    inline` or `!pip install x` -- an unguarded call on get_ipython()'s
    result. Outside IPython the stub get_ipython() returns None, so every
    such line raised AttributeError on import and took the app down; the
    magic itself has nothing to do in a server, so the call becomes a
    no-op. Only the outermost call is replaced, and an unparsable source
    is returned untouched.
    """
    try:
        tree = ast.parse(combined_code)
    except SyntaxError:
        return combined_code

    spans: list[tuple[int, int, int, int]] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and node.end_lineno is not None and node.end_col_offset is not None
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _IPYTHON_SHELL_METHODS
            and isinstance(node.func.value, ast.Call)
            and isinstance(node.func.value.func, ast.Name)
            and node.func.value.func.id == "get_ipython"
            and not node.func.value.args and not node.func.value.keywords
        ):
            spans.append((node.lineno, node.col_offset, node.end_lineno, node.end_col_offset))
    if not spans:
        return combined_code

    spans.sort()
    outermost: list[tuple[int, int, int, int]] = []
    for span in spans:
        if outermost and (span[0], span[1]) < (outermost[-1][2], outermost[-1][3]):
            continue
        outermost.append(span)

    lines = [line.encode("utf-8") for line in combined_code.split("\n")]
    for start_line, start_col, end_line, end_col in reversed(outermost):
        head = lines[start_line - 1][:start_col]
        tail = lines[end_line - 1][end_col:]
        # Parenthesised, with the original newlines kept, so later line
        # numbers (and tracebacks) still match the notebook.
        replacement = [head + b"(None"] + [b""] * (end_line - start_line - 1)
        if end_line > start_line:
            replacement.append(b")" + tail)
        else:
            replacement[0] += b")" + tail
        lines[start_line - 1:end_line] = replacement
    return b"\n".join(lines).decode("utf-8")


_TOP_LEVEL_AWAIT_RUNNER = (
    "def _n2a_run_top_level_await(source, namespace):\n"
    "    import ast, asyncio, inspect\n"
    "    code = compile(source, '<notebook cell>', 'exec', "
    "flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)\n"
    "    coroutine = eval(code, namespace)\n"
    "    if not inspect.iscoroutine(coroutine):\n"
    "        return\n"
    "    try:\n"
    "        asyncio.get_running_loop()\n"
    "    except RuntimeError:\n"
    "        asyncio.run(coroutine)\n"
    "    else:\n"
    "        # Imported while uvicorn's loop is already running.\n"
    "        import concurrent.futures\n"
    "        with concurrent.futures.ThreadPoolExecutor(1) as pool:\n"
    "            pool.submit(asyncio.run, coroutine).result()\n\n"
)


def _has_top_level_await(statement):
    """Whether `statement` awaits (or uses `async for` / `async with` / an
    async comprehension) outside any function, lambda or class body."""
    # The statement itself may be the `async with` / `async for` (the loop
    # below only looks at children, so one with no `await` in its body was
    # missed and left a SyntaxError in the generated module).
    if isinstance(statement, (ast.AsyncFor, ast.AsyncWith)):
        return True
    stack: list[ast.AST] = [statement]
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
        # An `async def` awaits in its own body, which is not the top level: only its
        # decorators and defaults run there. Treating the whole function as top-level
        # code left it undefined in the server, so its endpoint always answered 500.
        args = statement.args
        evaluated = [*statement.decorator_list, *args.defaults, *[d for d in args.kw_defaults if d is not None]]
        if any(isinstance(node, ast.Await) for node in evaluated):
            return True
        stack = list(evaluated)
    while stack:
        node = stack.pop()
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                continue
            if isinstance(child, (ast.Await, ast.AsyncFor, ast.AsyncWith)):
                return True
            if isinstance(child, ast.comprehension) and child.is_async:
                return True
            stack.append(child)
    return False


def _run_top_level_awaits(combined_code):
    """`(code, prelude)` where each top-level statement that awaits outside a
    function -- legal in Jupyter, a SyntaxError in a module -- is replaced by
    a call that runs it the way IPython does (compile with
    PyCF_ALLOW_TOP_LEVEL_AWAIT, then drive the coroutine to completion) in
    the module's own namespace, keeping the line count. Before this, one
    `data = await fetch()` cell made the whole generated app fail to import.
    Code without such statements is returned untouched with an empty prelude.
    """
    try:
        tree = ast.parse(combined_code)
    except SyntaxError:
        return combined_code, ""
    lines = combined_code.split("\n")
    spans = [
        (node.lineno, node.end_lineno) for node in tree.body
        if node.col_offset == 0 and _has_top_level_await(node)
    ]
    if not spans:
        return combined_code, ""
    for start, end in reversed(spans):
        source = "\n".join(lines[start - 1:end])
        lines[start - 1:end] = [
            f"_n2a_run_top_level_await({source!r}, globals())"
        ] + [""] * (end - start)
    return "\n".join(lines), _TOP_LEVEL_AWAIT_RUNNER


def _hoist_future_imports(combined_code):
    """`combined_code` with every `from __future__ import ...` moved to the
    top (after a module docstring). Notebook cells are joined into one
    module, and Python only allows those imports as the module's first
    statements -- one in a later cell (legal in Jupyter) made the whole
    generated module a SyntaxError."""
    try:
        body = ast.parse(combined_code).body
    except SyntaxError:
        return combined_code

    lines = combined_code.split("\n")
    leading = 0
    if (
        body and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str)
    ):
        leading = 1
    while (
        leading < len(body) and isinstance(body[leading], ast.ImportFrom)
        and body[leading].module == "__future__"
    ):
        leading += 1

    hoisted = []
    for node in body[leading:]:
        if not (isinstance(node, ast.ImportFrom) and node.module == "__future__"):
            continue
        first, last = node.lineno - 1, node.end_lineno or node.lineno
        if node.col_offset or "".join(lines[first:last]).count(";"):
            continue
        hoisted.append("\n".join(lines[first:last]))
        lines[first:last] = [""] * (last - first)
    if not hoisted:
        return combined_code

    insert_at = 0
    if leading and body:
        insert_at = body[leading - 1].end_lineno
    lines[insert_at:insert_at] = hoisted
    return "\n".join(lines)


def _with_jupyter_prelude(combined_code, extra_prelude=""):
    """`combined_code` with _jupyter_builtin_prelude's stubs inserted -- at the
    very top, or, for a notebook that opens with `from __future__` imports
    (optionally after a module docstring), right after the last of them:
    Python requires those to be the module's first statements, so a stub
    placed above them is a SyntaxError. Such a notebook used to get no stubs
    at all, and a top-level display(...) still crashed the app on import."""
    combined_code, await_prelude = _run_top_level_awaits(combined_code)
    extra_prelude += await_prelude
    prelude = _jupyter_builtin_prelude(combined_code)
    if "def get_ipython" in prelude:
        combined_code = _neutralize_ipython_shell_calls(combined_code)
    prelude = extra_prelude + prelude
    if not prelude:
        return combined_code

    insert_after_line = 0
    try:
        body = ast.parse(combined_code).body
    except SyntaxError:
        return combined_code
    index = 0
    if (
        body and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str)
    ):
        insert_after_line = body[0].end_lineno or body[0].lineno
        index = 1
    while (
        index < len(body) and isinstance(body[index], ast.ImportFrom)
        and body[index].module == "__future__"
    ):
        insert_after_line = body[index].end_lineno
        index += 1

    if insert_after_line == 0:
        return prelude + combined_code

    lines = combined_code.split("\n")
    return "\n".join(lines[:insert_after_line]) + "\n" + prelude + "\n".join(lines[insert_after_line:])


# Which local modules/packages the last compile shipped, so the next one can
# remove those the notebook no longer uses. Without it a dropped `import
# helper` (or a removed `%%writefile helper.py`) left runtime/helper.py in the
# output directory and in every later Docker image.
SHIPPED_MODULES_MANIFEST = ".shipped_modules.json"


def _remove_stale_local_modules(local_modules, runtime_dir):
    """Delete the modules/packages a previous compile recorded in the
    manifest that `local_modules` no longer includes, then record the current
    set. Only manifest-listed top-level names directly inside `runtime_dir`
    are ever removed; the manifest is dropped when nothing is shipped."""
    runtime_dir = Path(runtime_dir).resolve()
    manifest_path = runtime_dir / SHIPPED_MODULES_MANIFEST
    try:
        previous = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(previous, list):
            previous = []
    except (OSError, ValueError):
        previous = []

    for name in previous:
        if (
            not isinstance(name, str) or name in local_modules
            or not name.isidentifier() or name == "notebook_module"
        ):
            continue
        (runtime_dir / f"{name}.py").unlink(missing_ok=True)
        stale_package = runtime_dir / name
        if stale_package.is_dir() and not stale_package.is_symlink():
            shutil.rmtree(stale_package)

    if local_modules:
        manifest_path.write_text(json.dumps(sorted(local_modules), indent=2) + "\n", encoding="utf-8")
    else:
        manifest_path.unlink(missing_ok=True)


def _local_package_ignore(package_dir):
    """copytree `ignore=` for a notebook-local package: bytecode caches, plus
    any symlink that resolves outside the package. copytree follows links, so
    `pkg/leak.txt -> ../../private/secret.txt` copied the target's contents
    into runtime/ and from there into the Docker image."""
    root = Path(package_dir).resolve()
    skip_caches = shutil.ignore_patterns("__pycache__", "*.pyc")

    def ignore(directory, names):
        ignored = set(skip_caches(directory, names))
        for name in names:
            path = Path(directory) / name
            if path.is_symlink():
                resolved = path.resolve()
                if resolved != root and root not in resolved.parents:
                    ignored.add(name)
        return ignored

    return ignore


def _ship_local_modules(local_modules, runtime_dir, data_files=None):
    """Copy each local module/package into the runtime directory (replacing
    a stale copy from an earlier compile), so the compiled app -- and the
    Docker image, which copies the whole output directory -- carries them.
    Modules a previous compile shipped that this one doesn't are removed."""
    _remove_stale_local_modules(local_modules, runtime_dir)
    for name, source in local_modules.items():
        if isinstance(source, str):
            (runtime_dir / f"{name}.py").write_text(source, encoding="utf-8")
        elif source.is_dir():
            target = runtime_dir / name
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(source, target, ignore=_local_package_ignore(source))
        elif source.suffix == ".ipynb":
            (runtime_dir / f"{name}.py").write_text(
                _sibling_notebook_source(source, source.name, data_files), encoding="utf-8")
        else:
            shutil.copyfile(source, runtime_dir / f"{name}.py")


# Which data files the last compile copied into the runtime directory, so the
# next one can remove those it no longer ships. Without it a deleted or
# renamed data file lived on in every later build: `os.listdir("data")` in the
# app still listed it, and the Docker image kept carrying it.
SHIPPED_DATA_MANIFEST = ".shipped_data.json"


def _sync_shipped_data_files(data_files, runtime_dir):
    """Copy `data_files` ({relative path: source}) into `runtime_dir` and
    delete the files a previous compile shipped that this one doesn't (plus
    any directories that leaves empty). Only paths recorded in the manifest
    are ever deleted, never anything outside `runtime_dir`, and never a .py
    file (a former `%run` script may now be a shipped local module)."""
    runtime_dir = Path(runtime_dir).resolve()
    manifest_path = runtime_dir / SHIPPED_DATA_MANIFEST
    try:
        previous = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(previous, list):
            previous = []
    except (OSError, ValueError):
        previous = []

    current = []
    for relative, source in (data_files or {}).items():
        target = runtime_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        current.append(Path(os.path.normpath(relative)).as_posix())

    for relative in previous:
        if not isinstance(relative, str) or relative in current:
            continue
        stale = (runtime_dir / relative).resolve()
        if runtime_dir not in stale.parents or stale.suffix == ".py" or not stale.is_file():
            continue
        stale.unlink()
        parent = stale.parent
        while parent != runtime_dir and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent

    if current:
        manifest_path.write_text(json.dumps(sorted(set(current)), indent=2) + "\n", encoding="utf-8")
    else:
        manifest_path.unlink(missing_ok=True)


_LOCAL_MODULES_PATH_PRELUDE = (
    "# Notebook-local modules ship beside this file (notebook-to-api)\n"
    "import os as _nb_os, sys as _nb_sys\n"
    "_nb_sys.path.insert(0, _nb_os.path.dirname(_nb_os.path.abspath(__file__)))\n\n"
)


# The notebook's top-level code runs in a private scratch folder, not in the working directory: a served app's
# working directory is read-only, so a relative write at import (`to_csv("submission.csv")`, CatBoost's
# `catboost_info`) used to fail the whole import. The scratch folder holds a link to every entry of the folder the
# notebook expects to find itself in (the runtime module's folder when data files ship beside it, else the original
# working directory), so relative reads of shipped files still resolve; the original working directory is restored
# afterwards. A folder too large to link (more than 1000 entries) is run from directly, as before.
_PRIVATE_CWD_PRELUDE = (
    "# The notebook's top-level code runs in a private scratch folder (notebook-to-api)\n"
    "import os as _nb_os2\n"
    "def _nb_enter_private_cwd(base):\n"
    "    import tempfile\n"
    "    try:\n"
    "        previous = _nb_os2.getcwd()\n"
    "    except OSError:\n"
    "        previous = None\n"
    "    base = base or previous\n"
    "    try:\n"
    "        names = _nb_os2.listdir(base) if base else []\n"
    "    except OSError:\n"
    "        names = []\n"
    "    if len(names) > 1000:\n"
    "        return previous, None\n"
    "    try:\n"
    "        scratch = tempfile.mkdtemp(prefix='n2a-cwd-')\n"
    "    except OSError:\n"
    "        return previous, None\n"
    "    for name in names:\n"
    "        try:\n"
    "            _nb_os2.symlink(_nb_os2.path.join(base, name), _nb_os2.path.join(scratch, name))\n"
    "        except OSError:\n"
    "            pass\n"
    "    try:\n"
    "        _nb_os2.chdir(scratch)\n"
    "    except OSError:\n"
    "        return previous, None\n"
    "    return previous, scratch\n"
    "def _nb_leave_private_cwd(previous, scratch):\n"
    "    if scratch is None or previous is None:\n"
    "        return\n"
    "    try:\n"
    "        _nb_os2.chdir(previous)\n"
    "    except OSError:\n"
    "        return  # an isolated call can run where the original folder is not visible, such as a private /tmp: it stays\n"
    "    import shutil\n"
    "    shutil.rmtree(scratch, ignore_errors=True)  # links, and files written at import: gone with the import\n"
    "_nb_previous_cwd, _nb_scratch_cwd = _nb_enter_private_cwd(%s)\n\n"
)
_DATA_FILES_CHDIR_PRELUDE = _PRIVATE_CWD_PRELUDE % "_nb_os2.path.dirname(_nb_os2.path.abspath(__file__))"
_NO_DATA_FILES_CHDIR_PRELUDE = _PRIVATE_CWD_PRELUDE % "None"
_DATA_FILES_CHDIR_EPILOGUE = "_nb_leave_private_cwd(_nb_previous_cwd, _nb_scratch_cwd)\n"


_LAST_OUTPUT_HELPER = (
    "# IPython's `_` (the last cell result) for notebook code that reads it\n"
    "def _nb_set_last(_value):\n"
    "    global _\n"
    "    if _value is not None:\n"
    "        _ = _value\n"
    "    return _value\n\n"
)


def _rewrite_last_output_references(code_cells):
    """Notebook code that reads IPython's `_` (the previous cell's result)
    died at import with NameError, because a plain Python module has no `_`.
    Only when `_` is read and never assigned anywhere, each cell whose final
    statement is a bare expression stores its non-None value in `_` the way
    Jupyter does. Returns (cells, changed)."""
    parsed: list[Any] = []
    reads_underscore = False
    for cell in code_cells:
        try:
            tree = ast.parse(cell)
        except SyntaxError:
            parsed.append(None)
            continue
        parsed.append(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == "_":
                if not isinstance(node.ctx, ast.Load):
                    return list(code_cells), False
                reads_underscore = True
    if not reads_underscore:
        return list(code_cells), False

    rewritten = []
    changed = False
    for cell, tree in zip(code_cells, parsed):
        if tree is None or not tree.body or not isinstance(tree.body[-1], ast.Expr):
            rewritten.append(cell)
            continue
        expr = tree.body[-1].value
        segment = ast.get_source_segment(cell, expr)
        lines = cell.split("\n")
        # Only a single-line trailing expression is rewritten textually.
        if segment is None or expr.lineno != expr.end_lineno or "\n" in segment:
            rewritten.append(cell)
            continue
        line = lines[expr.lineno - 1]
        lines[expr.lineno - 1] = (
            line[:expr.col_offset]
            + f"_nb_set_last({segment})"
            + line[expr.end_col_offset:]
        )
        rewritten.append("\n".join(lines))
        changed = True
    return rewritten, changed


def _sibling_notebook_source(path, shown, data_files):
    """Python source of a notebook another notebook runs or imports, each cell marked with where it came from. It gets
    the same treatment as the compiled notebook's own cells: `_`, `%env`, nested `%run`, display() and friends."""
    cells = attributed_cells(path, shown)
    rewritten = _rewrite_request_time_reads(cells, data_files or {})
    prelude = _env_magic_prelude(_env_magic_values(cells))
    if rewritten != cells:
        prelude += _DATA_PATH_HELPER
    rewritten, uses_last_output = _rewrite_last_output_references(rewritten)
    source = _hoist_future_imports("\n\n".join(rewritten))
    if any(run_targets(cell) for cell in cells):
        source = replace_run_magics(source)
        prelude += RUN_NOTEBOOK_HELPER
    if uses_last_output:
        prelude += _LAST_OUTPUT_HELPER
    if _uses_tqdm_notebook(cells):
        prelude += _TQDM_NOTEBOOK_SHIM
    if _uses_joblib_workers(cells):
        prelude += _JOBLIB_BY_VALUE_PRELUDE
    return _with_jupyter_prelude(source, extra_prelude=prelude).rstrip("\n") + "\n"


def _ship_run_notebooks(run, runtime_dir, data_files):
    """Write the `%run` notebooks of this compile, replacing whatever an earlier one shipped."""
    target_root = Path(runtime_dir) / RUN_DIRECTORY
    shutil.rmtree(target_root, ignore_errors=True)
    for relative, path in run.items():
        target = target_root / shipped_name(relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_sibling_notebook_source(path, relative, data_files), encoding="utf-8")


def write_runtime_module(code_cells, output_dir, local_modules=None, data_files=None, run_notebooks=None):

    runtime_path = Path(output_dir) / "runtime" / "notebook_module.py"

    runtime_path.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    rewritten_cells = _rewrite_request_time_reads(code_cells, data_files or {})
    reads_at_request_time = rewritten_cells != list(code_cells)
    rewritten_cells, uses_last_output = _rewrite_last_output_references(rewritten_cells)
    combined_code = _hoist_future_imports("\n\n".join(rewritten_cells))
    shipped_scripts = [p for p in _run_magic_scripts(code_cells) if p in (data_files or {})]
    if shipped_scripts:
        combined_code = _RUN_MAGIC_PATTERN.sub(
            lambda m: (
                f"_nb_run_script({_normalized_run_path(m.group('path'))!r})"
                if _normalized_run_path(m.group("path")) in shipped_scripts else m.group(0)
            ),
            combined_code,
        )
    extra_prelude = _env_magic_prelude(_env_magic_values(code_cells))
    if run_notebooks:
        combined_code = replace_run_magics(combined_code)
        extra_prelude += RUN_NOTEBOOK_HELPER
    if uses_last_output:
        extra_prelude += _LAST_OUTPUT_HELPER
    if shipped_scripts:
        extra_prelude += _RUN_SCRIPT_HELPER
    if _uses_colab_userdata(code_cells):
        extra_prelude += _COLAB_USERDATA_SHIM
    if _uses_kaggle_secrets(code_cells):
        extra_prelude += _KAGGLE_SECRETS_SHIM
    if _uses_tqdm_notebook(code_cells):
        extra_prelude += _TQDM_NOTEBOOK_SHIM
    if _uses_joblib_workers(code_cells):
        extra_prelude += _JOBLIB_BY_VALUE_PRELUDE
    if local_modules:
        extra_prelude += _LOCAL_MODULES_PATH_PRELUDE
    if reads_at_request_time:
        extra_prelude += _DATA_PATH_HELPER
    extra_prelude += _DATA_FILES_CHDIR_PRELUDE if data_files else _NO_DATA_FILES_CHDIR_PRELUDE
    combined_code = _with_jupyter_prelude(combined_code, extra_prelude=extra_prelude)
    combined_code = combined_code.rstrip("\n") + "\n\n" + _DATA_FILES_CHDIR_EPILOGUE
    _ship_local_modules(local_modules or {}, runtime_path.parent, data_files)
    _ship_run_notebooks(run_notebooks or {}, runtime_path.parent, data_files)
    _sync_shipped_data_files(data_files, runtime_path.parent)

    with open(runtime_path, "w", encoding="utf-8") as f:
        f.write(combined_code)

    print("Runtime module generated.")


def _pinned_requirement(package_name):
    """Return "package_name==version" if `package_name`'s version can be
    resolved in the environment compiling the notebook, else just
    `package_name` unchanged.

    Without pinning, every generated app's requirements.txt listed bare
    package names ("fastapi", "pandas", ...), so `pip install -r
    requirements.txt` resolved whichever release happened to be latest at
    *deploy* time -- not the version the notebook was actually compiled
    and tested against. A breaking release published upstream between
    compile time and deploy time would silently change the generated
    app's behavior (or break it outright) with nothing in the generated
    output to indicate what had changed. Falling back to the bare name
    when the package isn't installed in this environment (e.g. a
    notebook imports a third-party library the compiling host doesn't
    have) preserves the previous behavior instead of failing the whole
    compile over a dependency this tool has no way to introspect.

    The PEP 440 local version segment (everything from the first "+"
    onward, e.g. "2.1.0+cu121" for a CUDA-specific torch build,
    "0.1.0+dirty" or "0.1.0.dev3+g1a2b3c4" from a setuptools-scm/git-based
    build, or whatever an editable `pip install -e .` records) is stripped
    before pinning. PyPI rejects any upload whose version contains one --
    it exists specifically to distinguish a locally-modified build from
    the public release it's based on, never to be redistributed itself --
    so importlib.metadata.version() reporting one here means this exact
    "package_name==version" string can never resolve against PyPI.
    Confirmed reproduced: installing a package under a version string
    containing "+", then compiling a notebook that imports it, wrote that
    unresolvable pin straight into requirements.txt, and `pip install -r
    requirements.txt` -- and from there every `deploy`/`docker build` --
    failed outright with "No matching distribution found for
    <package>==<version>+<local>", even though the public version right
    before the "+" is very likely actually installable. This can affect
    any dependency in the pin list, not just an unusual one deliberately
    reproducing it: this tool's own compiling environment is exactly as
    likely to have a locally-built or editable-installed package as any
    other, and nothing before this caught it.
    """
    try:
        version = importlib.metadata.version(package_name)
    except importlib.metadata.PackageNotFoundError:
        return package_name

    public_version = version.partition("+")[0]

    return f"{package_name}=={public_version}"


def compiling_python_version():
    """The "<major>.<minor>" Python version of the interpreter running this
    compile, e.g. "3.11".

    _pinned_requirement (above) resolves every dependency's pinned version
    from *this* interpreter's installed packages. A Docker base image
    running a different Python than the one that produced those pins can
    silently break `docker build`'s `pip install -r requirements.txt` the
    moment a pinned package's wheels don't cover that Python version, or
    fall back to a source build that behaves differently from what was
    actually resolved and tested locally. Passed straight through to
    generate_dockerfile (see compile_notebook_to_api below) so the base
    image always matches the interpreter that produced requirements.txt,
    instead of the Dockerfile hardcoding a fixed version unrelated to it.
    """
    return f"{sys.version_info.major}.{sys.version_info.minor}"


@functools.lru_cache(maxsize=4096)
def _lines_inside_multiline_strings_cached(cell):
    """1-indexed physical line numbers that fall strictly inside one of
    `cell`'s own multi-line string literals (a docstring, a template
    string, a block of embedded documentation) -- not the line the
    string itself opens on, since a directive-shaped comment can only
    ever match REQUIREMENT_DIRECTIVE_PATTERN/APT_REQUIREMENT_DIRECTIVE_
    PATTERN/EXCLUDE_DIRECTIVE_PATTERN below if the "#" is the very first
    non-whitespace character on its own line, which is impossible on a
    multi-line string's own opening line (that position is already
    occupied by the string's own opening quote, or by real code before
    it).

    Those three directive patterns are matched against a cell's raw
    source text directly (see their own docstrings for why -- a comment
    carries no meaning for `ast.parse` to preserve, so scanning the AST
    instead would simply never see it), with no awareness of whether the
    matched line is a real, live comment or merely lies inside a string
    literal's own text. Confirmed exploitable before this: a notebook
    author documenting this tool's own directive syntax inside a
    function's docstring -- an entirely ordinary way to explain a
    convention to teammates -- silently activated a real "requires"/
    "apt-requires"/"exclude" directive, corrupting requirements.txt or
    the generated Dockerfile (or silently dropping a real import from
    both) with no error anywhere, for a directive the author never
    intended to actually declare.

    Uses the standard library tokenizer to find each multi-line string's
    own line span, the same approach _lines_unsafe_for_magic_detection
    (backend/parser/notebook_parser.py) already takes for the identical
    "a magic-shaped line inside a string is just text, not code" problem
    -- but scoped to string spans alone, not also to bracket-continuation
    lines the way that function is: a "#" on a continuation line inside
    an open "("/"["/"{" is still a perfectly real Python comment (Python
    itself draws no distinction), so a directive placed there is not a
    false positive the way one inside a string is. Tolerant of an
    unparseable cell the same way that function is -- falls back to
    protecting nothing, since a genuinely malformed cell fails
    is_parseable_python before ever reaching any of this anyway.
    """
    unsafe_lines: set[int] = set()

    try:

        for tok_type, _, (start_line, _), (end_line, _), _ in (
            tokenize.generate_tokens(io.StringIO(cell).readline)
        ):

            if (
                tok_type in (
                    tokenize.STRING, getattr(tokenize, "FSTRING_MIDDLE", -1)
                )
                and end_line > start_line
            ):
                unsafe_lines.update(range(start_line + 1, end_line + 1))

    except (tokenize.TokenError, SyntaxError, ValueError):
        return set()

    return unsafe_lines


# Recognizes a "# notebook-to-api: requires <spec>" comment directive
# anywhere in a code cell's raw source -- see
# _extract_explicit_requirements below for what it's for. Matched against
# each cell's raw text directly (not via the AST, unlike every other
# extraction step in this pipeline) since a comment carries no meaning
# for `ast.parse` to preserve in the first place; it's gone from the tree
# entirely. Requires the "#" to start the line (allowing leading
# whitespace, so it's usable indented inside a function body too) so an
# unrelated inline comment that merely happens to contain this phrase
# elsewhere in a line of code isn't matched by accident. A match whose
# own line falls inside a multi-line string literal (a docstring
# documenting this exact directive syntax, say) is discarded by
# _extract_explicit_requirements below via _lines_inside_multiline_strings
# -- see that function's own docstring for why.
# `[ \t]+`, not `\s+`, before the spec: a bare "requires" line otherwise
# matched across the newline and wrote the next line of code (e.g.
# "def f(a: int) -> int:") into requirements.txt, which made pip fail.
REQUIREMENT_DIRECTIVE_PATTERN = re.compile(
    r"^\s*#\s*notebook-to-api:\s*requires[ \t]+(?P<spec>\S.*)$",
    re.MULTILINE,
)



def _lines_inside_multiline_strings(cell):
    """The set of physical lines inside `cell`'s multi-line strings (see _lines_inside_multiline_strings_cached).
    Tokenizing is the slow part and every directive extractor asks about the same cell, so the answer is cached per
    source text; each caller still gets its own set."""
    return set(_lines_inside_multiline_strings_cached(cell))

def _extract_explicit_requirements(code_cells):
    """Extra requirements.txt lines a notebook author declares explicitly
    via a "# notebook-to-api: requires <spec>" comment directive, one per
    line, anywhere in any code cell -- in the order first seen, with
    exact-duplicate lines removed.

    write_requirements (below) only ever pins whatever a notebook's own
    `import` statements resolve to (see distribution_name_for_import) --
    but that resolution depends entirely on what's importable in the
    environment doing the compiling. A dependency the notebook actually
    needs at runtime but that isn't importable there at all (one only
    ever imported dynamically via importlib rather than a top-level
    `import` a static scan can see, one that's only installed in the
    deploy target's own image and never the compiling machine, or simply
    a private package/VCS URL/extras spec this tool has no way to guess
    on its own) had no way to be added to requirements.txt at all.

    Each matched <spec> is written to requirements.txt exactly as given
    -- not resolved via distribution_name_for_import or re-pinned via
    _pinned_requirement, since a caller writing this directive is already
    stating precisely what belongs there, the same as a hand-written
    requirements.txt line would.

    Raises ValueError if two *different* specs name the same package (via
    _explicit_requirement_package_name below, normalized the identical
    way PyPI itself does -- see _normalize_distribution_name -- so
    "numpy"/"NumPy" and "python-dateutil"/"python_dateutil" are each
    recognized as the same package) -- e.g. one cell declaring
    "# notebook-to-api: requires numpy==1.24.0" and another
    "# notebook-to-api: requires numpy==1.26.0", commonly left behind
    after pinning a different version while iterating on a notebook.
    "seen"/exact-duplicate removal just above only catches the identical-
    line case; two distinct specs for the same package both survived it
    (and this function's own returned list) before this check existed,
    both then surviving resolve_requirements' own explicit-vs-auto-
    detected conflict resolution too (its own docstring explains that
    one) -- since resolve_requirements only ever drops an *auto-detected*
    import an explicit directive already names, it never had a reason to
    also dedupe explicit requirements against each other, that being this
    function's own job. Both lines landing side by side in
    requirements.txt is the identical "Double requirement given" pip
    failure resolve_requirements' own docstring already describes fixing
    for the auto-detected-vs-explicit case, just for two explicit
    directives instead -- confirmed exploitable before this check
    existed. Raised here (not in resolve_requirements, which has no way
    to tell an explicit spec's own conflicting sibling apart from an
    ordinary auto-detected/explicit collision it's already supposed to
    resolve) so the conflicting notebook fails this specific, actionable
    check -- rather than a raw pip error surfacing only much later, at
    `docker build` time, deep inside POST /api/deploy or the CLI's own
    `deploy`.
    """
    specs = []
    seen = set()
    spec_by_package_name: dict[str, Any] = {}

    for cell in code_cells:

        unsafe_lines = _lines_inside_multiline_strings(cell)

        for match in REQUIREMENT_DIRECTIVE_PATTERN.finditer(cell):

            if cell.count("\n", 0, match.start()) + 1 in unsafe_lines:
                continue

            spec = match.group("spec").strip()

            if not spec or spec in seen:
                continue

            package_name = _explicit_requirement_package_name(spec)

            if package_name is not None:

                normalized_name = _normalize_distribution_name(package_name)
                conflicting_spec = spec_by_package_name.get(normalized_name)

                if conflicting_spec is not None:
                    raise ValueError(
                        "Conflicting '# notebook-to-api: requires' "
                        f"directives for '{package_name}': "
                        f"'{conflicting_spec}' and '{spec}' -- pip refuses "
                        "two requirements for the same package "
                        "('Double requirement given'). Remove or reconcile "
                        "one of them."
                    )

                spec_by_package_name[normalized_name] = spec

            seen.add(spec)
            specs.append(spec)

    # A notebook's own `!pip install ...` / `%pip install ...` cells say what
    # it needs -- including packages it never imports by name. An explicit
    # directive for the same package wins.
    for spec in _pip_install_specs(code_cells):
        package_name = _explicit_requirement_package_name(spec)
        if spec in seen:
            continue
        # An unnamed spec (a bare `git+https://...` URL) is copied through.
        if package_name is not None:
            normalized_name = _normalize_distribution_name(package_name)
            if normalized_name in spec_by_package_name:
                continue
            spec_by_package_name[normalized_name] = spec
        seen.add(spec)
        specs.append(spec)

    return specs


_PIP_INSTALL_LINE_PATTERN = re.compile(
    # "pass  # !pip install x": an emptied block's filler (see
    # _fill_emptied_blocks, backend/parser/notebook_parser.py).
    r"^\s*(?:pass\s+)?#\s*[!%]\s*(?:python[\d.]*\s+-m\s+)?pip[\d.]*\s+install\s+(?P<args>.+?)\s*$",
    re.MULTILINE,
)

# pip options that take a value (the next token) rather than standing alone.
_PIP_OPTIONS_WITH_VALUE = frozenset({
    "-r", "--requirement", "-c", "--constraint", "-e", "--editable", "-i",
    "--index-url", "--extra-index-url", "-f", "--find-links", "-t", "--target",
    "--prefix", "--root", "--platform", "--python-version", "--implementation",
    "--abi", "--only-binary", "--no-binary", "--progress-bar", "--timeout",
    "--retries", "--proxy", "--cert", "--trusted-host", "--src", "--upgrade-strategy",
})


# `pip install` / `apt-get install` written as lines of a `%%bash` / `%%sh`
# cell (whose whole body the parser comments out), not as `!` lines.
_SHELL_CELL_PIP_PATTERN = re.compile(
    r"^#\s*(?:python[\d.]*\s+-m\s+)?pip[\d.]*\s+install\s+(?P<args>.+?)\s*$",
    re.MULTILINE,
)
_SHELL_CELL_APT_PATTERN = re.compile(
    r"^#\s*(?:sudo\s+)?apt(?:-get)?\s+(?:-\S+\s+)*install\s+(?P<args>.+?)\s*$",
    re.MULTILINE,
)


def _shell_install_matches(cell, line_pattern, shell_cell_pattern):
    """`line_pattern`'s matches in `cell`, plus `shell_cell_pattern`'s when
    the cell is a shell cell (see _SHELL_CELL_PATTERN), in source order."""
    matches = list(line_pattern.finditer(cell))
    if _SHELL_CELL_PATTERN.match(cell.lstrip()):
        seen = {match.start() for match in matches}
        matches += [m for m in shell_cell_pattern.finditer(cell) if m.start() not in seen]
    return sorted(matches, key=lambda match: match.start())


_PIP_REMOTE_TARGET_PATTERN = re.compile(r"^(?:(?:git|hg|svn|bzr)\+\w+://|https?://)\S+$")
_PIP_EGG_FRAGMENT_PATTERN = re.compile(r"#egg=(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)")


def _is_remote_pip_target(token):
    return bool(_PIP_REMOTE_TARGET_PATTERN.match(token))


def _pip_direct_reference(token):
    """The requirements.txt line for a `pip install` argument that points at
    a remote source instead of a PyPI name -- `git+https://host/repo.git@tag`,
    an https archive/wheel URL, or `name @ url` -- else None. A `#egg=name`
    fragment becomes the PEP 508 `name @ url` form, so the line is named (and
    de-duplicated against an import of the same package). Before this every
    such install was dropped, leaving the deployed image without the package.
    """
    if re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[^\]]*\])?\s*@\s*\S+$", token):
        return token
    if not _is_remote_pip_target(token):
        return None
    egg = _PIP_EGG_FRAGMENT_PATTERN.search(token)
    if egg:
        return f"{egg.group('name')} @ {token[:egg.start()]}"
    return token


def _pip_install_specs(code_cells, occurrences=None):
    """The requirement specs named by `!pip install` / `%pip install` /
    `!python -m pip install` lines (the notebook parser turns each into a
    "# !pip install ..." comment), in first-seen order, one per package.

    Options (`-q`, `--upgrade`, `-r file`, `--index-url ...`) and local
    paths/URLs-without-a-name are skipped; a package named more than once
    keeps the first spec that carries a version constraint, never raising
    -- cells that install the same package twice are ordinary. Lines inside
    a multi-line string are ignored.
    """
    by_name = {}
    order = []

    for cell in code_cells:
        unsafe_lines = _lines_inside_multiline_strings(cell)
        for match in _shell_install_matches(cell, _PIP_INSTALL_LINE_PATTERN, _SHELL_CELL_PIP_PATTERN):
            if cell.count("\n", 0, match.start()) + 1 in unsafe_lines:
                continue
            try:
                # comments=False keeps a `#egg=name` fragment inside a URL;
                # a trailing `# comment` is cut at its own token instead.
                tokens = shlex.split(match.group("args"), comments=False)
            except ValueError:
                continue
            for index, token in enumerate(tokens):
                if token.startswith("#"):
                    del tokens[index:]
                    break

            skip_next = False
            editable = False
            for token in tokens:
                if skip_next:
                    skip_next = False
                    # `-e git+https://...` installs a remote repository the
                    # same way a bare VCS URL does; only local paths are skipped.
                    remote_token = token if editable and _is_remote_pip_target(token) else None
                    token = remote_token or ""
                    editable = False
                    if remote_token is None:
                        continue
                elif token.startswith("-"):
                    if "=" not in token and token in _PIP_OPTIONS_WITH_VALUE:
                        skip_next = True
                        editable = token in ("-e", "--editable")
                    continue
                direct = _pip_direct_reference(token)
                if direct is not None:
                    token = direct
                elif token.startswith((".", "/", "~")) or token.endswith((".txt", ".whl", ".zip", ".tar.gz")):
                    continue
                package_name = _explicit_requirement_package_name(token)
                if package_name is None and direct is None:
                    continue
                key = _normalize_distribution_name(package_name) if package_name else token
                has_version = any(op in token for op in ("==", ">=", "<=", "~=", "!=", ">", "<"))
                if occurrences is not None:
                    occurrences.append((key, token))
                if key not in by_name:
                    by_name[key] = token
                    order.append(key)
                elif has_version and not any(
                    op in by_name[key] for op in ("==", ">=", "<=", "~=", "!=", ">", "<")
                ):
                    by_name[key] = token

    return [by_name[key] for key in order]


# `pip install` options that change nothing about *what* gets installed.
_PIP_HARMLESS_OPTIONS = frozenset({
    "-q", "-qq", "-qqq", "--quiet", "-v", "-vv", "-vvv", "--verbose", "-U", "--upgrade", "--no-cache-dir",
    "--disable-pip-version-check", "--user", "--force-reinstall", "--ignore-installed", "-I",
    "--no-warn-script-location", "--progress-bar", "--timeout", "--retries", "--root-user-action",
    "--no-input", "--no-color", "--break-system-packages", "--yes", "-y",
})
_PIP_INDEX_OPTIONS = {"-i": "index", "--index-url": "index", "--extra-index-url": "extra"}


def redact_index_url(url):
    """`url` without the credentials of its userinfo: `https://user:token@host/simple` -> `https://***@host/simple`."""
    return re.sub(r"^([A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+@", r"\1***@", url)


def _redact_text(text):
    return re.sub(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+@", r"\1***@", text)


def pip_install_option_report(code_cells):
    """What the notebook's `!pip install` lines ask for beyond package names.

    Returns {"index_urls": [...], "extra_index_urls": [...], "findings": [(severity, subject, message)]}.
    `--index-url`/`-i` and `--extra-index-url` are carried (requirements.txt starts with them, so the image
    build resolves from the same index the notebook used); everything pip would honour that cannot be
    represented faithfully -- `-r`/`-c` files, local or editable paths, `--find-links`, `--no-deps`, `--pre`,
    unparsable lines -- is reported rather than silently dropped. Credentials in a URL are redacted in every
    finding."""
    index_urls: list[str] = []
    extra_urls: list[str] = []
    findings: list[tuple[str, str, str]] = []
    local_paths: list[str] = []
    for cell in code_cells:
        unsafe = _lines_inside_multiline_strings(cell)
        for match in _shell_install_matches(cell, _PIP_INSTALL_LINE_PATTERN, _SHELL_CELL_PIP_PATTERN):
            if cell.count("\n", 0, match.start()) + 1 in unsafe:
                continue
            line = match.group("args")
            try:
                tokens = shlex.split(line, comments=False)
            except ValueError:
                findings.append(("error", "pip", f"could not parse `pip install {_redact_text(line)}` (unbalanced quotes); "
                                                  "none of its packages are in requirements.txt"))
                continue
            for index, token in enumerate(tokens):
                if token.startswith("#"):
                    del tokens[index:]
                    break
            i = 0
            while i < len(tokens):
                token = tokens[i]
                i += 1
                if not token.startswith("-"):
                    if token.startswith((".", "/", "~")) and not token.endswith((".txt", ".whl", ".zip", ".tar.gz")):
                        if token not in local_paths:
                            local_paths.append(token)  # a directory: shipped by ship_local_packages
                    elif token.startswith((".", "/", "~")) or token.endswith((".txt", ".whl", ".zip", ".tar.gz")):
                        findings.append(("warning", token, f"`pip install {_redact_text(token)}` names a local path or archive; "
                                                           "it is not in requirements.txt, so the built image will not have it"))
                    continue
                name, eq, inline = token.partition("=")
                if not eq and name in _PIP_OPTIONS_WITH_VALUE and i < len(tokens):
                    inline = tokens[i]
                    i += 1
                value = inline if (eq or name in _PIP_OPTIONS_WITH_VALUE) else None
                kind = _PIP_INDEX_OPTIONS.get(name)
                if kind is not None:
                    if not value or not re.match(r"^https?://\S+$", value):
                        findings.append(("error", name, f"`{name} {_redact_text(value or '')}` is not an http(s) URL; it is not carried to requirements.txt"))
                    elif kind == "index":
                        if index_urls and value not in index_urls:
                            findings.append(("warning", name, "more than one --index-url in the notebook; pip uses the last one "
                                                              f"({redact_index_url(value)}), and so does requirements.txt"))
                        index_urls[:] = [value]
                    elif value not in extra_urls:
                        extra_urls.append(value)
                elif name in ("-r", "--requirement", "-c", "--constraint"):
                    findings.append(("error", value or name, f"`{name} {_redact_text(value or '')}` points at a file the compiler cannot "
                                     "read from a notebook; its packages are NOT in requirements.txt. List them with "
                                     "`# notebook-to-api: requires <spec>` directives"))
                elif name in ("-e", "--editable"):
                    if value and not _is_remote_pip_target(value):
                        if value not in local_paths:
                            local_paths.append(value)
                    elif not (value and _is_remote_pip_target(value)):
                        findings.append(("warning", value or name, f"editable install of local path '{_redact_text(value or '')}' is not "
                                         "in requirements.txt; the built image will not have it"))
                elif name not in _PIP_HARMLESS_OPTIONS:
                    findings.append(("warning", name, f"pip option `{name}"
                                     f"{' ' + _redact_text(value) if value else ''}` is not carried to requirements.txt; "
                                     "the build may resolve differently from the notebook"))
    return {"index_urls": index_urls, "extra_index_urls": extra_urls, "findings": findings, "local_paths": local_paths}


_LOCAL_PACKAGE_SKIP = shutil.ignore_patterns(
    ".git", "__pycache__", "*.pyc", ".env", ".env.*", "*.ipynb", ".ipynb_checkpoints", "node_modules", ".venv", "venv",
    "*.egg-info", "build", "dist", ".pytest_cache", ".mypy_cache")
_LOCAL_PACKAGE_MAX_BYTES = 50 * 1024 * 1024


def _local_package_metadata(directory):
    """(distribution name, [declared dependency specs], {import names}, problem or None) of a local package, read from
    its pyproject.toml, setup.cfg or setup.py without running any of its code. `problem` says why the declared
    dependencies could not be read (a setup.py that computes them)."""
    import configparser
    import tomllib

    name, dependencies, problem = None, None, None
    try:
        project = tomllib.loads((directory / "pyproject.toml").read_text(encoding="utf-8")).get("project")
    except (OSError, UnicodeDecodeError):
        project = None
    except tomllib.TOMLDecodeError as exc:
        project, problem = None, f"its pyproject.toml is not valid TOML ({exc})"
    if isinstance(project, dict):
        name = project.get("name")
        if "dependencies" not in (project.get("dynamic") or []):
            dependencies = [d for d in project.get("dependencies") or [] if isinstance(d, str)]
    if name is None or dependencies is None:
        config = configparser.ConfigParser(interpolation=None)
        try:
            config.read(directory / "setup.cfg", encoding="utf-8")
        except (configparser.Error, UnicodeDecodeError):
            config = configparser.ConfigParser(interpolation=None)
        name = name or config.get("metadata", "name", fallback=None)
        if dependencies is None and config.has_option("options", "install_requires"):
            dependencies = [line.strip() for line in config.get("options", "install_requires").split("\n") if line.strip()]
    if (name is None or dependencies is None) and (directory / "setup.py").is_file():
        try:
            tree = ast.parse((directory / "setup.py").read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
            tree = ast.Module(body=[], type_ignores=[])
        for call in ast.walk(tree):
            if not (isinstance(call, ast.Call) and (getattr(call.func, "id", None) or getattr(call.func, "attr", None)) == "setup"):
                continue
            for keyword_node in call.keywords:
                try:
                    value = ast.literal_eval(keyword_node.value)
                except ValueError:
                    if keyword_node.arg in ("install_requires", None):
                        problem = "its setup.py computes install_requires, which cannot be read without running it"
                    continue
                if keyword_node.arg == "name" and name is None and isinstance(value, str):
                    name = value
                elif keyword_node.arg == "install_requires" and dependencies is None:
                    dependencies = [value] if isinstance(value, str) else [str(item) for item in value]
    imports = set()
    for base in (directory, directory / "src"):
        if base.is_dir():
            imports |= {child.name for child in base.iterdir() if child.is_dir() and (child / "__init__.py").is_file()}
            imports |= {child.stem for child in base.glob("*.py") if child.stem not in {"setup", "conftest"}}
    return str(name or directory.name), dependencies or [], imports, problem if not dependencies else None


def plan_local_packages(local_paths, notebook_path):
    """What the local package directories a notebook pip-installed mean for the build, before anything is written:
    {"ship": [(folder name, Path)], "dependencies": [specs their metadata declares and no shipped package provides],
    "reserved": {normalized names that must never be fetched from a package index}, "problems": [(severity, message)]}.

    A refused path (missing, outside the notebook's folder, not a package) still reserves its name: pip would
    otherwise install whatever stranger's project holds that name on the index in place of the notebook's own code."""
    plan: dict[str, Any] = {"ship": [], "dependencies": [], "reserved": set(), "problems": []}
    problems = plan["problems"]
    root = Path(notebook_path).resolve().parent
    provided: set[str] = set()
    declared: list[tuple[str, str]] = []
    for raw in local_paths:
        shown = _redact_text(raw)
        raw = re.sub(r"\[[^\]]*\]$", "", raw)  # `./pkg[extra]`
        plan["reserved"].add(_normalize_distribution_name(os.path.basename(raw.rstrip("/")) or raw))
        try:
            candidate = (root / os.path.expanduser(raw)).resolve() if not os.path.isabs(raw) else Path(raw).resolve()
        except (OSError, RuntimeError):
            problems.append(("error", f"local package '{shown}' cannot be resolved"))
            continue
        is_package = candidate.is_dir() and any(
            (candidate / marker).is_file() for marker in ("pyproject.toml", "setup.py", "setup.cfg"))
        if is_package:
            name, dependencies, imports, unreadable = _local_package_metadata(candidate)
            plan["reserved"] |= {_normalize_distribution_name(n) for n in {name, *imports}}
        if not candidate.is_relative_to(root) or candidate == root:
            problems.append(("error", f"local package '{shown}' is outside the notebook's folder ({root}); it is not shipped"))
        elif not candidate.is_dir():
            problems.append(("error", f"local package '{shown}' does not exist beside the notebook; the image build would fail without it"))
        elif not is_package:
            problems.append(("error", f"local package '{shown}' has no pyproject.toml, setup.py or setup.cfg, so pip cannot install it"))
        else:
            size = sum(f.stat().st_size for f in candidate.rglob("*") if f.is_file() and not f.is_symlink())
            if size > _LOCAL_PACKAGE_MAX_BYTES:
                problems.append(("error", f"local package '{shown}' is larger than {_LOCAL_PACKAGE_MAX_BYTES >> 20} MiB; not shipped"))
                continue
            folder = re.sub(r"[^A-Za-z0-9_.-]", "_", candidate.name)
            if any(folder == other for other, _ in plan["ship"]):
                problems.append(("error", f"two local packages are both named '{folder}'; only the first is shipped"))
                continue
            plan["ship"].append((folder, candidate))
            provided.add(_normalize_distribution_name(name))
            declared += [(name, spec) for spec in dependencies]
            if unreadable:
                problems.append(("warning", f"the dependencies of local package '{shown}' are unknown: {unreadable}. List them with "
                                            "`# notebook-to-api: requires <spec>` directives"))
    for owner, spec in declared:
        dependency = _explicit_requirement_package_name(spec)
        if dependency is not None and _normalize_distribution_name(dependency) in provided:
            continue  # another shipped package provides it
        if dependency is None or "file:" in spec:
            problems.append(("error", f"local package '{owner}' depends on '{_redact_text(spec)}', which cannot be installed in the "
                                      "image; `pip install` that directory in the notebook as well so it is shipped"))
        elif _normalize_distribution_name(dependency) in plan["reserved"]:
            problems.append(("error", f"local package '{owner}' depends on local package '{dependency}', which is not shipped"))
        elif spec not in plan["dependencies"]:
            plan["dependencies"].append(spec)
    return plan


def local_dependency_requirements(dependencies, explicit_requirements):
    """requirements.txt lines for the dependencies shipped local packages declare. A `requires` directive for the same
    package wins; one constraint per package is kept with the others merged into it; a version installed here that
    satisfies it is pinned, else the version resolver (when on) picks one, so hash locking still works."""
    from importlib import metadata

    taken = {_normalize_distribution_name(name) for name in map(_explicit_requirement_package_name, explicit_requirements) if name}
    merged: dict[str, str] = {}
    for spec in dependencies:
        key = _normalize_distribution_name(_explicit_requirement_package_name(spec) or spec)
        if key in taken:
            continue
        constraint = re.match(r"^\s*[A-Za-z0-9._-]+\s*((?:[<>=!~]=?=?[^;,]+)(?:,[^;]+)?)$", spec)
        if key not in merged:
            merged[key] = spec.strip()
        elif constraint and ";" not in merged[key] and "@" not in merged[key]:
            joined = "," if _REQUIREMENT_HAS_VERSION.search(merged[key]) else ""
            merged[key] += joined + constraint.group(1).strip()
    lines, state = [], _RESOLUTION.get()
    for spec in merged.values():
        match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*([<>=!~].*)?$", spec)
        if match and "==" not in spec.replace("!==", ""):
            name, constraint_text = match.group(1), match.group(2) or ""
            version = None
            try:
                version = metadata.version(name)
                if constraint_text:
                    from packaging.specifiers import SpecifierSet

                    if not SpecifierSet(constraint_text).contains(version, prereleases=True):
                        version = None
            except Exception:  # noqa: BLE001 - not installed here, or a specifier only pip can judge
                version = None
            if version is None and state is not None:
                try:
                    version = state["resolver"]([spec]).get(_normalized_distribution_name(name))
                except Exception:  # noqa: BLE001 - offline: the declared range is kept, reported as unpinned later
                    version = None
            spec = f"{name}=={version}" if version else spec
        lines.append(spec)
    return lines


def ship_local_packages(plan, output_dir):
    """Copy the packages of a plan_local_packages() plan into `<output_dir>/local_packages/<name>/` so the image build
    context holds them; returns their folder names. Symlinks are never followed, and caches, VCS data, notebooks and
    .env files are left out."""
    target_root = os.path.join(output_dir, "local_packages")
    shutil.rmtree(target_root, ignore_errors=True)
    for name, source in plan["ship"]:
        shutil.copytree(source, os.path.join(target_root, name), symlinks=True, ignore=_LOCAL_PACKAGE_SKIP)
    if plan["ship"]:
        _write_local_package_integrity(output_dir)
    return [name for name, _ in plan["ship"]]


LOCAL_PACKAGE_INTEGRITY_FILE = "integrity.json"
LOCAL_PACKAGE_VERIFIER = "verify_integrity.py"
# Runs inside the image build, before pip installs the shipped packages: a package whose files differ from what the
# compile hashed (edited, swapped or partly copied build context) stops the build. Same digest as local_package_digests.
_LOCAL_PACKAGE_VERIFIER_SOURCE = '''"""Stop the image build when a shipped local package differs from what notebook-to-api compiled."""
import hashlib
import json
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))


def digest(base):
    found = hashlib.sha256()
    for folder, dirs, files in os.walk(base):
        dirs.sort()
        for name in sorted(files):
            path = os.path.join(folder, name)
            found.update(os.path.relpath(path, base).replace(os.sep, "/").encode("utf-8") + b"\\0")
            if os.path.islink(path):
                found.update(b"symlink:" + os.readlink(path).encode("utf-8"))
            else:
                with open(path, "rb") as handle:
                    found.update(handle.read())
            found.update(b"\\0")
    return found.hexdigest()


def main():
    with open(os.path.join(ROOT, "integrity.json"), encoding="utf-8") as handle:
        expected = json.load(handle)
    present = sorted(n for n in os.listdir(ROOT) if os.path.isdir(os.path.join(ROOT, n)) and n != "__pycache__")
    problems = [f"{n}: not in the build context" for n in sorted(expected) if n not in present]
    problems += [f"{n}: shipped but never compiled" for n in present if n not in expected]
    problems += [f"{n}: content changed since compile" for n in sorted(expected) if n in present and digest(os.path.join(ROOT, n)) != expected[n]]
    if problems:
        print("local package integrity check failed: " + "; ".join(problems) + ". Recompile the app.", file=sys.stderr)
        return 1
    print(f"local package integrity verified ({len(expected)} package(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def _write_local_package_integrity(output_dir):
    root = os.path.join(output_dir, "local_packages")
    with open(os.path.join(root, LOCAL_PACKAGE_INTEGRITY_FILE), "w", encoding="utf-8") as handle:
        json.dump(local_package_digests(output_dir), handle, indent=2, sort_keys=True)
        handle.write("\n")
    with open(os.path.join(root, LOCAL_PACKAGE_VERIFIER), "w", encoding="utf-8") as handle:
        handle.write(_LOCAL_PACKAGE_VERIFIER_SOURCE)


def pip_option_lines(report):
    """The requirements.txt option lines (`--index-url ...`, `--extra-index-url ...`) for a pip_install_option_report."""
    return [f"--index-url {u}" for u in report["index_urls"]] + [f"--extra-index-url {u}" for u in report["extra_index_urls"]]


_VERSION_OPERATORS = ("==", ">=", "<=", "~=", "!=", ">", "<", "===")


def dependency_reproducibility_findings(code_cells):
    """[(severity, package, message)] about how reproducible the notebook's *explicit* dependencies are.

    Three sources name dependencies: imports (inferred; pinned at compile time from what is installed),
    `# notebook-to-api: requires <spec>` directives (declared) and `!pip install` lines (notebook-install).
    The compiler already refuses two different `requires` specs for one package; this reports what it
    silently resolved instead: a `pip install` that disagrees with a `requires` directive (the directive
    wins), the same package installed at different versions in different cells (the first constraint wins),
    and specs that are not pinned to one version (`==`), which resolve to whatever PyPI publishes on the
    day of each build. A guessed or inferred version is never reported as declared."""
    findings = []
    declared: dict[str, str] = {}
    for cell in code_cells:
        unsafe = _lines_inside_multiline_strings(cell)
        for match in REQUIREMENT_DIRECTIVE_PATTERN.finditer(cell):
            if cell.count("\n", 0, match.start()) + 1 in unsafe:
                continue
            spec = match.group("spec").strip()
            name = _explicit_requirement_package_name(spec)
            if name is not None:
                declared.setdefault(_normalize_distribution_name(name), spec)
    installs: list[tuple[str, str]] = []
    _pip_install_specs(code_cells, installs)

    def pinned(spec):
        return "==" in spec or "===" in spec or " @ " in spec or spec.startswith(("git+", "http"))

    by_package: dict[str, list[str]] = {}
    for key, token in installs:
        by_package.setdefault(key, []).append(token)
    for key, tokens in by_package.items():
        distinct = list(dict.fromkeys(tokens))
        if len(distinct) > 1:
            findings.append((
                "error", key,
                f"installed with different constraints in different cells: {', '.join(distinct)}; only the first "
                "carrying a version is used, so the other cells' expectation is not what the app gets",
            ))
        if key in declared and declared[key] not in distinct:
            findings.append((
                "error", key,
                f"'# notebook-to-api: requires {declared[key]}' disagrees with the notebook's own pip install "
                f"{', '.join(distinct)}; the directive wins in requirements.txt",
            ))
    for key, spec in declared.items():
        if not pinned(spec):
            findings.append((
                "warning", key,
                f"declared as '{spec}', which is not pinned to one version (==); builds resolve it to whatever "
                "PyPI publishes that day",
            ))
    for key, tokens in by_package.items():
        if key not in declared and not any(pinned(t) for t in tokens):
            findings.append((
                "warning", key,
                f"installed in the notebook as '{tokens[0]}' without a pinned version (==); the build does "
                "not record which version the notebook was actually run with",
            ))
    report = pip_install_option_report(code_cells)
    findings.extend(report["findings"])
    if report["index_urls"] or report["extra_index_urls"]:
        urls = ", ".join(redact_index_url(u) for u in report["index_urls"] + report["extra_index_urls"])
        findings.append((
            "warning", "pip",
            f"requirements.txt carries the notebook's package index ({urls}); hash-locking resolves against the "
            "default index only, so the build is not hash-locked",
        ))
    return findings


# Recognizes a "# notebook-to-api: apt-requires <package>" comment
# directive anywhere in a code cell's raw source -- see
# _extract_explicit_apt_packages below for what it's for. Same matching
# rules as REQUIREMENT_DIRECTIVE_PATTERN above (leading whitespace
# allowed, "#" must start the line, matched against raw cell text rather
# than the AST) for the identical reason: usable indented inside a
# function body, immune to an unrelated inline comment merely containing
# this phrase elsewhere in a line, and invisible to `ast.parse` in the
# first place. Also same string-literal-safety treatment: a match inside
# a multi-line string is discarded by _extract_explicit_apt_packages
# below via _lines_inside_multiline_strings.
APT_REQUIREMENT_DIRECTIVE_PATTERN = re.compile(
    r"^\s*#\s*notebook-to-api:\s*apt-requires\s+(?P<package>\S+)\s*$",
    re.MULTILINE,
)


def _extract_explicit_apt_packages(code_cells):
    """Debian/Ubuntu (apt) package names a notebook author declares
    explicitly via a "# notebook-to-api: apt-requires <package>" comment
    directive, one per line, anywhere in any code cell -- in the order
    first seen, with exact-duplicate lines removed.

    REQUIREMENT_DIRECTIVE_PATTERN's own "requires" directive (above)
    already lets a notebook author hand-declare an extra requirements.txt
    line this tool's own import-scanning can't infer on its own -- but a
    requirements.txt line is still just a PyPI package name; it has no
    way to express a *system* library or build tool a notebook's own
    dependency needs already present *inside the image* before `pip
    install` (or the notebook's own code) can succeed at all: `psycopg2`
    (not the `-binary` wheel many production deployments deliberately
    avoid) needs libpq-dev and a C compiler just to build; `mysqlclient`
    needs default-libmysqlclient-dev; `weasyprint`/`playwright` each need
    a handful of native shared libraries; `opencv-python`'s own wheel
    installs cleanly but segfaults the moment it's actually imported
    inside python:3.x-slim, which never ships libgl1 at all. Before this,
    a notebook needing any of these had exactly one path to a working
    image: hand-editing the generated Dockerfile after every single
    compile to add the missing `apt-get install`, since this tool's own
    generated one only ever ran `pip install` against a base image with
    nothing beyond Python itself.

    Each matched <package> is written into the generated Dockerfile's own
    `apt-get install` line exactly as given (see apt_install_content,
    backend/generator/docker_generator.py) -- including an explicit
    version pin ("libpq-dev=13.11-0+deb12u1"), which is valid apt syntax
    this tool has no reason to second-guess, the identical "copied
    through verbatim" treatment _extract_explicit_requirements' own
    directive already gets.

    Unlike _extract_explicit_requirements, raises nothing for two
    directives naming the same package with different version pins --
    apt-get itself simply installs whichever mention comes last, not the
    hard "Double requirement given" failure pip raises for the analogous
    case, so there is no equivalent failure here worth catching this
    early.
    """
    packages = []
    seen = set()

    for cell in code_cells:

        unsafe_lines = _lines_inside_multiline_strings(cell)

        for match in APT_REQUIREMENT_DIRECTIVE_PATTERN.finditer(cell):

            if cell.count("\n", 0, match.start()) + 1 in unsafe_lines:
                continue

            package = match.group("package").strip()

            if not package or package in seen:
                continue

            seen.add(package)
            packages.append(package)

    # `!apt-get install ...` lines in the notebook name the system libraries
    # it needed in Jupyter's environment.
    for package in _apt_install_packages(code_cells):
        if package not in seen:
            seen.add(package)
            packages.append(package)

    # ...and some imports need a system library the slim base image lacks.
    for package in _import_implied_apt_packages(code_cells):
        if package not in seen:
            seen.add(package)
            packages.append(package)

    # pip clones a `git+https://...` requirement, and python:slim has no git.
    # A conflicting-requires ValueError is reported by its own check
    # (validate, compile); it must not abort apt-package discovery.
    try:
        explicit_specs = _extract_explicit_requirements(code_cells)
    except ValueError:
        explicit_specs = []

    if "git" not in seen and any(
        re.search(r"(?:^|@\s*)git\+", spec) for spec in explicit_specs
    ):
        packages.append("git")

    return packages


# A Hugging Face Hub model id: "org/name", no path-like parts.
HUB_MODEL_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*/[A-Za-z0-9][A-Za-z0-9_.\-]*$")
_HUB_LOADER_NAMES = frozenset({"from_pretrained", "SentenceTransformer", "CrossEncoder"})
_HUB_ID_KEYWORDS = ("pretrained_model_name_or_path", "model_name_or_path", "model_name", "model")


def _module_string_constants(code_cells):
    """Names the notebook assigns a plain string exactly once at top level
    (`MODEL_NAME = "bert-base-uncased"`, `MODEL: str = "org/name"`), mapped
    to that string. A name assigned anywhere else at top level, or twice,
    is dropped -- its value at a call site isn't knowable."""
    values: dict[str, Any] = {}
    rebound: set[str] = set()
    for cell in code_cells:
        try:
            body = ast.parse(cell).body
        except SyntaxError:
            continue
        for stmt in body:
            targets = (
                stmt.targets if isinstance(stmt, ast.Assign)
                else [stmt.target] if isinstance(stmt, (ast.AnnAssign, ast.AugAssign))
                else []
            )
            value = getattr(stmt, "value", None)
            for target in targets:
                names = [n.id for n in ast.walk(target) if isinstance(n, ast.Name)]
                literal = (
                    isinstance(target, ast.Name)
                    and isinstance(value, ast.Constant)
                    and isinstance(value.value, str)
                    and not isinstance(stmt, ast.AugAssign)
                )
                for ident in names:
                    if ident in values or ident in rebound or not literal:
                        rebound.add(ident)
                        values.pop(ident, None)
                    elif isinstance(value, ast.Constant):
                        values[ident] = value.value
    return values


def _hub_model_argument(call, name, constants=None):
    """The literal model id a Hub loader call names (directly or through a
    module-level string constant), else None."""
    if name == "pipeline":
        nodes = call.args[1:2] + [kw.value for kw in call.keywords if kw.arg == "model"]
    else:
        nodes = call.args[:1] + [kw.value for kw in call.keywords if kw.arg in _HUB_ID_KEYWORDS]
    for node in nodes:
        if isinstance(node, ast.Name) and constants and node.id in constants:
            node = ast.Constant(value=constants[node.id])
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value
            if HUB_MODEL_ID_PATTERN.match(value) and ".." not in value:
                return value
            if _BARE_HUB_ID_PATTERN.match(value):
                # sentence-transformers resolves a bare name under its own
                # org; transformers resolves legacy bare ids
                # ("bert-base-uncased") itself.
                if name in ("SentenceTransformer", "CrossEncoder"):
                    return (
                        f"sentence-transformers/{value}" if name == "SentenceTransformer"
                        else f"cross-encoder/{value}"
                    )
                if "-" in value:
                    return value
    return None


# A bare Hub id: "all-MiniLM-L6-v2", "bert-base-uncased" -- lowercase-led,
# no path separators or file extension. A local folder with such a name only
# costs a build warning (prefetch failures never fail the build).
_BARE_HUB_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]*(?:\.[0-9]+)?(?:-[A-Za-z0-9_]+)*$")


_HUB_FILENAME_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-/]*$")


def _hub_download_target(call, name):
    """"org/name" for a literal `snapshot_download("org/name")`, or
    "org/name#file" for `hf_hub_download(repo_id="org/name",
    filename="model.joblib")` -- a single-file download the Dockerfile
    repeats as such -- else None. Only model repos (no repo_type=)."""
    if any(kw.arg == "repo_type" for kw in call.keywords):
        return None
    keywords = {kw.arg: kw.value for kw in call.keywords if kw.arg}
    repo = call.args[0] if call.args else keywords.get("repo_id")
    if not (isinstance(repo, ast.Constant) and isinstance(repo.value, str)):
        return None
    if not HUB_MODEL_ID_PATTERN.match(repo.value) or ".." in repo.value:
        return None
    if name == "snapshot_download":
        return repo.value
    filename = call.args[1] if len(call.args) > 1 else keywords.get("filename")
    if (
        isinstance(filename, ast.Constant) and isinstance(filename.value, str)
        and _HUB_FILENAME_PATTERN.match(filename.value) and ".." not in filename.value
    ):
        return f"{repo.value}#{filename.value}"
    return None


_TIMM_MODEL_PATTERN = re.compile(
    r"^(?:hf[-_]hub:[A-Za-z0-9][\w.\-]*/[A-Za-z0-9][\w.\-]*|[a-z0-9][a-z0-9_.\-]*)$"
)


def _timm_pretrained_target(call):
    """"timm:<name>" for `timm.create_model("resnet50", pretrained=True)`
    with a literal name (timm fetches the weights from the Hub), else
    None."""
    keywords = {kw.arg: kw.value for kw in call.keywords if kw.arg}
    pretrained = keywords.get("pretrained")
    if not (isinstance(pretrained, ast.Constant) and pretrained.value is True):
        return None
    model = call.args[0] if call.args else keywords.get("model_name")
    if isinstance(model, ast.Constant) and isinstance(model.value, str) \
            and _TIMM_MODEL_PATTERN.match(model.value) and ".." not in model.value:
        return f"timm:{model.value}"
    return None


# load_dataset builders that read local files instead of a Hub dataset.
_LOCAL_DATASET_BUILDERS = frozenset({
    "csv", "json", "parquet", "text", "arrow", "imagefolder", "audiofolder",
    "pandas", "sql", "webdataset", "xml",
})


def _hub_dataset_target(call):
    """"dataset:<id>[:<config>]" for a literal Hub `load_dataset("imdb")` /
    `load_dataset("glue", "mrpc")` / `load_dataset(path="org/name")`, else
    None -- local-file builders and `data_files=`/`data_dir=` loads read
    files the compile ships instead."""
    keywords = {kw.arg: kw.value for kw in call.keywords if kw.arg}
    if "data_files" in keywords or "data_dir" in keywords:
        return None
    path = call.args[0] if call.args else keywords.get("path")
    if not (isinstance(path, ast.Constant) and isinstance(path.value, str)):
        return None
    value = path.value
    if value in _LOCAL_DATASET_BUILDERS or ".." in value:
        return None
    if not (HUB_MODEL_ID_PATTERN.match(value) or re.match(r"^[A-Za-z0-9][\w.\-]*$", value)):
        return None
    config = call.args[1] if len(call.args) > 1 else keywords.get("name")
    if config is None:
        return f"dataset:{value}"
    if isinstance(config, ast.Constant) and isinstance(config.value, str) \
            and re.match(r"^[A-Za-z0-9][\w.\-]*$", config.value):
        return f"dataset:{value}:{config.value}"
    return None


# faster-whisper model sizes -> the CTranslate2 repo it downloads from the
# Hub (WhisperModel("base") reads Systran/faster-whisper-base).
_FASTER_WHISPER_SIZES = frozenset({
    "tiny", "tiny.en", "base", "base.en", "small", "small.en", "medium", "medium.en",
    "large-v1", "large-v2", "large-v3", "large", "distil-large-v2", "distil-large-v3",
    "distil-medium.en", "distil-small.en",
})


# What `transformers.pipeline("<task>")` downloads when no model is named
# (the task's default checkpoint, per transformers' SUPPORTED_TASKS).
_DEFAULT_PIPELINE_MODELS = {
    "sentiment-analysis": "distilbert/distilbert-base-uncased-finetuned-sst-2-english",
    "text-classification": "distilbert/distilbert-base-uncased-finetuned-sst-2-english",
    "ner": "dbmdz/bert-large-cased-finetuned-conll03-english",
    "token-classification": "dbmdz/bert-large-cased-finetuned-conll03-english",
    "question-answering": "distilbert/distilbert-base-cased-distilled-squad",
    "fill-mask": "distilbert/distilroberta-base",
    "summarization": "sshleifer/distilbart-cnn-12-6",
    "text-generation": "openai-community/gpt2",
    "zero-shot-classification": "facebook/bart-large-mnli",
    "image-classification": "google/vit-base-patch16-224",
    "automatic-speech-recognition": "facebook/wav2vec2-base-960h",
    "feature-extraction": "distilbert/distilbert-base-cased",
    "object-detection": "facebook/detr-resnet-50",
    "image-segmentation": "facebook/detr-resnet-50-panoptic",
    "depth-estimation": "Intel/dpt-large",
    "audio-classification": "superb/wav2vec2-base-superb-ks",
    "zero-shot-image-classification": "openai/clip-vit-base-patch32",
    "zero-shot-object-detection": "google/owlvit-base-patch32",
    "table-question-answering": "google/tapas-base-finetuned-wtq",
    "document-question-answering": "impira/layoutlm-document-qa",
}


def _default_pipeline_model(call):
    """The default Hub checkpoint of a literal `pipeline("sentiment-analysis")`
    that names no model (positionally or by keyword), else None -- a call
    that passes `model=` as anything non-literal downloads something we
    can't know, so it is left alone."""
    if len(call.args) > 1 or any(kw.arg in ("model", "config", "tokenizer") or kw.arg is None for kw in call.keywords):
        return None
    task = call.args[0] if call.args else next((kw.value for kw in call.keywords if kw.arg == "task"), None)
    if isinstance(task, ast.Constant) and isinstance(task.value, str):
        return _DEFAULT_PIPELINE_MODELS.get(task.value)
    return None


def _faster_whisper_target(call, cell):
    """The Hub repo for a literal `faster_whisper.WhisperModel("base")` (a
    size name, or an explicit "org/name" id), else None. A local model
    directory or a non-literal argument names nothing to prefetch."""
    if "faster_whisper" not in cell:
        return None
    node = call.args[0] if call.args else next(
        (kw.value for kw in call.keywords if kw.arg == "model_size_or_path"), None
    )
    if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
        return None
    value = node.value
    if value in _FASTER_WHISPER_SIZES:
        if value == "large":
            value = "large-v3"
        prefix = "faster-distil-whisper-" if value.startswith("distil-") else "faster-whisper-"
        return f"Systran/{prefix}{value.removeprefix('distil-')}"
    if HUB_MODEL_ID_PATTERN.match(value) and ".." not in value:
        return value
    return None


def hub_model_ids(code_cells):
    """Hugging Face Hub model ids (first-seen order, unique) the notebook
    loads by literal "org/name" id -- `AutoModel.from_pretrained(...)`,
    `pipeline("task", model=...)`, `SentenceTransformer(...)`,
    `snapshot_download(...)` -- plus "org/name#file" single-file
    `hf_hub_download` targets, the default checkpoint of a model-less
    `pipeline("sentiment-analysis")`, a model id held in a module-level string
    constant, and the Systran repo behind each literal
    `faster_whisper.WhisperModel("base")`, anywhere, for the Dockerfile to
    prefetch at build time."""
    found = []
    constants = _module_string_constants(code_cells)
    for cell in code_cells:
        try:
            tree = ast.parse(cell)
        except SyntaxError:
            continue
        aliases = _import_aliases(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            _, name, _ = _call_label(node.func)
            raw_label, raw_name, raw_base = _call_label(node.func)
            if raw_label and _resolve_import_alias(
                raw_label, raw_name, raw_base, aliases
            )[0] in ("timm.create_model", "create_model"):
                timm_model = _timm_pretrained_target(node)
                if timm_model and timm_model not in found:
                    found.append(timm_model)
                continue
            if name == "WhisperModel":
                model = _faster_whisper_target(node, cell)
                if model and model not in found:
                    found.append(model)
                continue
            if name == "load_dataset":
                dataset = _hub_dataset_target(node)
                if dataset and dataset not in found:
                    found.append(dataset)
                continue
            if name in ("snapshot_download", "hf_hub_download"):
                model = _hub_download_target(node, name)
                if model and model not in found:
                    found.append(model)
                continue
            if name not in _HUB_LOADER_NAMES and name != "pipeline":
                continue
            model = _hub_model_argument(node, name, constants)
            if model is None and name == "pipeline" and "transformers" in cell:
                model = _default_pipeline_model(node)
            if model and model not in found:
                found.append(model)
    return found


# spaCy pipeline packages ("en_core_web_sm", "xx_ent_wiki_sm") and NLTK
# data ids ("punkt", "averaged_perceptron_tagger_eng").
_SPACY_PIPELINE_PATTERN = re.compile(r"^[a-z]{2,3}_[a-z0-9]+_[a-z0-9]+_(sm|md|lg|trf)$")
# tiktoken encodings ("cl100k_base") and the model names it maps ("gpt-4o").
# gensim-data model names ("glove-wiki-gigaword-50", "word2vec-google-news-300").
_GENSIM_MODEL_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.\-]*$")
def _keras_application_call(call, name, aliases):
    """A one-liner repeating a Keras application load that downloads
    ImageNet weights -- `tf.keras.applications.ResNet50()` (weights default
    to "imagenet"), `keras.applications.MobileNetV2(include_top=False)` --
    with only its weights/include_top arguments, else None."""
    dotted = ast.unparse(call.func)
    origin = aliases.get(dotted.split(".")[0], "")
    full = f"{origin}.{dotted.split('.', 1)[1]}" if origin and "." in dotted else (origin or dotted)
    if ".applications" not in f".{full}" or not name or not name[0].isupper():
        return None
    keywords = {kw.arg: kw.value for kw in call.keywords if kw.arg}
    weights = keywords.get("weights")
    if weights is not None and not (isinstance(weights, ast.Constant) and weights.value == "imagenet"):
        return None
    include_top = keywords.get("include_top")
    if include_top is not None and not (
        isinstance(include_top, ast.Constant) and isinstance(include_top.value, bool)
    ):
        return None
    root = "tensorflow" if full.startswith(("tf.", "tensorflow.")) else "keras"
    args = "weights='imagenet'" + (
        f", include_top={str(include_top.value)}" if include_top is not None else ""
    )
    module = "tensorflow as tf; tf.keras" if root == "tensorflow" else "keras; keras"
    return f"import {module}.applications.{name}({args})"


# scikit-learn dataset loaders that download on first call (the bundled
# load_* ones don't), cached under SCIKIT_LEARN_DATA.
_SKLEARN_FETCHERS = frozenset({
    "fetch_20newsgroups", "fetch_20newsgroups_vectorized", "fetch_california_housing",
    "fetch_covtype", "fetch_kddcup99", "fetch_lfw_pairs", "fetch_lfw_people",
    "fetch_olivetti_faces", "fetch_openml", "fetch_rcv1", "fetch_species_distributions",
})


def _sklearn_fetch_call(call, name, aliases, cell):
    """A one-liner repeating a `sklearn.datasets.fetch_*` call with only its
    literal arguments, else None -- when an argument isn't a safe literal,
    the dataset can't be known at build time, or the call sets `data_home`
    (the notebook picked its own cache) or `download_if_missing=False`."""
    if name not in _SKLEARN_FETCHERS or "sklearn" not in cell:
        return None
    if isinstance(call.func, ast.Attribute):
        owner = ast.unparse(call.func.value)
        if "datasets" not in aliases.get(owner, owner):
            return None
    if any(kw.arg is None or kw.arg in ("data_home", "download_if_missing") for kw in call.keywords):
        return None
    if any(isinstance(arg, ast.Starred) for arg in call.args):
        return None
    parts = []
    for node in call.args:
        source = "None" if isinstance(node, ast.Constant) and node.value is None else _safe_literal_source(node)
        if source is None:
            return None
        parts.append(source)
    keywords = {}
    for kw in call.keywords:
        source = "None" if isinstance(kw.value, ast.Constant) and kw.value.value is None else _safe_literal_source(kw.value)
        if source is None:
            return None
        keywords[kw.arg] = source
    if name == "fetch_openml" and not (call.args or {"name", "data_id"} & keywords.keys()):
        return None
    parts += [f"{key}={value}" for key, value in keywords.items()]
    return f"from sklearn.datasets import {name}; {name}({', '.join(parts)})"


# EasyOCR language codes ("en", "ch_sim").
_EASYOCR_LANG_PATTERN = re.compile(r"^[a-z]{2,3}(_[a-z]+)?$")
_TIKTOKEN_ENCODING_PATTERN = re.compile(r"^[a-z0-9_]+$")
_TIKTOKEN_MODEL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]*$")
_NLTK_PACKAGE_PATTERN = re.compile(r"^[a-z][a-z0-9_.\-]*$")
# openai-whisper checkpoint names ("base", "large-v3", "small.en"); a path
# to a local .pt file has a slash and is shipped as data instead.
_WHISPER_MODEL_PATTERN = re.compile(r"^[a-z0-9][a-z0-9.\-]*$")


# `!python -m spacy download en_core_web_sm` / `!spacy download ...` lines
# (commented out by the parser) install a pipeline the compiled app lacks.
_SPACY_SHELL_DOWNLOAD_PATTERN = re.compile(
    r"^#[ \t]*!(?:[ \t]*python[0-9.]*[ \t]+-m)?[ \t]*spacy[ \t]+download[ \t]+"
    r"(?P<name>[A-Za-z0-9_]+)[ \t]*(?:--.*)?$",
    re.MULTILINE,
)


_OPEN_CLIP_LOADERS = frozenset({
    "open_clip.create_model", "open_clip.create_model_and_transforms",
    "open_clip.create_model_from_pretrained",
})


def _open_clip_call(call):
    """A one-liner loading the checkpoint a literal `open_clip.create_model*
    ("ViT-B-32", pretrained="laion2b_s34b_b79k")` call downloads, else None
    -- for a missing/empty `pretrained` (random weights), a local file path
    or any non-literal argument nothing is downloaded or knowable."""
    keywords = {kw.arg: kw.value for kw in call.keywords if kw.arg}
    model = call.args[0] if call.args else keywords.get("model_name")
    pretrained = call.args[1] if len(call.args) > 1 else keywords.get("pretrained")
    if not (isinstance(model, ast.Constant) and isinstance(model.value, str)):
        return None
    model_source = _safe_literal_source(model)
    if model_source is None:
        return None
    if model.value.startswith("hf-hub:"):
        return f"import open_clip; open_clip.create_model({model_source})"
    source = _safe_literal_source(pretrained) if pretrained is not None else None
    if source is None or not isinstance(pretrained, ast.Constant) or not pretrained.value:
        return None
    if not isinstance(pretrained.value, str) or ("/" in pretrained.value and not pretrained.value.startswith("hf-hub:")):
        return None
    return f"import open_clip; open_clip.create_model({model_source}, pretrained={source})"


# rembg model names ("u2net", "isnet-general-use", "birefnet-general").
_REMBG_MODEL_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_\-]*$")
# Stanza language codes ("en", "zh-hans").
_STANZA_LANG_PATTERN = re.compile(r"^[a-z]{2,3}(-[a-z]+)?$")


def _is_spacy_cli_download(func, aliases):
    """True for `spacy.cli.download(...)`, or `download(...)` after
    `from spacy.cli import download` (also renamed)."""
    dotted = ast.unparse(func)
    head, _, rest = dotted.partition(".")
    return f"{aliases.get(head, head)}{'.' + rest if rest else ''}" == "spacy.cli.download"


def language_data_packages(code_cells):
    """{"spacy": [...], "nltk": [...]} (first-seen order, unique) for the
    spaCy pipelines a notebook loads by package name (`spacy.load(
    "en_core_web_sm")`) and the NLTK data it downloads (`nltk.download(
    "punkt")`, `nltk.download(["stopwords", "wordnet"])`), plus the
    tiktoken encodings it loads by name (`tiktoken.get_encoding(
    "cl100k_base")`, "tiktoken") or by model (`tiktoken.encoding_for_model(
    "gpt-4o")`, "tiktoken_models") and each literal language list an
    `easyocr.Reader(["en"])` loads models for ("easyocr") and the gensim-data
    models `gensim.downloader.load("glove-wiki-gigaword-50")` fetches
    ("gensim"), Keras application ImageNet weights ("keras") and the
    openai-whisper checkpoints `whisper.load_model("base")` fetches
    ("whisper") and the scikit-learn datasets `fetch_california_housing()`
    downloads ("sklearn", as one-liners) and the Stanza language models
    `stanza.download("en")` / `stanza.Pipeline("en")` fetch ("stanza") and the
    official weights file `YOLO("yolov8n.pt")` downloads on first use
    ("ultralytics") and the rembg segmentation models `rembg.remove(image)`
    (default "u2net") and `rembg.new_session("isnet-general-use")` fetch
    ("rembg") and the pretrained OpenCLIP checkpoints
    `open_clip.create_model_and_transforms("ViT-B-32", pretrained="openai")`
    downloads ("open_clip", as one-liners), for the
    Dockerfile to install at build time (see language_data_content)."""
    found: dict[str, list[Any]] = {
        "spacy": [], "nltk": [], "tiktoken": [], "tiktoken_models": [], "easyocr": [],
        "gensim": [], "keras": [], "whisper": [], "sklearn": [], "stanza": [], "ultralytics": [], "rembg": [], "open_clip": [],
    }

    def add(kind, value, pattern):
        if isinstance(value, str) and pattern.match(value) and value not in found[kind]:
            found[kind].append(value)

    for cell in code_cells:
        for match in _SPACY_SHELL_DOWNLOAD_PATTERN.finditer(cell):
            add("spacy", match.group("name"), _SPACY_PIPELINE_PATTERN)
        try:
            tree = ast.parse(cell)
        except SyntaxError:
            continue
        aliases = _import_aliases(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if _is_spacy_cli_download(node.func, aliases):
                target = node.args[0] if node.args else next(
                    (kw.value for kw in node.keywords if kw.arg == "model"), None
                )
                if isinstance(target, ast.Constant):
                    add("spacy", target.value, _SPACY_PIPELINE_PATTERN)
                continue
            label, name, base = _call_label(node.func)
            if label is None:
                continue
            label, name, base = _resolve_import_alias(label, name, base, aliases)
            argument = node.args[0] if node.args else next(
                (kw.value for kw in node.keywords if kw.arg in ("name", "info_or_id")), None
            )
            if label == "spacy.load" and isinstance(argument, ast.Constant):
                add("spacy", argument.value, _SPACY_PIPELINE_PATTERN)
            elif label == "downloader.load" and isinstance(argument, ast.Constant) and (
                "gensim.downloader" in aliases.values()
                or ast.unparse(node.func) == "gensim.downloader.load"
            ):
                add("gensim", argument.value, _GENSIM_MODEL_PATTERN)
            elif _keras_application_call(node, name, aliases):
                snippet = _keras_application_call(node, name, aliases)
                if snippet not in found["keras"]:
                    found["keras"].append(snippet)
            elif label in ("stanza.download", "stanza.Pipeline") and (
                "stanza" in aliases.values() or "stanza" in cell
            ):
                lang = node.args[0] if node.args else next(
                    (kw.value for kw in node.keywords if kw.arg == "lang"), None
                )
                if isinstance(lang, ast.Constant) and not any(
                    kw.arg == "download_method" and not (
                        isinstance(kw.value, ast.Attribute) and "DOWNLOAD" in kw.value.attr.upper()
                    )
                    for kw in node.keywords
                ):
                    add("stanza", lang.value, _STANZA_LANG_PATTERN)
            elif label in _OPEN_CLIP_LOADERS:
                snippet = _open_clip_call(node)
                if snippet and snippet not in found["open_clip"]:
                    found["open_clip"].append(snippet)
            elif label in ("rembg.new_session", "rembg.remove"):
                if label == "rembg.new_session":
                    model = node.args[0] if node.args else next(
                        (kw.value for kw in node.keywords if kw.arg == "model_name"), None
                    )
                    if model is None:
                        add("rembg", "u2net", _REMBG_MODEL_PATTERN)
                    elif isinstance(model, ast.Constant):
                        add("rembg", model.value, _REMBG_MODEL_PATTERN)
                elif not any(kw.arg == "session" for kw in node.keywords) and len(node.args) < 2:
                    add("rembg", "u2net", _REMBG_MODEL_PATTERN)  # remove() builds the default session
            elif name in ("YOLO", "RTDETR") and "ultralytics" in cell:
                weights = node.args[0] if node.args else next(
                    (kw.value for kw in node.keywords if kw.arg == "model"), None
                )
                if isinstance(weights, ast.Constant):
                    add("ultralytics", weights.value, _AUTO_DOWNLOADED_YOLO)
            elif _sklearn_fetch_call(node, name, aliases, cell):
                snippet = _sklearn_fetch_call(node, name, aliases, cell)
                if snippet not in found["sklearn"]:
                    found["sklearn"].append(snippet)
            elif label == "whisper.load_model":
                model = argument if node.args else next(
                    (kw.value for kw in node.keywords if kw.arg == "name"), None
                )
                if isinstance(model, ast.Constant):
                    add("whisper", model.value, _WHISPER_MODEL_PATTERN)
            elif label == "easyocr.Reader":
                langs = node.args[0] if node.args else next(
                    (kw.value for kw in node.keywords if kw.arg == "lang_list"), None
                )
                codes = [
                    item.value for item in getattr(langs, "elts", [])
                    if isinstance(item, ast.Constant) and isinstance(item.value, str)
                ]
                if (
                    isinstance(langs, (ast.List, ast.Tuple)) and codes
                    and len(codes) == len(langs.elts)
                    and all(_EASYOCR_LANG_PATTERN.match(code) for code in codes)
                    and codes not in found["easyocr"]
                ):
                    found["easyocr"].append(codes)
            elif label == "tiktoken.get_encoding" and isinstance(argument, ast.Constant):
                add("tiktoken", argument.value, _TIKTOKEN_ENCODING_PATTERN)
            elif label == "tiktoken.encoding_for_model":
                model = node.args[0] if node.args else next(
                    (kw.value for kw in node.keywords if kw.arg == "model_name"), None
                )
                if isinstance(model, ast.Constant):
                    add("tiktoken_models", model.value, _TIKTOKEN_MODEL_PATTERN)
            elif label == "nltk.download" and argument is not None:
                values = argument.elts if isinstance(argument, (ast.List, ast.Tuple)) else [argument]
                for value in values:
                    if isinstance(value, ast.Constant):
                        add("nltk", value.value, _NLTK_PACKAGE_PATTERN)
    for package in _implied_nltk_packages(code_cells):
        add("nltk", package, _NLTK_PACKAGE_PATTERN)
    return found


# NLTK data a notebook uses without downloading it there (it was fetched
# once on the author's machine): `stopwords.words("english")`,
# `word_tokenize(...)`, `WordNetLemmatizer()`. The container has none of
# it, so each raised LookupError.
_NLTK_IMPLIED_DATA = {
    "word_tokenize": ("punkt", "punkt_tab"),
    "sent_tokenize": ("punkt", "punkt_tab"),
    "pos_tag": ("averaged_perceptron_tagger_eng",),
    "WordNetLemmatizer": ("wordnet", "omw-1.4"),
    "ne_chunk": ("maxent_ne_chunker_tab", "words"),
    "SentimentIntensityAnalyzer": ("vader_lexicon",),
}
_NLTK_CORPUS_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
# TextBlob's sentiment, tagging, noun phrases and spelling all read NLTK
# corpora that `python -m textblob.download_corpora` fetches once on the
# author's machine (the "lite" set); the container has none of them.
_TEXTBLOB_NLTK_DATA = (
    "brown", "punkt", "punkt_tab", "wordnet", "omw-1.4",
    "averaged_perceptron_tagger", "averaged_perceptron_tagger_eng",
)


def _implied_nltk_packages(code_cells):
    """NLTK data ids (first-seen order) that cells importing nltk (or
    textblob, see _TEXTBLOB_NLTK_DATA) need implicitly: `nltk.corpus` readers (`from nltk.corpus import stopwords`,
    `nltk.corpus.wordnet`) and the helpers in _NLTK_IMPLIED_DATA."""
    packages = []
    for cell in code_cells:
        if "nltk" not in cell and "textblob" not in cell:
            continue
        try:
            tree = ast.parse(cell)
        except SyntaxError:
            continue
        if any(
            isinstance(node, ast.Import) and any(a.name.partition(".")[0] == "textblob" for a in node.names)
            or isinstance(node, ast.ImportFrom) and not node.level
            and (node.module or "").partition(".")[0] == "textblob"
            for node in ast.walk(tree)
        ):
            for package in _TEXTBLOB_NLTK_DATA:
                if package not in packages:
                    packages.append(package)
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.ImportFrom) and node.module == "nltk.corpus":
                names = [("corpus", alias.name) for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith("nltk"):
                names = [("helper", alias.name) for alias in node.names]
            elif (
                isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute)
                and node.value.attr == "corpus" and isinstance(node.value.value, ast.Name)
                and node.value.value.id == "nltk"
            ):
                names = [("corpus", node.attr)]
            elif (
                isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and node.value.id == "nltk"
            ):
                names = [("helper", node.attr)]
            for kind, name in names:
                if kind == "corpus":
                    implied: tuple[str, ...] = (name,) if _NLTK_CORPUS_PATTERN.match(name) else ()
                    if name == "wordnet":
                        implied = ("wordnet", "omw-1.4")
                else:
                    implied = _NLTK_IMPLIED_DATA.get(name, ())
                for package in implied:
                    if package not in packages:
                        packages.append(package)
    return packages


# Literal values safe to repeat inside a Dockerfile `RUN python -c "..."`.
_SAFE_LITERAL_PATTERN = re.compile(r"^[A-Za-z0-9_.:/\-]+$")
_TORCH_HUB_REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+(:[A-Za-z0-9_.\-]+)?$")


def _safe_literal_source(node):
    """Python source for a literal argument that downloads the same
    weights at build time -- a str/bool/int constant, or a torchvision
    weights enum like `ResNet50_Weights.DEFAULT` (passed as its string
    name, which torchvision accepts) -- else None."""
    if isinstance(node, ast.Constant):
        value = node.value
        if isinstance(value, bool) or (isinstance(value, int) and not isinstance(value, bool)):
            return repr(value)
        if isinstance(value, str) and _SAFE_LITERAL_PATTERN.match(value):
            return repr(value)
        return None
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        text = f"{node.value.id}.{node.attr}"
        return repr(text) if node.value.id.endswith("_Weights") else None
    return None


def _torch_call_source(call, prefix, kind):
    """`prefix(<literal args>)` repeating `call`'s arguments, or None when
    any argument isn't a safe literal or the call downloads nothing."""
    args = [_safe_literal_source(arg) for arg in call.args]
    keywords = {kw.arg: _safe_literal_source(kw.value) for kw in call.keywords if kw.arg}
    if None in args or None in keywords.values() or len(keywords) != len(call.keywords):
        return None
    if kind == "torchvision":
        downloads = keywords.get("weights") not in (None, "None") or keywords.get("pretrained") == "True"
        if args or not downloads:
            return None
    rendered = ", ".join(args + [f"{key}={value}" for key, value in keywords.items()])
    return f"{prefix}({rendered})"


# Where torchvision's pretrained builders live: classification at the top,
# the rest in task submodules (`models.detection.fasterrcnn_resnet50_fpn`).
_TORCHVISION_MODEL_MODULES = frozenset({
    "torchvision.models", "torchvision.models.detection", "torchvision.models.segmentation",
    "torchvision.models.video", "torchvision.models.optical_flow",
})


# torchaudio pipeline bundles (WAV2VEC2_ASR_BASE_960H, HUBERT_BASE, ...)
# download their checkpoint into TORCH_HOME on `.get_model()`.
_TORCHAUDIO_BUNDLE_PATTERN = re.compile(r"^torchaudio\.pipelines\.[A-Z][A-Z0-9_]*$")


def torch_weight_prefetches(code_cells):
    """Python one-liners (first-seen order, unique) that download the
    pretrained weights the notebook loads -- `torchvision.models.resnet50(
    weights="DEFAULT")` / `(pretrained=True)` and `torch.hub.load(
    "ultralytics/yolov5", "yolov5s")`, including the detection, segmentation,
    video and optical_flow builders and torchaudio's
    `pipelines.WAV2VEC2_ASR_BASE_960H.get_model()` bundles -- for the Dockerfile to run at build
    time, so a container start doesn't fetch them again (or fail offline).
    Only calls whose arguments are all literals are repeated."""
    found = []
    for cell in code_cells:
        try:
            tree = ast.parse(cell)
        except SyntaxError:
            continue
        aliases = _import_aliases(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            dotted = ast.unparse(func)
            label, name, base = _call_label(func)
            source = None
            if dotted == "torch.hub.load" or (
                label is not None
                and _resolve_import_alias(label, name, base, aliases)[0] == "hub.load"
                and aliases.get(base or name, "").startswith("torch.hub")
            ):
                repo = node.args[0] if node.args else None
                if isinstance(repo, ast.Constant) and isinstance(repo.value, str) \
                        and _TORCH_HUB_REPO_PATTERN.match(repo.value):
                    source = _torch_call_source(node, "torch.hub.load", "hub")
                    source = source and f"import torch; {source}"
            elif name == "get_model" and isinstance(func, ast.Attribute) and not node.args and not node.keywords:
                head, _, rest = ast.unparse(func.value).partition(".")
                bundle = f"{aliases.get(head, head)}{'.' + rest if rest else ''}"
                if _TORCHAUDIO_BUNDLE_PATTERN.match(bundle):
                    source = f"import torchaudio; torchaudio.pipelines.{bundle.rpartition('.')[2]}.get_model()"
            else:
                module, _, model = dotted.rpartition(".")
                if not module and name in aliases:
                    module, _, model = aliases[name].rpartition(".")
                elif module in aliases:
                    module = aliases[module]
                if module in _TORCHVISION_MODEL_MODULES and model.isidentifier() and model.islower():
                    source = _torch_call_source(node, f"m.{model}", "torchvision")
                    source = source and f"import {module} as m; {source}"
            if source and source not in found:
                found.append(source)
    return found


# System libraries python:3.x-slim lacks that an import needs at runtime:
# the wheel installs fine, then `import cv2` fails on libGL.so.1, lightgbm
# on libgomp.so.1, soundfile on libsndfile, pydub/whisper shell out to
# ffmpeg, pytesseract to tesseract. Jupyter's environment already had them.
IMPORT_APT_PACKAGES = {
    "cv2": ("libgl1", "libglib2.0-0"),
    # Packages that depend on the GUI build of OpenCV (opencv-python /
    # opencv-contrib-python, not -headless) and import cv2 themselves, so a
    # notebook that never writes `import cv2` still fails on libGL.so.1.
    "ultralytics": ("libgl1", "libglib2.0-0"),
    "mediapipe": ("libgl1", "libglib2.0-0"),
    "deepface": ("libgl1", "libglib2.0-0"),
    "supervision": ("libgl1", "libglib2.0-0"),
    "paddleocr": ("libgl1", "libglib2.0-0"),
    "imgaug": ("libgl1", "libglib2.0-0"),
    "lightgbm": ("libgomp1",),
    "soundfile": ("libsndfile1",),
    "librosa": ("libsndfile1", "ffmpeg"),
    "pydub": ("ffmpeg",),
    "whisper": ("ffmpeg",),
    "moviepy": ("ffmpeg",),
    "pytesseract": ("tesseract-ocr",),
    # tesserocr links libtesseract: pip compiles it from source against these
    # headers (and needs a compiler) in python:3.x-slim.
    "tesserocr": ("build-essential", "pkg-config", "tesseract-ocr", "libtesseract-dev", "libleptonica-dev"),
    "pdf2image": ("poppler-utils",),
    "pyzbar": ("libzbar0",),
    "magic": ("libmagic1",),
    # Python bindings that shell out to, or load, a system binary/library.
    "graphviz": ("graphviz",),
    "cairosvg": ("libcairo2",),
    "weasyprint": ("libpango-1.0-0", "libpangoft2-1.0-0"),
    "sounddevice": ("libportaudio2",),
    "ffmpeg": ("ffmpeg",),
    "tabula": ("default-jre-headless",),
    "camelot": ("ghostscript",),
    # GitPython raises ImportError at import time without a git executable;
    # xgboost's wheel links libgomp; pyusb loads libusb; mysqlclient has no
    # wheel, so `pip install` itself builds it and fails without a compiler
    # and the MySQL client headers.
    "git": ("git",),
    "xgboost": ("libgomp1",),
    "usb": ("libusb-1.0-0",),
    "MySQLdb": ("build-essential", "pkg-config", "default-libmysqlclient-dev"),
    # PyAudio publishes no Linux wheels, so `pip install` compiles it against
    # portaudio.h and fails in python:3.x-slim without a compiler and headers.
    "pyaudio": ("build-essential", "portaudio19-dev"),
    # No Linux wheels for these either: pip compiles them against system headers.
    "ldap": ("build-essential", "libldap2-dev", "libsasl2-dev"),
    "cairo": ("build-essential", "pkg-config", "libcairo2-dev"),
    "dlib": ("build-essential", "cmake"),
    # pyodbc's manylinux wheel installs fine but `import pyodbc` then fails on
    # libodbc.so.2, which only the unixodbc driver manager provides.
    "pyodbc": ("unixodbc",),
}


def _import_implied_apt_packages(code_cells):
    """apt packages (first-seen order, unique) that the notebook's imports
    need per IMPORT_APT_PACKAGES, skipping imports an "exclude" directive
    drops and imports of a local module of the same name."""
    excluded = set(_extract_excluded_imports(code_cells))
    local = set(_writefile_modules(code_cells))
    packages = []
    for cell in code_cells:
        try:
            tree = ast.parse(cell)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names = [node.module]
            else:
                continue
            for name in names:
                top = name.partition(".")[0]
                if top in excluded or top in local:
                    continue
                for package in IMPORT_APT_PACKAGES.get(top, ()):
                    if package not in packages:
                        packages.append(package)
    return packages


_APT_INSTALL_LINE_PATTERN = re.compile(
    r"^#\s*[!%]\s*(?:sudo\s+)?apt(?:-get)?\s+(?:-\S+\s+)*install\s+(?P<args>.+?)\s*$",
    re.MULTILINE,
)
# The Dockerfile writes these into one `apt-get install` line, so only plain
# Debian package names (optionally "=version") are accepted.
_APT_PACKAGE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9+.\-]*(=[A-Za-z0-9.:~+\-]+)?$")
_SHELL_OPERATORS = frozenset({"&&", "||", ";", "|", ">", ">>", "<", "&", "2>&1"})


def _apt_install_packages(code_cells):
    """Package names from `!apt-get install -y a b` / `!apt install a` /
    `!sudo apt-get install a` lines (the notebook parser leaves each as a
    "# !apt-get ..." comment), first-seen order, unique.

    Options are skipped and parsing stops at the first shell operator, so
    `apt-get install -y a && apt-get install b` yields `a` only -- and
    anything that is not a plain package name is dropped.
    """
    packages = []
    for cell in code_cells:
        unsafe_lines = _lines_inside_multiline_strings(cell)
        for match in _shell_install_matches(cell, _APT_INSTALL_LINE_PATTERN, _SHELL_CELL_APT_PATTERN):
            if cell.count("\n", 0, match.start()) + 1 in unsafe_lines:
                continue
            try:
                tokens = shlex.split(match.group("args"), comments=True)
            except ValueError:
                continue
            for token in tokens:
                if token in _SHELL_OPERATORS:
                    break
                if token.startswith("-") or not _APT_PACKAGE_PATTERN.match(token):
                    continue
                if token not in packages:
                    packages.append(token)
    return packages


# Recognizes a "# notebook-to-api: exclude <import-name>" comment
# directive -- see _extract_excluded_imports below for what it's for.
# Same matching rules as REQUIREMENT_DIRECTIVE_PATTERN above (leading
# whitespace allowed, "#" must start the line) for the identical reason:
# usable indented inside a function body, and immune to an unrelated
# inline comment merely containing this phrase elsewhere in a line. Also
# same string-literal-safety treatment: a match inside a multi-line
# string is discarded by _extract_excluded_imports below via
# _lines_inside_multiline_strings.
EXCLUDE_DIRECTIVE_PATTERN = re.compile(
    r"^\s*#\s*notebook-to-api:\s*exclude\s+(?P<name>\S+)\s*$",
    re.MULTILINE,
)


def _extract_excluded_imports(code_cells):
    """Import names a notebook author explicitly opts out of
    requirements.txt (and, via inspector.py's own identical use of this,
    every "dependencies" field derived from the same import scan) via a
    "# notebook-to-api: exclude <import-name>" comment directive, one per
    line, anywhere in any code cell.

    extract_third_party_imports (below) otherwise pins every third-party
    name any code cell's own `import` statement references, with no way
    to keep one out short of deleting the import (and whatever uses it)
    from the notebook entirely -- even for an import that's incidental to
    what actually gets compiled into an endpoint (e.g. a scratch cell
    doing `import pytest` to sanity-check a function inline, never
    imported by anything the generated app itself calls at runtime), or
    one already vendored/bundled into the deploy target's own image and
    never meant to be pip-installed there at all.

    `name` is matched exactly against an import's own top-level module
    name (the same name extract_third_party_imports/
    extract_imports_from_code already collect it under, before any
    distribution_name_for_import resolution) -- not a PyPI distribution
    name, since that's what a notebook's own `import` statement actually
    names, and what a caller writing this directive is looking at.
    Returns a set, the same membership-tested shape STANDARD_LIBS already
    is here, for the identical `imp not in ...` filter below.
    """
    excluded = set()

    for cell in code_cells:

        unsafe_lines = _lines_inside_multiline_strings(cell)

        for match in EXCLUDE_DIRECTIVE_PATTERN.finditer(cell):

            if cell.count("\n", 0, match.start()) + 1 in unsafe_lines:
                continue

            name = match.group("name").strip()

            if name:
                excluded.add(name)

    return excluded


def _matches_outside_strings(pattern, cell):
    """`pattern.finditer(cell)` minus matches that start on a line inside one
    of the cell's multi-line string literals. A directive or `@name` that only
    appears in a docstring is documentation, not a directive or a decorator
    use, and must not hide an endpoint or change its settings."""
    unsafe_lines = _lines_inside_multiline_strings(cell)
    for match in pattern.finditer(cell):
        if cell.count("\n", 0, match.start()) + 1 not in unsafe_lines:
            yield match


# Recognizes a "# notebook-to-api: private" comment directive immediately
# above a function definition (blank lines in between are tolerated, the
# same way a real editor/formatter might leave one) -- see
# _extract_private_function_names below for what it's for. Unlike
# REQUIREMENT_DIRECTIVE_PATTERN/EXCLUDE_DIRECTIVE_PATTERN above, this one
# is positional: it only matches when directly followed by a "def"/"async
# def" line, since which function it applies to is the entire point.
#
# Also tolerates another "# notebook-to-api: ..." directive stacked
# between this one and the def, the same way TIMEOUT_DIRECTIVE_PATTERN/
# TAG_DIRECTIVE_PATTERN/CACHE_DIRECTIVE_PATTERN/RATE_LIMIT_DIRECTIVE_
# PATTERN below already do -- previously only a blank line was tolerated
# there, so "# notebook-to-api: private" stacked with any other directive
# (e.g. "# notebook-to-api: tag Admin" right above the same def) silently
# failed to match at all: the "# notebook-to-api: tag ..." line is
# neither blank nor a "def", so it broke this pattern's own strict
# "blank lines only" allowance. Confirmed exploitable: a function marked
# both private and tagged still compiled into a public endpoint, with no
# error or warning that the author's own "private" directive had been
# silently ignored -- exactly the kind of unexpectedly-exposed endpoint
# this directive exists to prevent in the first place.
PRIVATE_FUNCTION_DIRECTIVE_PATTERN = re.compile(
    r"^[ \t]*#\s*notebook-to-api:\s*private\s*$"
    r"(?:\n[ \t]*(?:#\s*notebook-to-api:[^\n]*)?)*"
    r"(?:\n[ \t]*@[^\n]*)*"
    r"\n[ \t]*(?:async\s+)?def\s+(?P<name>[A-Za-z_]\w*)\s*\(",
    re.MULTILINE,
)


# `@name` / `@name(...)` at the start of a line: a bare-name decorator use.
# A dotted decorator (`@app.route`, `@functools.wraps(f)`) names an attribute
# of something else, so it is deliberately not matched.
DECORATOR_USE_PATTERN = re.compile(
    r"^[ \t]*@(?P<name>[A-Za-z_]\w*)[ \t]*(?:\(|$)", re.MULTILINE
)


DEF_NAME_PATTERN = re.compile(
    r"^[ \t]*(?:async[ \t]+)?def[ \t]+(?P<name>[A-Za-z_]\w*)", re.MULTILINE
)


def _extract_decorator_function_names(code_cells):
    """Names that some cell applies as a decorator (`@name`, `@name(...)`).
    A function used this way takes a callable and returns a wrapper; as an
    endpoint its `fn`/`func` parameter can only ever receive JSON, so every
    call 500s. Such helpers are treated like "# notebook-to-api: private"
    ones."""
    used = {
        match.group("name")
        for cell in code_cells
        for match in _matches_outside_strings(DECORATOR_USE_PATTERN, cell)
    }
    # Only functions this notebook defines: `@classmethod`, `@property` and
    # other imported/builtin decorators would otherwise be reported as
    # "private functions" in compile and inspect output.
    defined = {
        match.group("name")
        for cell in code_cells
        for match in _matches_outside_strings(DEF_NAME_PATTERN, cell)
    }
    return used & defined


def _extract_private_function_names(code_cells):
    """Names of every function `code_cells` marks "# notebook-to-api:
    private" (immediately above its own `def`/`async def` line, see
    PRIVATE_FUNCTION_DIRECTIVE_PATTERN above), across all cells.

    _filter_functions_by_name's own docstring already spells out the gap
    this closes: "Every module-level function a notebook defines ...
    becomes a public API endpoint, with no previous way to opt any of
    them out" besides an external --only/--exclude flag a caller has to
    remember to pass on *every* compile/serve/watch/deploy invocation --
    renaming a helper doesn't help either, since extract_functions_from_code
    applies no leading-underscore (or any other) naming convention. A
    notebook author's own internal helper (data loading, validation,
    formatting, ...) had no way to declare, once, from inside the
    notebook itself, that it should never become an endpoint at all.

    Returns a set, the same membership-tested shape _extract_excluded_imports
    above already returns for an import name, for the identical `name in
    ...`/`name not in ...` filtering _drop_private_functions below (and
    every direct caller of this function) already needs.
    """
    private_names = set()

    for cell in code_cells:

        for match in _matches_outside_strings(PRIVATE_FUNCTION_DIRECTIVE_PATTERN, cell):

            private_names.add(match.group("name"))

    return private_names | _extract_decorator_function_names(code_cells)


def _drop_private_functions(functions, code_cells, only=None, exclude=None):
    """Drop every function `code_cells` marks private (see
    _extract_private_function_names above) from `functions` -- shared by
    every entry point that builds a functions list directly from
    code_cells (compile_notebook_to_api below, and app_preview_endpoint
    in routes/upload.py) so a private function is dropped identically
    everywhere, the same "can't drift" guarantee _filter_functions_by_name's
    own only/exclude handling already provides. Applied before
    _filter_functions_by_name itself, which has no access to code_cells
    (only to the already-extracted `functions` list) and so has no way to
    know which of them a notebook has marked private on its own.

    Returns (filtered_functions, adjusted_exclude): `exclude` has any
    already-private name filtered back out, so naming an already-private
    function via --exclude is the harmless no-op it actually is (the same
    "redundant is not an error" precedent this project's own sha256/tag
    filters already follow elsewhere) instead of _filter_functions_by_name's
    "not defined in this notebook" error, which would otherwise be
    misleading here -- the function *is* defined, just already excluded
    by directive.

    Raises ValueError -- the same type _filter_functions_by_name's own
    unknown-name error already raises -- if `only` explicitly names a
    private function: unlike `exclude` above, that's a direct
    contradiction of the notebook's own declared intent, not a redundant
    no-op, and deserves a clearer, more actionable error than the generic
    "unknown function name" a caller would otherwise get once the
    function is silently missing from `functions` altogether.
    """
    private_names = _extract_private_function_names(code_cells)

    if not private_names:
        return functions, exclude

    if only:

        conflicting = sorted(set(only) & private_names)

        if conflicting:
            raise ValueError(
                f"Function(s) {', '.join(conflicting)} are marked "
                '"# notebook-to-api: private" or used as a decorator in the '
                "notebook and can't be exposed via only/--only. Remove the "
                "directive (or the decorator use) in the notebook to "
                "expose them."
            )

    if exclude:
        exclude = [name for name in exclude if name not in private_names]

    return (
        [func for func in functions if func["name"] not in private_names],
        exclude,
    )


# Recognizes a "# notebook-to-api: background" or "# notebook-to-api:
# sync" comment directive immediately above a function definition (blank
# lines in between are tolerated, same as PRIVATE_FUNCTION_DIRECTIVE_
# PATTERN above) -- see _extract_background_overrides below for what it's
# for. Positional, for the identical reason PRIVATE_FUNCTION_DIRECTIVE_
# PATTERN is: which function it applies to is the entire point. Also
# tolerates another "# notebook-to-api: ..." directive stacked in
# between (see PRIVATE_FUNCTION_DIRECTIVE_PATTERN's own comment above for
# the exact silent-failure this fixes here too).
BACKGROUND_OVERRIDE_DIRECTIVE_PATTERN = re.compile(
    r"^[ \t]*#\s*notebook-to-api:\s*(?P<mode>background|sync)\s*$"
    r"(?:\n[ \t]*(?:#\s*notebook-to-api:[^\n]*)?)*"
    r"(?:\n[ \t]*@[^\n]*)*"
    r"\n[ \t]*(?:async\s+)?def\s+(?P<name>[A-Za-z_]\w*)\s*\(",
    re.MULTILINE,
)


def _extract_background_overrides(code_cells):
    """{function_name: True/False}, one entry per function `code_cells`
    marks "# notebook-to-api: background" (True) or "# notebook-to-api:
    sync" (False) immediately above its own `def`/`async def` line (see
    BACKGROUND_OVERRIDE_DIRECTIVE_PATTERN above), across all cells.

    generate_fastapi_code's own LONG_RUNNING_KEYWORDS (generator/
    api_generator.py) is the ONLY thing that has ever decided whether a
    notebook function compiles into a background/task_id endpoint or a
    synchronous one -- a plain substring match against the function's own
    name, with no way for a notebook author to correct it. Confirmed
    exploitable both directions: "regenerate_token" (fast) contains
    "generate" and wrongly becomes background; "run_batch_inference"
    (genuinely slow) matches none of LONG_RUNNING_KEYWORDS and wrongly
    stays synchronous, tying up a worker thread for its entire duration
    (see _run_background_task's own docstring, api_generator.py, on why
    that starves even unrelated synchronous endpoints like GET /health).
    This directive gives an author the same "an explicit directive beats
    an inferred guess" escape hatch REQUIREMENT_DIRECTIVE_PATTERN/
    EXCLUDE_DIRECTIVE_PATTERN/PRIVATE_FUNCTION_DIRECTIVE_PATTERN above
    already give for other compile-time inferences that can be wrong.

    Returns a plain dict (not two separate sets) since a caller -- see
    resolve_is_background, generator/api_generator.py -- needs to
    distinguish "no directive, fall back to the heuristic" from "directive
    says False", which a single membership-tested set (the shape
    _extract_private_function_names/_extract_excluded_imports above
    return) can't represent for the "sync" half on its own.

    Raises ValueError -- the same "two contradictory directives naming
    the same thing" treatment REQUIREMENT_DIRECTIVE_PATTERN's own
    conflicting-spec handling above already gives -- if a function is
    marked both "background" and "sync" (in the same cell or across
    different cells).
    """
    overrides: dict[str, Any] = {}

    for cell in code_cells:

        for match in _matches_outside_strings(BACKGROUND_OVERRIDE_DIRECTIVE_PATTERN, cell):

            name = match.group("name")
            is_background = match.group("mode") == "background"

            if name in overrides and overrides[name] != is_background:
                raise ValueError(
                    "Conflicting '# notebook-to-api: background'/'# "
                    f"notebook-to-api: sync' directives for function "
                    f"'{name}'. Remove or reconcile one of them."
                )

            overrides[name] = is_background

    return overrides


# Recognizes a "# notebook-to-api: deprecated" comment directive
# immediately above a function definition (blank lines in between are
# tolerated, same as PRIVATE_FUNCTION_DIRECTIVE_PATTERN/BACKGROUND_
# OVERRIDE_DIRECTIVE_PATTERN above) -- see _extract_deprecated_functions
# below for what it's for. Positional, for the identical reason those two
# already are: which function it applies to is the entire point. An
# optional ": <reason>" suffix (e.g. "# notebook-to-api: deprecated: use
# train_v2 instead") is captured as the deprecation's own free-text
# reason, mirroring REQUIREMENT_DIRECTIVE_PATTERN's own "<spec>" capture
# for a directive that takes an argument -- "deprecated" alone (no colon)
# is equally valid, for a function whose author has no specific
# replacement or reason to give. Also tolerates another "# notebook-to-
# api: ..." directive stacked in between (see PRIVATE_FUNCTION_DIRECTIVE_
# PATTERN's own comment above for the exact silent-failure this fixes
# here too).
DEPRECATED_FUNCTION_DIRECTIVE_PATTERN = re.compile(
    r"^[ \t]*#\s*notebook-to-api:\s*deprecated(?:\s*:\s*(?P<reason>\S.*?))?\s*$"
    r"(?:\n[ \t]*(?:#\s*notebook-to-api:[^\n]*)?)*"
    r"(?:\n[ \t]*@[^\n]*)*"
    r"\n[ \t]*(?:async\s+)?def\s+(?P<name>[A-Za-z_]\w*)\s*\(",
    re.MULTILINE,
)


# "# notebook-to-api: timeout <seconds>" directly above a function's own
# `def` (optionally above other "# notebook-to-api:" directives for the
# same function, with only blank lines between) -- that endpoint's own
# NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS. "0" means "no timeout for this
# one", even if a global timeout is set.
TIMEOUT_DIRECTIVE_PATTERN = re.compile(
    r"^[ \t]*#\s*notebook-to-api:\s*timeout\s+(?P<seconds>\d+)\s*$"
    r"(?:\n[ \t]*(?:#\s*notebook-to-api:[^\n]*)?)*"
    r"(?:\n[ \t]*@[^\n]*)*"
    r"\n[ \t]*(?:async\s+)?def\s+(?P<name>[A-Za-z_]\w*)\s*\(",
    re.MULTILINE,
)


# "# notebook-to-api: rate-limit <N>" directly above a function's own def
# (optionally above other "# notebook-to-api:" directives) -- at most N
# calls per minute per API key to that one endpoint, on top of the global
# NOTEBOOK_API_RATE_LIMIT_PER_MINUTE.
TAG_DIRECTIVE_PATTERN = re.compile(
    r"^[ \t]*#\s*notebook-to-api:\s*tag\s+(?P<tag>[A-Za-z0-9][A-Za-z0-9 _-]{0,39}?)\s*$"
    r"(?:\n[ \t]*(?:#\s*notebook-to-api:[^\n]*)?)*"
    r"(?:\n[ \t]*@[^\n]*)*"
    r"\n[ \t]*(?:async\s+)?def\s+(?P<name>[A-Za-z_]\w*)\s*\(",
    re.MULTILINE,
)


def _extract_tag_overrides(code_cells):
    """{function_name: tag} for every function marked
    "# notebook-to-api: tag <Name>" (see TAG_DIRECTIVE_PATTERN). Before
    this, an endpoint's OpenAPI tag -- how Swagger UI groups it, and the
    x-notebook-to-api-category SDKs/docs read -- could only come from
    guessing at its name ("train" -> Training, ...), so a notebook had no
    way to group e.g. score_model with its other inference endpoints.
    The tag is 1-40 letters, digits, spaces, '-' or '_', starting with a
    letter or digit; anything else is not matched, so the name-based
    default still applies. The last directive seen for a function wins.
    """
    overrides = {}
    for cell in code_cells:
        for match in _matches_outside_strings(TAG_DIRECTIVE_PATTERN, cell):
            overrides[match.group("name")] = match.group("tag").strip()
    return overrides


CACHE_DIRECTIVE_PATTERN = re.compile(
    r"^[ \t]*#\s*notebook-to-api:\s*cache\s+(?P<ttl>\d+)\s*$"
    r"(?:\n[ \t]*(?:#\s*notebook-to-api:[^\n]*)?)*"
    r"(?:\n[ \t]*@[^\n]*)*"
    r"\n[ \t]*(?:async\s+)?def\s+(?P<name>[A-Za-z_]\w*)\s*\(",
    re.MULTILINE,
)


def _extract_cache_overrides(code_cells):
    """{function_name: ttl_seconds} for every function marked
    "# notebook-to-api: cache N" with N > 0 (see CACHE_DIRECTIVE_PATTERN).
    Before this, every call re-ran the notebook function even when an
    identical request had just been answered -- an expensive but
    deterministic lookup/inference paid full cost on every repeat.
    "cache 0" is ignored; the last directive seen for a function wins.
    """
    overrides = {}
    for cell in code_cells:
        for match in _matches_outside_strings(CACHE_DIRECTIVE_PATTERN, cell):
            ttl = int(match.group("ttl"))
            if ttl > 0:
                overrides[match.group("name")] = ttl
            else:
                overrides.pop(match.group("name"), None)
    return overrides


RATE_LIMIT_DIRECTIVE_PATTERN = re.compile(
    r"^[ \t]*#\s*notebook-to-api:\s*rate-limit\s+(?P<limit>\d+)\s*$"
    r"(?:\n[ \t]*(?:#\s*notebook-to-api:[^\n]*)?)*"
    r"(?:\n[ \t]*@[^\n]*)*"
    r"\n[ \t]*(?:async\s+)?def\s+(?P<name>[A-Za-z_]\w*)\s*\(",
    re.MULTILINE,
)


def _extract_rate_limit_overrides(code_cells):
    """{function_name: calls_per_minute} for every function marked
    "# notebook-to-api: rate-limit N" with N > 0 (see
    RATE_LIMIT_DIRECTIVE_PATTERN). Before this, the only throttle was the
    global per-key NOTEBOOK_API_RATE_LIMIT_PER_MINUTE shared by every
    endpoint -- an expensive one (a model fit, a report) couldn't be held
    to a few calls a minute without throttling every cheap one just as
    hard. "rate-limit 0" is ignored rather than meaning "no calls ever".
    The last directive seen for a function wins.
    """
    overrides = {}
    for cell in code_cells:
        for match in _matches_outside_strings(RATE_LIMIT_DIRECTIVE_PATTERN, cell):
            limit = int(match.group("limit"))
            if limit > 0:
                overrides[match.group("name")] = limit
            else:
                overrides.pop(match.group("name"), None)
    return overrides


def _extract_timeout_overrides(code_cells):
    """{function_name: seconds} for every function `code_cells` marks
    "# notebook-to-api: timeout <seconds>" (see TIMEOUT_DIRECTIVE_PATTERN).
    Before this, NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS was one global bound
    for every synchronous endpoint -- a notebook with one legitimately slow
    function (a report, a model fit) and many fast ones had to choose
    between a limit loose enough for the slow one (useless for the rest)
    or one that 504s it. A function marked more than once keeps the last
    value seen, the same "last one wins" rule as the deprecated directive.
    """
    overrides = {}
    for cell in code_cells:
        for match in _matches_outside_strings(TIMEOUT_DIRECTIVE_PATTERN, cell):
            overrides[match.group("name")] = int(match.group("seconds"))
    return overrides


# File-reading calls whose first argument is a path: matched by the called
# name (`pd.read_csv` -> "read_csv"), or -- for the generic `load` -- only on
# a numpy/torch/joblib base.
_FILE_READ_CALLS = frozenset({
    "read_csv", "read_excel", "read_json", "read_parquet", "read_feather",
    "read_pickle", "read_table", "read_hdf", "loadtxt", "genfromtxt",
    "imread", "load_workbook", "open",
    "read_fwf", "read_orc", "read_xml", "read_html", "read_stata", "read_sas",
    "read_spss", "load_model", "fromfile", "read_text", "read_bytes",
})
_PATH_CHECK_CALLS = frozenset({"exists", "isfile", "isdir", "getsize"})
_FILE_LOAD_BASES = frozenset({"np", "numpy", "torch", "joblib", "librosa"})
# Path-taking openers/loaders matched on the (alias-resolved) `base.name`
# label, since their bare names (`connect`, `File`, `read`) are too generic.
_FILE_READ_LABELS = frozenset({
    "sqlite3.connect", "h5py.File", "zipfile.ZipFile", "io.loadmat",
    "sf.read", "soundfile.read", "xr.open_dataset", "xarray.open_dataset",
    # `from safetensors.torch import load_file` resolves to torch.load_file
    "torch.load_file", "safetensors.load_file",
})
# Model loaders whose first argument (or model_path=/model_file=) is a local
# weights file: onnxruntime.InferenceSession("model.onnx"), YOLO("best.pt"),
# cv2.CascadeClassifier("face.xml"), cv2.dnn.readNetFromONNX("net.onnx").
_MODEL_FILE_CALLS = frozenset({
    "InferenceSession", "YOLO", "RTDETR", "CascadeClassifier", "readNet",
    "readNetFromONNX", "readNetFromTensorflow", "readNetFromCaffe",
    "readNetFromDarknet", "readNetFromTorch", "readNetFromTFLite",
})
# ...and ones that only read a file when given one by keyword:
# lgb.Booster(model_file=...), tf.lite.Interpreter(model_path=...).
_MODEL_FILE_KEYWORD_CALLS = frozenset({"Booster", "Interpreter"})
# gensim's KeyedVectors.load("vectors.kv") and friends.
_GENSIM_LOAD_BASES = frozenset({"KeyedVectors", "Word2Vec", "Doc2Vec", "FastText", "LdaModel"})
# Official Ultralytics weights YOLO() downloads itself when they're absent.
_AUTO_DOWNLOADED_YOLO = re.compile(r"^(yolo|rtdetr)[\w.\-]*\.pt$", re.IGNORECASE)
# ...and those whose second argument / `mode=` can make them write instead.
_MODE_CHECKED_LABELS = frozenset({"h5py.File", "zipfile.ZipFile"})
# Keyword names a read call's path can be passed as.
_PATH_KEYWORDS = (
    "filepath_or_buffer", "io", "path", "file", "fname", "fp",
    "database", "file_name", "filename_or_obj", "model_path", "model_file",
    "path_or_bytes",
)
# Values that look like relative paths but never name a file on disk.
_NON_FILE_PATHS = frozenset({":memory:", ""})


def _find_unparseable_cells(code_cells):
    """[{"cell", "line", "message"}] for every code cell (as
    extract_code_cells returns them, magics already stripped) that is not
    valid Python. compile_notebook drops such a cell without a word -- every
    function, import and constant in it is missing from the compiled app.
    `cell` is the 1-based position among the code cells, as elsewhere."""
    found = []
    for number, source in enumerate(code_cells, start=1):
        try:
            compile(source, "<cell>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        except SyntaxError as exc:
            found.append({"cell": number, "line": exc.lineno, "message": exc.msg})
    return found


def _find_cells_with_error_outputs(notebook):
    """[{"cell", "line", "error", "message"}] for every code cell whose saved
    outputs include an error -- a cell that raised when the author last ran it
    (a NameError from a scratch cell, a failed read, an intentional demo
    exception). Compiling inlines every code cell into the app's runtime
    module, so a cell like that runs again when the app starts and fails the
    same way, taking every endpoint down. `cell` is the 1-based position among
    the notebook's code cells, the same numbering _find_import_time_hazards
    uses; `line` is the traceback's own line number within that cell when
    Jupyter recorded one, else null.
    """
    found = []
    code_cell_number = 0
    for cell in notebook.cells:
        if cell.cell_type != "code":
            continue
        code_cell_number += 1
        for output in cell.get("outputs", []):
            if output.get("output_type") != "error":
                continue
            line = None
            for traceback_line in output.get("traceback", []):
                # Jupyter renders "----> 3 foo()" style arrows with ANSI codes.
                match = re.search(r"-+>\s*(\d+)", re.sub(r"\x1b\[[0-9;]*m", "", traceback_line))
                if match:
                    line = int(match.group(1))
            found.append({
                "cell": code_cell_number,
                "line": line,
                "error": output.get("ename", "Error"),
                "message": output.get("evalue", ""),
            })
            break
    return found


def _call_label(func):
    """("pd.read_csv", "read_csv", "pd") for a Call's `func` node."""
    if isinstance(func, ast.Attribute):
        base = func.value.id if isinstance(func.value, ast.Name) else None
        return (f"{base}.{func.attr}" if base else func.attr), func.attr, base
    if isinstance(func, ast.Name):
        return func.id, func.id, None
    return None, None, None


def _import_aliases(tree):
    """{local name: dotted original} for the renamed imports in `tree`:
    `import time as t` -> {"t": "time"}, `from getpass import getpass as ask`
    -> {"ask": "getpass.getpass"}, `from time import sleep` ->
    {"sleep": "time.sleep"}. A later import of the same name wins."""
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                if alias.name != "*":
                    aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return aliases


def _resolve_import_alias(label, name, base, aliases):
    """(label, name, base) with an imported alias replaced by what it
    names, so `ask(...)` after `from getpass import getpass as ask` reads as
    `getpass.getpass(...)` and `t.sleep(...)` after `import time as t` as
    `time.sleep(...)`. Unaliased calls come back unchanged."""
    if label is None or not aliases:
        return label, name, base
    if base is None and name in aliases and "." in aliases[name]:
        module, _, attr = aliases[name].rpartition(".")
        base = module.split(".")[-1]
        return f"{base}.{attr}", attr, base
    if base is not None and base in aliases:
        module = aliases[base]
        return f"{module.split('.')[-1]}.{name}", name, module.split(".")[-1]
    return label, name, base


def _is_main_guard(node):
    test = node.test if isinstance(node, ast.If) else None
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name) and test.left.id == "__name__"
    )


def _literal_path_value(node, constants=None):
    """The string a path expression built only from literals evaluates to:
    "x.csv", `os.path.join("data", "x.csv")`, `Path("data") / "x.csv"`,
    `Path("data", "x.csv")`, `f"data/x.csv"`, and names in `constants`
    (see _module_path_constants) inside any of these: `DATA_DIR / "x.csv"`,
    `f"{DATA_DIR}/x.csv"`. None for anything that depends on a runtime value."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.Name):
        return (constants or {}).get(node.id)
    if isinstance(node, ast.JoinedStr):
        pieces: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant):
                pieces.append(str(value.value))
            elif (
                isinstance(value, ast.FormattedValue) and value.conversion == -1
                and value.format_spec is None
                and isinstance(value.value, ast.Name)
                and value.value.id in (constants or {})
            ):
                pieces.append(constants[value.value.id])
            else:
                return None
        return "".join(pieces)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left, right = _literal_path_value(node.left, constants), _literal_path_value(node.right, constants)
        if left is None or right is None:
            return None
        return right if right.startswith("/") else f"{left.rstrip('/')}/{right}"
    if isinstance(node, ast.Call) and not node.keywords and node.args:
        _, name, _ = _call_label(node.func)
        dotted = ast.unparse(node.func)
        if dotted in ("os.path.join", "path.join", "osp.join") or name in ("Path", "PurePath", "PosixPath"):
            parts = [_literal_path_value(arg, constants) for arg in node.args]
            if any(part is None for part in parts):
                return None
            joined = parts[0]
            for part in parts[1:]:
                joined = part if part.startswith("/") else f"{joined.rstrip('/')}/{part}"
            return joined
    return None


def _module_store_counts(tree):
    """{name: times it's bound at module level} for one cell, function and
    class bodies left out (they bind their own scope)."""
    counts: dict[str, int] = {}
    stack = list(tree.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            counts[node.name] = counts.get(node.name, 0) + 1
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            counts[node.id] = counts.get(node.id, 0) + 1
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                name = (alias.asname or alias.name).split(".")[0]
                counts[name] = counts.get(name, 0) + 1
        stack.extend(ast.iter_child_nodes(node))
    return counts


def _module_path_constants(trees):
    """{name: path string} for module-level names bound only by plain
    `NAME = <literal path expression>` assignments (see _literal_path_value)
    that all give the same path: `DATA_PATH = "data/sales.csv"`,
    `DATA_DIR = Path("data")`, `MODEL = DATA_DIR / "model.pkl"`. Repeating an
    identical assignment (a setup cell pasted twice) keeps the name. One
    rebound to anything else at module level (a loop variable, a different
    path, an import) is left out, since its value at the read is unknown."""
    counts: dict[str, int] = {}
    for tree in trees:
        for name, count in _module_store_counts(tree).items():
            counts[name] = counts.get(name, 0) + count
    assigned: dict[str, list[Any]] = {}
    for tree in trees:
        for node in tree.body:
            if (
                isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                assigned.setdefault(node.targets[0].id, []).append(node.value)
    constants: dict[str, str] = {}
    seen: dict[str, int] = {}
    for tree in trees:
        for node in tree.body:
            if not (
                isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                continue
            name = node.targets[0].id
            seen[name] = seen.get(name, 0) + 1
            if seen[name] != 1 or counts.get(name) != len(assigned[name]):
                continue
            values = {_literal_path_value(value, constants) for value in assigned[name]}
            if len(values) == 1 and None not in values:
                constants[name] = values.pop()
    return constants


def _is_relative_path(path):
    return bool(path) and not (
        path.startswith(("/", "~")) or "://" in path or (len(path) > 1 and path[1] == ":")
    )


def _relative_literal_path(call, constants=None):
    """The call's first-argument path when it's built only from literals
    (see _literal_path_value) and is a relative local path (not absolute,
    `~`, or a URL), else None."""
    func = call.func
    if isinstance(func, ast.Attribute) and func.attr in ("read_text", "read_bytes"):
        # Path("notes.txt").read_text(): the path is the receiver; any other
        # receiver's first argument is an encoding, not a path.
        receiver = func.value
        if isinstance(receiver, ast.Call):
            _, path_name, _ = _call_label(receiver.func)
            if path_name not in ("Path", "PurePath"):
                return None
        elif not isinstance(receiver, ast.BinOp):
            return None
        path = _literal_path_value(receiver, constants)
        if path is not None and path.startswith("./"):
            path = path[2:]
        return path if _is_relative_path(path) else None
    arg = call.args[0] if call.args else next(
        (kw.value for kw in call.keywords if kw.arg in _PATH_KEYWORDS),
        None,
    )
    path = _literal_path_value(arg, constants) if arg is not None else None
    if path is not None and path.startswith("./") and not isinstance(arg, (ast.Constant, ast.Name)):
        path = path[2:]
    return path if _is_relative_path(path) else None


# Directory listings whose files the notebook then reads: `os.listdir("data")`,
# `glob.glob("data/*.csv")`, `Path("imgs").rglob("*.png")`. A relative one
# found nothing (or raised FileNotFoundError) in the compiled app, which used
# to ship only files named outright. Each is reduced to a glob pattern
# relative to the notebook's directory.
_DIR_LISTING_PATTERNS = {"os.listdir": "{}/*", "os.scandir": "{}/*", "os.walk": "{}/**/*"}
_GLOB_CALL_LABELS = frozenset({"glob.glob", "glob.iglob"})


def _relative_listing_pattern(label, call, constants=None):
    """The relative glob pattern a top-level directory listing covers, else
    None (non-literal, absolute, climbing out with "..", or the notebook's
    whole directory)."""
    func = call.func
    if (
        isinstance(func, ast.Attribute) and func.attr in ("iterdir", "glob", "rglob")
        and isinstance(func.value, ast.Call)
    ):
        _, path_name, _ = _call_label(func.value.func)
        if path_name not in ("Path", "PurePath"):
            return None
        directory = _relative_literal_path(func.value, constants)
        if func.attr == "iterdir":
            pattern = "*"
        else:
            pattern = _relative_literal_path(call, constants)
            if pattern is None:
                return None
            if func.attr == "rglob":
                pattern = f"**/{pattern}"
        if directory is None:
            return None
        pattern = f"{directory.rstrip('/')}/{pattern}"
    elif label in _DIR_LISTING_PATTERNS:
        directory = _relative_literal_path(call, constants)
        if directory is None:
            return None
        pattern = _DIR_LISTING_PATTERNS[label].format(directory.rstrip("/"))
    elif label in _GLOB_CALL_LABELS:
        pattern = _relative_literal_path(call, constants)
    else:
        return None
    if not pattern:
        return None
    parts = Path(pattern).parts
    if ".." in parts or parts[0] in ("*", "**"):
        return None
    if pattern.startswith("./"):
        pattern = pattern[2:]
    if not pattern or pattern.split("/", 1)[0] == ".":
        return None
    return pattern


def _expand_listing_pattern(directory, pattern):
    """{relative posix path: absolute Path} for the files `pattern` matches
    under `directory` (checkpoint copies left out)."""
    found: dict[str, Any] = {}
    try:
        matches = sorted(directory.glob(pattern))
    except (ValueError, NotImplementedError):
        return found
    for match in matches:
        if ".ipynb_checkpoints" in match.parts or not match.is_file():
            continue
        try:
            relative = match.resolve().relative_to(directory)
        except ValueError:
            continue
        found[relative.as_posix()] = match.resolve()
    return found


def _directory_read_files(directory, path):
    """{relative posix path: absolute Path} for every file under `path`
    when a read names a directory beside the notebook (a Keras SavedModel
    passed to `load_model("saved_model")`, `pd.read_parquet("parts/")`),
    else {} -- such reads load the whole folder, so all of it ships."""
    relative = Path(path)
    if ".." in relative.parts or relative.is_absolute():
        return {}
    if not (directory / relative).is_dir():
        return {}
    return _expand_listing_pattern(directory, f"{relative.as_posix()}/**/*")


def _shipped_as_directory(path, shipped):
    """Whether `path` names a directory some of whose files are in
    `shipped` (so a read of it can point at the shipped copy)."""
    prefix = Path(path).as_posix().rstrip("/") + "/"
    return prefix != "./" and any(key.startswith(prefix) for key in shipped)


# Colab modules the shim below stands in for outside Colab.
_COLAB_SHIMMED_MODULES = frozenset({
    "google.colab.userdata", "google.colab.drive", "google.colab.files",
})

# `drive.mount("/content/drive")` needs a Colab runtime; outside one the
# shim's mount is a no-op, since Drive paths are already read from beside
# the notebook (see relocate_sandbox_paths, backend/parser).
# Colab keeps API keys in "Secrets" read with `userdata.get("NAME")`. Outside
# Colab that module doesn't exist, so the import failed on startup; this shim
# answers the same call from the environment instead (and raises Colab's
# SecretNotFoundError-style error when the variable is missing).
_COLAB_USERDATA_SHIM = """\
# google.colab.userdata from environment variables, drive.mount as a no-op (notebook-to-api)
import os as _nb_os5
import sys as _nb_sys5
import types as _nb_types5

if "google.colab" not in _nb_sys5.modules:
    try:
        import google.colab  # noqa: F401  (a real Colab runtime wins)
    except ImportError:
        class SecretNotFoundError(Exception):
            pass

        def _nb_userdata_get(name):
            value = _nb_os5.environ.get(name)
            if value is None:
                raise SecretNotFoundError(
                    f"Secret {name} does not exist: set the {name} environment variable"
                )
            return value

        _nb_userdata = _nb_types5.ModuleType("google.colab.userdata")
        _nb_userdata.get = _nb_userdata_get
        _nb_userdata.SecretNotFoundError = SecretNotFoundError
        def _nb_drive_mount(mountpoint, force_remount=False, timeout_ms=120000, readonly=False):
            print(
                f"notebook-to-api: drive.mount({mountpoint!r}) skipped outside Colab; "
                "Drive files are read from beside the app"
            )

        def _nb_drive_unmount(timeout_ms=None):
            pass

        def _nb_files_download(filename):
            print(
                f"notebook-to-api: files.download({filename!r}) skipped outside Colab; "
                "the file stays where the app wrote it"
            )

        def _nb_files_upload(*args, **kwargs):
            raise RuntimeError(
                "files.upload() needs Colab's browser upload dialog; put the file beside "
                "the notebook and read it by name instead"
            )

        _nb_files = _nb_types5.ModuleType("google.colab.files")
        _nb_files.download = _nb_files_download
        _nb_files.upload = _nb_files_upload
        _nb_drive = _nb_types5.ModuleType("google.colab.drive")
        _nb_drive.mount = _nb_drive_mount
        _nb_drive.flush_and_unmount = _nb_drive_unmount
        _nb_colab = _nb_types5.ModuleType("google.colab")
        _nb_colab.__path__ = []
        _nb_colab.userdata = _nb_userdata
        _nb_colab.drive = _nb_drive
        _nb_colab.files = _nb_files
        try:
            import google as _nb_google
        except ImportError:
            _nb_google = _nb_types5.ModuleType("google")
            _nb_google.__path__ = []
            _nb_sys5.modules["google"] = _nb_google
        _nb_google.colab = _nb_colab
        _nb_sys5.modules["google.colab"] = _nb_colab
        _nb_sys5.modules["google.colab.userdata"] = _nb_userdata
        _nb_sys5.modules["google.colab.drive"] = _nb_drive
        _nb_sys5.modules["google.colab.files"] = _nb_files

"""


# Kaggle notebooks read secrets with `UserSecretsClient().get_secret("NAME")`
# from the `kaggle_secrets` module, which exists only on Kaggle (and is not a
# PyPI package -- the compile used to list it in requirements.txt anyway).
_KAGGLE_SECRETS_SHIM = """\
# kaggle_secrets, answered from environment variables (notebook-to-api)
import os as _nb_os6
import sys as _nb_sys6
import types as _nb_types6

if "kaggle_secrets" not in _nb_sys6.modules:
    try:
        import kaggle_secrets  # noqa: F401  (a real Kaggle runtime wins)
    except ImportError:
        class BackendError(Exception):
            pass

        class UserSecretsClient:
            def get_secret(self, label):
                value = _nb_os6.environ.get(label)
                if value is None:
                    raise BackendError(
                        f"Secret {label} does not exist: set the {label} environment variable"
                    )
                return value

        _nb_kaggle = _nb_types6.ModuleType("kaggle_secrets")
        _nb_kaggle.UserSecretsClient = UserSecretsClient
        _nb_kaggle.BackendError = BackendError
        _nb_sys6.modules["kaggle_secrets"] = _nb_kaggle

"""


# `from tqdm.notebook import tqdm` draws its bar with ipywidgets, which the
# compiled app doesn't install: creating a bar raised ImportError ("IProgress
# not found") / AttributeError, so a top-level progress loop stopped the app
# starting and one inside an endpoint failed every call. Without ipywidgets
# the notebook flavour is swapped for tqdm's console bar.
_TQDM_NOTEBOOK_SHIM = """\
# tqdm.notebook -> console tqdm when ipywidgets is missing (notebook-to-api)
import sys as _nb_sys9
import types as _nb_types9

try:
    import ipywidgets  # noqa: F401  (a widget-capable environment keeps the real one)
except ImportError:
    try:
        import tqdm as _nb_tqdm9
        import tqdm.std as _nb_tqdm_std9
    except ImportError:
        pass
    else:
        _nb_tqdm_nb9 = _nb_types9.ModuleType("tqdm.notebook")
        _nb_tqdm_nb9.tqdm = _nb_tqdm_nb9.tqdm_notebook = _nb_tqdm_std9.tqdm
        _nb_tqdm_nb9.trange = _nb_tqdm_nb9.tnrange = _nb_tqdm_std9.trange
        _nb_sys9.modules["tqdm.notebook"] = _nb_tqdm_nb9
        _nb_tqdm9.notebook = _nb_tqdm_nb9
        _nb_tqdm9.tqdm_notebook = _nb_tqdm_std9.tqdm
        _nb_tqdm9.tnrange = _nb_tqdm_std9.trange

"""


# Jupyter hands a class or function defined in a notebook to joblib's worker processes (`n_jobs=-1`) by value. Here they live
# in an importable-looking module the workers cannot import, so say the same thing explicitly.
_JOBLIB_BY_VALUE_PRELUDE = """\
# joblib workers (n_jobs) receive this notebook's own classes and functions by value, as in Jupyter (notebook-to-api)
import importlib as _nb_importlib10
import sys as _nb_sys10
for _nb_name10 in ("cloudpickle", "joblib.externals.cloudpickle"):  # joblib uses the first since 1.6, its own copy before
    try:
        _nb_importlib10.import_module(_nb_name10).register_pickle_by_value(_nb_sys10.modules[__name__])
    except (ImportError, AttributeError, KeyError, ValueError):
        pass
"""


def _uses_joblib_workers(code_cells):
    """True when a cell mentions joblib or scikit-learn's `n_jobs`, the two ways a notebook starts joblib workers."""
    return any(re.search(r"\b(?:\w*n_jobs|joblib)\b", cell) for cell in code_cells)


def _uses_tqdm_notebook(code_cells):
    """True when a cell imports tqdm's notebook bar: `tqdm.notebook`, or
    `tqdm_notebook` / `tnrange` from tqdm."""
    for cell in code_cells:
        try:
            tree = ast.parse(cell)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import) and any(
                alias.name == "tqdm.notebook" for alias in node.names
            ):
                return True
            if isinstance(node, ast.ImportFrom) and not node.level and (
                node.module == "tqdm.notebook"
                or (node.module == "tqdm" and any(
                    alias.name in ("notebook", "tqdm_notebook", "tnrange") for alias in node.names
                ))
            ):
                return True
    return False


def _uses_kaggle_secrets(code_cells):
    return "kaggle_secrets" in {
        name for cell in code_cells for name in extract_imports_from_code(cell)
    }


def _uses_colab_userdata(code_cells):
    """True when a cell imports a Colab module the shim stands in for
    (`userdata` or `drive`, see _COLAB_SHIMMED_MODULES)."""
    for cell in code_cells:
        try:
            tree = ast.parse(cell)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and not node.level:
                if node.module == "google.colab" and any(
                    f"google.colab.{a.name}" in _COLAB_SHIMMED_MODULES for a in node.names
                ):
                    return True
                if node.module in _COLAB_SHIMMED_MODULES:
                    return True
            elif isinstance(node, ast.Import):
                if any(a.name in _COLAB_SHIMMED_MODULES for a in node.names):
                    return True
    return False


# Calls that serve or wait forever. Run at module level they are what `import`
# of the notebook is stuck on, so the compiled app never finishes starting:
# a Gradio/Dash/Tk demo's launch line left at the bottom of the notebook, a
# Flask/uvicorn dev server, or a long sleep.
_BLOCKING_CALL_NAMES = frozenset({
    "launch", "mainloop", "serve_forever", "run_forever", "run_server", "run_app",
    "run_polling", "start_polling", "notebook_login",
})
_BLOCKING_CALL_LABELS = frozenset({
    "uvicorn.run", "app.run", "hypercorn.run", "waitress.serve", "web.run_app",
    "asyncio.get_event_loop().run_forever",
})
_LONG_SLEEP_SECONDS = 60


# Interactive debugger entry points left in from debugging the notebook. They
# stop and wait on a debugger prompt over stdin, which the compiled app
# doesn't have: at module level the app never finishes starting, and inside
# an endpoint's function every request to it hangs (or dies with BdbQuit).
_DEBUGGER_CALL_LABELS = frozenset({
    "pdb.set_trace", "pdb.post_mortem", "pdb.pm", "ipdb.set_trace",
    "ipdb.post_mortem", "ipdb.pm", "pudb.set_trace", "debugger.set_trace",
    "IPython.embed", "embed.embed", "code.interact", "IPython.start_ipython",
})


def _is_debugger_call(label, name, base):
    return (name == "breakpoint" and base is None) or label in _DEBUGGER_CALL_LABELS


# Calls that end the process. Jupyter catches SystemExit and only warns, so a
# notebook's `if df.empty: sys.exit()` guard (or a stray `exit()`) did no
# harm there; run at module level when the compiled app imports the notebook,
# it stops the server before it serves anything.
_EXIT_CALL_LABELS = frozenset({"sys.exit", "os._exit", "os.abort"})


def _is_exit_call(label, name, base):
    return (name in ("exit", "quit") and base is None) or label in _EXIT_CALL_LABELS


def _raises_system_exit(node):
    """True for `raise SystemExit` / `raise SystemExit(...)`."""
    exc = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
    return isinstance(exc, ast.Name) and exc.id == "SystemExit"


def _call_hazard_kind(label, name, base):
    """"debugger_call" / "exit_call" for a resolved call label, else None."""
    if _is_debugger_call(label, name, base):
        return "debugger_call"
    if _is_exit_call(label, name, base):
        return "exit_call"
    return None


def _file_read_path(name, base, call, constants=None, probe=False):
    """The relative path a data-file read (`pd.read_csv(...)`, read-mode
    `open(...)`, `np.load(...)`, ...) reads, else None."""
    label = f"{base}.{name}" if base else name
    is_read = (
        name in _FILE_READ_CALLS
        or (name == "load" and base in _FILE_LOAD_BASES)
        or label in _FILE_READ_LABELS
        or (name == "loadmat" and base is None)  # scipy.io.loadmat(...)
        # os.path.exists("data.csv") and friends: without the redirect they
        # answered False for a shipped file whenever the app wasn't launched
        # from the runtime directory, though open() on the same path worked.
        or (name in _PATH_CHECK_CALLS and base in (None, "path"))
        or name in _MODEL_FILE_CALLS
        or (name == "load" and base in _GENSIM_LOAD_BASES)
        or (
            name in _MODEL_FILE_KEYWORD_CALLS
            and any(kw.arg in ("model_file", "model_path") for kw in call.keywords)
        )
    )
    if not is_read:
        return None
    if (name == "open" and base is None) or label in _MODE_CHECKED_LABELS:
        mode = call.args[1] if len(call.args) > 1 else next(
            (kw.value for kw in call.keywords if kw.arg == "mode"), None
        )
        if (
            isinstance(mode, ast.Constant) and isinstance(mode.value, str)
            and set(mode.value) & set("wax+")
        ):
            return None
    if probe:  # only "is this a read call?"
        return True
    path = _relative_literal_path(call, constants)
    if name in ("YOLO", "RTDETR") and path and _AUTO_DOWNLOADED_YOLO.match(path):
        return None
    return None if path in _NON_FILE_PATHS or (path or "").startswith("file:") else path


def _path_arg_node(call):
    """The expression a read's path is passed as: `open(<node>)`,
    `pd.read_csv(filepath_or_buffer=<node>)`, `Path(<node>).read_text()`."""
    func = call.func
    if isinstance(func, ast.Attribute) and func.attr in ("read_text", "read_bytes"):
        receiver = func.value
        return receiver.args[0] if isinstance(receiver, ast.Call) and len(receiver.args) == 1 else None
    return call.args[0] if call.args else next(
        (kw.value for kw in call.keywords if kw.arg in _PATH_KEYWORDS),
        None,
    )


def _redirectable_path_constants(trees):
    """{name: its assigned string literal nodes} for module-level path
    constants (see _module_path_constants) written as a one-line string
    literal and used *only* as the path of data-file reads anywhere in the
    notebook: `LABELS = "labels.txt"` with every `LABELS` an `open(LABELS)`
    or `pd.read_csv(LABELS)`. Pointing such an assignment at the shipped copy
    changes nothing but where those reads look; a name also printed, written
    to, compared or passed elsewhere is left alone."""
    constants = _module_path_constants(trees)
    aliases = {}
    for tree in trees:
        aliases.update(_import_aliases(tree))
    read_args = set()
    for tree in trees:
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call):
                continue
            label, name, base = _call_label(call.func)
            if label is None:
                continue
            _, name, base = _resolve_import_alias(label, name, base, aliases)
            arg = _path_arg_node(call)
            if isinstance(arg, ast.Name) and _file_read_path(name, base, call, constants):
                read_args.add(id(arg))
    other_uses = {
        node.id for tree in trees for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
        and id(node) not in read_args
    }
    found: dict[str, list[Any]] = {}
    for tree in trees:
        for node in tree.body:
            if (
                isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id in constants
                and node.targets[0].id not in other_uses
            ):
                found.setdefault(node.targets[0].id, []).append(node.value)
    return {
        name: values for name, values in found.items()
        if all(
            isinstance(value, ast.Constant) and isinstance(value.value, str)
            and value.lineno == value.end_lineno
            for value in values
        )
    }


def _request_read_is_redirectable(call, redirectable):
    arg = _path_arg_node(call)
    return (
        isinstance(arg, ast.Constant) and isinstance(arg.value, str)
        or isinstance(arg, ast.Name) and arg.id in redirectable
        or isinstance(arg, (ast.JoinedStr, ast.BinOp, ast.Call)) and arg.lineno == arg.end_lineno
    )


def _function_data_reads(tree, aliases, constants):
    """[(function name, call, path)] for relative data-file reads inside
    function bodies, each attributed to its outermost function."""
    found = []
    seen = set()
    for func in ast.walk(tree):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for call in ast.walk(func):
            if not isinstance(call, ast.Call) or id(call) in seen:
                continue
            seen.add(id(call))
            label, name, base = _call_label(call.func)
            if label is None:
                continue
            _, name, base = _resolve_import_alias(label, name, base, aliases)
            path = _file_read_path(name, base, call, constants)
            if path is None and _file_read_path(name, base, call, constants, probe=True):
                path = _dynamic_path_pattern(_path_arg_node(call), constants)
            if path is not None:
                found.append((func.name, call, path))
    return found


_PATH_JOIN_CALLS = ("os.path.join", "path.join", "osp.join")


def _path_pattern_piece(node, constants):
    """The glob piece a path expression contributes: literal text for
    strings and known path constants, "*" for a runtime value, joined
    through f-strings, `os.path.join(...)`, `Path(...)` and `/`. None when a
    literal itself contains glob characters (it can't be told apart)."""
    literal = _literal_path_value(node, constants)
    if literal is not None:
        return None if any(ch in literal for ch in "*?[]") else literal
    if isinstance(node, ast.JoinedStr):
        pieces = []
        for part in node.values:
            piece = _path_pattern_piece(part, constants) if isinstance(part, ast.Constant) else "*"
            if piece is None:
                return None
            pieces.append(piece)
        return "".join(pieces)
    parts = None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        parts = [node.left, node.right]
    elif isinstance(node, ast.Call) and not node.keywords and node.args:
        _, name, _ = _call_label(node.func)
        if ast.unparse(node.func) in _PATH_JOIN_CALLS or name in ("Path", "PurePath", "PosixPath"):
            parts = node.args
    if parts is None:
        return "*"
    pieces = [_path_pattern_piece(part, constants) for part in parts]
    if any(piece is None or piece.startswith("/") for piece in pieces[1:]) or pieces[0] is None:
        return None
    return "/".join(piece.rstrip("/") for piece in pieces[:-1]) + "/" + pieces[-1]


def _dynamic_path_pattern(node, constants=None):
    """A glob pattern for a read path built partly at runtime with a fixed
    leading folder -- f"data/{city}.csv", os.path.join("data", name),
    Path("data") / f"{x}.json" -> "data/*.csv", "data/*", "data/*.json" -- so
    a read that picks its file per request ships every candidate. None
    when the path is fully literal (handled elsewhere), absolute or
    climbing, or its first folder isn't literal."""
    if node is None or _literal_path_value(node, constants) is not None:
        return None
    if not isinstance(node, (ast.JoinedStr, ast.BinOp, ast.Call)):
        return None
    pattern = _path_pattern_piece(node, constants)
    if pattern is None:
        return None
    pattern = re.sub(r"\*+", "*", pattern)
    if pattern.startswith("./"):
        pattern = pattern[2:]
    head, slash, _ = pattern.partition("/")
    if not slash or not head or "*" in head or ".." in pattern.split("/"):
        return None
    return pattern if "*" in pattern and _is_relative_path(pattern) else None


def _path_pattern_matches(pattern, shipped):
    """The shipped relative paths an f-string read pattern can name."""
    return [path for path in shipped if fnmatch.fnmatchcase(path, pattern)]


# A read inside a function runs when an endpoint is called, long after the
# import-time chdir (see _DATA_FILES_CHDIR_PRELUDE) was undone, so a relative
# path resolves against wherever the app was launched (/app in the generated
# Dockerfile) and every call fails. Shipped files read through a plain string
# literal are pointed at their shipped copy instead.
_DATA_PATH_HELPER = """\
# Request-time data files ship beside this file (notebook-to-api)
import os as _nb_os7
_NB_DATA_DIR = _nb_os7.path.dirname(_nb_os7.path.abspath(__file__))


def _nb_data_path(relative):
    return _nb_os7.path.join(_NB_DATA_DIR, relative)

"""


def _rewrite_request_time_reads(code_cells, shipped):
    """`code_cells` with each function-scope read of a shipped file pointed
    at `_nb_data_path("<path>")`: the string literal it reads, or the
    one-line assignment of the path constant it reads through (see
    _redirectable_path_constants). Unparseable cells come back unchanged."""
    parsed = {}
    for index, cell in enumerate(code_cells):
        try:
            parsed[index] = ast.parse(cell)
        except SyntaxError:
            continue
    trees = list(parsed.values())
    constants = _module_path_constants(trees)
    redirectable = _redirectable_path_constants(trees)
    aliases = {}
    for tree in trees:
        aliases.update(_import_aliases(tree))
    targets: dict[int, list[Any]] = {index: [] for index in parsed}
    redirected = set()
    for index, tree in parsed.items():
        for _, call, path in _function_data_reads(tree, aliases, constants):
            if "*" in path:
                if not _path_pattern_matches(path, shipped):
                    continue
            elif path not in shipped and not _shipped_as_directory(path, shipped):
                continue
            node = _path_arg_node(call)
            dynamic = (ast.JoinedStr, ast.BinOp, ast.Call)
            if isinstance(node, (ast.Constant,) + dynamic) and node.lineno == node.end_lineno:
                targets[index].append(node)
            elif isinstance(node, ast.Name) and node.id in redirectable:
                redirected.add(node.id)
    for index, tree in parsed.items():
        for node in tree.body:
            if (
                isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id in redirected
                and any(node.value is value for value in redirectable[node.targets[0].id])
            ):
                targets[index].append(node.value)

    cells = list(code_cells)
    for index, nodes in targets.items():
        if not nodes:
            continue
        lines = cells[index].splitlines(keepends=True)
        for node in sorted(nodes, key=lambda n: (n.lineno, n.col_offset), reverse=True):
            raw = lines[node.lineno - 1].encode("utf-8")
            if not isinstance(node, ast.Constant):
                source = raw[node.col_offset:node.end_col_offset].decode("utf-8")
                replacement = f"_nb_data_path({source})".encode("utf-8")
            else:
                replacement = f"_nb_data_path({node.value!r})".encode("utf-8")
            raw = raw[:node.col_offset] + replacement + raw[node.end_col_offset:]
            lines[node.lineno - 1] = raw.decode("utf-8")
        cells[index] = "".join(lines)
    return cells


def _find_function_call_hazards(tree, aliases, cell_number):
    """Debugger hazards inside function bodies, attributed to the outermost
    enclosing function (each call reported once). Exit calls there are not
    reported: the generated endpoints already turn SystemExit into a failed
    call."""
    hazards = []
    seen = set()
    for func in ast.walk(tree):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for call in ast.walk(func):
            if not isinstance(call, ast.Call) or id(call) in seen:
                continue
            seen.add(id(call))
            label, name, base = _call_label(call.func)
            if label is None:
                continue
            resolved_label, name, base = _resolve_import_alias(label, name, base, aliases)
            if _is_debugger_call(resolved_label, name, base):
                hazards.append({
                    "kind": "debugger_call", "call": label, "path": None,
                    "cell": cell_number, "line": call.lineno, "function": func.name,
                })
            elif _is_stdin_prompt(name, base) and name not in _local_names(func):
                # No terminal behind a request: input() raises EOFError (or
                # waits forever on an attached stdin) on every call.
                hazards.append({
                    "kind": "request_input", "call": label, "path": None,
                    "cell": cell_number, "line": call.lineno, "function": func.name,
                })
    return hazards


def _is_stdin_prompt(name, base):
    """`input(...)` or getpass's `getpass(...)` (alias-resolved)."""
    return (name == "input" and base is None) or (name == "getpass" and base in (None, "getpass"))


def _local_names(func):
    """Parameter names of `func`, which shadow a builtin like `input`."""
    args = func.args
    names = [a.arg for a in args.posonlyargs + args.args + args.kwonlyargs]
    names += [a.arg for a in (args.vararg, args.kwarg) if a]
    return set(names)


# Names only an IPython magic set: `files = !ls`, `out = %sx cmd`,
# `t = %timeit -o f()`, `%%capture out`, `%store -r model`. The parser
# comments those lines out (they aren't Python), so a later use of the name
# raises NameError in the compiled app.
_MAGIC_BINDING_PATTERNS = (
    re.compile(r"^#\s*(?P<names>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*=\s*[!%]"),
    re.compile(r"^#\s*%%capture(?:\s+--?\w+)*\s+(?P<names>[A-Za-z_]\w*)\s*$"),
    re.compile(r"^#\s*%store\s+-r\s+(?P<names>[A-Za-z_]\w*(?:\s+[A-Za-z_]\w*)*)\s*$"),
)


def _undefined_name_hazards(parsed):
    """"undefined_name" hazards for a name used in a top-level def/class
    header -- a decorator, default value, annotation or base class -- that the
    notebook never binds anywhere and is not a builtin: defining the function
    raises NameError when the compiled app imports the notebook, which used to
    surface only as a bare NameError from `--smoke-test` (or at startup).
    Conservative: any binding anywhere counts, a star import or exec/eval
    disables the check, and annotations are skipped under
    `from __future__ import annotations`."""
    import builtins

    bound = set(dir(builtins)) | {"__name__", "__file__", "__doc__", "get_ipython", "display"}
    lazy_annotations = False
    for _, tree in parsed:
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound.add(node.name)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                bound.add(node.id)
            elif isinstance(node, ast.arg):
                bound.add(node.arg)
            elif type(node).__name__ in ("TypeVar", "ParamSpec", "TypeVarTuple"):
                # PEP 695 `def f[T](x: T)`: T is bound by the def itself
                bound.add(str(getattr(node, "name", "")))
            elif isinstance(node, ast.ExceptHandler) and node.name:
                bound.add(node.name)
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                bound.update(node.names)
            elif isinstance(node, ast.ImportFrom):
                if any(alias.name == "*" for alias in node.names):
                    return []
                if node.module == "__future__" and any(a.name == "annotations" for a in node.names):
                    lazy_annotations = True
                bound.update((a.asname or a.name) for a in node.names)
            elif isinstance(node, ast.Import):
                bound.update((a.asname or a.name.split(".")[0]) for a in node.names)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in (
                "exec", "eval", "globals", "setattr", "__import__",
            ):
                return []

    def expressions(node):
        found = list(node.decorator_list)
        if isinstance(node, ast.ClassDef):
            found += node.bases + [k.value for k in node.keywords]
            return found
        found += node.args.defaults + [d for d in node.args.kw_defaults if d is not None]
        if not lazy_annotations:
            every = node.args.posonlyargs + node.args.args + node.args.kwonlyargs
            every += [a for a in (node.args.vararg, node.args.kwarg) if a is not None]
            found += [a.annotation for a in every if a.annotation is not None]
            if node.returns is not None:
                found.append(node.returns)
        return found

    hazards = []

    def visit(statements, cell_number):
        for node in statements:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                for expression in expressions(node):
                    reported = set()
                    for name in ast.walk(expression):
                        if (
                            isinstance(name, ast.Name) and isinstance(name.ctx, ast.Load)
                            and name.id not in bound and name.id not in reported
                        ):
                            reported.add(name.id)
                            hazards.append({
                                "kind": "undefined_name", "call": name.id, "path": None,
                                "cell": cell_number, "line": name.lineno,
                            })
            elif isinstance(node, (ast.If, ast.Try, ast.With, ast.For, ast.While)):
                for field in ("body", "orelse", "finalbody"):
                    visit(getattr(node, field, []), cell_number)
                for handler in getattr(node, "handlers", []):
                    visit(handler.body, cell_number)

    for cell_number, tree in parsed:
        visit(tree.body, cell_number)
    return hazards


def _magic_variable_hazards(code_cells, trees):
    """"magic_variable" hazards for each name a commented-out magic line
    bound (see _MAGIC_BINDING_PATTERNS) that the notebook's Python reads
    but never assigns itself."""
    loaded: set[str] = set()
    stored: set[str] = set()
    for tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                (loaded if isinstance(node.ctx, ast.Load) else stored).add(node.id)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                stored.add(node.name)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                stored.update((a.asname or a.name).split(".")[0] for a in node.names)
            elif isinstance(node, ast.arg):
                stored.add(node.arg)
    hazards = []
    for cell_number, cell in enumerate(code_cells, start=1):
        unsafe_lines = _lines_inside_multiline_strings(cell)
        for line_number, line in enumerate(cell.split("\n"), start=1):
            if line_number in unsafe_lines:
                continue
            text = line.strip()
            if text.startswith("pass  #"):
                text = text[len("pass  "):]
            for pattern in _MAGIC_BINDING_PATTERNS:
                match = pattern.match(text)
                if not match:
                    continue
                for name in re.split(r"[\s,]+", match.group("names").strip()):
                    if name in loaded and name not in stored:
                        hazards.append({
                            "kind": "magic_variable", "call": text.lstrip("# ").strip(),
                            "path": name, "cell": cell_number, "line": line_number,
                        })
                break
    return hazards


def call_hazard_detail(hazard):
    """(what, consequence) wording for a "debugger_call", "exit_call",
    "request_input" or "request_read" hazard."""
    if hazard["kind"] == "request_read":
        return (
            f"{hazard['call']}({hazard['path']!r}) inside {hazard['function']}() reads a file "
            "relative to the working directory, which the compiled app can't point at a "
            f"shipped copy{unshipped_reason_text(hazard)}",
            f"every call to {hazard['function']}() will fail",
        )
    call = hazard["call"] if hazard["call"].startswith("raise ") else f"{hazard['call']}()"
    if hazard["kind"] == "request_input":
        return (
            f"`{call}` inside {hazard['function']}() prompts on stdin, which a request "
            "never has -- take the value as a parameter instead",
            f"every call to {hazard['function']}() will fail or hang",
        )
    if hazard["kind"] == "exit_call":
        return f"`{call}` ends the process (Jupyter only warned and carried on)", "the app will exit on startup"
    what = f"`{call}` opens an interactive debugger on stdin, which the compiled app doesn't have"
    if hazard.get("function"):
        return what, f"every call to {hazard['function']}() will hang"
    return what, "the app will hang on startup"


# Hard-coded CUDA placement. It worked on the author's GPU machine; the
# compiled app's Docker image (python:*-slim) has no CUDA, so on a CPU-only
# host `model.cuda()` / `.to("cuda")` / `torch.device("cuda")` raise as the
# notebook is imported. Code behind a `torch.cuda.is_available()` check (or a
# try block) is left alone -- it already copes.
_GPU_AVAILABILITY_CHECKS = frozenset({"is_available", "device_count"})


def _is_cuda_literal(node):
    return (
        isinstance(node, ast.Constant) and isinstance(node.value, str)
        and node.value.split(":")[0].lower() == "cuda"
    )


def _checks_gpu_availability(calls):
    return any(
        isinstance(call.func, ast.Attribute) and call.func.attr in _GPU_AVAILABILITY_CHECKS
        for call in calls
    )


def _is_gpu_call(label, name, call):
    """True for a call that puts something on a CUDA device unconditionally."""
    func = call.func
    if name == "cuda" and isinstance(func, ast.Attribute):
        return True
    if isinstance(func, ast.Attribute) and ast.unparse(func) == "torch.cuda.set_device":
        return True
    device = call.args[0] if call.args else None
    keywords = {kw.arg: kw.value for kw in call.keywords if kw.arg}
    if name == "to" and isinstance(func, ast.Attribute):
        return _is_cuda_literal(device) or _is_cuda_literal(keywords.get("device"))
    if label == "torch.device":
        return _is_cuda_literal(device)
    return _is_cuda_literal(keywords.get("map_location"))


def _is_endless_loop(node):
    """A module-level `while True:` (or `while 1:`) with no `break` of its
    own: importing the notebook never finishes. A `break` inside a nested
    loop or function belongs to that one, so it does not count."""
    test = node.test
    if not (isinstance(test, ast.Constant) and test.value is True or
            isinstance(test, ast.Constant) and isinstance(test.value, int) and test.value):
        return False

    def has_break(statements):
        for statement in statements:
            if isinstance(statement, ast.Break):
                return True
            if isinstance(statement, (ast.For, ast.AsyncFor, ast.While,
                                      ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                # Its own `break`s are its own, but its `else` runs in this loop.
                if isinstance(statement, (ast.For, ast.AsyncFor, ast.While)) and has_break(statement.orelse):
                    return True
                continue
            for field in ("body", "orelse", "finalbody"):
                if has_break(getattr(statement, field, None) or []):
                    return True
            for handler in getattr(statement, "handlers", None) or []:
                if has_break(handler.body):
                    return True
            for case in getattr(statement, "cases", None) or []:
                if has_break(case.body):
                    return True
        return False

    return not has_break(node.body)


def _is_blocking_call(label, name, call):
    if name in _BLOCKING_CALL_NAMES or label in _BLOCKING_CALL_LABELS:
        return True
    if label == "time.sleep" and call.args:
        arg = call.args[0]
        return (
            isinstance(arg, ast.Constant) and isinstance(arg.value, (int, float))
            and arg.value >= _LONG_SLEEP_SECONDS
        )
    return False


# `!wget ...` style lines ran in Jupyter's shell and are only comments in the
# compiled app, so whatever they downloaded or unpacked (a dataset, a model
# checkpoint, a cloned repo) does not exist there -- the reads that follow
# fail on startup. Reported, never executed.
_SHELL_FETCH_COMMANDS = (
    "wget", "curl", "gdown", "kaggle", "unzip", "tar", "git", "gsutil", "aws",
    "huggingface-cli", "dvc", "7z", "gunzip",
)
_SHELL_FETCH_PATTERN = re.compile(
    r"^#[ \t]*!(?:[ \t]*sudo)?[ \t]*(?P<command>" + "|".join(_SHELL_FETCH_COMMANDS) + r")\b.*$",
    re.MULTILINE,
)
# The same commands as lines of a shell cell (`%%bash`, `%%sh`, `%%script
# bash`, `%%system`), whose whole body the parser comments out.
_SHELL_CELL_PATTERN = re.compile(r"^#[ \t]*%%(?:bash|sh|system|script[ \t]+(?:ba|z)?sh)\b")
_SHELL_CELL_FETCH_PATTERN = re.compile(
    r"^#[ \t]*(?:sudo[ \t]+)?(?P<command>" + "|".join(_SHELL_FETCH_COMMANDS) + r")\b.*$",
    re.MULTILINE,
)


def _colab_import(node):
    """"google.colab[.x]" when `node` imports Google Colab's module, else None."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name in _COLAB_SHIMMED_MODULES:
                continue
            if alias.name == "google.colab" or alias.name.startswith("google.colab."):
                return alias.name
    elif isinstance(node, ast.ImportFrom) and not node.level:
        if node.module == "google.colab" and all(
            f"google.colab.{alias.name}" in _COLAB_SHIMMED_MODULES for alias in node.names
        ):
            return None  # the shim covers these (see _COLAB_USERDATA_SHIM)
        if node.module in _COLAB_SHIMMED_MODULES:
            return None
        if node.module == "google.colab" or (node.module or "").startswith("google.colab."):
            return node.module
        if node.module == "google" and any(alias.name == "colab" for alias in node.names):
            return "google.colab"
    return None


_ANALYSIS_MEMO: contextvars.ContextVar[dict[tuple[str, str], Any] | None] = contextvars.ContextVar(
    "notebook_api_analysis_memo", default=None)


@contextlib.contextmanager
def shared_analysis():
    """Share whole-notebook analyses (import-time hazards, env vars, data files) between the steps of one compile, and
    forget them at its end: the notebook, its folder and the settings may be different for the next one."""
    token = _ANALYSIS_MEMO.set({})
    try:
        yield
    finally:
        _ANALYSIS_MEMO.reset(token)


def _memoized_analysis(function):
    """Within a shared_analysis() block, a repeated call with equal arguments returns a copy of the first answer
    instead of walking every cell's syntax tree again. Outside one the function runs every time."""
    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        memo = _ANALYSIS_MEMO.get()
        if memo is None:
            return function(*args, **kwargs)
        key = (function.__name__, hashlib.sha256(repr((args, sorted(kwargs.items()))).encode("utf-8", "replace")).hexdigest())
        if key not in memo:
            memo[key] = function(*args, **kwargs)
        return copy.deepcopy(memo[key])
    return wrapper


@_memoized_analysis
def _find_import_time_hazards(code_cells, notebook_path=None):
    """[{"kind", "call", "path", "cell", "line"}] for top-level statements
    that run when the compiled app imports the notebook and can't succeed
    there: `input()` (EOFError -- nothing is attached to stdin), and reads of
    a *relative* data file (`pd.read_csv("data.csv")`, `open("x.json")`,
    `np.load(...)`, ...). The compile copies no data files next to the app
    and the app runs from wherever it's launched, so such a notebook
    compiled fine and then crashed on startup -- every endpoint down -- far
    from where the notebook was authored. Reported, never rewritten.

    Only module-level code is scanned: function/class bodies run on demand
    and an `if __name__ == ...:` block never runs on import. Write-mode
    `open()` calls are ignored. `cell` is the 1-based position among
    `code_cells`, `line` the line within that cell.
    """
    hazards = []
    current_aliases: list[dict[str, Any]] = [{}]
    notebook_aliases = {}
    gpu_guard = [0]

    def visit(statements, cell_number):
        for node in statements:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(node, ast.If) and _is_main_guard(node):
                visit(node.orelse, cell_number)
                continue
            guards_gpu = isinstance(node, ast.Try) or (
                isinstance(node, (ast.If, ast.While))
                and _checks_gpu_availability(_statement_calls(node))
            )
            gpu_guard[0] += guards_gpu
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.stmt):
                    visit([child], cell_number)
            gpu_guard[0] -= guards_gpu
            statement_checks_gpu = _checks_gpu_availability(_statement_calls(node))
            if isinstance(node, ast.Raise) and _raises_system_exit(node):
                hazards.append({
                    "kind": "exit_call", "call": "raise SystemExit", "path": None,
                    "cell": cell_number, "line": node.lineno,
                })
            if isinstance(node, ast.While) and _is_endless_loop(node):
                hazards.append({
                    "kind": "infinite_loop", "call": "while True", "path": None,
                    "cell": cell_number, "line": node.lineno,
                })
            colab_module = _colab_import(node)
            if colab_module:
                hazards.append({
                    "kind": "colab_import", "call": f"import {colab_module}", "path": None,
                    "cell": cell_number, "line": node.lineno,
                })
            for call in _statement_calls(node):
                label, name, base = _call_label(call.func)
                if label is None:
                    continue
                # `label` stays as written (it is what gets reported); the
                # resolved form only drives which calls are recognised.
                resolved_label, name, base = _resolve_import_alias(
                    label, name, base, current_aliases[0]
                )
                if (
                    not gpu_guard[0] and not statement_checks_gpu
                    and _is_gpu_call(resolved_label, name, call)
                ):
                    hazards.append({
                        "kind": "gpu_call", "call": label, "path": None,
                        "cell": cell_number, "line": call.lineno,
                    })
                kind = _call_hazard_kind(resolved_label, name, base)
                origin = current_aliases[0].get((label.split(".")[0]), "")
                if resolved_label == "files.upload" and origin.startswith("google.colab"):
                    # The shim's files.upload() can only raise: there's no
                    # browser to upload from.
                    kind = "colab_upload"
                if kind:
                    hazards.append({
                        "kind": kind, "call": label, "path": None,
                        "cell": cell_number, "line": call.lineno,
                    })
                    continue
                if _is_blocking_call(resolved_label, name, call):
                    hazards.append({
                        "kind": "blocking_call", "call": label, "path": None,
                        "cell": cell_number, "line": call.lineno,
                    })
                    continue
                if _is_stdin_prompt(name, base):
                    hazards.append({
                        "kind": "input", "call": label, "path": None,
                        "cell": cell_number, "line": call.lineno,
                    })
                    continue
                pattern = _relative_listing_pattern(resolved_label, call, path_constants)
                if pattern is not None:
                    hazards.append({
                        "kind": "dir_read", "call": label, "path": pattern,
                        "cell": cell_number, "line": call.lineno,
                    })
                    continue
                path = _file_read_path(name, base, call, path_constants)
                if path is None and _file_read_path(name, base, call, path_constants, probe=True):
                    # A loop over f"data/{name}.csv" runs under the import-time
                    # chdir, so shipping every match is all it needs.
                    path = _dynamic_path_pattern(_path_arg_node(call), path_constants)
                if path is not None:
                    hazards.append({
                        "kind": "file_read", "call": label, "path": path,
                        "cell": cell_number, "line": call.lineno,
                    })

    parsed = []
    for cell_number, cell in enumerate(code_cells, start=1):
        try:
            parsed.append((cell_number, ast.parse(cell)))
        except SyntaxError:
            continue
    path_constants = _module_path_constants([tree for _, tree in parsed])
    redirectable_constants = _redirectable_path_constants([tree for _, tree in parsed])

    for cell_number, tree in parsed:
        current_aliases[0] = _import_aliases(tree)
        visit(tree.body, cell_number)
        # Functions run after every cell has, so imports from any earlier
        # cell are in scope for them.
        notebook_aliases.update(current_aliases[0])
        hazards.extend(_find_function_call_hazards(tree, notebook_aliases, cell_number))
        for function, call, path in _function_data_reads(tree, notebook_aliases, path_constants):
            hazards.append({
                "kind": "request_read", "call": _call_label(call.func)[0], "path": path,
                "cell": cell_number, "line": call.lineno, "function": function,
                "rewritable": _request_read_is_redirectable(call, redirectable_constants),
            })

    for cell_number, cell in enumerate(code_cells, start=1):
        unsafe_lines = _lines_inside_multiline_strings(cell)
        for match in _SHELL_FETCH_PATTERN.finditer(cell):
            line = cell.count("\n", 0, match.start()) + 1
            if line not in unsafe_lines:
                hazards.append({
                    "kind": "shell_command", "call": f"!{match.group('command')}", "path": None,
                    "cell": cell_number, "line": line,
                })
        if _SHELL_CELL_PATTERN.match(cell.lstrip()):
            for match in _SHELL_CELL_FETCH_PATTERN.finditer(cell):
                hazards.append({
                    "kind": "shell_command", "call": match.group("command"), "path": None,
                    "cell": cell_number, "line": cell.count("\n", 0, match.start()) + 1,
                })

    hazards.extend(_magic_variable_hazards(code_cells, [tree for _, tree in parsed]))
    hazards.extend(_undefined_name_hazards(parsed))

    if notebook_path:
        shipped = find_data_files(notebook_path, hazards=hazards)
        directory = _notebook_data_directory(notebook_path)

        def path_shipped(path):
            if path in shipped:
                return True
            files = _directory_read_files(directory, path)
            return bool(files) and all(name in shipped for name in files)

        def fully_shipped(item):
            if item["kind"] in ("file_read", "request_read") and "*" in item["path"]:
                files = _expand_listing_pattern(directory, item["path"])
                redirected = item["kind"] == "file_read" or item["rewritable"]
                return redirected and bool(files) and all(f in shipped for f in files)
            if item["kind"] == "file_read":
                return path_shipped(item["path"])
            if item["kind"] == "request_read":
                return item["rewritable"] and path_shipped(item["path"])
            if item["kind"] == "dir_read":
                files = _expand_listing_pattern(directory, item["path"])
                return bool(files) and all(path in shipped for path in files)
            return False

        hazards = [item for item in hazards if not fully_shipped(item)]
        for item in hazards:
            reason = _unshipped_reason(item, directory, shipped)
            if reason:
                item["reason"] = reason

    hazards.sort(key=lambda item: (item["cell"], item["line"]))
    return hazards


# Files a compile will copy into the app so an import-time read of them
# works; past this total the files stay behind and the read is still
# reported as a hazard rather than bloating the image.
MAX_SHIPPED_DATA_BYTES = 50 * 1024 * 1024

# Raise (or lower) the cap for one compile without code changes -- a notebook
# whose model file is 120 MB otherwise had no way to ship it at all.
MAX_SHIPPED_DATA_ENV = "NOTEBOOK_TO_API_MAX_DATA_MB"


def max_shipped_data_bytes():
    """MAX_SHIPPED_DATA_BYTES, or NOTEBOOK_TO_API_MAX_DATA_MB megabytes when
    that's set to a positive number (an unusable value is ignored)."""
    raw = os.environ.get(MAX_SHIPPED_DATA_ENV, "").strip()
    try:
        megabytes = float(raw)
    except ValueError:
        return MAX_SHIPPED_DATA_BYTES
    return int(megabytes * 1024 * 1024) if megabytes > 0 else MAX_SHIPPED_DATA_BYTES


_UNSHIPPED_REASON_TEXT = {
    "missing": "it doesn't exist beside the notebook",
    "outside": "it's outside the notebook's directory",
    "directory": "it's an empty directory",
    "size_limit": (
        "shipping it would pass the data size limit "
        f"(raise it with {MAX_SHIPPED_DATA_ENV})"
    ),
    "no_matches": "nothing beside the notebook matches it",
    "not_redirectable": (
        "its path isn't a string literal, a read-only path constant, or a one-line "
        "f-string / os.path.join / Path expression with a literal leading folder, "
        "so it can't be pointed at the shipped copy"
    ),
}


def unshipped_reason_text(hazard):
    """" (<why>)" for a data hazard carrying a "reason", else ""."""
    text = _UNSHIPPED_REASON_TEXT.get(hazard.get("reason"))
    return f" ({text})" if text else ""


def _unshipped_reason(item, directory, shipped):
    """Why a data-file hazard's file didn't ship (see _UNSHIPPED_REASON_TEXT),
    or None for a hazard that isn't about a data file."""
    if item["kind"] == "dir_read":
        files = _expand_listing_pattern(directory, item["path"])
        return "size_limit" if files else "no_matches"
    if item["kind"] not in ("file_read", "request_read"):
        return None
    if "*" in item["path"]:
        files = _expand_listing_pattern(directory, item["path"])
        if not files:
            return "no_matches"
        return "not_redirectable" if all(f in shipped for f in files) else "size_limit"
    if item["kind"] == "request_read" and (
        item["path"] in shipped or _shipped_as_directory(item["path"], shipped)
    ):
        return "not_redirectable"
    relative = Path(item["path"])
    candidate = (directory / relative).resolve()
    if ".." in relative.parts or (candidate != directory and directory not in candidate.parents):
        return "outside"
    if candidate.is_dir():
        return "size_limit" if _directory_read_files(directory, item["path"]) else "directory"
    if not candidate.is_file():
        return "missing"
    return "size_limit"


_COMPANION_DATA_DIRECTORY: contextvars.ContextVar[str | None] = contextvars.ContextVar("notebook_companion_data_directory", default=None)


@contextlib.contextmanager
def companion_data_directory(directory):
    """Within this block, the data files a notebook reads are looked up in `directory`
    (a dashboard notebook's own companion-file folder) instead of beside the notebook
    file -- which, for an uploaded notebook, is a folder shared by every notebook."""
    token = _COMPANION_DATA_DIRECTORY.set(str(directory) if directory else None)
    try:
        yield
    finally:
        _COMPANION_DATA_DIRECTORY.reset(token)


def _notebook_data_directory(notebook_path):
    override = _COMPANION_DATA_DIRECTORY.get()
    if override and Path(override).is_dir():
        return Path(override).resolve()
    return Path(notebook_path).resolve().parent


@_memoized_analysis
def find_data_files(notebook_path, code_cells=None, hazards=None):
    """{relative path as written: absolute Path} for the relative data files
    the notebook reads at import time (`pd.read_csv("sales.csv")`,
    `open("config.json")`) that exist beside the notebook -- what the
    compile ships next to the runtime module. A read naming a directory
    (`load_model("saved_model")`) ships every file under it. Paths that
    climb out of the notebook's directory, empty directories, and anything past
    MAX_SHIPPED_DATA_BYTES in total are left out.
    """
    if not notebook_path:
        return {}
    if hazards is None:
        hazards = _find_import_time_hazards(code_cells or [])

    directory = _notebook_data_directory(notebook_path)
    found = {}
    total = 0

    wanted = []
    for item in hazards:
        if item["kind"] in ("file_read", "request_read") and "*" in item["path"]:
            wanted += list(_expand_listing_pattern(directory, item["path"]))
        elif item["kind"] in ("file_read", "request_read"):
            wanted += list(_directory_read_files(directory, item["path"])) or [item["path"]]
    # `%run script.py` files are shipped too (see _run_magic_scripts).
    wanted += _run_magic_scripts(code_cells or [])
    # So are the files a top-level directory listing finds.
    for item in hazards:
        if item["kind"] == "dir_read":
            wanted += list(_expand_listing_pattern(directory, item["path"]))

    limit = max_shipped_data_bytes()
    for path in wanted:
        if path in found:
            continue
        relative = Path(path)
        if ".." in relative.parts or relative.is_absolute():
            continue
        candidate = (directory / relative).resolve()
        try:
            candidate.relative_to(directory)
        except ValueError:
            continue
        if not candidate.is_file():
            continue
        size = candidate.stat().st_size
        if total + size > limit:
            continue
        total += size
        found[path] = candidate

    return found


# `%run script.py` executes the file in the notebook's own namespace. The
# parser leaves it as a "# %run ..." comment, so the script's definitions
# never existed in the compiled app.
_RUN_MAGIC_PATTERN = re.compile(
    r"^# %run(?:[ \t]+-\w+)*[ \t]+(?P<path>\S+\.py)(?:[ \t]+.*)?$", re.MULTILINE,
)

_RUN_SCRIPT_HELPER = """\
# %run helper (notebook-to-api): run a shipped script in this module's namespace
def _nb_run_script(relative):
    import os as _os, runpy as _runpy
    _ns = _runpy.run_path(
        _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), relative),
        init_globals=dict(globals()),
    )
    globals().update(
        {k: v for k, v in _ns.items() if not (k.startswith("__") and k.endswith("__"))}
    )

"""


def _normalized_run_path(path):
    return path[2:] if path.startswith("./") else path


def _run_magic_scripts(code_cells):
    """Relative `.py` paths named by `%run` magics, first-seen order, unique;
    absolute paths, `..` paths and lines inside strings are skipped."""
    scripts = []
    for cell in code_cells:
        unsafe_lines = _lines_inside_multiline_strings(cell)
        for match in _RUN_MAGIC_PATTERN.finditer(cell):
            if cell.count("\n", 0, match.start()) + 1 in unsafe_lines:
                continue
            path = _normalized_run_path(match.group("path"))
            if path.startswith(("/", "~")) or ".." in Path(path).parts:
                continue
            if path not in scripts:
                scripts.append(path)
    return scripts


_ENV_MAGIC_PATTERN = re.compile(
    r"^[ \t]*#[ \t]*%(?:set_)?env[ \t]+(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
    r"(?:[ \t]*=[ \t]*|[ \t]+)(?P<value>\S.*?)[ \t]*$",
    re.MULTILINE,
)


def _env_magic_values(code_cells):
    """{NAME: value} for the `%env NAME=value` / `%env NAME value` /
    `%set_env` magics (the parser leaves each as a "# %env ..." comment), the
    last assignment winning. A bare `%env NAME` only queries a variable, and
    lines inside a multi-line string are text, not magics.

    The magic sets the variable in Jupyter's process; commented out, the
    compiled app never got it, so later os.environ reads failed.
    """
    values = {}
    for cell in code_cells:
        unsafe_lines = _lines_inside_multiline_strings(cell)
        for match in _ENV_MAGIC_PATTERN.finditer(cell):
            if cell.count("\n", 0, match.start()) + 1 in unsafe_lines:
                continue
            values[match.group("name")] = match.group("value")
    return values


def _env_magic_prelude(env_values):
    """Module-top code applying `env_values` with setdefault, so a value the
    deployment sets itself still wins."""
    if not env_values:
        return ""
    lines = ["# %env magics from the notebook (notebook-to-api); deployment values win\n",
             "import os as _nb_os4\n"]
    lines += [
        f"_nb_os4.environ.setdefault({name!r}, {value!r})\n"
        for name, value in env_values.items()
    ]
    return "".join(lines) + "\n"


_DOTENV_LOADERS = frozenset({"load_dotenv", "dotenv_values"})
_DOTENV_KEY_PATTERN = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


def dotenv_files(code_cells, notebook_path):
    """[Path] of the .env file(s) the notebook loads with `load_dotenv()` /
    `dotenv_values()` -- the default ".env" beside the notebook, or a
    literal relative `dotenv_path`. The files themselves rightly never
    ship, but their variable names feed .env.example and
    docker-compose.yml (see _dotenv_keys)."""
    if not notebook_path:
        return []
    directory = Path(notebook_path).resolve().parent
    paths = []
    for cell in code_cells:
        try:
            tree = ast.parse(cell)
        except SyntaxError:
            continue
        aliases = _import_aliases(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            label, name, base = _call_label(node.func)
            if label is None:
                continue
            _, name, _ = _resolve_import_alias(label, name, base, aliases)
            if name not in _DOTENV_LOADERS:
                continue
            arg = node.args[0] if node.args else next(
                (kw.value for kw in node.keywords if kw.arg == "dotenv_path"), None
            )
            if arg is None:
                paths.append(".env")
            elif isinstance(arg, ast.Constant) and isinstance(arg.value, str) \
                    and _is_relative_path(arg.value) and ".." not in Path(arg.value).parts:
                paths.append(arg.value)
    return [directory / relative for relative in dict.fromkeys(paths)]


def _dotenv_keys(code_cells, notebook_path):
    """The variable names (never the values) in the .env files the notebook
    loads (see dotenv_files)."""
    keys = []
    for path in dotenv_files(code_cells, notebook_path):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for line in text.splitlines():
            match = _DOTENV_KEY_PATTERN.match(line)
            if match and match.group(1) not in keys:
                keys.append(match.group(1))
    return keys


@_memoized_analysis
def _find_notebook_env_vars(code_cells, notebook_path=None):
    """[{"name", "required"}] (sorted by name) for the environment variables
    the notebook reads by literal name: `os.environ["X"]`,
    `os.environ.get("X"[, default])` and `os.getenv("X"[, default])` (also
    via `from os import environ, getenv`), anywhere in the code. `required`
    is true for a subscript read, which raises KeyError when unset, and for
    a get/getenv with no default, which hands the notebook None.

    A notebook's API keys and connection strings live there, but nothing
    carried them into the deployment files: docker-compose.yml and
    .env.example named only the app's own NOTEBOOK_API_* variables, so the
    container started without them. The app's own NOTEBOOK_API_* names are
    left out.
    """
    found: dict[str, Any] = {}

    # `import os as o` and `ENV_KEY = "API_TOKEN"; os.environ[ENV_KEY]` read
    # the same variables as the literal spellings; before, the alias and the
    # constant-named key were both invisible, so such a variable was missing
    # from .env.example / the README and its absence only showed at runtime.
    os_names = {"os"}
    str_consts = {}
    parsed_cells = []
    for cell in code_cells:
        try:
            tree = ast.parse(cell)
        except SyntaxError:
            continue
        parsed_cells.append(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                os_names.update(a.asname for a in node.names if a.name == "os" and a.asname)
            elif (
                isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
            ):
                str_consts[node.targets[0].id] = node.value.value

    def key_of(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return str_consts.get(node.id)
        return None

    def is_environ(node):
        return (
            (isinstance(node, ast.Attribute) and node.attr == "environ"
             and isinstance(node.value, ast.Name) and node.value.id in os_names)
            or (isinstance(node, ast.Name) and node.id == "environ")
        )

    def record(name, required):
        if name.startswith("NOTEBOOK_API_") or not name.isidentifier():
            return
        found[name] = found.get(name, False) or required

    for tree in parsed_cells:
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load)
                and is_environ(node.value)
                and key_of(node.slice) is not None
            ):
                record(key_of(node.slice), True)
            elif isinstance(node, ast.Call) and node.args:
                func = node.func
                is_get = (
                    isinstance(func, ast.Attribute) and func.attr == "get" and is_environ(func.value)
                )
                is_getenv = (
                    (isinstance(func, ast.Attribute) and func.attr == "getenv"
                     and isinstance(func.value, ast.Name) and func.value.id in os_names)
                    or (isinstance(func, ast.Name) and func.id == "getenv")
                )
                first = node.args[0]
                if (
                    isinstance(func, ast.Attribute) and func.attr == "get_secret"
                    and isinstance(first, ast.Constant) and isinstance(first.value, str)
                ):
                    record(first.value, True)
                if (
                    isinstance(func, ast.Attribute) and func.attr == "get"
                    and isinstance(func.value, ast.Name) and func.value.id == "userdata"
                    and isinstance(first, ast.Constant) and isinstance(first.value, str)
                ):
                    record(first.value, True)
                if (is_get or is_getenv) and key_of(first) is not None:
                    default = node.args[1] if len(node.args) > 1 else next(
                        (kw.value for kw in node.keywords if kw.arg == "default"), None
                    )
                    has_default = default is not None and not (
                        isinstance(default, ast.Constant) and default.value is None
                    )
                    record(key_of(first), not has_default)

    # Names a loaded .env file supplies (required unless the code already
    # reads them with a default).
    for name in _dotenv_keys(code_cells, notebook_path):
        if not name.startswith("NOTEBOOK_API_"):
            found.setdefault(name, True)

    # Hub downloads (see hub_model_ids) read HF_TOKEN implicitly: a gated or
    # private model/dataset needs it in the container, optional otherwise.
    if "HF_TOKEN" not in found and hub_model_ids(code_cells):
        found["HF_TOKEN"] = False

    set_by_magic = _env_magic_values(code_cells)

    return [
        {"name": name, "required": found[name] and name not in set_by_magic}
        for name in sorted(found)
    ]


def read_notebook_env_vars(output_dir):
    """_find_notebook_env_vars of the runtime module a compile already wrote
    into `output_dir` ([] when there isn't one) -- for the places that
    regenerate deployment files later (deploy tagging an image) without the
    notebook's cells at hand."""
    try:
        source = (Path(output_dir) / "runtime" / "notebook_module.py").read_text(encoding="utf-8")
    except OSError:
        return []
    try:
        metadata = json.loads(
            (Path(output_dir) / COMPILE_METADATA_FILENAME).read_text(encoding="utf-8")
        )
        notebook_path = metadata.get("source_notebook") if isinstance(metadata, dict) else None
    except (OSError, ValueError):
        notebook_path = None
    return _find_notebook_env_vars([source], notebook_path)


def _statement_calls(node):
    """Calls belonging to `node` itself, not to statements nested inside it
    (those are visited on their own) and not inside a lambda or
    comprehension-free nested def."""
    calls = []

    def walk(current):
        for child in ast.iter_child_nodes(current):
            if isinstance(child, (ast.stmt, ast.Lambda)):
                continue
            if isinstance(child, ast.Call):
                calls.append(child)
            walk(child)

    walk(node)
    return calls


KNOWN_DIRECTIVE_NAMES = frozenset({
    "requires", "apt-requires", "exclude", "private", "background", "sync",
    "deprecated", "timeout", "rate-limit", "cache", "tag",
})

ANY_DIRECTIVE_PATTERN = re.compile(
    r"^[ \t]*#\s*notebook-to-api:\s*(?P<name>[A-Za-z][\w-]*)(?P<rest>[^\n]*)$",
    re.MULTILINE,
)

# What may follow a directive's name for its own pattern above to ever match
# it -- "cache abc" or "private now" is a *known* directive that's silently
# ignored just like a typo'd name is.
DIRECTIVE_ARGUMENT_SHAPES = {
    "cache": re.compile(r"\s+\d+\s*"),
    "rate-limit": re.compile(r"\s+\d+\s*"),
    "timeout": re.compile(r"\s+\d+\s*"),
    "tag": re.compile(r"\s+[A-Za-z0-9][A-Za-z0-9 _-]{0,39}?\s*"),
    "private": re.compile(r"\s*"),
    "background": re.compile(r"\s*"),
    "sync": re.compile(r"\s*"),
    "requires": re.compile(r"[ \t]+\S.*"),
}


def _find_unrecognized_directives(code_cells):
    """[{"directive": name, "line": text}] for every
    "# notebook-to-api: <name> ..." comment whose <name> isn't a directive
    this tool implements. A typo ("cahce 60", "rate_limit 5") matches none
    of the per-directive patterns above, so it was silently ignored --
    compiling fine, with the quota/cache/tag the author meant never applied.
    Names are matched case-sensitively, exactly as the real directives are.
    A real directive whose argument is malformed ("cache abc", "timeout",
    "tag Bad!", "private now") is reported too: it matches no pattern
    above either, so it's ignored just the same.
    """
    found = []
    for cell in code_cells:
        for match in ANY_DIRECTIVE_PATTERN.finditer(cell):
            name = match.group("name")
            argument_shape = DIRECTIVE_ARGUMENT_SHAPES.get(name)
            if name in KNOWN_DIRECTIVE_NAMES and (
                argument_shape is None
                or argument_shape.fullmatch(match.group("rest"))
            ):
                continue
            found.append({
                "directive": name,
                "line": match.group(0).strip(),
            })
    return found


def _extract_deprecated_functions(code_cells):
    """{function_name: reason_or_None} for every function `code_cells`
    marks "# notebook-to-api: deprecated" (immediately above its own
    `def`/`async def` line, see DEPRECATED_FUNCTION_DIRECTIVE_PATTERN
    above), across all cells.

    Before this, a notebook author had no way to tell a caller "this
    endpoint still works, but shouldn't be used for new integrations
    going forward" -- the exact, extremely common real-world need behind
    OpenAPI's own standard "deprecated": true field, which every major
    Swagger UI/Redoc renders as a strikethrough with a warning, and many
    third-party client generators either skip or emit with a compiler
    warning of their own. The only existing escape hatches were
    PRIVATE_FUNCTION_DIRECTIVE_PATTERN (removes the endpoint entirely --
    a breaking change for every existing caller, not a soft warning) or
    silently leaving a stale endpoint's own docstring to explain the
    situation in prose no tooling can act on.

    Returns a plain dict (not a set) the same way
    _extract_background_overrides above does, for the identical reason:
    a caller (resolve_deprecation, generator/api_generator.py) needs each
    deprecated function's own optional reason text, not just whether it's
    deprecated at all -- a membership-tested set (the shape
    _extract_private_function_names/_extract_excluded_imports return)
    can't carry that. A function marked deprecated with no reason given
    gets None (not ""), the same "distinct from an empty string"
    convention this project's other docstring-adjacent free-text fields
    already follow, so a caller can tell "no reason given" apart from a
    reason that happens to be empty (which this pattern's own "\\S.*"
    reason capture can never actually produce in the first place, since
    it requires at least one non-whitespace character to match at all).

    A function marked more than once (the same "cell re-run with a
    tweaked reason" scenario BACKGROUND_OVERRIDE_DIRECTIVE_PATTERN's own
    docstring already describes for its own directive) simply keeps
    whichever reason was seen last, mirroring
    deduplicate_functions_by_name's own "last one wins" resolution for a
    function redefined outright -- unlike "background"/"sync", there's no
    contradictory *other* value "deprecated" could conflict with, so no
    error is raised here the way a genuine background/sync conflict is.
    """
    deprecated = {}

    for cell in code_cells:

        for match in _matches_outside_strings(DEPRECATED_FUNCTION_DIRECTIVE_PATTERN, cell):

            reason = match.group("reason")
            deprecated[match.group("name")] = reason.strip() if reason else None

    return deprecated


_WRITEFILE_LINE_PATTERN = re.compile(r"^#\s*%%(?:writefile|file)\s+(?:-a\s+)?(?P<target>\S+)\s*$")


def _writefile_modules(code_cells):
    """{module name: source text} for the `%%writefile name.py` cells.

    The notebook parser comments such a cell out ("# %%writefile ..." plus
    each body line behind "# "), so the module a later cell imports was
    never shipped. Only a top-level `name.py` is recognised; `-a` appends,
    a later write replaces an earlier one.
    """
    modules: dict[str, Any] = {}

    for cell in code_cells:
        lines = cell.split("\n")
        match = _WRITEFILE_LINE_PATTERN.match(lines[0]) if lines else None
        if not match:
            continue
        target = match.group("target")
        if not target.endswith(".py") or "/" in target or "\\" in target:
            continue
        name = target[:-3]
        if not name.isidentifier():
            continue
        append = lines[0].split("%%", 1)[1].split()[1:2] == ["-a"]
        body = "\n".join(
            line[2:] if line.startswith("# ") else ("" if line.strip() in ("", "#") else line)
            for line in lines[1:]
        )
        modules[name] = (modules.get(name, "") + body) if append and name in modules else body

    return modules


def find_local_modules(notebook_path, import_names, code_cells=None):
    """{import name: Path | str} for each of `import_names` that is a module
    (`name.py`) or package (`name/__init__.py`) sitting next to the notebook
    (a Path), or that a `%%writefile name.py` cell in `code_cells` creates (its
    source text, which wins -- the notebook rewrites the file when it runs).

    Jupyter finds those through the notebook's own directory, so a notebook
    can `import helpers` freely -- but compiling listed `helpers` in
    requirements.txt as if it were a PyPI package (a failing `pip install`
    at best, a stranger's same-named package at worst) and never shipped the
    file, so the app died on import with ModuleNotFoundError.
    """
    found = {}

    if notebook_path:
        directory = Path(notebook_path).resolve().parent

        for name in import_names:
            if not str(name).isidentifier():
                continue
            if (directory / f"{name}.py").is_file():
                found[name] = directory / f"{name}.py"
            elif (directory / name / "__init__.py").is_file():
                found[name] = directory / name

    if code_cells:
        written = _writefile_modules(code_cells)
        for name in import_names:
            if name in written:
                found[name] = written[name]

    return found


# pandas I/O methods that import an optional engine pandas does not install
# with itself (`pip install pandas` alone makes `pd.read_excel` raise
# ImportError: Missing optional dependency 'openpyxl').
_PANDAS_OPTIONAL_ENGINES = (
    ("openpyxl", re.compile(r"\b(?:read_excel|to_excel|ExcelFile|ExcelWriter)\s*\(")),
    ("pyarrow", re.compile(r"\b(?:read|to)_(?:parquet|feather|orc)\s*\(")),
    ("lxml", re.compile(r"\bread_(?:html|xml)\s*\(")),
    ("tabulate", re.compile(r"\bto_markdown\s*\(")),
    ("jinja2", re.compile(r"\bto_latex\s*\(|\.style\b")),
    ("tables", re.compile(r"\b(?:read|to)_hdf\s*\(")),
    ("matplotlib", re.compile(r"\.plot(?:\.\w+)?\s*\(|\.(?:hist|boxplot)\s*\(")),
)


def pandas_implied_imports(code_cells, imports):
    """Optional-engine packages the notebook's pandas calls need at runtime
    but never import by name. Empty unless pandas itself is imported."""
    if "pandas" not in imports:
        return set()
    return {
        package
        for package, pattern in _PANDAS_OPTIONAL_ENGINES
        if any(pattern.search(cell) for cell in code_cells)
    }


def extract_third_party_imports(code_cells, notebook_path=None):
    """The raw, STANDARD_LIBS-filtered import names `code_cells` (already
    filtered to parseable cells, as compile_notebook_to_api's own
    `code_cells` already is) collect -- before any distribution-name
    resolution or version pinning, exactly the shape resolve_requirements
    (below) itself expects as its own "imports" argument.

    Factored out of compile_notebook_to_api, which used to assemble this
    same set/filter pass inline just before calling write_requirements --
    routes/upload.py's requirements-preview endpoint needs the identical
    "what does this notebook actually import" step to build a preview
    without writing anything to disk, and duplicating it inline a second
    time there would risk the exact kind of two-copies-silently-drift
    problem _third_party_dependencies' own docstring (backend/inspector.py)
    already describes happening once before, for a related but distinct
    computation.

    Also filters out anything _extract_excluded_imports (above) collects
    from the same `code_cells` -- applied here, in the one place both
    compile_notebook_to_api and the requirements-preview endpoint already
    share, rather than at each call site separately.
    """
    imports = set()

    siblings = sibling_notebooks(notebook_path, code_cells, strict=False)
    code_cells = [*code_cells, *siblings.cells]

    for cell in code_cells:
        imports.update(extract_imports_from_code(cell))

    imports |= pandas_implied_imports(code_cells, imports)

    excluded = _extract_excluded_imports(code_cells)

    local = {**find_local_modules(notebook_path, imports, code_cells), **siblings.modules}

    # A %%writefile module's own imports live in commented-out text, so scan
    # its source for the dependencies it needs.
    written = _writefile_modules(code_cells)
    for source in written.values():
        imports.update(extract_imports_from_code(source))

    # The notebook's own `pip install ./pkg` packages come from the build context, never from a package index.
    local_paths = pip_install_option_report(code_cells)["local_paths"]
    reserved = plan_local_packages(local_paths, notebook_path or "notebook.ipynb")["reserved"] if local_paths else set()

    return [
        imp for imp in imports
        if imp not in STANDARD_LIBS and imp not in excluded and imp not in local
        and _normalize_distribution_name(imp) not in reserved
        and imp not in written and imp != "kaggle_secrets"
    ]


# Matches the leading package-name token of a requirement spec (PEP 508
# distribution name rules: letters/digits/"."/"_"/"-"), stopping at the
# first character that can only belong to a version specifier, extras
# bracket, or "@ <url>" direct-reference suffix -- see
# _explicit_requirement_package_name below for what this is for.
#
# The trailing lookahead is load-bearing, not cosmetic: without it, a bare
# VCS/URL spec with no "name @ " prefix at all (e.g.
# "git+https://example.com/pkg.git", one of the exact "no reliable way to
# name" examples this pattern's own docstring below already calls out)
# still matched -- "[A-Za-z0-9._-]*" has no reason to stop before the "+"
# any earlier than it does, so it happily captured "git" as though that
# were the actual package name. Confirmed: this pattern alone (with no
# lookahead) returned "git" for that exact input, silently
# mis-identifying an arbitrary, unrelated VCS spec as declaring a package
# literally named "git" -- the false "same package" match
# _explicit_requirement_package_name below exists to avoid, not manufacture.
# Anchoring the match to end only where PEP 508 actually allows a name to
# end (whitespace, "[", a version comparator, ";", "@", or end of string)
# makes this return None for that case instead, matching what the
# docstring already claims.
_REQUIREMENT_SPEC_NAME_PATTERN = re.compile(
    r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(?=\s|\[|==|!=|<=|>=|~=|===|<|>|=|;|@|$)"
)


def _explicit_requirement_package_name(spec):
    """The package name `spec` (one "# notebook-to-api: requires <spec>"
    line, or an auto-pinned "name==version" one) declares, or None if
    `spec` doesn't start with one at all (e.g. a bare VCS URL with no
    "#egg=name" or "name @ " prefix, which this tool has no reliable way
    to name).

    Used by resolve_requirements below to tell whether an explicit
    directive and an auto-detected import are naming the *same* package,
    even though their own spec strings never match exactly (a pin can
    carry a version/extras/URL an auto-detected "name==version" line
    never would).
    """
    match = _REQUIREMENT_SPEC_NAME_PATTERN.match(spec)

    return match.group(1) if match else None


# PEP 503's own normalization algorithm, verbatim: lowercase, then
# collapse any run of "-"/"_"/"." into a single "-". PyPI treats
# "scikit-learn"/"scikit_learn"/"Scikit.Learn"/... as the exact same
# project for this reason -- pip resolves all of them identically -- so
# any comparison here asking "do these two specs name the same
# distribution" must normalize this way too, not just lowercase (which
# only handles the case-insensitivity half of PyPI's own equivalence
# rule, not the separator half).
_PEP_503_SEPARATOR_RUN_PATTERN = re.compile(r"[-_.]+")


def _normalize_distribution_name(name):
    """`name` normalized the identical way PyPI itself normalizes a
    project name (PEP 503) -- used everywhere in this file that asks "do
    these two package names refer to the same PyPI distribution", so
    "python-dateutil" and "python_dateutil" (or "NumPy" and "numpy") are
    always recognized as the same package, exactly as pip itself would.
    """
    return _PEP_503_SEPARATOR_RUN_PATTERN.sub("-", name).lower()


def resolve_requirements(imports, explicit_requirements=None, excluded_imports=None):
    """The exact, sorted requirements.txt lines write_requirements (below)
    would write for `imports` (a notebook's own third-party imports, e.g.
    from extract_third_party_imports above) and `explicit_requirements`
    (see _extract_explicit_requirements) -- computed without writing
    anything to disk, so a caller can preview what a compile would
    produce there without actually running one.

    `excluded_imports` (see _extract_excluded_imports) raises ValueError
    when an explicit requirement names the same package a "# notebook-to-
    api: exclude" directive opts out of requirements.txt -- a direct
    contradiction of the notebook's own declared intent, the same
    "conflicting directives" treatment _extract_explicit_requirements'
    own docstring already gives two "requires" directives naming the
    same package, or _extract_background_overrides' own identical
    treatment for "background"/"sync" on the same function. Confirmed
    exploitable before this check existed: `extract_third_party_imports`
    already drops an excluded import from `imports` before it ever
    reaches this function, but a stale/leftover "# notebook-to-api:
    requires numpy==1.24.0" directive left behind after adding
    "# notebook-to-api: exclude numpy" (e.g. numpy already vendored into
    a custom base image, the exact use case _extract_excluded_imports'
    own docstring gives) still made it into requirements.txt unfiltered,
    silently overriding the author's own explicit opt-out and pip-
    installing the very package "exclude" was supposed to keep out.
    Resolved against `distribution_name_for_import` the same way
    `imports` itself already is just below, since "exclude" names a raw
    *import* name while "requires" names a PyPI *distribution* name, and
    the two frequently differ (see distribution_name_for_import's own
    docstring) -- an "exclude cv2" must still catch a "requires
    opencv-python==...", not just a literal "requires cv2==...".

    Factored out of write_requirements, which used to compute this same
    value immediately before writing it out; write_requirements below now
    just calls this and writes the result, so a preview built from this
    function can never drift from what an actual compile would produce.

    An auto-detected import whose own resolved distribution name matches
    an explicit requirement's own package name (see
    _explicit_requirement_package_name above) is dropped from the
    auto-pinned set entirely -- confirmed exploitable before this: a
    notebook importing a package directly (e.g. `import numpy`) while
    also declaring "# notebook-to-api: requires numpy==1.24.0" (to pin a
    specific version this tool's own auto-resolution wouldn't have
    chosen) got *both* lines written to requirements.txt side by side --
    the auto-detected "numpy==<installed-version>" and the explicit
    "numpy==1.24.0" -- two version-pinned lines for the same distribution,
    which pip treats as an unsatisfiable requirement and refuses outright
    (`pip install -r requirements.txt` failing with "Double requirement
    given"), breaking `deploy`'s own Docker build over exactly the kind
    of explicit override this directive exists to let a notebook author
    make. The explicit line always wins; nothing here validates that its
    own version/extras are otherwise sensible, the same "copied through
    verbatim, unvalidated" contract _extract_explicit_requirements'
    own docstring already establishes for it.
    """

    # watchdog is a dependency of this tool's own `serve` command (it
    # watches the notebook file for changes to trigger a hot recompile --
    # see backend/serve.py). The generated app itself never imports it
    # (see generator/api_generator.py); every compiled app was shipping it
    # as dead weight in requirements.txt and, from there, in its Docker
    # image.
    core_dependencies = [
        "fastapi",
        "uvicorn",
        "pydantic",
    ]

    final_deps = sorted(
        (set(imports) - STDLIB_REMOVED_WITHOUT_PYPI_BACKPORT)
        | set(core_dependencies)
    )

    # Resolve each notebook import to the actual PyPI distribution name
    # that provides it before pinning -- see distribution_name_for_import's
    # own docstring for why this can't just pin the raw import name
    # directly. A set here (not a list) since two distinct import names
    # occasionally resolve to the same distribution (e.g. "attr" and
    # "attrs" are both provided by the "attrs" distribution), and this
    # must not write a duplicate requirements.txt line for it.
    distribution_names = sorted({
        distribution_name_for_import(dep) for dep in final_deps
    })

    explicit_requirements = explicit_requirements or []

    # Normalized via _normalize_distribution_name -- the identical PEP
    # 503 rule PyPI itself applies to a project name -- not just
    # lowercased: PyPI treats "numpy"/"NumPy" as the same project (case),
    # but also "python-dateutil"/"python_dateutil" and "zope.interface"/
    # "zope-interface" (separator runs). Confirmed exploitable with only
    # case-folding: a notebook `import dateutil` (auto-resolves to
    # "python-dateutil" via distribution_name_for_import) alongside its
    # own "# notebook-to-api: requires python_dateutil==2.9.0" -- a
    # perfectly ordinary, pip-valid way to spell that pin -- produced
    # *both* "python-dateutil==<auto>" and "python_dateutil==2.9.0" in
    # requirements.txt, the exact "Double requirement given" pip failure
    # this function's own docstring already describes fixing, just
    # reproduced through a separator spelling difference instead of a
    # case one.
    explicit_package_names = {
        _normalize_distribution_name(name)
        for name in (
            _explicit_requirement_package_name(spec)
            for spec in explicit_requirements
        )
        if name is not None
    }

    excluded_import_by_distribution_name = {
        _normalize_distribution_name(distribution_name_for_import(name)): name
        for name in (excluded_imports or ())
    }

    for spec in explicit_requirements:

        package_name = _explicit_requirement_package_name(spec)

        if package_name is None:
            continue

        excluded_import_name = excluded_import_by_distribution_name.get(
            _normalize_distribution_name(package_name)
        )

        if excluded_import_name is not None:
            raise ValueError(
                f"'# notebook-to-api: requires {spec}' conflicts with "
                f"'# notebook-to-api: exclude {excluded_import_name}' -- "
                f"both name the same package ('{package_name}'). Remove "
                "one of them."
            )

    # Drops any auto-detected distribution an explicit directive already
    # names -- see this function's own docstring above for the conflicting-
    # pin this closes. Still deduplicated only by exact matching text
    # against *other* explicit requirements below, not by which PyPI
    # distribution a line actually refers to: this can't tell that
    # "opencv-python==4.9.0.80" and "opencv-python-headless==4.9.0.80"
    # ultimately provide the same `cv2` import, so declaring one doesn't
    # suppress the other if the notebook also imports it directly -- only
    # an auto-detected import colliding with an *explicit* requirement is
    # resolved in the explicit one's favor.
    pinned_deps = [
        _pinned_requirement(dep) for dep in distribution_names
        if _normalize_distribution_name(dep) not in explicit_package_names
    ]

    # fastapi's telemetry hook calls into opentelemetry-api, and a newer
    # release than the one this tool resolved can break every request in the
    # container (TypeError from get_logger). Pin it when fastapi pulls it in.
    if (
        "fastapi" not in explicit_package_names
        and "opentelemetry-api" not in explicit_package_names
        and any(d.startswith("fastapi==") for d in pinned_deps)
    ):
        try:
            from importlib.metadata import requires, version
            if any(r.lower().startswith("opentelemetry-api") for r in (requires("fastapi") or [])):
                pinned_deps.append(f"opentelemetry-api=={version('opentelemetry-api')}")
        except Exception:
            pass

    return sorted(set(pinned_deps) | set(explicit_requirements))


# A requirement spec carrying a version operator or a direct reference.
_REQUIREMENT_HAS_VERSION = re.compile(r"(===|==|~=|!=|>=|<=|<|>|@|://)")


def unpinned_requirements(requirements_path):
    """Entries of a generated requirements.txt that carry no version constraint
    (the deliberate fallback for packages not installed where the notebook was
    compiled), in file order. Blank lines and comments are ignored."""
    with open(requirements_path, encoding="utf-8") as f:
        lines = [line.strip() for line in f]
    return [
        line for line in lines
        if line and not line.startswith("#") and not _REQUIREMENT_HAS_VERSION.search(line)
    ]


# --- Reproducible requirements: opt-in version resolution --------------------------------------
# A library the notebook imports that is not installed where it is compiled is listed in
# requirements.txt without a version, so every image build installs whatever PyPI publishes that
# day. With resolution enabled (`compile --resolve-versions`) those names are resolved once, at
# compile time, with pip's own resolver (`pip install --dry-run --report`, nothing is installed)
# for the interpreter running the compile -- the one the generated Dockerfile's image matches --
# and written as name==version. The same resolver answers always give the same file.

_RESOLUTION: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("notebook_to_api_version_resolution", default=None)
_PINNABLE_REQUIREMENT = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[A-Za-z0-9._,-]*\])?$")


class VersionResolutionError(RuntimeError):
    """Versions could not be resolved (offline, unknown package, no matching distribution)."""


def _normalized_distribution_name(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def pip_dry_run_resolver(requirements, python_executable=None, timeout=300):
    """{normalized name: version} for the given requirement strings, as pip would install them
    for `python_executable` (default: this interpreter). Uses `pip install --dry-run --report`."""
    import json
    import subprocess
    import sys
    import tempfile

    with tempfile.TemporaryDirectory() as scratch:
        report = os.path.join(scratch, "report.json")
        command = [
            python_executable or sys.executable, "-m", "pip", "install", "--dry-run", "--ignore-installed",
            "--quiet", "--disable-pip-version-check", "--no-input", "--report", report, *requirements,
        ]
        try:
            completed = compile_cancellation.run_subprocess(command, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise VersionResolutionError(f"pip could not be run ({type(exc).__name__})") from None
        if completed.returncode != 0:
            lines = [line for line in (completed.stderr or "").splitlines() if line.strip()]
            raise VersionResolutionError(lines[-1][:200] if lines else "pip failed")
        try:
            with open(report, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            raise VersionResolutionError("pip produced no readable report") from None
    return {
        _normalized_distribution_name(item["metadata"]["name"]): item["metadata"]["version"]
        for item in data.get("install", [])
        if item.get("requested") and "metadata" in item
    }


_TARGET_ARCHES = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}


class TargetEnvironment:
    """The environment a generated image runs in, which a dependency lock must describe: Linux, one CPU
    architecture and the Python the image uses (the one that compiled the notebook). `explicit` is true when the
    caller named the platform rather than taking the compiling host's architecture."""

    def __init__(self, platform_name=None, python_version=None):
        arch = (platform_name or "").split("/")[-1].strip().lower() if platform_name else ""
        if platform_name and (not platform_name.lower().startswith("linux/") or arch not in _TARGET_ARCHES):
            raise VersionResolutionError(
                f"unsupported target platform {platform_name!r}: use linux/amd64 or linux/arm64")
        import platform

        self.explicit = bool(platform_name)
        self.arch = _TARGET_ARCHES.get(arch) or _TARGET_ARCHES.get(platform.machine().lower(), platform.machine().lower())
        self.docker_platform = "linux/" + ("amd64" if self.arch == "x86_64" else "arm64")
        self.python_version = python_version or ".".join(map(str, sys.version_info[:2]))
        self.abi = "cp" + self.python_version.replace(".", "")

    def pip_arguments(self):
        """pip's resolver options for this target. Only wheels can be resolved for a platform other than the one
        running pip, so --only-binary=:all: is part of them (and --target keeps pip from touching anything)."""
        glibc = ("manylinux_2_28", "manylinux_2_17", "manylinux2014", "manylinux2010", "manylinux1")
        arguments = ["--python-version", self.python_version, "--implementation", "cp", "--abi", self.abi,
                     "--only-binary=:all:"]
        for tag in (*glibc, "linux"):
            arguments += ["--platform", f"{tag}_{self.arch}"]
        return arguments

    def as_dict(self):
        return {"python": self.python_version, "platform": self.docker_platform, "abi": self.abi,
                "arch": self.arch, "resolved_for": "target image" if self.explicit else "compiling host's architecture"}


def target_environment(platform_name=None, python_version=None):
    return TargetEnvironment(platform_name, python_version)


def pip_hash_resolver(requirements, python_executable=None, timeout=300, target=None):
    """[(normalized name, version, sha256 hex)] for every distribution pip would install for
    `requirements` (direct and transitive), with the digest of the exact file pip would download for
    this interpreter and platform (`pip install --dry-run --report`; nothing is installed). A wheel
    is platform specific, so with `target` (a TargetEnvironment) pip resolves for that Python and Linux
    architecture instead of this host; a distribution with no wheel for it is an error, never a host fallback."""
    import json
    import subprocess
    import sys
    import tempfile

    with tempfile.TemporaryDirectory() as scratch:
        report = os.path.join(scratch, "report.json")
        command = [
            python_executable or sys.executable, "-m", "pip", "install", "--dry-run", "--ignore-installed",
            "--quiet", "--disable-pip-version-check", "--no-input", "--report", report,
            *(target.pip_arguments() + ["--target", os.path.join(scratch, "target")] if target else []), *requirements,
        ]
        try:
            completed = compile_cancellation.run_subprocess(command, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise VersionResolutionError(f"pip could not be run ({type(exc).__name__})") from None
        if completed.returncode != 0:
            lines = [line for line in (completed.stderr or "").splitlines() if line.strip()]
            reason = lines[-1][:200] if lines else "pip failed"
            if target:
                reason = (f"cannot resolve a hash lock for {target.docker_platform} / Python {target.python_version}: "
                          f"{reason} (a library without a wheel for that target cannot be locked from another host)")
            raise VersionResolutionError(reason)
        try:
            with open(report, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            raise VersionResolutionError("pip produced no readable report") from None
    locked = []
    for item in data.get("install", []):
        info = (item.get("download_info") or {}).get("archive_info") or {}
        digest = (info.get("hashes") or {}).get("sha256")
        if not digest and str(info.get("hash", "")).startswith("sha256="):
            digest = info["hash"][len("sha256="):]
        meta = item.get("metadata") or {}
        if not digest or not re.fullmatch(r"[0-9a-f]{64}", digest) or not meta.get("name") or not meta.get("version"):
            raise VersionResolutionError(
                f"pip reported no sha256 for {meta.get('name', 'a dependency')}; it cannot be hash-pinned")
        locked.append((_normalized_distribution_name(meta["name"]), meta["version"], digest))
    return sorted(set(locked))


_EXACT_REQUIREMENT = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9._+!-]*)$")


def lock_requirements_with_hashes(requirements_path, resolver=None, target=None):
    """Rewrite requirements.txt as a complete hash-pinned lock: every direct and transitive
    dependency as `name==version --hash=sha256:...`, installable with `pip install --require-hashes`.
    Every existing line must already be an exact `name==version` pin (compile with --resolve-versions
    or install the libraries here first); anything else raises VersionResolutionError and the file is
    left untouched. Returns the number of locked distributions."""
    with open(requirements_path, encoding="utf-8") as f:
        original = f.read()
    direct = [line.strip() for line in original.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    custom_index = [line for line in direct if line.startswith(("--index-url", "--extra-index-url", "-i "))]
    if custom_index:
        raise VersionResolutionError(
            "requirements.txt uses a custom package index (" + ", ".join(_redact_text(line) for line in custom_index)
            + "); hashes are resolved against the default index only, so the build cannot be hash-locked"
        )
    loose = [line for line in direct if not _EXACT_REQUIREMENT.match(line)]
    if loose:
        raise VersionResolutionError(f"not pinned to an exact version: {', '.join(loose)}")
    if not direct:
        return 0
    locked = (resolver or pip_hash_resolver)(direct, target=target) if target else (resolver or pip_hash_resolver)(direct)
    wanted = {_normalized_distribution_name(_exact_requirement_name(line)) for line in direct}
    if not wanted <= {name for name, _version, _digest in locked}:
        raise VersionResolutionError("the resolver did not return every requested dependency")
    grouped: dict[tuple[str, str], list[str]] = {}
    for name, version, digest in locked:
        grouped.setdefault((name, version), []).append(digest)
    lines = ["# Hash-locked by notebook-to-api (--require-hashes): install with `pip install --require-hashes -r`.",
             "# Hashes are of the files pip chose for "
             + (f"{target.docker_platform}, Python {target.python_version}." if target else "the platform that compiled this notebook.")]
    for (name, version), digests in sorted(grouped.items()):
        lines.append(f"{name}=={version} \\\n    " + " \\\n    ".join(f"--hash=sha256:{d}" for d in sorted(digests)))
    with open(requirements_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return len(grouped)


def require_hashes_in_dockerfile(dockerfile_path, target=None):
    """Make the Dockerfile's dependency install verify the hashes: `pip install --require-hashes`."""
    with open(dockerfile_path, encoding="utf-8") as f:
        text = f.read()
    old = "pip install --no-cache-dir -r requirements.txt"
    if old not in text:
        raise VersionResolutionError("the Dockerfile has no requirements install step to harden")
    with open(dockerfile_path, "w", encoding="utf-8") as f:
        text = text.replace(old, "pip install --no-cache-dir --require-hashes -r requirements.txt")
        if target is not None and target.explicit:
            # the image is built for the platform the hashes were resolved for, whatever machine builds it
            text = re.sub(r"^FROM (?!--platform)", f"FROM --platform={target.docker_platform} ", text, flags=re.M)
        f.write(text)


def hash_lock_enabled(flag=None, environ=None):
    """Whether a compile tries to hash-lock requirements.txt: on by default, so a normal compile is reproducible
    whenever the lock can really be resolved. An explicit flag wins, then NOTEBOOK_API_HASH_LOCK (0/false/no/off
    disables)."""
    if flag is not None:
        return bool(flag)
    raw = (os.environ if environ is None else environ).get("NOTEBOOK_API_HASH_LOCK", "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _exact_requirement_name(line: str) -> str:
    match = _EXACT_REQUIREMENT.match(line)
    if match is None:
        raise VersionResolutionError(f"not an exact requirement: {line}")
    return match.group(1)


def apply_hash_lock(output_dir, target=None, resolver=None):
    """Hash-lock `output_dir`: requirements.txt becomes a complete lock (direct and transitive dependencies with
    sha256 hashes for `target`), the Dockerfile installs with --require-hashes, the SBOM is rewritten and the compile
    metadata records the result. All or nothing: any failure restores the files and raises VersionResolutionError,
    so a half-locked application is never left behind. Returns the number of locked distributions."""
    from backend.generator.sbom_generator import SBOMError, write_sbom

    names = ("requirements.txt", "Dockerfile")
    saved: dict[str, bytes | None] = {}
    for name in names:
        try:
            with open(os.path.join(output_dir, name), "rb") as f:
                saved[name] = f.read()
        except OSError:
            saved[name] = None
    try:
        locked = lock_requirements_with_hashes(os.path.join(output_dir, "requirements.txt"), resolver=resolver, target=target)
        require_hashes_in_dockerfile(os.path.join(output_dir, "Dockerfile"), target=target)
        application = "notebook_app"  # the SBOM names the application, never the directory it happened to be built in
        try:
            with open(os.path.join(output_dir, ".compile_metadata.json"), encoding="utf-8") as handle:
                application = str(json.load(handle).get("package_name") or application)
        except (OSError, ValueError, AttributeError):
            pass
        write_sbom(output_dir, application)
        refresh_dependency_lock_metadata(output_dir, target)
        return locked
    except (VersionResolutionError, SBOMError, OSError) as exc:
        for name, data in saved.items():
            if data is not None:
                with open(os.path.join(output_dir, name), "wb") as f:
                    f.write(data)
        refresh_dependency_lock_metadata(output_dir, target)
        raise VersionResolutionError(str(exc)) from None


def resolve_versions_enabled(flag=None, environ=None):
    """Whether a compile pins unresolved libraries: the explicit flag wins, then
    NOTEBOOK_API_RESOLVE_VERSIONS (0/false/no/off disables), and the default is on."""
    if flag is not None:
        return bool(flag)
    raw = (os.environ if environ is None else environ).get("NOTEBOOK_API_RESOLVE_VERSIONS", "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def begin_version_resolution(resolver=None):
    """Turn version resolution on for the compiles that follow in this context. Returns the state
    dict (its "result" is filled in by the compile). `resolver(requirements) -> {name: version}`
    is injectable for tests; the default asks pip."""
    state = {"resolver": resolver or pip_dry_run_resolver, "result": None}
    _RESOLUTION.set(state)
    return state


@contextlib.contextmanager
def resolving_versions(resolver=None):
    """`with resolving_versions(resolver) as state:` -- begin_version_resolution for a block."""
    token = None
    try:
        state = {"resolver": resolver or pip_dry_run_resolver, "result": None}
        token = _RESOLUTION.set(state)
        yield state
    finally:
        if token is not None:
            _RESOLUTION.reset(token)


def _pin_resolved_versions(all_deps):
    """Apply version resolution (when enabled) to resolve_requirements' lines, keeping their
    order. Unresolvable libraries stay unpinned with a warning; nothing here fails a compile."""
    state = _RESOLUTION.get()
    if state is None:
        return all_deps
    from datetime import datetime, timezone

    unpinned = [dep for dep in all_deps if not _REQUIREMENT_HAS_VERSION.search(dep)]
    pinnable = [dep for dep in unpinned if _PINNABLE_REQUIREMENT.match(dep)]
    stamp = datetime.now(timezone.utc).isoformat()
    if not pinnable:
        state["result"] = {"status": "nothing_to_resolve", "resolved_at": stamp, "pinned": {}, "reproducible": True}
        return all_deps
    try:
        resolved = state["resolver"](pinnable)
    except Exception as exc:  # noqa: BLE001 - offline or unresolvable must not break the compile
        reason = str(exc)[:200] or type(exc).__name__
        state["result"] = {"status": "unresolved", "reason": reason, "resolved_at": stamp, "pinned": {},
                           "reproducible": False}
        print(
            f"\n⚠ Could not resolve versions ({reason}); requirements.txt keeps "
            f"{', '.join(pinnable)} unpinned, so this build is NOT reproducible. Check the network or "
            "pip configuration and recompile (or pass --no-resolve-versions to accept floating versions).\n"
        )
        return all_deps
    pinned, lines = {}, []
    for dep in all_deps:
        if dep in pinnable:
            match = _PINNABLE_REQUIREMENT.match(dep)
            if match is None:
                continue
            version = resolved.get(_normalized_distribution_name(match.group(1)))
            if version:
                pinned[dep] = version
                dep = f"{dep}=={version}"
        lines.append(dep)
    missing = [dep for dep in pinnable if dep not in pinned]
    state["result"] = {
        "status": "resolved" if not missing else "partial", "resolver": "pip install --dry-run --report",
        "resolved_at": stamp, "pinned": dict(sorted(pinned.items())), "unresolved": missing,
        "reproducible": not missing,
    }
    if pinned:
        print("Pinned versions resolved at compile time: " + ", ".join(f"{k}=={v}" for k, v in sorted(pinned.items())))
    if missing:
        print(f"\n⚠ No version found for {', '.join(missing)}; left unpinned.\n")
    return lines


def write_requirements(
    imports, output_dir, explicit_requirements=None, excluded_imports=None, option_lines=None
):

    requirements_path = os.path.join(
        output_dir,
        "requirements.txt"
    )

    all_deps = _pin_resolved_versions(
        resolve_requirements(imports, explicit_requirements, excluded_imports)
    )

    with open(requirements_path, "w", encoding="utf-8") as f:
        for option in option_lines or ():
            f.write(option + "\n")
        for dep in all_deps:
            f.write(dep + "\n")

    print(
        f"requirements.txt generated with dependencies: {all_deps}"
    )
    for option in option_lines or ():
        print(f"requirements.txt carries the notebook's package index option: {_redact_text(option)}")

    # A library the notebook imports is pinned to the version installed where
    # the compile runs; one that isn't installed there is written bare, so the
    # image builds with whatever pip resolves that day -- not the version the
    # notebook was developed against. Say so instead of staying silent.
    no_backport = sorted(set(imports) & STDLIB_REMOVED_WITHOUT_PYPI_BACKPORT)
    if no_backport:
        print(
            "\n⚠ Left out of requirements.txt: "
            f"{', '.join(no_backport)}. Python 3.13 removed these from the "
            "standard library and PyPI has no replacement, so the compiled "
            "app cannot import them on this Python.\n"
        )

    unpinned = [dep for dep in all_deps if not _REQUIREMENT_HAS_VERSION.search(dep)]
    if unpinned:
        print(
            "\n⚠ Not version-pinned in requirements.txt: "
            f"{', '.join(unpinned)}.\n"
            "  Installs will use the latest versions. For libraries the notebook "
            "imports, install them in the Python environment running this "
            "compile and recompile to pin the versions it was written against.\n"
        )


COMPILE_METADATA_FILENAME = ".compile_metadata.json"
# Bumped when .compile_metadata.json changes in a way an older generator cannot read back safely. A project whose
# recorded version is newer than this is refused on recompile; an older or missing one is upgraded in place.
METADATA_SCHEMA_VERSION = 1

# Serializes compile_notebook_to_api's multi-file writes to a given
# output_dir (see its own docstring below), and is also held by any
# dashboard route that reads that same directory's compiled output --
# POST /api/deploy's Docker build, POST /api/export-openapi's import of
# the compiled app, and GET /api/download's zip of it (see
# routes/upload.py) -- so none of them can observe a directory
# mid-write, torn between an old and a new compile. A plain
# threading.Lock, not a per-output_dir one: every dashboard process
# already funnels all of these through a single GENERATED_DIR, and the
# CLI's own compile/inspect/serve/deploy commands each run in their own
# process with nothing else to contend with, so one process-wide lock is
# exactly the right granularity without adding a locking scheme keyed by
# path.
# Reentrant so compile_notebook_to_api's failure cleanup can hold it around
# the locked compile body itself.
COMPILE_LOCK = threading.RLock()

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None  # type: ignore[assignment]


_HELD_DIRECTORY_LOCKS: set[str] = set()  # guarded by COMPILE_LOCK: a nested compile must not wait for its own flock


@contextlib.contextmanager
def _output_dir_process_lock(output_dir):
    """_exclusive_output_dir, re-entrant for the thread that holds COMPILE_LOCK."""
    key = os.path.realpath(output_dir)
    if key in _HELD_DIRECTORY_LOCKS:
        yield
        return
    with _exclusive_output_dir(output_dir):
        _HELD_DIRECTORY_LOCKS.add(key)
        try:
            yield
        finally:
            _HELD_DIRECTORY_LOCKS.discard(key)


@contextlib.contextmanager
def _exclusive_output_dir(output_dir):
    """Serialize compiles that target the same output directory across processes.

    COMPILE_LOCK only covers one process; parallel CLI runs (a CI matrix, two shells) saw each
    other's half-written files and failed with a misleading "not the output of an earlier
    compile". The lock file lives in the temp directory, keyed by the directory's real path,
    so it is never a generated artefact and is not lost when the output directory is replaced.
    The kernel releases it when its holder exits, however it exits."""
    try:
        key = hashlib.sha256(os.path.realpath(output_dir).encode("utf-8", "surrogateescape")).hexdigest()[:32]
        lock_dir = os.path.join(tempfile.gettempdir(), "notebook-to-api-compile-locks")
        os.makedirs(lock_dir, mode=0o700, exist_ok=True)
        fd = os.open(os.path.join(lock_dir, key + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        # e.g. the shared temp directory's lock folder belongs to another user: the in-process lock still holds, and
        # a compile must not fail because the extra cross-process protection is unavailable.
        yield
        return
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        elif msvcrt is not None:  # pragma: no cover - Windows
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
        yield
    finally:
        try:
            if fcntl is None and msvcrt is not None:  # pragma: no cover - Windows
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)  # closing the descriptor releases a flock


def notebook_failure_location(exc):
    """" (runtime/notebook_module.py line N: `source`)" for the innermost
    frame of `exc`'s traceback that runs the notebook's own code, or "".

    A notebook that raises while the compiled app imports (a top-level
    `1/0`, a missing file, a bad call) was reported as just
    "ZeroDivisionError: division by zero" -- nothing said where in the
    notebook it happened. The runtime module is the notebook's cells joined
    together, so the line number and its text are what lead back to the cell.
    """
    import linecache

    location = None
    traceback = getattr(exc, "__traceback__", None)
    while traceback is not None:
        filename = traceback.tb_frame.f_code.co_filename
        if filename.replace("\\", "/").endswith("/runtime/notebook_module.py"):
            location = (filename, traceback.tb_lineno)
        traceback = traceback.tb_next

    if location is None:
        return ""

    filename, line_number = location
    source = linecache.getline(filename, line_number).strip()
    suffix = f": `{source}`" if source else ""
    return f" (runtime/notebook_module.py line {line_number}{suffix})"


def hash_notebook_file(notebook_path):
    """SHA-256 of `notebook_path`'s raw bytes, as a hex digest.

    Used to detect when the notebook that produced the current
    `generated/` output has since been modified (see
    write_compile_metadata below and
    list_notebooks/_currently_compiled_notebook_metadata in
    routes/upload.py) -- a content hash survives a touch/copy/re-upload
    that doesn't actually change the bytes, unlike comparing mtimes,
    which would flag those as "changed" even though nothing meaningful
    did.
    """
    hasher = hashlib.sha256()

    with open(notebook_path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            hasher.update(chunk)

    return hasher.hexdigest()


# Every file a real compile actually writes into output_dir, relative to
# it -- "app.py" itself is appended separately in
# _generated_files_sha256 below, since its own filename is a caller-
# supplied output_path, not a fixed literal the way these eight are.
# Deliberately a fixed list, not a generic directory walk: an operator's
# own unrelated file dropped into output_dir by hand (or a later POST
# /api/export-openapi/export-sdk's own openapi.json/sdk/, which a
# compile never produces and clear_stale_export_artifacts already treats
# as not part of "this compile's own output") must never affect this
# hash -- only these specific compile-produced artifacts should.
_GENERATED_OUTPUT_RELATIVE_PATHS = (
    "requirements.txt",
    "Dockerfile",
    ".dockerignore",
    "docker-compose.yml",
    "kubernetes.yaml",
    ".env.example",
    "README.md",
    os.path.join("runtime", "notebook_module.py"),
    os.path.join("runtime", "notebook_line_map.json"),
)


def _generated_file_hashes(output_dir, app_filename="app.py"):
    """{relative path: sha256} for each compile-written file present in `output_dir` (the per-file form of
    _generated_files_sha256), so a later compile can tell which file was edited by hand."""
    hashes = {}
    for relative_path in sorted(_GENERATED_OUTPUT_RELATIVE_PATHS + (app_filename,)):
        file_path = Path(output_dir) / relative_path
        if file_path.is_file():
            hashes[relative_path.replace(os.sep, "/")] = hash_notebook_file(str(file_path))
    return hashes


def _generated_files_sha256(output_dir, app_filename="app.py"):
    """A single SHA-256 summarizing the exact set of files a real compile
    writes into `output_dir` -- the same "one filename:sha256 pair per
    file, sorted, combined into one hash" technique GET /api/download's
    own "X-Bundle-SHA256" header and GET /api/generated?checksums=true's
    own "bundle_sha256" (both backend/routes/upload.py) already use for
    an entire compiled bundle, just applied here to compiler.py's own
    fixed, known-at-compile-time file set (see
    _GENERATED_OUTPUT_RELATIVE_PATHS above) instead of a live directory
    walk -- reused (not duplicated) by write_compile_metadata below to
    record a baseline at compile time, and by GET /api/generated
    (routes/upload.py) to recompute the same hash later and compare
    against it.

    A file this project's own compile pipeline hasn't written yet (or
    that's since been deleted by hand) is silently skipped rather than
    raising -- this must never be the reason a real compile fails, since
    write_compile_metadata's own caller has already committed to
    treating this compile as successful by the time it calls this (see
    write_compile_metadata's own docstring for the "no exception past
    this point" discipline compile_notebook_to_api already follows). A
    missing file still changes the resulting hash from a compile that
    did produce it, so a deleted artifact is still detected as a change,
    just not as a hard failure.

    `app_filename` defaults to "app.py" -- every real caller compiles to
    "<output_dir>/app.py" (see compile_notebook's own docstring); passed
    explicitly rather than hardcoded so a caller computing this against
    an unusual output_path can still get an accurate hash.
    """
    hasher = hashlib.sha256()

    relative_paths = sorted(_GENERATED_OUTPUT_RELATIVE_PATHS + (app_filename,))

    for relative_path in relative_paths:

        file_path = Path(output_dir) / relative_path

        if not file_path.is_file():
            continue

        hasher.update(
            f"{relative_path}:{hash_notebook_file(str(file_path))}\n".encode("utf-8")
        )

    return hasher.hexdigest()


def drop_bytecode_caches(output_dir):
    """Delete `__pycache__` directories directly under the output directory and its runtime/ folder: interpreter
    bytecode from the import probes is not a build output and carries file mtimes. Never raises."""
    import shutil

    for parent in (output_dir, os.path.join(output_dir, "runtime")):
        cache = os.path.join(parent, "__pycache__")
        if os.path.isdir(cache) and not os.path.islink(cache):
            shutil.rmtree(cache, ignore_errors=True)


def _compiled_at():
    """The compile time; honours SOURCE_DATE_EPOCH (the reproducible-builds convention) in deterministic mode."""
    epoch = os.environ.get("SOURCE_DATE_EPOCH", "").strip()
    if _DETERMINISTIC.get() is not None and epoch.isdigit():
        return datetime.datetime.fromtimestamp(int(epoch), datetime.timezone.utc).isoformat()
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


_LOCKED_REQUIREMENT = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9._+!-]*)((?:\s+--hash=sha256:[0-9a-f]{64})*)$")


def dependency_lock_state(output_dir, target=None):
    """What requirements.txt and the Dockerfile in `output_dir` really guarantee about installation.

    state: "no_dependencies"; "unpinned" (some line has no exact version, so it can float); "version_pinned"
    (exact direct versions only: transitive dependencies and the files pip downloads can still change);
    "hashes_not_enforced" (hashes present but the Dockerfile does not install with --require-hashes); or
    "hash_locked" (every line is name==version with sha256 hashes and the image installs with --require-hashes,
    which makes pip refuse any dependency that is not listed, so nothing can float).
    `reproducible` is true only for "hash_locked" and "no_dependencies". `target` says which interpreter and
    platform the hashes were resolved for (the compiling host today)."""
    import platform

    path = os.path.join(output_dir, "requirements.txt")
    try:
        text = open(path, encoding="utf-8").read()
    except OSError:
        text = ""
    entries = [line.strip() for line in text.replace("\\\n", " ").splitlines() if line.strip() and not line.lstrip().startswith("#")]
    try:
        dockerfile = open(os.path.join(output_dir, "Dockerfile"), encoding="utf-8").read()
    except OSError:
        dockerfile = ""
    parsed = [_LOCKED_REQUIREMENT.match(" ".join(line.split())) for line in entries]
    unpinned = [line for line, m in zip(entries, parsed) if not m]
    unhashed = [m.group(1) for m in parsed if m and not m.group(3).strip()]
    if not entries:
        state = "no_dependencies"
    elif unpinned:
        state = "unpinned"
    elif unhashed:
        state = "version_pinned"
    elif "--require-hashes" not in dockerfile:
        state = "hashes_not_enforced"
    else:
        state = "hash_locked"
    return {
        "state": state,
        "reproducible": state in {"hash_locked", "no_dependencies"},
        "direct_versions_pinned": not unpinned,
        "unpinned": [line.split()[0] for line in unpinned],
        "unhashed": unhashed,
        "target": target.as_dict() if target else {
            "python": ".".join(map(str, sys.version_info[:2])), "platform": f"{sys.platform}-{platform.machine()}",
            "resolved_for": "compiling host"},
    }


class UnlockedDeploymentError(RuntimeError):
    """The dependencies of an image about to be built or pushed are not hash-locked, and nobody opted in."""


def allow_unlocked_enabled(flag=None, environ=None):
    """Whether an image may be built from requirements that are not hash-locked: only when asked for, by the explicit
    flag (--allow-unlocked, "allow_unlocked") or NOTEBOOK_API_ALLOW_UNLOCKED_DEPLOY=1."""
    if flag is not None:
        return bool(flag)
    return (os.environ if environ is None else environ).get("NOTEBOOK_API_ALLOW_UNLOCKED_DEPLOY", "").strip().lower() in {"1", "true", "yes", "on"}


def enforce_deploy_lock(output_dir, allow_unlocked=None, target=None, lock=False, environ=None):
    """The gate in front of `docker build` and `docker push`. Returns what the image will really guarantee:
    {"status": "hash_locked" | "no_dependencies" | "unlocked_allowed", "state": <dependency_lock_state>, "allow_unlocked": bool, ...}.
    With `lock` (a deploy that compiled just now and has not locked yet) a hash lock is attempted first. Any state other
    than a complete lock (every line `name==version` with sha256 hashes and an image that installs with --require-hashes)
    raises UnlockedDeploymentError before anything is built, unless unlocked images were explicitly allowed; the allowance
    is recorded in the result, never silent."""
    state = dependency_lock_state(output_dir, target)["state"]
    problem = None
    if lock and state not in {"hash_locked", "no_dependencies"} and hash_lock_enabled(environ=environ):
        try:
            apply_hash_lock(output_dir, target)
        except VersionResolutionError as exc:
            problem = str(exc)
        state = dependency_lock_state(output_dir, target)["state"]
    if state in {"hash_locked", "no_dependencies"}:
        return {"status": state, "state": state, "allow_unlocked": False, "reproducible": True}
    reason = problem or {"unpinned": "some requirements are not pinned to an exact version",
                         "version_pinned": "requirements.txt has no sha256 hashes",
                         "hashes_not_enforced": "the Dockerfile does not install with --require-hashes"}.get(state, state)
    if allow_unlocked_enabled(allow_unlocked, environ):
        return {"status": "unlocked_allowed", "state": state, "allow_unlocked": True, "reproducible": False, "reason": reason}
    raise UnlockedDeploymentError(
        f"Refusing to build or push an image whose dependencies are not hash-locked ({state}: {reason}). Nothing was built. "
        "Fix the lock (compile with --resolve-versions and network access to the package index), or pass --allow-unlocked "
        '("allow_unlocked": true over the API) to accept a build that is not reproducible.')


def refresh_dependency_lock_metadata(output_dir, target=None):
    """Re-record the dependency lock state in .compile_metadata.json after requirements.txt was hash-locked."""
    path = os.path.join(output_dir, COMPILE_METADATA_FILENAME)
    try:
        with open(path, encoding="utf-8") as f:
            metadata = json.load(f)
    except (OSError, ValueError):
        return False
    _record_dependency_lock(metadata, output_dir, target)
    # Hash-locking rewrote requirements.txt, one of the files the baseline hash covers: record the files as they are
    # now, or every later edit check reports the lock itself as a change.
    metadata["generated_files_sha256"] = _generated_files_sha256(output_dir, "app.py")
    metadata["generated_file_hashes"] = _generated_file_hashes(output_dir, "app.py")
    _record_artifact_identity(metadata, output_dir)
    _write_provenance(metadata, output_dir)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(metadata, f, indent=2)
    return True


def _record_dependency_lock(metadata, output_dir, target=None):
    lock = dependency_lock_state(output_dir, target)
    metadata["dependency_lock"] = lock
    # The Python the compile ran on and the one requirements.txt was resolved for: preflight compares both with the
    # image's own Python (FROM python:X.Y), since wheels and syntax resolved for one minor version may not fit another.
    metadata["python_version"] = compiling_python_version()
    locked_for = (lock.get("target") or {}).get("python") if isinstance(lock, dict) else None
    metadata["lock_python_version"] = locked_for or compiling_python_version()
    resolution = metadata.get("requirements_resolution")
    if isinstance(resolution, dict):
        # "reproducible" used to mean "every direct library got a version"; it now follows the lock itself.
        resolution.setdefault("direct_versions_pinned", resolution.get("reproducible"))
        resolution["reproducible"] = lock["reproducible"]


def write_compile_metadata(
    notebook_path, output_dir, content_path=None, version_id=None,
    app_filename="app.py",
):
    """Record which notebook produced the app in `output_dir`, its
    content hash at that moment, when, and -- if this compile came from
    one of that notebook's own previously snapshotted versions rather
    than its current content -- which one.

    "generated_files_sha256" (added alongside this same docstring's
    original three fields, not a separate change) is
    _generated_files_sha256(output_dir, app_filename) above -- a
    baseline hash over the exact compile-produced files themselves
    (app.py, requirements.txt, Dockerfile, .dockerignore,
    docker-compose.yml, .env.example, README.md, the runtime module), taken at the
    very end of a successful compile, once every one of those has
    actually been written. Every hash/staleness check this dashboard
    already had
    compared the *source notebook's* own content against what's
    currently compiled (see "source_notebook_sha256" below) -- but
    nothing recorded whether the compiled *output itself* still matches
    what that compile actually produced. A generated/app.py hand-edited
    directly on the server after compiling (to patch something in a
    hurry, say) previously left every metadata-driven consumer -- GET
    /api/notebooks, GET /api/generated, POST /api/deploy's own staleness
    check -- confidently reporting the compile as fully up to date with
    its source notebook, with no way to tell the *served* code had
    silently diverged from what that notebook actually compiles to.
    `app_filename` is threaded through from compile_notebook_to_api's
    own `output_path` (its basename) rather than assumed, so this stays
    accurate even for a caller compiling to something other than the
    "<output_dir>/app.py" every documented caller already uses.

    "compiled_version_id" (None for an ordinary compile of a notebook's
    own current content, the overwhelmingly common case) is the same
    "version_id" POST /api/compile's own response and compile-history
    entries already report for a version-pinned compile (see POST
    /api/compile's own docstring, backend/routes/upload.py) -- but until
    now that was only ever visible in that one request/response or a
    compile-history entry, never persisted alongside the compile it
    actually describes. An operator investigating "what is actually
    running right now" -- after the fact, possibly a long time later, or
    from a different process entirely (GET /api/notebooks, GET
    /api/generated, ...) -- had no way to tell a version-pinned compile
    apart from an ordinary one short of cross-referencing compile
    history by "source_notebook_sha256" and hoping nothing else ever
    produced the same hash.

    `content_path` (optional) is the file whose *bytes* actually got
    compiled and should be hashed -- `notebook_path` is always what gets
    recorded as "source_notebook" and stays the real, currently-uploaded
    notebook's own path. They differ only when compiling one of a
    notebook's own previously snapshotted versions (see POST /api/compile's
    own "version_id", backend/routes/upload.py): "source_notebook" still
    names the real notebook (so every "currently_compiled"/staleness check
    already keyed on that path -- _currently_compiled_notebook_metadata
    and friends -- keeps recognizing it), while the hash reflects the
    version's own content, not the notebook's current one. That mismatch
    is exactly the correct, honest outcome: the notebook's current content
    genuinely differs from what's actually served, so
    "notebook_changed_since_compile" correctly reports true. Defaults to
    `notebook_path` -- every existing caller compiling a notebook's own
    current content keeps hashing exactly what it already did.

    Without this, nothing -- on disk or via the API -- recorded which
    notebook a given `generated/` output actually came from. GET
    /api/notebooks could list every uploaded notebook, but had no way to
    say "this is the one currently reflected in generated/", so a
    dashboard frontend had to track that itself client-side: fragile
    (lost on refresh) and wrong the moment a second compile happens
    (from this browser tab or another) without it finding out.

    The content hash closes a related gap: even once "this is the
    currently-compiled notebook" was known, there was still no way to
    tell whether that notebook had since been edited and re-uploaded
    (e.g. via /api/upload?overwrite=true) *after* the compile that
    produced the current generated/ output -- silently leaving the
    served app stale relative to the notebook a caller might think it
    still matches.

    notebook_path is stored as an absolute path so it can be compared
    directly against a resolved upload path later (see
    list_notebooks/_currently_compiled_notebook_metadata in
    routes/upload.py) regardless of whether it was originally relative.
    """
    metadata_path = os.path.join(output_dir, COMPILE_METADATA_FILENAME)

    resolution = _RESOLUTION.get()

    metadata = {
        "source_notebook": os.path.abspath(notebook_path),
        "source_notebook_sha256": hash_notebook_file(content_path or notebook_path),
        "compiled_at": _compiled_at(),
        "compiled_version_id": version_id,
        "generated_files_sha256": _generated_files_sha256(output_dir, app_filename),
        "generated_file_hashes": _generated_file_hashes(output_dir, app_filename),
        "metadata_schema_version": METADATA_SCHEMA_VERSION,
        "generator_version": generator_version(),
    }

    # Volatile facts (compiled_at, the source path) stay in this metadata file, which is never part of
    # generated_files_sha256 or of the artifact identity below.
    metadata["deterministic"] = _DETERMINISTIC.get() is not None
    deterministic_state = _DETERMINISTIC.get()
    if deterministic_state is not None:
        metadata["package_name"] = deterministic_state["package_name"]

    from backend.generator import security_profile

    metadata["security_profile"] = security_profile.profile()
    from backend.runtime.confined_notebook import describe_top_level

    try:
        metadata["notebook_top_level"] = describe_top_level(
            (Path(output_dir) / "runtime" / "notebook_module.py").read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        pass

    if resolution is not None and resolution.get("result"):
        metadata["requirements_resolution"] = {
            **resolution["result"], "python": ".".join(map(str, sys.version_info[:2])),
        }

    _record_dependency_lock(metadata, output_dir)
    _record_artifact_identity(metadata, output_dir)
    _write_provenance(metadata, output_dir)

    with open(metadata_path, "w", encoding="utf-8") as f:
        json.dump(metadata, f, indent=2)


def update_compile_metadata_source_notebook(output_dir, new_source_notebook_path):
    """Update the "source_notebook" field recorded in `output_dir`'s
    .compile_metadata.json to `new_source_notebook_path`, leaving its
    "source_notebook_sha256" and "compiled_at" fields untouched.

    Used by PATCH /api/notebooks/{filename} (backend/routes/upload.py)
    when the notebook being renamed is the one that produced the app
    currently in output_dir. Renaming a file on disk doesn't change its
    bytes, so the recorded sha256 is still accurate -- but
    write_compile_metadata's "source_notebook" field is an absolute path
    baked in at compile time, and every "currently_compiled"/staleness
    check this dashboard makes
    (_currently_compiled_notebook_metadata/_currently_compiled_notebook_is_stale
    in routes/upload.py) resolves that exact path. Left untouched by a
    rename, it would keep pointing at a path that no longer exists,
    silently and permanently orphaning the currently-compiled app from
    its own source notebook -- indistinguishable, from the API's
    perspective, from that notebook having been deleted outright.

    A no-op (returns False) if output_dir has no .compile_metadata.json
    yet, or if it's missing/unreadable/corrupt -- nothing to update in
    that case, mirroring _currently_compiled_notebook_metadata's own
    best-effort handling of the same file. Callers are expected to hold
    COMPILE_LOCK, the same way every other read/write of this file
    already does.
    """
    metadata_path = os.path.join(output_dir, COMPILE_METADATA_FILENAME)

    if not os.path.isfile(metadata_path):
        return False

    try:

        with open(metadata_path, "r", encoding="utf-8") as f:
            metadata = json.load(f)

    except (OSError, ValueError):
        return False

    metadata["source_notebook"] = os.path.abspath(new_source_notebook_path)

    with open(metadata_path, "w", encoding="utf-8") as f:
        json.dump(metadata, f, indent=2)

    return True


def refresh_generated_files_sha256(output_dir, app_filename="app.py"):
    """Re-record "generated_files_sha256" in `output_dir`'s
    .compile_metadata.json after a legitimate, tool-made rewrite of a
    generated file -- `deploy` / POST /api/deploy regenerate kubernetes.yaml
    to name the image they just built. Without this the next compile (and
    GET /api/generated) read that rewrite as a hand edit and warned that
    files "were modified since the last compile". A no-op (returns False)
    when the metadata is missing or unreadable.
    """
    metadata_path = os.path.join(output_dir, COMPILE_METADATA_FILENAME)

    try:
        with open(metadata_path, "r", encoding="utf-8") as f:
            metadata = json.load(f)
    except (OSError, ValueError):
        return False

    metadata["generated_files_sha256"] = _generated_files_sha256(output_dir, app_filename)
    metadata["generated_file_hashes"] = _generated_file_hashes(output_dir, app_filename)

    with open(metadata_path, "w", encoding="utf-8") as f:
        json.dump(metadata, f, indent=2)

    return True


def clear_stale_export_artifacts(output_dir):
    """Remove a previous compile's exported openapi.json/openapi.yaml and
    sdk/ directory from `output_dir`, if present.

    POST /api/export-openapi and POST /api/export-sdk (and the CLI's
    export-openapi/export-sdk commands, by default -- see 354bb6c) always
    write into output_dir alongside the compiled app itself. Recompiling
    a notebook overwrites app.py, the runtime module, requirements.txt,
    and the Dockerfile -- but previously left any openapi.json/
    openapi.yaml/sdk/ already sitting in output_dir completely untouched,
    silently describing the *previous* compile's endpoints instead.
    Confirmed: compiling a notebook exposing `add`, exporting its schema,
    then recompiling to expose `multiply` instead (without re-exporting)
    left openapi.json still listing "/add" and omitting "/multiply"
    entirely -- exactly the mismatch GET /api/download's zip and GET
    /api/generated/openapi.json would then hand a caller alongside the
    freshly compiled app.py that no longer matches either of them.

    Only ever called from the successful-compile path in
    compile_notebook_to_api below (after generate_fastapi_code has
    already succeeded), never on a failed compile -- a notebook that
    fails to compile must leave a previous good compile's exports
    untouched too, for the same reason it already leaves app.py,
    requirements.txt, and everything else untouched (see the
    generate_fastapi_code comment below).
    """
    output_path = Path(output_dir)

    for stale_export_file in ("openapi.json", "openapi.yaml"):
        (output_path / stale_export_file).unlink(missing_ok=True)

    stale_sdk_dir = output_path / "sdk"

    if stale_sdk_dir.is_dir():
        shutil.rmtree(stale_sdk_dir)


def _filter_functions_by_name(functions, only, exclude):
    """Restrict `functions` (already deduplicated by name) to the ones a
    caller actually wants compiled into endpoints, via at most one of
    `only` or `exclude` (each an iterable of function names, or falsy for
    "no filtering" -- the default).

    Every module-level function a notebook defines (barring a *args/
    **kwargs one -- see extract_functions_from_code) becomes a public API
    endpoint, with no previous way to opt any of them out: a notebook's
    own internal helper functions (data loading, validation, formatting,
    ...) were compiled into endpoints exactly like the functions actually
    meant to be part of the API's public surface. Renaming a helper
    doesn't help either -- extract_functions_from_code applies no
    leading-underscore (or any other) naming convention, so it's
    extracted and exposed identically to every other top-level function.

    `only` keeps just the named functions; `exclude` keeps every function
    except the named ones. Either way, this only changes what
    generate_fastapi_code (below) turns into endpoints -- write_runtime_module
    still writes *every* cell's code, filtered or not, so an excluded
    helper function stays fully callable from whichever exposed function
    actually calls it; it just doesn't get its own endpoint.

    Raises ValueError naming the unrecognized function(s) if `only`/
    `exclude` names one this notebook doesn't actually define -- the same
    "fail loudly on a name that doesn't do what the caller thinks"
    precedent ReservedFunctionNameError already sets for a different kind
    of name problem (generator/api_generator.py), rather than silently
    compiling as if a typo'd name had simply never been requested at all.
    """
    if only and exclude:
        raise ValueError(
            "only and exclude can't both be given -- choose one."
        )

    if not only and not exclude:
        return functions

    known_names = {func["name"] for func in functions}
    requested_names = set(only) if only else set(exclude)

    unknown_names = sorted(requested_names - known_names)

    if unknown_names:
        raise ValueError(
            f"{'only' if only else 'exclude'} names function(s) not defined "
            f"in this notebook: {', '.join(unknown_names)}. Available: "
            f"{', '.join(sorted(known_names)) or '(none)'}"
        )

    if only:
        return [func for func in functions if func["name"] in requested_names]

    return [func for func in functions if func["name"] not in requested_names]


# Left behind when a recompile of a finished project fails (the compile drops
# .compile_metadata.json then): says the directory is still this tool's output.
INCOMPLETE_COMPILE_MARKER = ".compile_incomplete"

# Files a compile writes at the top of its output directory.
_COMPILE_OUTPUT_NAMES = (
    "app.py", "Dockerfile", ".dockerignore", "docker-compose.yml",
    "kubernetes.yaml", "README.md", "requirements.txt", ".env.example", "runtime",
)


_DEPLOY_STAGING_PREFIX = ".deploy-staging-"


def _publish_staged_artifacts(stage_dir, output_dir):
    """Validate the deployment artifacts generated into `stage_dir`, then move
    them into `output_dir`. Nothing is published unless every artifact was
    generated and (when PyYAML is available) is structurally valid, so a
    failure partway never leaves a mix of old and new Dockerfile / Compose /
    Kubernetes files. Each move is an atomic os.replace on one filesystem."""
    from backend.generator.manifest_validator import (
        validate_compose_manifest, validate_kubernetes_manifest,
        verify_deployment_artifacts,
    )

    verify_deployment_artifacts(stage_dir, output_dir)
    try:
        import yaml  # noqa: F401
        have_yaml = True
    except ImportError:
        have_yaml = False
    if have_yaml:
        for name, check in (("docker-compose.yml", validate_compose_manifest),
                            ("kubernetes.yaml", validate_kubernetes_manifest)):
            with open(os.path.join(stage_dir, name), encoding="utf-8") as f:
                check(f.read())
    names = sorted(os.listdir(stage_dir))
    previous: dict[str, bytes | None] = {}
    for name in names:
        target = os.path.join(output_dir, name)
        previous[name] = open(target, "rb").read() if os.path.isfile(target) else None
    done = []
    try:
        for name in names:
            os.replace(os.path.join(stage_dir, name), os.path.join(output_dir, name))
            done.append(name)
    except BaseException:
        # A move failed partway: put back what was replaced so the set stays
        # consistent (all old files, never a mix of old and new).
        for name in done:
            target = os.path.join(output_dir, name)
            try:
                old_bytes = previous[name]
                if old_bytes is None:
                    os.unlink(target)
                else:
                    with open(target, "wb") as f:
                        f.write(old_bytes)
            except OSError:
                pass
        raise


def _refuse_to_overwrite_foreign_files(output_dir):
    """Raise ValueError when `output_dir` holds files a compile would
    overwrite but no earlier compile produced them (no .compile_metadata.json).
    `--output .` in a project folder used to replace the user's own README.md,
    Dockerfile, app.py or requirements.txt without a word. A directory a
    previous compile wrote is recompiled in place, as before."""
    if os.path.exists(os.path.join(output_dir, COMPILE_METADATA_FILENAME)):
        return
    if os.path.exists(os.path.join(output_dir, INCOMPLETE_COMPILE_MARKER)):
        return
    existing = [
        name for name in _COMPILE_OUTPUT_NAMES
        if os.path.exists(os.path.join(output_dir, name))
    ]
    if existing:
        raise ValueError(
            f"Output directory {output_dir!r} already contains "
            f"{', '.join(existing)}, which compile would overwrite, and it is not "
            f"the output of an earlier compile (no {COMPILE_METADATA_FILENAME}). "
            "Choose a new or empty --output directory, or remove those files."
        )


def _detach_symlinked_outputs(output_dir, app_filename="app.py"):
    """Remove (only the link itself, never its target) any symlink at a path
    this compile writes. Writing through one overwrote whatever it pointed at
    -- e.g. an `app.py -> ../my_notes.txt` link replaced the user's file, and
    a symlinked `runtime/` wrote into the directory it linked to."""
    names = {app_filename, COMPILE_METADATA_FILENAME, *_COMPILE_OUTPUT_NAMES}
    names.add(os.path.join("runtime", "notebook_module.py"))
    for name in sorted(names):
        path = os.path.join(output_dir, name)
        if os.path.islink(path):
            os.unlink(path)
            print(
                f"Warning: {path!r} was a symbolic link; replaced it with a regular "
                "file or directory instead of writing through to its target.",
                file=sys.stderr,
            )


def _refuse_project_from_a_newer_generator(output_dir):
    """Raise ValueError when `output_dir` was written by a generator whose metadata format is newer than this one:
    recompiling would silently drop what the newer generator recorded. Older or unversioned projects pass."""
    try:
        with open(os.path.join(output_dir, COMPILE_METADATA_FILENAME), encoding="utf-8") as f:
            metadata = json.load(f)
        recorded, written_by = metadata.get("metadata_schema_version"), metadata.get("generator_version")
    except (OSError, ValueError, AttributeError):
        return
    if isinstance(recorded, int) and recorded > METADATA_SCHEMA_VERSION:
        raise ValueError(
            f"Output directory {output_dir!r} was generated by notebook-to-api {written_by or 'a newer version'} "
            f"(project metadata format {recorded}); this is version {generator_version()}, which reads format "
            f"{METADATA_SCHEMA_VERSION}. Upgrade notebook-to-api, or compile into a new --output directory."
        )
    from backend.project_compile import _version_key

    if written_by and _version_key(written_by) > _version_key(generator_version()):
        raise ValueError(
            f"Output directory {output_dir!r} was generated by notebook-to-api {written_by}, newer than the installed "
            f"{generator_version()}; recompiling would downgrade it and could drop features its deployment relies on. "
            "Nothing was changed. Upgrade notebook-to-api, or compile into a new --output directory."
        )


def _warn_if_generated_files_were_edited(output_dir, app_filename="app.py"):
    """When the files an earlier compile wrote into `output_dir` no longer match the checksum it recorded, this
    compile is about to overwrite hand edits: copy each edited file (all of them when the earlier compile recorded
    no per-file hashes) to `.compile-backups/<UTC time>/` first, and say so on stderr. Never raises: it must not
    fail a compile."""
    try:
        with open(os.path.join(output_dir, COMPILE_METADATA_FILENAME), encoding="utf-8") as f:
            metadata = json.load(f)
        recorded = metadata.get("generated_files_sha256")
        if not recorded or recorded == _generated_files_sha256(output_dir, app_filename):
            return
        per_file = metadata.get("generated_file_hashes")
        current = _generated_file_hashes(output_dir, app_filename)
        edited = [name for name, digest in current.items() if not isinstance(per_file, dict) or per_file.get(name) != digest]
        saved = []
        if edited:
            import datetime
            import shutil

            stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            for name in edited:
                target = Path(output_dir) / ".compile-backups" / stamp / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(Path(output_dir) / name, target)
                saved.append(name)
        where = f" Copies of {', '.join(saved)} are in {os.path.join(output_dir, '.compile-backups')}." if saved else ""
        print(
            f"Warning: files in {output_dir!r} were modified since the last "
            "compile and are being overwritten; keep hand edits outside "
            f"the generated files (or in your own copy).{where}",
            file=sys.stderr,
        )
    except Exception:
        pass


@contextlib.contextmanager
def deduplicated_warnings():
    """Report each distinct warning once per compile.

    One notebook's source is parsed many times (parser, generator and
    validation passes), and each pass re-raises the same SyntaxWarning for the
    same line -- under a different filename ("<cell>", "<unknown>"), which
    defeats Python's own once-per-location registry. The warning filters are
    left alone, so -W error and an application's own filters still apply; only
    the display of an exact repeat (category, message, line) is skipped."""
    seen = set()
    from_cells = set()  # (category, message) already shown for a notebook cell
    previous = warnings.showwarning

    def show(message, category, filename, lineno, file=None, line=None):
        key = (category, str(message), lineno)
        if key in seen:
            return
        # The runtime module is the cells' code behind a few lines of generated set-up, so the pass over it reports the
        # same warning at a shifted line number: that is the cell's warning again, not another one.
        if filename != "<cell>" and (category, str(message)) in from_cells:
            return
        seen.add(key)
        if filename == "<cell>":
            from_cells.add((category, str(message)))
        previous(message, category, filename, lineno, file, line)

    warnings.showwarning = show
    try:
        yield
    finally:
        if warnings.showwarning is show:
            warnings.showwarning = previous


def compile_notebook_to_api(
    notebook_path,
    output_path,
    only=None,
    exclude=None,
    source_notebook_path=None,
    version_id=None,
):
    """Compile the notebook; if that fails partway, remove the output files
    this very call created, so the directory is not left holding what looks
    like a finished project (but has no .compile_metadata.json, which also
    made the retry fail the foreign-files check). Anything that existed
    before the call -- the user's own files, an earlier compile's output --
    is never removed."""
    output_dir = os.path.dirname(output_path)
    tracked = {os.path.basename(output_path), COMPILE_METADATA_FILENAME, ".gitignore", *_COMPILE_OUTPUT_NAMES}
    from backend.compile_transaction import compile_transaction

    with compile_cancellation.working(), COMPILE_LOCK, compile_transaction(output_dir):
        preexisting = {
            name for name in tracked
            if os.path.lexists(os.path.join(output_dir, name))
        }
        output_dir_existed = os.path.isdir(output_dir)
        try:
            with deduplicated_warnings():
                result = _compile_notebook_to_api(
                    notebook_path, output_path, only, exclude,
                    source_notebook_path, version_id,
                )
            marker = os.path.join(output_dir, INCOMPLETE_COMPILE_MARKER)
            if os.path.isfile(marker):
                os.unlink(marker)
            return result
        except BaseException:
            if os.path.isdir(output_dir):
                for name in sorted(tracked - preexisting):
                    path = os.path.join(output_dir, name)
                    try:
                        if os.path.islink(path) or os.path.isfile(path):
                            os.unlink(path)
                        elif os.path.isdir(path):
                            shutil.rmtree(path)
                    except OSError:
                        pass
                if not output_dir_existed:
                    try:
                        os.rmdir(output_dir)
                    except OSError:
                        pass
                elif (
                    COMPILE_METADATA_FILENAME in preexisting
                    and not os.path.exists(os.path.join(output_dir, COMPILE_METADATA_FILENAME))
                ):
                    try:
                        with open(os.path.join(output_dir, INCOMPLETE_COMPILE_MARKER), "w", encoding="utf-8") as f:
                            f.write("The last compile into this directory failed partway.\n")
                    except OSError:
                        pass
            raise


def _compile_notebook_to_api(
    notebook_path,
    output_path,
    only=None,
    exclude=None,
    source_notebook_path=None,
    version_id=None,
):

    # compile_notebook_to_api writes several files to output_dir
    # (runtime module, requirements.txt, app.py, Dockerfile,
    # .dockerignore, .compile_metadata.json) one after another with no
    # atomicity across the set. Every dashboard route that can trigger
    # this -- POST /api/compile chief among them -- is declared a plain
    # `def`, not `async def` (see routes/upload.py), specifically so a
    # slow compile runs in FastAPI's worker threadpool instead of
    # blocking the single event loop -- but that means two overlapping
    # POST /api/compile calls (two browser tabs, a retry racing the
    # original request, ...) can now genuinely execute this function in
    # two different threads at once, both writing into the *same*
    # GENERATED_DIR. Without serializing them, their writes interleave:
    # output_dir can end up with, say, one notebook's runtime module
    # alongside a different notebook's app.py, expecting functions the
    # runtime module doesn't define -- a corrupted, mismatched compile
    # output neither request actually produced on its own, with nothing
    # to indicate it happened.
    with COMPILE_LOCK:

        print(f"Starting compilation for: {notebook_path}")

        output_dir = os.path.dirname(output_path)

        # `--output some_file` used to surface as a bare "[Errno 17] File
        # exists" from makedirs, with nothing saying which argument was wrong.
        if os.path.exists(output_dir) and not os.path.isdir(output_dir):
            raise ValueError(
                f"Output path '{output_dir}' exists but is a file, not a "
                "directory. Choose a directory for --output."
            )

        # Validate the output name and read the notebook before creating the
        # directory: a mistyped notebook path (or a non-notebook file) used
        # to leave an empty --output directory behind after the error.
        package_name = package_name_for_output_dir(output_dir)
        notebook = load_notebook(notebook_path)

        os.makedirs(output_dir, exist_ok=True)

        compile_cancellation.check()
        _refuse_to_overwrite_foreign_files(output_dir)
        _refuse_project_from_a_newer_generator(output_dir)
        _warn_if_generated_files_were_edited(output_dir, os.path.basename(output_path))
        _detach_symlinked_outputs(output_dir, os.path.basename(output_path))

        code_cells = [
            cell for cell in extract_code_cells(notebook)
            if is_parseable_python(cell)
        ]

        # The installed-package check in package_name_for_output_dir can't
        # see a package the notebook imports but this machine lacks (it goes
        # into requirements.txt): in the container the real package is
        # installed, and `<name>.runtime.notebook_module` then resolves into
        # it, so the app fails to start.
        # Notebooks this one `%run`s or imports: their dependencies are the app's too, their functions are not endpoints.
        siblings = sibling_notebooks(source_notebook_path or notebook_path, code_cells)
        dependency_cells = [*code_cells, *siblings.cells]
        for dependency in siblings.paths():
            print(f"Including {dependency.name}, which this notebook depends on.")

        imported_top_levels = _imported_top_level_modules(dependency_cells)
        if package_name in imported_top_levels:
            raise ValueError(
                f"Output directory {output_dir!r} (basename {package_name!r}) "
                f"collides with {package_name!r}, which this notebook imports "
                "-- once its requirements are installed, the generated app's "
                f"`import {package_name}.runtime.notebook_module` statement "
                "would resolve to that package instead of the locally "
                "compiled one. Choose a different --output directory."
            )

        # Computed here -- and let it raise (a ValueError, for two
        # conflicting "# notebook-to-api: requires" directives naming the
        # same package -- see its own docstring) -- before writing
        # anything to output_dir at all, the same "validate the notebook's
        # own content before any write" reasoning generate_fastapi_code's
        # own ReservedFunctionNameError check below already established.
        # Reused at the write_requirements call further down instead of
        # calling this a second time there, so a conflict is caught this
        # early rather than only surfacing after write_runtime_module has
        # already overwritten a previous successful compile's own runtime
        # module with this failing notebook's code -- the identical
        # inconsistent-output_dir failure mode that comment already
        # documents fixing for generate_fastapi_code's own checks.
        explicit_requirements = _extract_explicit_requirements(dependency_cells)

        # Computed here, alongside explicit_requirements above, for the
        # identical reason: available before generate_dockerfile is ever
        # called further down, regardless of which branch of this
        # function's own control flow reaches it.
        apt_packages = _extract_explicit_apt_packages(dependency_cells)

        excluded_imports = _extract_excluded_imports(dependency_cells)
        pip_report = pip_install_option_report(dependency_cells)
        local_plan = plan_local_packages(pip_report["local_paths"], source_notebook_path or notebook_path)

        # resolve_requirements' own return value is discarded here -- this
        # call exists purely so its own "exclude"/"requires" conflict
        # check (see its docstring) raises before write_runtime_module
        # below writes anything at all, the identical "validate before
        # any write" reasoning explicit_requirements' own extraction just
        # above already follows for a conflict between two "requires"
        # directives. write_requirements further down recomputes the same
        # result to actually write it -- imports can change between here
        # and there in no way that matters (code_cells is already fixed),
        # so recomputing costs nothing but a second, cheap pass over
        # already-parsed cells.
        local_modules = find_local_modules(
            source_notebook_path or notebook_path,
            {
                imp for cell in code_cells for imp in extract_imports_from_code(cell)
                if imp not in STANDARD_LIBS
            },
            code_cells,
        ) | siblings.local_files | siblings.modules
        compile_cancellation.check()
        resolve_requirements(
            extract_third_party_imports(code_cells, source_notebook_path or notebook_path),
            explicit_requirements=explicit_requirements,
            excluded_imports=excluded_imports,
        )

        # Computed here for the same reason: available before
        # generate_fastapi_code/generate_readme are called further down,
        # regardless of which branch of this function's own control flow
        # reaches either.
        background_overrides = _extract_background_overrides(code_cells)

        # Computed here for the identical reason background_overrides
        # just above is: available before generate_fastapi_code is
        # called further down, regardless of which branch of this
        # function's own control flow reaches it.
        deprecated_overrides = _extract_deprecated_functions(code_cells)

        functions = []

        for cell in code_cells:

            funcs = extract_functions_from_code(cell)

            functions.extend(funcs)

        functions = deduplicate_functions_by_name(functions)
        functions = deduplicate_functions_by_name(functions + bound_callable_functions(code_cells, functions))

        # A function the notebook later overwrote with a plain value is not
        # callable any more; exposing it only gave a route that always 500s.
        _rebound = names_rebound_to_literals(code_cells)
        functions = [f for f in functions if f["name"] not in _rebound]

        # Dropped before _filter_functions_by_name's own only/exclude
        # handling, so a function the notebook itself marks
        # "# notebook-to-api: private" never becomes an endpoint
        # regardless of --only/--exclude -- see _drop_private_functions'
        # own docstring for why this needs code_cells (not just the
        # already-extracted `functions` list) and can't simply live
        # inside _filter_functions_by_name itself.
        functions, exclude = _drop_private_functions(
            functions, code_cells, only, exclude
        )

        # Applied before generate_fastapi_code, and before the reserved-
        # name-collision check it performs, so an --only/--exclude typo is
        # reported as its own clear error rather than silently changing
        # which (if any) reserved-name collision generate_fastapi_code
        # happens to hit first.
        names_before_selection = {func["name"] for func in functions}
        functions = _filter_functions_by_name(functions, only, exclude)

        # Deprecated functions left out of this compile whose own sunset
        # date has arrived (e.g. `compile --drop-past-sunset`) -- kept as
        # 410 Gone tombstones rather than vanishing into a bare 404; see
        # generate_fastapi_code's own "retired_endpoints".
        kept_names = {func["name"] for func in functions}
        today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        retired_endpoints = {}
        for name in sorted(names_before_selection - kept_names):
            if name not in deprecated_overrides:
                continue
            sunset = _deprecation_sunset_date(deprecated_overrides[name])
            if sunset and sunset <= today:
                retired_endpoints[name] = deprecated_overrides[name]

        # Generate the API code -- and let it raise (e.g.
        # ReservedFunctionNameError, generator/api_generator.py, for a
        # function name that collides with an identifier the generated app
        # itself defines) -- before writing anything to output_dir at all.
        # This used to run after write_runtime_module/write_requirements
        # below, so a notebook that failed this check still overwrote the
        # runtime module and requirements.txt from a previous successful
        # compile with content generated from the *failing* notebook, while
        # app.py, the Dockerfile, and .compile_metadata.json were left
        # untouched from that previous compile -- leaving output_dir in an
        # inconsistent state that matched neither the old nor the new
        # notebook (confirmed: recompiling a working app with a notebook that
        # has one reserved-name collision left its runtime module rewritten
        # to the broken notebook's code while app.py and
        # .compile_metadata.json still described the last working one).
        # Baked into the generated app itself as SOURCE_NOTEBOOK_SHA256,
        # returned by its own GET /info -- see generate_fastapi_code's own
        # docstring for why. Hashed from notebook_path (the exact content
        # actually being compiled here -- a version snapshot's own path
        # when this compile is pinned to one, not necessarily the
        # notebook's current content) so a running deployed container can
        # always be traced back to precisely what produced it, the same
        # content identity every other sha256 already tracked in this
        # project (deploy/compile history, GET /api/notebooks?sha256=,
        # GET /api/notebooks/duplicates) already uses.
        api_code = generate_fastapi_code(
            functions, package_name,
            source_notebook_sha256=hash_notebook_file(notebook_path),
            notebook_to_api_version=NOTEBOOK_TO_API_VERSION,
            background_overrides=background_overrides,
            deprecated_overrides=deprecated_overrides,
            retired_endpoints=retired_endpoints,
            timeout_overrides=_extract_timeout_overrides(code_cells),
            rate_limit_overrides=_extract_rate_limit_overrides(code_cells),
            cache_overrides=_extract_cache_overrides(code_cells),
            tag_overrides=_extract_tag_overrides(code_cells),
            declared_env_names=[v["name"] for v in _find_notebook_env_vars(dependency_cells, notebook_path)],
        )

        # generate_fastapi_code succeeding means this compile is now
        # guaranteed to go through -- from here on the only failures left
        # are I/O errors, not this notebook's own content -- so it's now
        # safe to clear out any openapi.json/openapi.yaml/sdk/ left over
        # from a previous compile's export (see its own docstring for why
        # this can't just be left alone).
        compile_cancellation.check()
        clear_stale_export_artifacts(output_dir)

        data_files = find_data_files(source_notebook_path or notebook_path, dependency_cells)
        if local_modules or data_files or siblings.run:
            write_runtime_module(
                code_cells, output_dir, local_modules, data_files=data_files, run_notebooks=siblings.run
            )
        else:
            write_runtime_module(code_cells, output_dir)
        from backend.notebook_location import write_line_map

        write_line_map(source_notebook_path or notebook_path, output_dir)

        compile_cancellation.check()
        write_requirements(
            extract_third_party_imports(code_cells, source_notebook_path or notebook_path),
            output_dir,
            explicit_requirements=explicit_requirements + local_dependency_requirements(
                local_plan["dependencies"], explicit_requirements),
            excluded_imports=excluded_imports,
            option_lines=pip_option_lines(pip_report),
        )
        for _severity, _subject, _message in pip_report["findings"]:
            print(f"\n\u26a0 pip install: {_message}\n")
        local_package_names = ship_local_packages(local_plan, output_dir)
        for _severity, _message in local_plan["problems"]:
            print(f"\n\u26a0 pip install: {_message}\n")

        compile_cancellation.check()
        write_generated_api(
            api_code,
            output_path
        )

        # From here on, app.py (and its runtime module) already reflect
        # *this* compile's notebook -- if anything below raises
        # (generate_dockerfile/generate_dockerignore, or write_compile_metadata
        # itself), app.py has already moved on to the new notebook while
        # .compile_metadata.json, left untouched, would still describe
        # whichever notebook the *previous* successful compile actually
        # wrote it for. Confirmed reproduced: recompiling a working "add"
        # app with a notebook exposing "multiply" while generate_dockerfile
        # was made to raise (standing in for a real disk/permission
        # failure) left app.py and its runtime module already serving
        # multiply, while .compile_metadata.json's "source_notebook" still
        # pointed at the notebook that produced the *previous* compile --
        # silently wrong, not merely stale: every metadata-driven consumer
        # (GET /api/notebooks' "currently_compiled"/"compiled_at"/
        # "notebook_changed_since_compile", GET /api/generated's
        # "source_notebook_filename"/"source_notebook_exists") would
        # confidently report the wrong notebook as the one actually being
        # served, with nothing to indicate the mismatch. Removing
        # .compile_metadata.json here instead turns that into a correctly-
        # reported "unknown" state -- _currently_compiled_notebook_metadata
        # (routes/upload.py) already treats a missing metadata file exactly
        # this way (returns (None, None, None)), the same graceful
        # degradation it already applies when nothing has ever been
        # compiled at all. This also cleans up a metadata file
        # write_compile_metadata itself might have left partially written
        # (a mid-json.dump I/O failure), not just one from the two steps
        # before it.
        # A compile killed mid-run (SIGKILL, power loss) skips the cleanup
        # below and leaves its staging directory behind, where it would be
        # zipped by /api/download and COPY'd into the image. We hold
        # COMPILE_LOCK, so any such directory is dead.
        for leftover in os.listdir(output_dir):
            if leftover.startswith(_DEPLOY_STAGING_PREFIX):
                shutil.rmtree(os.path.join(output_dir, leftover), ignore_errors=True)
        stage_dir = tempfile.mkdtemp(prefix=_DEPLOY_STAGING_PREFIX, dir=output_dir)

        try:

            dockerfile_path = os.path.join(
                stage_dir,
                "Dockerfile"
            )

            generate_dockerfile(
                dockerfile_path, package_name, compiling_python_version(),
                apt_packages=apt_packages,
                hub_models=hub_model_ids(dependency_cells),
                language_data=language_data_packages(dependency_cells),
                torch_weights=torch_weight_prefetches(dependency_cells),
                announce=False,
                local_packages=local_package_names,
            )

            dockerignore_path = os.path.join(
                stage_dir,
                ".dockerignore"
            )

            generate_dockerignore(dockerignore_path, announce=False)
            # Staged only when the output has none: publishing the staged
            # copy would otherwise replace the user's own ignore rules.
            if not os.path.exists(os.path.join(output_dir, ".gitignore")):
                generate_gitignore(os.path.join(stage_dir, ".gitignore"))

            docker_compose_path = os.path.join(
                stage_dir,
                "docker-compose.yml"
            )

            notebook_env_vars = _find_notebook_env_vars(dependency_cells, notebook_path)

            generate_docker_compose(
                docker_compose_path, package_name, GENERATED_APP_ENV_VARS,
                notebook_env_vars=notebook_env_vars,
                announce=False,
            )

            env_example_path = os.path.join(
                stage_dir,
                ".env.example"
            )

            generate_env_example(
                env_example_path, GENERATED_APP_ENV_VARS,
                notebook_env_vars=notebook_env_vars,
                announce=False,
            )

            kubernetes_manifest_path = os.path.join(
                stage_dir,
                "kubernetes.yaml"
            )

            generate_kubernetes_manifest(
                kubernetes_manifest_path, package_name, GENERATED_APP_ENV_VARS,
                notebook_env_vars=notebook_env_vars,
                announce=False,
            )

            readme_path = os.path.join(
                stage_dir,
                "README.md"
            )

            generate_readme(
                readme_path, package_name, functions, GENERATED_APP_ENV_VARS,
                background_overrides=background_overrides,
                deprecated_overrides=deprecated_overrides,
                timeout_overrides=_extract_timeout_overrides(code_cells),
                rate_limit_overrides=_extract_rate_limit_overrides(code_cells),
                cache_overrides=_extract_cache_overrides(code_cells),
                tag_overrides=_extract_tag_overrides(code_cells),
                notebook_env_vars=notebook_env_vars,
                announce=False,
            )

            # The contract, written from the analysed signatures so SDK export never has to import the notebook.
            from backend.exporters.static_openapi import build_static_openapi, collect_models, import_aliases
            from backend.generator.api_generator import (operation_policy_extensions, resolve_deprecation,
                                                         resolve_endpoint_tag, resolve_is_background)

            _tags = _extract_tag_overrides(code_cells)
            openapi_document, unsupported_types = build_static_openapi(
                functions,
                tags={f["name"]: resolve_endpoint_tag(f["name"], _tags) for f in functions},
                deprecated={f["name"]: True for f in functions if resolve_deprecation(f["name"], deprecated_overrides)[0]},
                models=collect_models([c if isinstance(c, str) else str(c.get("source", "")) for c in code_cells]),
                background={f["name"] for f in functions if resolve_is_background(f["name"], background_overrides)},
                aliases=import_aliases([c if isinstance(c, str) else str(c.get("source", "")) for c in code_cells]),
                policies={f["name"]: operation_policy_extensions(
                    f["name"], background=resolve_is_background(f["name"], background_overrides),
                    timeout_overrides=_extract_timeout_overrides(code_cells), cache_overrides=_extract_cache_overrides(code_cells),
                    rate_limit_overrides=_extract_rate_limit_overrides(code_cells), tag_overrides=_tags,
                    deprecated_overrides=deprecated_overrides) for f in functions},
            )
            with open(os.path.join(stage_dir, "openapi.json"), "w", encoding="utf-8") as f:
                json.dump(openapi_document, f, indent=2)
                f.write("\n")
            if unsupported_types:
                print("\n⚠ openapi.json leaves these annotations unconstrained (marked x-unsupported-type): "
                      + ", ".join(unsupported_types) + "\n")

            _publish_staged_artifacts(stage_dir, output_dir)

            write_compile_metadata(
                source_notebook_path or notebook_path,
                output_dir,
                content_path=notebook_path,
                version_id=version_id,
                app_filename=os.path.basename(output_path),
            )

        except Exception:

            metadata_path = os.path.join(output_dir, COMPILE_METADATA_FILENAME)

            if os.path.isfile(metadata_path):
                os.remove(metadata_path)

            raise

        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)

        # Reported only now, from where the files really are: the generators
        # wrote into a staging directory that no longer exists.
        for artifact in (
            "Dockerfile", ".dockerignore", "docker-compose.yml", ".env.example",
            "kubernetes.yaml", "README.md",
        ):
            if os.path.isfile(os.path.join(output_dir, artifact)):
                print(f"{artifact} generated at: {os.path.join(output_dir, artifact)}")

        print(
            f"Successfully generated FastAPI app at: {output_path}"
        )


def compile_notebook(
    notebook_path,
    output_dir,
    only=None,
    exclude=None,
    source_notebook_path=None,
    version_id=None,
):
    """
    Convenient wrapper for CLI.
    Generates the FastAPI app at <output_dir>/app.py.

    `only`/`exclude` are passed straight through to
    compile_notebook_to_api -- see _filter_functions_by_name's own
    docstring for what they do and why. `source_notebook_path`/
    `version_id` are passed straight through too -- see
    write_compile_metadata's own docstring.
    """

    output_path = os.path.join(
        output_dir,
        "app.py"
    )

    compile_notebook_to_api(
        notebook_path,
        output_path,
        only=only,
        exclude=exclude,
        source_notebook_path=source_notebook_path,
        version_id=version_id,
    )

def import_validation(smoke, output_dir, package_name=None):
    """{"status", "reason", "code"} of an import probe's result, the one judgement `compile` and POST /api/compile share.

    "passed"; "failed": the notebook's own code cannot be imported; "unverified": the app may be fine, but something
    it needs exists only where it is deployed (a library, an environment variable, a data file); "unavailable": the
    probe did not get as far as judging the notebook (it could not start, load the app or finish), so nothing at all
    is known. Neither of the last two may be reported as a verified success."""
    if smoke and smoke.get("passed"):
        return {"status": "passed", "reason": None, "code": None}
    detail = str((smoke or {}).get("detail") or "the check returned no result").split(" | child stderr")[0]
    if notebook_import_failure(smoke, output_dir):
        return {"status": "failed", "reason": detail, "code": "notebook_import_failed"}
    missing = re.search(r"No module named '([^']+)'", detail)
    if missing:
        top = missing.group(1).split(".")[0]
        own = {package_name, os.path.basename(os.path.abspath(str(output_dir))), "runtime"} - {None}
        if top not in own:
            return {"status": "unverified", "reason": f"the library '{top}' is not installed here ({detail})", "code": "missing_dependency"}
        return {"status": "unavailable", "reason": f"the check could not load the generated app ({detail})", "code": "app_not_loadable"}
    if detail.startswith("Compiled app failed to import") or (smoke or {}).get("status_code") == 503:
        code = "missing_dependency" if "ImportError" in detail else "missing_deployment_input"
        return {"status": "unverified", "reason": detail, "code": code}
    return {"status": "unavailable", "reason": detail, "code": "check_did_not_complete"}


def notebook_import_failure(smoke, output_dir):
    """True when an import-validation result (the dict `compile --smoke-test` and POST /api/compile's probe return)
    shows the notebook's own code failing at import, as opposed to infrastructure trouble. Isolated execution
    reports it through /ready (503); without isolation the app's own import fails outright. A missing library, a
    required environment variable and a data file that exists only where the service is deployed are not notebook
    bugs: the first goes into requirements.txt, the others are provided at deployment."""
    if not smoke or smoke.get("passed"):
        return False
    detail = str(smoke.get("detail") or "")
    failed = (smoke.get("status_code") == 503 and "Notebook cannot be imported" in detail) or (
        detail.startswith("Compiled app failed to import") and "ImportError" not in detail and "ModuleNotFoundError" not in detail)
    if not failed:
        return False
    env_names = [v["name"] if isinstance(v, dict) else str(v) for v in read_notebook_env_vars(str(output_dir))]
    if "which is not set" in detail or ("KeyError" in detail and any(name in detail for name in env_names)):
        return False
    if "FileNotFoundError" in detail:
        return False
    if "PermissionError" in detail:
        # The sandboxed child's working directory is read-only wherever the app is deployed, so a refused write to
        # a RELATIVE path is a notebook defect that no deployment input can fix; an absolute path may be a
        # deployment-only resource (a mounted secret, a data volume) and stays "unverified".
        denied = re.search(r"Permission denied: '([^']*)'", detail)
        return denied is not None and not os.path.isabs(denied.group(1))
    return True
