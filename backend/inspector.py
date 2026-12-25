import difflib
import json
import os
import shlex
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import quote, urlsplit

from backend.compiler import (
    dependency_reproducibility_findings,
    _pinned_requirement,
    _find_cells_with_error_outputs,
    _find_unparseable_cells,
    _find_import_time_hazards,
    call_hazard_detail,
    unshipped_reason_text,
    find_data_files,
    max_shipped_data_bytes,
    _find_notebook_env_vars,
    _find_unrecognized_directives,
    _extract_timeout_overrides,
    _extract_rate_limit_overrides,
    _extract_cache_overrides,
    _extract_tag_overrides,
    COMPILE_METADATA_FILENAME,
    _extract_background_overrides,
    _extract_deprecated_functions,
    _extract_excluded_imports,
    extract_third_party_imports,
    _extract_explicit_apt_packages,
    hub_model_ids,
    language_data_packages,
    torch_weight_prefetches,
    _extract_private_function_names,
    pandas_implied_imports,
    _filter_functions_by_name,
    distribution_name_for_import,
    STANDARD_LIBS,
)

from backend.parser.notebook_parser import (
    load_notebook,
    extract_code_cells,
)

from backend.parser.ast_parser import (
    bound_callable_functions,
    extract_functions_from_code,
    extract_imports_from_code,
    extract_skipped_functions_from_code,
    deduplicate_functions_by_name,
    literal_values,
)

from backend.generator.api_generator import (
    _deprecation_sunset_date,
    resolve_deprecation,
    resolve_endpoint_tag,
    resolve_is_background,
    RESERVED_INFRASTRUCTURE_NAMES,
)

# Directory names to exclude when walking an output directory for
# generated_files (below) and, via the same set, GET /api/download's zip
# archive (see backend/routes/upload.py). __pycache__ is created by Python
# itself the first time the compiled app or its runtime module gets
# imported (e.g. by `serve`'s uvicorn subprocess, `export-openapi`, or a
# test suite) -- it is not part of what compile_notebook_to_api actually
# wrote, and its .pyc filenames are tied to the interpreter that happened
# to import it (e.g. "app.cpython-314.pyc"), so they vary across machines
# and Python versions for the exact same compiled output. Left unfiltered,
# this polluted both `inspect`'s generated-files listing and the
# downloadable app bundle with a non-deliverable, non-deterministic
# implementation artifact that has nothing to do with what was actually
# compiled (confirmed against this repo's own generated/ directory, which
# already had a __pycache__ picked up by both).
EXCLUDED_GENERATED_DIR_NAMES = frozenset({"__pycache__"})

# File names to exclude when walking an output directory for generated_files
# (below) and, via the same set, GET /api/download's zip archive and GET
# /api/generated/{filename}'s preview (see backend/routes/upload.py), and
# the generated Dockerfile's .dockerignore (see
# generator/docker_generator.py, which excludes this same filename by its
# own literal copy of it -- it can't import COMPILE_METADATA_FILENAME
# without introducing a circular import, since compiler.py already imports
# docker_generator.py).
#
# .compile_metadata.json (write_compile_metadata, backend/compiler.py) is
# pure dashboard-internal bookkeeping -- read only by
# list_notebooks/_currently_compiled_notebook_metadata in routes/upload.py
# to answer "which uploaded notebook produced what's currently compiled" --
# never by the compiled app itself at runtime, exactly like the
# openapi.json/openapi.yaml/sdk/ exports .dockerignore already excludes for
# that same reason (see generate_dockerignore's own docstring). Left
# unfiltered here, it was previously baked into every `deploy`/`docker
# build`, downloadable via GET /api/download, and readable via GET
# /api/generated/.compile_metadata.json -- leaking the source notebook's
# *absolute filesystem path on the compiling server* (its "source_notebook"
# field) into a deployable image and a client-facing API response, neither
# of which has any business exposing server-side filesystem layout.
EXCLUDED_GENERATED_FILE_NAMES = frozenset({COMPILE_METADATA_FILENAME})


_SECRET_FILE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx", ".secret", ".secrets")
_SECRET_FILE_NAMES = frozenset({".netrc", ".npmrc", ".pypirc", ".htpasswd", ".git-credentials", ".dockercfg"})
_TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist", ".tpl")


def _installable_imports(all_imports, code_cells, notebook_path):
    """The imports a compile would install: what sibling notebooks need is added; modules shipped with the app and
    the notebook's own `pip install ./pkg` packages are left out, as extract_third_party_imports does."""
    third_party = set(extract_third_party_imports(code_cells, notebook_path))
    return {name for name in all_imports if name in STANDARD_LIBS or name in third_party} | third_party


def is_secret_bearing_file(name):
    """Whether a file name in a generated-output directory conventionally holds real secrets: an operator's `.env`
    (compose reads it from the output directory), private keys and keystores, credential stores. Templates such as
    `.env.example` hold only placeholders and are not secret-bearing. Such files are never listed, bundled or
    previewed through the API, whatever the caller's key scope."""
    lowered = str(name).lower()
    if lowered.endswith(_TEMPLATE_SUFFIXES):
        return False
    if lowered == ".env" or lowered.startswith(".env.") or lowered.endswith(".env"):
        return True
    if lowered in _SECRET_FILE_NAMES or lowered.endswith(_SECRET_FILE_SUFFIXES):
        return True
    stem = lowered.split(".", 1)[0]
    return stem in {"secret", "secrets", "credential", "credentials"} or (
        lowered.startswith(("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")) and not lowered.endswith(".pub"))


def _list_generated_files(output_dir):
    """Files under `output_dir`, relative to it, excluding
    EXCLUDED_GENERATED_DIR_NAMES subtrees and EXCLUDED_GENERATED_FILE_NAMES
    files. Shared by inspect_notebook and inspect_notebook_data so their
    "Generated Files" listings can't drift from each other.
    """
    generated_path = Path(output_dir)

    generated_files = []

    if generated_path.is_dir():

        for root, dirs, files in os.walk(generated_path):

            dirs[:] = [
                d for d in dirs if d not in EXCLUDED_GENERATED_DIR_NAMES
            ]

            for f in files:

                if f in EXCLUDED_GENERATED_FILE_NAMES or is_secret_bearing_file(f):
                    continue

                rel = (
                    Path(root)
                    .relative_to(generated_path)
                    / f
                )

                generated_files.append(str(rel))

    return generated_files


def list_generated_files(output_dir):
    """Public, sorted wrapper around _list_generated_files.

    Used directly by GET /api/generated (backend/routes/upload.py) to list
    what's currently sitting in an output directory without needing a
    notebook_path to inspect alongside it -- unlike inspect_notebook and
    inspect_notebook_data above, both of which require a notebook to
    inspect and only report generated_files as one field of that larger
    report. GET /api/generated has no notebook to parse at all (the whole
    point is listing what's compiled even after its source notebook is
    gone -- see DELETE /api/notebooks/{filename}'s "was_currently_compiled"
    flag), so it calls straight through to this instead.
    """
    return sorted(_list_generated_files(output_dir))


def _third_party_dependencies(all_imports):
    """`all_imports` (raw import names collected via
    extract_imports_from_code) filtered down to the ones that will
    actually end up pinned in requirements.txt by write_requirements
    (backend/compiler.py), and resolved to the exact same distribution
    names write_requirements itself pins -- both apply this identical
    STANDARD_LIBS filter and distribution_name_for_import resolution to
    what write_requirements writes, so this can't drift from it.

    Before the STANDARD_LIBS filter, inspect_notebook/inspect_notebook_data's
    "dependencies" listed every import a notebook made, standard-library
    ones included (e.g. "os", "json", "sys") -- confirmed misleading: a
    notebook doing `import os` and `import pandas` had both `inspect` and,
    after an actual compile, `compile`/`serve`/`deploy`'s own
    print_compile_summary (below) report "Dependencies: json, os, pandas",
    even though requirements.txt -- and from there the Docker image
    `deploy`/`docker build` would actually ship -- only ever contained
    "pandas".

    Before the distribution_name_for_import resolution, added later, the
    identical drift reopened for a different reason: a notebook's `import`
    statement names a *module*, not necessarily the PyPI *distribution*
    that provides it (`import multipart` is provided by "python-multipart",
    `import cv2` by "opencv-python", ...) -- write_requirements was fixed
    to resolve and pin the real distribution name, but this function kept
    returning the raw import name unchanged. Confirmed: compiling a
    notebook importing "multipart" wrote "python-multipart==<version>" to
    requirements.txt, while `compile --json`'s own "dependencies" field
    (built from this function) still reported "multipart" -- a name that
    appears nowhere in the requirements.txt that same compile just
    produced, and isn't installable via pip on its own. A notebook author
    reading either "preview what compiling will do" or "here's what this
    compile just produced" had no way to tell which of their imports
    would actually be installed, or under what name, without separately
    reading requirements.txt themselves.
    """
    return sorted({
        distribution_name_for_import(imp)
        for imp in all_imports
        if imp not in STANDARD_LIBS
    })


def _is_background_function(name, background_overrides=None):
    """Whether generate_fastapi_code (generator/api_generator.py) will
    compile `name` into a background/task_id-based endpoint rather than a
    synchronous one -- delegates to resolve_is_background (same module)
    so this can never disagree with what generate_fastapi_code itself
    actually decides, `background_overrides` included (see
    resolve_is_background's own docstring for what that is).

    Shared by every surface that classifies a function this way --
    inspect_notebook and _endpoint_metadata below -- so they can't drift
    from each other or from POST /api/compile's own identical check in
    routes/upload.py.
    """
    return resolve_is_background(name, background_overrides)


def _endpoint_metadata(functions, background_overrides=None, deprecated_overrides=None, tag_overrides=None):
    """The {"path", "method", "is_async"} shape POST /api/compile's
    "endpoints" field already returns (see routes/upload.py), computed
    here from a notebook that hasn't been compiled yet.

    Before this, whether a function would become a background/task_id
    endpoint or a synchronous one -- a real difference in what the
    generated app does, not just a formatting detail -- was only ever
    visible *after* compiling. inspect_notebook_data already exists
    specifically to preview compile-time outcomes (see
    reserved_name_conflicts above, added for the same reason), so it had
    the same gap for this classification that reserved_name_conflicts
    closed for name collisions.

    `background_overrides` (optional) is _extract_background_overrides's
    own result (backend/compiler.py) -- passed through to
    _is_background_function so a "# notebook-to-api: background"/"#
    notebook-to-api: sync" directive is reflected here identically to how
    a real compile (generate_fastapi_code) would actually honor it.

    `deprecated_overrides` (optional) is _extract_deprecated_functions's
    own {name: reason_or_None} result (backend/compiler.py), resolved via
    resolve_deprecation (generator/api_generator.py) the same
    "can't disagree with what a real compile would do" way
    background_overrides already is -- before this, a "# notebook-to-api:
    deprecated" directive changed the real compiled app's own OpenAPI
    "deprecated": true, but nothing previewing a notebook before
    compiling it (POST /api/inspect, POST /api/validate, GET
    /api/validate-all) ever surfaced that at all.
    """
    return [
        {
            "path": f"/{func['name']}",
            "method": "POST",
            "is_async": _is_background_function(
                func["name"], background_overrides
            ),
            "deprecated": resolve_deprecation(
                func["name"], deprecated_overrides
            )[0],
            # The directive's own "sunset: YYYY-MM-DD" (None when not
            # deprecated or no valid date) -- the same date the compiled
            # app sends as its Sunset header, available here before
            # compiling, so a dashboard/CI consumer of this preview needn't
            # re-parse the free-text reason itself.
            "sunset": _endpoint_sunset(func["name"], deprecated_overrides),
            # The OpenAPI tag the compiled app will publish -- its
            # "# notebook-to-api: tag" directive, else the name-based guess.
            "tag": resolve_endpoint_tag(func["name"], tag_overrides),
        }
        for func in functions
    ]


def past_sunset_functions(deprecated_functions, today=None):
    """{name: sunset} for each entry of `deprecated_functions`
    ({name: reason_or_None}, inspect_notebook_data's own field) whose
    "sunset: YYYY-MM-DD" is `today` (UTC, by default) or earlier -- a
    deprecated function still defined past the removal date it promised.
    """
    from datetime import datetime, timezone

    today = today or datetime.now(timezone.utc).date().isoformat()
    past = {}
    for name, reason in (deprecated_functions or {}).items():
        sunset = _deprecation_sunset_date(reason)
        if sunset and sunset <= today:
            past[name] = sunset
    return past


def apply_drop_past_sunset(notebook_path, only, exclude):
    """(only, exclude) adjusted to leave out every deprecated function in
    `notebook_path` whose own "sunset: YYYY-MM-DD" is today (UTC) or
    earlier -- `compile`/`deploy`/`serve`/`watch --drop-past-sunset`, so a rebuild actually
    carries out the removal the Sunset header promised. Folded into
    `exclude`, or removed from `only` when that was given instead (the two
    are mutually exclusive); an `only` left empty is a ValueError rather
    than silently compiling everything. The dropped names are reported on
    stderr, so --json's stdout stays machine-parseable.
    """
    dropped = sorted(past_sunset_functions(
        inspect_notebook_data(notebook_path=notebook_path)["deprecated_functions"]
    ))
    if not dropped:
        return only, exclude
    if only:
        only = [name for name in only if name not in dropped]
        if not only:
            raise ValueError(
                "Every --only function is past its sunset date, so "
                "--drop-past-sunset left nothing to compile."
            )
    else:
        exclude = sorted(set(exclude or []) | set(dropped))
    print(
        f"Dropping {len(dropped)} function(s) past their sunset date: "
        f"{', '.join(dropped)}",
        file=sys.stderr,
    )
    return only, exclude


def apply_tag_selection(notebook_path, tags, only, exclude):
    """(only, exclude) narrowed to the functions whose endpoint tag (the
    "# notebook-to-api: tag" directive, else the name-based guess -- the
    same resolve_endpoint_tag the compiled app uses) is one of `tags`,
    matched case-insensitively. Combined with an explicit `only`, the
    result is their intersection; with `exclude`, the tagged functions
    minus the excluded ones. No tags -> unchanged. Selecting nothing is a
    ValueError naming the tags that do exist, rather than exporting
    everything.
    """
    if not tags:
        return only, exclude
    wanted = {tag.lower() for tag in tags}
    endpoints = inspect_notebook_data(notebook_path=notebook_path)["endpoints"]
    tagged = [e["path"].lstrip("/") for e in endpoints if e["tag"].lower() in wanted]
    if only:
        selected = [name for name in only if name in tagged]
    else:
        selected = [name for name in tagged if name not in set(exclude or [])]
    if not selected:
        available = sorted({e["tag"] for e in endpoints})
        raise ValueError(
            f"No function is tagged {', '.join(sorted(tags))}"
            + (" among the selected functions" if only or exclude else "")
            + f". Available tags: {', '.join(available) or 'none'}."
        )
    return selected, None


def _endpoint_sunset(func_name, deprecated_overrides):
    is_deprecated, reason = resolve_deprecation(func_name, deprecated_overrides)
    return _deprecation_sunset_date(reason) if is_deprecated else None


def _deprecated_route_suffix(is_deprecated, sunset):
    """"  [deprecated]" / "  [deprecated, sunset YYYY-MM-DD]" / ""."""
    if not is_deprecated:
        return ""
    return f"  [deprecated, sunset {sunset}]" if sunset else "  [deprecated]"


def _reserved_name_conflicts(functions):
    """Names in `functions` that generate_fastapi_code will refuse to
    compile (see ReservedFunctionNameError in generator/api_generator.py),
    because they collide with an identifier the generated app itself
    defines (auth, task management, or infrastructure routes).

    Before this, /api/inspect and the `inspect` CLI command -- the tool's
    own "preview what compiling this notebook will do" step -- had no
    idea this check existed. A notebook with a function named
    "health_check" or "verify_api_key" inspected cleanly with no warning
    at all, and the very first time its author learned about the
    conflict was a compile failure (or, from the dashboard, a bare 500)
    at the *next* step, for a problem the tool already had the exact
    answer to.
    """
    return sorted(
        {func["name"] for func in functions} & RESERVED_INFRASTRUCTURE_NAMES
    )


def _duplicate_function_names(functions):
    """Names `functions` (the raw, pre-deduplicate_functions_by_name list
    extracted straight from every code cell) defines more than once.

    Notebooks are edited iteratively -- a cell defining `def add(...)` is
    commonly re-run later with a fixed/changed body under the same name
    -- and deduplicate_functions_by_name (backend/parser/ast_parser.py)
    already handles that correctly by keeping only the last definition,
    matching what running the whole notebook top to bottom in a single
    kernel would actually do. But that resolution happened silently: a
    notebook author who *didn't* intend a redefinition (a copy-pasted
    cell, a typo'd name reused by accident) got no signal at all that one
    of their functions had simply vanished, silently replaced by an
    unrelated later definition sharing its name -- inspect_notebook_data's
    "functions" (and "endpoints") already only ever reflected the
    winning definition, with nothing anywhere naming what got shadowed.

    Computed from `functions` *before* deduplication -- a name appearing
    exactly once is never "duplicate" regardless of how many other names
    exist alongside it, and a name appearing three or more times is still
    reported once, not once per extra repetition.
    """
    counts = Counter(func["name"] for func in functions)

    return sorted(name for name, count in counts.items() if count > 1)


def _functions_without_docstrings(functions):
    """Names in `functions` (the final, post-deduplication/post-private-
    filter list -- the same set inspect_notebook_data's own "functions"
    field already reports, each of which becomes a real compiled
    endpoint) that have no docstring at all, or one that's empty/all-
    whitespace (ast.get_docstring(clean=True) already normalizes either
    down to a falsy "docstring" field -- see extract_functions_from_code,
    backend/parser/ast_parser.py).

    generate_fastapi_code (backend/generator/api_generator.py) already
    falls back to a generic, auto-generated OpenAPI "description" (e.g.
    "Auto-generated endpoint for train_model. Operation ID: ...") for
    exactly this case -- functional, but far less useful to anyone
    reading /docs, or a client generated from openapi.json, than the
    description a notebook author would have written themselves. Before
    this, neither `inspect` nor `compile`'s own summary said anything
    about which endpoints would get that fallback instead of real
    documentation -- a notebook author only ever discovered it by
    opening the compiled app's own /docs (or openapi.json) after the
    fact, the exact "silently missing signal" pattern
    "private_functions"/"excluded_imports" already close for their own
    respective directives.

    A private function (already filtered out of `functions` by the time
    this is ever called -- see inspect_notebook_data/inspect_notebook
    below) never becomes an endpoint at all, so its own docstring (or
    lack of one) is irrelevant here, unlike every function actually
    reported.
    """
    return sorted(
        func["name"] for func in functions if not func.get("docstring")
    )


def _aggregate_skipped_functions(code_cells, exposed_function_names):
    """Skipped-function reports (see extract_skipped_functions_from_code)
    across every cell in `code_cells`, deduplicated by name and with any
    name that ultimately made it into `exposed_function_names` filtered
    back out.

    That last part matters because deduplicate_functions_by_name lets a
    later cell's clean redefinition of a name override an earlier cell's
    unsupported one (e.g. a `**kwargs` version fixed up and re-run under
    the same name) -- exactly what running the whole notebook top to
    bottom in a single kernel would do. Without this filter, a name that
    ended up perfectly fine would still be reported as skipped because of
    what an earlier, superseded cell once looked like.
    """
    skipped_by_name = {}
    from backend.parser.ast_parser import notebook_callable_classes, notebook_function_names

    every_function = set().union(*(notebook_function_names(cell) for cell in code_cells)) if code_cells else set()
    every_callable_class = set().union(*(notebook_callable_classes(cell) for cell in code_cells)) if code_cells else set()

    for cell in code_cells:
        for skipped in extract_skipped_functions_from_code(cell, every_function, every_callable_class):
            skipped_by_name[skipped["name"]] = skipped

    return [
        skipped
        for name, skipped in sorted(skipped_by_name.items())
        if name not in exposed_function_names
    ]


def inspect_notebook(notebook_path, output_dir="generated"):
    """
    Print a detailed analysis report for a notebook.
    """

    notebook = load_notebook(notebook_path)

    code_cells = extract_code_cells(notebook)

    all_functions = []
    all_imports = set()

    for cell in code_cells:

        funcs = extract_functions_from_code(cell)
        imports = extract_imports_from_code(cell)

        all_functions.extend(funcs)
        all_imports.update(imports)

    duplicate_function_names = _duplicate_function_names(all_functions)

    all_functions = deduplicate_functions_by_name(all_functions)

    # Same "# notebook-to-api: private" directive compile_notebook_to_api
    # (backend/compiler.py, via _drop_private_functions) already applies
    # before generating an app.py -- without this, a function the
    # notebook itself declares should never become an endpoint would
    # still be reported here as if compiling would expose it.
    private_function_names = _extract_private_function_names(code_cells)

    if private_function_names:
        all_functions = [
            func for func in all_functions
            if func["name"] not in private_function_names
        ]

    # Same "# notebook-to-api: background"/"# notebook-to-api: sync"
    # directive compile_notebook_to_api already honors -- without this,
    # "[background]" below would reflect only the unoverridden
    # LONG_RUNNING_KEYWORDS guess, not what a real compile would actually
    # produce for a function whose classification a notebook explicitly
    # corrected.
    background_overrides = _extract_background_overrides(code_cells)

    # Same "# notebook-to-api: deprecated" directive a real compile
    # already honors (see the identical comment on inspect_notebook_data
    # below) -- without this, "[deprecated]" below would never appear,
    # even for a function whose notebook explicitly marks it.
    deprecated_overrides = _extract_deprecated_functions(code_cells)

    # Same "# notebook-to-api: exclude <import-name>" directive
    # extract_third_party_imports (backend/compiler.py) already applies
    # before write_requirements pins anything -- without this, an import
    # a notebook author explicitly opted out of requirements.txt would
    # still show up here as a "dependency", even though it's never
    # actually pinned by an ensuing compile.
    all_imports |= pandas_implied_imports(code_cells, all_imports)
    excluded_imports = _extract_excluded_imports(code_cells)
    all_imports -= excluded_imports
    all_imports = _installable_imports(all_imports, code_cells, notebook_path)

    reserved_name_conflicts = _reserved_name_conflicts(all_functions)

    skipped_functions = _aggregate_skipped_functions(
        code_cells, {func["name"] for func in all_functions}
    )

    print("\nNotebook Analysis Report")
    print("=" * 30)

    if reserved_name_conflicts:
        print("\n⚠ Reserved Name Conflicts (compilation will fail):")
        print("-" * 20)
        for name in reserved_name_conflicts:
            print(f"- {name}")

    if duplicate_function_names:
        print("\n⚠ Duplicate Functions (redefined; only the last definition is compiled):")
        print("-" * 20)
        for name in duplicate_function_names:
            print(f"- {name}")

    if private_function_names:
        print("\nPrivate Functions (never exposed as an endpoint):")
        print("-" * 20)
        for name in sorted(private_function_names):
            print(f"- {name}")

    reported_deprecated = {
        name: reason for name, reason in sorted(deprecated_overrides.items())
        if name not in private_function_names
    }

    if reported_deprecated:
        print("\n⚠ Deprecated Functions (still exposed, but marked deprecated):")
        print("-" * 20)
        for name, reason in reported_deprecated.items():
            print(f"- {name}" + (f": {reason}" if reason else ""))

    if skipped_functions:
        print("\n⚠ Skipped Functions (no endpoint will be generated):")
        print("-" * 20)
        for skipped in skipped_functions:
            print(f"- {skipped['name']}: {skipped['reason']}")

    # The same startup problems `compile` and `validate` report -- inspect
    # is where an author looks first, and it said nothing about a typo'd
    # directive, a cell that errored when last run, or a top-level
    # input()/data-file read that will fail when the app starts.
    startup_warnings = startup_warning_lines({
        "unrecognized_directives": _find_unrecognized_directives(code_cells),
        "cells_with_errors": _find_cells_with_error_outputs(notebook),
        "import_time_hazards": _find_import_time_hazards(code_cells, notebook_path),
    })

    if startup_warnings:
        print("\n⚠ Startup Warnings (the compiled app may not start or behave as written):")
        print("-" * 20)
        for line in startup_warnings:
            print(f"- {line}")

    build_lines = build_addition_lines({
        "apt_packages": _extract_explicit_apt_packages(code_cells),
        "hub_models": hub_model_ids(code_cells),
        "language_data": language_data_packages(code_cells),
        "torch_weights": torch_weight_prefetches(code_cells),
    })
    if build_lines:
        print("\nBuild-time Additions (installed or downloaded into the Docker image):")
        print("-" * 20)
        for line in build_lines:
            print(f"- {line}")

    notebook_env_vars = _find_notebook_env_vars(code_cells, notebook_path)

    if notebook_env_vars:
        print("\nEnvironment Variables the notebook reads (set them where the app runs):")
        print("-" * 20)
        for entry in notebook_env_vars:
            print(f"- {entry['name']}" + ("  [required]" if entry["required"] else ""))

    print("\nFunctions Found:")
    print("-" * 20)

    for idx, func in enumerate(all_functions, start=1):

        args_str = []

        for arg in func.get("args", []):

            if arg.get("type"):
                args_str.append(
                    f"{arg['name']}: {arg['type']}"
                )
            else:
                args_str.append(arg["name"])

        args_formatted = ", ".join(args_str)

        ret = (
            f" -> {func['return_type']}"
            if func.get("return_type")
            else ""
        )

        print(
            f"\n{idx}. {func['name']}({args_formatted}){ret}"
        )

        route_suffix = (
            "  [background]"
            if _is_background_function(func["name"], background_overrides)
            else ""
        )
        route_suffix += _deprecated_route_suffix(
            resolve_deprecation(func["name"], deprecated_overrides)[0],
            _endpoint_sunset(func["name"], deprecated_overrides),
        )

        print(
            f"   Route: POST /{func['name']}{route_suffix}"
        )

        # A notebook function's own docstring already becomes its
        # compiled endpoint's OpenAPI description (see api_generator.py)
        # -- but `inspect` is this tool's own "preview what compiling
        # this notebook will do" report, and never showed it at all, even
        # though inspect_notebook_data's "functions" field (and `inspect
        # --json`) already carries it. A notebook author checking
        # `inspect` to confirm their documentation looks right before
        # compiling had no way to see it here.
        docstring = func.get("docstring")

        if docstring:
            for line in docstring.split("\n"):
                print(f"   {line}" if line else "")

        print(
            f"   Example Payload: {func.get('example_payload', {})}"
        )

        print(
            f"   Example Response: {func.get('example_response', {})}"
        )

    if excluded_imports:
        print("\nExcluded Imports (opted out of requirements.txt):")
        print("-" * 20)
        for name in sorted(excluded_imports):
            print(f"- {name}")

    functions_without_docstrings = _functions_without_docstrings(all_functions)

    if functions_without_docstrings:
        print("\nFunctions Without Docstrings (will get a generic OpenAPI description):")
        print("-" * 20)
        for name in functions_without_docstrings:
            print(f"- {name}")

    print("\nDependencies:")
    print("-" * 20)

    for dep in _third_party_dependencies(all_imports):
        print(f"- {dep}")

    generated_files = _list_generated_files(output_dir)

    print("\nGenerated Files:")
    print("-" * 20)

    for gf in sorted(generated_files):
        print(f"- {gf}")


def inspect_notebook_data(
    notebook_path,
    output_dir="generated"
):
    """
    Return notebook metadata as JSON-serializable data.
    Perfect for FastAPI endpoints and frontend dashboards.
    """

    notebook = load_notebook(notebook_path)

    code_cells = extract_code_cells(notebook)

    all_functions = []
    all_imports = set()

    for cell in code_cells:

        funcs = extract_functions_from_code(cell)
        imports = extract_imports_from_code(cell)

        all_functions.extend(funcs)
        all_imports.update(imports)

    duplicate_function_names = _duplicate_function_names(all_functions)

    all_functions = deduplicate_functions_by_name(all_functions)

    # See the identical comment in inspect_notebook above -- keeps
    # "functions"/"endpoints"/"reserved_name_conflicts" below (POST
    # /api/inspect, POST /api/validate, POST /api/compile's own response,
    # print_compile_summary, and generate_curl_commands below, which all
    # read them through this one function) from drifting out of sync
    # with what compile_notebook_to_api (backend/compiler.py, via
    # _drop_private_functions) actually exposes.
    private_function_names = _extract_private_function_names(code_cells)

    if private_function_names:
        all_functions = [
            func for func in all_functions
            if func["name"] not in private_function_names
        ]

    # See the identical comment in inspect_notebook above -- keeps this
    # "dependencies" field (POST /api/inspect, POST /api/validate, POST
    # /api/compile's own response, and print_compile_summary below, which
    # all read it through this one function) from drifting out of sync
    # with what write_requirements/extract_third_party_imports
    # (backend/compiler.py) actually excludes.
    all_imports |= pandas_implied_imports(code_cells, all_imports)
    excluded_imports = _extract_excluded_imports(code_cells)
    all_imports -= excluded_imports
    all_imports = _installable_imports(all_imports, code_cells, notebook_path)

    # Same "# notebook-to-api: background"/"# notebook-to-api: sync"
    # directive compile_notebook_to_api (backend/compiler.py) already
    # honors -- without this, "endpoints" below would report the
    # unoverridden LONG_RUNNING_KEYWORDS guess even for a function a
    # notebook explicitly corrected, the exact "preview claims something
    # a real compile wouldn't actually do" bug this dict's whole "so they
    # can't drift" reasoning above already exists to prevent.
    background_overrides = _extract_background_overrides(code_cells)

    # Same "# notebook-to-api: deprecated" directive a real compile
    # (generate_fastapi_code, via resolve_deprecation) already honors --
    # without this, "endpoints" below would never report a deprecated
    # function's own OpenAPI "deprecated": true, the identical "preview
    # claims something a real compile wouldn't actually do" bug
    # background_overrides just above already exists to prevent, applied
    # here to a different directive.
    deprecated_overrides = _extract_deprecated_functions(code_cells)

    # See the identical comment above "dependencies"/"excluded_imports"/
    # "background_overrides" -- read through this one function by every
    # caller (POST /api/inspect, POST /api/validate, POST /api/compile's
    # own response, GET /api/validate-all, print_compile_summary below)
    # so none of them can drift out of sync with what
    # apt_install_content/generate_dockerfile (backend/generator/
    # docker_generator.py) actually bakes into the generated Dockerfile.
    # Confirmed missing before this: a notebook author's own
    # "# notebook-to-api: apt-requires <package>" directive already
    # changed the real compiled Dockerfile's own `apt-get install` line
    # (_extract_explicit_apt_packages, backend/compiler.py), but nothing
    # here ever surfaced that anywhere a caller previewing or just-
    # compiled a notebook would see it -- "dependencies" only ever
    # reported *pip* packages, leaving a caller with zero visibility into
    # a system-level dependency (a typo'd package name, an unexpected
    # apt-get network requirement at build time) their own notebook was
    # about to require, right up until `docker build` itself either
    # succeeded silently or failed on it.
    apt_packages = _extract_explicit_apt_packages(code_cells)

    timeout_overrides = _extract_timeout_overrides(code_cells)
    endpoint_names = {func["name"] for func in all_functions}
    rate_limit_overrides = _extract_rate_limit_overrides(code_cells)
    cache_overrides = _extract_cache_overrides(code_cells)
    directive_endpoints = endpoint_names - set(private_function_names)

    return {
        "functions": all_functions,
        # Endpoints that compile as background (task_id) endpoints purely
        # because of a name guess -- no sync/background directive says so.
        "inferred_background": sorted(
            name for name in directive_endpoints
            if name not in background_overrides and resolve_is_background(name)
        ),
        "dependencies": _third_party_dependencies(all_imports),
        "apt_packages": apt_packages,
        # Hugging Face models the generated Dockerfile prefetches at build time.
        "hub_models": hub_model_ids(code_cells),
        # spaCy pipelines / NLTK data the Dockerfile installs at build time.
        "language_data": language_data_packages(code_cells),
        # torchvision / torch.hub weight loads the Dockerfile runs at build time.
        "torch_weights": torch_weight_prefetches(code_cells),
        "generated_files": list_generated_files(output_dir),
        "reserved_name_conflicts": _reserved_name_conflicts(all_functions),
        "endpoints": _endpoint_metadata(
            all_functions, background_overrides, deprecated_overrides,
            _extract_tag_overrides(code_cells),
        ),
        "skipped_functions": _aggregate_skipped_functions(
            code_cells, {func["name"] for func in all_functions}
        ),
        "private_functions": sorted(private_function_names),
        # The notebook's own "# notebook-to-api: deprecated" directives,
        # by function name -- surfaced the same way "private_functions"
        # already surfaces "# notebook-to-api: private"'s, since
        # "endpoints" above only carries a bare per-path boolean, with no
        # room for the directive's own optional free-text reason. Only
        # ever names a function that's also a real "endpoints" entry --
        # a private function marked deprecated too (a contradiction with
        # no real effect, since it never becomes an endpoint at all
        # regardless) is filtered back out here, the same "never claim
        # something about a function that isn't actually compiled" rule
        # "functions_without_docstrings" below already follows.
        "deprecated_functions": {
            name: reason
            for name, reason in sorted(deprecated_overrides.items())
            if name not in private_function_names
        },
        # Every "# notebook-to-api: timeout N" directive on a function
        # that becomes an endpoint -- the request timeout of a synchronous
        # endpoint, or the task execution timeout of a background one.
        "timeout_overrides": {
            name: seconds
            for name, seconds in sorted(timeout_overrides.items())
            if name in endpoint_names
        },
        # "# notebook-to-api: rate-limit N" / "cache N" directives on real
        # endpoints -- before this, nothing short of compiling and calling
        # the app showed which quotas and cache TTLs a notebook declares.
        "rate_limit_overrides": {
            name: limit
            for name, limit in sorted(rate_limit_overrides.items())
            if name in directive_endpoints
        },
        "cache_overrides": {
            name: ttl
            for name, ttl in sorted(cache_overrides.items())
            if name in directive_endpoints
            and not resolve_is_background(name, background_overrides)
        },
        # A cache directive on a background endpoint compiles fine but is
        # silently ignored (its task is never answered from the response
        # cache) -- named here so validate can warn about it.
        "ignored_cache_directives": sorted(
            name for name in cache_overrides
            if name in directive_endpoints
            and resolve_is_background(name, background_overrides)
        ),
        # The complementary "# notebook-to-api: exclude <import-name>"
        # directive's own effect, surfaced the same way "private_functions"
        # already surfaces "# notebook-to-api: private"'s -- before this,
        # an import a notebook author explicitly opted out of
        # requirements.txt was silently absorbed into the subtraction
        # above, with "dependencies" giving no way to tell "never
        # imported" apart from "imported, but deliberately excluded".
        "excluded_imports": sorted(excluded_imports),
        # "# notebook-to-api: <typo>" comments no directive matches -- see
        # _find_unrecognized_directives.
        "unrecognized_directives": _find_unrecognized_directives(code_cells),
        # Top-level input()/relative data-file reads that run on import and
        # so crash the compiled app at startup -- see
        # _find_import_time_hazards.
        "import_time_hazards": _find_import_time_hazards(code_cells, notebook_path),
        # The data files (and `%run` scripts) a compile copies into the app,
        # with their sizes -- see find_data_files and shipped_data_lines.
        "shipped_data_files": _shipped_data_files(notebook_path, code_cells),
        # Environment variables the notebook reads by name -- see
        # _find_notebook_env_vars.
        "notebook_env_vars": _find_notebook_env_vars(code_cells, notebook_path),
        # Cells whose saved outputs hold an error: they re-run when the app
        # starts -- see _find_cells_with_error_outputs.
        "cells_with_errors": _find_cells_with_error_outputs(notebook),
        # Cells that are not valid Python: compile drops them entirely --
        # see _find_unparseable_cells.
        "unparseable_cells": _find_unparseable_cells(code_cells),
        "hardcoded_secrets": _find_hardcoded_secrets(code_cells),
        "isolated_state_writes": _find_isolated_state_writes(code_cells, endpoint_names),
        "unresolved_annotations": _find_unresolved_annotations(code_cells, endpoint_names),
        "dependency_findings": dependency_reproducibility_findings(code_cells),
        # Names defined more than once in the notebook's own raw
        # extraction (before deduplicate_functions_by_name, backend/
        # parser/ast_parser.py, silently collapses each down to its last
        # definition) -- see _duplicate_function_names' own docstring for
        # exactly what this catches that "functions"/"endpoints" alone
        # can't: an accidental redefinition that shadowed an earlier
        # function of the same name with no signal anywhere that it
        # happened.
        "duplicate_functions": duplicate_function_names,
        # See _functions_without_docstrings' own docstring -- computed
        # from `all_functions` here specifically (post-dedup, post-
        # private-filter), the exact same final set this same return's
        # own "functions"/"endpoints" already report, so this can never
        # name a function that isn't actually a real compiled endpoint.
        "functions_without_docstrings": _functions_without_docstrings(all_functions),
    }


_HAZARD_LABELS = {
    "debugger_call": "Debugger call", "exit_call": "Process exit",
    "request_read": "Request-time read", "request_input": "Request-time prompt",
}


def build_addition_lines(data):
    """The "<what> (... at build): <names>" lines for what a compile adds to
    the Docker image beyond requirements.txt -- apt packages and every
    build-time model/data download -- from inspect_notebook_data-shaped
    `data` (missing keys count as empty). Shared by the compile summary and
    the inspect report."""
    lines = []
    if data.get("apt_packages"):
        lines.append(f"System packages (apt): {', '.join(data['apt_packages'])}")
    for label, names in hub_prefetch_groups(data.get("hub_models") or []):
        lines.append(f"{label} (prefetched at build): {', '.join(names)}")
    language_data = data.get("language_data") or {}
    if language_data.get("spacy"):
        lines.append(f"spaCy pipelines (installed at build): {', '.join(language_data['spacy'])}")
    if language_data.get("keras"):
        lines.append(f"Keras weights (prefetched at build): {len(language_data['keras'])} load(s)")
    if language_data.get("gensim"):
        lines.append(f"gensim models (prefetched at build): {', '.join(language_data['gensim'])}")
    if language_data.get("open_clip"):
        lines.append(f"OpenCLIP weights (prefetched at build): {len(language_data['open_clip'])} load(s)")
    if language_data.get("rembg"):
        lines.append(f"rembg models (prefetched at build): {', '.join(language_data['rembg'])}")
    if language_data.get("ultralytics"):
        lines.append(f"Ultralytics weights (prefetched at build): {', '.join(language_data['ultralytics'])}")
    if language_data.get("stanza"):
        lines.append(f"Stanza models (prefetched at build): {', '.join(language_data['stanza'])}")
    if language_data.get("sklearn"):
        lines.append(f"scikit-learn datasets (prefetched at build): {len(language_data['sklearn'])} fetch(es)")
    if language_data.get("whisper"):
        lines.append(f"Whisper models (prefetched at build): {', '.join(language_data['whisper'])}")
    if language_data.get("easyocr"):
        langs = ", ".join("+".join(codes) for codes in language_data["easyocr"])
        lines.append(f"EasyOCR models (prefetched at build): {langs}")
    tiktoken_names = language_data.get("tiktoken", []) + language_data.get("tiktoken_models", [])
    if tiktoken_names:
        lines.append(f"tiktoken encodings (prefetched at build): {', '.join(tiktoken_names)}")
    if language_data.get("nltk"):
        lines.append(f"NLTK data (downloaded at build): {', '.join(language_data['nltk'])}")
    if data.get("torch_weights"):
        lines.append(f"PyTorch weights (prefetched at build): {len(data['torch_weights'])} load(s)")
    return lines


def hub_prefetch_groups(hub_models):
    """[(label, [names])] for hub_model_ids' entries, grouped by kind and
    without their internal prefixes: models ("org/name"), datasets
    ("dataset:glue:mrpc" -> "glue (mrpc)"), timm models ("timm:resnet50")
    and single files ("org/repo#model.joblib" -> "model.joblib from
    org/repo"). Empty groups are left out."""
    groups = {"Hugging Face models": [], "Hugging Face datasets": [],
              "timm models": [], "Hugging Face files": []}
    for entry in hub_models:
        if entry.startswith("dataset:"):
            dataset, _, config = entry[len("dataset:"):].partition(":")
            groups["Hugging Face datasets"].append(f"{dataset} ({config})" if config else dataset)
        elif entry.startswith("timm:"):
            groups["timm models"].append(entry[len("timm:"):])
        elif "#" in entry:
            repo, _, filename = entry.partition("#")
            groups["Hugging Face files"].append(f"{filename} from {repo}")
        else:
            groups["Hugging Face models"].append(entry)
    return [(label, names) for label, names in groups.items() if names]


def hazard_message(hazard):
    """(label, what, consequence) for one _find_import_time_hazards entry --
    the one wording `validate`, `inspect`, `compile` and the multi-notebook
    reports all print, so a hazard kind added later can't be described
    precisely in one of them and as a generic "will fail on startup" in
    another."""
    kind = hazard.get("kind")
    if kind in _HAZARD_LABELS:
        what, consequence = call_hazard_detail(hazard)
        return _HAZARD_LABELS[kind], what, consequence
    if kind == "input":
        what = f"{hazard['call']}() waits on stdin, which the compiled app doesn't have"
    elif kind == "magic_variable":
        what = (
            f"`{hazard['path']}` is only set by `{hazard['call']}`, an IPython magic the "
            f"compiled app doesn't run, so using `{hazard['path']}` raises NameError"
        )
    elif kind == "undefined_name":
        what = (
            f"`{hazard['call']}` is not defined anywhere in the notebook, so defining "
            "this function or class raises NameError"
        )
    elif kind == "colab_upload":
        what = (
            f"`{hazard['call']}()` opens Colab's browser upload dialog, which the compiled "
            "app doesn't have -- put the file beside the notebook and read it by name"
        )
    elif kind == "colab_import":
        what = f"`{hazard['call']}` only exists inside Google Colab"
    elif kind == "shell_command":
        what = (
            f"`{hazard['call']}` ran in Jupyter's shell, not in the compiled app, "
            "so what it fetched or unpacked won't exist"
        )
    elif kind == "infinite_loop":
        what = "`while True:` has no `break`, so the app would hang while starting"
    elif kind == "blocking_call":
        what = f"`{hazard['call']}(...)` never returns, so the app would hang while starting"
    elif kind == "gpu_call":
        what = (
            f"`{hazard['call']}(...)` needs a CUDA GPU, which the compiled app's image "
            "doesn't have -- guard it with torch.cuda.is_available()"
        )
    elif kind == "dir_read":
        what = (
            f"`{hazard['call']}(...)` lists {hazard['path']!r}, which matches no "
            f"files the compiled app ships{unshipped_reason_text(hazard)}"
        )
    else:
        what = (
            f"{hazard['call']}({hazard['path']!r}) reads a data file the "
            f"compiled app won't ship{unshipped_reason_text(hazard)}"
        )
    return "Import-time hazard", what, "the app will fail on startup"


def inferred_background_notice_lines(data):
    """One line per endpoint that compiles into a background (task_id)
    endpoint only because its name looks long-running. Informational: the
    guess can be wrong, and it changes the endpoint's response contract."""
    return [
        f"{name} is a background endpoint inferred from its name (it returns a "
        f"task_id); add '# notebook-to-api: sync' or '# notebook-to-api: "
        f"background' above it to make that explicit"
        for name in data.get("inferred_background") or []
    ]


def startup_warning_lines(data):
    """Human-readable warnings for what inspect_notebook_data found that
    compiles fine but will misbehave when the compiled app starts: a typo'd
    or malformed directive (silently ignored), top-level `input()` / relative
    data-file reads (fail on import), and cells that already errored the last
    time the author ran them (they run again on import). `validate` has long
    reported each of these, but `compile` -- where the harm actually happens,
    and which is often run without validating first -- said nothing."""
    lines = []
    for item in data.get("unrecognized_directives", []):
        lines.append(f"Ignored directive: {item['line']}")
    for failed in data.get("cells_with_errors", []):
        lines.append(
            f"Cell {failed['cell']} raised {failed['error']} when last run "
            f"({failed['message']}) -- it runs again when the app starts"
        )
    for broken in data.get("unparseable_cells", []):
        lines.append(
            f"Cell {broken['cell']}, line {broken['line']}: {broken['message']} -- "
            "the cell is not valid Python, so compile leaves it out entirely"
        )
    for hazard in data.get("import_time_hazards", []):
        _, what, consequence = hazard_message(hazard)
        lines.append(f"Cell {hazard['cell']}, line {hazard['line']}: {what} -- {consequence}")
    return lines


def _shipped_data_files(notebook_path, code_cells):
    """[{"path", "bytes"}] for what find_data_files ships, sorted by path."""
    shipped = find_data_files(notebook_path, code_cells) if notebook_path else {}
    found = []
    for relative, source in sorted(shipped.items()):
        try:
            size = source.stat().st_size
        except OSError:
            continue
        found.append({"path": relative, "bytes": size})
    return found


def _format_bytes(num_bytes):
    for unit in ("B", "KB", "MB"):
        if num_bytes < 1024 or unit == "MB":
            return f"{num_bytes:.0f} {unit}" if unit == "B" else f"{num_bytes:.1f} {unit}"
        num_bytes /= 1024


# Past this share of the size limit, say so: the next file the notebook
# starts reading may not fit, and the image is carrying a lot of data.
_NEAR_DATA_LIMIT_SHARE = 0.8


def shipped_data_lines(data):
    """Report lines for data["shipped_data_files"]: a heading with the count
    and total against the size limit, then one line per file. Every data file
    a compile ships ends up in the Docker image, and nothing said which ones
    -- a whole listed folder or a large model file was baked in silently."""
    files = data.get("shipped_data_files") or []
    if not files:
        return []
    total = sum(item["bytes"] for item in files)
    limit = max_shipped_data_bytes()
    lines = [
        f"Data files shipped with the app ({len(files)}, {_format_bytes(total)} "
        f"of the {_format_bytes(limit)} limit):"
    ]
    lines += [f"  {item['path']}  ({_format_bytes(item['bytes'])})" for item in files]
    if total >= limit * _NEAR_DATA_LIMIT_SHARE:
        lines.append(
            "  ⓘ Close to the data size limit: files past it stay behind "
            "(raise it with NOTEBOOK_TO_API_MAX_DATA_MB)"
        )
    return lines


_SECRET_NAME_PARTS = ("api_key", "apikey", "secret", "token", "password", "passwd", "access_key", "private_key")
_SECRET_VALUE_PREFIXES = ("sk-", "ghp_", "gho_", "github_pat_", "xoxb-", "xoxp-", "AKIA", "AIza", "hf_")


def _find_hardcoded_secrets(code_cells):
    """[{cell, line, name}] for string literals assigned to a credential-looking
    name (or carrying a well-known key prefix). The notebook source is copied
    verbatim into the compiled app and its Docker image, so such a value ships
    to everyone who can pull the image. Only the name is reported, never the
    value, and os.environ lookups and empty/placeholder strings are ignored."""
    import ast

    found = []
    for index, cell in enumerate(code_cells, start=1):
        try:
            tree = ast.parse(cell)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            pairs = []  # (name, constant value node, line)
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        pairs.append((target.id, node.value, node.lineno))
                    elif isinstance(target, ast.Subscript):
                        key = target.slice
                        if isinstance(key, ast.Constant) and isinstance(key.value, str):
                            pairs.append((key.value, node.value, node.lineno))
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                if isinstance(node.target, ast.Name):
                    pairs.append((node.target.id, node.value, node.lineno))
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and isinstance(key.value, str):
                        pairs.append((key.value, value, value.lineno))
            elif isinstance(node, ast.Call):
                for keyword in node.keywords:
                    if keyword.arg:
                        pairs.append((keyword.arg, keyword.value, keyword.value.lineno))
            for name, value, line in pairs:
                if not (isinstance(value, ast.Constant) and isinstance(value.value, str)):
                    continue
                text = value.value.strip()
                if len(text) < 8 or " " in text:
                    continue
                if any(part in name.lower() for part in _SECRET_NAME_PARTS) or text.startswith(_SECRET_VALUE_PREFIXES):
                    found.append({"cell": index, "line": line, "name": name})
    return found


def _mutable_default_parameters(functions):
    """(function, parameter) for each parameter whose default is an empty or
    literal list, dict or set. Python shares that one object across calls; the
    generated endpoint builds a fresh one per request, so a notebook relying
    on the accumulation behaves differently once compiled."""
    import ast

    found = []
    for func in functions:
        for arg in func.get("args", []):
            if not arg.get("has_default"):
                continue
            # `*args` / `**kwargs` are synthesized as optional [] / {} fields;
            # Python has no shared default object for them.
            if arg.get("kind") in ("var_positional", "var_keyword"):
                continue
            if arg.get("default_is_literal", True):
                # "default" is the evaluated value: a str like "{}" is a
                # string, not a container, so only real list/dict/set count.
                if isinstance(arg.get("default"), (list, dict, set)):
                    found.append((func["name"], arg["name"]))
                continue
            try:
                node = ast.parse(str(arg.get("default")), mode="eval").body
            except SyntaxError:
                continue
            is_container = isinstance(node, (ast.List, ast.Dict, ast.Set))
            is_ctor = (
                isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in ("list", "dict", "set")
            )
            if is_container or is_ctor:
                found.append((func["name"], arg["name"]))
    return found


def _malformed_string_annotations(functions):
    """(function, "parameter 'x'" | "return", text) for each quoted annotation
    that does not parse as an expression. typing.ForwardRef rejects those when
    the generated app builds its request models, and the traceback names
    neither the function nor the parameter."""
    import ast

    found = []
    for func in functions:
        sites = [(f"parameter '{a['name']}'", a.get("type")) for a in func.get("args", [])]
        sites.append(("return", func.get("return_type")))
        for where, annotation in sites:
            if not isinstance(annotation, str):
                continue
            try:
                node = ast.parse(annotation, mode="eval").body
            except SyntaxError:
                continue
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                try:
                    ast.parse(node.value.strip(), mode="eval")
                except SyntaxError:
                    found.append((func["name"], where, node.value))
    return found


_MUTATING_METHODS = frozenset({
    "append", "extend", "insert", "add", "update", "pop", "popitem", "remove",
    "clear", "discard", "setdefault", "sort", "reverse",
})


def _find_isolated_state_writes(code_cells, endpoint_names):
    """[(function, name, how)] for each endpoint function that rebinds a
    module-level name (`global x` plus an assignment) or obviously mutates a
    module-level container (`x.append(..)`, `x[k] = ..`). Isolated execution
    runs each call in a fresh child process, so those writes are discarded.
    Static and conservative: locals shadowing the name, and dynamic mutation
    (setattr, globals()[...]), are not detected."""
    import ast

    trees = []
    for cell in code_cells:
        try:
            trees.append(ast.parse(cell))
        except SyntaxError:
            continue
    module_names = set()
    for tree in trees:
        for node in tree.body:
            targets = []
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                targets = [node.target]
            for target in targets:
                for sub in ast.walk(target):
                    if isinstance(sub, ast.Name):
                        module_names.add(sub.id)
    found = []
    for tree in trees:
        for func in tree.body:
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)) or func.name not in endpoint_names:
                continue
            declared = set()
            local = {a.arg for a in ast.walk(func.args) if isinstance(a, ast.arg)}
            for node in ast.walk(func):
                if isinstance(node, ast.Global):
                    declared.update(node.names)
            for node in ast.walk(func):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id not in declared:
                    local.add(node.id)
            seen = set()

            def report(name, how):
                if (name, how) not in seen:
                    seen.add((name, how))
                    found.append((func.name, name, how))

            for node in ast.walk(func):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id in declared:
                    report(node.id, "rebinds")
                elif (
                    isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in _MUTATING_METHODS
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in module_names and node.func.value.id not in local
                ):
                    report(node.func.value.id, "mutates")
                elif (
                    isinstance(node, (ast.Assign, ast.AugAssign, ast.Delete))
                ):
                    items = node.targets if not isinstance(node, ast.AugAssign) else [node.target]
                    for t in items:
                        if (
                            isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name)
                            and t.value.id in module_names and t.value.id not in local
                        ):
                            report(t.value.id, "mutates")
    return found


def _module_level_names(trees):
    """Every name a notebook binds at module level (def, class, assignment, import,
    for/with/except targets, walrus), and whether a star import makes the set unknowable."""
    import ast

    names, star = set(), False
    for tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, ast.Import):
                names.update((a.asname or a.name.split(".")[0]) for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                for a in node.names:
                    if a.name == "*":
                        star = True
                    else:
                        names.add(a.asname or a.name)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                names.add(node.id)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                names.add(node.name)
            elif isinstance(node, getattr(ast, "TypeAlias", ())):  # `type X = ...` exists from Python 3.12
                names.add(node.name.id)
    return names, star


def _annotation_names(node, depth=0):
    """Names an annotation expression refers to, looking inside quoted (forward-reference)
    parts too; a quoted part that does not parse is left to _malformed_string_annotations."""
    import ast

    found = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
            found.append(sub.id)
        elif isinstance(sub, ast.Constant) and isinstance(sub.value, str) and depth < 3:
            try:
                inner = ast.parse(sub.value.strip(), mode="eval").body
            except SyntaxError:
                continue
            found.extend(_annotation_names(inner, depth + 1))
    return found


def _find_unresolved_annotations(code_cells, endpoint_names):
    """[(cell, function, where, name)] for each name used in an endpoint function's
    parameter/return annotation that the notebook never defines or imports (and is not
    a builtin). A string annotation is a legitimate forward reference only while some
    cell defines the name; otherwise the generated app cannot build the request model
    and falls back to unvalidated input. Skipped entirely under `from x import *`."""
    import ast
    import builtins

    trees = []
    for index, cell in enumerate(code_cells, start=1):
        try:
            trees.append((index, ast.parse(cell)))
        except SyntaxError:
            continue
    known, star = _module_level_names(tree for _, tree in trees)
    if star:
        return []
    known |= set(dir(builtins))
    found, seen = [], set()
    for index, tree in trees:
        for func in tree.body:
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)) or func.name not in endpoint_names:
                continue
            args = func.args
            every = args.posonlyargs + args.args + args.kwonlyargs + [a for a in (args.vararg, args.kwarg) if a]
            sites = [(f"parameter '{a.arg}'", a.annotation) for a in every if a.annotation is not None]
            if func.returns is not None:
                sites.append(("return", func.returns))
            for where, annotation in sites:
                for name in _annotation_names(annotation):
                    if name not in known and (func.name, where, name) not in seen:
                        seen.add((func.name, where, name))
                        found.append((index, func.name, where, name))
    return found


def notebook_hygiene_lines(data):
    """Warning lines (no leading newline) for a literal credential, a mutable
    default, or an unparseable quoted annotation. Shared by `compile`'s summary
    and `validate`, so a CI gate sees what a local compile prints."""
    lines = []
    for secret in data.get("hardcoded_secrets", []):
        lines.append(
            f"⚠ Cell {secret['cell']}, line {secret['line']}: {secret['name']} is "
            "assigned a literal credential, which is copied into the compiled "
            "app and its Docker image -- read it from os.environ instead."
        )
    for func_name, param in _mutable_default_parameters(data["functions"]):
        lines.append(
            f"⚠ {func_name}: parameter '{param}' has a mutable default "
            "([] / {} / set()). In the notebook it is shared between calls; "
            "the API gives every request a fresh copy, so state that "
            "accumulated across calls will not carry over."
        )
    for severity, package, message in data.get("dependency_findings", []):
        lines.append(f"{'✖' if severity == 'error' else '⚠'} dependency {package}: {message}")
    for cell, func_name, where, name in data.get("unresolved_annotations", []):
        lines.append(
            f"⚠ Cell {cell}, {func_name}: the {where} annotation uses '{name}', which no cell "
            "defines or imports. The generated API cannot build a validated request model "
            "for it, so that field is accepted unvalidated (any JSON value) -- define or "
            "import it, or fix the name."
        )
    for func_name, name, how in data.get("isolated_state_writes", []):
        lines.append(
            f"⚠ {func_name}: {how} module-level '{name}'. With the default "
            "NOTEBOOK_API_ISOLATE_EXECUTION=1 every call runs in a fresh child "
            "process, so this change is discarded and is not seen by the next "
            "request; set NOTEBOOK_API_ISOLATE_EXECUTION=0 to share state "
            "in-process (no per-call sandbox)."
        )
    for func_name, where, text in _malformed_string_annotations(data["functions"]):
        lines.append(
            f"⚠ {func_name}: the {where} annotation {text!r} is a string that "
            "is not a valid Python expression, so the compiled app will fail "
            "at startup with a bare SyntaxError -- fix or remove the annotation."
        )
    return lines


def print_compile_summary(notebook_path, output_dir="generated", only=None, exclude=None, data=None):
    """Print what compiling `notebook_path` into `output_dir` actually
    produced: its endpoints (flagging background/task_id-based ones the
    same way POST /api/compile's "endpoints" field does), third-party
    dependencies, and any explicit "# notebook-to-api: apt-requires"
    system packages.

    Shared by the CLI's `compile` command and `serve`'s initial compile
    and every hot-recompile it triggers. Before this existed for `serve`,
    a live dev session gave no feedback at all about what a recompile had
    actually changed -- just "Recompilation complete." -- even though a
    fast, informative feedback loop after every save is the entire point
    of running a live server in the first place. `compile` had the same
    gap until this was first added there and later reused here.

    `only`/`exclude`, when given, restrict which functions are reported
    here to whichever ones _filter_functions_by_name (backend/compiler.py)
    actually left compiled -- inspect_notebook_data below re-parses the
    notebook fresh and has no idea a compile that just ran was restricted
    at all, so without this, `compile --only add` would still report an
    endpoint for every *other* function the notebook defines, claiming
    endpoints exist for functions the compiled app doesn't actually have.
    """
    # `data` lets a caller that already inspected this notebook (the CLI's compile does, for its own gates) hand the
    # result over instead of paying for a second full inspection of a large notebook.
    if data is None:
        data = inspect_notebook_data(
            notebook_path=notebook_path, output_dir=str(output_dir)
        )

    functions = data["functions"]

    if only or exclude:
        functions = _filter_functions_by_name(functions, only, exclude)

    # Read off data["endpoints"] (already resolved, "# notebook-to-api:
    # background"/"# notebook-to-api: sync" directives included -- see
    # _endpoint_metadata's own docstring) rather than re-deriving "is
    # this background" from scratch a second time here, the same "can't
    # drift from the real thing" guarantee this function's own docstring
    # above already promises.
    is_async_by_path = {
        endpoint["path"]: endpoint["is_async"] for endpoint in data["endpoints"]
    }
    is_deprecated_by_path = {
        endpoint["path"]: endpoint["deprecated"] for endpoint in data["endpoints"]
    }
    # .get(): an older dashboard's response has no "sunset" at all.
    sunset_by_path = {
        endpoint["path"]: endpoint.get("sunset") for endpoint in data["endpoints"]
    }

    print(f"\nGenerated {len(functions)} endpoint(s):")

    for func in functions:
        name = func["name"]
        suffix = "  [background]" if is_async_by_path.get(f"/{name}") else ""
        suffix += _deprecated_route_suffix(
            is_deprecated_by_path.get(f"/{name}"), sunset_by_path.get(f"/{name}"),
        )
        print(f"  POST /{name}{suffix}")

    if data["dependencies"]:
        print(f"\nDependencies: {', '.join(data['dependencies'])}")

        # A dependency that is not installed where this compile runs cannot be
        # pinned, so requirements.txt lists the bare name and pip installs
        # whatever PyPI has under it. For `import utils` / `import config`
        # that is usually the notebook's own module whose .py file is not next
        # to the notebook -- the app would silently get an unrelated package.
        unpinned = [name for name in data["dependencies"] if _pinned_requirement(name) == name]
        # `compile --resolve-versions` may have pinned them in the written file already.
        written = os.path.join(str(output_dir), "requirements.txt") if output_dir else None
        if unpinned and written and os.path.isfile(written):
            from backend.compiler import unpinned_requirements

            still = {line.split("[")[0].strip().lower() for line in unpinned_requirements(written)}
            unpinned = [name for name in unpinned if name.lower() in still]
        if unpinned:
            print(
                f"\n⚠ Not installed here, so requirements.txt lists them unpinned: "
                f"{', '.join(unpinned)}\n"
                "  pip will install whatever PyPI publishes under each name. If one is your "
                "own module,\n  put its .py file next to the notebook so it is shipped instead."
            )

    for line in build_addition_lines(data):
        print(line)

    if data["skipped_functions"]:
        print(
            f"\nSkipped {len(data['skipped_functions'])} function(s) "
            "(no endpoint generated):"
        )
        for skipped in data["skipped_functions"]:
            print(f"  {skipped['name']}: {skipped['reason']}")

    warnings = startup_warning_lines(data)
    if warnings:
        print("\nWarnings (the compiled app may not start or behave as written):")
        for line in warnings:
            print(f"  ⚠ {line}")

    data_lines = shipped_data_lines(data)
    if data_lines:
        print("\n" + "\n".join(data_lines))

    if data.get("notebook_env_vars"):
        print("\nEnvironment variables the notebook reads (set them where the app runs):")
        for entry in data["notebook_env_vars"]:
            print(f"  {entry['name']}" + ("  [required]" if entry["required"] else ""))

    if data["private_functions"]:
        print(
            f"\nPrivate {len(data['private_functions'])} function(s) "
            "(never exposed as an endpoint):"
        )
        for name in data["private_functions"]:
            print(f"  {name}")

    if data["deprecated_functions"]:
        print(
            f"\nDeprecated {len(data['deprecated_functions'])} function(s) "
            "(still exposed, but marked deprecated):"
        )
        for name, reason in data["deprecated_functions"].items():
            print(f"  {name}" + (f": {reason}" if reason else ""))

    if data["excluded_imports"]:
        print(
            f"\nExcluded {len(data['excluded_imports'])} import(s) "
            "(opted out of requirements.txt):"
        )
        for name in data["excluded_imports"]:
            print(f"  {name}")

    if data["duplicate_functions"]:
        print(
            f"\n⚠ {len(data['duplicate_functions'])} duplicate function(s) "
            "(redefined; only the last definition is compiled):"
        )
        for name in data["duplicate_functions"]:
            print(f"  {name}")

    for line in notebook_hygiene_lines(data):
        print("\n" + line)

    underscore_functions = [
        func["name"] for func in data["functions"]
        if func["name"].startswith("_")
    ]
    if underscore_functions:
        print(
            f"\n⚠ {len(underscore_functions)} function(s) with a leading "
            "underscore are still published as public endpoints (put "
            "`# notebook-to-api: private` above the def to keep one internal):"
        )
        for name in underscore_functions:
            print(f"  {name}")

    if data["functions_without_docstrings"]:
        print(
            f"\n{len(data['functions_without_docstrings'])} function(s) "
            "without a docstring (will get a generic OpenAPI description):"
        )
        for name in data["functions_without_docstrings"]:
            print(f"  {name}")


def _extract_notebook_functions(notebook_path):
    """The same extract-every-cell/deduplicate pipeline inspect_notebook
    and inspect_notebook_data (above) already run, on their way to their
    own "functions" field -- factored out here for diff_notebook_functions
    below, which only ever needs this half of what those two compute (no
    dependencies, generated_files, or reserved_name_conflicts to diff two
    notebooks' function signatures against each other).

    Each returned function dict also carries "is_background" -- the real
    background/task_id-vs-synchronous classification generate_fastapi_code
    would actually give it (see resolve_is_background, generator/
    api_generator.py, and _is_background_function above), honoring a "#
    notebook-to-api: background"/"sync" override directive exactly like a
    real compile would. Distinct from the raw "is_async" field
    extract_functions_from_code already attaches (whether the notebook
    itself wrote "async def" -- a Python-level detail invisible over HTTP,
    see _function_signature_key's own docstring): this is the endpoint's
    actual response *contract* -- an immediate {"result": ...} versus a
    {"task_id", "status"} a caller must poll -- so diff_notebook_functions
    needs it to tell the two apart.

    Also carries "is_deprecated" -- whether a "# notebook-to-api:
    deprecated" directive marks this function's own compiled endpoint
    "deprecated": true in its real OpenAPI schema (see resolve_deprecation,
    generator/api_generator.py), the identical "read the real compile-time
    classification, don't re-guess it" reasoning "is_background" already
    follows for its own directive -- plus "deprecation_reason", the
    directive's own optional free-text argument (None when not given, or
    not deprecated at all), used by classify_notebook_diff's own
    "newly_deprecated" to report *why* a function was newly deprecated,
    not just that it was.
    """
    notebook = load_notebook(notebook_path)

    code_cells = extract_code_cells(notebook)

    all_functions = []

    for cell in code_cells:
        all_functions.extend(extract_functions_from_code(cell))

    functions = deduplicate_functions_by_name(all_functions)
    functions = deduplicate_functions_by_name(functions + bound_callable_functions(code_cells, functions))

    background_overrides = _extract_background_overrides(code_cells)
    deprecated_overrides = _extract_deprecated_functions(code_cells)
    timeout_overrides = _extract_timeout_overrides(code_cells)
    rate_limit_overrides = _extract_rate_limit_overrides(code_cells)
    cache_overrides = _extract_cache_overrides(code_cells)
    tag_overrides = _extract_tag_overrides(code_cells)

    for func in functions:
        func["is_background"] = _is_background_function(
            func["name"], background_overrides
        )
        # Its own "# notebook-to-api: timeout N" (None without one) -- so a
        # timeout-only edit shows up as "changed" and in
        # classify_notebook_diff's own "timeout_changed".
        func["timeout_seconds"] = timeout_overrides.get(func["name"])
        # Its "rate-limit N" / "cache N" / "tag" directives (None without
        # one) -- so a directive-only edit shows up as "changed" and in
        # classify_notebook_diff's own "directive_changed".
        func["rate_limit"] = rate_limit_overrides.get(func["name"])
        func["cache_ttl"] = cache_overrides.get(func["name"])
        func["tag"] = tag_overrides.get(func["name"])
        func["is_deprecated"], func["deprecation_reason"] = resolve_deprecation(
            func["name"], deprecated_overrides
        )

    return functions


def _function_signature_key(func):
    """Comparable signature summary for a function dict (as produced by
    extract_functions_from_code) -- used by diff_notebook_functions below
    to decide whether a function present in both notebooks actually
    changed, or is merely present in both untouched.

    Deliberately excludes "docstring", "example_payload", and
    "example_response": those affect the endpoint's *documentation*, not
    its actual request/response contract, so an edit to just a
    function's docstring shouldn't be reported as a breaking change to
    its signature.

    Each arg's own "description" (extract_functions_from_code's own
    per-parameter docstring extraction -- see
    _parse_docstring_arg_descriptions, backend/parser/ast_parser.py) is
    excluded the identical way and for the identical reason: it's
    derived entirely from the function's own docstring, not from
    anything that changes what a caller must actually send. Confirmed
    exploitable before this: rewording just one parameter's own Args:
    entry (with every type/default/kind byte-for-byte identical)
    produced a different `args` list -- since each arg dict now carries
    that description inline -- which this function's own tuple
    comparison then reported as a genuine signature change, the exact
    "docstring edit reported as a breaking change" bug this function
    otherwise already exists to prevent for the whole-function case.

    Includes "is_background" (see _extract_notebook_functions above) --
    unlike "is_async" just below (whether the notebook itself wrote
    "async def", a Python-level detail generate_fastapi_code awaits
    transparently either way and so is genuinely invisible over HTTP),
    "is_background" is the endpoint's actual response *contract*: an
    immediate {"result": ...} versus a {"task_id", "status"} a caller
    must poll instead. Confirmed exploitable before this was included: a
    "# notebook-to-api: background"/"sync" override directive (added,
    removed, or flipped) on an otherwise byte-for-byte-identical function
    flips that contract but touches no field this tuple previously
    compared, so diff_notebook_functions reported the function as
    "unchanged" -- and classify_notebook_diff, having nothing to see,
    reported "compatible": True for a change that breaks every existing
    caller of that endpoint.

    Also includes "is_deprecated" (see _extract_notebook_functions above)
    -- the identical bug class "is_background" was added to fix, just for
    a directive ("# notebook-to-api: deprecated") added after this
    function itself was written: before this, adding, removing, or
    changing the reason on that directive, with the function's own code
    otherwise byte-for-byte identical, touched no field this tuple
    compared, so a notebook author newly deprecating (or un-deprecating)
    an endpoint between two versions had that change silently vanish from
    diff_notebook_functions' own report -- neither "changed" nor
    "removed" nor "added", indistinguishable from no edit at all. Unlike
    "is_background", deprecating a function changes nothing about what a
    caller actually sends or receives -- included here only so the edit
    is visible in "changed" at all, the same "visible in the diff, but
    never itself a reported breaking change" treatment "is_async" already
    gets for the identical reason (see classify_notebook_diff's own
    docstring).
    """
    args_without_docs = tuple(
        tuple(
            (key, value) for key, value in sorted(arg.items())
            if key != "description"
        )
        for arg in func.get("args", [])
    )

    return (
        args_without_docs,
        func.get("return_type"),
        func.get("is_async", False),
        func.get("is_background", False),
        func.get("is_deprecated", False),
        # A deprecated function's own "sunset: YYYY-MM-DD" (the date the
        # compiled app sends as its Sunset header and publishes as
        # "x-notebook-to-api-sunset") -- adding, moving or dropping it is
        # a change to the endpoint's promised lifetime callers plan
        # around, which otherwise vanished from the diff entirely when
        # the function's code was untouched.
        _function_sunset(func),
        func.get("timeout_seconds"),
        func.get("rate_limit"),
        func.get("cache_ttl"),
        func.get("tag"),
    )


def _function_sunset(func):
    """`func`'s own sunset date (YYYY-MM-DD), or None when it isn't
    deprecated or its reason names no valid date."""
    if not func.get("is_deprecated", False):
        return None
    return _deprecation_sunset_date(func.get("deprecation_reason"))


def diff_notebook_functions(old_notebook_path, new_notebook_path):
    """Compare the top-level functions two notebooks would each compile
    into endpoints, without actually compiling either one.

    Before this, the only way to tell whether editing a notebook changed
    its compiled API's surface -- a new endpoint, a removed one, or an
    existing one's request/response contract changing in a way that could
    break an existing caller -- was to compile both versions and diff
    app.py by eye. Generated code changes shape for plenty of reasons that
    have nothing to do with the actual API contract (formatting, internal
    ordering, ...), making a genuine "did this endpoint's request shape
    change" question much harder to answer than it needs to be. This
    compares just the extracted function signatures instead -- the same
    per-function shape inspect_notebook_data's own "functions" field
    already exposes for a single notebook -- so a CI check (or a
    developer reviewing a notebook change before merging or deploying it)
    can answer that directly, against two arbitrary notebook paths (an
    old revision checked out at another path, a previous upload's
    downloaded copy, ...), with no compile step involved at all.

    Returns {"added", "removed", "changed", "unchanged"}:
      - "added": full function entries present only in new_notebook_path.
      - "removed": full function entries present only in
        old_notebook_path.
      - "changed": functions present in both, sorted by name, each as
        {"name", "old", "new"} (that function's own full entry from each
        notebook) wherever its args, return type, sync/async-ness, or
        background/synchronous classification differ (see
        _function_signature_key) -- a docstring-only edit does not count
        as "changed".
      - "unchanged": names present in both with an identical signature.
    """
    old_functions = {
        func["name"]: func
        for func in _extract_notebook_functions(old_notebook_path)
    }
    new_functions = {
        func["name"]: func
        for func in _extract_notebook_functions(new_notebook_path)
    }

    old_names = set(old_functions)
    new_names = set(new_functions)

    added_names = sorted(new_names - old_names)
    removed_names = sorted(old_names - new_names)

    changed = []
    unchanged = []

    for name in sorted(old_names & new_names):

        old_func = old_functions[name]
        new_func = new_functions[name]

        if _function_signature_key(old_func) != _function_signature_key(new_func):
            changed.append({"name": name, "old": old_func, "new": new_func})
        else:
            unchanged.append(name)

    return {
        "added": [new_functions[name] for name in added_names],
        "removed": [old_functions[name] for name in removed_names],
        "changed": changed,
        "unchanged": unchanged,
    }


def _is_breaking_type_change(old_type, new_type, covariant):
    """Whether a type annotation change from `old_type` to `new_type`
    should be considered breaking, special-casing two `Literal[...]`
    annotations that differ only in their own declared value set --
    used by classify_notebook_diff below for both a parameter's own
    type (`covariant=False`) and a function's return type
    (`covariant=True`).

    A plain `old_type != new_type` check (what this replaces) flags
    *any* difference as breaking, including widening a Literal's own
    value set (e.g. `Literal["a", "b"]` to `Literal["a", "b", "c"]`) --
    confirmed exploitable: a `--fail-on-breaking` CI gate (every diff
    command/endpoint here offers one) failed a genuinely safe deploy
    that only ever *added* a newly-allowed value, the single most common
    non-breaking edit to a Literal parameter there is.

    A parameter's own type sits in *contravariant* position: an existing
    caller's request only ever supplies one of the *old* type's own
    possible values, so widening it (every old value still accepted,
    plus new ones) can never break that request -- only narrowing it (an
    old value no longer accepted) can, since a caller that used to send
    it now gets a real validation rejection it didn't get before.

    A return type sits in the opposite, *covariant* position: an
    existing caller's own response-handling was only ever written
    against one of the *old* type's own possible values, so narrowing it
    (every value the endpoint might now return is one the caller already
    knew how to handle) can never break that caller -- only widening it
    (a value that didn't exist, and so wasn't handled, before) can.
    Mirrors the exact reasoning OpenAPI/protobuf enum-evolution
    compatibility rules already use for the identical request-vs-response
    asymmetry.

    Falls through to plain inequality -- this function's own previous,
    unchanged behavior -- for anything that isn't a Literal[...] pair on
    both sides (an unrelated type change, or one side missing/non-Literal
    entirely).
    """
    if old_type == new_type:
        return False

    if not (
        old_type and new_type
        and old_type.startswith("Literal[") and new_type.startswith("Literal[")
    ):
        return True

    old_values = set(literal_values(old_type))
    new_values = set(literal_values(new_type))

    if covariant:
        # A value the new type could produce that the old one never
        # could -- an existing caller's response-handling has never
        # seen it.
        return bool(new_values - old_values)

    # A value the old type could send that the new one no longer
    # accepts -- an existing caller sending it now gets rejected.
    return bool(old_values - new_values)


def classify_notebook_diff(diff):
    """Classify a diff_notebook_functions report by whether it would
    break an existing caller of the compiled API, on top of the raw
    "added"/"removed"/"changed"/"unchanged" report itself.

    Before this, every diff endpoint/command (GET /api/notebooks/diff,
    GET /api/notebooks/{filename}/versions/{version_id}/diff, `diff`,
    `remote-diff`, `diff-notebooks`, `versions diff`, `versions compare`)
    already answered "what changed", but a caller wanting to answer "is
    this change safe to deploy" had to interpret "removed"/"changed"
    itself -- `diff --json`'s own help text even suggests doing exactly
    that by hand ("failing a CI check when 'removed' or 'changed' is
    non-empty"), even though "changed" also includes purely additive,
    non-breaking edits (e.g. a new parameter with a default) that never
    should fail such a check.

    Returns {"compatible", "breaking_changes", "newly_deprecated",
    "no_longer_deprecated"}, meant to be merged into diff's own dict
    (`diff.update(classify_notebook_diff(diff))`), not replace it --
    "added"/"removed"/"changed"/"unchanged" remain the source of truth
    for what changed; this only adds a verdict on top, the same "extra
    fields alongside the existing report" approach GET
    /api/notebooks/diff's own "content_diff" already takes.

    "newly_deprecated"/"no_longer_deprecated" ({"name", "reason"}/{"name"}
    entries respectively) report which "changed" functions flipped their
    own "is_deprecated" -- see _extract_notebook_functions above -- in
    either direction. Deliberately separate from "breaking_changes" (a
    deprecation flip is never itself breaking, per "Deliberately NOT
    breaking" below) and never affects "compatible": before this, a
    caller merging this verdict into a diff (e.g. a CI job wanting to
    flag "this PR newly deprecates 2 endpoints" without failing the
    build) had no dedicated field for it at all, short of re-scanning
    every "changed" entry's own "is_deprecated" by hand.

    A function present in "removed" is always breaking: an existing
    caller's request to that endpoint now 404s.

    A function present in "changed" is broken down parameter-by-parameter
    (matched by name, not position -- the generated endpoint's request
    body is a Pydantic model keyed by parameter name, so reordering two
    parameters, or moving one from positional to keyword-only, changes
    neither the JSON shape callers send nor what this reports):
      - a parameter present in the old signature but missing from the new
        one ("removed_parameter") -- an existing caller's request, valid
        before, now includes a field the endpoint no longer accepts.
      - a parameter that had a default and no longer does
        ("parameter_became_required") -- an existing caller's request that
        omitted it, valid before, is now missing a required field.
      - a new parameter with no default ("required_parameter_added") --
        the same "existing request now misses a required field" break,
        just for a parameter that didn't exist at all before.
      - a parameter whose type annotation changed on both sides
        ("parameter_type_changed") -- a value valid for the old type may
        no longer validate against the new one.
      - a changed return type ("return_type_changed") -- an existing
        caller's own response parsing may no longer match what the
        endpoint actually returns.
      - a changed background/synchronous classification
        ("background_classification_changed", see "is_background",
        _extract_notebook_functions above) -- an existing caller built
        against an immediate {"result": ...} response now gets back
        {"task_id", "status"} instead (or the reverse), either way a
        different response shape than the one it was written against.
        Breaking in both directions, unlike "parameter_type_changed"/
        "return_type_changed" above: there's no "old caller still
        works" direction here the way narrowing/widening a Literal can
        have, since the two shapes share no fields a caller could
        already be reading defensively.

    Deliberately NOT breaking, and so never added to "breaking_changes":
      - a function present in "added": a new endpoint no existing caller
        could already have been depending on.
      - a new parameter that has a default: an existing caller's request,
        missing that field entirely, still validates exactly as before.
      - a "changed" entry whose only difference is sync/async-ness
        (already reported under "changed" by diff_notebook_functions --
        see _function_signature_key -- but is an internal implementation
        detail invisible to an HTTP caller).
      - a "changed" entry whose only difference is "is_deprecated" (a "#
        notebook-to-api: deprecated" directive added, removed, or
        reworded) -- already reported under "changed" by
        diff_notebook_functions for the identical "otherwise invisible in
        the diff" reason "is_async" is, but marking (or unmarking) an
        endpoint deprecated changes nothing about what a caller actually
        sends or receives, so it's never itself a breaking change.
      - widening a parameter's own Literal[...] value set (e.g.
        Literal["a", "b"] to Literal["a", "b", "c"]) -- see
        _is_breaking_type_change above for why "parameter_type_changed"/
        "return_type_changed" special-case a Literal pair on both sides
        rather than the plain string inequality every other type change
        above still uses: a parameter's own value set only ever grows
        more permissive for an existing caller, while a return type's
        own value set only breaks a caller when it grows (narrowing it
        is the safe direction instead).
      - a parameter's type annotation being added or removed entirely
        (one side None, the "no annotation at all" case
        _extract_notebook_functions itself reports for an unannotated
        parameter/return -- not a real type, so there's nothing on that
        side to compare against). "parameter_type_changed" above already
        skips its own _is_breaking_type_change call for exactly this
        reason -- but "return_type_changed" below did not, and
        _is_breaking_type_change's own plain "one side missing" fallback
        (the same branch a genuine type-to-type change falls through to)
        treated that identically to a real, breaking change: a function
        merely *gaining* a return-type annotation (`def f():` to `def
        f() -> int:`, a purely additive, non-breaking narrowing from
        "no declared type" to a specific one -- the endpoint's own actual
        `{"result": result}` response is byte-for-byte identical either
        way) was wrongly reported as "return_type_changed", the exact
        "additive edit fails a --fail-on-breaking CI gate meant to catch
        real breaks" bug class this whole function exists to prevent.
        Guarded here the identical way the parameter side already is.
    """
    breaking_changes = []
    newly_deprecated = []
    sunset_changed = []
    timeout_changed = []
    directive_changed = []
    no_longer_deprecated = []

    # A removed function that was deprecated with a "sunset: YYYY-MM-DD"
    # that has already arrived (UTC) is the removal its own Sunset header
    # announced -- reported under "planned_removals", not as a breaking
    # change, so --fail-on-breaking doesn't block exactly the change the
    # deprecation promised. Removed before its date, or never deprecated
    # with one, it's still breaking.
    from datetime import datetime as _datetime, timezone as _timezone

    today = _datetime.now(_timezone.utc).date().isoformat()
    planned_removals = []

    for func in diff["removed"]:
        removal_sunset = _function_sunset(func)
        if removal_sunset and removal_sunset <= today:
            planned_removals.append({"name": func["name"], "sunset": removal_sunset})
            continue
        breaking_changes.append({
            "type": "removed_endpoint",
            "name": func["name"],
            "detail": f"Endpoint '{func['name']}' was removed.",
        })

    for entry in diff["changed"]:

        name = entry["name"]
        old_args = {arg["name"]: arg for arg in entry["old"].get("args", [])}
        new_args = {arg["name"]: arg for arg in entry["new"].get("args", [])}

        for arg_name, old_arg in old_args.items():

            new_arg = new_args.get(arg_name)

            if new_arg is None:
                breaking_changes.append({
                    "type": "removed_parameter",
                    "name": name,
                    "detail": f"Parameter '{arg_name}' was removed from '{name}'.",
                })
                continue

            if old_arg.get("has_default") and not new_arg.get("has_default"):
                breaking_changes.append({
                    "type": "parameter_became_required",
                    "name": name,
                    "detail": (
                        f"Parameter '{arg_name}' of '{name}' lost its "
                        "default and is now required."
                    ),
                })

            old_type = old_arg.get("type")
            new_type = new_arg.get("type")

            if (
                old_type is not None and new_type is not None
                and _is_breaking_type_change(old_type, new_type, covariant=False)
            ):
                breaking_changes.append({
                    "type": "parameter_type_changed",
                    "name": name,
                    "detail": (
                        f"Parameter '{arg_name}' of '{name}' changed type "
                        f"from '{old_type}' to '{new_type}'."
                    ),
                })

        for arg_name, new_arg in new_args.items():

            if arg_name not in old_args and not new_arg.get("has_default"):
                breaking_changes.append({
                    "type": "required_parameter_added",
                    "name": name,
                    "detail": (
                        f"New required parameter '{arg_name}' was added "
                        f"to '{name}'."
                    ),
                })

        old_return = entry["old"].get("return_type")
        new_return = entry["new"].get("return_type")

        if (
            old_return is not None and new_return is not None
            and _is_breaking_type_change(old_return, new_return, covariant=True)
        ):
            breaking_changes.append({
                "type": "return_type_changed",
                "name": name,
                "detail": (
                    f"'{name}' return type changed from '{old_return}' "
                    f"to '{new_return}'."
                ),
            })

        old_is_background = entry["old"].get("is_background", False)
        new_is_background = entry["new"].get("is_background", False)

        if old_is_background != new_is_background:
            breaking_changes.append({
                "type": "background_classification_changed",
                "name": name,
                "detail": (
                    f"'{name}' changed from a "
                    f"{'background' if old_is_background else 'synchronous'} "
                    f"endpoint to a "
                    f"{'background' if new_is_background else 'synchronous'} "
                    "one -- its response shape changed."
                ),
            })

        # Never itself a breaking change (see _function_signature_key's
        # own docstring on why "is_deprecated" is compared there at all)
        # -- collected separately here rather than into breaking_changes,
        # the identical "visible, but not a verdict on compatibility"
        # treatment "compatible"/"breaking_changes" already draw between
        # "changed" and an actual break. Before this, a caller merging
        # classify_notebook_diff's own verdict into a diff had no
        # dedicated way to ask "did this diff newly deprecate (or
        # un-deprecate) anything" short of re-scanning every "changed"
        # entry's own "is_deprecated" field by hand.
        old_is_deprecated = entry["old"].get("is_deprecated", False)
        new_is_deprecated = entry["new"].get("is_deprecated", False)

        if new_is_deprecated and not old_is_deprecated:
            newly_deprecated.append({
                "name": name,
                "reason": entry["new"].get("deprecation_reason"),
            })
        elif old_is_deprecated and not new_is_deprecated:
            no_longer_deprecated.append({"name": name})

        # Both versions deprecated, but the promised removal date moved
        # (or was added/dropped) -- "earlier" is the one direction that
        # can catch a caller out, so it's called out explicitly.
        old_sunset = _function_sunset(entry["old"])
        new_sunset = _function_sunset(entry["new"])

        # A timeout directive added, removed or changed. "tightened" --
        # the new limit is a real bound (> 0) and lower than before (or
        # there was none) -- is the direction that can start answering 504
        # to calls that used to succeed; loosening or removing it can't.
        old_timeout = entry["old"].get("timeout_seconds")
        new_timeout = entry["new"].get("timeout_seconds")
        if old_timeout != new_timeout:
            timeout_changed.append({
                "name": name,
                "old_timeout": old_timeout,
                "new_timeout": new_timeout,
                "tightened": bool(new_timeout) and (
                    not old_timeout or new_timeout < old_timeout
                ),
            })

        # A rate-limit, cache or tag directive added, removed or changed.
        # "tightened" marks the changes that can start failing or
        # altering calls that used to work: a new or lower rate limit
        # (more 429s), or a cache newly added or lengthened (callers may
        # now get an older answer). A tag change only regroups docs.
        for directive, key in (("rate_limit", "rate_limit"), ("cache", "cache_ttl"), ("tag", "tag")):
            old_value = entry["old"].get(key)
            new_value = entry["new"].get(key)
            if old_value == new_value:
                continue
            if directive == "tag":
                tightened = False
            elif directive == "rate_limit":
                tightened = bool(new_value) and (not old_value or new_value < old_value)
            else:
                tightened = bool(new_value) and (not old_value or new_value > old_value)
            directive_changed.append({
                "name": name, "directive": directive, "old": old_value, "new": new_value,
                "tightened": tightened,
            })

        if old_is_deprecated and new_is_deprecated and old_sunset != new_sunset:
            sunset_changed.append({
                "name": name,
                "old_sunset": old_sunset,
                "new_sunset": new_sunset,
                "moved_earlier": bool(
                    old_sunset and new_sunset and new_sunset < old_sunset
                ),
            })

    return {
        "compatible": not breaking_changes,
        "breaking_changes": breaking_changes,
        "newly_deprecated": newly_deprecated,
        "no_longer_deprecated": no_longer_deprecated,
        "sunset_changed": sunset_changed,
        "planned_removals": planned_removals,
        "timeout_changed": timeout_changed,
        "directive_changed": directive_changed,
    }


def _notebook_source_lines(notebook_path):
    """Every code cell's own raw source, in on-disk order (the same cells
    extract_functions_from_code and every other per-cell walk in this
    file already use), as one flat list of lines -- one "# Cell <n>"
    marker line ahead of each cell's own lines, so a line in a resulting
    diff can still be traced back to which cell it came from.

    Used only by diff_notebook_source (below) to build the two sides it
    diffs; not itself a per-notebook report of any kind.
    """
    notebook = load_notebook(notebook_path)

    lines = []

    for i, cell in enumerate(extract_code_cells(notebook)):

        lines.append(f"# Cell {i}")
        lines.extend(cell.splitlines())
        lines.append("")

    return lines


def diff_notebook_source(
    old_notebook_path, new_notebook_path, old_label=None, new_label=None
):
    """Line-level unified diff of every code cell's own raw source
    between two notebooks -- the literal text a reviewer would actually
    want to see, distinct from diff_notebook_functions' own structural
    added/removed/changed-signature report.

    diff_notebook_functions (above) deliberately only reports whether a
    function's *compiled API contract* changed -- by its own docstring,
    "a docstring-only edit does not count as changed", and a plain
    non-function code cell (a stray `print()`, a constant, a `load_data()`
    call with no `def`) never shows up there at all, since it was never a
    function to begin with. A reviewer or CI check that wants to actually
    see *what changed in the notebook's own code* -- not just whether its
    compiled endpoints did -- had no way to get that from this project's
    own API at all: the only route was downloading both notebooks' raw
    content and diffing them locally, entirely outside it.

    Built with Python's own difflib.unified_diff -- the same three-line-
    of-context unified diff format `git diff`/`diff -u` produce, so it
    reads exactly like either and can be piped straight into any tool
    that already understands that format. Returns a plain list of lines,
    each with its own trailing newline already stripped (unified_diff's
    own lineterm="" -- the join below is bridging JSON's own
    array-of-lines convention, not writing to a text stream) -- an empty
    list when the two notebooks' code cells are identical line-for-line.

    "old_label"/"new_label" (each optional) are used as unified_diff's
    own "fromfile"/"tofile" header line, defaulting to
    "old_notebook_path"/"new_notebook_path" themselves when omitted --
    callers comparing two of a notebook's own snapshotted versions (see
    GET /api/notebooks/{filename}/versions/{version_id}/diff,
    routes/upload.py) pass a human-readable label ("version '<id>'")
    instead, the same "never leak a raw server-side path" precedent
    GET /api/config's own docstring already sets for UPLOAD_DIR/
    GENERATED_DIR: the paths passed in here can be an absolute path
    under UPLOAD_DIR/.versions/, dashboard-internal layout no API
    response elsewhere in this project exposes either.
    """
    old_lines = _notebook_source_lines(old_notebook_path)
    new_lines = _notebook_source_lines(new_notebook_path)

    return list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=old_label or old_notebook_path,
            tofile=new_label or new_notebook_path,
            lineterm="",
        )
    )


def print_notebook_diff(diff):
    """Print diff_notebook_functions' own report in the same
    human-readable style print_compile_summary/inspect_notebook already
    use elsewhere in this file.

    If `diff` also carries classify_notebook_diff's own "compatible"/
    "breaking_changes" fields (every diff-producing endpoint/command now
    merges those in), also prints a compatibility verdict after the
    added/removed/changed report above. A plain diff_notebook_functions
    dict (no such keys) prints exactly as before this existed.

    Also prints classify_notebook_diff's own "newly_deprecated"/
    "no_longer_deprecated", when present and non-empty, right after the
    compatibility verdict -- informational, not part of it, since
    deprecating (or un-deprecating) a function is never itself breaking.
    """
    if diff["added"]:
        print(f"\n+ Added {len(diff['added'])} endpoint(s):")
        for func in diff["added"]:
            print(f"  + POST /{func['name']}")

    if diff["removed"]:
        print(f"\n- Removed {len(diff['removed'])} endpoint(s):")
        for func in diff["removed"]:
            print(f"  - POST /{func['name']}")

    if diff["changed"]:
        print(f"\n~ Changed {len(diff['changed'])} endpoint(s):")
        for entry in diff["changed"]:
            print(f"  ~ POST /{entry['name']}")

    if not (diff["added"] or diff["removed"] or diff["changed"]):
        print("\nNo changes to the compiled API surface.")

    if "compatible" in diff:
        if diff["compatible"]:
            print("\nNo breaking changes to the compiled API's contract.")
        else:
            print(
                f"\n! {len(diff['breaking_changes'])} breaking change(s) "
                "to the compiled API's contract:"
            )
            for change in diff["breaking_changes"]:
                print(f"  ! {change['detail']}")

    if diff.get("newly_deprecated"):
        print(f"\n⚠ {len(diff['newly_deprecated'])} newly deprecated endpoint(s):")
        for entry in diff["newly_deprecated"]:
            reason = entry.get("reason")
            print(f"  ⚠ POST /{entry['name']}" + (f": {reason}" if reason else ""))

    if diff.get("no_longer_deprecated"):
        print(
            f"\n{len(diff['no_longer_deprecated'])} endpoint(s) no longer "
            "deprecated:"
        )
        for entry in diff["no_longer_deprecated"]:
            print(f"  POST /{entry['name']}")

    if diff.get("timeout_changed"):
        print(
            f"\n{len(diff['timeout_changed'])} endpoint(s) with a changed "
            "timeout directive:"
        )
        for entry in diff["timeout_changed"]:
            def _label(value):
                if value is None:
                    return "none"
                return "0 (exempt)" if value == 0 else f"{value}s"
            marker = "  ! " if entry.get("tightened") else "  "
            print(
                f"{marker}POST /{entry['name']}: {_label(entry.get('old_timeout'))} -> "
                f"{_label(entry.get('new_timeout'))}"
                + (" (tightened)" if entry.get("tightened") else "")
            )

    if diff.get("directive_changed"):
        print(
            f"\n{len(diff['directive_changed'])} endpoint directive change(s) "
            "(rate-limit/cache/tag):"
        )
        for entry in diff["directive_changed"]:
            marker = "  ! " if entry.get("tightened") else "  "
            print(
                f"{marker}POST /{entry['name']} {entry['directive']}: "
                f"{entry.get('old') if entry.get('old') is not None else 'none'} -> "
                f"{entry.get('new') if entry.get('new') is not None else 'none'}"
                + (" (tightened)" if entry.get("tightened") else "")
            )

    if diff.get("planned_removals"):
        print(
            f"\n{len(diff['planned_removals'])} endpoint(s) removed on or "
            "after their announced sunset date (not breaking):"
        )
        for entry in diff["planned_removals"]:
            print(f"  POST /{entry['name']} (sunset {entry['sunset']})")

    if diff.get("sunset_changed"):
        print(
            f"\n{len(diff['sunset_changed'])} deprecated endpoint(s) with a "
            "changed sunset date:"
        )
        for entry in diff["sunset_changed"]:
            marker = "  ! " if entry.get("moved_earlier") else "  "
            print(
                f"{marker}POST /{entry['name']}: "
                f"{entry.get('old_sunset') or 'none'} -> "
                f"{entry.get('new_sunset') or 'none'}"
                + (" (moved earlier)" if entry.get("moved_earlier") else "")
            )

# The generated app's own default API key (see write_app_config /
# verify_api_key in generator/api_generator.py: `API_KEYS` defaults to
# os.getenv("NOTEBOOK_API_KEY", "notebook-to-api-dev-key")) -- duplicated
# here as a literal, not imported, since api_generator.py only ever
# embeds it as a string inside generated source lines, never as an
# importable constant of its own. The same soft-coupling
# EXCLUDED_GENERATED_FILE_NAMES's own docstring above already accepts for
# generator/docker_generator.py's identical inability to import
# COMPILE_METADATA_FILENAME without a circular import.
DEFAULT_DEV_API_KEY = "notebook-to-api-dev-key"


def generate_curl_commands(
    notebook_path, host="localhost", port=8000, api_key=None,
    only=None, exclude=None, callback_url=None,
):
    """A ready-to-run `curl` command for every function `notebook_path`
    would compile into an endpoint, using each function's own
    "example_payload" (see inspect_notebook_data's "functions" field) as
    the request body.

    Before this, trying out a notebook's compiled API meant either
    hand-writing a curl invocation (or opening a separate HTTP client)
    per endpoint -- correctly guessing its JSON body shape and, easy to
    miss, that every generated endpoint requires an `X-API-Key` header at
    all (see verify_api_key, generator/api_generator.py) -- or compiling
    first and reading /docs. This needs no compile step at all: it works
    directly from the same notebook analysis `inspect`/POST /api/inspect
    already do, so a caller can preview exactly what they'll be able to
    call before ever running `compile`.

    Functions with a reserved-name collision (see
    _reserved_name_conflicts above) are skipped -- generate_fastapi_code
    refuses to compile a notebook containing one at all, so a curl
    command hitting that path would never actually resolve to anything.

    A background/task_id-based function's own command is commented to
    note that its POST only returns {"task_id": ...}, not the actual
    result -- unlike a synchronous endpoint's command, there's no way to
    know the task_id ahead of actually running it, so this can't also
    generate the GET /tasks/{task_id} follow-up command the way it can
    for everything else.

    `callback_url` (optional) is a background endpoint's own ?callback_url=
    webhook option (see _deliver_task_webhook, generator/api_generator.py)
    -- before this, generate_curl_commands/generate_postman_collection had
    no way to demonstrate it at all, even though the generated Python and
    TypeScript SDK clients' own background-task methods already accept a
    matching callback_url/callbackUrl keyword argument. A caller previewing
    a background function's curl command still only ever saw the "poll GET
    /tasks/{task_id}" comment above, with no hint that a webhook was even
    an option short of already knowing to read this project's own docs or
    the generated OpenAPI schema by hand. Given, every background
    function's own command gets "?callback_url=<callback_url>" appended to
    its URL (percent-encoded via urllib.parse.quote) and its comment
    reworded to describe the webhook delivery -- also now mentioning POST
    /tasks/{task_id}/redeliver-webhook as the manual recourse if delivery
    fails, mirroring the real endpoint added since this docstring was
    first written (redeliver_task_webhook, generator/api_generator.py) --
    instead of a bare polling note. Every background function's own
    comment (with or without callback_url) also now mentions POST
    /tasks/{task_id}/retry -- the manual recourse if the task itself
    failed, as opposed to redeliver-webhook's own recourse for a webhook
    that failed to arrive (retry_task, generator/api_generator.py, added
    since this docstring was first written). A synchronous function's own command
    is left completely untouched, matching the generated app's own
    identical restriction --
    it never even reads this query parameter for one (see
    generate_fastapi_code's own async-vs-sync endpoint code paths). Omitted
    (the default), every command is byte-for-byte identical to before this
    parameter existed. Validated the same way the generated app itself
    validates a real ?callback_url= at request time (see
    generate_fastapi_code's own "callback_url must be an http:// or
    https:// URL" check) -- raises ValueError for anything other than an
    http:// or https:// URL, before a single command is generated, so a
    typo'd scheme fails this preview the same clean way it would fail a
    real compiled app's own request, rather than silently previewing a
    command whose ?callback_url= a real deployment would reject with 400.

    `api_key` defaults to DEFAULT_DEV_API_KEY -- the generated app's own
    default when NOTEBOOK_API_KEY isn't set -- so the emitted commands
    work out of the box against a locally `serve`d app with no
    configuration; a caller who has set NOTEBOOK_API_KEY to something
    else needs to pass the matching value here instead.

    `only`/`exclude` restrict which functions get a command at all, via
    the exact same _filter_functions_by_name (backend/compiler.py) every
    other function-selecting entry point here already goes through
    (`compile`, `deploy`, `serve`, `watch`, POST /api/compile, POST
    /api/app-preview). Before this, `export-curl`/`remote-curl`/POST
    /api/curl-preview always emitted a command for *every* function a
    notebook defines, even one a caller's own --only/--exclude compile
    would never actually expose as an endpoint -- silently wrong output
    for anyone previewing curl commands for a notebook they intend to
    compile with either flag, the exact "can't drift from what an actual
    compile would produce" guarantee every sibling preview endpoint in
    this file already gives. Raises the identical ValueError
    _filter_functions_by_name itself raises for both-given or an
    unrecognized function name.

    A function marked "# notebook-to-api: deprecated" (see
    resolve_deprecation, generator/api_generator.py) gets a "# DEPRECATED"
    comment line (with its own reason, when given) prepended above its
    usual "# {name}" comment -- before this, a caller previewing a
    deprecated function's own curl command had no warning at all, unlike
    every other surface this same directive already reaches (the real
    compiled endpoint's own OpenAPI "deprecated": true, and a runtime
    warning from either generated SDK client).

    Returns a list of ready-to-paste (or execute) multi-line command
    strings, one per function, in the same order inspect_notebook_data's
    own "functions" field returns them.
    """
    if api_key is None:
        api_key = DEFAULT_DEV_API_KEY

    if callback_url is not None and urlsplit(callback_url).scheme not in ("http", "https"):
        raise ValueError("callback_url must be an http:// or https:// URL")

    data = inspect_notebook_data(notebook_path)

    functions = _filter_functions_by_name(data["functions"], only, exclude)

    reserved_names = set(data["reserved_name_conflicts"])

    # Read off data["endpoints"] (already resolved, "# notebook-to-api:
    # background"/"# notebook-to-api: sync" directives included) rather
    # than re-deriving "is this background" from scratch a second time --
    # see print_compile_summary's own identical fix above.
    is_async_by_path = {
        endpoint["path"]: endpoint["is_async"] for endpoint in data["endpoints"]
    }
    # Same "read off the already-resolved data, don't re-derive it"
    # reasoning as "is_async_by_path" just above, applied to a "#
    # notebook-to-api: deprecated" directive (see resolve_deprecation,
    # generator/api_generator.py) -- before this, a deprecated function's
    # own compiled endpoint carried "deprecated": true in its real
    # OpenAPI schema (and every generated SDK client warned a caller at
    # call time -- see generate_python_sdk/generate_typescript_sdk), but
    # this "try it before you compile it" curl preview gave zero signal
    # that an endpoint it just handed a caller a ready-to-run command for
    # was already deprecated.
    is_deprecated_by_path = {
        endpoint["path"]: endpoint["deprecated"] for endpoint in data["endpoints"]
    }
    deprecated_functions = data["deprecated_functions"]

    base_url = f"http://{host}:{port}"

    commands = []

    for func in functions:

        name = func["name"]

        if name in reserved_names:
            continue

        payload = json.dumps(func.get("example_payload", {}))

        url = f"{base_url}/{name}"

        if is_async_by_path.get(f"/{name}"):

            if callback_url:

                url += f"?callback_url={quote(callback_url, safe='')}"

                comment = (
                    f'# {name} (background task -- POST also delivers the '
                    f'finished result to {callback_url} via a signed '
                    f'webhook; poll GET /tasks/{{task_id}} too if you need '
                    "it sooner, or POST /tasks/{task_id}/redeliver-webhook "
                    "to manually retry delivery if it fails -- or POST "
                    "/tasks/{task_id}/retry to actually re-run it if the "
                    "task itself failed)"
                )

            else:
                comment = (
                    f'# {name} (background task -- POST only returns '
                    f'{{"task_id": ...}}; poll GET /tasks/{{task_id}} for the '
                    "actual result, or POST /tasks/{task_id}/retry to "
                    "re-run it if it failed)"
                )

        else:
            comment = f"# {name}"

        if is_deprecated_by_path.get(f"/{name}"):

            reason = deprecated_functions.get(name)
            # One line: a newline in the reason would end the comment and
            # run the rest of it as a shell command.
            reason = " ".join(reason.split()) if reason else reason
            comment = (
                f"# DEPRECATED{': ' + reason if reason else ''}\n{comment}"
            )

        command = (
            f"{comment}\n"
            f"curl -X POST {url} \\\n"
            f'  -H "Content-Type: application/json" \\\n'
            f'  -H "X-API-Key: {_double_quote_escape(api_key)}" \\\n'
            f"  -d {shlex.quote(payload)}"
        )

        commands.append(command)

    return commands


def _double_quote_escape(text):
    """`text` safe inside a shell double-quoted string."""
    for char in ("\\", '"', "$", "`"):
        text = text.replace(char, "\\" + char)
    return text


_POSTMAN_DEPRECATION_CHECK_SCRIPT = [
    'const deprecation = (pm.response.headers.get("Deprecation") || "").trim().toLowerCase();',
    'if (deprecation && deprecation !== "false") {',
    '    const reason = pm.response.headers.get("X-Deprecation-Reason");',
    '    const sunset = pm.response.headers.get("Sunset");',
    '    const note = `DEPRECATED: ${pm.request.url.getPath()}`'
    ' + (reason ? ` -- ${reason}` : "") + (sunset ? ` (sunset: ${sunset})` : "");',
    '    console.warn(note);',
    '    pm.test(note, function () {});',
    '}',
]


def generate_postman_collection(
    notebook_path, host="localhost", port=8000, api_key=None,
    only=None, exclude=None, collection_name=None, callback_url=None,
    group_by_tag=False,
):
    """A Postman Collection v2.1.0 covering every function `notebook_path`
    would compile into an endpoint -- the same "try it before you compile
    it" coverage generate_curl_commands above already gives a terminal,
    for the far larger share of API consumers who reach for Postman
    instead of raw curl and have no way to turn a curl command back into
    a Postman request without pasting it into Postman's own "import from
    curl" flow by hand, once per endpoint.

    Mirrors generate_curl_commands wherever the two overlap: the same
    reserved-name-conflict skipping (a notebook containing one fails to
    compile at all, so a request targeting that path would never resolve
    to anything real), the same only/exclude filtering -- including the
    identical ValueError _filter_functions_by_name raises for both-given
    or an unrecognized name -- the same example_payload-as-body, and the
    same DEFAULT_DEV_API_KEY default. Works directly off
    inspect_notebook_data, exactly like generate_curl_commands does, so
    no compile step is required first.

    "host"/"port"/"api_key" become the collection's own "base_url"/
    "api_key" *variables* rather than being baked into each request's URL
    and header directly, so a caller can retarget every request at once
    (e.g. a different `serve` host/port, or a NOTEBOOK_API_KEY that's
    since been rotated) from Postman's own variable editor, without
    re-exporting the whole collection.

    A background/task_id-based function (see _is_background_function
    above) gets something a static curl command has no way to express at
    all: its submission request carries a Postman "test" script that
    captures the "task_id" field of its own response into a
    "{name}_task_id" collection variable -- scoped per function, not one
    shared "task_id", so running two different background functions'
    requests in the same collection doesn't clobber one function's
    captured id with another's -- and a paired "{name} - Task Status"
    request is already wired to poll GET /tasks/{{"{name}_task_id"}} with
    it, ready to send the moment the submission request has run once.
    Every "{name}_task_id" variable is declared up front (default "") so
    Postman doesn't warn about an undefined variable before that first
    run. A synchronous function's own request gets neither the script nor
    a companion request, since there's no task_id to capture.

    `callback_url` (optional) mirrors generate_curl_commands' own
    identical parameter -- see its docstring for the gap this closes (the
    generated Python/TypeScript SDK clients already accept a matching
    callback_url/callbackUrl for a background method, but neither this
    collection nor a plain curl command ever demonstrated the option at
    all) and the same ValueError validation ("callback_url must be an
    http:// or https:// URL") applied here identically, before a single
    item is built. Unlike "host"/"port"/"api_key" above, only added as its
    own "callback_url" collection variable when actually given -- an
    unused variable nobody asked for would just be noise in a collection
    with no background function to use it. Every background function's
    own submission request gets "?callback_url={{callback_url}}" appended
    to its URL (as both "raw" and a proper "query" entry, so Postman's own
    URL editor renders it as a real query parameter rather than an opaque
    raw-string suffix) and its "description" reworded to mention webhook
    delivery alongside the existing "{name} - Task Status" companion
    request -- which is left in place either way, since a caller may still
    want to poll sooner than the webhook arrives, or the webhook delivery
    itself may fail. A synchronous function's own request is left
    completely untouched, the same restriction generate_curl_commands
    already applies for the identical reason (the generated app itself
    never reads this parameter for one). Omitted (the default), every
    item is byte-for-byte identical to before this parameter existed.

    When `callback_url` is given, a background function also gets a third
    companion request, "{name} - Redeliver Webhook", a ready-to-send POST
    to {{base_url}}/tasks/{{"{name}_task_id"}}/redeliver-webhook -- the
    real server-side recourse (redeliver_task_webhook, generator/
    api_generator.py) for when the automatic delivery this collection just
    demonstrated never arrives (a receiver that was down, a signature
    mismatch, ...). Reuses the exact same "{name}_task_id" variable the
    submission request's own test script already captures, so it's usable
    the moment that request has run once, with no separate capture step of
    its own. Unlike "{name} - Task Status" (always added for a background
    function, callback_url or not -- polling is useful regardless of
    whether a webhook was ever requested), this request is only added
    alongside callback_url itself: redelivering a webhook that was never
    requested in the first place isn't a real scenario -- the generated
    server's own endpoint rejects it with 400 (see redeliver_task_webhook's
    "was not submitted with a callback_url" check) -- so a collection with
    no callback_url would only be offering a request guaranteed to fail.

    Every background function also gets a "{name} - Retry" companion
    request, always -- unlike "{name} - Redeliver Webhook" above, this has
    no callback_url precondition, since POST /tasks/{{task_id}}/retry
    (retry_task, generator/api_generator.py) actually re-executes the
    underlying function itself rather than resending an already-recorded
    outcome, and that's just as meaningful for a task that was never
    submitted with a callback_url at all. Placed right after "{name} -
    Task Status" (before "{name} - Redeliver Webhook", when present) --
    checking whether a task failed is the natural step before deciding to
    retry it. Reuses the same "{name}_task_id" variable every other
    companion request here already does, with no capture step of its own.

    A function marked "# notebook-to-api: deprecated" (see
    resolve_deprecation, generator/api_generator.py) gets its own request
    item's "name" prefixed "[DEPRECATED]" (visible directly in Postman's
    own sidebar, unlike a description a caller has to open the request to
    see) and a "**Deprecated.**" notice (with its own reason, when given)
    prepended to that request's own "description" -- ahead of a
    background function's own webhook/polling description above, never
    replacing it. The identical gap generate_curl_commands' own matching
    addition closes for a caller previewing a curl command instead.

    Returns a plain dict -- a valid Postman Collection v2.1.0 document
    once json.dump-ed -- rather than writing a file itself, the same
    "return data, let the caller decide where it goes" split
    inspect_notebook_data/generate_curl_commands already follow. Used by
    both `export-postman` (writes it to a local file) and POST
    /api/postman-preview (returns it directly as the response body).
    """
    if api_key is None:
        api_key = DEFAULT_DEV_API_KEY

    if callback_url is not None and urlsplit(callback_url).scheme not in ("http", "https"):
        raise ValueError("callback_url must be an http:// or https:// URL")

    data = inspect_notebook_data(notebook_path)

    functions = _filter_functions_by_name(data["functions"], only, exclude)

    reserved_names = set(data["reserved_name_conflicts"])

    # Read off data["endpoints"] (already resolved, "# notebook-to-api:
    # background"/"# notebook-to-api: sync" directives included) rather
    # than re-deriving "is this background" from scratch a second time --
    # see print_compile_summary's own identical fix above.
    is_async_by_path = {
        endpoint["path"]: endpoint["is_async"] for endpoint in data["endpoints"]
    }
    # Same "# notebook-to-api: deprecated" signal generate_curl_commands'
    # own identical addition surfaces -- see its docstring for the full
    # gap this closes.
    is_deprecated_by_path = {
        endpoint["path"]: endpoint["deprecated"] for endpoint in data["endpoints"]
    }
    deprecated_functions = data["deprecated_functions"]

    base_url = f"http://{host}:{port}"

    collection_variables = [
        {"key": "base_url", "value": base_url},
        {"key": "api_key", "value": api_key},
    ]

    if callback_url:
        collection_variables.append({"key": "callback_url", "value": callback_url})

    items = []
    # Parallel to `items`: the OpenAPI tag of the endpoint each request
    # belongs to, for group_by_tag below. Filled for the previous function
    # at the top of each iteration (and once after the loop), so every
    # request a function adds -- including its task-status/wait companions
    # -- lands in that function's folder.
    item_tags = []
    tag_by_path = {endpoint["path"]: endpoint.get("tag") for endpoint in data["endpoints"]}
    current_tag = None

    for func in functions:

        item_tags.extend([current_tag] * (len(items) - len(item_tags)))
        name = func["name"]
        current_tag = tag_by_path.get(f"/{name}") or "General"

        if name in reserved_names:
            continue

        payload = func.get("example_payload", {})

        request = {
            "method": "POST",
            "header": [
                {"key": "Content-Type", "value": "application/json"},
                {"key": "X-API-Key", "value": "{{api_key}}"},
            ],
            "url": {
                "raw": "{{base_url}}/" + name,
                "host": ["{{base_url}}"],
                "path": [name],
            },
            "body": {
                "mode": "raw",
                "raw": json.dumps(payload, indent=2),
                "options": {"raw": {"language": "json"}},
            },
        }

        item = {"name": name, "request": request}

        def _apply_deprecation_notice():
            # Same "# notebook-to-api: deprecated" signal
            # generate_curl_commands' own identical addition surfaces
            # -- see its docstring for the full gap this closes.
            # Called right before this function's own request is
            # appended to `items`, after every branch above has
            # already finished setting/overwriting request["description"]
            # itself, so this always has the final say.
            if not is_deprecated_by_path.get(f"/{name}"):
                return
            reason = deprecated_functions.get(name)
            notice = "**Deprecated.**" + (f" {reason}" if reason else "")
            existing = request.get("description")
            request["description"] = (
                f"{notice}\n\n{existing}" if existing else notice
            )
            item["name"] = f"[DEPRECATED] {name}"


        if is_async_by_path.get(f"/{name}"):

            task_id_var = f"{name}_task_id"
            collection_variables.append({"key": task_id_var, "value": ""})

            if callback_url:

                request["url"]["raw"] += "?callback_url={{callback_url}}"
                request["url"]["query"] = [
                    {"key": "callback_url", "value": "{{callback_url}}"}
                ]

                request["description"] = (
                    'This POST immediately returns {"task_id": ...}, and '
                    "also delivers the finished result to "
                    "{{callback_url}} via a signed webhook once the task "
                    f'completes -- the paired "{name} - Task Status" '
                    f"request below (its own {{{{{task_id_var}}}}} is "
                    "captured automatically from this response) still "
                    "works too, for a caller that wants the result "
                    "sooner or the webhook delivery fails."
                )

            else:
                request["description"] = (
                    'This POST only returns {"task_id": ...} immediately -- '
                    f'run the paired "{name} - Task Status" request below '
                    f"(its own {{{{{task_id_var}}}}} is captured automatically "
                    "from this response) to see the actual result."
                )

            item["event"] = [{
                "listen": "test",
                "script": {
                    "type": "text/javascript",
                    "exec": [
                        "if (pm.response.code === 200) {",
                        "    const body = pm.response.json();",
                        "    if (body.task_id) {",
                        (
                            f'        pm.collectionVariables.set('
                            f'"{task_id_var}", body.task_id);'
                        ),
                        "    }",
                        "}",
                    ],
                },
            }]

            _apply_deprecation_notice()
            items.append(item)
            items.append({
                "name": f"{name} - Task Status",
                "request": {
                    "method": "GET",
                    "header": [{"key": "X-API-Key", "value": "{{api_key}}"}],
                    "url": {
                        "raw": "{{base_url}}/tasks/{{" + task_id_var + "}}",
                        "host": ["{{base_url}}"],
                        "path": ["tasks", "{{" + task_id_var + "}}"],
                    },
                },
            })
            items.append({
                "name": f"{name} - Retry",
                "request": {
                    "method": "POST",
                    "header": [{"key": "X-API-Key", "value": "{{api_key}}"}],
                    "url": {
                        "raw": (
                            "{{base_url}}/tasks/{{" + task_id_var + "}}/retry"
                        ),
                        "host": ["{{base_url}}"],
                        "path": ["tasks", "{{" + task_id_var + "}}", "retry"],
                    },
                    "description": (
                        f'Re-runs "{name}"\'s own underlying function with '
                        "its original inputs, under a brand-new task_id -- "
                        f'use this if "{name} - Task Status" above shows '
                        '"failed". Requires '
                        f"{{{{{task_id_var}}}}} to already be captured by "
                        f'running "{name}" above at least once. Unlike '
                        f'"{name} - Task Status", not tied to '
                        "callback_url -- a task can be retried whether or "
                        "not it was ever submitted with one."
                    ),
                },
            })

            if callback_url:
                items.append({
                    "name": f"{name} - Redeliver Webhook",
                    "request": {
                        "method": "POST",
                        "header": [{"key": "X-API-Key", "value": "{{api_key}}"}],
                        "url": {
                            "raw": (
                                "{{base_url}}/tasks/{{" + task_id_var
                                + "}}/redeliver-webhook"
                            ),
                            "host": ["{{base_url}}"],
                            "path": [
                                "tasks", "{{" + task_id_var + "}}",
                                "redeliver-webhook",
                            ],
                        },
                        "description": (
                            f'Manually retrigger delivery of "{name}"\'s '
                            "own already-recorded result/error to "
                            "{{callback_url}} -- use this if the automatic "
                            "webhook delivery above never arrived. "
                            f"Requires {{{{{task_id_var}}}}} to already be "
                            f'captured by running "{name}" above at least '
                            "once, and the task to have already left "
                            f'"processing" (see "{name} - Task Status").'
                        ),
                    },
                })

        else:
            _apply_deprecation_notice()
            items.append(item)

    item_tags.extend([current_tag] * (len(items) - len(item_tags)))
    # group_by_tag: one Postman folder per OpenAPI tag (the same grouping
    # Swagger UI and the generated README use), folders sorted by name and
    # requests kept in their original order inside each. Off by default,
    # so existing collections keep their flat shape.
    if group_by_tag and items:
        folders = {}
        for tag, item in zip(item_tags, items):
            folders.setdefault(tag, []).append(item)
        items = [{"name": tag, "item": folders[tag]} for tag in sorted(folders)]

    return {
        "info": {
            "name": collection_name or Path(notebook_path).stem,
            "schema": (
                "https://schema.getpostman.com/json/collection/v2.1.0/"
                "collection.json"
            ),
        },
        "variable": collection_variables,
        # Collection-level, so it runs after every request in the
        # collection (Postman and Newman alike): the compiled app marks
        # each response from a deprecated endpoint with Deprecation /
        # X-Deprecation-Reason / Sunset headers, and previously nothing
        # in this collection looked at them -- the per-request
        # "[DEPRECATED]" name only reflects deprecations known when the
        # collection was generated, not ones added to the app since. A
        # passing, clearly-named pm.test makes it show up in Postman's
        # own Test Results and in a `newman run` report without failing
        # the run; console.warn puts it in the Postman console too.
        "event": [{
            "listen": "test",
            "script": {
                "type": "text/javascript",
                "exec": _POSTMAN_DEPRECATION_CHECK_SCRIPT,
            },
        }],
        "item": items,
    }
