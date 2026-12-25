from fastapi import APIRouter, UploadFile, File, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse
from fastapi.testclient import TestClient
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import List
from urllib.parse import urljoin, urlsplit
import asyncio
import contextlib
import csv
import functools
import base64
import hashlib
import importlib
import io
import ipaddress
import unicodedata
import json
import os
import logging
import re
import types
import signal
import posixpath
import shutil
import stat
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile

import httpx

# ValidationError is the exception nbformat raises for a syntactically
# valid JSON file that is nonetheless missing required notebook keys
# (e.g. no "cells"). It's distinct from nbformat.reader.NotJSONError
# (already a ValueError subclass) and needs to be named explicitly to be
# treated as a 400 (the notebook itself is malformed, not a server bug),
# same as the CLI already does for the identical failure mode (see
# CLI_USER_FACING_ERRORS in cli.py).
from nbformat import ValidationError as NotebookValidationError

from backend.runtime.destination_guard import ip_is_unsafe as _import_ip_is_unsafe
from backend import auth_metrics
from backend import compile_cancellation
from backend.compiler import (
    import_validation,
    resolving_versions,
    unpinned_requirements,
    notebook_failure_location,
    _extract_rate_limit_overrides,
    _extract_timeout_overrides,
    _extract_cache_overrides,
    _find_notebook_env_vars,
    _extract_tag_overrides,
    COMPILE_LOCK,
    COMPILE_METADATA_FILENAME,
    NOTEBOOK_TO_API_VERSION,
    _drop_private_functions,
    _extract_background_overrides,
    _extract_deprecated_functions,
    _extract_excluded_imports,
    _extract_explicit_apt_packages,
    hub_model_ids,
    language_data_packages,
    torch_weight_prefetches,
    _extract_explicit_requirements,
    _filter_functions_by_name,
    _generated_files_sha256,
    compile_notebook,
    compiling_python_version,
    extract_third_party_imports,
    hash_notebook_file,
    package_name_for_output_dir,
    resolve_requirements,
    update_compile_metadata_source_notebook,
    write_runtime_module,
)
from backend.generator.api_generator import (
    GENERATED_APP_ENV_VARS,
    _deprecation_sunset_date,
    ReservedFunctionNameError,
    generate_fastapi_code,
)
from backend.generator.docker_generator import (
    smoke_test_readiness_failure,
    smoke_test_run_command,
    default_image_tag,
    dockerfile_content,
    dockerignore_content,
    docker_compose_content,
    env_example_content,
    readme_content,
)
from backend.generator.kubernetes_generator import (
    generate_kubernetes_manifest,
    default_k8s_image,
    kubernetes_manifest_content,
)
from backend.inspector import (
    startup_warning_lines,
    apply_drop_past_sunset,
    apply_tag_selection,
    past_sunset_functions,
    EXCLUDED_GENERATED_DIR_NAMES,
    EXCLUDED_GENERATED_FILE_NAMES,
    is_secret_bearing_file,
    _extract_notebook_functions,
    classify_notebook_diff,
    diff_notebook_functions,
    diff_notebook_source,
    generate_curl_commands,
    generate_postman_collection,
    inspect_notebook_data,
    list_generated_files,
)
from backend.parser.ast_parser import (
    deduplicate_functions_by_name,
    extract_functions_from_code,
    is_parseable_python,
)
from backend.notebook_location import describe_position, notebook_position
from backend.parser.notebook_parser import (
    extract_code_cells,
    load_notebook,
)

# Endpoints below that operate on the compiled app (export-openapi,
# export-sdk) mirror /api/compile in always targeting this fixed directory
# rather than accepting a client-supplied path: export_openapi_schema
# dynamically imports "<package_name>.app" to read its live OpenAPI schema,
# so letting a network caller pick an arbitrary package/directory to import
# would be a far bigger trust boundary than the CLI's --app-dir (a local,
# already-trusted operator flag).
#
# Configurable via NOTEBOOK_API_GENERATED_DIR, matching the app's existing
# NOTEBOOK_API_* env-var convention (see MAX_UPLOAD_BYTES and
# DEPLOY_SUBPROCESS_TIMEOUT_SECONDS below), rather than being permanently
# fixed to "generated" with no way for an operator to point the dashboard
# API at a different output directory (e.g. to avoid colliding with a
# `compile --output` a developer already runs by hand alongside it).
GENERATED_DIR = os.getenv("NOTEBOOK_API_GENERATED_DIR", "generated")

# A malformed notebook file (invalid JSON, or valid JSON missing required
# notebook keys) is a problem with the client-supplied content, not this
# server. POST /api/inspect and POST /api/compile each validate with a
# dedicated load_notebook() call before doing anything else -- mirroring
# the same pattern upload_notebook already uses below to validate an
# upload -- so this can be caught precisely at that one call and reported
# as a 400 the caller can act on (re-upload a valid notebook), not a 500,
# which previously made a bad file look like a server-side bug. The same
# distinction ReservedFunctionNameError already gets in POST /api/compile
# for a different failure mode; this closes the identical gap for the
# earlier, more fundamental one. NotJSONError (invalid JSON) is already a
# ValueError subclass; NotebookValidationError (valid JSON, missing
# required notebook keys) is named explicitly since it isn't.
MALFORMED_NOTEBOOK_ERRORS = (NotebookValidationError, ValueError)

router = APIRouter(
    prefix="/api",
    tags=["dashboard"]
)

# Every route below except upload_notebook and upload_notebooks_batch
# (which genuinely await UploadFile.read, via _save_uploaded_notebook) is
# declared as a plain `def`, not `async def`. FastAPI
# only runs `async def` path operations directly on the single asyncio
# event loop; every one of these does purely synchronous, blocking work
# (file I/O, subprocess.run for `docker build`/`docker push` -- up to
# DEPLOY_SUBPROCESS_TIMEOUT_SECONDS, 600s by default -- and
# compile_notebook's own file writes and per-dependency
# importlib.metadata.version() lookups) with no `await` anywhere in it.
# Declared `async def` with no `await`, a handler never yields control
# back to the loop for its entire duration, so it doesn't just block the
# one client that made that request -- it blocks *every* concurrent
# request this server is handling, including an unrelated GET
# /api/health from a completely different caller, for as long as it
# runs. Confirmed against a real (non-TestClient) uvicorn server: an
# async def endpoint blocking for 1.5s with no await delayed a
# concurrent request to a trivial endpoint by the same 1.5s; the
# identical blocking call in a plain def endpoint (which FastAPI runs in
# its worker threadpool instead) added under 2ms. Plain `def` path
# operations behave identically to `async def` ones in every other way
# (dependency injection, HTTPException, returning a FileResponse/
# StreamingResponse, ...), so this changes nothing about how any of these
# already-synchronous handlers work -- only how FastAPI schedules them.

# Configurable via NOTEBOOK_API_UPLOAD_DIR, matching this exact same
# NOTEBOOK_API_* env-var convention GENERATED_DIR above already
# establishes for its own sibling directory -- rather than being
# permanently fixed to "uploads" with no way for an operator to point the
# dashboard at a different uploads directory (e.g. a mounted persistent
# volume in a container, or to avoid colliding with an "uploads"
# directory something else on the same host already uses). Read once at
# import time, same as GENERATED_DIR: unlike GENERATED_DIR's directory
# (created fresh on every compile_notebook_to_api call, wherever it
# currently points), UPLOAD_DIR's directory is only ever created here,
# eagerly, so this env var must be set before the process starts for it
# to take effect -- setting it afterward, or monkeypatching this module's
# UPLOAD_DIR attribute in-process, changes where uploads are written but
# not this one-time directory creation.
UPLOAD_DIR = os.getenv("NOTEBOOK_API_UPLOAD_DIR", "uploads")

# Read once, at import time -- the same "this dashboard process' own
# moment of birth" this module is first imported (i.e. process startup,
# not whenever a request happens to arrive) that every *generated* app's
# own START_TIME (backend/generator/api_generator.py) already captures
# identically, for the identical reason: GET /api/metrics/prometheus
# below reports how long *this* process has been running, not how long
# any individual request took.
_DASHBOARD_START_TIME = time.time()

# Confirmed catastrophic if left unchecked: NOTEBOOK_API_UPLOAD_DIR and
# NOTEBOOK_API_GENERATED_DIR are each read independently above, with
# nothing stopping an operator from -- accidentally or otherwise --
# configuring them to the same directory, or one nested inside the
# other. Reproduced live: pointing both at the same path, uploading a
# notebook, compiling it, then calling DELETE /api/generated -- whose own
# docstring says it "resets the dashboard's compiled-app state back to
# nothing compiled yet" via shutil.rmtree(GENERATED_DIR) -- permanently
# destroyed the uploaded notebook right along with it: the whole shared
# directory vanished outright, not just the compiled output, with no way
# to recover it. The identical destructive potential applies to
# GENERATED_DIR nested inside UPLOAD_DIR (that same rmtree call would
# still remove real uploaded notebooks sitting under it) and UPLOAD_DIR
# nested inside GENERATED_DIR (the reverse -- a recompile's own
# clear_stale_export_artifacts, backend/compiler.py, or a future
# GENERATED_DIR-wide write could just as easily reach into it). Rejected
# outright at import time instead of silently running with it, the same
# "fail fast on a configuration this dangerous" precedent
# allowed_origins()'s own wildcard-CORS-origin rejection already sets
# (backend/dashboard.py) -- by the time a request has arrived to trigger
# the actual data loss, it's too late to warn about it.
_upload_dir_resolved = Path(UPLOAD_DIR).resolve()
_generated_dir_resolved = Path(GENERATED_DIR).resolve()

if (
    _upload_dir_resolved == _generated_dir_resolved
    or _upload_dir_resolved in _generated_dir_resolved.parents
    or _generated_dir_resolved in _upload_dir_resolved.parents
):
    raise ValueError(
        f"NOTEBOOK_API_UPLOAD_DIR ({UPLOAD_DIR!r}) and "
        f"NOTEBOOK_API_GENERATED_DIR ({GENERATED_DIR!r}) must not be the "
        "same directory, or nested inside each other -- DELETE "
        "/api/generated removes GENERATED_DIR (and everything under it) "
        "outright, which would destroy uploaded notebooks too if the two "
        "overlap. Configure them to point at two separate, non-nested "
        "directories."
    )

os.makedirs(
    UPLOAD_DIR,
    exist_ok=True
)

# Matches the app's existing NOTEBOOK_API_* env-var convention (see
# allowed_origins() in backend/dashboard.py and TASK_TTL_SECONDS in
# api_generator.py) rather than hardcoding a fixed limit. Without this,
# /api/upload accepted a file of any size onto disk before anything ever
# tried to parse it.
MAX_UPLOAD_BYTES = int(
    os.getenv("NOTEBOOK_API_MAX_UPLOAD_BYTES", str(10 * 1024 * 1024))
)
_UPLOAD_CHUNK_BYTES = 1024 * 1024

# Same NOTEBOOK_API_* convention as DEPLOY_SUBPROCESS_TIMEOUT_SECONDS
# below. POST /api/notebooks/import-url's own outbound fetch (see
# _download_url_for_import below) has nothing else bounding how long a
# slow or deliberately stalled remote server can hold this request open.
URL_IMPORT_TIMEOUT_SECONDS = float(
    os.getenv("NOTEBOOK_API_URL_IMPORT_TIMEOUT_SECONDS", "30")
)

# URL_IMPORT_TIMEOUT_SECONDS bounds each connect/read/write on its own, so a
# server that sends a byte just before every read timeout could keep one
# import open for as long as it likes. These bound the whole operation by the
# wall clock: one URL (every redirect hop and the full body together), and one
# POST /api/notebooks/import-url-batch request across all of its entries.
URL_IMPORT_TOTAL_SECONDS = float(
    os.getenv("NOTEBOOK_API_URL_IMPORT_TOTAL_SECONDS", "120")
)
URL_IMPORT_BATCH_TOTAL_SECONDS = float(
    os.getenv("NOTEBOOK_API_URL_IMPORT_BATCH_TOTAL_SECONDS", "600")
)

# How many redirect hops POST /api/notebooks/import-url will follow
# before giving up -- not independently configurable via its own
# NOTEBOOK_API_* env var (unlike the limits above): this bounds a fixed
# implementation detail (avoiding an unbounded/looping redirect chain),
# not a real per-deployment tradeoff an operator would ever need to
# tune.
_URL_IMPORT_MAX_REDIRECTS = 5

# Bounds POST /api/notebooks/import-url's own optional "headers" (see
# _download_url_for_import below) -- a caller importing from a private
# GitHub raw URL, or an internal artifact server behind its own API key,
# has no way to authenticate that fetch at all without this, short of the
# same two-step "download it yourself, then POST /api/upload it" round
# trip that endpoint's own docstring already says this feature exists to
# avoid. Bounded (count and per-value length) the same way every other
# client-supplied collection/string in this file already is (see
# _MAX_TAGS_PER_NOTEBOOK/_MAX_TAG_LENGTH below) -- an unbounded header
# dict could otherwise be used to build an outsized outbound request with
# no real caller-facing purpose.
_MAX_IMPORT_URL_HEADERS = 20
_MAX_IMPORT_URL_HEADER_LENGTH = 4096

# Same NOTEBOOK_API_* convention as MAX_UPLOAD_BYTES above. Without this,
# POST /api/upload/batch (see upload_notebooks_batch below) accepted a
# multipart request with any number of files at all -- a single request
# could try to stream, validate, and write an unbounded number of
# notebooks, each up to MAX_UPLOAD_BYTES on its own, tying up a worker
# thread for as long as that takes with nothing to cap the total.
MAX_BATCH_UPLOAD_FILES = int(
    os.getenv("NOTEBOOK_API_MAX_BATCH_UPLOAD_FILES", "50")
)


def _validate_batch_entry_count(items, noun="entries"):
    """Reject a batch request naming more than MAX_BATCH_UPLOAD_FILES
    `items` at once.

    POST /api/upload/batch and POST /api/notebooks/import already cap how
    many files a single request can act on, for exactly the reason
    MAX_BATCH_UPLOAD_FILES's own comment above gives -- an unbounded
    count "ties up a worker thread for as long as that takes with
    nothing to cap the total". Every other list-taking batch endpoint in
    this file (POST /api/tags/{tag}/apply, POST /api/tags/{tag}/remove,
    POST /api/notebooks/delete-batch, POST /api/notebooks/info-batch,
    POST /api/notebooks/{filename}/copy-batch, POST
    /api/notebooks/copy-batch, POST /api/notebooks/rename-batch, POST
    /api/notebooks/tags-batch, POST /api/notebooks/description-batch,
    POST /api/notebooks/{filename}/versions/delete-batch, POST
    /api/notebooks/versions/restore-batch, POST
    /api/notebooks/{filename}/versions/note-batch, and POST
    /api/notebooks/duplicates/resolve's own "keep" object) had no
    equivalent cap at all:
    a single request naming an arbitrarily large "filenames"/"entries"/
    "version_ids" list could hold a per-destination lock (see
    _rename_lock_for/_version_lock_for) or perform a per-entry filesystem
    operation for an unbounded amount of time, with nothing here to
    refuse it up front the way the two upload-side endpoints already do.

    Reuses the identical MAX_BATCH_UPLOAD_FILES limit (and its own
    NOTEBOOK_API_MAX_BATCH_UPLOAD_FILES env var) rather than a second,
    independently-configurable constant -- one dashboard-wide "how big
    can a single batch request be" knob, applied uniformly regardless of
    which resource the batch happens to act on.

    `noun` only changes the error message's own wording (e.g.
    "filenames"/"entries"/"version_ids", matching whichever field name
    that endpoint's own "must be a non-empty list" 400 already names) --
    it has no effect on the check itself.
    """
    if len(items) > MAX_BATCH_UPLOAD_FILES:

        raise HTTPException(
            status_code=400,
            detail=(
                f"A batch request accepts at most {MAX_BATCH_UPLOAD_FILES} "
                f"{noun} at once (got {len(items)})."
            )
        )

# Same NOTEBOOK_API_* convention as MAX_UPLOAD_BYTES above, rather than the
# fixed 600s every `docker build`/`docker push` call in /api/deploy
# previously hardcoded -- some deploy environments legitimately need
# longer (a slow/cold image layer cache) or want it clamped shorter (fail
# fast in CI) than a one-size-fits-all default allows.
DEPLOY_SUBPROCESS_TIMEOUT_SECONDS = int(
    os.getenv("NOTEBOOK_API_DEPLOY_TIMEOUT_SECONDS", "600")
)

# How long POST /api/deploy's own optional "smoke_test" (see
# _run_deploy_smoke_test below) waits for the just-built image's own
# container to start responding to GET /health before giving up. Same
# NOTEBOOK_API_* convention as DEPLOY_SUBPROCESS_TIMEOUT_SECONDS above,
# independently configurable since a slow-starting app (heavy imports at
# module load time, a large model loaded eagerly) legitimately needs
# longer than a fast one to become ready.
DEPLOY_SMOKE_TEST_TIMEOUT_SECONDS = float(
    os.getenv("NOTEBOOK_API_DEPLOY_SMOKE_TEST_TIMEOUT_SECONDS", "30")
)
_DEPLOY_SMOKE_TEST_POLL_INTERVAL_SECONDS = 0.5

# Same NOTEBOOK_API_* convention as MAX_NOTEBOOK_VERSIONS below. Without a
# cap, a dashboard's own deploy history (see _append_deploy_history_entry
# below) would grow by one entry every single POST /api/deploy, forever,
# for the lifetime of the dashboard process.
MAX_DEPLOY_HISTORY_ENTRIES = int(
    os.getenv("NOTEBOOK_API_MAX_DEPLOY_HISTORY_ENTRIES", "50")
)

# The archive of rollback targets that aged out of the live history is bounded too: past this many records the oldest go.
MAX_DEPLOY_ARCHIVE_ENTRIES = int(os.getenv("NOTEBOOK_API_MAX_DEPLOY_ARCHIVE_ENTRIES", "1000"))

# Same NOTEBOOK_API_* convention as MAX_DEPLOY_HISTORY_ENTRIES above, for
# this dashboard's own compile history (see _append_compile_history_entry
# below) instead of its deploy history.
MAX_COMPILE_HISTORY_ENTRIES = int(
    os.getenv("NOTEBOOK_API_MAX_COMPILE_HISTORY_ENTRIES", "50")
)

# Same NOTEBOOK_API_* convention as MAX_UPLOAD_BYTES/DEPLOY_SUBPROCESS_
# TIMEOUT_SECONDS above. upload_notebook's own hidden ".<name>.<uuid>.part"
# temp files (see temp_path below) are already cleaned up on every error
# path it can reach on its own -- but a hard process crash or restart
# (OOM kill, a container recreated mid-deploy, ...) between that file
# being created and the request finishing skips every one of those,
# leaving it behind permanently. Nothing else in this codebase ever
# looked at UPLOAD_DIR for a leftover ".part" file again: it doesn't end
# in ".ipynb", so GET /api/notebooks never lists it, and there was no
# admin endpoint or startup sweep to find or remove it either -- on a
# long-running dashboard seeing occasional upload failures (a flaky
# client connection, a repeatedly-retried oversized file, ...), these
# accumulate invisibly and consume disk space forever with no way to
# reclaim it short of an operator manually finding and deleting hidden
# dot-files on the server's filesystem by hand.
STALE_UPLOAD_TEMP_FILE_SECONDS = int(
    os.getenv("NOTEBOOK_API_STALE_UPLOAD_TEMP_FILE_SECONDS", str(60 * 60))
)


def _stale_upload_temp_file_entries(older_than_seconds):
    """Yield (path, size_bytes, age_seconds) for every "*.part" temp file
    directly inside UPLOAD_DIR whose last modification is older than
    `older_than_seconds`.

    Shared scan logic behind both _cleanup_stale_upload_temp_files below
    (the opportunistic, silent sweep run at the start of every upload)
    and DELETE /api/upload/temp-files (an operator-triggered sweep that
    also reports what it found/removed) -- both need the identical
    age-gated ".part" scan, just with different thresholds and different
    things done with the result.

    Best-effort on stat(): a temp file that vanishes between iterdir()
    listing it and this reading its size/mtime (e.g. its own upload
    finished and swapped it into place in the meantime) is silently
    skipped, not an error.
    """
    upload_root = Path(UPLOAD_DIR)

    if not upload_root.is_dir():
        return

    now = datetime.now(timezone.utc).timestamp()

    for entry in sorted(upload_root.iterdir()):

        if not entry.is_file() or not entry.name.endswith(".part"):
            continue

        try:
            stat_result = entry.stat()
        except OSError:
            continue

        age_seconds = now - stat_result.st_mtime

        if age_seconds > older_than_seconds:
            yield entry, stat_result.st_size, age_seconds


def _cleanup_stale_upload_temp_files():
    """Remove any "*.part" temp file directly inside UPLOAD_DIR whose
    last modification is older than STALE_UPLOAD_TEMP_FILE_SECONDS.

    Called opportunistically at the start of every upload (see
    upload_notebook below) rather than via a separate background thread
    or scheduler -- this codebase has no such machinery for the core
    notebook-to-API path, and a periodic sweep would need one just for
    this. Piggybacking on the one code path that already creates these
    files self-heals the leak without adding a new moving part: as long
    as uploads keep happening at all, old orphaned temp files never
    survive longer than STALE_UPLOAD_TEMP_FILE_SECONDS past the next one.

    Age-gated (not "every .part file, always") specifically so this never
    races an upload that is itself still genuinely streaming -- a large,
    slow, or merely in-flight upload's own temp file is younger than the
    threshold and is left alone.

    Best-effort: a temp file that's already gone by the time this tries
    to remove it (e.g. its own upload finished and swapped it into place
    in the meantime) is not an error.

    This piggybacked sweep only ever runs as a side effect of a new
    upload arriving -- see DELETE /api/upload/temp-files below for the
    gap that leaves open when uploads themselves stop happening.
    """
    for entry, _size_bytes, _age_seconds in _stale_upload_temp_file_entries(
        STALE_UPLOAD_TEMP_FILE_SECONDS
    ):
        entry.unlink(missing_ok=True)


def _resolve_path_within(root_dir: str, name: str, dir_label: str) -> Path:
    """Resolve `name` against `root_dir`, rejecting anything that would
    escape it.

    `name` comes straight from client input (an uploaded/generated file's
    name, from a URL path segment or a JSON body field). Both
    os.path.join and pathlib's `/` operator discard the left-hand side
    entirely when the right-hand side is absolute (`Path("uploads") /
    "/etc/passwd" == Path("/etc/passwd")`), and plain `../` segments
    escape just as easily. Without this check, a client-controlled name
    can read or write arbitrary files outside `root_dir`. Shared by
    resolve_upload_path (UPLOAD_DIR) and resolve_generated_path
    (GENERATED_DIR) below, so both stay protected identically instead of
    the check drifting between the two call sites.

    The `isinstance` check below matters on its own, separately from the
    traversal check: `name` reaches resolve_upload_path as a raw JSON
    body field (POST /api/inspect and /api/compile's "notebook_path"),
    not a Pydantic-validated string, so a caller can send *any* JSON
    type there -- a number, a list, a bool. Confirmed exploitable before
    this check existed: `Path(123)` raises a bare TypeError, not
    something any of this project's callers ever caught, so
    `{"notebook_path": 123}` crashed the request with an unhandled 500
    instead of the same clean, actionable 400 a malformed *string* path
    already got.

    The embedded-null-byte check is a separate, later fix, for the same
    reason: `Path(name).is_absolute()` above doesn't raise for a name
    like "nb\x00.ipynb" -- a null byte isn't special to pathlib's own
    parsing -- but the `.resolve()` call further down eventually hands it
    to the underlying os.path.realpath/lstat syscalls, which do reject
    it, as a bare ValueError ("embedded null character in path").
    Confirmed exploitable before this check existed, across every route
    that calls through here (POST /api/inspect, POST /api/compile, GET/
    DELETE/PATCH /api/notebooks/{filename}, GET
    /api/generated/{filename}): a name or new_filename containing "\x00"
    crashed the request with an unhandled 500, the exact same failure
    mode the isinstance check above already closed for a non-string
    "notebook_path" -- just reached through a valid *string* this time,
    so that check alone didn't catch it.
    """

    if (
        not isinstance(name, str)
        or not name
        or "\x00" in name
        or Path(name).is_absolute()
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid path: must be a relative filename within the {dir_label} directory"
        )

    resolved_root = Path(root_dir).resolve()
    candidate = (resolved_root / name).resolve()

    try:
        candidate.relative_to(resolved_root)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid path: must stay within the {dir_label} directory"
        )

    return candidate


MAX_UPLOAD_FILENAME_BYTES = 200


def resolve_upload_path(name: str) -> Path:
    """Resolve `name` against UPLOAD_DIR, rejecting anything that would
    escape it -- and, unlike resolve_generated_path below, anything that
    isn't a single flat filename directly inside it.

    Without the escape check, /upload allows writing arbitrary files
    outside UPLOAD_DIR, and /inspect and /compile allow reading them
    (confirmed: both were exploitable before that check existed).

    The flat-filename check is a separate, later fix: `name` staying
    within UPLOAD_DIR doesn't mean it has no directory component of its
    own -- confirmed exploitable: POST /api/upload with
    file.filename="subdir/nb.ipynb" passed the escape check fine (it
    never leaves UPLOAD_DIR) but crashed with an unhandled
    FileNotFoundError from upload_notebook's own os.replace(temp_path,
    file_path) call, an uncaught 500 instead of the same clean 400 every
    other malformed-input case in this file already gets, since nothing
    ever creates the intermediate "subdir/" directory. Even granting that
    directory existed, every other route that operates on an uploaded
    notebook by name already assumes a flat, single-segment filename --
    list_notebooks only ever walks UPLOAD_DIR's top level
    (Path.iterdir(), not rglob), and get_notebook/delete_notebook's
    "{filename}" route parameter can't be reached with a literal '/' in
    it through normal routing -- so a notebook tucked into a subdirectory
    would have been permanently invisible to every one of them, reachable
    only by whoever remembered the exact nested notebook_path they'd
    typed into /api/compile or /api/inspect's JSON body (which, unlike a
    URL path segment, has no such routing restriction).
    """
    if isinstance(name, str) and name and os.path.basename(name) != name:
        raise HTTPException(
            status_code=400,
            detail=(
                "Invalid path: must be a single filename within the "
                "uploads directory, not a nested path"
            )
        )

    # Filesystems cap one name at 255 bytes (NAME_MAX); upload_notebook also
    # derives a temp name and version-history names from this one, so a name
    # near that cap raised OSError("File name too long") from the write --
    # a bare 500 instead of the 400 every other malformed name gets.
    if isinstance(name, str) and len(name.encode("utf-8", "surrogatepass")) > MAX_UPLOAD_FILENAME_BYTES:
        raise HTTPException(
            status_code=400,
            detail=(
                "Invalid filename: must be at most "
                f"{MAX_UPLOAD_FILENAME_BYTES} bytes long"
            )
        )

    return _resolve_path_within(UPLOAD_DIR, name, "uploads")


_WINDOWS_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
)
_WINDOWS_INVALID_CHARACTERS = '<>:"|?*'


def validate_new_notebook_filename(name):
    """Reject a name that must never be *created*: backslashes (a path separator on Windows hosts),
    control characters, characters Windows forbids, Windows device names, dot-only or space/dot-
    terminated stems, and anything but a .ipynb extension. Names already stored are still readable,
    renamable and deletable -- only creating one (upload, import, rename, copy) is checked."""
    if not isinstance(name, str) or not name:
        raise HTTPException(status_code=400, detail="Invalid filename: a notebook name is required")
    problems = []
    if "\\" in name:
        problems.append("a backslash")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        problems.append("a control character")
    # Bidi overrides (U+202E), zero-width and other invisible format characters let one name
    # display as another ("evil\u202egpj.ipynb" reads "evilbpyni.jpg"-style), and line/paragraph
    # separators break listings; none belongs in a notebook filename.
    if any(unicodedata.category(ch) in ("Cf", "Zl", "Zp", "Cc") and ord(ch) >= 128 for ch in name):
        problems.append("an invisible or direction-control Unicode character")
    if any(unicodedata.category(ch) == "Zs" and ch != " " for ch in name):
        problems.append("a non-ASCII space character (no-break and ideographic spaces look like a plain space)")
    if name != name.strip():
        problems.append("leading or trailing whitespace")
    bad = sorted({ch for ch in name if ch in _WINDOWS_INVALID_CHARACTERS})
    if bad:
        problems.append("the character(s) " + " ".join(bad))
    stem = name[:-len(".ipynb")] if name.endswith(".ipynb") else name
    if not name.endswith(".ipynb"):
        problems.append("an extension other than .ipynb")
    if not stem or set(stem) <= {"."} or stem != stem.rstrip(" ."):
        problems.append("an empty stem, or one that is only dots or ends with a space or dot")
    if stem.split(".")[0].strip().lower() in _WINDOWS_RESERVED_NAMES:
        problems.append("a reserved Windows device name")
    if problems:
        raise HTTPException(status_code=400, detail="Invalid filename: it contains " + "; ".join(problems))


def resolve_new_notebook_path(name, exclude=None) -> Path:
    """resolve_upload_path for a name about to be created: validated by validate_new_notebook_filename
    and refused with 409 when another stored notebook differs from it only by letter case (they would
    collide on a case-insensitive volume). `exclude` is the notebook being renamed. The same name
    again is not a collision here: overwrite semantics stay with the callers."""
    validate_new_notebook_filename(name)
    path = resolve_upload_path(name)
    def _fold(value):
        return unicodedata.normalize("NFKC", value).casefold()

    folded = _fold(name)
    try:
        existing = [entry.name for entry in Path(UPLOAD_DIR).iterdir()]
    except OSError:
        existing = []
    for other in existing:
        if other != name and _fold(other) == folded and (exclude is None or other != Path(exclude).name):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"A notebook named {other!r} already exists and differs from {name!r} only by "
                    "letter case or Unicode normalization"
                ),
            )
    return path


def resolve_generated_path(name: str, root: str = None) -> Path:
    """Resolve `name` against GENERATED_DIR, rejecting anything that
    would escape it -- same protection as resolve_upload_path, applied to
    GET /api/generated/{filename}'s filename, which is exactly as much
    client input as an uploaded file's own name.
    """
    return _resolve_path_within(root or GENERATED_DIR, name, "generated output")


# Serializes upload_notebook's own check-then-write critical section per
# destination filename within UPLOAD_DIR -- see _upload_lock_for's own
# docstring below for why this exists. Module-level (not per-request) so
# every concurrent request targeting the same filename shares the same
# Lock instance.
_upload_locks_by_filename = {}


def _upload_lock_for(filename: str) -> asyncio.Lock:
    """asyncio.Lock scoped to a single destination filename within
    UPLOAD_DIR, created lazily and kept for the lifetime of this process.

    Without this, two truly concurrent POST /api/upload requests for the
    same, brand-new filename raced this endpoint's own check-then-write
    sequence -- confirmed exploitable, reproduced directly: firing two
    concurrent uploads of different content under the same never-before-
    seen filename from two threads against a live server in a tight loop
    reliably produced trials where both requests' "does this already
    exist" check (either the early one at the top of this function, or
    the one re-checked immediately before the final os.replace, added
    specifically so "overwritten" stays accurate against a concurrent
    writer -- see that check's own comment) observed "not yet", since
    neither request's os.replace() had run yet when either checked. Both
    then proceeded straight through to os.replace() with no 409 raised by
    either, one silently clobbered the other's just-uploaded content, and
    *both* responses reported "overwritten": false -- directly
    contradicting this endpoint's own explicit contract (see
    upload_notebook's own docstring: a same-named notebook is supposed to
    be rejected with 409 unless the caller opts in via ?overwrite=true).
    That's the exact "silently destroyed with no way to recover it"
    failure mode that contract exists to prevent in the first place, just
    reintroduced through a race window between the check and the write,
    rather than the original "write immediately, validate after" ordering
    that contract was written to fix.

    Scoped per filename, not a single global lock covering every upload:
    two concurrent uploads of two *different* notebooks -- the
    overwhelmingly common case -- must stay fully concurrent; only
    genuinely colliding same-name uploads need to serialize at all.

    Never removed once created: this dict grows by at most one small Lock
    object per distinct filename ever uploaded over this process's
    lifetime -- a deliberately simple tradeoff over the added complexity
    (and its own race: safely deciding "nothing is waiting on this lock
    anymore" isn't a single atomic check either) of expiring entries,
    negligible next to what UPLOAD_DIR itself would already need to hold
    that many distinct files on disk.
    """
    return _upload_locks_by_filename.setdefault(filename, asyncio.Lock())


# Directory name (hidden, so it's invisible to list_notebooks' own
# ".ipynb"-only iterdir() filter) under UPLOAD_DIR holding one subdirectory
# per notebook filename, each containing that notebook's previous-version
# snapshots (see _snapshot_current_notebook_version below).
UPLOAD_VERSIONS_DIRNAME = ".versions"

# Same NOTEBOOK_API_* env-var convention as MAX_UPLOAD_BYTES/
# STALE_UPLOAD_TEMP_FILE_SECONDS above. Without a cap, a notebook
# overwritten (or restored -- see restore_notebook_version below) many
# times over a dashboard's lifetime would accumulate an unbounded number
# of snapshots on disk forever, with no way to reclaim that space short of
# an operator finding and deleting them by hand.
MAX_NOTEBOOK_VERSIONS = int(
    os.getenv("NOTEBOOK_API_MAX_VERSIONS_PER_NOTEBOOK", "20")
)

# Same NOTEBOOK_API_* env-var convention as MAX_UPLOAD_BYTES/
# MAX_BATCH_UPLOAD_FILES/MAX_NOTEBOOK_VERSIONS above -- but unlike any of
# those, which each bound a single upload/batch/notebook's own history,
# nothing before this ever capped how many *distinct* notebooks UPLOAD_DIR
# can hold in total: a runaway automated pipeline re-uploading under a
# fresh filename each run (or simply years of uncurated, never-cleaned-up
# uploads) could grow the catalog without bound, the exact same
# unreclaimed-disk-space failure mode MAX_NOTEBOOK_VERSIONS/
# STALE_UPLOAD_TEMP_FILE_SECONDS already close for a single notebook's own
# version history and crashed-upload temp files respectively, just at the
# whole-catalog level instead. 0 (the default) disables the cap entirely,
# preserving the previous unbounded behavior -- the same "0 means off"
# convention NOTEBOOK_API_RATE_LIMIT_PER_MINUTE (backend/generator/
# api_generator.py) already establishes for the generated app's own rate
# limiter, rather than picking an arbitrary nonzero default that could
# reject an existing deployment's already-larger catalog the moment this
# shipped.
MAX_NOTEBOOKS = int(os.getenv("NOTEBOOK_API_MAX_NOTEBOOKS", "0"))

# Same NOTEBOOK_API_* env-var convention (including the "0 means off"
# default) as MAX_NOTEBOOKS immediately above -- but distinct from it:
# MAX_NOTEBOOKS bounds how many *distinct* notebooks the catalog can hold,
# exempting every overwrite (see its own docstring, and the
# not file_path.exists() check in _save_uploaded_notebook below) no matter
# how large the file being written actually is, since an overwrite never
# changes the notebook *count*. That leaves total disk usage itself
# completely uncapped even with MAX_NOTEBOOKS configured: a catalog
# permanently stuck at exactly MAX_NOTEBOOKS notebooks can still grow
# without bound through repeated large overwrites, each one snapshotting
# the previous content into that notebook's own version history (up to
# MAX_NOTEBOOK_VERSIONS-many snapshots) before the new content lands --
# and GET /api/notebooks/storage (notebook_storage_usage, below) already
# had a name for exactly this combined total ("total_bytes"/
# "total_notebook_bytes" + "total_version_bytes"), but nothing before this
# ever compared it against anything. MAX_UPLOAD_BYTES bounds a *single*
# file's own size; this is the whole-catalog analogue of that, the same
# "per-item cap" vs. "whole-catalog cap" split MAX_NOTEBOOK_VERSIONS and
# MAX_NOTEBOOKS already have between them.
MAX_TOTAL_STORAGE_BYTES = int(
    os.getenv("NOTEBOOK_API_MAX_TOTAL_STORAGE_BYTES", "0")
)

# Free-space reserve: new notebooks are refused with HTTP 507 once the filesystem holding UPLOAD_DIR has
# less than this many bytes free (0, the default for bare local runs, turns the guard off). Container
# deployments set it so a full volume is reported as an error instead of a half-written upload.
MIN_FREE_DISK_BYTES = int(os.getenv("NOTEBOOK_API_MIN_FREE_DISK_BYTES", "0"))


def _free_disk_bytes():
    """Free bytes on the filesystem holding UPLOAD_DIR (its nearest existing parent), or None if unknown."""
    path = Path(UPLOAD_DIR)

    while not path.exists() and path != path.parent:
        path = path.parent

    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def _enforce_min_free_disk():
    """HTTP 507 when the free-space reserve is already used up. Only the reserve is compared, not the
    upload's size, so unrelated fluctuations never reject an upload while there is comfortable room."""
    if not MIN_FREE_DISK_BYTES:
        return

    free = _free_disk_bytes()

    if free is not None and free < MIN_FREE_DISK_BYTES:
        raise HTTPException(
            status_code=507,
            detail=(
                f"Only {free} bytes are free on the storage volume, below the required reserve of "
                f"{MIN_FREE_DISK_BYTES} bytes (NOTEBOOK_API_MIN_FREE_DISK_BYTES) -- free some space first."
            ),
        )


def _current_notebook_count():
    """How many ".ipynb" files currently sit directly in UPLOAD_DIR --
    the same catalog GET /api/notebooks lists and MAX_NOTEBOOKS (above)
    caps the total size of.
    """
    upload_root = Path(UPLOAD_DIR)

    if not upload_root.is_dir():
        return 0

    return sum(
        1 for entry in upload_root.iterdir()
        if entry.is_file() and entry.suffix == ".ipynb"
    )


def _current_total_storage_bytes():
    """Total bytes UPLOAD_DIR is using right now: every ".ipynb" file's
    own current content plus its full version history combined (see
    _notebook_versions_dir below), summed across the whole catalog --
    never narrowed to one notebook or one tag, the same catalog-wide
    scope _current_notebook_count() above already gives MAX_NOTEBOOKS'
    own check, for the identical reason: comparing anything narrower
    against a whole-catalog cap would understate how close the *whole*
    catalog actually is to it.

    Mirrors the exact per-notebook "notebook_bytes + version_bytes"
    combination notebook_storage_usage (GET /api/notebooks/storage,
    below) already computes and calls "total_bytes" -- summed here
    instead of kept per-notebook, since MAX_TOTAL_STORAGE_BYTES' own
    check only ever needs the one grand total, not a breakdown.
    """
    upload_root = Path(UPLOAD_DIR)

    if not upload_root.is_dir():
        return 0

    total_bytes = 0

    for entry in upload_root.iterdir():

        if not (entry.is_file() and entry.suffix == ".ipynb"):
            continue

        total_bytes += entry.stat().st_size

        versions_dir = _notebook_versions_dir(entry.name)

        if versions_dir.is_dir():
            total_bytes += sum(
                f.stat().st_size for f in versions_dir.iterdir()
                if f.is_file()
            )
            # the data files kept with each version count too
            total_bytes += sum(
                p.stat().st_size for d in versions_dir.iterdir() if d.is_dir()
                for p in d.rglob("*") if p.is_file() and not p.is_symlink()
            )

    return total_bytes


def _notebook_versions_dir(notebook_filename: str) -> Path:
    """Directory holding `notebook_filename`'s previous-version snapshots.

    `notebook_filename` is always a notebook's own already-validated
    Path.name (from resolve_upload_path), never raw client input directly
    -- same precondition _tags_sidecar_path already documents for the
    identical reason.
    """
    return Path(UPLOAD_DIR) / UPLOAD_VERSIONS_DIRNAME / notebook_filename


# Same reasoning _MAX_DESCRIPTION_LENGTH already gives for a notebook's own
# freeform description, applied to a single version snapshot's own note
# instead -- a version note is meant to be a short, git-commit-message-like
# label ("before the refactor", "known-good, pre-incident"), not a second
# description, so it gets its own, shorter cap rather than reusing
# _MAX_DESCRIPTION_LENGTH.
_MAX_VERSION_NOTE_LENGTH = 500


def _version_notes_sidecar_path(notebook_filename: str) -> Path:
    """Path to the hidden JSON sidecar file that stores every note a
    caller has ever attached to one of `notebook_filename`'s own
    snapshotted versions -- the same ".<filename>.<thing>.json"
    hidden-sidecar convention _tags_sidecar_path/_description_sidecar_path
    already establish, just one file per *notebook* (not one per version
    snapshot: MAX_NOTEBOOK_VERSIONS-many tiny sidecar files per notebook
    would be real clutter for no benefit GET .../versions' own single
    already-paginated listing doesn't already provide) holding a
    {"notes": {version_id: note}} mapping instead of one scalar field.

    `notebook_filename` is always a notebook's own already-validated
    Path.name, never raw, unresolved client input directly -- same
    precondition _tags_sidecar_path already documents for the identical
    reason.
    """
    return Path(UPLOAD_DIR) / f".{notebook_filename}.version_notes.json"


def _read_all_version_notes(notebook_filename: str) -> dict:
    """Every note currently recorded for any of `notebook_filename`'s own
    versions, as a {version_id: note} dict -- {} if it has none (no
    sidecar file yet, the common case: most versions are never annotated
    at all), or one that's missing/unreadable/corrupt. A version note is
    optional, best-effort metadata, the same reasoning
    _read_notebook_description's own docstring already gives for a
    notebook's description -- a bad sidecar file should never break GET
    .../versions over it.

    Silently drops any entry whose own key or value isn't a string (a
    hand-edited or corrupted sidecar file), rather than raising or
    surfacing a malformed value -- the same "best-effort, never crash a
    read over it" contract every field of this dict's own read path
    already extends to the file as a whole.
    """
    sidecar_path = _version_notes_sidecar_path(notebook_filename)

    if not sidecar_path.is_file():
        return {}

    try:

        with open(sidecar_path, "r", encoding="utf-8") as f:
            data = json.load(f)

    except (OSError, ValueError):
        return {}

    notes = data.get("notes")

    if not isinstance(notes, dict):
        return {}

    return {
        version_id: note for version_id, note in notes.items()
        if isinstance(version_id, str) and isinstance(note, str) and note
    }


def _read_version_note(notebook_filename: str, version_id: str) -> str:
    """The note currently recorded for one specific version of
    `notebook_filename`, or "" if it has none -- the identical "" default
    _read_notebook_description already returns for a notebook with no
    description of its own.
    """
    return _read_all_version_notes(notebook_filename).get(version_id, "")


def _write_version_note(notebook_filename: str, version_id: str, note: str) -> None:
    """Persist `note` (already validated/stripped by the caller) as the
    note for `version_id`, one of `notebook_filename`'s own snapshotted
    versions -- merging into whatever other versions' own notes this
    notebook already has recorded, rather than _write_notebook_description's
    own whole-file overwrite: unlike a notebook's tags/description (one
    scalar value per notebook), this sidecar file holds one entry *per
    version*, so setting one version's own note must never discard
    another's.

    Removes `version_id`'s own entry entirely (not an empty "" value) when
    `note` is empty, and removes the whole sidecar file once no version
    has a note left at all -- the identical "empty in, no trace left on
    disk" contract _write_notebook_description's own docstring already
    establishes, just per-entry here rather than whole-file.

    Writes via a temp-file-then-os.replace swap in the same directory --
    the identical atomic-write pattern _write_notebook_description already
    uses -- so a concurrent reader (GET .../note, GET .../versions with
    "notes": true) never observes a partially-written sidecar file.
    """
    sidecar_path = _version_notes_sidecar_path(notebook_filename)

    notes = _read_all_version_notes(notebook_filename)

    if note:
        notes[version_id] = note
    else:
        notes.pop(version_id, None)

    if not notes:
        sidecar_path.unlink(missing_ok=True)
        return

    upload_root = Path(UPLOAD_DIR).resolve()
    temp_path = (
        upload_root / f".{notebook_filename}.version_notes.{uuid.uuid4().hex}.part"
    )

    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump({"notes": notes}, f)

    os.replace(temp_path, sidecar_path)


def _remove_version_note(notebook_filename: str, version_id: str) -> None:
    """Discard `version_id`'s own note, if it has one -- called from every
    place a version snapshot itself is discarded (a single DELETE
    .../versions/{version_id}, a batch delete, an age-based prune, a
    whole-notebook clear), so a note never silently outlives the version
    snapshot it was actually attached to and end up describing a
    version_id GET .../versions can no longer even list.
    """
    _write_version_note(notebook_filename, version_id, "")
    # the data files saved with the version go with it
    shutil.rmtree(_version_companion_dir(notebook_filename, version_id), ignore_errors=True)


def _validate_and_normalize_version_note(note) -> str:
    """Validate `note` and return it stripped of surrounding whitespace --
    the same "must be a string, at most a fixed length after stripping"
    check _validate_and_normalize_description already performs for a
    notebook's own description, applied here to one version's own note
    and _MAX_VERSION_NOTE_LENGTH instead.

    `note` comes straight from a raw JSON body field, not a
    Pydantic-validated type, so it can be any type at all -- the same
    reason _validate_and_normalize_description's own isinstance check
    exists for "description".
    """
    if not isinstance(note, str):

        raise HTTPException(
            status_code=400,
            detail="note must be a string"
        )

    note = note.strip()

    if len(note) > _MAX_VERSION_NOTE_LENGTH:

        raise HTTPException(
            status_code=400,
            detail=(
                f"note must be at most {_MAX_VERSION_NOTE_LENGTH} "
                "characters long"
            )
        )

    return note


def _prune_notebook_versions(versions_dir: Path) -> None:
    """Remove the oldest snapshots in `versions_dir` beyond
    MAX_NOTEBOOK_VERSIONS, oldest first.

    Snapshot filenames are timestamp-prefixed (see
    _snapshot_current_notebook_version below), so sorting by name alone
    already sorts oldest-to-newest -- no need to stat every file just to
    order them.

    Also discards any note _write_version_note recorded against one of
    the evicted version_ids (see _remove_version_note) -- this is an
    automatic, age-based eviction exactly like every other version
    deletion path in this file, so a note must not silently outlive the
    snapshot it was attached to here either. `versions_dir.name` is
    `notebook_filename` itself (see _notebook_versions_dir above), so no
    separate parameter is needed just to resolve the notes sidecar.
    """
    if not versions_dir.is_dir():
        return

    version_files = sorted(
        (entry for entry in versions_dir.iterdir() if entry.is_file()),
        key=lambda entry: entry.name,
    )

    excess = len(version_files) - MAX_NOTEBOOK_VERSIONS

    for stale in version_files[:max(excess, 0)]:
        stale.unlink(missing_ok=True)
        _remove_version_note(versions_dir.name, stale.name)


def _clone_companion_tree(source: Path, destination: Path) -> int:
    """Copy a companion folder (hardlinks where possible: companion files are only ever replaced,
    never edited in place). Symbolic links and anything that is not a regular file are skipped.
    Returns the number of files."""
    destination.mkdir(parents=True)
    count = 0
    for path in sorted(source.rglob("*")):
        if path.is_symlink():
            continue
        target = destination / path.relative_to(source)
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif path.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(path, target)
            except OSError:
                shutil.copy2(path, target)
            count += 1
    return count


def _version_companion_dir(notebook_filename: str, version_id: str) -> Path:
    """Where a version's companion data files are kept: beside the version's notebook file."""
    return _notebook_versions_dir(notebook_filename) / f"{version_id}.files"


def _file_manifest(root: Path):
    """[{path, bytes, sha256}] for every regular file under `root`, sorted by relative path."""
    manifest = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        manifest.append({"path": path.relative_to(root).as_posix(), "bytes": path.stat().st_size, "sha256": digest.hexdigest()})
    return manifest


def _version_files_manifest(notebook_filename: str, version_id: str):
    """The data files saved with a version, or None when it predates companion-file versioning
    ("not recorded" -- distinct from a recorded version that had no files)."""
    directory = _version_companion_dir(notebook_filename, version_id)
    return _file_manifest(directory) if directory.is_dir() else None


def _diff_file_manifests(old, new):
    """Compare two manifests by relative path and content hash. None on either side means that
    side's files were not recorded, so no honest comparison exists."""
    result = {"comparable": old is not None and new is not None,
              "from_recorded": old is not None, "to_recorded": new is not None,
              "added": [], "removed": [], "changed": []}
    if not result["comparable"]:
        return result
    before, after = {f["path"]: f for f in old}, {f["path"]: f for f in new}
    result["added"] = [after[name] for name in sorted(after.keys() - before.keys())]
    result["removed"] = [before[name] for name in sorted(before.keys() - after.keys())]
    result["changed"] = [{"path": name, "from": before[name], "to": after[name]}
                         for name in sorted(before.keys() & after.keys()) if before[name]["sha256"] != after[name]["sha256"]]
    return result


def _count_version_companions(notebook_filename: str, version_id: str):
    """How many data files the version carries; None for a version saved before companion files
    were versioned (restoring it leaves the current data files alone)."""
    directory = _version_companion_dir(notebook_filename, version_id)
    if not directory.is_dir():
        return None
    return sum(1 for path in directory.rglob("*") if path.is_file() and not path.is_symlink())


def _snapshot_version_companions(notebook_filename: str, version_id: str) -> None:
    """Keep the notebook's current data files with the version just saved. An empty folder records
    "this version had no data files", so restoring it removes later ones. Best effort: a failure
    leaves the version without companions (treated as an older version), never loses the notebook."""
    target = _version_companion_dir(notebook_filename, version_id)
    try:
        shutil.rmtree(target, ignore_errors=True)
        source = _companion_dir(notebook_filename)
        if source.is_dir():
            _clone_companion_tree(source, target)
        else:
            target.mkdir(parents=True)
    except OSError:
        shutil.rmtree(target, ignore_errors=True)


def _swap_companion_dir(final: Path, staged: "Path | None") -> None:
    """Install `staged` as `final` (or remove `final` when staged is None) without ever having
    neither: the previous set is only deleted once the new one is in place, and put back if the
    swap fails."""
    previous = None
    if final.exists():
        previous = final.with_name(f"{final.name}.{uuid.uuid4().hex}.old")
        os.replace(final, previous)
    try:
        if staged is not None:
            os.replace(staged, final)
    except BaseException:
        if previous is not None:
            os.replace(previous, final)
        raise
    if previous is not None:
        shutil.rmtree(previous, ignore_errors=True)


def _stage_version_companions(notebook_filename: str, version_path: Path):
    """Prepare a restore: (staged copy or None, whether the version carries data files at all)."""
    source = _version_companion_dir(notebook_filename, version_path.name)
    if not source.is_dir():
        return None, False
    if not any(path.is_file() for path in source.rglob("*")):
        return None, True
    staged = Path(UPLOAD_DIR) / f".{notebook_filename}.files.{uuid.uuid4().hex}.tmp"
    _clone_companion_tree(source, staged)
    return staged, True


def _snapshot_current_notebook_version(file_path: Path) -> None:
    """Copy `file_path`'s current on-disk bytes into its version history
    before they're about to be overwritten.

    Before this, overwriting a notebook (POST /api/upload?overwrite=true
    -- the only way to update a previously uploaded notebook's content)
    destroyed its previous bytes permanently and unconditionally: an
    accidental overwrite (the wrong file, a bad edit, ...) had no way to
    be undone short of the uploader still having their own separate copy.
    Snapshotting here, right before every overwrite, makes that
    recoverable via GET/POST .../versions below.

    A no-op if `file_path` doesn't exist yet -- nothing to snapshot for a
    brand-new upload, which is the common, non-overwriting case.
    """
    if not file_path.is_file():
        return

    versions_dir = _notebook_versions_dir(file_path.name)
    versions_dir.mkdir(parents=True, exist_ok=True)

    # Zero-padded and fixed-width (this format never drops a leading
    # digit) so plain lexicographic sort-by-filename -- see
    # _prune_notebook_versions above and list_notebook_versions below --
    # already sorts snapshots chronologically, with no need to stat each
    # one just to order them. The trailing uuid4 suffix disambiguates two
    # snapshots of the same notebook saved within the same microsecond.
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    version_id = f"{timestamp}_{uuid.uuid4().hex[:8]}.ipynb"

    shutil.copy2(file_path, versions_dir / version_id)

    _snapshot_version_companions(file_path.name, version_id)

    _prune_notebook_versions(versions_dir)


def _restore_notebook_version_onto(file_path: Path, version_path: Path) -> None:
    """Make `version_path`'s content `file_path`'s own current content
    again -- the exact snapshot-then-copy sequence restore_notebook_
    version and restore_notebook_versions_batch (below) each need,
    factored out here once both had it, so it stops drifting between the
    two the way _copy_notebook_to already prevents for the identical
    "one implementation, several call sites" reason (see that function's
    own docstring).

    Enforces MAX_TOTAL_STORAGE_BYTES first -- _snapshot_current_notebook_
    version below adds a brand-new file to disk (a full copy of
    `file_path`'s own current bytes, about to be overwritten), the exact
    same "duplicate existing content onto disk a second time" write
    pattern _copy_notebook_to's own identical check already covers for
    POST /api/notebooks/{filename}/copy. Confirmed exploitable before
    this: restoring a notebook to a past version -- undoing an unwanted
    overwrite, this project's whole reason for keeping version history at
    all -- silently bypassed the exact cap POST /api/upload's own
    overwrite path already enforces for the identical snapshot-then-
    replace sequence (see _save_uploaded_notebook's own MAX_TOTAL_STORAGE_
    BYTES check just before its own call to
    _snapshot_current_notebook_version). An operator relying on
    NOTEBOOK_API_MAX_TOTAL_STORAGE_BYTES to bound disk usage had it
    silently bypassed by restoring instead of overwriting -- the one
    remaining write path that duplicates a notebook's own bytes onto disk
    this cap never actually reached, completing the same enforcement this
    project's own MAX_TOTAL_STORAGE_BYTES docstring already promises for
    "every '.ipynb' file's own current content plus its full version
    history combined" across every way that combination can grow.
    Unlike _copy_notebook_to's own MAX_NOTEBOOKS check, no such check is
    needed here at all: restoring never creates a new *notebook* (the
    catalog's own count, at `file_path`, is unchanged either way), only a
    new *version snapshot* of an already-counted one.
    """
    if (
        MAX_TOTAL_STORAGE_BYTES
        and _current_total_storage_bytes() + file_path.stat().st_size
        > MAX_TOTAL_STORAGE_BYTES
    ):

        raise HTTPException(
            status_code=413,
            detail=(
                f"Restoring this version would exceed the maximum total "
                f"storage of {MAX_TOTAL_STORAGE_BYTES} bytes "
                "(NOTEBOOK_API_MAX_TOTAL_STORAGE_BYTES) -- delete or "
                "prune some existing notebooks/versions first."
            )
        )

    _snapshot_current_notebook_version(file_path)

    # The data files that went with that version come back together with its notebook, so a
    # restore never pairs an old notebook with newer data. A version saved before data files
    # were versioned has none recorded: the current ones are left alone.
    staged, versioned = _stage_version_companions(file_path.name, version_path)

    try:
        shutil.copy2(version_path, file_path)

        if versioned:
            _swap_companion_dir(_companion_dir(file_path.name), staged)
            staged = None
    finally:
        if staged is not None:
            shutil.rmtree(staged, ignore_errors=True)


_version_locks_by_filename = {}


def _version_lock_for(filename: str) -> threading.Lock:
    """threading.Lock scoped to a single notebook filename's version
    history, guarding restore_notebook_version's own snapshot-then-copy
    sequence below.

    A plain threading.Lock, not an asyncio.Lock like upload_notebook's own
    _upload_lock_for -- restore_notebook_version is a plain `def`, not
    `async def` (see test_blocking_endpoints_are_declared_as_plain_def_not_async_def),
    the same reason rename_notebook's own _rename_lock_for above is a
    threading.Lock rather than reusing _upload_lock_for's asyncio.Lock.

    A separate lock table from _rename_lock_for/_upload_lock_for, scoped
    only to restore: this codebase doesn't attempt to serialize every
    write endpoint against every other one for the same filename (rename
    and upload don't cross-lock each other either) -- only concurrent
    calls to the *same* operation.
    """
    return _version_locks_by_filename.setdefault(filename, threading.Lock())


def _restore_version_snapshots_from_archive(archive, entry_names, versions_dir):
    """Write each of `entry_names` (already-resolved zip entry names, one
    per snapshot, from an already-opened `archive`) into `versions_dir`,
    named by its own basename -- the exact same "version_id" GET
    .../versions/{version_id} already downloads it by.

    Shared by POST /api/notebooks/{filename}/versions/import (restoring
    one notebook's own "versions/<version_id>" entries) and POST
    /api/notebooks/import (restoring, for each notebook it successfully
    imports, that notebook's own "versions/<filename>/<version_id>"
    entries from a GET /api/notebooks/export?include_versions=true
    archive) -- both need the identical write-then-reconstruct-mtime
    sequence, and duplicating it a second time risked exactly the kind of
    two-copies-silently-drift problem this file's own precedent (see
    extract_third_party_imports' docstring, backend/compiler.py) already
    warns about.

    Every version_id _snapshot_current_notebook_version ever produces
    starts with an exact "%Y%m%dT%H%M%S%f" prefix -- reused here as each
    restored file's own mtime so "saved_at" (list_notebook_versions
    above, which reads mtime directly) still reflects when that snapshot
    was originally saved, not this import call's own timestamp. A
    version_id that doesn't parse this way (e.g. a hand-built archive)
    just keeps whatever mtime the write itself already produced.

    Subject to the same MAX_NOTEBOOK_VERSIONS cap every other
    version-writing path already enforces, applied once at the end (not
    per entry) -- restoring an archive whose own history is longer than
    the cap discards the oldest entries first, exactly as an ordinary
    overwrite already would. An empty `entry_names` restores nothing and
    never creates `versions_dir` at all, the same "nothing to do" no-op
    every other empty-input path in this file already is. Callers are
    responsible for holding _version_lock_for(filename) around this, the
    same way every other write into a notebook's own version history
    already does.

    Returns the sorted list of version_ids actually restored.

    Each version_id is resolved against `versions_dir` via
    _resolve_path_within -- the same traversal guard every other
    client-influenced path in this file already goes through -- rather
    than a raw `versions_dir / version_id` join. Confirmed exploitable
    before this: a hand-crafted archive entry named exactly
    "versions/<filename>/.." (three "/"-separated segments, so it passes
    both call sites' own entry-shape filtering above) produced a
    version_id of ".." (os.path.basename("versions/<filename>/..") ==
    "..", since basename never resolves ".." the way `.resolve()` would),
    and `versions_dir / ".."` -- still unresolved at that point -- names
    versions_dir's own *parent* once the filesystem actually opens it.
    `open(that_path, "wb")` then raised an unhandled IsADirectoryError
    (versions_dir's own parent already exists as a directory), a raw 500
    for POST .../versions/import, and -- since this same function is also
    called per-notebook inside POST /api/notebooks/import's own per-entry
    try/except HTTPException, which never expected a plain OSError -- one
    such entry crashed that *entire* multi-notebook import outright,
    losing every other notebook's own otherwise-successful restore along
    with it. _resolve_path_within raises a clean HTTPException(400)
    instead, on a real path check (resolving symlinks/"."/".." fully, not
    just rejecting a literal ".." token) -- exactly what POST
    /api/notebooks/import's own per-entry try/except already expects, so
    a booby-trapped entry in one notebook's own history now fails just
    that one notebook, leaving every other entry in the batch to succeed
    as before.

    Rejects the whole restore with 413 if the *combined uncompressed
    size* of every entry in `entry_names` would push
    _current_total_storage_bytes() over MAX_TOTAL_STORAGE_BYTES --
    checked once, up front, before a single byte is written (or
    `versions_dir` even created), the same fail-fast-before-doing-any-
    work precedent MAX_NOTEBOOKS' own check in _save_uploaded_notebook
    already sets. Confirmed exploitable before this: MAX_TOTAL_STORAGE_
    BYTES' own docstring above already describes it as a *whole-catalog*
    byte budget covering "every '.ipynb' file's own current content plus
    its full version history combined" -- but this function, called by
    both POST /api/notebooks/{filename}/versions/import and POST
    /api/notebooks/import to restore a notebook's version history from a
    backup archive, wrote every entry it was given completely
    unconditionally, with no check against that budget at all. An
    operator relying on NOTEBOOK_API_MAX_TOTAL_STORAGE_BYTES to bound
    disk usage (the exact scenario its own docstring motivates) had that
    cap silently bypassed by importing a version-history-heavy archive
    through either endpoint -- the one write path into a notebook's own
    version history this cap never actually reached, even though GET
    /api/notebooks/storage already reports the version-history bytes
    it's supposed to be counted against. A zip archive can hold far more
    uncompressed data than its own compressed size on disk, so this
    checks each entry's own real `file_size` (from the zip's central
    directory, read without decompressing) rather than the far smaller
    number of bytes the uploaded request itself contained.
    """
    imported_version_ids = []

    if not entry_names:
        return imported_version_ids

    if MAX_TOTAL_STORAGE_BYTES:

        incoming_bytes = sum(
            archive.getinfo(entry_name).file_size for entry_name in entry_names
        )

        if _current_total_storage_bytes() + incoming_bytes > MAX_TOTAL_STORAGE_BYTES:

            raise HTTPException(
                status_code=413,
                detail=(
                    "Restoring this archive's version history would exceed "
                    f"the maximum total storage of {MAX_TOTAL_STORAGE_BYTES} "
                    "bytes (NOTEBOOK_API_MAX_TOTAL_STORAGE_BYTES) -- delete "
                    "or prune some existing notebooks/versions first."
                )
            )

    versions_dir.mkdir(parents=True, exist_ok=True)

    for entry_name in sorted(entry_names):

        version_id = os.path.basename(entry_name)

        if not version_id:
            continue

        version_path = _resolve_path_within(
            str(versions_dir), version_id, "notebook version"
        )

        with open(version_path, "wb") as f:
            f.write(_read_archive_member(archive, entry_name))

        try:

            saved_at = datetime.strptime(
                version_id.split("_", 1)[0], "%Y%m%dT%H%M%S%f"
            ).replace(tzinfo=timezone.utc)

            mtime = saved_at.timestamp()
            os.utime(version_path, (mtime, mtime))

        except ValueError:
            pass

        imported_version_ids.append(version_id)

    _prune_notebook_versions(versions_dir)

    return sorted(imported_version_ids)


# Cap on an uploaded .zip itself (notebook import, version import). Unset, only the
# members were size-checked, so the archive was read whole into memory at any size.
MAX_ARCHIVE_BYTES = int(
    os.getenv("NOTEBOOK_API_MAX_ARCHIVE_BYTES", str(10 * MAX_UPLOAD_BYTES))
)


async def _read_uploaded_archive(file):
    """The uploaded zip's bytes, refusing with 413 once it passes MAX_ARCHIVE_BYTES."""
    chunks, total = [], 0

    while chunk := await file.read(1024 * 1024):
        total += len(chunk)

        if total > MAX_ARCHIVE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Zip archive exceeds the maximum size of {MAX_ARCHIVE_BYTES} bytes",
            )

        chunks.append(chunk)

    return b"".join(chunks)


def _read_archive_member(archive, name):
    """One zip member's bytes, never more than MAX_UPLOAD_BYTES of them in memory.

    A zip's compressed size says nothing about what it expands to: a ~600 KB
    archive held a 600 MB member, which ZipFile.read() inflated fully into
    memory before any size check ran. The declared size is checked first, and
    the read itself is capped because that declared size can lie.
    """
    too_large = HTTPException(
        status_code=413,
        detail=f"Notebook exceeds the maximum upload size of {MAX_UPLOAD_BYTES} bytes",
    )
    info = archive.getinfo(name)

    if info.file_size > MAX_UPLOAD_BYTES:
        raise too_large

    with archive.open(info) as member:
        data = member.read(MAX_UPLOAD_BYTES + 1)

    if len(data) > MAX_UPLOAD_BYTES:
        raise too_large

    return data


def _notebook_metadata_archive_entry_names(filename: str = None):
    """The archive entry names GET /api/notebooks/{filename}/versions/export
    and GET /api/notebooks/export each write a notebook's own tags/
    description/source_url under, and POST .../versions/import and POST
    /api/notebooks/import each read them back from.

    With `filename` given (the catalog-wide pair, which bundles several
    *different* notebooks' own entries into one archive and so needs to
    namespace each one by its own owning filename -- the same reason
    "versions/<filename>/<version_id>" is already namespaced one level
    deeper than a single notebook's own flat "versions/<version_id>"),
    all three entries sit under a "tags/"/"description/"/"source_url/"
    directory keyed by that filename. Without it (the single-notebook
    pair, whose whole archive already belongs to one notebook, the same
    way its own top-level `filename` entry needs no further namespacing
    either), all three sit flat at the archive's own root.
    """
    if filename is None:
        return "tags.json", "description.txt", "source_url.json"

    return (
        f"tags/{filename}.json",
        f"description/{filename}.txt",
        f"source_url/{filename}.json",
    )


def _write_notebook_metadata_to_archive(
    archive, notebook_filename, tags_entry_name, description_entry_name,
    source_url_entry_name,
):
    """Write `notebook_filename`'s own current tags/description/source_url
    into `archive` under `tags_entry_name`/`description_entry_name`/
    `source_url_entry_name`, the counterpart
    _read_notebook_metadata_from_archive (below) reads back.

    Before this, GET .../versions/export and GET /api/notebooks/export
    both bundled a notebook's own current content (and, for the latter,
    its version history) into a restorable backup, but silently dropped
    its tags and description entirely -- neither was ever written into
    the archive at all, so POST .../versions/import and POST
    /api/notebooks/import had nothing of either to restore even when the
    exported notebook had both set. An operator restoring a backup onto a
    fresh dashboard (disaster recovery, migrating to a new server, or
    just re-importing after DELETE /api/notebooks) got every notebook's
    own content and history back exactly as it was, but every one of
    them read back completely untagged and undescribed regardless of
    what they'd actually been before.

    "source_url" (see _read_notebook_source_url/_write_notebook_source_url
    above) closes the identical gap for the URL a notebook was originally
    imported from via POST /api/notebooks/import-url -- added to this same
    project after tags/description already had this exact restorable-
    backup treatment, and never given it itself: a notebook restored from
    a backup previously read back with its provenance silently lost, even
    though tags/description already round-tripped through the exact same
    archive.

    Mirrors GET /api/notebooks/{filename}/versions' own "an
    empty/absent version history is a valid state, not an error"
    reasoning: a notebook with no tags (or no description, or no
    source_url) simply contributes no entry for that field at all, rather
    than an empty "[]"/""/null one -- the identical "empty in, no file on
    disk" contract _write_notebook_tags/_write_notebook_description/
    _write_notebook_source_url already apply to the sidecar files these
    values are read from here.
    """
    tags = _read_notebook_tags(notebook_filename)

    if tags:
        archive.writestr(tags_entry_name, json.dumps(tags))

    description = _read_notebook_description(notebook_filename)

    if description:
        archive.writestr(description_entry_name, description)

    source_url = _read_notebook_source_url(notebook_filename)

    if source_url:
        archive.writestr(source_url_entry_name, json.dumps({"source_url": source_url}))


def _read_notebook_metadata_from_archive(
    archive, tags_entry_name, description_entry_name, source_url_entry_name
):
    """The `(tags, description, source_url)` _write_notebook_metadata_to_archive
    (above) wrote into `archive` under `tags_entry_name`/
    `description_entry_name`/`source_url_entry_name` -- each None if that
    entry isn't present (an archive predating this feature, or a notebook
    that simply had none of that field to begin with) or fails the
    identical validation PUT .../tags and PUT .../description already
    enforce on any other caller-supplied value (a hand-edited or corrupted
    archive); `source_url` similarly falls back to None for anything that
    isn't a non-empty string, the same best-effort contract
    _read_notebook_source_url already applies to a corrupt sidecar file
    on disk.

    Deliberately best-effort, the same "a bad sidecar file should never
    break X" reasoning _read_notebook_tags/_read_notebook_description/
    _read_notebook_source_url already apply to a corrupt sidecar file on
    disk -- a malformed tags.json/description.txt/source_url.json entry
    is incidental to what POST .../versions/import and POST
    /api/notebooks/import each exist to restore (a notebook's own content
    and history), not a reason to fail the whole restore over.
    """
    archive_names = set(archive.namelist())

    tags = None

    if tags_entry_name in archive_names:

        try:

            loaded = json.loads(_read_archive_member(archive, tags_entry_name))

            if isinstance(loaded, list) and all(isinstance(t, str) for t in loaded):
                tags = _validate_and_normalize_tags(loaded)

        except (ValueError, HTTPException):
            tags = None

    description = None

    if description_entry_name in archive_names:

        try:

            description = _validate_and_normalize_description(
                _read_archive_member(archive, description_entry_name).decode("utf-8")
            )

        except (UnicodeDecodeError, HTTPException):
            description = None

    source_url = None

    if source_url_entry_name in archive_names:

        try:

            loaded = json.loads(_read_archive_member(archive, source_url_entry_name))
            candidate = loaded.get("source_url") if isinstance(loaded, dict) else None

            if isinstance(candidate, str) and candidate:
                source_url = candidate

        except ValueError:
            source_url = None

    return tags, description, source_url


async def _save_uploaded_notebook(
    file: UploadFile, overwrite: bool, dry_run: bool = False,
    expected_sha256: str = None,
) -> dict:
    """Validate and save one uploaded notebook, exactly as upload_notebook
    (below) always has -- extracted into its own function so
    upload_notebook and upload_notebooks_batch (below) share this one
    implementation instead of a second, inevitably-drifting copy of it.

    Raises the identical HTTPException upload_notebook always raised for
    each failure mode -- unchanged behavior for upload_notebook's own
    single-file callers. upload_notebooks_batch instead catches that
    HTTPException per file, so one bad file in a batch doesn't abort every
    other file's own upload.

    The returned dict's own "sha256" -- the same hash_notebook_file
    (backend/compiler.py) already computes for every other content-
    identity check in this project (GET /api/notebooks?sha256=, GET
    /api/notebooks/duplicates, ...) -- is the uploaded content's hash as
    actually written to disk, computed once here and shared by every
    caller of this function, so upload_notebook/upload_notebooks_batch/
    import_notebooks never each need their own separate, possibly-
    drifting read-back-and-hash step just to report what a caller could
    otherwise only learn from a follow-up GET /api/notebooks?sha256=.

    "expected_sha256" (optional) rejects the upload with 400 if the
    uploaded content's own hash doesn't match -- e.g. a CI pipeline (or
    any caller) that already computed a notebook's expected hash locally
    (before or independent of this upload) catching a corrupted transfer,
    a stale cached copy, or simply the wrong file, before it ever lands
    in UPLOAD_DIR, rather than discovering the mismatch only after the
    fact via a separate GET /api/notebooks?sha256= that comes back empty.
    Checked only after the file is confirmed to be a syntactically valid
    notebook (see the load_notebook check below) -- a malformed upload is
    still reported as that specific, more actionable error, not a bare
    hash mismatch, regardless of whether "expected_sha256" was given.
    Compared case-insensitively, since hex digests are conventionally
    written either way (hash_notebook_file's own hexdigest() is always
    lowercase, but a caller's own locally-computed value -- `sha256sum`,
    a browser's SubtleCrypto, ... -- isn't guaranteed to be). Checked
    even under `dry_run` -- it's a read-only comparison against content
    already streamed to the temp file, not one of the writes `dry_run`
    itself exists to skip, so a dry run still reports exactly what a
    real upload would.

    `dry_run` (default False, used by POST /api/notebooks/import below)
    runs every check above -- size, notebook validity (via load_notebook
    on the streamed-to-disk temp file, so a dry run catches a malformed
    entry exactly as a real one would), and the same-name collision check,
    all still held under _upload_lock_for so a preview can't itself race a
    real concurrent upload of the same filename -- without ever calling
    os.replace or snapshotting an existing file, the same "report what a
    real write would do without doing it" preview _copy_notebook_to's own
    `dry_run` already provides one level down from here. The temp file is
    always removed before returning, dry run or not.

    Rejects a brand-new filename with 400 once the catalog already holds
    MAX_NOTEBOOKS notebooks (0, the default, disables this entirely) --
    see that constant's own comment above. Never rejects an overwrite of
    an already-existing filename, regardless of how full the catalog
    already is, since that never changes how many distinct notebooks
    UPLOAD_DIR holds. Checked only under _upload_lock_for(file_path.name)
    -- the same per-*filename* lock every other check in this function
    already runs under -- so two concurrent uploads of two *different*
    new filenames can each observe the catalog as just barely under
    MAX_NOTEBOOKS and both proceed, landing the catalog one or two
    notebooks over the configured cap. This is the same soft,
    approximate enforcement _validate_batch_entry_count's own per-batch
    cap already accepts (nothing in this codebase holds one single global
    upload lock), acceptable for an administrative capacity limit rather
    than a hard security boundary -- the *next* new-filename upload after
    that will still see the catalog at (or over) the cap and be rejected.

    "was_currently_compiled" (True only for an overwrite of the exact
    notebook currently backing GENERATED_DIR, always False for a
    brand-new filename) is the identical flag DELETE
    /api/notebooks/{filename} already reports for the same "this
    operation just changed the notebook the served app was compiled
    from" fact -- an overwrite has exactly the same staleness effect a
    delete or rename already does, but every caller sharing this
    function (POST /api/upload, /api/upload/batch, /api/notebooks/import,
    /api/notebooks/import-url, and .../versions/import) previously had no
    signal of it at all short of a separate GET /api/notebooks call to
    check "notebook_changed_since_compile" for the same filename
    afterward.
    """

    if not file.filename.endswith(".ipynb"):

        raise HTTPException(
            status_code=400,
            detail="File must be a .ipynb notebook"
        )

    # Opportunistic sweep for temp files a *previous* upload left behind
    # after a hard crash/restart (see STALE_UPLOAD_TEMP_FILE_SECONDS
    # above) -- run before this upload creates its own, so it never
    # touches anything from this request.
    _cleanup_stale_upload_temp_files()

    file_path = resolve_new_notebook_path(file.filename)

    # See _upload_lock_for's own docstring for exactly what this closes:
    # without it, two truly concurrent uploads of the same, brand-new
    # filename could both pass every "does this already exist" check
    # below (neither has written file_path yet when either checks) and
    # both proceed straight through to os.replace() -- one silently
    # clobbering the other's just-uploaded content, with *both* responses
    # wrongly reporting "overwritten": false and no 409 raised by either.
    async with _upload_lock_for(file_path.name):

        if file_path.exists() and not overwrite:

            raise HTTPException(
                status_code=409,
                detail=(
                    f"A notebook named '{file.filename}' already exists. "
                    "Pass ?overwrite=true to replace it."
                )
            )

        # Only a brand-new filename actually grows the catalog -- an
        # overwrite of an already-existing one (handled above/below) never
        # changes _current_notebook_count() at all, so it's never subject
        # to this cap regardless of how close to it the catalog already
        # is. Checked before a single byte of the upload is even streamed
        # to temp_path below, the same fail-fast-before-doing-any-work
        # precedent MAX_BATCH_UPLOAD_FILES's own _validate_batch_entry_count
        # already sets, rather than only discovering the catalog is full
        # after this request already paid the cost of streaming and
        # validating the whole file.
        if (
            MAX_NOTEBOOKS
            and not file_path.exists()
            and _current_notebook_count() >= MAX_NOTEBOOKS
        ):

            raise HTTPException(
                status_code=400,
                detail=(
                    f"This dashboard already has the maximum of "
                    f"{MAX_NOTEBOOKS} notebook(s) allowed "
                    "(NOTEBOOK_API_MAX_NOTEBOOKS) -- delete an existing "
                    "one first, or overwrite one instead of adding a new "
                    "one."
                )
            )

        _enforce_min_free_disk()

        upload_root = Path(UPLOAD_DIR).resolve()
        # A hidden, uniquely-suffixed name in the same directory as the final
        # destination: hidden so it never shows up in GET /api/notebooks (which
        # only lists ".ipynb" files, and this doesn't end in that suffix), and
        # in the same directory so the final os.replace() below is an atomic
        # rename rather than a cross-filesystem copy.
        temp_path = upload_root / f".{file_path.name}.{uuid.uuid4().hex}.part"

        size = 0

        try:

            with open(temp_path, "wb") as buffer:

                while True:

                    chunk = await file.read(_UPLOAD_CHUNK_BYTES)

                    if not chunk:
                        break

                    size += len(chunk)

                    if size > MAX_UPLOAD_BYTES:
                        break

                    buffer.write(chunk)

        except Exception as e:

            if temp_path.exists():
                os.remove(temp_path)

            raise HTTPException(
                status_code=500,
                detail=str(e)
            )

        if size > MAX_UPLOAD_BYTES:

            os.remove(temp_path)

            raise HTTPException(
                status_code=413,
                detail=(
                    f"Notebook exceeds the maximum upload size of "
                    f"{MAX_UPLOAD_BYTES} bytes"
                )
            )

        # Checked against the *current* on-disk total plus this upload's
        # own size, deliberately before an overwrite's existing content
        # is removed (os.replace, and the version snapshot it triggers,
        # both still lie ahead below) -- momentarily double-counts an
        # overwritten file's own current bytes against the cap, the same
        # kind of honest, slightly-conservative-rather-than-exact
        # enforcement MAX_NOTEBOOKS' own docstring above already accepts
        # for the identical reason (no single global lock spans the
        # whole catalog, so exact bookkeeping isn't achievable here
        # anyway). Applies to every caller of this shared function alike
        # (upload, upload/batch, import, import-url, versions/import) --
        # unlike MAX_NOTEBOOKS, this is NOT exempted for an overwrite of
        # an already-existing filename: an overwrite can still grow total
        # disk usage by snapshotting the content it's about to replace
        # into that notebook's own version history just below, so it's
        # just as capable of pushing the catalog over a byte budget as a
        # brand-new filename is.
        if (
            MAX_TOTAL_STORAGE_BYTES
            and _current_total_storage_bytes() + size > MAX_TOTAL_STORAGE_BYTES
        ):

            os.remove(temp_path)

            raise HTTPException(
                status_code=413,
                detail=(
                    "This upload would exceed the maximum total storage "
                    f"of {MAX_TOTAL_STORAGE_BYTES} bytes "
                    "(NOTEBOOK_API_MAX_TOTAL_STORAGE_BYTES) -- delete or "
                    "prune some existing notebooks/versions first."
                )
            )

        try:

            load_notebook(str(temp_path))

        except Exception as e:

            os.remove(temp_path)

            raise HTTPException(
                status_code=400,
                detail=f"Uploaded file is not a valid Jupyter notebook: {_public_error_text(e)}"
            )

        sha256 = hash_notebook_file(str(temp_path))

        if (
            expected_sha256 is not None
            and expected_sha256.lower() != sha256
        ):

            os.remove(temp_path)

            raise HTTPException(
                status_code=400,
                detail=(
                    f"Uploaded content does not match expected_sha256: "
                    f"expected {expected_sha256}, got {sha256}"
                )
            )

        # Re-checked immediately before the swap (rather than trusting the
        # early check above) so the "overwritten" flag in the response stays
        # accurate even if a concurrent request created the file while this
        # one's body was still streaming/validating. Still meaningful even
        # under the lock above: it's what catches the *sequential* case (an
        # earlier request for this same filename that already completed
        # and released the lock before this one acquired it), as opposed to
        # the truly-concurrent case the lock itself prevents.
        overwritten = file_path.exists()

        if overwritten and not overwrite:

            os.remove(temp_path)

            raise HTTPException(
                status_code=409,
                detail=(
                    f"A notebook named '{file.filename}' already exists. "
                    "Pass ?overwrite=true to replace it."
                )
            )

        # Only an overwrite of the exact file currently backing
        # GENERATED_DIR can ever be True here -- a brand-new filename
        # can never already match an existing compiled_path. Computed
        # before either return below so a dry-run preview reports the
        # identical value a real write would, the same "preview matches
        # what a real run would produce" convention every other
        # "was_currently_compiled" response in this file already
        # follows (DELETE /api/notebooks/{filename} chief among them).
        compiled_path, _, _, _ = _currently_compiled_notebook_metadata()

        was_currently_compiled = (
            compiled_path is not None and file_path.resolve() == compiled_path
        )

        if dry_run:

            os.remove(temp_path)

            return {
                "status": "success",
                "filename": file.filename,
                "path": file_path.name,
                "overwritten": overwritten,
                "sha256": sha256,
                "was_currently_compiled": was_currently_compiled,
            }

        if overwritten:
            _snapshot_current_notebook_version(file_path)

        os.replace(temp_path, file_path)

        return {
            "status": "success",
            "filename": file.filename,
            "path": file_path.name,
            "overwritten": overwritten,
            "sha256": sha256,
            "was_currently_compiled": was_currently_compiled,
        }


_ABSOLUTE_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|/)(?:[^\s:'\"<>|*?,;()]+[\\/])*[^\s:'\"<>|*?,;()]*")
_TEMP_UPLOAD_NAME = re.compile(r"^\.(.+)\.[0-9a-f]{32}\.part$")


def _public_error_text(exc):
    """`exc`'s message with server filesystem paths reduced to bare file
    names (an upload's ".name.<hash>.part" temp file shows as "name"), so a
    validation error never reveals directory layout. The original is logged
    server-side."""
    text = str(exc)

    def _basename(match):
        name = re.split(r"[\\/]", match.group(0).rstrip("/\\"))[-1]
        temp = _TEMP_UPLOAD_NAME.match(name)
        return temp.group(1) if temp else name

    public = _ABSOLUTE_PATH.sub(_basename, text)
    if public != text:
        logging.getLogger(__name__).info("notebook validation error (full detail): %s", text)
    return public


# Per-notebook compiled apps. Without a "notebook"/"per_notebook" request
# field every route keeps using the single shared GENERATED_DIR (compiling a
# second notebook there replaces the first). With one, the app lives in its
# own directory next to GENERATED_DIR, named from the notebook filename.
GENERATED_APPS_DIR = os.getenv(
    "NOTEBOOK_API_GENERATED_APPS_DIR", GENERATED_DIR.rstrip("/\\") + "_apps"
)


def validate_storage_layout(upload_dir, generated_dir, apps_dir):
    """Raise ValueError when the per-notebook apps directory is, contains or lies
    inside the uploads or the shared generated directory. Clearing apps removes
    directories under GENERATED_APPS_DIR, so an overlap would reach uploaded
    notebooks (or the shared compile output)."""
    apps = Path(apps_dir).resolve()
    for label, other in (("NOTEBOOK_API_UPLOAD_DIR", upload_dir), ("NOTEBOOK_API_GENERATED_DIR", generated_dir)):
        resolved = Path(other).resolve()
        if apps == resolved or apps in resolved.parents or resolved in apps.parents:
            raise ValueError(
                f"NOTEBOOK_API_GENERATED_APPS_DIR ({apps_dir!r}) must not be the same directory as, "
                f"contain, or be nested inside {label} ({other!r}): clearing per-notebook apps "
                "would then destroy files that are not generated apps. Configure three separate, "
                "non-nested directories."
            )


validate_storage_layout(UPLOAD_DIR, GENERATED_DIR, GENERATED_APPS_DIR)


def _notebook_app_id(filename):
    """A filesystem-safe Python-identifier directory name for `filename`.
    Never derived by trusting the filename as a path: only its sanitized
    stem plus a short hash of the exact name (so "a-b.ipynb" and "a_b.ipynb"
    cannot collide) is used."""
    stem = re.sub(r"[^0-9A-Za-z]+", "_", Path(filename).stem).strip("_").lower()
    if not stem or not stem[0].isalpha():
        stem = "nb_" + stem
    digest = hashlib.sha256(filename.encode("utf-8")).hexdigest()[:8]
    return f"{stem[:40]}_{digest}"


def _artifact_name(path, root):
    """`path` relative to `root`, with forward slashes: a name a client can pass back
    to GET /api/generated/{name} -- never the server's absolute location."""
    try:
        return Path(os.path.relpath(path, root)).as_posix()
    except ValueError:  # different drives on Windows
        return Path(path).name


def _per_notebook_image_tag(filename):
    """Deterministic default image tag for a notebook's own app: its
    sanitized stem when that is already a clean, unambiguous name, else the
    stem plus a short hash of the exact filename so "a b.ipynb" and
    "a_b.ipynb" can never share an image."""
    stem = Path(filename).stem
    slug = re.sub(r"[^a-z0-9_.-]+", "-", stem.lower()).strip("-._") or "notebook"
    if slug != stem:
        slug = f"{slug[:40]}-{hashlib.sha256(filename.encode('utf-8')).hexdigest()[:8]}"
    return default_image_tag(slug)


def _read_app_metadata(app_dir):
    try:
        with open(Path(app_dir) / COMPILE_METADATA_FILENAME, "r", encoding="utf-8") as f:
            metadata = json.load(f)
        return metadata if isinstance(metadata, dict) else None
    except (OSError, ValueError):
        return None


def _per_notebook_app_info(notebook_filename, notebook_path=None):
    """Status of the per-notebook compiled app of `notebook_filename`, or None
    when it has none. `notebook_path` (the file in UPLOAD_DIR) enables the
    "notebook_changed_since_compile" check. Never reveals filesystem paths."""
    app_dir = Path(GENERATED_APPS_DIR) / _notebook_app_id(notebook_filename)
    if not app_dir.is_dir():
        return None
    metadata = _read_app_metadata(app_dir)
    if metadata is None:
        return {"status": "incomplete", "compiled_at": None, "compiled_version_id": None,
                "notebook_changed_since_compile": None}
    recorded = metadata.get("source_notebook_sha256")
    changed = None
    if recorded and notebook_path is not None and Path(notebook_path).is_file():
        changed = hash_notebook_file(notebook_path) != recorded
    return {
        "status": "compiled",
        "compiled_at": metadata.get("compiled_at"),
        "compiled_version_id": metadata.get("compiled_version_id"),
        "notebook_changed_since_compile": changed,
    }


def _list_per_notebook_apps():
    """One entry per app directory under GENERATED_APPS_DIR."""
    root = Path(GENERATED_APPS_DIR)
    if not root.is_dir():
        return []
    apps = []
    for app_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        metadata = _read_app_metadata(app_dir)
        source = (metadata or {}).get("source_notebook")
        notebook = Path(source).name if source else None
        info = {"app_id": app_dir.name, "notebook": notebook, "status": "compiled" if metadata else "incomplete",
                "compiled_at": (metadata or {}).get("compiled_at"),
                "compiled_version_id": (metadata or {}).get("compiled_version_id"),
                "notebook_exists": bool(notebook) and (Path(UPLOAD_DIR) / notebook).is_file()}
        apps.append(info)
    return apps


def _diagnostic_fields(inspection, endpoint_paths=None):
    """The compiler diagnostics every inspection-shaped response shares:
    background endpoints inferred from names (not by a directive) and the
    human-readable startup warnings (directive typos, import-time hazards,
    cells that errored or are not valid Python). `endpoint_paths` limits the
    inferred list to endpoints that are really exposed."""
    inferred = inspection.get("inferred_background") or []
    if endpoint_paths is not None:
        exposed = {path.lstrip("/") for path in endpoint_paths}
        inferred = [name for name in inferred if name in exposed]
    return {
        "inferred_background": inferred,
        "startup_warnings": startup_warning_lines(inspection),
    }


_COMPANION_EXTENSIONS = frozenset({
    ".csv", ".tsv", ".json", ".jsonl", ".ndjson", ".txt", ".md", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".xml", ".sql",
    ".parquet", ".feather", ".arrow", ".xlsx", ".xls", ".pkl", ".pickle", ".joblib", ".npy", ".npz", ".h5", ".hdf5",
    ".pt", ".pth", ".onnx", ".bin", ".safetensors", ".pb", ".tflite", ".sav", ".model", ".vocab", ".spm",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".wav", ".mp3", ".py",
})
_MAX_COMPANION_FILES = 500


def _companion_dir(filename):
    """Where `filename`'s companion data/model files live: a folder of its own beside the
    notebook, so two notebooks reading "data.csv" never share or overwrite a file."""
    return Path(UPLOAD_DIR) / f".{os.path.basename(filename)}.files"


def _remove_companion_files(filename):
    shutil.rmtree(_companion_dir(filename), ignore_errors=True)


def _list_companion_files(filename):
    root = _companion_dir(filename)
    if not root.is_dir():
        return []
    return [
        {"path": p.relative_to(root).as_posix(), "bytes": p.stat().st_size}
        for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink()
    ]


def _companion_candidates(archive, entry_name):
    """Archive members that belong to the notebook at `entry_name`: every non-notebook file in
    its folder (or anywhere, for a notebook at the archive root), as (member, relative path)."""
    folder = posixpath.dirname(entry_name)
    prefix = folder + "/" if folder else ""
    exported_metadata = {"tags.json", "description.txt", "source_url.json"}  # this tool's own export entries
    for info in archive.infolist():
        name = info.filename
        if name.endswith("/") or name.startswith("versions/") or name.endswith(".ipynb"):
            continue
        if name in exported_metadata or name.startswith(("tags/", "description/", "source_url/")):
            continue
        if prefix and not name.startswith(prefix):
            continue
        yield info, name[len(prefix):]


def _store_companion_files(archive, entry_name, filename, dry_run):
    """Store the files that travel with a notebook in an archive. Returns
    (stored [{"path","bytes"}], skipped [{"path","reason"}]); nothing is written on a dry run.
    Each notebook gets its own copy, so notebooks sharing an archive folder stay independent."""
    from backend.compiler import max_shipped_data_bytes

    limit = max_shipped_data_bytes()
    stored, skipped, seen, total = [], [], set(), 0
    staging = Path(UPLOAD_DIR) / f".{filename}.files.{uuid.uuid4().hex}.tmp"

    def skip(path, reason):
        skipped.append({"path": path, "reason": reason})

    try:
        for info, relative in _companion_candidates(archive, entry_name):
            parts = posixpath.normpath(relative).split("/")
            if (
                relative.startswith("/") or "\\" in relative or "\0" in relative
                or ".." in relative.split("/") or any(part in ("", ".") for part in parts) or posixpath.normpath(relative) != relative
            ):
                skip(relative, "unsafe path")
                continue
            if stat.S_ISLNK(info.external_attr >> 16):
                skip(relative, "symbolic links are not imported")
                continue
            if Path(relative).suffix.lower() not in _COMPANION_EXTENSIONS:
                skip(relative, "unsupported file type")
                continue
            key = relative.lower()
            if key in seen:
                skip(relative, "duplicate name (names are compared case-insensitively)")
                continue
            if len(stored) >= _MAX_COMPANION_FILES:
                skip(relative, f"more than {_MAX_COMPANION_FILES} companion files")
                continue
            if info.file_size > limit or total + info.file_size > limit:
                skip(relative, f"exceeds the {limit} byte limit for a notebook's companion files")
                continue
            if dry_run:
                data = None
            else:
                with archive.open(info) as member:
                    data = member.read(limit + 1)
                if len(data) > info.file_size or total + len(data) > limit:
                    skip(relative, "its real size is larger than the archive declared or over the limit")
                    continue
                target = staging / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            seen.add(key)
            total += info.file_size if data is None else len(data)
            stored.append({"path": relative, "bytes": info.file_size if data is None else len(data)})
        if not dry_run and stored:
            # A re-import replaces the previous set; the old one stays until the new one is in place.
            _swap_companion_dir(_companion_dir(filename), staging)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return stored, skipped


def _with_companion_files(func):
    """Run a route that reads a notebook so the files it reads are looked up in that notebook's
    own companion folder."""
    from backend.compiler import companion_data_directory

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        data = kwargs.get("data", args[0] if args else None)
        name = data.get("notebook_path") if isinstance(data, dict) else None
        if isinstance(name, str) and name:
            directory = _companion_dir(name)
            if directory.is_dir():
                with companion_data_directory(directory):
                    return func(*args, **kwargs)
        return func(*args, **kwargs)

    return wrapper


_LIFECYCLE_LOCKS = {}
_LIFECYCLE_GUARD = threading.Lock()


@contextlib.contextmanager
def _notebook_lifecycle(*filenames):
    """Hold the lifecycle lock of each named notebook (compile, delete and rename of one
    notebook exclude each other; different notebooks never wait for each other).

    Locks are re-entrant and always taken in sorted name order, so two operations that
    each need several notebooks (a rename needs the old and the new name) cannot
    deadlock. They are held for the process lifetime: one small lock per distinct name."""
    names = sorted({os.path.basename(n) for n in filenames if isinstance(n, str) and n})
    locks = []
    with _LIFECYCLE_GUARD:
        for name in names:
            locks.append(_LIFECYCLE_LOCKS.setdefault(name, threading.RLock()))
    for lock in locks:
        lock.acquire()
    try:
        yield
    finally:
        for lock in reversed(locks):
            lock.release()


def _remove_notebook_app(notebook_filename):
    """Delete the per-notebook compiled app that belongs to `notebook_filename`
    (see _generated_root), if there is one. Returns whether a directory was
    removed. Only ever touches the directory derived from that exact name
    under GENERATED_APPS_DIR, and never raises: an app that cannot be
    removed is logged and left for DELETE /api/generated, rather than
    failing the notebook operation that triggered it."""
    try:
        root = Path(GENERATED_APPS_DIR).resolve()
        target = (root / _notebook_app_id(notebook_filename)).resolve()
        if target.parent != root or not target.is_dir():
            return False
        with _notebook_lifecycle(notebook_filename):
            shutil.rmtree(target)
        return True
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "could not remove the compiled app of %s: %s", notebook_filename, exc
        )
        return False


def _generated_root(notebook=None, create=False):
    """GENERATED_DIR itself, or the notebook-specific compiled-app directory
    when `notebook` (an uploaded notebook's filename) is given."""
    if not notebook:
        return GENERATED_DIR
    if (
        not isinstance(notebook, str)
        or os.path.basename(notebook) != notebook
        or "\\" in notebook
        or notebook in (".", "..")
        or not notebook.lower().endswith(".ipynb")
    ):
        raise HTTPException(
            status_code=400,
            detail="notebook must be a single .ipynb filename, not a path",
        )
    root = os.path.join(GENERATED_APPS_DIR, _notebook_app_id(notebook))
    if create:
        os.makedirs(root, exist_ok=True)
    return root



# --- Governance audit for notebook lifecycle operations -------------------------------------
# Compile and deploy are audited by _audited below; destructive and state-changing notebook
# operations are recorded here by decorating their routes. One record per affected notebook
# (a batch yields one per entry), written after the operation so a failed or refused operation
# is represented as a failure, and an audit-storage failure never changes the operation's own
# response. Dry runs change nothing and record nothing.


def _notebook_uid_path(filename):
    return Path(UPLOAD_DIR) / f".{filename}.uid"


def _notebook_uid(filename, create=False):
    """The notebook's stable identity: it survives renames, so history can follow the notebook
    rather than its current filename. Created lazily the first time the notebook is audited."""
    path = _notebook_uid_path(filename)
    try:
        value = path.read_text().strip()
        if re.fullmatch(r"[0-9a-f]{32}", value):
            return value
    except OSError:
        pass
    if not create or not (Path(UPLOAD_DIR) / filename).is_file():
        return None
    value = uuid.uuid4().hex
    try:
        path.write_text(value)
    except OSError:
        return None
    return value


def _move_notebook_uid(old, new, uid):
    if uid is None:
        return
    try:
        _notebook_uid_path(new).write_text(uid)
        _notebook_uid_path(old).unlink(missing_ok=True)
    except OSError:
        pass


def _lifecycle_event(request, action, notebook, outcome, metadata=None, resource=None):
    """Append one lifecycle record; returns {"sequence", "record_hash"} (None if it could not be
    written). Never raises."""
    try:
        from backend.observability.deployment_governance_api import _build_audit_service

        meta = {"notebook": notebook, **(metadata or {})}
        key = request.headers.get("Idempotency-Key") if request is not None else None
        if key is not None and not _IDEMPOTENCY_KEY.match(key):
            key = None
        fields = dict(
            action=action,
            actor=getattr(getattr(request, "state", None), "dashboard_actor", None) or "dashboard",
            resource=resource or (f"notebook:{notebook}" if notebook else "generated"),
            outcome=outcome,
            metadata=meta,
        )
        service = _build_audit_service()
        if key is None:
            written = service.record(**fields)
        else:
            subject = notebook or resource or ""
            written, _created = service.record_once(idempotency_key=f"{key}:{subject}:{outcome}", **fields)
        return {"sequence": written.sequence, "record_hash": written.record_hash}
    except Exception as exc:  # noqa: BLE001 - auditing must not break the operation
        if not getattr(exc, "audit_failure_counted", False):
            from backend.observability.deployment_governance_audit_health import audit_health

            audit_health.record_failure(exc)
        logging.getLogger("uvicorn.error").warning("governance audit record failed (%s)", type(exc).__name__)
        return None


def _lifecycle_audited(action, *, name=None, batch=False, resource=None, extra=None, when=None):
    """Decorate a route so its outcome is recorded in the governance audit trail.

    name(kwargs, result) -> the notebook the record is about (None for non-notebook resources);
    batch=True records one entry per item of result["results"]; extra(kwargs, result) adds
    provenance; when(kwargs, result) -> False skips recording (e.g. an upload that overwrote
    nothing). Dry runs are never recorded."""
    import inspect

    def decorate(func):
        signature = inspect.signature(func)

        def dry(kwargs):
            data = kwargs.get("data")
            return bool(kwargs.get("dry_run") or (isinstance(data, dict) and data.get("dry_run")))

        def record(request, kwargs, result, error):
            """Write the record(s); returns the reference of the single record (None for a batch,
            a dry run, or when nothing could be written)."""
            if dry(kwargs):
                return None
            try:
                if error is not None:
                    notebook = name(kwargs, None) if name else None
                    return _lifecycle_event(request, action, notebook, "failure",
                                            {"error": str(getattr(error, "detail", error))[:300],
                                             **(extra(kwargs, None) if extra else {})}, resource)
                if when is not None and not when(kwargs, result):
                    return None
                if batch and isinstance(result, dict) and isinstance(result.get("deleted_filenames"), list):
                    for deleted in result["deleted_filenames"]:
                        if isinstance(deleted, str):
                            _lifecycle_event(request, action, deleted, "success", None, resource)
                    return None
                if batch:
                    for entry in (result or {}).get("results", []) if isinstance(result, dict) else []:
                        if isinstance(entry, dict) and isinstance(entry.get("filename"), str):
                            ok = entry.get("status") == "success"
                            meta = {k: entry[k] for k in ("new_filename", "version_id", "trash_id") if isinstance(entry.get(k), str)}
                            if not ok:
                                meta["error"] = str(entry.get("error") or entry.get("detail") or entry.get("status"))[:300]
                            notebook = entry["filename"]
                            if "new_filename" in meta and ok:
                                meta["from"], notebook = notebook, meta["new_filename"]
                            _lifecycle_event(request, action, notebook, "success" if ok else "failure", meta, resource)
                    return None
                return _lifecycle_event(request, action, name(kwargs, result) if name else None, "success",
                                        extra(kwargs, result) if extra else None, resource)
            except Exception:  # noqa: BLE001
                logging.getLogger("uvicorn.error").warning("governance audit record failed")
                return None

        def attach(result, ref, response):
            """A single operation's record reference travels in the X-Governance-Audit-Sequence
            header (failures carry it too), so the response body keeps its existing shape."""
            if ref is not None and response is not None and not batch:
                response.headers["X-Governance-Audit-Sequence"] = str(ref["sequence"])
            return result

        def prepare(kwargs):
            """Remember the identity of the notebooks about to be renamed so it can follow them."""
            if action != "notebook.rename":
                return {}
            data = kwargs.get("data") or {}
            olds = [e.get("filename") for e in data.get("entries", []) if isinstance(e, dict)] if batch else [kwargs.get("filename")]
            return {o: _notebook_uid(o, create=True) for o in olds if isinstance(o, str)}

        def finish(uids, kwargs, result):
            if action != "notebook.rename" or dry(kwargs) or not isinstance(result, dict):
                return
            if batch:
                for entry in result.get("results", []):
                    if isinstance(entry, dict) and entry.get("status") == "success" and isinstance(entry.get("new_filename"), str):
                        _move_notebook_uid(entry["filename"], entry["new_filename"], uids.get(entry["filename"]))
            elif isinstance(result.get("new_filename"), str):
                _move_notebook_uid(kwargs.get("filename"), result["new_filename"], uids.get(kwargs.get("filename")))

        if inspect.iscoroutinefunction(func):
            @functools.wraps(func)
            async def wrapper(*args, request: Request = None, response: Response = None, **kwargs):
                uids = prepare(kwargs)
                try:
                    result = await func(*args, **kwargs)
                except BaseException as exc:
                    ref = record(request, kwargs, None, exc)
                    if ref is not None and isinstance(exc, HTTPException):
                        exc.headers = {**(exc.headers or {}), "X-Governance-Audit-Sequence": str(ref["sequence"])}
                    raise
                finish(uids, kwargs, result)
                return attach(result, record(request, kwargs, result, None), response)
        else:
            @functools.wraps(func)
            def wrapper(*args, request: Request = None, response: Response = None, **kwargs):
                uids = prepare(kwargs)
                try:
                    result = func(*args, **kwargs)
                except BaseException as exc:
                    ref = record(request, kwargs, None, exc)
                    if ref is not None and isinstance(exc, HTTPException):
                        exc.headers = {**(exc.headers or {}), "X-Governance-Audit-Sequence": str(ref["sequence"])}
                    raise
                finish(uids, kwargs, result)
                return attach(result, record(request, kwargs, result, None), response)

        params = list(signature.parameters.values())
        params.append(inspect.Parameter("request", inspect.Parameter.KEYWORD_ONLY, annotation=Request))
        params.append(inspect.Parameter("response", inspect.Parameter.KEYWORD_ONLY, annotation=Response))
        wrapper.__signature__ = signature.replace(parameters=params)
        return wrapper

    return decorate


def _uploaded_name(kwargs, result):
    return (result or {}).get("filename") if isinstance(result, dict) else None


@router.post("/upload")
@_lifecycle_audited("notebook.overwrite", name=_uploaded_name, when=lambda k, r: isinstance(r, dict) and r.get("overwritten") is True)
async def upload_notebook(
    file: UploadFile = File(...),
    overwrite: bool = False,
    tags: str = None,
    description: str = None,
    expected_sha256: str = None,
    dry_run: bool = False,
):
    """Upload a Jupyter notebook file.

    Streams to a temporary file inside UPLOAD_DIR first and only moves it
    into place -- atomically, via os.replace -- after it passes the same
    size and notebook-validity checks this endpoint already enforced.
    Previously the upload was written straight to its final
    "<filename>.ipynb" path as it streamed in: re-uploading a name that
    already existed overwrote the previous file's bytes immediately, before
    any validation ran, so an oversized or invalid re-upload permanently
    destroyed a previously good notebook with no way to recover it
    (confirmed: uploading garbage over an existing valid notebook silently
    replaced it, then deleted the garbage too on the validation-failure
    cleanup path, losing the original for good). There was also no way to
    even detect a same-name collision was about to happen.

    A same-named notebook is now rejected outright with 409 before the
    upload body is even read, unless the caller passes ?overwrite=true to
    confirm the replacement -- mirroring the explicit opt-in `deploy
    --push` already uses elsewhere in this codebase for another
    action with real, hard-to-undo consequences.

    An overwrite is no longer permanently destructive, either: the
    previous content is snapshotted (see
    _snapshot_current_notebook_version above) right before it's replaced,
    recoverable afterward via GET/POST
    /api/notebooks/{filename}/versions[/{version_id}[/restore]].

    "tags" (optional, a comma-separated list, validated via
    _parse_and_validate_tags_query_param above -- the identical query
    param POST /api/notebooks/import already accepts for the same
    reason) replaces this notebook's own tag set once the upload itself
    succeeds. Before this, tagging a notebook at upload time meant a
    separate PUT /api/notebooks/{filename}/tags round trip immediately
    after -- fine for a human clicking through a dashboard UI, but an
    unnecessary extra request for a script uploading and tagging in one
    logical step (e.g. seeding a "production" notebook that should never
    exist untagged, even for the instant between the two calls). An
    invalid "tags" value is rejected with 400 before the file itself is
    even read, so a malformed tag list can't cause a notebook to be
    uploaded successfully but silently left untagged.

    "description" (optional, validated via
    _validate_and_normalize_description above -- the identical check PUT
    /api/notebooks/{filename}/description's own "description" field
    already applies) replaces this notebook's own description once the
    upload itself succeeds, the same "set it at upload time instead of a
    separate round trip immediately after" reasoning "tags" above already
    gives, just for a notebook's freeform description instead of its
    tags. An invalid "description" value is rejected with 400 before the
    file itself is even read, the same way an invalid "tags" already is.

    "expected_sha256" (optional) rejects the upload with 400 if the
    uploaded content's own hash doesn't match -- see
    _save_uploaded_notebook's own docstring for exactly when this is
    checked and why. Every successful response (this endpoint's own, and
    -- since both are built on _save_uploaded_notebook -- POST
    /api/upload/batch's and POST /api/notebooks/import's own per-file
    "results" entries too) now also reports the uploaded content's own
    "sha256" regardless of whether "expected_sha256" was given, closing a
    smaller, related gap: before this, learning what a just-uploaded
    notebook's own content actually hashes to meant a separate GET
    /api/notebooks?sha256=<guess> round trip (and only if the caller
    already knew the hash to guess).

    "dry_run" (optional, default false) reports the exact same
    {"filename", "path", "overwritten", "sha256"} a real upload would --
    including the 409 a same-name collision without "overwrite": true
    would raise, and the 400 an "expected_sha256" mismatch would raise --
    without ever actually writing the notebook into UPLOAD_DIR.
    _save_uploaded_notebook's own "dry_run" already provides exactly this
    preview, and POST /api/notebooks/import already passes it through --
    but this endpoint, the one every other one of those ultimately
    exists to preview an upload *for*, never itself exposed it. Neither
    "tags" nor "description" are actually written under "dry_run", the
    same "a preview has no side effects" reasoning already applied to the
    upload itself.
    """

    normalized_tags = _parse_and_validate_tags_query_param(tags)

    normalized_description = (
        _validate_and_normalize_description(description)
        if description is not None else None
    )

    result = await _save_uploaded_notebook(
        file, overwrite, dry_run=dry_run, expected_sha256=expected_sha256
    )

    if normalized_tags is not None and not dry_run:
        _write_notebook_tags(result["filename"], normalized_tags)

    if normalized_description is not None and not dry_run:
        _write_notebook_description(result["filename"], normalized_description)

    result["dry_run"] = dry_run

    return result


@router.post("/upload/batch")
async def upload_notebooks_batch(
    files: List[UploadFile] = File(...),
    overwrite: bool = False,
    tags: str = None,
    description: str = None,
    dry_run: bool = False,
):
    """Upload several Jupyter notebook files in a single request.

    POST /api/upload only ever accepted one file per request -- uploading
    a whole batch of notebooks (an initial import, restoring several from
    a backup, seeding a demo environment, ...) meant one HTTP round trip
    per file, with a caller left to script that themselves. Reuses the
    exact same per-file validation and atomic-write logic as
    upload_notebook (see _save_uploaded_notebook above), so a notebook
    uploaded through either endpoint is validated, versioned on overwrite,
    and written identically.

    Unlike a plain loop of individual POST /api/upload calls, one bad file
    in the batch (invalid notebook content, an oversized file, a same-name
    collision without ?overwrite=true, ...) does not abort the rest: each
    file is processed independently, and "results" reports a
    {"filename", "status", ...} entry per file -- "success" with the same
    shape upload_notebook's own response has, or "error" with the
    HTTPException detail that file's own upload would have raised on its
    own. The response is always 200 (even if every file failed) since the
    batch request itself was handled successfully; "succeeded_count"/
    "failed_count" tell the caller how many of "results" landed which way
    without needing to scan the whole list themselves.

    "overwrite" applies uniformly to every file in the batch, the same
    single flag POST /api/upload itself takes -- there's no per-file
    override; a caller needing different overwrite behavior per file
    still needs separate requests for those.

    Bounded by MAX_BATCH_UPLOAD_FILES (default 50, configurable via
    NOTEBOOK_API_MAX_BATCH_UPLOAD_FILES) so a single request can't try to
    stream, validate, and write an unbounded number of notebooks at once.

    "tags" (optional, a comma-separated list, validated via
    _parse_and_validate_tags_query_param above) applies uniformly to
    every successfully-uploaded file in the batch, the same single flag
    "overwrite" itself already applies uniformly rather than per-file --
    the identical query param POST /api/upload and POST
    /api/notebooks/import already accept for a single upload/a zip
    import respectively, just shared across every file this endpoint
    uploads at once instead. Validated once, up front, as a
    whole-request 400 -- a malformed "tags" value is this request's own
    fault, not any one file's -- and never applied to a file that itself
    failed to upload.

    "description" (optional, validated via
    _validate_and_normalize_description above) is the identical uniform-
    across-the-batch counterpart for a notebook's own freeform
    description -- the same single query param POST /api/upload already
    accepts for one upload, applied to every successfully-uploaded file
    here instead. Also validated once, up front, as a whole-request 400,
    and never applied to a file that itself failed to upload.

    "dry_run" (optional, default false) reports the exact same per-file
    "results" a real batch upload would -- each file's own "success"
    (with "overwritten"/"sha256" exactly as a real upload would report)
    or "error" -- without writing a single one of them into UPLOAD_DIR.
    _save_uploaded_notebook's own "dry_run" already provides this per-
    file preview, and POST /api/notebooks/import already passes it
    through for a zip archive's own entries -- this closes the identical
    gap for a plain multi-file batch upload. Neither "tags" nor
    "description" are actually written under "dry_run", the same "a
    preview has no side effects" reasoning POST /api/upload's own
    "dry_run" already applies.
    """

    if len(files) > MAX_BATCH_UPLOAD_FILES:

        raise HTTPException(
            status_code=400,
            detail=(
                f"A batch upload accepts at most {MAX_BATCH_UPLOAD_FILES} "
                f"files at once (got {len(files)})."
            )
        )

    normalized_tags = _parse_and_validate_tags_query_param(tags)

    normalized_description = (
        _validate_and_normalize_description(description)
        if description is not None else None
    )

    results = []
    succeeded_count = 0
    failed_count = 0

    for file in files:

        try:

            result = await _save_uploaded_notebook(file, overwrite, dry_run=dry_run)

            if normalized_tags is not None and not dry_run:
                _write_notebook_tags(result["filename"], normalized_tags)

            if normalized_description is not None and not dry_run:
                _write_notebook_description(result["filename"], normalized_description)

            results.append(result)
            succeeded_count += 1

        except HTTPException as exc:

            results.append({
                "filename": file.filename,
                "status": "error",
                "detail": exc.detail,
            })
            failed_count += 1

    return {
        "status": "success",
        "dry_run": dry_run,
        "results": results,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
    }


@router.delete("/upload/temp-files")
def prune_stale_upload_temp_files(older_than_seconds: int = None, dry_run: bool = False):
    """Manually sweep UPLOAD_DIR for orphaned ".part" upload temp files
    and remove whichever ones are old enough, reporting what was found.

    _cleanup_stale_upload_temp_files (above) already reclaims these --
    but only ever as a side effect of the next POST /api/upload or
    /api/upload/batch call, since this codebase has no background
    scheduler of its own to run it any other way (see that function's own
    docstring). That self-heals a dashboard with steady upload traffic,
    but leaves a real gap for one without it: a dashboard that's only
    ever browsed, compiled, or deployed from for a while (no new
    uploads), or one that has upload traffic entirely disabled behind a
    read-only proxy, never runs that sweep again -- a `.part` file left
    behind by one crashed or interrupted upload (a killed container, a
    client that disconnected mid-stream) just sits in UPLOAD_DIR
    consuming disk forever, with no way to reclaim it short of an
    operator finding and deleting a hidden dot-file on the server by
    hand. Nothing else in this API surfaces these files either: they
    don't end in ".ipynb", so neither GET /api/notebooks nor GET
    /api/notebooks/storage (which only ever walks UPLOAD_DIR for ".ipynb"
    entries and their own ".versions" directories) counts them at all.

    "older_than_seconds" (optional) overrides STALE_UPLOAD_TEMP_FILE_SECONDS
    (the same age gate the opportunistic sweep uses) for this one call --
    an operator reclaiming space right now may want a shorter window than
    the default headroom that gate normally gives an in-flight upload,
    or a longer one to stay well clear of anything that might still be
    genuinely streaming. Defaults to STALE_UPLOAD_TEMP_FILE_SECONDS
    itself, so calling this with no arguments removes exactly what the
    next upload's own opportunistic sweep would have removed anyway.
    Must be non-negative; a negative value is rejected with 400 before
    UPLOAD_DIR is ever scanned.

    "dry_run" (optional, default false) reports the exact same
    "deleted_files"/"deleted_count"/"reclaimed_bytes" a real sweep would,
    without removing a single file -- the identical preview DELETE
    /api/notebooks/versions' own "dry_run" already provides for that
    endpoint's own irreversible bulk deletion, applied here to this
    dashboard's own orphaned temp files instead. The top-level response's
    own "dry_run" field echoes back whether this call actually deleted
    anything.

    Never touches a ".part" file younger than the threshold -- the same
    age gate _cleanup_stale_upload_temp_files already enforces, so this
    can never race a large or merely slow upload that is itself still
    genuinely streaming into its own temp file.
    """

    if older_than_seconds is None:
        older_than_seconds = STALE_UPLOAD_TEMP_FILE_SECONDS
    elif older_than_seconds < 0:

        raise HTTPException(
            status_code=400,
            detail="older_than_seconds must be a non-negative integer"
        )

    deleted_files = []
    reclaimed_bytes = 0

    for entry, size_bytes, age_seconds in _stale_upload_temp_file_entries(older_than_seconds):

        if not dry_run:
            entry.unlink(missing_ok=True)

        deleted_files.append({
            "filename": entry.name,
            "size_bytes": size_bytes,
            "age_seconds": int(age_seconds),
        })
        reclaimed_bytes += size_bytes

    return {
        "status": "success",
        "dry_run": dry_run,
        "older_than_seconds": older_than_seconds,
        "deleted_files": deleted_files,
        "deleted_count": len(deleted_files),
        "reclaimed_bytes": reclaimed_bytes,
    }


def _verify_expected_archive_sha256(zip_bytes, expected_sha256):
    """Raise HTTPException(400) unless `expected_sha256` (when given) is
    exactly `zip_bytes`'s own sha256 -- the archive-level counterpart to
    _save_uploaded_notebook's own "expected_sha256" check for a single
    notebook's raw content.

    GET /api/notebooks/export and GET /api/notebooks/{filename}/versions/
    export already hand a caller an "X-Bundle-SHA256" for the exact same
    archive POST /api/notebooks/import and POST
    /api/notebooks/{filename}/versions/import each restore from -- but
    neither import endpoint ever checked a caller's own copy of that
    value against what it actually received, unlike every other
    upload/download pair in this project that already closes this exact
    "did I get exactly the bytes I meant to" gap (POST /api/upload's own
    "expected_sha256", GET /api/download's "X-Bundle-SHA256" paired with
    `remote-build --expected-sha256`, ...). A caller restoring a backup
    (disaster recovery, migrating to a new server) that was itself
    corrupted in transit, or that a script fetched the wrong file for,
    previously found out the hard way -- content silently different from
    what a caller thought was restored -- rather than a clean 400 up
    front.

    Compared case-insensitively against sha256's own always-lowercase
    hexdigest, the same tolerance _save_uploaded_notebook's identical
    check already extends to a caller's own locally-computed value.
    Checked only after `zip_bytes` is already confirmed to be a
    syntactically valid zip archive (both call sites open it with
    zipfile.ZipFile first) -- a malformed upload is still reported as
    that specific, more actionable error, not a bare hash mismatch,
    regardless of whether "expected_sha256" was given, the identical
    ordering _save_uploaded_notebook's own check already follows relative
    to its own load_notebook validation.
    """
    if expected_sha256 is None:
        return

    actual_sha256 = hashlib.sha256(zip_bytes).hexdigest()

    if expected_sha256.lower() != actual_sha256:

        raise HTTPException(
            status_code=400,
            detail=(
                f"Uploaded archive does not match expected_sha256: "
                f"expected {expected_sha256}, got {actual_sha256}"
            )
        )


@router.post("/notebooks/import")
async def import_notebooks(
    file: UploadFile = File(...),
    overwrite: bool = False,
    tags: str = None,
    description: str = None,
    dry_run: bool = False,
    expected_sha256: str = None,
):
    """Upload every .ipynb file bundled inside a single .zip archive --
    the counterpart to GET /api/notebooks/export, which produces exactly
    this kind of archive from a set of already-uploaded notebooks.

    POST /api/upload/batch already accepts several notebooks in one
    request, but only as separate multipart file parts a caller has to
    construct itself, one per notebook -- restoring an export produced by
    GET /api/notebooks/export (or any other .zip a caller already has,
    e.g. downloaded from a teammate or pulled from a backup) meant
    unzipping it locally first and re-uploading each extracted .ipynb
    individually or via /upload/batch, rather than handing the archive
    itself to this API directly.

    Each entry's filename is taken from its own basename within the
    archive -- "subdir/a.ipynb" is imported as "a.ipynb", exactly like
    the flat, non-nested namespace GET /api/notebooks and every other
    endpoint in this file already assume for UPLOAD_DIR -- so a zip
    that happens to bundle its notebooks inside a folder (as most zip
    tools do by default when archiving a directory) still imports
    cleanly, and no entry can use ".." or an absolute path segment to
    escape UPLOAD_DIR: only the basename is ever used to build the
    resulting filename, exactly as if that name had been typed directly
    into upload_notebook's own "file.filename" field. Non-".ipynb"
    entries (a README, a directory entry, ...) are silently skipped
    rather than rejecting the whole archive over content this endpoint
    never claimed to import anyway.

    An entry under a "versions/<filename>/" prefix -- the exact layout
    GET /api/notebooks/export's own "include_versions" query param
    already produces -- is never imported as a standalone notebook of its
    own; instead, once its owning "<filename>" has itself been
    successfully imported (matched by that same basename this endpoint
    already resolves every other entry's own resulting filename by), it's
    restored into that notebook's own version history via the identical
    _restore_version_snapshots_from_archive POST
    /api/notebooks/{filename}/versions/import already uses, under the
    lock every other write into a notebook's own version history already
    holds. Before this, an "include_versions" archive fed back into this
    endpoint had every one of its own version snapshots imported as its
    own confusingly-named, unrelated top-level "notebook" instead (each
    one's own basename ends in ".ipynb" too, so nothing here previously
    told them apart from a real one) -- this closes that gap, completing
    the round trip GET /api/notebooks/export?include_versions=true's own
    docstring already promises. "restored_version_count" reports how many
    of a given entry's own version snapshots this restored, 0 for a
    notebook the archive carried no "versions/<filename>/" entries for
    (including every ordinary, non-"include_versions" archive) -- never
    present on an entry that itself failed to import, the same "only a
    successfully-saved notebook gets follow-up side effects" reasoning
    "tags" below already follows.

    Reuses _save_uploaded_notebook -- the exact same validation, atomic
    write, and pre-overwrite versioning upload_notebook and
    upload_notebooks_batch already apply per file -- by wrapping each
    entry's bytes in its own in-memory UploadFile, so a notebook imported
    this way is indistinguishable on disk from one uploaded any other way.
    Follows upload_notebooks_batch's own "one bad entry doesn't abort the
    batch" contract identically: a malformed notebook, an oversized entry,
    or a same-name collision without "?overwrite=true" is reported as its
    own {"filename", "status": "error", "detail"} result rather than
    failing every other entry in the archive.

    Bounded by the same MAX_BATCH_UPLOAD_FILES POST /api/upload/batch
    already enforces, for the identical reason: an archive can bundle far
    more entries than a multipart request practically would, and without
    a cap this could try to validate and write an unbounded number of
    notebooks from a single small .zip.

    "tags" (optional, a comma-separated list -- the same query-string
    format GET /api/notebooks/export's own "filenames" already uses)
    replaces every successfully-imported notebook's own tag set with it,
    via the identical _validate_and_normalize_tags/_write_notebook_tags
    pair PUT /api/notebooks/{filename}/tags itself calls -- so, e.g., a
    whole GET /api/notebooks/export?tag=production archive can be
    re-imported elsewhere with "production" already applied, in the same
    request, rather than a separate POST /api/notebooks/tags-batch
    round trip afterward naming every filename the import just produced.
    An invalid "tags" value (see _validate_and_normalize_tags) is
    rejected with 400 up front, before any entry in the archive is even
    read -- the request's own fault, not any one entry's, the same
    reasoning a malformed "entries" shape is already a whole-request 400
    on POST /api/notebooks/tags-batch. Never applied to an entry that
    itself failed to import: its own {"filename", "status": "error"}
    result is unaffected, and no tags sidecar file is written for a
    notebook that was never actually saved.

    "description" (optional, validated via
    _validate_and_normalize_description above) is the identical
    apply-to-every-successfully-imported-entry counterpart for a
    notebook's own freeform description -- the same single query param
    POST /api/upload/batch already accepts for its own batch, applied
    uniformly to every entry this import produces instead. Also
    validated once, up front (a bad value is a whole-request 400 before
    any entry is read), and never applied to an entry that itself failed
    to import.

    Each entry's own archived tags/description -- GET
    /api/notebooks/export's own "tags/<filename>.json"/
    "description/<filename>.txt" (see
    _notebook_metadata_archive_entry_names above) -- are restored
    automatically for any entry "tags"/"description" above doesn't
    already cover: those two remain a single value applied uniformly
    across the whole batch (unchanged from before this), but an entry
    the archive itself carries no override for now gets its own
    previously-exported tags/description back instead of reading back
    completely untagged and undescribed, the exact gap GET
    /api/notebooks/export's own docstring now describes closing on the
    export side. "restored_tags"/"restored_description" report what was
    actually restored *from the archive* for that entry -- null when the
    archive carried nothing for that field, or when "tags"/"description"
    above took precedence over it instead -- never present on an entry
    that itself failed to import, the same "only a successfully-saved
    notebook gets follow-up side effects" reasoning "restored_version_count"
    already follows.

    "dry_run" (optional, default false) reports the exact same per-entry
    "results" a real import would -- each entry's own "success" (with
    "overwritten", "restored_version_count", "restored_tags", and
    "restored_description" all reflecting exactly what a real import
    would do) or "error" (the identical HTTPException detail a real
    import of that entry would raise, e.g. 409 for a same-name collision
    without "overwrite": true, or 400 for a malformed notebook) --
    without saving a single notebook, applying "tags"/"description" to
    one, or restoring a single version snapshot. Every other endpoint in
    this file that discovers a batch's own affected set for itself before
    committing to it -- POST /api/notebooks/tags-batch, POST
    /api/notebooks/{filename}/versions/copy-batch, POST
    /api/notebooks/copy-batch -- already offers this preview; this
    endpoint discovers its own batch from the archive itself (unlike a
    caller-supplied "filenames"/"entries" list, an uploaded .zip's own
    contents aren't known to the caller until this endpoint reads them)
    and writes real files on disk, yet previously had no way to preview
    what an import would do -- e.g. which entries would collide with an
    already-uploaded notebook -- before every valid entry in the archive
    was already written.

    "expected_sha256" (optional) rejects the whole import with 400 if the
    uploaded archive's own bytes don't match -- see
    _verify_expected_archive_sha256's own docstring for why this closes
    the same "did I get exactly the bytes I meant to" gap POST
    /api/upload's identical query param already closes for a single
    notebook, applied here to GET /api/notebooks/export's own
    "X-Bundle-SHA256". Checked even under "dry_run" -- it's a read-only
    comparison against bytes already read into memory, not one of the
    writes "dry_run" itself exists to skip.
    """

    if not file.filename.endswith(".zip"):

        raise HTTPException(
            status_code=400,
            detail="File must be a .zip archive"
        )

    normalized_tags = _parse_and_validate_tags_query_param(tags)

    normalized_description = (
        _validate_and_normalize_description(description)
        if description is not None else None
    )

    try:

        zip_bytes = await _read_uploaded_archive(file)

    except HTTPException:

        raise

    except Exception as e:

        raise HTTPException(
            status_code=500,
            detail=str(e)
        )

    try:

        archive = zipfile.ZipFile(io.BytesIO(zip_bytes))

    except zipfile.BadZipFile:

        raise HTTPException(
            status_code=400,
            detail="Uploaded file is not a valid zip archive"
        )

    _verify_expected_archive_sha256(zip_bytes, expected_sha256)

    notebook_entries = [
        name for name in archive.namelist()
        if (
            name.endswith(".ipynb")
            and not name.endswith("/")
            and not name.startswith("versions/")
        )
    ]

    if not notebook_entries:

        raise HTTPException(
            status_code=400,
            detail="Zip archive contains no .ipynb files"
        )

    if len(notebook_entries) > MAX_BATCH_UPLOAD_FILES:

        raise HTTPException(
            status_code=400,
            detail=(
                f"A zip import accepts at most {MAX_BATCH_UPLOAD_FILES} "
                f".ipynb files at once (got {len(notebook_entries)})."
            )
        )

    # Groups every "versions/<filename>/<version_id>" entry (the layout
    # GET /api/notebooks/export?include_versions=true produces) by its own
    # owning "<filename>" -- matched below against each entry's own
    # resulting basename, the identical name notebook_entries' own import
    # loop already resolves it by. A path with any other shape under
    # "versions/" (not exactly "versions/<filename>/<version_id>") is
    # skipped rather than guessed at.
    version_entries_by_filename = {}

    for name in archive.namelist():

        if not name.startswith("versions/") or name.endswith("/"):
            continue

        parts = name.split("/")

        if len(parts) != 3 or not parts[1] or not parts[2]:
            continue

        version_entries_by_filename.setdefault(parts[1], []).append(name)

    results = []
    succeeded_count = 0
    failed_count = 0

    for entry_name in notebook_entries:

        filename = os.path.basename(entry_name)

        try:

            entry_bytes = _read_archive_member(archive, entry_name)

            upload_file = UploadFile(
                file=io.BytesIO(entry_bytes), filename=filename
            )

            result = await _save_uploaded_notebook(upload_file, overwrite, dry_run=dry_run)

            archived_tags, archived_description, archived_source_url = (
                _read_notebook_metadata_from_archive(
                    archive, *_notebook_metadata_archive_entry_names(result["filename"])
                )
            )

            tags_to_apply = (
                normalized_tags if normalized_tags is not None else archived_tags
            )
            description_to_apply = (
                normalized_description if normalized_description is not None
                else archived_description
            )

            if tags_to_apply is not None and not dry_run:
                _write_notebook_tags(result["filename"], tags_to_apply)

            if description_to_apply is not None and not dry_run:
                _write_notebook_description(result["filename"], description_to_apply)

            if archived_source_url is not None and not dry_run:
                _write_notebook_source_url(result["filename"], archived_source_url)

            # Reports what was actually restored *from the archive* --
            # null when there was nothing archived for this entry, or
            # when an explicit "tags"/"description" query param took
            # precedence over it instead -- never what "tags_to_apply"/
            # "description_to_apply" above ended up being applied, so a
            # caller can tell the two sources apart from the response
            # alone rather than having to already know which of "tags"/
            # "description" it itself passed. "restored_source_url" has
            # no such query-param override to defer to (the same "no
            # override concept" reasoning POST /api/notebooks/{filename}/copy
            # already applies to source_url), so it's simply what the
            # archive carried, or null.
            companion_files, companion_skipped = _store_companion_files(
                archive, entry_name, result["filename"], dry_run
            )
            result["companion_files"] = companion_files
            result["companion_skipped"] = companion_skipped

            result["restored_tags"] = archived_tags if normalized_tags is None else None
            result["restored_description"] = (
                archived_description if normalized_description is None else None
            )
            result["restored_source_url"] = archived_source_url

            entry_version_names = version_entries_by_filename.get(result["filename"], [])

            if dry_run:

                result["restored_version_count"] = len({
                    os.path.basename(name)
                    for name in entry_version_names
                    if os.path.basename(name)
                })

            else:

                file_path = resolve_upload_path(result["filename"])
                versions_dir = _notebook_versions_dir(file_path.name)

                with _version_lock_for(file_path.name):
                    restored_version_ids = _restore_version_snapshots_from_archive(
                        archive, entry_version_names, versions_dir,
                    )

                result["restored_version_count"] = len(restored_version_ids)

            results.append(result)
            succeeded_count += 1

        except HTTPException as exc:

            results.append({
                "filename": filename,
                "status": "error",
                "detail": exc.detail,
            })
            failed_count += 1

    return {
        "status": "success",
        "dry_run": dry_run,
        "results": results,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
    }


def _reject_unsafe_import_url_host(url):
    """Raise HTTPException(400) unless `url` is http(s) and its hostname
    resolves to a publicly-routable address.

    POST /api/notebooks/import-url below fetches a caller-supplied URL
    from this server itself -- without this check, a caller could point
    it at http://169.254.169.254/ (a cloud metadata endpoint),
    http://localhost:<internal-port>/, or any other address only this
    server's own network can reach, turning it into an open proxy into
    infrastructure the caller would otherwise have no access to at all.
    Every non-http(s) scheme is rejected outright too ("file://",
    "gopher://", ...), the same class of request-forgery surface a raw
    caller-supplied URL always carries.

    Called for the original URL and, by _download_url_for_import below,
    again for every redirect hop it follows: a URL whose own host
    resolves safely can still 3xx a response to an unsafe one, and only
    re-checking every hop -- not just the first -- catches that.
    """
    parsed = urlsplit(url)

    if parsed.scheme not in ("http", "https"):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unsupported URL scheme '{parsed.scheme or url}': only "
                "http/https URLs may be imported."
            )
        )

    hostname = parsed.hostname

    if not hostname:
        raise HTTPException(
            status_code=400,
            detail="url must include a hostname"
        )

    try:
        addr_infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror as e:
        raise HTTPException(
            status_code=400,
            detail=f"Could not resolve host '{hostname}': {e}"
        )

    for _, _, _, _, sockaddr in addr_infos:

        if _import_ip_is_unsafe(sockaddr[0]):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"URL host '{hostname}' resolves to a non-public "
                    "address; only publicly-routable URLs may be imported."
                )
            )


async def _pinned_import_addresses(hostname, port):
    """Resolve `hostname` once, validate every address, and return them.

    _reject_unsafe_import_url_host resolves the name too, but httpx would then
    resolve it a second time when connecting, so a DNS answer that changes in
    between (DNS rebinding) could reach an internal address. The caller connects
    to one of the addresses returned here instead of the name, so the address
    that was validated is the address that is dialled.
    """
    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo, hostname, port, 0, socket.SOCK_STREAM
        )
    except socket.gaierror as e:
        raise HTTPException(
            status_code=400, detail=f"Could not resolve host '{hostname}': {e}"
        )

    addresses = list(dict.fromkeys(info[4][0] for info in infos))

    if not addresses or any(_import_ip_is_unsafe(a) for a in addresses):
        raise HTTPException(
            status_code=400,
            detail=(
                f"URL host '{hostname}' resolves to a non-public "
                "address; only publicly-routable URLs may be imported."
            )
        )

    return addresses


def _url_origin(url):
    """(scheme, hostname, port) for `url`, with a default port filled in
    per scheme when none is explicit -- used by _download_url_for_import
    below to decide whether a redirect hop still shares the original
    request's own origin, the same (scheme, host, port) triple a browser's
    own same-origin policy is built from. Filling in the default port
    (80 for http, 443 for https) means "http://example.com" and
    "http://example.com:80" compare equal, rather than a redirect that
    merely makes an implicit port explicit being wrongly treated as a
    cross-origin hop.
    """
    parsed = urlsplit(url)

    default_port = {"http": 80, "https": 443}.get(parsed.scheme)

    return (parsed.scheme, parsed.hostname, parsed.port or default_port)


@contextlib.asynccontextmanager
async def _stream_from_first_reachable(client, url, addresses, headers, extensions):
    """client.stream("GET", url) connecting to the first reachable validated
    address rather than letting httpx resolve the hostname itself. The Host
    header and TLS server name stay those of the original URL."""
    last_error = None

    async with contextlib.AsyncExitStack() as stack:
        for address in addresses:
            pinned = httpx.URL(url).copy_with(host=address)

            try:
                response = await stack.enter_async_context(client.stream(
                    "GET", pinned, headers=headers, extensions=extensions
                ))
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                last_error = e
                continue

            yield response
            return

    raise last_error


async def _download_url_for_import(url, headers=None, *, deadline=None):
    """_fetch_url_for_import under an overall wall-clock deadline (an event
    loop time, default now + URL_IMPORT_TOTAL_SECONDS): past it the fetch is
    cancelled and the caller gets a 504, however slowly the server drips."""
    loop = asyncio.get_running_loop()
    if deadline is None:
        deadline = loop.time() + URL_IMPORT_TOTAL_SECONDS
    remaining = deadline - loop.time()
    timed_out = HTTPException(
        status_code=504,
        detail=(
            f"Fetching '{url}' did not finish within the import deadline "
            f"(NOTEBOOK_API_URL_IMPORT_TOTAL_SECONDS={URL_IMPORT_TOTAL_SECONDS:g}, "
            f"NOTEBOOK_API_URL_IMPORT_BATCH_TOTAL_SECONDS={URL_IMPORT_BATCH_TOTAL_SECONDS:g})"
        )
    )
    if remaining <= 0:
        raise timed_out
    try:
        return await asyncio.wait_for(_fetch_url_for_import(url, headers), remaining)
    except asyncio.TimeoutError:
        raise timed_out from None


async def _fetch_url_for_import(url, headers=None):
    """Fetch `url`'s full response body into memory for POST
    /api/notebooks/import-url below, capped at MAX_UPLOAD_BYTES -- the
    same limit POST /api/upload's own streamed write already enforces,
    checked here as each chunk arrives (not only against a possibly-
    absent or dishonest Content-Length header) so a remote server can't
    exhaust this process's memory by simply streaming more than that.

    Returns (final_url, content_bytes) -- final_url is `url` itself, or
    wherever a redirect chain (see below) actually landed; it's what
    _derive_import_url_filename falls back to for deriving a filename
    when the caller doesn't supply one explicitly, and what the response
    reports back as "source_url" so a caller can tell whether a redirect
    happened at all.

    follow_redirects is deliberately left at httpx's own default (False)
    and redirects are instead followed by hand, up to
    _URL_IMPORT_MAX_REDIRECTS hops: _reject_unsafe_import_url_host is
    re-run against every hop's own target before it's ever fetched, which
    httpx's own automatic redirect-following has no hook to do -- a
    public URL that 3xx's to an internal address must be caught exactly
    as if that internal address had been the original URL itself.

    `headers` (optional) is POST /api/notebooks/import-url's own caller-
    supplied "headers" -- an Authorization token for a private GitHub raw
    URL, or an API key an internal artifact server expects, neither of
    which this caller would otherwise have any way to attach to a fetch
    only this server itself performs. Only ever sent while a redirect hop
    still shares `url`'s own original (scheme, hostname, port) origin: a
    redirect to a different host, a different port, or even just a
    downgrade from https to http silently drops them for that hop and
    every one after it, the same one-way "never forward credentials
    across an origin change" discipline requests/browsers already apply
    to a redirected Authorization header -- without it, a host under an
    attacker's control (or simply a redirect chain ending somewhere the
    caller never intended, or an on-path attacker forcing a downgrade to
    plaintext) could 3xx this request to itself and receive a secret the
    caller only ever meant for the URL they actually gave.
    """
    current_url = url
    original_origin = _url_origin(url)

    try:

        async with httpx.AsyncClient(
            follow_redirects=False, timeout=URL_IMPORT_TIMEOUT_SECONDS
        ) as client:

            for _ in range(_URL_IMPORT_MAX_REDIRECTS + 1):

                # getaddrinfo blocks: keep it off the event loop so a slow
                # DNS answer cannot stall every other dashboard request.
                await asyncio.to_thread(_reject_unsafe_import_url_host, current_url)

                request_headers = (
                    headers
                    if headers and _url_origin(current_url) == original_origin
                    else None
                )

                parts = urlsplit(current_url)
                port = parts.port or (443 if parts.scheme == "https" else 80)
                addresses = await _pinned_import_addresses(parts.hostname, port)
                request_headers = {**(request_headers or {}), "Host": parts.netloc.rsplit("@", 1)[-1]}
                extensions = {"sni_hostname": parts.hostname} if parts.scheme == "https" else {}

                async with _stream_from_first_reachable(
                    client, current_url, addresses, request_headers, extensions
                ) as response:

                    if response.status_code in (301, 302, 303, 307, 308):

                        location = response.headers.get("location")

                        if not location:
                            raise HTTPException(
                                status_code=400,
                                detail=(
                                    f"Redirect from '{current_url}' had no "
                                    "Location header"
                                )
                            )

                        current_url = urljoin(current_url, location)
                        continue

                    if response.status_code != 200:
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"Fetching '{current_url}' failed with "
                                f"status {response.status_code}"
                            )
                        )

                    content_length = response.headers.get("content-length")

                    if content_length is not None:

                        try:
                            declared_too_large = int(content_length) > MAX_UPLOAD_BYTES
                        except ValueError:
                            declared_too_large = False

                        if declared_too_large:
                            raise HTTPException(
                                status_code=413,
                                detail=(
                                    "URL content-length exceeds the "
                                    f"maximum upload size of "
                                    f"{MAX_UPLOAD_BYTES} bytes"
                                )
                            )

                    buffer = bytearray()

                    async for chunk in response.aiter_bytes(_UPLOAD_CHUNK_BYTES):

                        buffer.extend(chunk)

                        if len(buffer) > MAX_UPLOAD_BYTES:
                            raise HTTPException(
                                status_code=413,
                                detail=(
                                    "Fetched content exceeds the maximum "
                                    f"upload size of {MAX_UPLOAD_BYTES} "
                                    "bytes"
                                )
                            )

                    return current_url, bytes(buffer)

    except httpx.HTTPError as e:
        raise HTTPException(
            status_code=502,
            detail=f"Could not fetch '{current_url}': {e}"
        )

    raise HTTPException(
        status_code=400,
        detail=(
            f"Too many redirects (> {_URL_IMPORT_MAX_REDIRECTS}) fetching "
            f"'{url}'"
        )
    )


def _derive_import_url_filename(url, explicit_filename):
    """The filename POST /api/notebooks/import-url below saves a fetched
    notebook under -- `explicit_filename` if given, otherwise the last
    path segment of `url` itself (mirroring how a browser's own "Save
    As" dialog names a downloaded file), so a caller pulling a notebook
    from e.g. a GitHub raw URL or an S3 object URL doesn't have to name
    it a second time when the URL's own path already does.
    """
    if explicit_filename is not None:
        return explicit_filename

    candidate = urlsplit(url).path.rsplit("/", 1)[-1]

    if not candidate:
        raise HTTPException(
            status_code=400,
            detail=(
                "Could not derive a filename from url's own path; pass "
                '"filename" explicitly.'
            )
        )

    return candidate


@router.post("/notebooks/import-url")
async def import_notebook_from_url(data: dict):
    """Upload a notebook fetched from a URL this server itself downloads
    -- the counterpart to POST /api/upload for a notebook that already
    lives somewhere reachable over http(s) (a GitHub raw URL, an S3/GCS
    object URL, an internal artifact server, ...) rather than a file a
    caller already has locally to hand over as a multipart upload.

    Before this, seeding a dashboard from such a URL was always a two-step,
    client-side round trip: download the file yourself, then POST it to
    /api/upload -- extra work for a script doing nothing with the
    downloaded bytes in between besides re-uploading them right back out,
    and outright impractical for a URL only the dashboard's own server
    (not wherever a caller happens to be running) can actually reach.

    Reuses _save_uploaded_notebook -- the exact same size cap, notebook-
    validity check, atomic write, and pre-overwrite versioning POST
    /api/upload itself goes through -- by handing it a real UploadFile
    wrapping the downloaded bytes in memory, the identical
    "UploadFile(file=io.BytesIO(...), filename=...)" adapter POST
    /api/notebooks/import already uses to reuse the same function for a
    .zip archive entry's own bytes instead of a genuine multipart part.

    "url" (required) is fetched via _download_url_for_import, which
    rejects a non-http(s) scheme or a hostname resolving to a private/
    loopback/internal address outright (see
    _reject_unsafe_import_url_host) -- without that, this endpoint would
    let any caller use this server as a proxy to probe or fetch from
    networks only the server itself has access to.

    "filename" (optional) names the notebook to save the fetched content
    as; omitted, it's derived from `url`'s own last path segment (see
    _derive_import_url_filename) -- either way it must end in ".ipynb",
    the same requirement _save_uploaded_notebook already enforces for
    POST /api/upload's own "file.filename".

    "headers" (optional, an object of string header names to string
    values -- at most _MAX_IMPORT_URL_HEADERS entries, each at most
    _MAX_IMPORT_URL_HEADER_LENGTH characters) is sent with the outbound
    fetch, so a private GitHub raw URL's own "Authorization: Bearer ..."
    or an internal artifact server's own API-key header can actually be
    attached to a fetch only this server performs -- before this, that
    was only reachable via the exact two-step "download it yourself,
    then POST /api/upload it" round trip this endpoint's own docstring
    already says it exists to avoid. Forwarded only to "url"'s own
    original host: a redirect to a different host silently drops them
    for that hop and every one after it (see _download_url_for_import's
    own docstring), so a redirect chain can never walk a caller's own
    credential to a host they never intended to share it with.

    "overwrite"/"tags"/"description"/"expected_sha256" are the identical
    optional fields POST /api/upload already accepts, applied the same
    way: "overwrite" (default false) permits replacing an already-
    existing notebook of the same name (snapshotting its previous
    content first, exactly like every other overwrite in this file);
    "tags"/"description" are applied once the fetched content is
    actually saved, never on a failed or dry-run fetch; "expected_sha256"
    rejects the fetched content with 400 if its own hash doesn't match.

    "dry_run" (optional, default false) still fetches the URL and runs
    every validity/collision check above, without ever writing anything
    to UPLOAD_DIR or applying "tags"/"description" -- the same "report
    what a real call would do without doing it" preview POST
    /api/notebooks/import's own "dry_run" already provides for a .zip
    archive's own entries. The response's own "dry_run" field echoes
    back whether this call actually saved anything, the same convention
    every other "dry_run"-accepting endpoint in this file already
    follows.

    The response's own "source_url" is the URL actually fetched -- `url`
    itself, or wherever a redirect chain landed, so a caller can tell a
    redirect happened at all.

    Also persisted (non-dry-run only) via _write_notebook_source_url, the
    same hidden-sidecar convention tags/description already use -- before
    this, "source_url" was only ever visible in that one request's own
    response, gone the moment it scrolled off a terminal or wasn't
    otherwise recorded by the caller. An operator later auditing "which
    notebooks came from a URL, and from where" (e.g. before a security
    review, or reconciling which notebooks are meant to stay in sync with
    an external source) had nothing on this dashboard itself to answer
    that -- reused here from GET /api/notebooks, GET
    /api/notebooks/{filename}/info, and POST /api/notebooks/info-batch's
    own shared _notebook_metadata_entry, so it can never drift from what
    this endpoint itself actually recorded. Overwritten (not merged) on a
    later `?overwrite=true` re-import of the same filename from a
    *different* URL -- the notebook's own current content only ever came
    from the most recent import, so recording anything else would be
    misleading.
    """

    data = data or {}

    url = data.get("url")

    if not isinstance(url, str) or not url:
        raise HTTPException(
            status_code=400,
            detail="url is required and must be a non-empty string"
        )

    explicit_filename = data.get("filename")

    if explicit_filename is not None and not isinstance(explicit_filename, str):
        raise HTTPException(
            status_code=400,
            detail="filename must be a string"
        )

    overwrite = bool(data.get("overwrite", False))
    dry_run = bool(data.get("dry_run", False))

    expected_sha256 = data.get("expected_sha256")

    if expected_sha256 is not None and not isinstance(expected_sha256, str):
        raise HTTPException(
            status_code=400,
            detail="expected_sha256 must be a string"
        )

    request_headers = data.get("headers")

    if request_headers is not None:

        if not isinstance(request_headers, dict) or not all(
            isinstance(name, str) and isinstance(value, str)
            for name, value in request_headers.items()
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    "headers must be an object of string header names to "
                    "string values"
                )
            )

        if len(request_headers) > _MAX_IMPORT_URL_HEADERS:
            raise HTTPException(
                status_code=400,
                detail=(
                    "headers must not contain more than "
                    f"{_MAX_IMPORT_URL_HEADERS} entries"
                )
            )

        for name, value in request_headers.items():

            if (
                len(name) > _MAX_IMPORT_URL_HEADER_LENGTH
                or len(value) > _MAX_IMPORT_URL_HEADER_LENGTH
            ):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "each header name/value must not exceed "
                        f"{_MAX_IMPORT_URL_HEADER_LENGTH} characters"
                    )
                )

    tags = data.get("tags")

    if tags is not None and not isinstance(tags, str):
        raise HTTPException(
            status_code=400,
            detail="tags must be a string"
        )

    normalized_tags = _parse_and_validate_tags_query_param(tags)

    description = data.get("description")

    normalized_description = (
        _validate_and_normalize_description(description)
        if description is not None else None
    )

    filename = _derive_import_url_filename(url, explicit_filename)

    if not filename.endswith(".ipynb"):
        raise HTTPException(
            status_code=400,
            detail="filename must end with .ipynb"
        )

    final_url, content_bytes = await _download_url_for_import(
        url, headers=request_headers
    )

    upload_file = UploadFile(
        file=io.BytesIO(content_bytes), filename=filename
    )

    result = await _save_uploaded_notebook(
        upload_file, overwrite, dry_run=dry_run,
        expected_sha256=expected_sha256,
    )

    result["dry_run"] = dry_run
    result["source_url"] = final_url

    if not dry_run:
        _write_notebook_source_url(result["filename"], final_url)

    if normalized_tags is not None and not dry_run:
        _write_notebook_tags(result["filename"], normalized_tags)

    if normalized_description is not None and not dry_run:
        _write_notebook_description(result["filename"], normalized_description)

    return result


@router.post("/notebooks/import-url-batch")
async def import_notebook_urls_batch(data: dict):
    """Fetch and upload several *different* notebooks, each from its own
    URL, in one call -- the "several different sources, each its own
    independent destination" shape POST /api/notebooks/copy-batch's own
    docstring already names and closes for POST
    /api/notebooks/{filename}/copy, applied here to POST
    /api/notebooks/import-url instead.

    Before this, seeding a dashboard from several external notebooks at
    once (e.g. a team's list of starter-template URLs, or re-importing a
    batch of notebooks pulled from an internal artifact server after a
    migration) meant one POST /api/notebooks/import-url call per URL,
    with no way to submit the whole list in a single request -- exactly
    the gap POST /api/upload/batch already closed for a caller-supplied
    multipart upload, and POST /api/notebooks/import already closed for a
    .zip archive's own bundled entries, just never for a set of remote
    URLs this server has to fetch itself.

    Takes "entries", a list of objects each shaped exactly like POST
    /api/notebooks/import-url's own request body -- "url" (required,
    non-empty string), and optional per-entry "filename"/"overwrite"/
    "tags"/"description"/"expected_sha256"/"headers", every one validated
    and applied the identical way that endpoint's own single-entry
    version already does (see its own docstring for what each field
    means and how "headers" is scoped to its own entry's URL origin
    across a redirect). "dry_run" (optional, default false, at the
    top level, applying to every entry alike -- the same "one flag
    covers the whole batch" convention POST /api/notebooks/copy-batch's
    own "dry_run" already follows) still fetches every entry's URL and
    runs every validity/collision check against it, without ever writing
    a notebook to UPLOAD_DIR or applying that entry's own "tags"/
    "description"/source-url sidecar.

    Bounded by the same MAX_BATCH_UPLOAD_FILES _validate_batch_entry_count
    already enforces for every other list-taking batch endpoint in this
    file -- a caller-supplied "entries" list can name far more URLs than
    a single multipart request practically would, and without a cap this
    would fetch and validate an unbounded number of remote notebooks from
    one small JSON body.

    Each entry is fetched and saved independently, via the identical
    _download_url_for_import -> _save_uploaded_notebook sequence a
    standalone POST /api/notebooks/import-url call already goes through,
    so a notebook imported this way is indistinguishable on disk from one
    imported individually. One bad entry -- an unreachable or malformed
    URL, a same-name collision without that entry's own "overwrite":
    true, a mismatched "expected_sha256", or a malformed field -- is
    reported as its own {"url", "filename": null, "status": "error",
    "detail"} result rather than aborting the rest of the batch, the
    identical "one bad entry doesn't abort the batch" contract every
    other batch endpoint in this file already establishes. The response
    is always 200 -- the batch request itself was handled, even if every
    entry in it failed -- with "succeeded_count"/"failed_count"
    summarizing "results" the same way every other batch endpoint here
    already does.

    A successfully-imported entry's own result reports "filename" (the
    name it was actually saved as), "source_url" (where the fetch
    actually landed, after any redirect), "overwritten", and "sha256" --
    the same fields a standalone POST /api/notebooks/import-url call's
    own response already carries, just one result per entry instead of a
    single top-level response.
    """

    entries = data.get("entries")

    if not isinstance(entries, list) or not entries:

        raise HTTPException(
            status_code=400,
            detail="entries must be a non-empty list of objects"
        )

    _validate_batch_entry_count(entries)

    for entry in entries:

        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("url"), str)
            or not entry.get("url")
        ):
            raise HTTPException(
                status_code=400,
                detail="each entry must be an object with a non-empty string 'url'"
            )

    dry_run = bool(data.get("dry_run", False))

    results = []
    succeeded_count = 0
    failed_count = 0
    # One wall-clock budget for the whole batch: entries run one after another,
    # so a fresh per-URL budget each would let N slow URLs hold it N times over.
    batch_deadline = asyncio.get_running_loop().time() + URL_IMPORT_BATCH_TOTAL_SECONDS

    for entry in entries:

        url = entry["url"]

        try:

            explicit_filename = entry.get("filename")

            if explicit_filename is not None and not isinstance(explicit_filename, str):
                raise HTTPException(
                    status_code=400,
                    detail="filename must be a string"
                )

            overwrite = bool(entry.get("overwrite", False))

            expected_sha256 = entry.get("expected_sha256")

            if expected_sha256 is not None and not isinstance(expected_sha256, str):
                raise HTTPException(
                    status_code=400,
                    detail="expected_sha256 must be a string"
                )

            request_headers = entry.get("headers")

            if request_headers is not None:

                if not isinstance(request_headers, dict) or not all(
                    isinstance(name, str) and isinstance(value, str)
                    for name, value in request_headers.items()
                ):
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "headers must be an object of string header "
                            "names to string values"
                        )
                    )

                if len(request_headers) > _MAX_IMPORT_URL_HEADERS:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "headers must not contain more than "
                            f"{_MAX_IMPORT_URL_HEADERS} entries"
                        )
                    )

                for name, value in request_headers.items():

                    if (
                        len(name) > _MAX_IMPORT_URL_HEADER_LENGTH
                        or len(value) > _MAX_IMPORT_URL_HEADER_LENGTH
                    ):
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                "each header name/value must not exceed "
                                f"{_MAX_IMPORT_URL_HEADER_LENGTH} characters"
                            )
                        )

            tags = entry.get("tags")

            if tags is not None and not isinstance(tags, str):
                raise HTTPException(
                    status_code=400,
                    detail="tags must be a string"
                )

            normalized_tags = _parse_and_validate_tags_query_param(tags)

            description = entry.get("description")

            normalized_description = (
                _validate_and_normalize_description(description)
                if description is not None else None
            )

            filename = _derive_import_url_filename(url, explicit_filename)

            if not filename.endswith(".ipynb"):
                raise HTTPException(
                    status_code=400,
                    detail="filename must end with .ipynb"
                )

            final_url, content_bytes = await _download_url_for_import(
                url, headers=request_headers,
                deadline=min(
                    batch_deadline,
                    asyncio.get_running_loop().time() + URL_IMPORT_TOTAL_SECONDS,
                ),
            )

            upload_file = UploadFile(
                file=io.BytesIO(content_bytes), filename=filename
            )

            entry_result = await _save_uploaded_notebook(
                upload_file, overwrite, dry_run=dry_run,
                expected_sha256=expected_sha256,
            )

            if not dry_run:
                _write_notebook_source_url(entry_result["filename"], final_url)

            if normalized_tags is not None and not dry_run:
                _write_notebook_tags(entry_result["filename"], normalized_tags)

            if normalized_description is not None and not dry_run:
                _write_notebook_description(entry_result["filename"], normalized_description)

            results.append({
                "url": url,
                "filename": entry_result["filename"],
                "source_url": final_url,
                "overwritten": entry_result["overwritten"],
                "sha256": entry_result["sha256"],
                "status": "success",
            })
            succeeded_count += 1

        except HTTPException as exc:

            results.append({
                "url": url,
                "filename": None,
                "status": "error",
                "detail": exc.detail,
            })
            failed_count += 1

    return {
        "status": "success",
        "dry_run": dry_run,
        "results": results,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
    }


def _currently_compiled_notebook_metadata(generated_dir=None):
    """(resolved path, content sha256, compiled_at, compiled_version_id)
    of the notebook that produced the app currently in GENERATED_DIR, if
    any -- read from the .compile_metadata.json every successful compile
    writes (see write_compile_metadata in backend/compiler.py). Returns
    (None, None, None, None) if nothing has been compiled yet, or if the
    metadata file is missing/unreadable/corrupt -- list_notebooks should
    degrade to reporting no notebook as currently compiled rather than
    500 over this being informational, best-effort metadata.

    "compiled_version_id" (added alongside this same docstring's
    original three-value return, not a separate change) is None for an
    ordinary compile of a notebook's own current content -- the
    overwhelmingly common case -- or the version_id POST /api/compile
    was given, for a compile of one of that notebook's own previously
    snapshotted versions instead (see write_compile_metadata's own
    docstring for why this is recorded at all).
    """

    metadata_path = Path(generated_dir or GENERATED_DIR) / COMPILE_METADATA_FILENAME

    if not metadata_path.is_file():
        return None, None, None, None

    try:

        with open(metadata_path, "r", encoding="utf-8") as f:
            metadata = json.load(f)

    except (OSError, ValueError):
        return None, None, None, None

    source_notebook = metadata.get("source_notebook")

    if not source_notebook:
        return None, None, None, None

    return (
        Path(source_notebook).resolve(),
        metadata.get("source_notebook_sha256"),
        metadata.get("compiled_at"),
        metadata.get("compiled_version_id"),
    )


def _generated_files_modified_since_compile():
    """Whether GENERATED_DIR's own compile-produced files (app.py,
    requirements.txt, Dockerfile, .dockerignore, docker-compose.yml,
    kubernetes.yaml, .env.example, README.md, the runtime module) no
    longer match the baseline
    write_compile_metadata
    recorded for them at compile time (see "generated_files_sha256",
    backend/compiler.py) -- the output-side mirror of
    _currently_compiled_notebook_is_stale's own input-side check: that
    one catches the *source notebook* having changed since the last
    compile, this one catches the *compiled output itself* having been
    hand-edited on the server since then (patching generated/app.py
    directly, say), which nothing before this could detect at all --
    every metadata-driven consumer (GET /api/notebooks, GET
    /api/generated, POST /api/deploy's own staleness check) had no way
    to tell a compile's own recorded output apart from output that had
    since silently diverged from it.

    Returns None (nothing to compare) if nothing has been compiled yet,
    the metadata is missing/corrupt, or it predates this field entirely
    (an existing GENERATED_DIR compiled before this feature existed --
    "generated_files_sha256" simply isn't there yet) -- the same
    "informational, best-effort, never a hard failure" degradation
    _currently_compiled_notebook_metadata's own missing-file handling
    already follows, distinguished from an actual True/False verdict so
    a caller can tell "unknown" apart from "confirmed unmodified".
    Recomputes the current hash via the identical _generated_files_sha256
    write_compile_metadata itself already used to record the baseline,
    so this can never drift from what that comparison actually means.
    """

    metadata_path = Path(GENERATED_DIR) / COMPILE_METADATA_FILENAME

    if not metadata_path.is_file():
        return None

    try:

        with open(metadata_path, "r", encoding="utf-8") as f:
            metadata = json.load(f)

    except (OSError, ValueError):
        return None

    recorded_sha256 = metadata.get("generated_files_sha256")

    if not recorded_sha256:
        return None

    return _generated_files_sha256(GENERATED_DIR) != recorded_sha256


def _currently_compiled_notebook_is_stale(generated_dir=None):
    """Whether the notebook that produced the app currently in
    GENERATED_DIR has been edited since that compile -- the same
    comparison list_notebooks' notebook_changed_since_compile field
    already makes for the currently-compiled entry, reused here so
    /api/deploy can warn before building (and possibly pushing) a Docker
    image from code that no longer matches its source.

    Returns False (nothing to warn about) if nothing has been compiled
    yet, the metadata is missing/corrupt, or the source notebook file no
    longer exists (e.g. deleted -- see was_currently_compiled on DELETE
    /api/notebooks/{filename}) -- in every one of these cases there's no
    current notebook content left to compare against, so there's nothing
    this check can meaningfully flag either way.
    """

    compiled_path, compiled_sha256, _, _ = _currently_compiled_notebook_metadata(generated_dir)

    if compiled_path is None or compiled_sha256 is None:
        return False

    if not compiled_path.is_file():
        return False

    return hash_notebook_file(compiled_path) != compiled_sha256


_NOTEBOOK_SORT_KEYS = frozenset({"name", "size", "modified"})
_NOTEBOOK_SORT_ORDERS = frozenset({"asc", "desc"})
_DUPLICATE_GROUP_SORT_KEYS = frozenset({"sha256", "size", "copies", "reclaimable"})

# Shared by GET /api/functions and GET /api/notebooks/search-content below --
# both return one entry per matching *notebook*, never per-notebook size, so
# "size" (meaningful for GET /api/notebooks' own per-notebook listing) has no
# counterpart here; "match_count" (how many functions/cells matched within
# that notebook) takes its place as the one sort dimension unique to a
# search result that GET /api/notebooks' own listing has no equivalent of.
_SEARCH_SORT_KEYS = frozenset({"name", "modified", "match_count"})

# Bounds enforced by _validate_and_normalize_tags below. Without them, a
# single PUT /api/notebooks/{filename}/tags call could attach an unbounded
# number of arbitrarily long strings to a notebook -- there was previously
# no tagging concept at all, so nothing constrained what a caller could
# stuff into the sidecar file _write_notebook_tags writes, or into every
# GET /api/notebooks response listing it back out afterward.
_MAX_TAG_LENGTH = 50
_MAX_TAGS_PER_NOTEBOOK = 20


def _tags_sidecar_path(notebook_filename: str) -> Path:
    """Path to the hidden JSON sidecar file that stores a notebook's tags.

    Stored as ".<filename>.tags.json" directly inside UPLOAD_DIR -- hidden
    (leading dot) so it's invisible to list_notebooks' own ".ipynb"-only
    iterdir() filter below, the same way an in-flight upload's own hidden
    "*.part" temp file already is (see _cleanup_stale_upload_temp_files
    above).

    `notebook_filename` is always a notebook's own already-validated
    Path.name (from resolve_upload_path, e.g. file_path.name), never raw,
    unresolved client input directly -- so unlike resolve_upload_path's own
    callers, this doesn't need its own traversal check.
    """
    return Path(UPLOAD_DIR) / f".{notebook_filename}.tags.json"


def _read_notebook_tags(notebook_filename: str) -> list:
    """Tags currently recorded for the notebook named `notebook_filename`,
    sorted, or [] if it has none -- no sidecar file yet (the common case:
    most notebooks are never tagged), or one that's
    missing/unreadable/corrupt. Tags are optional, best-effort metadata,
    the same way .compile_metadata.json already is for
    _currently_compiled_notebook_metadata above -- a bad sidecar file
    should never break GET /api/notebooks over it.
    """
    sidecar_path = _tags_sidecar_path(notebook_filename)

    if not sidecar_path.is_file():
        return []

    try:

        with open(sidecar_path, "r", encoding="utf-8") as f:
            data = json.load(f)

    except (OSError, ValueError):
        return []

    tags = data.get("tags")

    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        return []

    return sorted(tags)


def _write_notebook_tags(notebook_filename: str, tags: list) -> None:
    """Persist `tags` (already validated/deduplicated/sorted by the
    caller -- see _validate_and_normalize_tags) as the tag set for the
    notebook named `notebook_filename`.

    Removes the sidecar file entirely, rather than writing an empty
    "tags": [] one, when `tags` is empty -- so an untagged notebook (every
    notebook, before this feature existed at all) never accumulates a
    sidecar file on disk just from an empty PUT. Mirrors
    write_compile_metadata's own file only ever existing once something
    has actually been recorded (backend/compiler.py).

    Writes via a temp-file-then-os.replace swap in the same directory --
    the identical atomic-write pattern upload_notebook already uses for
    the notebook file itself (see temp_path in upload_notebook above) --
    so a concurrent reader (list_notebooks, GET .../tags) never observes a
    partially-written sidecar file. The temp file's own name ends in
    ".part", so if a hard crash ever left one behind mid-write, it's swept
    up by the exact same _cleanup_stale_upload_temp_files opportunistic
    sweep that already handles upload_notebook's identical leftover-temp-
    file case, with no separate cleanup mechanism needed.
    """
    sidecar_path = _tags_sidecar_path(notebook_filename)

    if not tags:
        sidecar_path.unlink(missing_ok=True)
        return

    upload_root = Path(UPLOAD_DIR).resolve()
    temp_path = upload_root / f".{notebook_filename}.tags.{uuid.uuid4().hex}.part"

    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump({"tags": tags}, f)

    os.replace(temp_path, sidecar_path)


def _validate_and_normalize_tags(raw_tags) -> list:
    """Validate `raw_tags` (the "tags" field of a PUT
    /api/notebooks/{filename}/tags JSON body) and return it deduplicated
    and sorted.

    `raw_tags` comes straight from a raw JSON body field, not a
    Pydantic-validated type -- the same reason resolve_upload_path's own
    isinstance check exists for "notebook_path" elsewhere in this file --
    so it can be any JSON type at all (a string, a number, null, ...), not
    necessarily the list of strings this endpoint actually needs.

    Each tag is stripped of surrounding whitespace before validation, so
    "  bug  " and "bug" are treated as the same tag rather than two
    distinct ones that merely look identical -- and an empty or
    whitespace-only string is rejected rather than silently becoming a
    blank, meaningless tag. Deduplicated case-sensitively (a set) since
    two callers tagging the same notebook with "bug" don't need two
    identical entries, but "bug" and "Bug" are left as distinct tags --
    this endpoint has no basis for deciding those are the same label.
    """
    if not isinstance(raw_tags, list):

        raise HTTPException(
            status_code=400,
            detail="tags must be a list of strings"
        )

    normalized = set()

    for tag in raw_tags:

        if not isinstance(tag, str):

            raise HTTPException(
                status_code=400,
                detail="each tag must be a string"
            )

        cleaned = tag.strip()

        if not cleaned:

            raise HTTPException(
                status_code=400,
                detail="tags must not be empty or whitespace-only strings"
            )

        if len(cleaned) > _MAX_TAG_LENGTH:

            raise HTTPException(
                status_code=400,
                detail=f"tags must be at most {_MAX_TAG_LENGTH} characters long"
            )

        normalized.add(cleaned)

    if len(normalized) > _MAX_TAGS_PER_NOTEBOOK:

        raise HTTPException(
            status_code=400,
            detail=f"a notebook may have at most {_MAX_TAGS_PER_NOTEBOOK} distinct tags"
        )

    return sorted(normalized)


def _parse_and_validate_tags_query_param(tags: str):
    """Parse a comma-separated "tags" query-string value (the same format
    GET /api/notebooks/export's own "filenames" already uses) into a
    validated, normalized tag list via _validate_and_normalize_tags above
    -- or None if `tags` is empty/omitted, distinct from [] (an explicit,
    already-normalized empty list would mean "clear every tag", which no
    caller of this helper currently means by simply not passing "tags" at
    all).

    Shared by every upload-time endpoint that accepts an optional "tags"
    query param to apply on success (POST /api/upload, POST
    /api/upload/batch, POST /api/notebooks/import) so parsing/validating a
    query-string tag list is identical -- and raises the identical 400
    HTTPException -- everywhere it's accepted, rather than three
    independent, inevitably-drifting copies of the same split/strip/
    validate logic.
    """
    if not tags:
        return None

    return _validate_and_normalize_tags(
        [tag.strip() for tag in tags.split(",") if tag.strip()]
    )


# A notebook's tags (above) are categorical labels for filtering/grouping --
# good for "which notebooks are 'production'", bad for "why does this
# notebook exist, and is it still needed". Bounds a single freeform
# description the same way _MAX_TAG_LENGTH bounds a single tag: without a
# cap, a single PUT /api/notebooks/{filename}/description call could stuff
# an arbitrarily large string into the sidecar file _write_notebook_description
# below writes, and into every GET /api/notebooks response listing it back
# out afterward.
_MAX_DESCRIPTION_LENGTH = 2000


def _description_sidecar_path(notebook_filename: str) -> Path:
    """Path to the hidden JSON sidecar file that stores a notebook's own
    freeform description -- the same ".<filename>.<thing>.json" hidden-
    sidecar convention _tags_sidecar_path already establishes for tags,
    just its own separate file rather than a second field jammed into
    that one: _write_notebook_tags already unconditionally overwrites its
    entire sidecar file's content with `{"tags": [...]}` on every write
    (see its own docstring), so sharing one file between the two would
    mean a tag-only write silently discarding whatever description had
    already been set, and vice versa -- confirmed by that function's own
    `json.dump({"tags": tags}, f)` overwrite, not a merge.

    `notebook_filename` is always a notebook's own already-validated
    Path.name, never raw, unresolved client input directly -- same
    precondition _tags_sidecar_path already documents for the identical
    reason.
    """
    return Path(UPLOAD_DIR) / f".{notebook_filename}.description.json"


def _read_notebook_description(notebook_filename: str) -> str:
    """The description currently recorded for the notebook named
    `notebook_filename`, or "" if it has none -- no sidecar file yet (the
    common case: most notebooks are never given one), or one that's
    missing/unreadable/corrupt. A description is optional, best-effort
    metadata, the same way a notebook's tags already are (see
    _read_notebook_tags) -- a bad sidecar file should never break GET
    /api/notebooks over it.
    """
    sidecar_path = _description_sidecar_path(notebook_filename)

    if not sidecar_path.is_file():
        return ""

    try:

        with open(sidecar_path, "r", encoding="utf-8") as f:
            data = json.load(f)

    except (OSError, ValueError):
        return ""

    description = data.get("description")

    if not isinstance(description, str):
        return ""

    return description


def _write_notebook_description(notebook_filename: str, description: str) -> None:
    """Persist `description` (already validated/stripped by the caller)
    as the description for the notebook named `notebook_filename`.

    Removes the sidecar file entirely, rather than writing an empty
    "description": "" one, when `description` is empty -- so a notebook
    that's never had one (every notebook, before this feature existed at
    all) never accumulates a sidecar file on disk just from an empty PUT.
    Mirrors _write_notebook_tags' own identical "empty in, no file on
    disk" contract.

    Writes via a temp-file-then-os.replace swap in the same directory --
    the identical atomic-write pattern _write_notebook_tags already uses
    -- so a concurrent reader (GET .../description, list_notebooks) never
    observes a partially-written sidecar file.
    """
    sidecar_path = _description_sidecar_path(notebook_filename)

    if not description:
        sidecar_path.unlink(missing_ok=True)
        return

    upload_root = Path(UPLOAD_DIR).resolve()
    temp_path = upload_root / f".{notebook_filename}.description.{uuid.uuid4().hex}.part"

    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump({"description": description}, f)

    os.replace(temp_path, sidecar_path)


def _validate_and_normalize_description(description) -> str:
    """Validate `description` and return it stripped of surrounding
    whitespace -- the exact "must be a string, at most
    _MAX_DESCRIPTION_LENGTH characters after stripping" check PUT
    /api/notebooks/{filename}/description and POST
    /api/notebooks/description-batch's own per-entry "description" field
    each already performed inline, factored out here so POST /api/upload,
    POST /api/upload/batch, and POST /api/notebooks/import can accept the
    identical optional "description" at upload time too, without a
    fourth, inevitably-drifting copy of the same check -- the same
    "shared validation, not independently re-implemented" reasoning
    _validate_and_normalize_tags already established for a notebook's
    tags.

    `description` comes straight from a raw JSON body field (or, for the
    three upload-time callers above, straight from a query string value),
    not a Pydantic-validated type, so it can be any type at all -- the
    same reason _validate_and_normalize_tags' own isinstance check exists
    for "tags".
    """
    if not isinstance(description, str):

        raise HTTPException(
            status_code=400,
            detail="description must be a string"
        )

    description = description.strip()

    if len(description) > _MAX_DESCRIPTION_LENGTH:

        raise HTTPException(
            status_code=400,
            detail=(
                f"description must be at most {_MAX_DESCRIPTION_LENGTH} "
                "characters long"
            )
        )

    return description


def _source_url_sidecar_path(notebook_filename: str) -> Path:
    """Path to the hidden JSON sidecar file that stores the URL a
    notebook was originally imported from via POST
    /api/notebooks/import-url -- the same ".<filename>.<thing>.json"
    hidden-sidecar convention _tags_sidecar_path/_description_sidecar_path
    already establish, its own separate file for the identical
    "overwriting one never silently discards the other" reason
    _description_sidecar_path's own docstring already gives.

    `notebook_filename` is always a notebook's own already-validated
    Path.name, never raw, unresolved client input directly -- same
    precondition _tags_sidecar_path already documents for the identical
    reason.
    """
    return Path(UPLOAD_DIR) / f".{notebook_filename}.source_url.json"


def _read_notebook_source_url(notebook_filename: str):
    """The URL the notebook named `notebook_filename` was originally
    imported from via POST /api/notebooks/import-url, or None if it
    wasn't -- either uploaded directly (POST /api/upload, /api/upload/batch,
    or /api/notebooks/import), or imported before this field existed at
    all. Unlike tags/description (freeform metadata that legitimately
    defaults to "empty"), a URL is either known or it isn't, so this
    returns None rather than "" for "no sidecar file yet" -- best-effort
    the same way tags/description already are: a missing/unreadable/
    corrupt sidecar file is treated identically to "never imported from a
    URL", never a reason to fail the read.
    """
    sidecar_path = _source_url_sidecar_path(notebook_filename)

    if not sidecar_path.is_file():
        return None

    try:

        with open(sidecar_path, "r", encoding="utf-8") as f:
            data = json.load(f)

    except (OSError, ValueError):
        return None

    source_url = data.get("source_url")

    if not isinstance(source_url, str) or not source_url:
        return None

    return source_url


def _write_notebook_source_url(notebook_filename: str, source_url: str) -> None:
    """Persist `source_url` as the URL notebook_filename was imported
    from -- called unconditionally (never optional the way tags/
    description are at upload time) by POST /api/notebooks/import-url's
    own success path below, since a real, non-dry-run call to that
    endpoint always has one. Also called (this time optionally, `None`
    clearing it) by PUT /api/notebooks/{filename}/source-url below, for
    an operator correcting or clearing one by hand rather than through a
    real import-url fetch -- e.g. documenting that a directly-uploaded
    notebook mirrors an external one, or fixing a URL that's since moved.

    Writes via a temp-file-then-os.replace swap in the same directory --
    the identical atomic-write pattern _write_notebook_tags/
    _write_notebook_description already use -- so a concurrent reader
    (GET /api/notebooks, .../info) never observes a partially-written
    sidecar file.
    """
    sidecar_path = _source_url_sidecar_path(notebook_filename)

    if not source_url:
        sidecar_path.unlink(missing_ok=True)
        return

    upload_root = Path(UPLOAD_DIR).resolve()
    temp_path = upload_root / f".{notebook_filename}.source_url.{uuid.uuid4().hex}.part"

    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump({"source_url": source_url}, f)

    os.replace(temp_path, sidecar_path)


# Bounds a manually-set source_url the same way _MAX_DESCRIPTION_LENGTH
# bounds a description -- without a cap, a single PUT
# /api/notebooks/{filename}/source-url call could stuff an arbitrarily
# large string into the sidecar file _write_notebook_source_url above
# writes, and into every GET /api/notebooks(/{filename}/info) response
# listing it back out afterward. POST /api/notebooks/import-url's own
# fetched URL is never checked against this -- a URL long enough to
# actually reach and fetch from is already implicitly bounded by
# whatever HTTP client/server involved would accept, unlike a value
# typed (or pasted) directly into this endpoint's own request body.
_MAX_SOURCE_URL_LENGTH = 2048


def _validate_and_normalize_source_url(source_url):
    """Validate `source_url` and return it stripped of surrounding
    whitespace, or None to clear it -- the manual counterpart to
    _reject_unsafe_import_url_host's own scheme check above, but without
    that function's DNS-resolution/private-IP safety checks: those exist
    specifically to guard an outbound fetch POST /api/notebooks/import-url
    itself makes, and PUT /api/notebooks/{filename}/source-url never
    fetches `source_url` at all -- it's stored, freeform provenance
    metadata from here on, the same "no network access, so no SSRF
    surface" reasoning that already lets a plain string through PUT
    .../description unchecked.

    None, "", or omitting "source_url" entirely all mean "clear it", the
    same "empty input clears the field" contract
    _validate_and_normalize_description already establishes -- source_url
    itself already treats None as its own "unset" value everywhere else
    (_read_notebook_source_url's own return, "source_url" on GET
    .../info), so this returns None here too rather than "".
    """
    if source_url is None:
        return None

    if not isinstance(source_url, str):

        raise HTTPException(
            status_code=400,
            detail="source_url must be a string"
        )

    source_url = source_url.strip()

    if not source_url:
        return None

    if len(source_url) > _MAX_SOURCE_URL_LENGTH:

        raise HTTPException(
            status_code=400,
            detail=(
                f"source_url must be at most {_MAX_SOURCE_URL_LENGTH} "
                "characters long"
            )
        )

    parsed = urlsplit(source_url)

    if parsed.scheme not in ("http", "https") or not parsed.netloc:

        raise HTTPException(
            status_code=400,
            detail=(
                f"Unsupported source_url '{source_url}': only http:// "
                "and https:// URLs are accepted"
            )
        )

    return source_url


@router.get("/notebooks/{filename}/source-url")
def get_notebook_source_url(filename: str):
    """Return the URL currently recorded as the notebook's own
    provenance, or null if it has none -- the GET counterpart to PUT
    .../source-url below, mirroring GET .../description exactly.

    "source_url" is already reported alongside every other per-notebook
    field on GET /api/notebooks, GET .../info, and POST
    /api/notebooks/info-batch (see _notebook_metadata_entry) -- this
    endpoint exists for the identical reason GET .../tags and GET
    .../description each already do despite that overlap: a caller
    interested in only this one field for one specific notebook (e.g.
    right before a PUT .../source-url to it) shouldn't have to fetch
    and discard the notebook's entire info/list entry just to read it
    back first.
    """

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    return {
        "status": "success",
        "filename": filename,
        "source_url": _read_notebook_source_url(file_path.name),
    }


@router.put("/notebooks/{filename}/source-url")
def set_notebook_source_url(filename: str, data: dict):
    """Manually set or clear the URL recorded as a notebook's own
    provenance.

    Before this, "source_url" was only ever writable as a side effect of
    a real POST /api/notebooks/import-url fetch (or inherited/moved by
    copy/rename, or restored from a backup archive -- see
    _write_notebook_source_url's own docstring) -- unlike tags and
    description, there was no way to set, correct, or clear it directly.
    An operator documenting that a directly-uploaded notebook mirrors an
    external one it was never actually fetched from through this
    dashboard, or fixing a recorded URL that's since moved (or was
    typo'd during an import), had no way to do either short of hand-
    editing the hidden ".{filename}.source_url.json" sidecar file
    directly on the server -- the exact kind of direct server access
    every other per-notebook field already avoids requiring.

    A PUT, not a PATCH: this always replaces the notebook's entire
    recorded source_url with "source_url" from the request body, the
    same full-replace contract PUT .../tags and PUT .../description
    already establish for their own fields. Pass null, "", or omit
    "source_url" entirely to clear it.

    "dry_run" (optional, default false) reports the exact same
    validated, normalized "source_url" a real call would, without
    actually replacing the notebook's own recorded value -- the same
    preview PUT .../tags and PUT .../description's own "dry_run" already
    provide.
    """

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    source_url = _validate_and_normalize_source_url(data.get("source_url"))

    dry_run = bool(data.get("dry_run", False))

    if not dry_run:
        _write_notebook_source_url(file_path.name, source_url)

    return {
        "status": "success",
        "dry_run": dry_run,
        "filename": filename,
        "source_url": source_url,
    }


@router.post("/notebooks/source-url-batch")
def set_notebook_source_url_batch(data: dict):
    """Manually set or clear the recorded provenance URL for a caller-
    chosen set of already-uploaded notebooks in one call, each notebook
    getting its own explicit source_url.

    PUT /api/notebooks/{filename}/source-url already does this one
    notebook at a time, and POST /api/notebooks/tags-batch/POST
    /api/notebooks/description-batch already do the analogous "several
    notebooks, each its own value" replacement for tags/description --
    but there was no equivalent for source_url, so re-establishing
    provenance URLs across many notebooks at once (e.g. importing a
    filename->URL mapping from an external source, or bulk-correcting a
    set of URLs that all moved together) meant one PUT .../source-url
    call per notebook.

    Takes "entries", a list of {"filename", "source_url"} objects, the
    identical shape POST /api/notebooks/tags-batch and POST
    /api/notebooks/description-batch already take for the same reason:
    each entry here carries its own independent value.

    "entries" itself (a non-empty list, each element an object with a
    string "filename") is validated once, up front, as a 400 covering the
    whole request. Each entry's own "source_url", though, is validated
    independently via _validate_and_normalize_source_url (the exact same
    per-value rules PUT .../source-url already enforces) as part of that
    entry's own per-entry result, since a bad "source_url" value here
    belongs to exactly the one entry that supplied it, not the batch as a
    whole. Reuses the identical per-entry "one bad entry doesn't abort the
    batch" contract POST /api/notebooks/tags-batch already established:
    "results" reports one {"filename", "status", ...} entry per input
    entry -- "success" (with that notebook's resulting source_url) or
    "error" (a 404 for an unknown filename, or the same 400 a bad
    "source_url" value alone would raise through PUT .../source-url
    directly). Omitting "source_url" from an entry clears it, the same
    default PUT .../source-url itself already applies.

    "dry_run" (optional, default false) reports the exact same per-entry
    "results" a real batch would -- each entry's own validated,
    normalized "source_url" on success, or the identical "error" a real
    write would raise -- without replacing a single notebook's own
    recorded source_url, the same preview POST /api/notebooks/tags-batch's
    own "dry_run" already provides for its own identical
    replace-every-entry-unconditionally batch.
    """

    entries = data.get("entries")

    if not isinstance(entries, list) or not entries:

        raise HTTPException(
            status_code=400,
            detail="entries must be a non-empty list of objects"
        )

    _validate_batch_entry_count(entries)

    for entry in entries:

        if not isinstance(entry, dict) or not isinstance(entry.get("filename"), str):

            raise HTTPException(
                status_code=400,
                detail="each entry must be an object with a string 'filename'"
            )

    dry_run = bool(data.get("dry_run", False))

    results = []
    succeeded_count = 0
    failed_count = 0

    for entry in entries:

        filename = entry["filename"]

        try:

            file_path = resolve_upload_path(filename)

            if not file_path.is_file():

                raise HTTPException(
                    status_code=404,
                    detail="Notebook file not found"
                )

            source_url = _validate_and_normalize_source_url(entry.get("source_url"))

            if not dry_run:
                _write_notebook_source_url(file_path.name, source_url)

            results.append({
                "filename": filename,
                "status": "success",
                "source_url": source_url,
            })
            succeeded_count += 1

        except HTTPException as exc:

            results.append({
                "filename": filename,
                "status": "error",
                "detail": exc.detail,
            })
            failed_count += 1

    return {
        "status": "success",
        "dry_run": dry_run,
        "results": results,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
    }


@router.get("/tags")
def list_tags(
    format: str = "json", search: str = None, sort: str = "name",
    order: str = "asc", limit: int = None, offset: int = 0,
):
    """The distinct tags currently in use across every uploaded notebook,
    each with how many notebooks currently carry it, sorted alphabetically.

    GET /api/notebooks?tag=<tag> already filters by an exact tag, and each
    of its own entries already lists that notebook's own tags -- but
    there was previously no way to discover what tags actually *exist*
    across UPLOAD_DIR without first fetching every notebook and
    collecting their "tags" fields client-side. A dashboard frontend
    building a tag-filter dropdown (or a caller scripting `list --tag`)
    had no single call to populate it from, and had to either hardcode a
    guessed set of tags or pay the cost of an unfiltered, unpaginated GET
    /api/notebooks just to enumerate them.

    Reuses _read_notebook_tags -- the exact same per-notebook tag read
    list_notebooks already performs for its own "tags" field -- so a
    notebook's tags are counted identically here and there; nothing about
    what counts as "tagged" is redefined for this endpoint.

    Untagged notebooks (no sidecar file, see _read_notebook_tags) simply
    contribute nothing here, the same way they already contribute an
    empty "tags": [] to their own GET /api/notebooks entry rather than
    raising or being skipped.

    "format" (optional, default "json") returns "csv" instead -- the same
    "csv"/"json" choice GET /api/notebooks/storage and every other
    catalog-wide report in this file already offer, just applied here to
    this dashboard's own tag catalog instead. Column order is
    "tag,notebook_count", every field each "tags" entry already carries.
    An unrecognized "format" is rejected with 400 before a single
    notebook is even read.

    "search" (optional) keeps only tags containing that text, case-
    insensitively -- e.g. for a tag-filter dropdown's own type-ahead, or
    "which of my 40 tags are about 'prod'", instead of fetching the whole
    catalog and filtering it client-side. Each kept tag's
    "notebook_count" is unaffected: it is still how many notebooks carry
    that tag, never narrowed by "search".

    "sort" ("name", the default alphabetical order, or "count" -- how
    many notebooks carry each tag) plus "order" ("asc" default, or
    "desc") reorder "tags" the same way GET /api/notebooks/storage's own
    "sort"/"order" do; "sort=count&order=desc" is "my most-used tags
    first", which the previously fixed alphabetical order had no way to
    ask for. Ties under "count" fall back to alphabetical order, in
    either direction, so the result is always deterministic.

    "limit"/"offset" page the returned "tags" after "search" and "sort"
    are applied, the identical way GET /api/notebooks' own pair does
    (a negative "offset" or a non-positive "limit" is rejected with
    400). "tag_count" is how many tags matched "search" before paging,
    the same "the total describes the whole matching set, never just one
    page of it" reasoning GET /api/notebooks' own "total_count" follows.
    "tag_count" is JSON-only; the CSV response keeps its existing
    "tag,notebook_count" columns and simply reflects the same
    filtered/sorted/paged rows.
    """

    if format not in ("json", "csv"):

        raise HTTPException(
            status_code=400,
            detail="format must be 'json' or 'csv'"
        )

    if sort not in ("name", "count"):

        raise HTTPException(
            status_code=400,
            detail="sort must be one of ['count', 'name']"
        )

    if order not in _NOTEBOOK_SORT_ORDERS:

        raise HTTPException(
            status_code=400,
            detail=f"order must be one of {sorted(_NOTEBOOK_SORT_ORDERS)}"
        )

    if offset < 0:

        raise HTTPException(
            status_code=400,
            detail="offset must be a non-negative integer"
        )

    if limit is not None and limit <= 0:

        raise HTTPException(
            status_code=400,
            detail="limit must be a positive integer"
        )

    upload_root = Path(UPLOAD_DIR)

    counts = {}

    for entry in upload_root.iterdir():

        if not (entry.is_file() and entry.suffix == ".ipynb"):
            continue

        for tag in _read_notebook_tags(entry.name):
            counts[tag] = counts.get(tag, 0) + 1

    search_lower = search.lower() if search else None

    tags = [
        {"tag": tag, "notebook_count": count}
        for tag, count in sorted(counts.items())
        if search_lower is None or search_lower in tag.lower()
    ]

    if sort == "count":
        # Stable sort over the already-alphabetical list, so ties keep
        # alphabetical order for "asc"; "desc" reverses only the count
        # comparison, not the tie-break.
        tags.sort(
            key=lambda entry: entry["notebook_count"],
            reverse=(order == "desc"),
        )
    elif order == "desc":
        tags.reverse()

    tag_count = len(tags)

    tags = tags[offset:offset + limit] if limit is not None else tags[offset:]

    if format == "csv":

        buffer = io.StringIO()
        writer = csv.writer(buffer)

        writer.writerow(["tag", "notebook_count"])

        for entry in tags:
            writer.writerow([entry["tag"], entry["notebook_count"]])

        return StreamingResponse(
            iter([buffer.getvalue()]),
            media_type="text/csv",
            headers={
                "Content-Disposition": 'attachment; filename="tags.csv"',
            },
        )

    return {
        "status": "success",
        "tags": tags,
        "tag_count": tag_count,
    }


@router.delete("/tags/{tag}")
def delete_tag(tag: str, dry_run: bool = False):
    """Remove `tag` from every notebook that currently carries it, in one
    call.

    PUT /api/notebooks/{filename}/tags is deliberately a full-replace,
    not a per-tag add/remove, for a single notebook (see its own
    docstring) -- but that decision was about the *shape* of one
    notebook's own tag set, not about retiring a tag across the whole
    catalog GET /api/tags now exposes. Before this, discarding a
    mistyped or retired tag from every notebook that had it meant
    fetching each one's own tags (GET /api/notebooks?tag=<tag> to find
    them, then GET .../tags per notebook to get its full current set),
    removing the one tag client-side, and PUTting the reduced set back --
    one round trip per affected notebook, with no single call to do it in.

    Every other notebook's tags -- including ones that never carried
    `tag` at all -- are left completely untouched: this only ever removes
    `tag` itself from whichever notebooks' own tag sets already contain
    it, never anything else in those sets.

    A 404 for a `tag` no notebook currently carries would only tell a
    caller what GET /api/tags already lets them check first -- and
    "nothing to remove" is a completely valid outcome of a bulk operation
    like this, not an error, the same reasoning DELETE /api/notebooks'
    own "deleted_count": 0 (routes/upload.py) already applies when
    nothing matched. "affected_notebooks" being empty already says so
    just as clearly as a 404 would, without forcing a caller to special-
    case a status code for what is, structurally, still a successful
    request.

    "dry_run" (optional, default false) reports the exact same
    "affected_notebooks" a real call would, without removing the tag
    from a single one of them -- the identical preview DELETE
    /api/notebooks/versions' own "dry_run" already provides for that
    endpoint's own catalog-wide scan-then-mutate operation. Unlike POST
    /api/notebooks/delete-batch's or PUT .../tags' own explicit,
    caller-supplied "filenames"/"tags", this endpoint discovers which
    notebooks it will touch by scanning the whole catalog itself -- a
    caller had no way to see that set in advance before this, short of a
    separate GET /api/notebooks?tag=<tag> whose own results this
    endpoint's scan isn't guaranteed to still match by the time the real
    DELETE runs. The top-level response's own "dry_run" field echoes
    back whether this call actually removed anything.
    """

    upload_root = Path(UPLOAD_DIR)

    affected_notebooks = []

    for entry in sorted(upload_root.iterdir()):

        if not (entry.is_file() and entry.suffix == ".ipynb"):
            continue

        notebook_tags = _read_notebook_tags(entry.name)

        if tag not in notebook_tags:
            continue

        if not dry_run:
            _write_notebook_tags(
                entry.name, [t for t in notebook_tags if t != tag]
            )
        affected_notebooks.append(entry.name)

    return {
        "status": "success",
        "dry_run": dry_run,
        "tag": tag,
        "affected_notebooks": affected_notebooks,
        "notebook_count": len(affected_notebooks),
    }


@router.post("/tags/{tag}/apply")
def apply_tag(tag: str, data: dict):
    """Add `tag` to a caller-chosen set of already-uploaded notebooks in
    one call, merging it into each one's own existing tags rather than
    replacing them.

    PUT /api/notebooks/{filename}/tags is deliberately a full-replace,
    not a per-tag add/remove (see its own docstring) -- exactly right
    for one notebook at a time, but it makes tagging *several* notebooks
    with a shared label (e.g. "production" after a review pass) an
    error-prone, multi-round-trip chore: a caller has to GET each
    notebook's current tags first, merge the new one in client-side, then
    PUT the merged set back -- one round trip per notebook, and silently
    destructive (PUT's own replace semantics) if a caller forgets to
    include a notebook's existing tags in that merge. This does the same
    fetch-merge-write per notebook server-side, in one request.

    Deliberately takes an explicit "filenames" list rather than a
    search/tag filter the way GET /api/notebooks and DELETE
    /api/tags/{tag} already accept -- the caller already knows exactly
    which notebooks to tag, typically from a preceding GET
    /api/notebooks?search=... of its own, and an explicit list keeps this
    endpoint's effect fully predictable from its own request body alone,
    without re-deriving GET /api/notebooks' filtering rules a second time
    here for a "tag everything currently matching X" semantics that could
    silently pick up notebooks uploaded *after* the caller last checked.

    Reuses the exact per-file "one bad entry doesn't abort the batch"
    contract POST /api/upload/batch already established: each filename is
    processed independently, and "results" reports one {"filename",
    "status", ...} entry per filename -- "success" (with that notebook's
    resulting full tag set) or "error" (with the HTTPException detail
    that filename's own application would have raised on its own, e.g. a
    404 for a filename that doesn't exist, or the same 400
    _validate_and_normalize_tags already raises if merging `tag` in would
    push that one notebook over _MAX_TAGS_PER_NOTEBOOK). The response is
    always 200 -- the batch request itself was handled, even if every
    filename in it failed -- with "succeeded_count"/"failed_count"
    summarizing "results" the same way POST /api/upload/batch's own
    identical fields already do.

    "dry_run" (optional, default false, in the request body) reports the
    exact same per-filename "results" a real batch would -- each
    filename's own resulting merged "tags" on success, or the identical
    "error" a real application would raise -- without writing a single
    notebook's own tags sidecar file, the same preview POST
    /api/notebooks/tags-batch's own "dry_run" already provides for its own
    similarly irreversible (overwrites each entry's previous tag set)
    batch write.
    """

    filenames = data.get("filenames")

    if (
        not isinstance(filenames, list)
        or not filenames
        or not all(isinstance(f, str) for f in filenames)
    ):
        raise HTTPException(
            status_code=400,
            detail="filenames must be a non-empty list of strings"
        )

    _validate_batch_entry_count(filenames, noun="filenames")

    # Validate/normalize the tag itself once, up front, reusing the exact
    # same per-tag rules PUT .../tags already enforces (strip whitespace,
    # reject empty, reject over-length) -- a single-element list in, one
    # cleaned tag out. Deliberately outside the per-filename try/except
    # below: an invalid `tag` is this whole request's fault, not any one
    # filename's, so it's rejected once for the entire batch rather than
    # repeated as the same "error" entry for every filename in it.
    tag = _validate_and_normalize_tags([tag])[0]

    dry_run = bool(data.get("dry_run", False))

    results = []
    succeeded_count = 0
    failed_count = 0

    for filename in filenames:

        try:

            file_path = resolve_upload_path(filename)

            if not file_path.is_file():

                raise HTTPException(
                    status_code=404,
                    detail="Notebook file not found"
                )

            existing_tags = _read_notebook_tags(file_path.name)
            merged_tags = _validate_and_normalize_tags(existing_tags + [tag])

            if not dry_run:
                _write_notebook_tags(file_path.name, merged_tags)

            results.append({
                "filename": filename,
                "status": "success",
                "tags": merged_tags,
            })
            succeeded_count += 1

        except HTTPException as exc:

            results.append({
                "filename": filename,
                "status": "error",
                "detail": exc.detail,
            })
            failed_count += 1

    return {
        "status": "success",
        "dry_run": dry_run,
        "tag": tag,
        "results": results,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
    }


@router.post("/tags/{tag}/remove")
def remove_tag_batch(tag: str, data: dict):
    """Remove `tag` from a caller-chosen set of already-uploaded notebooks
    in one call, leaving each one's other tags untouched.

    DELETE /api/tags/{tag} already retires a tag from *every* notebook
    that carries it, and POST /api/tags/{tag}/apply already adds a tag to
    a caller-chosen *set* of notebooks -- but there was no way to remove a
    tag from just a caller-chosen set, the mirror image of apply. Before
    this, discarding a tag from a handful of notebooks without touching
    every other notebook that also carries it meant GETting each target
    notebook's current tags, dropping the one tag client-side, and PUTting
    the reduced set back -- one round trip per notebook, same as
    POST /api/tags/{tag}/apply's own docstring already describes for the
    add case.

    Deliberately takes an explicit "filenames" list, the same reasoning
    POST /api/tags/{tag}/apply's own docstring already gives for that
    endpoint: the caller already knows exactly which notebooks to affect,
    typically from a preceding GET /api/notebooks?tag=<tag> or
    ?search=... of its own.

    Reuses the exact per-file "one bad entry doesn't abort the batch"
    contract POST /api/tags/{tag}/apply already established: each filename
    is processed independently, and "results" reports one {"filename",
    "status", ...} entry per filename -- "success" (with that notebook's
    resulting tag set) or "error" (with the HTTPException detail that
    filename's own removal would have raised on its own, e.g. a 404 for a
    filename that doesn't exist). A notebook that exists but never carried
    `tag` in the first place still counts as "success" with its tags
    unchanged -- removing a tag that isn't there is a no-op, not an error,
    the same "nothing to act on is still a valid outcome" reasoning
    DELETE /api/tags/{tag}'s own empty "affected_notebooks" already
    follows for the whole-catalog case.

    "dry_run" (optional, default false, in the request body) reports the
    exact same per-filename "results" a real batch would -- each
    filename's own resulting "tags" (with `tag` already removed) on
    success, or the identical "error" a real removal would raise --
    without writing a single notebook's own tags sidecar file, the
    identical preview POST /api/tags/{tag}/apply's own "dry_run" already
    provides for the add case.
    """

    filenames = data.get("filenames")

    if (
        not isinstance(filenames, list)
        or not filenames
        or not all(isinstance(f, str) for f in filenames)
    ):
        raise HTTPException(
            status_code=400,
            detail="filenames must be a non-empty list of strings"
        )

    _validate_batch_entry_count(filenames, noun="filenames")

    # Validated the same way POST /api/tags/{tag}/apply validates the tag
    # it's adding -- once, up front, for the whole batch, since an invalid
    # `tag` is this request's fault rather than any one filename's.
    tag = _validate_and_normalize_tags([tag])[0]

    dry_run = bool(data.get("dry_run", False))

    results = []
    succeeded_count = 0
    failed_count = 0

    for filename in filenames:

        try:

            file_path = resolve_upload_path(filename)

            if not file_path.is_file():

                raise HTTPException(
                    status_code=404,
                    detail="Notebook file not found"
                )

            remaining_tags = [
                t for t in _read_notebook_tags(file_path.name) if t != tag
            ]

            if not dry_run:
                _write_notebook_tags(file_path.name, remaining_tags)

            results.append({
                "filename": filename,
                "status": "success",
                "tags": remaining_tags,
            })
            succeeded_count += 1

        except HTTPException as exc:

            results.append({
                "filename": filename,
                "status": "error",
                "detail": exc.detail,
            })
            failed_count += 1

    return {
        "status": "success",
        "dry_run": dry_run,
        "tag": tag,
        "results": results,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
    }


@router.patch("/tags/{tag}")
def rename_tag(tag: str, data: dict):
    """Rename `tag` to `data["new_tag"]` on every notebook that currently
    carries it, in one call.

    DELETE /api/tags/{tag} and POST /api/tags/{tag}/apply already cover
    retiring a tag everywhere and adding one to a caller-chosen set of
    notebooks, but neither covers the much more common "I typo'd a tag"
    or "we're renaming 'prod' to 'production'" case -- before this, fixing
    a tag's spelling across the whole catalog meant DELETE-ing the old tag
    and then POST .../apply-ing the new one, two separate round trips with
    no atomicity between them (a crash in between leaves every affected
    notebook missing the tag entirely, since the delete already
    committed), and no way to tell, from the two calls alone, that they
    were meant as one rename rather than an unrelated delete followed by
    an unrelated apply.

    Every notebook that already has `new_tag` before the rename simply
    keeps it -- `tag` is dropped and `new_tag` was already present, so
    nothing changes for that notebook's resulting set beyond `tag` being
    gone, the same "one tag in, deduplicated set out" contract
    _validate_and_normalize_tags already guarantees for
    PUT /api/notebooks/{filename}/tags.

    Every other notebook's tags -- including ones that never carried `tag`
    at all -- are left completely untouched, the same guarantee DELETE
    /api/tags/{tag} already makes.

    "dry_run" (optional, default false, in the request body) reports the
    exact same "affected_notebooks" a real rename would, without writing
    a single notebook's own tags -- the identical preview DELETE
    /api/tags/{tag}'s own "dry_run" already provides for that endpoint's
    own identical catalog-scan-then-mutate shape, just applied to a
    rename instead of an outright removal. The top-level response's own
    "dry_run" field echoes back whether this call actually renamed
    anything.
    """

    new_tag = data.get("new_tag")

    if not isinstance(new_tag, str):

        raise HTTPException(
            status_code=400,
            detail="new_tag must be a string"
        )

    new_tag = _validate_and_normalize_tags([new_tag])[0]

    if new_tag == tag:

        raise HTTPException(
            status_code=400,
            detail="new_tag must be different from the current tag"
        )

    dry_run = bool(data.get("dry_run", False))

    upload_root = Path(UPLOAD_DIR)

    affected_notebooks = []

    for entry in sorted(upload_root.iterdir()):

        if not (entry.is_file() and entry.suffix == ".ipynb"):
            continue

        notebook_tags = _read_notebook_tags(entry.name)

        if tag not in notebook_tags:
            continue

        if not dry_run:

            renamed_tags = _validate_and_normalize_tags(
                [t for t in notebook_tags if t != tag] + [new_tag]
            )

            _write_notebook_tags(entry.name, renamed_tags)

        affected_notebooks.append(entry.name)

    return {
        "status": "success",
        "dry_run": dry_run,
        "tag": tag,
        "new_tag": new_tag,
        "affected_notebooks": affected_notebooks,
        "notebook_count": len(affected_notebooks),
    }


# Same NOTEBOOK_API_* env-var convention as MAX_UPLOAD_BYTES above.
# GET /api/functions, GET /api/notebooks (its own "search"/
# "description_search"), and GET /api/notebooks/search-content all let a
# caller opt into "regex": true, matching the compiled pattern against
# every uploaded notebook's own function names, filenames/descriptions,
# or full code-cell source respectively -- the last of these potentially
# many megabytes per notebook, across the whole catalog, per request. A
# short, ordinary-looking pattern is enough to make that catastrophic: no
# limit here bounds how long a caller-supplied pattern itself can be,
# unlike every other client-controlled size this project already caps
# (MAX_TAG_LENGTH, MAX_DESCRIPTION_LENGTH, ...).
MAX_SEARCH_REGEX_LENGTH = int(
    os.getenv("NOTEBOOK_API_MAX_SEARCH_REGEX_LENGTH", "200")
)

# re._parser/re._constants are CPython's own private regex-compiler
# internals (re._parser was sre_parse before Python 3.11) -- not a
# documented, version-stability-guaranteed public API, but the only way
# to inspect a pattern's actual parsed structure (nested groups,
# repetition counts, alternation branches, ...) rather than re-deriving
# an approximation of it by hand-scanning the raw pattern *string*, which
# would itself be trivially foolable by anything requiring real parsing
# (a quantifier inside a character class, an escaped literal "+", a
# non-capturing group, ...). Imported defensively: if either module's
# name or shape ever changes in a future CPython release, every caller
# below falls back to skipping just this one extra static check (see
# _regex_has_nested_unbounded_repetition's own docstring) -- re.compile's
# own existing re.error handling still catches a syntactically invalid
# pattern either way, so this is strictly additive, never a new way for
# a request to fail that wasn't already possible before it existed.
try:
    import re._parser as _sre_parser
    import re._constants as _sre_constants
except ImportError:  # pragma: no cover - defensive only

    _sre_parser = None
    _sre_constants = None


def _regex_has_nested_unbounded_repetition(parsed_pattern, inside_unbounded_repeat=False):
    """Whether `parsed_pattern` (an re._parser.parse(...) result, or one
    of its own nested SubPattern/branch lists) contains an unbounded
    repetition ("+"/"*"/a "{n,}" with no upper bound) directly or
    indirectly nested inside another one -- the textbook shape behind
    catastrophic backtracking: "(a+)+", "(a*)*", "(.+)*", and equivalents
    written with a non-capturing group, a nested "\\d+"/"\\w+", etc. all
    share this same structure, and CPython's own `re` engine (unlike
    some other languages' regex engines) has no built-in guard against
    the exponential-time blowup it causes when matched against a long
    enough non-matching input.

    Deliberately conservative rather than a precise "can these two
    repeated sub-patterns actually match overlapping content" analysis
    (the full version of that problem is the actual hard part of
    ReDoS detection in general) -- flags *any* nested unbounded
    repetition, whether or not the inner and outer repeated content
    could truly overlap. "(a+)+" is flagged (correctly, it's
    exponential); so is the safe-in-practice but structurally identical
    "([a-z]+\\d+)+", a false positive this function accepts in exchange
    for staying simple enough to reason about and test exhaustively.
    Confirmed empirically to not flag any of this project's own already-
    existing search patterns in its own test suite (plain literals,
    "\\w+", alternation, character classes, "{m,n}" bounds, ...).

    Recurses through SUBPATTERN (an explicit "(...)"/"(?:...)" group),
    BRANCH ("a|b|c" alternation -- checked per-branch, since only one
    branch is ever actually taken at a time), and ASSERT/ASSERT_NOT (a
    "(?=...)"/"(?!...)" lookaround) -- every construct re._parser can
    nest a repetition inside. A bounded repetition ("{2,5}", or a bare
    literal/no repetition at all) does not itself set
    "inside_unbounded_repeat", so "(a{2,5})+" is not flagged: the total
    work it can do is still bounded by the *outer* repetition's own
    count, not exponential in the input length the way a truly unbounded
    inner repetition is.
    """
    for opcode, argument in parsed_pattern:

        if opcode is _sre_constants.MAX_REPEAT or opcode is _sre_constants.MIN_REPEAT:

            _, max_count, subpattern = argument
            is_unbounded = max_count is _sre_parser.MAXREPEAT

            if is_unbounded and inside_unbounded_repeat:
                return True

            if _regex_has_nested_unbounded_repetition(
                subpattern,
                inside_unbounded_repeat=inside_unbounded_repeat or is_unbounded,
            ):
                return True

        elif opcode is _sre_constants.SUBPATTERN:

            _, _, _, subpattern = argument

            if _regex_has_nested_unbounded_repetition(subpattern, inside_unbounded_repeat):
                return True

        elif opcode is _sre_constants.BRANCH:

            _, branches = argument

            for branch in branches:
                if _regex_has_nested_unbounded_repetition(branch, inside_unbounded_repeat):
                    return True

        elif opcode in (_sre_constants.ASSERT, _sre_constants.ASSERT_NOT):

            _, subpattern = argument

            if _regex_has_nested_unbounded_repetition(subpattern, inside_unbounded_repeat):
                return True

    return False


def _compile_search_regex(pattern_text, field_name="search"):
    """Compile `pattern_text` (a "regex": true query-param value from
    search_functions/list_notebooks/search_notebook_content below) into
    a case-insensitive re.Pattern -- or raise a 400 HTTPException a
    caller can act on, never a raw re.error (or, previously, no error at
    all until the match itself hangs the process -- see
    MAX_SEARCH_REGEX_LENGTH/_regex_has_nested_unbounded_repetition's own
    comments above for why both checks below exist).

    `field_name` only changes the error message's own wording (e.g.
    "search"/"description_search", matching whichever query param this
    pattern actually came from) -- it has no effect on the checks
    themselves.
    """
    if len(pattern_text) > MAX_SEARCH_REGEX_LENGTH:

        raise HTTPException(
            status_code=400,
            detail=(
                f"{field_name} exceeds the maximum regular expression "
                f"length of {MAX_SEARCH_REGEX_LENGTH} characters"
            )
        )

    if _sre_parser is not None:

        try:
            parsed = _sre_parser.parse(pattern_text)

        except Exception:
            # Anything from a syntactically invalid pattern (re.compile
            # below already reports that one, with its own well-formed
            # re.error message -- no reason to duplicate or preempt it
            # here with a differently-worded one) to a future CPython
            # release having changed this private module's own behavior
            # out from under it -- either way, silently skip just this
            # one extra check rather than fail the request over it.
            parsed = None

        if parsed is not None and _regex_has_nested_unbounded_repetition(parsed):

            raise HTTPException(
                status_code=400,
                detail=(
                    f"{field_name} contains a repetition nested inside "
                    "another repetition with no upper bound (e.g. "
                    '"(a+)+") -- matching a pattern shaped like this '
                    "against real content can take catastrophically "
                    "long. Simplify the pattern."
                )
            )

    try:
        return re.compile(pattern_text, re.IGNORECASE)

    except re.error as e:

        raise HTTPException(
            status_code=400,
            detail=f"{field_name} is not a valid regular expression: {e}"
        )


@router.get("/functions")
def search_functions(
    search: str = None, tag: str = None, sha256: str = None,
    tags: str = None, tags_match: str = "any",
    modified_after: str = None, modified_before: str = None, regex: bool = False,
    sort: str = "name", order: str = "asc",
    limit: int = None, offset: int = 0, format: str = "json",
    checksums: bool = False,
):
    """Find which uploaded notebooks define a function whose name
    contains `search` (case-insensitive), across every notebook in
    UPLOAD_DIR at once.

    GET /api/notebooks?search=<text> already matches a substring of a
    notebook's own *filename* -- but a notebook's filename tells a caller
    nothing about what functions it actually defines. Before this,
    answering "which of my uploaded notebooks already has a function
    called `train_model`" (before writing a duplicate under a different
    notebook, or auditing which notebooks would expose a `/train_model`
    endpoint once compiled) meant downloading and inspecting every
    uploaded notebook one at a time -- POST /api/inspect works on exactly
    one notebook_path per call, with nothing to search across the whole
    UPLOAD_DIR at once.

    Reuses inspector._extract_notebook_functions -- the same
    extract-every-cell/deduplicate pipeline inspect_notebook_data's own
    "functions" field already runs on a single notebook -- so a match
    here reports the exact same function shape (name, args, return_type,
    is_async, ...) that endpoint already would for the same notebook,
    with nothing about what counts as a "function" redefined for this
    endpoint. Only ever reads notebooks, never GENERATED_DIR or
    UPLOAD_DIR's tag sidecars -- no COMPILE_LOCK needed, unlike routes
    that walk GENERATED_DIR while a concurrent compile could be rewriting
    it.

    A notebook that fails to parse (MALFORMED_NOTEBOOK_ERRORS -- e.g. one
    tampered with directly on disk, outside of POST /api/upload's own
    validation) is silently skipped rather than failing this entire
    bulk scan over one unrelated notebook's own bad content -- the same
    "one bad entry doesn't sink a bulk listing" precedent
    _read_notebook_tags already sets for a corrupt tags sidecar file.

    "tag" (optional) scopes the scan to only notebooks currently carrying
    that exact tag, the same exact-match GET /api/notebooks?tag= already
    filters by -- closing the gap between this endpoint's own
    catalog-wide scan and a caller who only cares about one category of
    notebooks (e.g. "which of my *production* notebooks still define
    `train_model`"), which previously meant scanning every notebook's own
    functions and filtering the response down client-side afterward. A
    notebook that fails to parse is still silently skipped exactly as
    above, whether or not it happens to carry "tag" -- reading its tags
    sidecar first only to then discard it as unparseable would be wasted
    work either way.

    "tags" (optional, a comma-separated list) plus "tags_match" ("any",
    the default -- an OR, or "all" -- an AND) scope the scan the way
    "tag" does but across several tags at once, the identical pair GET
    /api/notebooks, GET /api/notebooks/duplicates, GET
    /api/notebooks/storage, DELETE /api/notebooks, GET
    /api/notebooks/export, DELETE /api/notebooks/versions, GET
    /api/validate-all and POST /api/notebooks/duplicates/resolve already
    accept. Before this, "which function does every notebook tagged both
    'production' and 'v2' define" (an AND), or the "staging"-or-"canary"
    equivalent (an OR), could not be expressed here at all -- only one
    exact "tag" -- so a caller had to scan the entire catalog and filter
    the response down client-side. Composes with "tag"/"sha256"/
    "modified_*" as an AND; an unrecognized "tags_match" is rejected with
    400 before a single notebook is even read.

    "sha256" (optional) scopes the scan the identical way "tag" does, but
    to only the notebook(s) whose exact content hashes to it -- the same
    exact-content filter GET /api/notebooks?sha256= already offers,
    closing the gap GET /api/notebooks/duplicates' own docstring already
    names for filename-based tooling in general: a notebook can be
    renamed or re-uploaded under a different filename while keeping the
    same bytes, so a caller who just found a duplicate-content group via
    that endpoint had no way to search *only* those copies for a
    function name -- "tag" doesn't help either, since duplicates
    commonly carry different tags (or none at all). Composes with "tag"
    as an AND, the same composition GET /api/notebooks already gives the
    same two filters together.

    "modified_after"/"modified_before" (each an optional ISO 8601
    datetime, see _parse_iso_datetime_query_param) scope the scan to only
    notebooks whose own file mtime falls on or after/on or before that
    instant, inclusive on both ends -- the identical absolute-date-range
    filter GET /api/notebooks' own "modified_after"/"modified_before"
    already provide for the notebook catalog, just applied here to which
    notebooks get *scanned* for a matching function instead of which get
    *listed*. Before this, answering "which notebook touched in a
    specific incident window already defines a function called
    `train_model`" (or excluding notebooks a caller knows predate a
    naming convention) meant scanning the entire catalog and filtering
    the response down client-side by "modified_at" (present on every GET
    /api/notebooks entry, absent from this endpoint's own "matches").
    Composes with "tag"/"sha256" as an AND, the same narrowing every
    other filter here already applies. A naive value (no UTC offset) is
    assumed to already be UTC, matching how GET /api/notebooks' own
    "modified_at" is always rendered. "modified_after" later than
    "modified_before" is rejected with 400, the same way it already is
    there.

    "limit"/"offset" page the returned "matches" (one entry per matching
    notebook, each with every one of its own matching functions) the
    identical way GET /api/notebooks' own "limit"/"offset" already page
    the notebook catalog -- before this, a catalog with many notebooks
    defining a commonly-searched name always returned every matching
    notebook's own entry in one response. Applied last, after every
    "tag"-matching notebook has already been scanned (still needed in
    full to compute "notebook_count" correctly); a negative "offset" is
    rejected with 400 and a non-positive "limit" the same way GET
    /api/notebooks' own do. "notebook_count" always reflects every
    matching notebook, never just the current page, the same "totals
    describe the whole matching set" reasoning GET /api/notebooks/
    storage's own identically-paginated running totals already follow.

    "regex" (optional, default false) treats `search` as a
    case-insensitive Python regular expression instead of a plain
    substring against each function's own name -- the identical "regex"
    GET /api/notebooks/search-content's own "search" field already
    supports for matching a *cell's* raw source, just applied here to a
    *function name* instead. Useful for a naming-convention audit a
    plain substring can't express (e.g. every function name ending in
    "_v1"/"_v2", to find candidates for a rename sweep before they become
    public endpoints) rather than one specific, already-known name. A
    `search` that isn't a valid pattern under "regex" is rejected with
    400, naming the underlying re.error, before a single notebook is even
    read. Leaving "regex" false (the default) behaves exactly as before
    this -- a plain substring match, byte for byte identical to the
    previous implementation.

    "format" (optional, default "json") returns "csv" instead -- the
    same "csv"/"json" choice GET /api/notebooks, GET
    /api/notebooks/storage, GET /api/deploy/history, and GET
    /api/compile/history's own "format" already offer for their own
    listings, just applied here to a function-name search's own matches.
    Unlike those, "matches" here is one entry per *notebook* (each with
    its own nested "functions" list) -- flattened to one CSV row per
    *matching function* instead, since a spreadsheet has no native way to
    represent a nested list within a single cell. Column order is
    "filename,function_name,args,return_type,is_async"; "args" (a list of
    {"name", "type", ...} dicts) is rendered as "name:type" pairs joined
    with ";" (a bare type-less arg renders as just "name"), the same ";"
    separator every other CSV export in this file already uses for a
    list-valued field. An unrecognized "format" is rejected with 400
    before a single notebook is even read.

    "checksums" (optional, default false) additionally pairs each
    "matches" entry with its own "sha256" -- the same
    hash_notebook_file already computed here for "sha256"'s own filter
    (or freshly, when only "checksums" is given), the identical opt-in
    GET /api/notebooks' own "checksums" already provides. A caller who
    found several differently-named matches for the same function name
    (e.g. to feed the byte-identical ones into GET
    /api/notebooks/duplicates?sha256= or DELETE /api/notebooks/versions
    ?sha256=) previously had to issue a separate GET /api/notebooks
    ?checksums=true round trip per match just to learn which were
    duplicates of each other. CSV export gains a matching "sha256"
    column only when "checksums" is given, so a plain `format=csv`
    request's own column set is unchanged from before this existed.

    "sort" and "order" mirror GET /api/notebooks' own identical pair --
    before this, "matches" was always returned in the fixed alphabetical-
    by-filename order `sorted(upload_root.iterdir())` itself iterates in,
    with no way to see the most-recently-touched matching notebook first,
    or -- unique to a search result, with no GET /api/notebooks
    counterpart -- the notebook defining the *most* matching functions
    first, without a caller sorting the already-fetched "matches" itself
    client-side. "sort" is one of "name" (the previous, and still
    default, order), "modified" (each matching notebook's own file
    mtime, the same field GET /api/notebooks' own "modified"/
    "modified_after"/"modified_before" already use), or "match_count"
    (how many of that notebook's own functions matched `search` -- i.e.
    `len(functions)` on each "matches" entry); "order" is "asc" (default)
    or "desc". Applied after every filter above has already narrowed
    down which notebooks match at all, but before "limit"/"offset" page
    the result -- the same ordering GET /api/notebooks' own "sort"/
    "order"/"limit"/"offset" already establish. An invalid "sort"/"order"
    value is rejected with 400, the same way GET /api/notebooks' own is.
    """

    if format not in ("json", "csv"):

        raise HTTPException(
            status_code=400,
            detail="format must be 'json' or 'csv'"
        )

    if sort not in _SEARCH_SORT_KEYS:

        raise HTTPException(
            status_code=400,
            detail=f"sort must be one of {sorted(_SEARCH_SORT_KEYS)}"
        )

    if order not in _NOTEBOOK_SORT_ORDERS:

        raise HTTPException(
            status_code=400,
            detail=f"order must be one of {sorted(_NOTEBOOK_SORT_ORDERS)}"
        )

    if not search:

        raise HTTPException(
            status_code=400,
            detail="search is required"
        )

    if offset < 0:

        raise HTTPException(
            status_code=400,
            detail="offset must be a non-negative integer"
        )

    if limit is not None and limit <= 0:

        raise HTTPException(
            status_code=400,
            detail="limit must be a positive integer"
        )

    modified_after_dt = _parse_iso_datetime_query_param(modified_after, "modified_after")
    modified_before_dt = _parse_iso_datetime_query_param(modified_before, "modified_before")

    if (
        modified_after_dt is not None and modified_before_dt is not None
        and modified_after_dt > modified_before_dt
    ):
        raise HTTPException(
            status_code=400,
            detail="modified_after must not be later than modified_before"
        )

    if tags_match not in ("any", "all"):

        raise HTTPException(
            status_code=400,
            detail="tags_match must be 'any' or 'all'"
        )

    tags_filter = (
        {t.strip() for t in tags.split(",") if t.strip()} if tags else None
    )

    if regex:

        pattern = _compile_search_regex(search)

    else:

        pattern = None
        search_lower = search.lower()

    upload_root = Path(UPLOAD_DIR)

    # (name, mtime, match_count, match entry dict) tuples -- see GET
    # /api/notebooks' own identical comment above `entries.sort` in
    # list_notebooks for why the raw sortable values are kept alongside
    # the dict rather than re-derived from it afterward.
    scored_matches = []

    for entry in sorted(upload_root.iterdir()):

        if not (entry.is_file() and entry.suffix == ".ipynb"):
            continue

        if tag and tag not in _read_notebook_tags(entry.name):
            continue

        if tags_filter is not None:

            notebook_tags_set = set(_read_notebook_tags(entry.name))

            if tags_match == "all":
                if not tags_filter.issubset(notebook_tags_set):
                    continue
            elif not tags_filter & notebook_tags_set:
                continue

        entry_sha256 = hash_notebook_file(entry) if (sha256 or checksums) else None

        if sha256 and entry_sha256 != sha256:
            continue

        entry_mtime = entry.stat().st_mtime

        if modified_after_dt is not None or modified_before_dt is not None:

            entry_modified_at = datetime.fromtimestamp(
                entry_mtime, tz=timezone.utc
            )

            if modified_after_dt is not None and entry_modified_at < modified_after_dt:
                continue

            if modified_before_dt is not None and entry_modified_at > modified_before_dt:
                continue

        try:

            functions = _extract_notebook_functions(str(entry))

        except MALFORMED_NOTEBOOK_ERRORS:
            continue

        if pattern is not None:

            matching_functions = [
                func for func in functions if pattern.search(func["name"])
            ]

        else:

            matching_functions = [
                func for func in functions
                if search_lower in func["name"].lower()
            ]

        if matching_functions:

            match_entry = {
                "filename": entry.name,
                "functions": matching_functions,
            }

            if checksums:
                match_entry["sha256"] = entry_sha256

            scored_matches.append(
                (entry.name, entry_mtime, len(matching_functions), match_entry)
            )

    sort_key_index = {"name": 0, "modified": 1, "match_count": 2}[sort]

    scored_matches.sort(
        key=lambda scored: scored[sort_key_index],
        reverse=(order == "desc"),
    )

    matches = [scored[3] for scored in scored_matches]

    notebook_count = len(matches)

    paginated_matches = (
        matches[offset:offset + limit] if limit is not None else matches[offset:]
    )

    if format == "csv":

        buffer = io.StringIO()
        writer = csv.writer(buffer)

        header = ["filename", "function_name", "args", "return_type", "is_async"]
        if checksums:
            header.append("sha256")
        writer.writerow(header)

        for match in paginated_matches:

            for func in match["functions"]:

                args = ";".join(
                    f"{arg['name']}:{arg['type']}" if arg.get("type") else arg["name"]
                    for arg in func.get("args", [])
                )

                row = [
                    match["filename"],
                    func["name"],
                    args,
                    func.get("return_type") or "",
                    func.get("is_async", False),
                ]
                if checksums:
                    row.append(match["sha256"])

                writer.writerow(row)

        return StreamingResponse(
            iter([buffer.getvalue()]),
            media_type="text/csv",
            headers={
                "Content-Disposition": 'attachment; filename="functions.csv"',
            },
        )

    return {
        "status": "success",
        "search": search,
        "regex": regex,
        "matches": paginated_matches,
        "notebook_count": notebook_count,
        "limit": limit,
        "offset": offset,
    }


def _notebook_metadata_entry(
    entry, compiled_path, compiled_sha256, compiled_at, compiled_version_id=None,
    checksums=False,
):
    """Build one notebook's own metadata dict -- the exact shape GET
    /api/notebooks' own "notebooks" list already returns per entry (see
    its own docstring for what each field means and why it exists).
    Shared with GET /api/notebooks/{filename}/info below, so a
    single-notebook metadata fetch can never drift from the identical
    entry already embedded in the full list for the same notebook.

    "compiled_version_id" mirrors "compiled_at" -- present only for the
    currently-compiled entry, null when that compile came from the
    notebook's own current content rather than one of its previously
    snapshotted versions (see write_compile_metadata's own docstring,
    backend/compiler.py, for what a non-null value means).

    "source_url" (added alongside POST /api/notebooks/import-url's own
    persisted sidecar, not a separate change) is
    _read_notebook_source_url(entry.name) -- the URL this notebook was
    originally imported from, or null for one uploaded directly (POST
    /api/upload, /api/upload/batch, /api/notebooks/import) or imported
    before this field existed. The identical "unconditional, best-effort
    metadata" treatment "tags"/"description" already get, not gated
    behind "checksums" or any other opt-in flag.

    "checksums" (optional, default false) adds a "sha256" field -- the
    same hash_notebook_file (backend/compiler.py) already computes for
    every other content-identity check in this project (GET
    /api/notebooks?sha256=, GET /api/generated's own "checksums", GET
    /api/notebooks/{filename}/versions' own "checksums", ...), just
    applied here to a notebook's own current content instead. Before
    this, none of GET /api/notebooks, GET /api/notebooks/{filename}/info,
    or POST /api/notebooks/info-batch ever reported a notebook's own
    hash at all -- learning it meant already knowing it (to pass as GET
    /api/notebooks?sha256=<guess>, which only confirms a match/no-match,
    never reveals an unknown one) or a completely separate GET
    /api/notebooks/{filename} download purely to hash the bytes
    afterward. Reuses the hash notebook_changed_since_compile below
    already computes for the currently-compiled entry rather than
    hashing it twice.
    """

    entry_stat = entry.stat()

    is_currently_compiled = (
        compiled_path is not None and entry.resolve() == compiled_path
    )

    current_sha256 = (
        hash_notebook_file(entry) if (checksums or is_currently_compiled) else None
    )

    notebook_entry = {
        "filename": entry.name,
        "size_bytes": entry_stat.st_size,
        "modified_at": datetime.fromtimestamp(
            entry_stat.st_mtime, tz=timezone.utc
        ).isoformat(),
        "currently_compiled": is_currently_compiled,
        "tags": _read_notebook_tags(entry.name),
        "description": _read_notebook_description(entry.name),
        "source_url": _read_notebook_source_url(entry.name),
        "per_notebook_app": _per_notebook_app_info(entry.name, entry),
    }

    if is_currently_compiled:
        notebook_entry["notebook_changed_since_compile"] = (
            compiled_sha256 is not None
            and current_sha256 != compiled_sha256
        )
        notebook_entry["compiled_at"] = compiled_at
        notebook_entry["compiled_version_id"] = compiled_version_id

    if checksums:
        notebook_entry["sha256"] = current_sha256

    return notebook_entry


def _parse_iso_datetime_query_param(value, field_name):
    """Parse `value` (a caller-supplied ISO 8601 datetime string, or
    None) into a timezone-aware datetime, or None if `value` itself is
    None -- shared by GET /api/notebooks' own "modified_after"/
    "modified_before" below so both are parsed/validated identically.

    A naive value (no offset/"Z") is assumed to already be UTC, the same
    timezone _notebook_metadata_entry's own "modified_at" field is always
    rendered in (datetime.fromtimestamp(..., tz=timezone.utc)) -- so a
    caller comparing this endpoint's own "modified_at" output back
    against these query params, unchanged, compares correctly without
    having to append an explicit offset itself.

    Raises HTTPException(400) naming `field_name` for a value that isn't
    a valid ISO 8601 datetime at all, rather than silently treating a
    typo'd value as "no filter" -- the same "fail loudly on a malformed
    filter" precedent every other query-param validation in this file
    already follows.
    """
    if value is None:
        return None

    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"{field_name} must be an ISO 8601 datetime"
        )

    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


@router.get("/notebooks")
def list_notebooks(
    search: str = None,
    sort: str = "name",
    order: str = "asc",
    limit: int = None,
    offset: int = 0,
    tag: str = None,
    tags: str = None,
    tags_match: str = "any",
    description_search: str = None,
    source_url_search: str = None,
    regex: bool = False,
    sha256: str = None,
    modified_after: str = None,
    modified_before: str = None,
    format: str = "json",
    checksums: bool = False,
    untagged: bool = False,
    undescribed: bool = False,
    no_source_url: bool = False,
):
    """List previously uploaded notebooks.

    /api/upload was previously a one-way door: notebooks could be
    uploaded but never listed or removed again through the API, so a
    dashboard frontend had no way to let a user pick a previously
    uploaded notebook without re-uploading it, and the uploads directory
    could only grow.

    Each entry's "currently_compiled" flag -- added alongside this same
    docstring's original feature, not a separate change -- says whether
    this is the notebook that produced whatever's currently in
    GENERATED_DIR, which nothing here previously exposed at all: a
    dashboard frontend had to track that itself client-side, which is
    fragile (lost on refresh) and wrong the moment a second compile
    happens without it finding out.

    The currently-compiled entry additionally gets
    "notebook_changed_since_compile": even once "this is the
    currently-compiled notebook" was known, there was still no way to
    tell whether it had since been edited and re-uploaded (e.g. via
    /api/upload?overwrite=true) *after* the compile that produced the
    current generated/ output -- silently leaving the served app stale
    relative to a notebook a caller might think it still matches exactly.

    It also gets "compiled_at", the timestamp write_compile_metadata
    recorded when that compile happened -- already written to
    .compile_metadata.json for every compile and already read by this
    endpoint to resolve the fields above, but previously discarded rather
    than returned. Without it, a caller could tell *that* the currently
    running app might be stale (via notebook_changed_since_compile) but
    had no way to tell *how* stale -- e.g. to show "last compiled 3
    minutes ago" -- without a separate, redundant read of the same file.

    The currently-compiled entry also gets "compiled_version_id" --
    null for an ordinary compile of this notebook's own current content,
    or the version_id of one of its own previously snapshotted versions
    POST /api/compile was pinned to instead (see that endpoint's own
    "version_id" and write_compile_metadata's own docstring, backend/
    compiler.py). Before this, telling a version-pinned compile apart
    from an ordinary one meant cross-referencing compile history by
    "source_notebook_sha256" and hoping nothing else happened to produce
    the same hash.

    "search", "sort", and "order" close a gap that only gets worse as
    UPLOAD_DIR accumulates notebooks over a dashboard's lifetime: before
    this, the response was always every ".ipynb" file in UPLOAD_DIR, in a
    fixed alphabetical-by-filename order, with no way to find one by name
    or see the newest/largest first short of a caller sorting/filtering
    the full list itself on every page load. "search" matches a
    case-insensitive substring of the filename; "sort" is one of "name"
    (the previous, and still default, order), "size", or "modified"; and
    "order" is "asc" (default) or "desc". An invalid "sort"/"order" value
    is rejected with 400 rather than silently falling back to the
    default, the same way an invalid "format" already is elsewhere in
    this file (see POST /api/export-openapi).

    "limit" and "offset" close a related gap "search"/"sort"/"order" alone
    didn't: without them, this endpoint always returned every matching
    notebook in one response, no matter how many UPLOAD_DIR has
    accumulated -- a dashboard frontend paginating a large notebook list
    (or simply wanting "the 20 most recently modified") had to fetch the
    entire list on every page load and slice it client-side itself, and a
    caller scripting against this endpoint had no way to bound response
    size at all. "offset" (default 0) is how many matching notebooks,
    after "search"/"sort"/"order" are applied, to skip before the page
    starts; "limit", if given, caps how many are returned from there. Both
    apply after sorting/filtering, not before, so paging through results
    stays stable across pages for a given search/sort/order combination.
    "total_count" is returned alongside the (possibly paginated)
    "notebooks" list -- the count of notebooks matching "search" before
    "limit"/"offset" are applied -- so a caller can compute how many pages
    remain without a separate, unpaginated request just to learn the
    total. A negative "offset", or a "limit" that isn't a positive
    integer, is rejected with 400, the same way an invalid "sort"/"order"
    already is above.

    Each entry's "tags" field lists the labels PUT
    /api/notebooks/{filename}/tags has recorded for it (see
    _read_notebook_tags above), or [] for a notebook that's never been
    tagged. Before tagging existed at all, a dashboard with many uploaded
    notebooks had no way to categorize or group them beyond filename
    "search" -- e.g. separating a handful of "production" notebooks from a
    much larger pile of one-off scratch ones. The "tag" query parameter
    filters the list down to notebooks carrying that exact tag, applied
    (like "search") before "sort"/"limit"/"offset", so it composes with
    every other filter/pagination parameter this endpoint already has.

    "tags" (optional, a comma-separated list) filters by *several* tags
    at once, something "tag" alone can't express: before this, a caller
    wanting "every notebook tagged both 'production' and 'v2'", or
    "every notebook tagged either 'staging' or 'production'", had to
    fetch the whole catalog (or one "tag"-filtered page per tag) and
    intersect/union the results client-side itself. "tags_match"
    (optional, "any" (default) or "all") picks which: "any" keeps a
    notebook carrying at least one of "tags"' own tags (an OR), "all"
    keeps one only if it carries every single one of them (an AND). An
    unrecognized "tags_match" is rejected with 400, before a single
    notebook is even read. Composes with "tag" as an AND when both are
    given (a notebook must satisfy both independently) -- "tag" itself is
    otherwise unchanged, still exact-match-one-tag, and a plain request
    with neither "tags" nor "tags_match" given behaves exactly as before
    this. Empty entries in "tags" (e.g. a trailing comma) are dropped.

    Each entry's "description" field is the freeform text PUT
    /api/notebooks/{filename}/description has recorded for it (see
    _read_notebook_description above), or "" for a notebook that's never
    had one set -- the same "" default GET .../description itself already
    returns for a single notebook, so a caller sees it here without a
    separate follow-up request per notebook.

    "description_search" (composes with "search"/"tag" the identical way
    they already compose with each other, applied before "sort"/"limit"/
    "offset") filters to notebooks whose own description contains this
    text, case-insensitively -- closing the one search this endpoint's
    own "search" (a filename substring) and GET /api/notebooks/search-
    content (a code cell's own raw source) never covered: description
    text a caller wrote specifically to explain *why* a notebook exists,
    invisible to both of those. A notebook with no description at all
    (description "") simply never matches a non-empty
    "description_search", the same way an untagged notebook already never
    matches "tag".

    "source_url_search" filters to notebooks whose own "source_url" (the
    URL POST /api/notebooks/import-url originally fetched them from, see
    GET .../source-url above, "" for one uploaded directly or imported
    before this field existed) contains this text, case-insensitively --
    the identical gap "description_search" just closed for a notebook's
    description, applied here to where it was actually imported *from*
    instead of freeform text a caller wrote about it. Before this,
    answering "which of my notebooks came from this particular repo/host"
    (e.g. auditing every notebook imported from an internal GitHub org
    before rotating a token that URL's own host required) meant fetching
    the entire catalog and checking each entry's own "source_url" by
    hand. A notebook with no "source_url" at all never matches a
    non-empty "source_url_search", the same way an untagged notebook
    already never matches "tag".

    "regex" (optional, default false) treats "search", "description_search",
    and "source_url_search" alike as case-insensitive Python regular
    expressions instead of plain substrings -- the identical "regex" GET
    /api/functions' own "search" (a function name) and GET
    /api/notebooks/search-content's own "search" (a code cell's raw
    source) already support, just applied here across three independent
    text filters at once instead of one. Useful for the same kind of
    pattern a plain substring can't express (e.g. every filename matching
    "^report_2024" to find a specific quarter's uploads, every
    description matching "v[0-9]+" to find ones that mention a version
    number, or every "source_url" matching "^https://github\\.com/myorg/"
    to scope to one organization's own repos). Applies uniformly to
    whichever of "search"/"description_search"/"source_url_search" is
    actually given -- there's no way to make one a regex and another a
    plain substring in the same call. One that isn't a valid pattern
    under "regex" is rejected with 400, naming the underlying re.error
    and which field it came from, before a single notebook is even read.
    Leaving "regex" false (the default) behaves exactly as before this --
    a plain substring match for every field, byte for byte identical to
    the previous implementation.

    "sha256" filters to the notebook(s) whose exact content currently
    hashes to this value -- the same digest GET /api/notebooks/duplicates
    already groups uploads by, and that GET /api/deploy/history's and GET
    /api/compile/history's own "source_notebook_sha256" query params
    already filter by. A notebook can be renamed (PATCH
    /api/notebooks/{filename}) between a compile/deploy and now, so a
    hash read back from either history endpoint had no way to answer
    "is that content still in the catalog, and if so under what
    filename(s) today" short of downloading and re-hashing every
    uploaded notebook by hand. Applied last, after "search"/"tag"/
    "description_search" have already narrowed the candidates -- hashing
    a notebook's full content is real work GET /api/notebooks otherwise
    never does per entry, so it's only ever paid for candidates that
    already passed every cheaper filter first. An unknown hash simply
    yields no matching notebooks, not an error, the same as every other
    filter here.

    "modified_after"/"modified_before" (each an optional ISO 8601
    datetime, see _parse_iso_datetime_query_param above) narrow the
    catalog to notebooks whose own "modified_at" falls on or after/on or
    before that instant -- inclusive on both ends, composing with each
    other and every other filter here identically (applied alongside
    "search"/"tag"/"description_search", before "sha256", the same
    "cheap filters before the one real per-notebook work" ordering
    "sha256" itself already follows). Before this, answering "which
    notebooks changed in the last N days" (a cleanup sweep, an audit
    ahead of a backup) meant fetching the entire catalog via GET
    /api/notebooks?sort=modified and inspecting each entry's own
    "modified_at" by hand, since there was no way to narrow to a window
    server-side at all -- the identical gap "sort"/"order" already closed
    for *ordering* by "modified_at", just never for *filtering* by it. A
    naive value (no UTC offset) is assumed to already be UTC, matching
    "modified_at"'s own rendering, so a value copied straight from an
    earlier response's own "modified_at" field always means what it
    looks like it means. "modified_after" later than "modified_before"
    is rejected with 400 -- a window that can never match anything is a
    caller error worth surfacing, not a silently empty result.

    "format" (optional, default "json") returns "csv" instead -- the
    same "csv"/"json" choice GET /api/notebooks/storage, GET
    /api/deploy/history, and GET /api/compile/history's own "format"
    already offer for their own listings, just applied here to this
    dashboard's own primary notebook catalog, which -- unlike those
    three -- had no export of its own at all: an operator wanting this
    catalog (with its tags/descriptions/staleness) in a spreadsheet had
    to fetch "format": "json" and reshape it by hand. Applies to the
    exact same already-filtered, already-sorted, already-paginated
    "notebooks" the "json" response would return, so every other query
    param here composes with "format" identically. Column order is
    "filename,size_bytes,modified_at,currently_compiled,tags,
    description,notebook_changed_since_compile,compiled_at,
    compiled_version_id" -- every field each "notebooks" entry can carry;
    "tags" (a list) is joined with ";", the same separator GET
    /api/compile/history's own CSV already uses for its own list fields
    ("only"/"exclude"). The last three columns are blank for a notebook
    that isn't the currently-compiled one -- the same notebooks whose
    "json" entry simply omits them outright (see _notebook_metadata_entry
    above) -- rather than left out of the header row itself, so every row
    has the same fixed column count regardless of which notebooks happen
    to be on this page. An unrecognized "format" is rejected with 400
    before a single notebook is even read.

    "checksums" (optional, default false) additionally pairs each
    "notebooks" entry with its own "sha256" -- see
    _notebook_metadata_entry's own docstring for exactly what this closes
    and why. Applied only to the already-filtered, already-sorted,
    already-paginated page actually being returned, not every matching
    notebook -- a notebook "limit"/"offset" already excluded from this
    page is never worth the real work of hashing it just to discard the
    result unread. Off by default, the same "hashing is real work this
    endpoint's existing listing never needed" reasoning GET
    /api/generated's own "checksums" default already follows. CSV export
    gains a matching "sha256" column only when "checksums" is given, so a
    plain `format=csv` request's own column set is unchanged from before
    this existed.

    "untagged", "undescribed" and "no_source_url" (each optional, default
    false) keep only notebooks that carry no tags, have no description,
    or have no recorded source URL respectively -- the catalog-hygiene
    question "which of my notebooks still need curating" that "tag"/
    "description_search"/"source_url_search" can only ever answer for
    something that *is* set (a search for "" matches everything, and no
    exact tag stands for "none"), so finding what was never labelled
    meant fetching the whole catalog and checking each entry's own
    "tags"/"description"/"source_url" by hand. Each composes with every
    other filter as an AND (so "untagged" plus "tag" is naturally
    empty), and "description" counts as missing when it is empty or
    whitespace only, the same way _read_notebook_description reports it.
    """

    if format not in ("json", "csv"):

        raise HTTPException(
            status_code=400,
            detail="format must be 'json' or 'csv'"
        )

    if sort not in _NOTEBOOK_SORT_KEYS:

        raise HTTPException(
            status_code=400,
            detail=f"sort must be one of {sorted(_NOTEBOOK_SORT_KEYS)}"
        )

    if order not in _NOTEBOOK_SORT_ORDERS:

        raise HTTPException(
            status_code=400,
            detail=f"order must be one of {sorted(_NOTEBOOK_SORT_ORDERS)}"
        )

    if tags_match not in ("any", "all"):

        raise HTTPException(
            status_code=400,
            detail="tags_match must be 'any' or 'all'"
        )

    tags_filter = (
        {t.strip() for t in tags.split(",") if t.strip()} if tags else None
    )

    if offset < 0:

        raise HTTPException(
            status_code=400,
            detail="offset must be a non-negative integer"
        )

    if limit is not None and limit <= 0:

        raise HTTPException(
            status_code=400,
            detail="limit must be a positive integer"
        )

    search_pattern = None
    description_search_pattern = None
    source_url_search_pattern = None

    if regex:

        for field_name, field_value in (
            ("search", search), ("description_search", description_search),
            ("source_url_search", source_url_search),
        ):

            if not field_value:
                continue

            pattern = _compile_search_regex(field_value, field_name)

            if field_name == "search":
                search_pattern = pattern
            elif field_name == "description_search":
                description_search_pattern = pattern
            else:
                source_url_search_pattern = pattern

    modified_after_dt = _parse_iso_datetime_query_param(modified_after, "modified_after")
    modified_before_dt = _parse_iso_datetime_query_param(modified_before, "modified_before")

    if (
        modified_after_dt is not None and modified_before_dt is not None
        and modified_after_dt > modified_before_dt
    ):
        raise HTTPException(
            status_code=400,
            detail="modified_after must not be later than modified_before"
        )

    upload_root = Path(UPLOAD_DIR)

    compiled_path, compiled_sha256, compiled_at, compiled_version_id = (
        _currently_compiled_notebook_metadata()
    )

    # (name, size_bytes, mtime, entry dict) tuples -- name/size_bytes/mtime
    # kept alongside the dict itself so sorting by "size"/"modified" can use
    # the raw numeric stat values rather than re-deriving them from the
    # dict's own already-formatted "size_bytes"/"modified_at" fields (the
    # latter is an ISO 8601 string, not safely sortable as one: isoformat()
    # only appends a microseconds component when it's non-zero, so two
    # timestamps that differ only in whether they happen to land on a whole
    # second don't compare consistently as plain strings).
    entries = []

    for entry in sorted(upload_root.iterdir()):

        if not (entry.is_file() and entry.suffix == ".ipynb"):
            continue

        if search_pattern is not None:
            if not search_pattern.search(entry.name):
                continue
        elif search and search.lower() not in entry.name.lower():
            continue

        notebook_tags = _read_notebook_tags(entry.name)

        if untagged and notebook_tags:
            continue

        if tag and tag not in notebook_tags:
            continue

        if tags_filter is not None:

            notebook_tags_set = set(notebook_tags)

            if tags_match == "all":
                if not tags_filter.issubset(notebook_tags_set):
                    continue
            elif not tags_filter & notebook_tags_set:
                continue

        if description_search_pattern is not None:
            if not description_search_pattern.search(
                _read_notebook_description(entry.name)
            ):
                continue
        elif description_search and (
            description_search.lower()
            not in _read_notebook_description(entry.name).lower()
        ):
            continue

        if undescribed and _read_notebook_description(entry.name).strip():
            continue

        if no_source_url and _read_notebook_source_url(entry.name):
            continue

        if source_url_search:

            notebook_source_url = _read_notebook_source_url(entry.name) or ""

            if source_url_search_pattern is not None:
                if not source_url_search_pattern.search(notebook_source_url):
                    continue
            elif source_url_search.lower() not in notebook_source_url.lower():
                continue

        entry_stat = entry.stat()

        if modified_after_dt is not None or modified_before_dt is not None:

            entry_modified_at = datetime.fromtimestamp(
                entry_stat.st_mtime, tz=timezone.utc
            )

            if modified_after_dt is not None and entry_modified_at < modified_after_dt:
                continue

            if modified_before_dt is not None and entry_modified_at > modified_before_dt:
                continue

        if sha256 and hash_notebook_file(entry) != sha256:
            continue

        notebook_entry = _notebook_metadata_entry(
            entry, compiled_path, compiled_sha256, compiled_at, compiled_version_id
        )

        entries.append((entry.name, entry_stat.st_size, entry_stat.st_mtime, notebook_entry))

    sort_key_index = {"name": 0, "size": 1, "modified": 2}[sort]

    entries.sort(
        key=lambda entry_tuple: entry_tuple[sort_key_index],
        reverse=(order == "desc"),
    )

    total_count = len(entries)

    paginated_entries = (
        entries[offset:offset + limit] if limit is not None else entries[offset:]
    )

    notebooks = [entry_tuple[3] for entry_tuple in paginated_entries]

    # Hashed only for the already-paginated page actually being returned,
    # not every matching notebook -- see this endpoint's own "checksums"
    # docstring paragraph above for why.
    if checksums:

        for notebook_entry in notebooks:
            notebook_entry["sha256"] = hash_notebook_file(
                upload_root / notebook_entry["filename"]
            )

    if format == "csv":

        buffer = io.StringIO()
        writer = csv.writer(buffer)

        header = [
            "filename", "size_bytes", "modified_at", "currently_compiled",
            "tags", "description", "notebook_changed_since_compile",
            "compiled_at", "compiled_version_id",
        ]
        if checksums:
            header.append("sha256")

        writer.writerow(header)

        for notebook_entry in notebooks:

            row = [
                notebook_entry["filename"],
                notebook_entry["size_bytes"],
                notebook_entry["modified_at"],
                notebook_entry["currently_compiled"],
                ";".join(notebook_entry["tags"]),
                notebook_entry["description"],
                notebook_entry.get("notebook_changed_since_compile", ""),
                notebook_entry.get("compiled_at", ""),
                notebook_entry.get("compiled_version_id", ""),
            ]
            if checksums:
                row.append(notebook_entry["sha256"])

            writer.writerow(row)

        return StreamingResponse(
            iter([buffer.getvalue()]),
            media_type="text/csv",
            headers={
                "Content-Disposition": 'attachment; filename="notebooks.csv"',
            },
        )

    return {
        "status": "success",
        "notebooks": notebooks,
        "trash_count": _trash_count(),
        "total_count": total_count,
        "limit": limit,
        "offset": offset,
    }


@router.get("/notebooks/export")
def export_notebooks(
    filenames: str = None, tag: str = None, sha256: str = None,
    modified_after: str = None, modified_before: str = None,
    tags: str = None, tags_match: str = "any",
    include_versions: bool = False
):
    """Download a caller-chosen set of already-uploaded notebooks -- or,
    with "filenames" omitted, every uploaded notebook -- bundled into one
    .zip.

    GET /api/notebooks/{filename} already downloads a single notebook's
    raw content, but retrieving several (e.g. to back up a set of
    notebooks before a POST /api/notebooks/delete-batch, or everything
    before DELETE /api/notebooks) meant one request per file with no way
    to get them back as a single, coherent bundle -- unlike GET
    /api/download, which already zips up the *compiled* output in
    GENERATED_DIR in one call, UPLOAD_DIR's own originals had no
    equivalent.

    "filenames" is a comma-separated list, the same format --only/--exclude
    already use on the CLI side (see _parse_comma_separated_names in
    backend/cli.py) -- deliberately not a JSON body, so this stays a plain
    GET a browser tab or curl -O can hit directly, the same reason GET
    /api/download and GET /api/notebooks/{filename} are both GETs rather
    than POSTs despite returning a caller-shaped result.

    "tag" (mutually exclusive with "filenames" -- combining both is a 400,
    since each already picks the export set a completely different way)
    exports every notebook currently carrying that exact tag instead, the
    same exact-match GET /api/notebooks?tag= already filters by -- a
    caller wanting to back up (or hand off) "every notebook tagged
    production" previously had to fetch GET /api/notebooks?tag=production
    first just to build the "filenames" list this endpoint already
    required. Unlike an unknown "filenames" entry, a "tag" that matches no
    notebook at all is simply an empty selection -- the same "no notebooks
    to export" 404 an empty catalog already gets, not a per-tag 404, since
    a tag (unlike a specific filename) was never guaranteed to exist in
    the first place.

    "sha256" (also mutually exclusive with "filenames", for the identical
    reason "tag" already is) exports only the notebook(s) whose exact
    *current* content hashes to it -- the same exact-content filter GET
    /api/notebooks?sha256= and GET /api/notebooks/duplicates already
    offer, and every other catalog-wide endpoint here (search-functions,
    search-content, find-duplicates, validate-all) already composes
    alongside "tag" the same way this does. A duplicate-content group
    found via GET /api/notebooks/duplicates commonly carries different
    tags across its own copies, or none at all -- so before this,
    exporting "just this one known duplicate group's own copies" (e.g. to
    back them up before POST /api/notebooks/duplicates/resolve discards
    all but one) meant first fetching that group's own "filenames" from
    GET /api/notebooks/duplicates and passing them here as "filenames"
    by hand; "tag" alone could never scope this endpoint to exact content
    the way its own sibling catalog-wide endpoints already let a caller
    do directly. Composes with "tag" as an AND -- given both, only
    notebooks matching both are exported -- the same narrowing every
    other catalog-wide endpoint here already applies to the same two
    filters together. Like "tag", a "sha256" matching no notebook at all
    is simply an empty selection, not its own 404.

    Unlike POST /api/tags/{tag}/apply and POST /api/notebooks/delete-batch,
    a "filenames"-selected export is all-or-nothing rather than "one bad
    entry doesn't abort the batch": a caller asking for a specific set of
    filenames is trying to get exactly those notebooks back, and a zip
    silently missing one of them (because it was already deleted, or
    typo'd) is a worse failure mode here than in a delete/tag batch --
    there's no per-entry "result" list a caller could inspect after the
    fact, since the response body *is* the zip. A 404 up front, naming
    every filename that doesn't exist, lets a caller fix its request
    before getting nothing back.

    "include_versions" (optional, default false) additionally bundles
    every exported notebook's own snapshotted version history alongside
    its current content -- each notebook's own snapshot files under
    "versions/<filename>/<version_id>", the same per-notebook "versions/"
    layout GET /api/notebooks/{filename}/versions/export already uses for
    one notebook at a time, just namespaced one level deeper by owning
    filename here so several notebooks' own histories can share one
    archive without their own version_ids colliding. Before this, a
    caller backing up (or handing off) more than one notebook at once
    could only ever get their *current* content this way -- getting each
    one's own version history too meant a separate GET
    /api/notebooks/{filename}/versions/export call per notebook, the
    exact N-request gap that endpoint's own docstring already describes
    solving for a single notebook's current content plus history, just
    reopened here for several notebooks' own histories at once. A
    notebook with no version history of its own simply contributes no
    "versions/<filename>/" entries, the same "an empty/absent version
    history is a valid state, not an error" reasoning that endpoint's own
    docstring already follows.

    Every exported notebook's own tags and description (see PUT
    /api/notebooks/{filename}/tags and PUT
    /api/notebooks/{filename}/description) are also bundled in, under
    "tags/<filename>.json"/"description/<filename>.txt" (see
    _notebook_metadata_archive_entry_names above) -- unconditionally,
    regardless of "include_versions", since unlike version history
    (which can genuinely be large across many notebooks) they're cheap,
    small, best-effort metadata. Before this, this endpoint's own
    "restorable backup" was silently incomplete: POST
    /api/notebooks/import had nothing to restore either from, since this
    endpoint never wrote them into the archive at all -- an operator
    backing up a catalog before DELETE /api/notebooks and restoring it
    elsewhere got every notebook's own content (and, with
    "include_versions", history) back exactly as it was, but every one
    of them read back completely untagged and undescribed regardless of
    what they'd actually been before. A notebook with neither set
    contributes no entry for either, the same "empty/absent is a valid
    state, not an error" reasoning "versions/<filename>/" above already
    follows.

    "modified_after"/"modified_before" (each an optional ISO 8601
    datetime, see _parse_iso_datetime_query_param -- added alongside this
    same docstring's original feature, not a separate change) scope the
    export the identical way GET /api/notebooks/duplicates' own
    "modified_after"/"modified_before" already do, and compose with
    "tag"/"sha256" as an AND exactly like those two already compose with
    each other. Every other catalog-wide endpoint here (search-functions,
    search-content, find-duplicates, validate-all) already gained this
    exact date-range pair alongside "tag"/"sha256" -- this endpoint's own
    docstring already gives the matching real-world reason those did (an
    operator backing up "every notebook touched during a specific
    incident window" before further changes), but had no way to scope an
    export that way before this: only by filename list (requires already
    knowing them) or by tag/exact-content-hash, neither of which answers
    "what changed recently" at all. Like "tag"/"sha256", a date range
    matching no notebook at all is simply an empty selection, not its own
    404; "modified_after" later than "modified_before" is rejected with
    400, the same way it already is on every sibling endpoint above.
    Mutually exclusive with "filenames", for the identical reason
    "tag"/"sha256" already are.

    "tags" (optional, a comma-separated list) plus "tags_match" ("any",
    the default -- an OR, or "all" -- an AND) scope the export the way
    "tag" does but across several tags at once, the identical pair GET
    /api/notebooks, GET /api/notebooks/duplicates, GET
    /api/notebooks/storage, DELETE /api/notebooks and POST
    /api/notebooks/duplicates/resolve already accept. Before this,
    backing up "every notebook tagged both 'production' and 'v2'" (an
    AND), or the 'scratch'-or-'tmp' equivalent (an OR), could not be
    expressed here at all -- only one exact "tag" -- so an operator had
    to GET /api/notebooks?tags=... first and feed the resulting
    filenames into this endpoint's own "filenames" param by hand,
    losing the "tag"/"sha256"/"modified_*"-composing shortcut this
    endpoint otherwise already gives every other scope. Applied before
    a notebook is even considered for export, composing with
    "tag"/"sha256"/"modified_*" as an AND; an unrecognized "tags_match"
    is rejected with 400 before anything is read from disk. Also
    mutually exclusive with "filenames", for the identical reason
    "tag"/"sha256"/"modified_*" already are. A request omitting both
    behaves exactly as before.

    The "X-Bundle-SHA256" response header is the same _bundle_sha256 GET
    /api/download's own identical header already summarizes a compiled
    bundle's own file set with (see that endpoint's own docstring),
    computed here over just the exported notebooks' own {"filename",
    "sha256"} pairs -- not the "tags/"/"description/"/"versions/"
    sidecar entries also bundled in alongside them, since those describe
    the notebooks rather than being one -- so a caller who downloaded
    this archive (via `export-notebooks`, or a script driving this
    endpoint directly) can confirm the exported notebooks' own content
    matches what this dashboard's catalog currently holds in one
    comparison. Computed unconditionally, the same "already reading
    every byte to zip it, hashing it too is comparatively small"
    reasoning GET /api/download's own identical header already applies.
    """

    if filenames and tag:

        raise HTTPException(
            status_code=400,
            detail="filenames and tag can't both be given -- choose one."
        )

    if filenames and sha256:

        raise HTTPException(
            status_code=400,
            detail="filenames and sha256 can't both be given -- choose one."
        )

    if filenames and (modified_after or modified_before):

        raise HTTPException(
            status_code=400,
            detail=(
                "filenames and modified_after/modified_before can't both "
                "be given -- choose one."
            )
        )

    if filenames and tags:

        raise HTTPException(
            status_code=400,
            detail="filenames and tags can't both be given -- choose one."
        )

    if tags_match not in ("any", "all"):

        raise HTTPException(
            status_code=400,
            detail="tags_match must be 'any' or 'all'"
        )

    tags_filter = (
        {t.strip() for t in tags.split(",") if t.strip()} if tags else None
    )

    modified_after_dt = _parse_iso_datetime_query_param(modified_after, "modified_after")
    modified_before_dt = _parse_iso_datetime_query_param(modified_before, "modified_before")

    if (
        modified_after_dt is not None and modified_before_dt is not None
        and modified_after_dt > modified_before_dt
    ):
        raise HTTPException(
            status_code=400,
            detail="modified_after must not be later than modified_before"
        )

    upload_root = Path(UPLOAD_DIR)

    if filenames:

        requested = [name.strip() for name in filenames.split(",") if name.strip()]

        if not requested:

            raise HTTPException(
                status_code=400,
                detail="filenames must not be empty"
            )

        missing = []
        notebooks_to_export = []

        for name in requested:

            file_path = resolve_upload_path(name)

            if not file_path.is_file():
                missing.append(name)
            else:
                notebooks_to_export.append((name, file_path))

        if missing:

            raise HTTPException(
                status_code=404,
                detail=f"Notebook file(s) not found: {', '.join(missing)}"
            )

    elif (
        tag or sha256 or tags_filter is not None
        or modified_after_dt is not None or modified_before_dt is not None
    ):

        def _matches_tags_filter(filename):

            if tags_filter is None:
                return True

            notebook_tags_set = set(_read_notebook_tags(filename))

            if tags_match == "all":
                return tags_filter.issubset(notebook_tags_set)

            return bool(tags_filter & notebook_tags_set)

        notebooks_to_export = [
            (entry.name, entry)
            for entry in sorted(upload_root.iterdir())
            if entry.is_file() and entry.suffix == ".ipynb"
            and (not tag or tag in _read_notebook_tags(entry.name))
            and _matches_tags_filter(entry.name)
            and (not sha256 or hash_notebook_file(entry) == sha256)
            and (
                modified_after_dt is None
                or datetime.fromtimestamp(entry.stat().st_mtime, tz=timezone.utc)
                >= modified_after_dt
            )
            and (
                modified_before_dt is None
                or datetime.fromtimestamp(entry.stat().st_mtime, tz=timezone.utc)
                <= modified_before_dt
            )
        ]

    else:

        notebooks_to_export = [
            (entry.name, entry)
            for entry in sorted(upload_root.iterdir())
            if entry.is_file() and entry.suffix == ".ipynb"
        ]

    if not notebooks_to_export:

        raise HTTPException(
            status_code=404,
            detail="No notebooks to export"
        )

    buffer = io.BytesIO()

    exported_file_details = []

    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:

        for name, file_path in notebooks_to_export:

            archive.write(file_path, name)

            exported_file_details.append({
                "filename": name,
                "sha256": hash_notebook_file(file_path),
            })

            _write_notebook_metadata_to_archive(
                archive, file_path.name,
                *_notebook_metadata_archive_entry_names(name),
            )

            if not include_versions:
                continue

            versions_dir = _notebook_versions_dir(file_path.name)

            if not versions_dir.is_dir():
                continue

            for version_entry in sorted(versions_dir.iterdir()):

                if version_entry.is_file():
                    archive.write(
                        version_entry, f"versions/{name}/{version_entry.name}"
                    )

    buffer.seek(0)

    return StreamingResponse(
        buffer,
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="notebooks_export.zip"',
            "X-Bundle-SHA256": _bundle_sha256(exported_file_details),
        },
    )


@router.get("/notebooks/duplicates")
def find_duplicate_notebooks(
    tag: str = None, tags: str = None, tags_match: str = "any", sha256: str = None,
    modified_after: str = None, modified_before: str = None,
    limit: int = None, offset: int = 0,
    format: str = "json", sort: str = "sha256", order: str = "asc",
):
    """Group every uploaded notebook by its raw content, reporting only
    the groups with more than one filename -- byte-identical uploads
    sitting in UPLOAD_DIR under different names.

    Nothing in this file previously had any notion of "these two uploads
    are actually the same notebook" -- `copy` (POST
    /api/notebooks/{filename}/copy) deliberately *creates* one of these
    (see its own docstring), and a notebook re-uploaded under a new name
    instead of overwritten (POST /api/upload's own "overwrite" flag) is
    another common way one shows up organically. Before this, spotting
    them meant downloading every uploaded notebook and diffing their
    bytes by hand, or trusting filenames alone, which two independently
    uploaded, unrelated notebooks can share nothing in common with beyond
    a coincidental name.

    Reuses hash_notebook_file (backend/compiler.py) -- the exact same
    SHA-256-of-raw-bytes check GET /api/notebooks' own
    "notebook_changed_since_compile" field already uses to detect whether
    a notebook's content actually changed, not just its mtime -- so two
    notebooks are only ever grouped here because their bytes are actually
    identical, never because they merely look similar.

    Each group's "filenames" is sorted for a deterministic response, and
    groups themselves are sorted by their own "sha256" for the same
    reason -- this endpoint has no natural ordering of its own (unlike GET
    /api/notebooks' filename/size/modified sort) since a duplicate group
    isn't tied to any one notebook's own timestamp or name.

    "tag" (optional) scopes the scan to only notebooks currently carrying
    that exact tag, the same exact-match GET /api/notebooks?tag= already
    filters by, and the identical gap "tag" already closes for GET
    /api/functions and GET /api/notebooks/search-content -- before this,
    answering "which of my *production* notebooks are byte-identical
    duplicates of each other" meant fetching every duplicate group across
    the entire catalog and filtering the response down to "filenames"
    that also happen to carry that tag client-side, which -- unlike a
    simple substring/exact-match filter -- can't be done correctly after
    the fact: a group with one tagged and one untagged member would need
    to be reported as if the untagged one were never there, not just
    hidden or kept whole. Applied before a notebook is even hashed, so an
    out-of-tag notebook never contributes to a group (or gets hashed at
    all) in the first place -- a group where the scan finds only one
    matching notebook simply isn't reported, the same "fewer than two
    members isn't a duplicate group" rule this endpoint already applies
    with no "tag" given.

    "tags" (optional, a comma-separated list) plus "tags_match"
    ("any" (default) or "all") scopes the scan by *several* tags at
    once, the identical "tags"/"tags_match" GET /api/notebooks just
    gained for its own catalog listing -- something "tag" alone can't
    express. Before this, "which of my 'production'-and-'v2'-tagged
    notebooks are byte-identical duplicates of each other" (an AND), or
    the 'staging'-or-'production' equivalent (an OR), meant fetching
    every duplicate group across the whole catalog first and filtering
    "filenames" back down by hand -- the identical "can't be done
    correctly after grouping" problem "tag" alone already avoids by
    excluding an out-of-scope notebook before it's ever hashed, just for
    several tags instead of one. Composes with "tag" as an AND when both
    are given, exactly like GET /api/notebooks' own identical pair.

    "sha256" (optional) narrows the report to at most the one group
    matching that exact digest -- the same one GET /api/notebooks?sha256=
    already matches notebooks by, and GET /api/deploy/history's and GET
    /api/compile/history's own "source_notebook_sha256" already filter
    either history log by. A caller who already has a hash in hand (read
    back from one of those, or from a duplicate group returned by an
    earlier, unfiltered call here) and wants to know "is this exact
    content still duplicated, and under which filenames today" previously
    had to fetch every group across the whole catalog and search the
    response for the matching "sha256" itself. Composes with "tag"
    identically to how they'd otherwise both narrow the scan
    independently; a "sha256" matching no notebook, or exactly one (not a
    duplicate), simply yields an empty "duplicate_groups" -- not an
    error, the same "no match is a valid, unexceptional outcome" rule
    every other filter in this file already follows.

    "modified_after"/"modified_before" (each an optional ISO 8601
    datetime, see _parse_iso_datetime_query_param) scope the scan the
    identical way GET /api/functions' and GET
    /api/notebooks/search-content's own "modified_after"/
    "modified_before" already do -- to only notebooks whose own file
    mtime falls on or after/on or before that instant, inclusive on both
    ends, applied before a notebook is even hashed so an out-of-window
    notebook never contributes to a group (or gets hashed at all), the
    same "excluded before hashing" treatment "tag" above already gets and
    for the identical reason: a group with one in-window and one
    out-of-window member needs to be reported as if the out-of-window one
    were never there, not just hidden or kept whole -- filtering
    "duplicate_groups" back down client-side after the fact can't do
    that correctly. Composes with "tag"/"sha256" as an AND, the same
    narrowing every other filter here already applies. A naive value (no
    UTC offset) is assumed to already be UTC; "modified_after" later than
    "modified_before" is rejected with 400, the same way it already is
    for GET /api/notebooks' own identical pair.

    "limit" and "offset" close the same gap they already close for GET
    /api/notebooks, GET /api/functions, and GET
    /api/notebooks/search-content: without them, this endpoint always
    returned every matching duplicate group in one response, no matter
    how many a large, heavily-duplicated catalog has accumulated, with
    no way to page through them or bound response size. Applied after
    every group has already been found and sorted by its own "sha256"
    (this endpoint's own deterministic order, per this docstring's
    "sorted by their own sha256" note above), so paging stays stable
    across calls for a given tag/sha256 combination. "group_count" and
    "duplicate_notebook_count" both keep reporting the *total* matching
    count -- before "limit"/"offset" are applied, the same "total_count"
    semantics GET /api/notebooks' own identical pair of fields already
    has -- so a caller can compute how many pages remain without a
    separate, unpaginated request just to learn the total. A negative
    "offset", or a "limit" that isn't a non-negative integer, is
    rejected with 400, the same way GET /api/notebooks already rejects
    either.

    "format" ("json" default, or "csv") returns the identical
    already-filtered/sorted/paginated "duplicate_groups" as a downloadable
    CSV instead, the same "json"/"csv" choice GET /api/notebooks, GET
    /api/functions, GET /api/notebooks/search-content, and GET
    /api/notebooks/storage already offer for their own listings -- before
    this, auditing duplicates in a spreadsheet (or attaching a report to a
    cleanup ticket) meant reshaping the JSON response by hand. One row per
    "filename" within a group (not one row per group), the same
    one-row-per-leaf-entry flattening GET /api/functions' own "functions"
    CSV already applies to its own per-notebook list of matches -- a
    caller wanting one row per group can still reconstruct that by
    grouping the CSV's own "sha256" column back together.

    "sort" ("sha256", the default and previous fixed order, "size" --
    each group's own per-copy bytes, "copies" -- how many filenames the
    group has, or "reclaimable" -- the bytes deleting every copy but one
    would free) plus "order" ("asc" default, or "desc") reorder
    "duplicate_groups" before "limit"/"offset" page it, so
    "sort=reclaimable&order=desc&limit=10" is "the 10 duplicate groups
    wasting the most disk space", which a hash-ordered list (an
    arbitrary order for a human) had no way to answer short of
    fetching every group and ranking it client-side. Ties always fall
    back to "sha256" order, in either direction, so paging stays stable.
    Each group now also carries "reclaimable_bytes" (its "size_bytes"
    times its extra copies), and the response a catalog-wide
    "total_reclaimable_bytes" over every matching group -- never just
    the current page -- i.e. what POST .../duplicates/resolve on the
    same scope would free. The CSV keeps its existing columns. An
    unrecognized "sort"/"order" is rejected with 400 before a notebook
    is read.
    """

    if format not in ("json", "csv"):

        raise HTTPException(
            status_code=400,
            detail="format must be 'json' or 'csv'"
        )

    if tags_match not in ("any", "all"):

        raise HTTPException(
            status_code=400,
            detail="tags_match must be 'any' or 'all'"
        )

    if sort not in _DUPLICATE_GROUP_SORT_KEYS:

        raise HTTPException(
            status_code=400,
            detail=f"sort must be one of {sorted(_DUPLICATE_GROUP_SORT_KEYS)}"
        )

    if order not in _NOTEBOOK_SORT_ORDERS:

        raise HTTPException(
            status_code=400,
            detail=f"order must be one of {sorted(_NOTEBOOK_SORT_ORDERS)}"
        )

    tags_filter = (
        {t.strip() for t in tags.split(",") if t.strip()} if tags else None
    )

    modified_after_dt = _parse_iso_datetime_query_param(modified_after, "modified_after")
    modified_before_dt = _parse_iso_datetime_query_param(modified_before, "modified_before")

    if (
        modified_after_dt is not None and modified_before_dt is not None
        and modified_after_dt > modified_before_dt
    ):
        raise HTTPException(
            status_code=400,
            detail="modified_after must not be later than modified_before"
        )

    upload_root = Path(UPLOAD_DIR)

    entries_by_hash = {}

    for entry in sorted(upload_root.iterdir()):

        if not (entry.is_file() and entry.suffix == ".ipynb"):
            continue

        if tag and tag not in _read_notebook_tags(entry.name):
            continue

        if tags_filter is not None:

            notebook_tags_set = set(_read_notebook_tags(entry.name))

            if tags_match == "all":
                if not tags_filter.issubset(notebook_tags_set):
                    continue
            elif not tags_filter & notebook_tags_set:
                continue

        if modified_after_dt is not None or modified_before_dt is not None:

            entry_modified_at = datetime.fromtimestamp(
                entry.stat().st_mtime, tz=timezone.utc
            )

            if modified_after_dt is not None and entry_modified_at < modified_after_dt:
                continue

            if modified_before_dt is not None and entry_modified_at > modified_before_dt:
                continue

        digest = hash_notebook_file(entry)

        if sha256 and digest != sha256:
            continue

        entries_by_hash.setdefault(digest, []).append(entry)

    duplicate_groups = []

    for digest, entries in sorted(entries_by_hash.items()):

        if len(entries) < 2:
            continue

        duplicate_groups.append({
            "sha256": digest,
            "filenames": sorted(entry.name for entry in entries),
            "size_bytes": entries[0].stat().st_size,
            "reclaimable_bytes": entries[0].stat().st_size * (len(entries) - 1),
        })

    # Summed over every matching group, before "sort"/"limit"/"offset" --
    # the same "totals describe the whole matching set, never just one
    # page of it" reasoning "group_count" already follows.
    total_reclaimable_bytes = sum(
        group["reclaimable_bytes"] for group in duplicate_groups
    )

    if sort != "sha256":
        # Stable sort over the already-sha256-ordered list, so ties keep
        # that order in either direction.
        sort_key = {
            "size": lambda group: group["size_bytes"],
            "copies": lambda group: len(group["filenames"]),
            "reclaimable": lambda group: group["reclaimable_bytes"],
        }[sort]
        duplicate_groups.sort(key=sort_key, reverse=(order == "desc"))
    elif order == "desc":
        duplicate_groups.reverse()

    group_count = len(duplicate_groups)
    duplicate_notebook_count = sum(
        len(group["filenames"]) for group in duplicate_groups
    )

    if offset < 0:

        raise HTTPException(
            status_code=400,
            detail="offset must be a non-negative integer"
        )

    duplicate_groups = duplicate_groups[offset:]

    if limit is not None:

        if limit <= 0:

            raise HTTPException(
                status_code=400,
                detail="limit must be a positive integer"
            )

        duplicate_groups = duplicate_groups[:limit]

    if format == "csv":

        buffer = io.StringIO()
        writer = csv.writer(buffer)

        writer.writerow(["sha256", "filename", "size_bytes"])

        for group in duplicate_groups:

            for filename in group["filenames"]:

                writer.writerow([
                    group["sha256"], filename, group["size_bytes"],
                ])

        return StreamingResponse(
            iter([buffer.getvalue()]),
            media_type="text/csv",
            headers={
                "Content-Disposition": 'attachment; filename="duplicates.csv"',
            },
        )

    return {
        "status": "success",
        "duplicate_groups": duplicate_groups,
        "group_count": group_count,
        "total_reclaimable_bytes": total_reclaimable_bytes,
        "duplicate_notebook_count": duplicate_notebook_count,
        "limit": limit,
        "offset": offset,
    }


_DUPLICATE_KEEP_STRATEGIES = frozenset({"first", "last", "newest", "oldest"})


def _pick_duplicate_keep_filename(filenames, strategy):
    """Which of a duplicate group's own `filenames` (already sorted
    alphabetically) POST /api/notebooks/duplicates/resolve keeps under
    `strategy`. Ties on modification time keep the alphabetically-first
    tied filename, so the pick is deterministic.
    """

    if strategy == "first":
        return filenames[0]

    if strategy == "last":
        return filenames[-1]

    mtimes = {
        filename: (Path(UPLOAD_DIR) / filename).stat().st_mtime_ns
        for filename in filenames
    }

    pick = max if strategy == "newest" else min
    target = pick(mtimes.values())

    return next(filename for filename in filenames if mtimes[filename] == target)


@router.post("/notebooks/duplicates/resolve")
def resolve_duplicate_notebooks(data: dict = None):
    """Delete every byte-identical duplicate of each already-uploaded
    notebook in one call, keeping exactly one filename per duplicate
    group -- acting on exactly what GET /api/notebooks/duplicates already
    reports, without a caller having to turn that report back into a
    per-filename POST /api/notebooks/delete-batch request by hand.

    GET /api/notebooks/duplicates already answers "which uploads are
    actually the same notebook under different names", but there was no
    way to act on that beyond copying its own "filenames" out of each
    group and building a delete-batch request naming every filename
    except whichever one a caller wanted kept -- tedious and error-prone
    for a catalog with several duplicate groups at once, and impossible
    to script without first parsing that response.

    By default, keeps each group's alphabetically-first filename (the
    same deterministic order GET /api/notebooks/duplicates' own
    "filenames" already sorts by) and deletes the rest. "keep" (optional)
    overrides that per group: a {"<sha256>": "<filename to keep>"} object
    keyed by each group's own "sha256" from GET /api/notebooks/duplicates
    -- a sha256 naming a filename that isn't actually a member of that
    duplicate group is reported as its own {"sha256", "status": "error"}
    result rather than silently falling back to the default, the same
    "one bad entry doesn't abort the batch" contract POST
    /api/notebooks/delete-batch already established, just keyed by
    "sha256" (a duplicate group's own identity) instead of "filename".

    A "keep" key that doesn't match *any* currently-duplicated sha256 at
    all -- a typo'd hash, or one for a group that no longer has more than
    one member (already resolved by an earlier call, or one of its own
    members was deleted/overwritten since the caller's own last GET
    /api/notebooks/duplicates) -- gets the identical {"sha256", "status":
    "error"} treatment, rather than being silently dropped with no trace
    in the response at all. Confirmed exploitable before this: a caller
    scripting "GET .../duplicates, build a keep map from its own sha256s,
    POST .../resolve" against a catalog that changed in between (or a
    caller who simply mistyped a hash) got back a normal 200 with that
    key's own override simply absent -- no error, no count reflecting it,
    nothing distinguishing "this override took effect" from "this
    override was silently ignored."

    Every deletion reuses the exact same cleanup DELETE
    /api/notebooks/{filename} and POST /api/notebooks/delete-batch
    already apply per file -- removing that filename's own tags sidecar,
    description sidecar, and version history directory, and reporting
    "was_currently_compiled" -- so a notebook resolved away this way is
    indistinguishable from one deleted individually. A notebook with no
    duplicates at all is left completely untouched: this endpoint only
    ever acts on groups GET /api/notebooks/duplicates would itself
    report, recomputed fresh (not cached from an earlier call), so a
    notebook uploaded or deleted between that GET and this POST is
    reflected correctly.

    "tag" (optional, in the request body) scopes which groups get
    resolved the identical way GET /api/notebooks/duplicates' own "tag"
    query param scopes which groups get reported -- an out-of-tag
    notebook is never hashed, grouped, or deleted, and never counted
    towards whether a group even has more than one member. Without this,
    an operator wanting to clean up duplicates among only their
    "production" notebooks (e.g. before a tag-scoped GET
    /api/notebooks/export?tag=production backup) had no way to avoid this
    endpoint also acting on a byte-identical scratch/experiment notebook
    that happens to carry no tag, or a different one, at all -- exactly
    the same "one bad entry doesn't abort the batch, but an out-of-scope
    entry shouldn't be touched at all" reasoning "tag" already gives GET
    /api/notebooks/duplicates. Passing a non-string "tag" is a 400, the
    same way a malformed "keep" already is below.

    "dry_run" (optional, default false, in the request body) reports the
    exact same "results" a real run would -- each group's own
    "kept_filename", the "deleted_filenames" (with "was_currently_compiled")
    that would be removed, and any "keep" error -- without deleting
    anything at all. Before this, the only way to see what a resolve
    would actually do was GET /api/notebooks/duplicates plus working out
    "keep"'s effect on each group by hand: this endpoint is otherwise
    irreversible (every deletion also discards that filename's own tags,
    description, and version history, the identical permanent cleanup
    DELETE /api/notebooks/{filename} applies), so an operator wanting to
    check a "keep" override actually lands on the filename they intended
    -- before it, and every other duplicate, is gone for good -- had no
    safe way to preview that first. A dry run still recomputes duplicate
    groups fresh (not cached from an earlier call), so its report reflects
    the catalog's exact current state; the top-level response's own
    "dry_run" field echoes back whether this call actually deleted
    anything, so a caller can't mistake one response for the other.

    "sha256" (optional, in the request body) narrows resolution to at
    most the one group matching that exact digest, the same one GET
    /api/notebooks/duplicates' own "sha256" query param already narrows
    its report to -- composing with "tag" and "keep" identically. Without
    it, an operator who only wants to clean up one specific, already-
    identified duplicate group (e.g. one just reported by GET
    /api/notebooks/duplicates?sha256=..., without wanting to also resolve
    every *other* duplicate group elsewhere in the catalog in the same
    call) had no way to scope this endpoint down that far -- only to an
    entire tag's worth of groups at once, or the whole catalog. A
    "sha256" matching no duplicate group (or exactly one notebook, not a
    duplicate) simply resolves nothing, the same "no match is a valid
    outcome" reasoning "tag" already follows here.

    "tags" (a comma-separated string, or a list of strings) plus
    "tags_match" ("any" default, or "all"), and "modified_after"/
    "modified_before" (ISO 8601 datetimes), scope resolution with the
    identical semantics GET /api/notebooks/duplicates' own query params
    of the same names already use to scope its report. Before this,
    only "tag" and "sha256" had a body-field counterpart, so an operator
    who previewed "which production-AND-v2 notebooks are duplicates" or
    "which duplicates were touched last week" via GET
    /api/notebooks/duplicates could not resolve that same scope -- only
    a single "tag", or the whole catalog -- and a "tag"-scoped resolve
    never matched what a "tags"/date-scoped report had just shown. Each
    is applied before a notebook is hashed, composing with "tag"/
    "sha256" as an AND; an unrecognized "tags_match", a non-string
    datetime, an unparseable datetime, or a "modified_after" later than
    "modified_before" is rejected with 400 before anything is scanned or
    deleted.

    "keep" is also bounded by the identical MAX_BATCH_UPLOAD_FILES cap
    _validate_batch_entry_count already enforces for every other list/
    object-taking batch endpoint in this file -- see that function's own
    docstring for the full enumeration and the "ties up a worker thread
    with nothing to cap the total" reasoning behind it. Confirmed
    exploitable before this: this was the one batch-shaped endpoint that
    enumeration never actually named, so a request naming an arbitrarily
    large "keep" object -- most of it, or even all of it, naming a sha256
    that isn't a current duplicate group at all and so contributes
    nothing but its own {"sha256", "status": "error"} entry to
    "results" -- had no cap here at all, unlike literally every other
    batch endpoint this dashboard exposes.

    "keep_strategy" (optional, default "first") picks which copy is kept
    in every group *without* a "keep" override, instead of always the
    alphabetically-first filename -- an arbitrary choice for a caller who
    actually wants "keep the most recently modified copy" (the one still
    being worked on) or "keep the oldest" (the original), which
    previously needed a GET /api/notebooks/duplicates plus a GET
    /api/notebooks per group to compare modification times by hand, then
    a "keep" entry per group. "first" is the previous alphabetical
    behavior, "last" the alphabetically-last filename, "newest" the copy
    with the latest modification time, and "oldest" the earliest; ties
    on modification time fall back to the alphabetically-first of the
    tied filenames, so the choice is always deterministic. An explicit
    "keep" entry for a group still wins over "keep_strategy". An
    unrecognized value is rejected with 400 before a notebook is read
    or deleted.
    """

    data = data or {}

    tag = data.get("tag")

    if tag is not None and not isinstance(tag, str):
        raise HTTPException(
            status_code=400,
            detail="tag must be a string"
        )

    sha256_filter = data.get("sha256")

    if sha256_filter is not None and not isinstance(sha256_filter, str):
        raise HTTPException(
            status_code=400,
            detail="sha256 must be a string"
        )

    tags_value = data.get("tags")

    if tags_value is None:
        tags_filter = None
    elif isinstance(tags_value, str):
        tags_filter = {t.strip() for t in tags_value.split(",") if t.strip()}
    elif isinstance(tags_value, list) and all(isinstance(t, str) for t in tags_value):
        tags_filter = {t.strip() for t in tags_value if t.strip()}
    else:
        raise HTTPException(
            status_code=400,
            detail="tags must be a comma-separated string or a list of strings"
        )

    tags_match = data.get("tags_match", "any")

    if tags_match not in ("any", "all"):
        raise HTTPException(
            status_code=400,
            detail="tags_match must be 'any' or 'all'"
        )

    for date_field in ("modified_after", "modified_before"):

        if data.get(date_field) is not None and not isinstance(data[date_field], str):
            raise HTTPException(
                status_code=400,
                detail=f"{date_field} must be a string"
            )

    modified_after_dt = _parse_iso_datetime_query_param(
        data.get("modified_after"), "modified_after"
    )
    modified_before_dt = _parse_iso_datetime_query_param(
        data.get("modified_before"), "modified_before"
    )

    if (
        modified_after_dt is not None and modified_before_dt is not None
        and modified_after_dt > modified_before_dt
    ):
        raise HTTPException(
            status_code=400,
            detail="modified_after must not be later than modified_before"
        )

    keep_strategy = data.get("keep_strategy", "first")

    if keep_strategy not in _DUPLICATE_KEEP_STRATEGIES:
        raise HTTPException(
            status_code=400,
            detail=f"keep_strategy must be one of {sorted(_DUPLICATE_KEEP_STRATEGIES)}"
        )

    keep_overrides = data.get("keep") or {}

    if not isinstance(keep_overrides, dict) or not all(
        isinstance(sha256, str) and isinstance(keep_filename, str)
        for sha256, keep_filename in keep_overrides.items()
    ):
        raise HTTPException(
            status_code=400,
            detail="keep must be an object mapping sha256 to a filename"
        )

    _validate_batch_entry_count(keep_overrides, noun="keep entries")

    dry_run = bool(data.get("dry_run", False))
    soft = False if data.get("permanent") is True else _soft_delete_default()

    upload_root = Path(UPLOAD_DIR)

    entries_by_hash = {}

    for entry in sorted(upload_root.iterdir()):

        if not (entry.is_file() and entry.suffix == ".ipynb"):
            continue

        if tag and tag not in _read_notebook_tags(entry.name):
            continue

        if tags_filter is not None:

            notebook_tags_set = set(_read_notebook_tags(entry.name))

            if tags_match == "all":
                if not tags_filter.issubset(notebook_tags_set):
                    continue
            elif not tags_filter & notebook_tags_set:
                continue

        if modified_after_dt is not None or modified_before_dt is not None:

            entry_modified_at = datetime.fromtimestamp(
                entry.stat().st_mtime, tz=timezone.utc
            )

            if modified_after_dt is not None and entry_modified_at < modified_after_dt:
                continue

            if modified_before_dt is not None and entry_modified_at > modified_before_dt:
                continue

        digest = hash_notebook_file(entry)

        if sha256_filter and digest != sha256_filter:
            continue

        entries_by_hash.setdefault(digest, []).append(entry.name)

    duplicate_groups = [
        (sha256, sorted(filenames))
        for sha256, filenames in sorted(entries_by_hash.items())
        if len(filenames) > 1
    ]

    compiled_path, _, _, _ = _currently_compiled_notebook_metadata()

    results = []
    succeeded_count = 0
    failed_count = 0

    for sha256, filenames in duplicate_groups:

        keep_filename = (
            keep_overrides[sha256] if sha256 in keep_overrides
            else _pick_duplicate_keep_filename(filenames, keep_strategy)
        )

        if keep_filename not in filenames:

            results.append({
                "sha256": sha256,
                "status": "error",
                "detail": (
                    f"'{keep_filename}' is not a member of duplicate "
                    f"group {sha256}"
                ),
            })
            failed_count += 1
            continue

        deleted_filenames = []

        for filename in filenames:

            if filename == keep_filename:
                continue

            file_path = resolve_upload_path(filename)

            was_currently_compiled = (
                compiled_path is not None and file_path.resolve() == compiled_path
            )

            if not dry_run and soft:
                _soft_delete_notebook(file_path, was_currently_compiled)
            elif not dry_run:
                os.remove(file_path)
                _tags_sidecar_path(file_path.name).unlink(missing_ok=True)
                _description_sidecar_path(file_path.name).unlink(missing_ok=True)
                _source_url_sidecar_path(file_path.name).unlink(missing_ok=True)
                _version_notes_sidecar_path(file_path.name).unlink(missing_ok=True)
                shutil.rmtree(_notebook_versions_dir(file_path.name), ignore_errors=True)
                _remove_notebook_app(file_path.name)
                _remove_companion_files(file_path.name)

            deleted_filenames.append({
                "filename": filename,
                "was_currently_compiled": was_currently_compiled,
            })

        results.append({
            "sha256": sha256,
            "status": "success",
            "kept_filename": keep_filename,
            "deleted_filenames": deleted_filenames,
        })
        succeeded_count += 1

    # "keep" keys that never matched any group actually iterated above --
    # a typo'd hash, or one for a group that no longer has more than one
    # member -- would otherwise vanish from the response with no trace at
    # all, silently distinct from an override that really did take
    # effect. Reported in the same order the caller's own "keep" object
    # itself declares them, after every real group's own result, rather
    # than interleaved by sha256 order -- an unmatched key was never a
    # duplicate group to begin with, so it has no natural position among
    # ones that are.
    resolved_hashes = {sha256 for sha256, _ in duplicate_groups}

    for sha256 in keep_overrides:

        if sha256 in resolved_hashes:
            continue

        results.append({
            "sha256": sha256,
            "status": "error",
            "detail": f"'{sha256}' is not a current duplicate group",
        })
        failed_count += 1

    return {
        "status": "success",
        "dry_run": dry_run,
        "results": results,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
    }


@router.get("/notebooks/search-content")
def search_notebook_content(
    search: str = None, tag: str = None, sha256: str = None,
    tags: str = None, tags_match: str = "any",
    modified_after: str = None, modified_before: str = None, regex: bool = False,
    sort: str = "name", order: str = "asc",
    limit: int = None, offset: int = 0, format: str = "json",
    checksums: bool = False,
):
    """Find every uploaded notebook with a code cell whose raw source
    contains `search` (case-insensitive), across the whole catalog at
    once.

    GET /api/functions already searches every uploaded notebook's own
    function *names* in one call, and GET /api/notebooks?search= matches
    a substring of a notebook's own *filename* -- but neither looks at a
    cell's actual code. Answering "which of my uploaded notebooks still
    call this deprecated function", "where did I use pd.read_csv instead
    of pd.read_parquet", or just "which notebook had that TODO comment"
    meant downloading and grepping every uploaded notebook by hand, since
    POST /api/inspect only ever works on one notebook_path per call and
    reports function/dependency metadata, not raw source text.

    Each match reports the matching cell's own 0-indexed position within
    the notebook (as GET /api/notebooks/{filename}/versions' own ordering
    conventions elsewhere in this file already number things, 0-based)
    and a single-line "snippet" -- the first line within that cell that
    actually contains `search` -- rather than the cell's full source, so
    a caller can tell *where* a match is without this response ballooning
    to the size of every matching notebook's own full content combined.

    A notebook that fails to parse at all is silently skipped rather than
    failing the whole search, the same "one bad entry doesn't sink a bulk
    listing" precedent GET /api/functions' own identical bulk search
    already sets -- unlike GET /api/validate-all, which deliberately
    reports a parse failure as its own result instead: a malformed
    notebook is incidental to what *this* endpoint is answering (does any
    cell contain a substring), the identical reasoning GET /api/functions'
    own docstring already gives for skipping one here too.

    "tag" (optional) scopes the scan to only notebooks currently carrying
    that exact tag, the identical GET /api/notebooks?tag= exact match and
    the same gap it closes for GET /api/functions above -- a caller
    wanting "which of my *production* notebooks still call this
    deprecated function" previously had to scan every uploaded notebook's
    own code and filter the response down client-side afterward.

    "tags" (optional, a comma-separated list) plus "tags_match" ("any",
    the default -- an OR, or "all" -- an AND) scope the scan the way
    "tag" does but across several tags at once, the identical pair GET
    /api/notebooks, GET /api/functions and every other catalog-wide
    endpoint here already accept. Composes with "tag"/"sha256"/
    "modified_*" as an AND; an unrecognized "tags_match" is rejected with
    400 before a single notebook is even read.

    "sha256" (optional) scopes the scan the identical way GET
    /api/functions' own "sha256" does, and composes with "tag" as an AND
    the same way -- a caller who just found a duplicate-content group via
    GET /api/notebooks/duplicates had no way to search *only* those exact
    copies for a code substring (e.g. a deprecated call site) before this,
    since "tag" alone can't scope to "this exact content" the way
    filename-based tooling never could either.

    "modified_after"/"modified_before" (each an optional ISO 8601
    datetime, see _parse_iso_datetime_query_param) scope the scan the
    identical way GET /api/functions' own "modified_after"/
    "modified_before" just gained -- to only notebooks whose own file
    mtime falls on or after/on or before that instant, inclusive on both
    ends, composing with "tag"/"sha256" as an AND. A naive value (no UTC
    offset) is assumed to already be UTC; "modified_after" later than
    "modified_before" is rejected with 400, the same way it already is
    for GET /api/notebooks' own identical pair.

    "limit"/"offset" page the returned "matches" (one entry per matching
    notebook, each with every one of its own matching cells) the
    identical way GET /api/functions' own "limit"/"offset" already page
    its own analogous per-notebook "matches" -- before this, a catalog
    with many notebooks containing a commonly-searched substring always
    returned every matching notebook's own entry in one response. Applied
    last, after every "tag"-matching notebook has already been scanned
    (still needed in full to compute "notebook_count" correctly); a
    negative "offset" is rejected with 400 and a non-positive "limit" the
    same way GET /api/notebooks' own do. "notebook_count" always reflects
    every matching notebook, never just the current page.

    "regex" (optional, default false) treats `search` as a
    case-insensitive Python regular expression instead of a plain
    substring -- e.g. to find every notebook calling `pd.read_csv(` with
    an `index_col=` keyword argument, auditing a catalog for a call
    signature that changed shape across many notebooks (not just a
    single unchanged literal string a plain substring search already
    handles), or a hardcoded-secret-shaped pattern a plain substring
    can't express at all ("a string that looks like an API key", not one
    specific key). A `search` that isn't a valid pattern under "regex"
    (see re.compile) is rejected with 400, naming the underlying
    re.error, before a single notebook is even read -- the request's own
    fault, not any one notebook's, the same "malformed request input is
    a whole-request 400" reasoning this file already applies to every
    other client-supplied value it validates up front. Every match still
    reports the same {"cell_index", "snippet"} shape "regex": false
    already does -- "snippet" is still the first *line* the pattern
    matches within a cell, not the matched substring/group itself, so a
    caller auditing many matches at once isn't overwhelmed by an
    unbounded per-match capture. Leaving "regex" false (the default)
    behaves exactly as before this -- a plain substring search, byte for
    byte identical to the previous implementation.

    "format" (optional, default "json") returns "csv" instead -- the
    same "csv"/"json" choice GET /api/functions' own "format" already
    offers for its own catalog-wide search. "matches" here is one entry
    per *notebook* (each with its own nested per-cell "matches" list) --
    flattened to one CSV row per *matching cell* instead, the same
    nested-list-has-no-cell-representation reasoning GET /api/functions'
    own "format" docstring already gives for flattening to one row per
    matching function. Column order is "filename,cell_index,snippet". An
    unrecognized "format" is rejected with 400 before a single notebook
    is even read.

    "checksums" (optional, default false) additionally pairs each
    "matches" entry with its own "sha256", the identical opt-in GET
    /api/notebooks' own "checksums" and GET /api/functions' own
    identical new "checksums" already provide -- reused from "sha256"'s
    own filter check when that's also given, rather than hashing the
    same notebook twice. CSV export gains a matching "sha256" column
    only when "checksums" is given.

    "sort" and "order" mirror GET /api/notebooks' own identical pair, and
    GET /api/functions' own identical new pair -- before this, "matches"
    was always returned in the fixed alphabetical-by-filename order
    `sorted(upload_root.iterdir())` itself iterates in, with no way to
    see the most-recently-touched matching notebook first, or -- unique
    to a search result -- the notebook with the *most* matching cells
    first, without a caller sorting the already-fetched "matches" itself
    client-side. "sort" is one of "name" (the previous, and still
    default, order), "modified" (each matching notebook's own file
    mtime), or "match_count" (how many of that notebook's own code cells
    matched `search` -- i.e. `len(matches)` on each "matches" entry, the
    identical "match_count" meaning GET /api/functions' own new "sort"
    just gained, just counting matching cells instead of matching
    functions); "order" is "asc" (default) or "desc". Applied after
    every filter above has already narrowed down which notebooks match
    at all, but before "limit"/"offset" page the result. An invalid
    "sort"/"order" value is rejected with 400, the same way GET
    /api/notebooks' own and GET /api/functions' own new one already are.
    """

    if format not in ("json", "csv"):

        raise HTTPException(
            status_code=400,
            detail="format must be 'json' or 'csv'"
        )

    if sort not in _SEARCH_SORT_KEYS:

        raise HTTPException(
            status_code=400,
            detail=f"sort must be one of {sorted(_SEARCH_SORT_KEYS)}"
        )

    if order not in _NOTEBOOK_SORT_ORDERS:

        raise HTTPException(
            status_code=400,
            detail=f"order must be one of {sorted(_NOTEBOOK_SORT_ORDERS)}"
        )

    if not search:

        raise HTTPException(
            status_code=400,
            detail="search is required"
        )

    if offset < 0:

        raise HTTPException(
            status_code=400,
            detail="offset must be a non-negative integer"
        )

    if limit is not None and limit <= 0:

        raise HTTPException(
            status_code=400,
            detail="limit must be a positive integer"
        )

    modified_after_dt = _parse_iso_datetime_query_param(modified_after, "modified_after")
    modified_before_dt = _parse_iso_datetime_query_param(modified_before, "modified_before")

    if (
        modified_after_dt is not None and modified_before_dt is not None
        and modified_after_dt > modified_before_dt
    ):
        raise HTTPException(
            status_code=400,
            detail="modified_after must not be later than modified_before"
        )

    if tags_match not in ("any", "all"):

        raise HTTPException(
            status_code=400,
            detail="tags_match must be 'any' or 'all'"
        )

    tags_filter = (
        {t.strip() for t in tags.split(",") if t.strip()} if tags else None
    )

    if regex:

        pattern = _compile_search_regex(search)

    else:

        pattern = None
        search_lower = search.lower()

    upload_root = Path(UPLOAD_DIR)

    scored_matches = []

    for entry in sorted(upload_root.iterdir()):

        if not (entry.is_file() and entry.suffix == ".ipynb"):
            continue

        if tag and tag not in _read_notebook_tags(entry.name):
            continue

        if tags_filter is not None:

            notebook_tags_set = set(_read_notebook_tags(entry.name))

            if tags_match == "all":
                if not tags_filter.issubset(notebook_tags_set):
                    continue
            elif not tags_filter & notebook_tags_set:
                continue

        entry_sha256 = hash_notebook_file(entry) if (sha256 or checksums) else None

        if sha256 and entry_sha256 != sha256:
            continue

        entry_mtime = entry.stat().st_mtime

        if modified_after_dt is not None or modified_before_dt is not None:

            entry_modified_at = datetime.fromtimestamp(
                entry_mtime, tz=timezone.utc
            )

            if modified_after_dt is not None and entry_modified_at < modified_after_dt:
                continue

            if modified_before_dt is not None and entry_modified_at > modified_before_dt:
                continue

        try:

            notebook = load_notebook(str(entry))

        except MALFORMED_NOTEBOOK_ERRORS:
            continue

        code_cells = extract_code_cells(notebook)

        cell_matches = []

        for cell_index, cell in enumerate(code_cells):

            if pattern is not None:

                if not pattern.search(cell):
                    continue

                snippet = next(
                    (
                        line.strip() for line in cell.splitlines()
                        if pattern.search(line)
                    ),
                    "",
                )

            else:

                if search_lower not in cell.lower():
                    continue

                snippet = next(
                    (
                        line.strip() for line in cell.splitlines()
                        if search_lower in line.lower()
                    ),
                    "",
                )

            cell_matches.append({
                "cell_index": cell_index,
                "snippet": snippet,
            })

        if cell_matches:

            match_entry = {
                "filename": entry.name,
                "matches": cell_matches,
            }

            if checksums:
                match_entry["sha256"] = entry_sha256

            scored_matches.append(
                (entry.name, entry_mtime, len(cell_matches), match_entry)
            )

    sort_key_index = {"name": 0, "modified": 1, "match_count": 2}[sort]

    scored_matches.sort(
        key=lambda scored: scored[sort_key_index],
        reverse=(order == "desc"),
    )

    matches = [scored[3] for scored in scored_matches]

    notebook_count = len(matches)

    paginated_matches = (
        matches[offset:offset + limit] if limit is not None else matches[offset:]
    )

    if format == "csv":

        buffer = io.StringIO()
        writer = csv.writer(buffer)

        header = ["filename", "cell_index", "snippet"]
        if checksums:
            header.append("sha256")
        writer.writerow(header)

        for match in paginated_matches:

            for cell_match in match["matches"]:

                row = [
                    match["filename"],
                    cell_match["cell_index"],
                    cell_match["snippet"],
                ]
                if checksums:
                    row.append(match["sha256"])

                writer.writerow(row)

        return StreamingResponse(
            iter([buffer.getvalue()]),
            media_type="text/csv",
            headers={
                "Content-Disposition": 'attachment; filename="search_content.csv"',
            },
        )

    return {
        "status": "success",
        "search": search,
        "regex": regex,
        "matches": paginated_matches,
        "notebook_count": notebook_count,
        "limit": limit,
        "offset": offset,
    }


@router.get("/notebooks/versions/search-content")
def search_notebook_version_content(
    search: str = None, regex: bool = False, tag: str = None,
    tags: str = None, tags_match: str = "any",
    limit: int = None, offset: int = 0, format: str = "json",
    saved_after: str = None, saved_before: str = None,
):
    """Find every snapshotted *version* of every uploaded notebook with a
    code cell whose raw source contains `search` (case-insensitive),
    across the whole catalog's entire version history at once.

    GET /api/notebooks/search-content already answers this for every
    notebook's own *current* content, and GET /api/notebooks/{filename}/
    versions' own "content_search" (added earlier) answers it for one
    notebook's own version history -- but there was no way to ask "did
    *any* uploaded notebook's history ever contain this line of code,
    even if it's since been removed or overwritten" without first
    knowing which filename to even check: answering "did we ever commit
    something that looked like an API key to any notebook, even a
    version nobody's looked at since" meant fetching GET /api/notebooks
    to enumerate every filename, then GET .../versions?content_search=
    once per notebook by hand -- an N+1 round trip this closes into one.

    Reuses the identical load_notebook/extract_code_cells GET
    /api/notebooks/search-content already uses to scan a cell's raw
    source, and the identical {"cell_index", "snippet"} per-match shape
    -- just against every one of a notebook's own snapshotted versions
    (see GET .../versions above) instead of its current content, and
    across every notebook in the catalog instead of one. Each matching
    version is its own "matches" entry -- {"filename", "version_id",
    "saved_at", "matches": [{"cell_index", "snippet"}, ...]} -- newest
    version first within a given notebook, notebooks in the same
    alphabetical order GET /api/notebooks/search-content's own catalog
    scan already iterates in. A notebook with no version history at all
    contributes nothing, the same as one with no matching cell.

    A version whose own .ipynb content fails to parse is silently
    skipped rather than failing the whole request, the same "one bad
    entry doesn't sink a bulk listing" precedent GET
    /api/notebooks/search-content's own docstring already establishes
    for a malformed notebook.

    "tag" (optional) scopes the scan to only notebooks currently
    carrying that exact tag, the identical GET /api/notebooks?tag= exact
    match GET /api/notebooks/search-content's own "tag" already reuses --
    scoped to which *notebooks* are scanned, not which versions, since a
    version snapshot carries no tag of its own (see GET /api/notebooks/
    {filename}/versions' own docstring on "note_search"/"content_search"
    for why a version has no metadata beyond its own note).

    "tags" (optional, a comma-separated list) plus "tags_match" ("any",
    the default -- an OR, or "all" -- an AND) scope which notebooks are
    scanned the way "tag" does but across several tags at once, the
    identical pair GET /api/notebooks/search-content and every other
    catalog-wide endpoint here already accept. Composes with "tag" as an
    AND; an unrecognized "tags_match" is rejected with 400 before a
    single notebook's own version history is even read.

    "saved_after"/"saved_before" (each an optional ISO 8601 datetime, see
    _parse_iso_datetime_query_param) narrow the scan to only versions
    snapshotted inside that window, the identical pair GET
    /api/notebooks/{filename}/versions and DELETE .../versions already
    accept for a single notebook's own history. Before this, "did a
    version saved during last week's incident window contain this line
    of code" could only be answered by searching the catalog's entire
    version history and filtering each match's own "saved_at" by hand
    -- after every out-of-window version had already been read and
    parsed. Applied before a version's own .ipynb is ever loaded, so an
    out-of-window version costs nothing beyond its own stat; a
    "saved_after" later than "saved_before" is rejected with 400 before
    a single version is read, the same way those endpoints reject it.

    "regex" (optional, default false) treats `search` as a
    case-insensitive Python regular expression instead of a plain
    substring, the identical "regex" GET /api/notebooks/search-content's
    own field already offers, via the same _compile_search_regex (with
    its own MAX_SEARCH_REGEX_LENGTH/nested-unbounded-repetition guards).
    An invalid pattern is rejected with 400, naming the underlying
    re.error, before a single version is even read.

    "limit"/"offset" page the returned "matches" (one entry per matching
    version) the identical way GET /api/notebooks/search-content's own
    "limit"/"offset" already page its own per-notebook "matches" --
    applied after every notebook/version has already been scanned (still
    needed in full to compute "match_count" correctly). A negative
    "offset", or a non-positive "limit", is rejected with 400 the same
    way that endpoint's own identical pair already is.

    "format" (optional, default "json") returns "csv" instead, the same
    "csv"/"json" choice GET /api/notebooks/search-content's own "format"
    already offers -- flattened to one row per matching *cell* exactly
    like that endpoint's own CSV already is, just with an extra
    "version_id"/"saved_at" pair of columns identifying which snapshot
    each row's own match came from. Column order is "filename,
    version_id,saved_at,cell_index,snippet".
    """

    if format not in ("json", "csv"):

        raise HTTPException(
            status_code=400,
            detail="format must be 'json' or 'csv'"
        )

    if not search:

        raise HTTPException(
            status_code=400,
            detail="search is required"
        )

    if offset < 0:

        raise HTTPException(
            status_code=400,
            detail="offset must be a non-negative integer"
        )

    if limit is not None and limit <= 0:

        raise HTTPException(
            status_code=400,
            detail="limit must be a positive integer"
        )

    if regex:

        pattern = _compile_search_regex(search)

    else:

        pattern = None
        search_lower = search.lower()

    saved_after_dt = _parse_iso_datetime_query_param(saved_after, "saved_after")
    saved_before_dt = _parse_iso_datetime_query_param(saved_before, "saved_before")

    if (
        saved_after_dt is not None and saved_before_dt is not None
        and saved_after_dt > saved_before_dt
    ):
        raise HTTPException(
            status_code=400,
            detail="saved_after must not be later than saved_before"
        )

    if tags_match not in ("any", "all"):

        raise HTTPException(
            status_code=400,
            detail="tags_match must be 'any' or 'all'"
        )

    tags_filter = (
        {t.strip() for t in tags.split(",") if t.strip()} if tags else None
    )

    upload_root = Path(UPLOAD_DIR)

    matches = []

    for entry in sorted(upload_root.iterdir()):

        if not (entry.is_file() and entry.suffix == ".ipynb"):
            continue

        if tag and tag not in _read_notebook_tags(entry.name):
            continue

        if tags_filter is not None:

            notebook_tags_set = set(_read_notebook_tags(entry.name))

            if tags_match == "all":
                if not tags_filter.issubset(notebook_tags_set):
                    continue
            elif not tags_filter & notebook_tags_set:
                continue

        versions_dir = _notebook_versions_dir(entry.name)

        if not versions_dir.is_dir():
            continue

        for version_file in sorted(versions_dir.iterdir(), reverse=True):

            if not version_file.is_file():
                continue

            if saved_after_dt is not None or saved_before_dt is not None:

                version_saved_at = datetime.fromtimestamp(
                    version_file.stat().st_mtime, tz=timezone.utc
                )

                if saved_after_dt is not None and version_saved_at < saved_after_dt:
                    continue

                if saved_before_dt is not None and version_saved_at > saved_before_dt:
                    continue

            try:

                version_notebook = load_notebook(str(version_file))

            except MALFORMED_NOTEBOOK_ERRORS:
                continue

            code_cells = extract_code_cells(version_notebook)

            cell_matches = []

            for cell_index, cell in enumerate(code_cells):

                if pattern is not None:

                    if not pattern.search(cell):
                        continue

                    snippet = next(
                        (
                            line.strip() for line in cell.splitlines()
                            if pattern.search(line)
                        ),
                        "",
                    )

                else:

                    if search_lower not in cell.lower():
                        continue

                    snippet = next(
                        (
                            line.strip() for line in cell.splitlines()
                            if search_lower in line.lower()
                        ),
                        "",
                    )

                cell_matches.append({
                    "cell_index": cell_index,
                    "snippet": snippet,
                })

            if cell_matches:

                saved_at = datetime.fromtimestamp(
                    version_file.stat().st_mtime, tz=timezone.utc
                ).isoformat()

                matches.append({
                    "filename": entry.name,
                    "version_id": version_file.name,
                    "saved_at": saved_at,
                    "matches": cell_matches,
                })

    match_count = len(matches)

    paginated_matches = (
        matches[offset:offset + limit] if limit is not None else matches[offset:]
    )

    if format == "csv":

        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["filename", "version_id", "saved_at", "cell_index", "snippet"])

        for match in paginated_matches:

            for cell_match in match["matches"]:

                writer.writerow([
                    match["filename"], match["version_id"], match["saved_at"],
                    cell_match["cell_index"], cell_match["snippet"],
                ])

        return StreamingResponse(
            iter([buffer.getvalue()]),
            media_type="text/csv",
            headers={
                "Content-Disposition": 'attachment; filename="versions_search_content.csv"',
            },
        )

    return {
        "status": "success",
        "search": search,
        "regex": regex,
        "matches": paginated_matches,
        "match_count": match_count,
        "limit": limit,
        "offset": offset,
    }


def _resolve_diff_side_path(filename: str, version_id: str = None) -> Path:
    """Resolve one side of a GET /api/notebooks/diff comparison: `filename`'s
    own current content, or, with `version_id` given, one of its
    previously snapshotted versions instead.

    The same "current content, or a version_id-pinned snapshot instead"
    resolution _resolve_preview_content_path (below) already provides for
    POST /api/validate/.../requirements-preview/.../app-preview/.../curl-
    preview's own single "notebook_path" -- factored out separately here
    (rather than reused directly) only because diff_notebooks' own 404
    message already names the filename that wasn't found ("Notebook file
    not found: <filename>"), unlike that helper's generic "Notebook file
    not found", and diff_notebooks calls this once per side with two
    independent filenames, not once for a single "notebook_path".

    Raises the identical 404 diff_notebooks already raised for a missing
    `filename` on its own (now also covering an unknown `version_id` once
    one is given), so a caller pinning either side to a version_id that
    doesn't exist gets the same clear failure a plain missing filename
    already does.
    """
    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail=f"Notebook file not found: {filename}"
        )

    if version_id is None:
        return file_path

    versions_dir = _notebook_versions_dir(file_path.name)

    version_path = _resolve_path_within(
        str(versions_dir), version_id, "notebook version"
    )

    if not version_path.is_file():

        raise HTTPException(
            status_code=404,
            detail=f"Notebook version not found: {filename} version '{version_id}'"
        )

    return version_path


def _filter_notebook_diff_by_name(diff, only_names, exclude_names):
    """Restrict a diff_notebook_functions (backend/inspector.py) result
    -- already merged with classify_notebook_diff's own "compatible" --
    to only the named functions, via at most one of `only_names`/
    `exclude_names` (each a set of names, or falsy for "no filtering"),
    shared by GET /api/notebooks/diff and GET /api/notebooks/{filename}/
    versions/{version_id}/diff below so their "only"/"exclude" can't
    drift apart from each other.

    Reuses _filter_functions_by_name (backend/compiler.py) unchanged --
    the exact validation ("only and exclude can't both be given",
    naming an unrecognized function) POST /api/inspect's own "only"/
    "exclude" already applies -- against the union of every function
    name either side of the diff actually defines, not just one side:
    a function POST /api/inspect would reject as unknown to `only`/
    `exclude` on either notebook alone is still a perfectly valid thing
    to ask a *diff* to restrict to, since it may only ever appear in
    "removed" (defined by the old side, gone from the new one) or
    "added" (the reverse) -- checking it against just one side's own
    functions would wrongly 400 exactly the cases "removed"/"added"
    exist to report.

    Raises HTTPException(400) (never a raw ValueError) the same way
    every other caller of _filter_functions_by_name in this file already
    does, naming the exact unrecognized function(s) or the "only and
    exclude can't both be given" conflict.
    """
    if not only_names and not exclude_names:
        return diff

    known_names = (
        {f["name"] for f in diff["added"]}
        | {f["name"] for f in diff["removed"]}
        | {c["name"] for c in diff["changed"]}
        | set(diff["unchanged"])
    )

    try:

        kept_names = {
            func["name"]
            for func in _filter_functions_by_name(
                [{"name": name} for name in known_names], only_names, exclude_names
            )
        }

    except ValueError as e:

        raise HTTPException(status_code=400, detail=str(e))

    diff["added"] = [f for f in diff["added"] if f["name"] in kept_names]
    diff["removed"] = [f for f in diff["removed"] if f["name"] in kept_names]
    diff["changed"] = [c for c in diff["changed"] if c["name"] in kept_names]
    diff["unchanged"] = [name for name in diff["unchanged"] if name in kept_names]

    return diff


def _resolve_diff_tag_selection(paths, tags, only_names, exclude_names):
    """(only_names, exclude_names) narrowed to the union of `tags`-tagged
    function names across every notebook in `paths` -- the OpenAPI-tag
    counterpart of _filter_notebook_diff_by_name's own only/exclude
    restriction above, shared by GET /api/notebooks/diff and GET
    /api/notebooks/{filename}/versions/{version_id}/diff so their "tags"
    can't drift apart from each other either.

    A function tagged on *either* side is included, the same "checked
    against the union of both sides" reasoning
    _filter_notebook_diff_by_name's own docstring already gives for
    only/exclude: a function only one side defines (reported under
    "added" or "removed") is still a valid thing to select by tag.
    compile/inspect/validate/curl-preview/postman-preview already let a
    caller narrow a single notebook this way; comparing two notebooks
    (or two versions of one) had no equivalent, so a CI check that only
    cares whether a notebook's "Inference" endpoints changed shape had to
    fetch the entire diff and filter it down by hand.
    """
    if not tags:
        return only_names, exclude_names

    wanted = {tag.lower() for tag in tags}
    tagged_names = set()

    for path in paths:
        endpoints = inspect_notebook_data(str(path))["endpoints"]
        tagged_names |= {
            e["path"].lstrip("/") for e in endpoints if e["tag"].lower() in wanted
        }

    if not tagged_names:

        raise HTTPException(
            status_code=400,
            detail=f"No function is tagged {', '.join(sorted(tags))}."
        )

    if only_names:
        return only_names & tagged_names, None
    if exclude_names:
        return tagged_names - exclude_names, None
    return tagged_names, None


@router.get("/notebooks/diff")
def diff_notebooks(
    old: str = None, new: str = None,
    old_version: str = None, new_version: str = None,
    content: bool = False, only: str = None, exclude: str = None,
    tags: str = None,
):
    """Compare the top-level functions two already-uploaded notebooks
    would each compile into endpoints -- entirely server-side, without
    downloading either one, and without compiling either one.

    The CLI's own `diff` already does this for two local files, and
    `remote-diff` for one local file against one already-uploaded
    notebook -- but comparing two notebooks that are *both* already on
    this dashboard (e.g. a "staging"-tagged notebook against a
    "production"-tagged one, or a notebook against a copy POST
    /api/notebooks/{filename}/copy made of it earlier) had no way to
    happen without a caller downloading both first and diffing the local
    copies itself, the same round trip GET /api/notebooks/{filename}
    /versions/{version_id}'s own client-side `versions diff` CLI command
    already accepts for comparing a notebook against its own past
    version, just not for two independently-uploaded notebooks.

    Reuses diff_notebook_functions (backend/inspector.py) unchanged --
    the exact same {"added", "removed", "changed", "unchanged"} report
    `diff`/`remote-diff` already produce -- so this can't drift from
    what either of those already report for the same two notebooks.

    "old" and "new" are both required filenames of notebooks already in
    UPLOAD_DIR; each is validated (existence, then parseability) before
    diffing, so a 404 or 400 names exactly which of the two is the
    problem rather than a single ambiguous error.

    "old_version"/"new_version" (each optional) pin that side to one of
    that notebook's own previously snapshotted versions instead of its
    current content -- the same version-pinning GET
    /api/notebooks/{filename}/versions/{version_id}/diff already offers,
    just for either (or both) side(s) of *this* endpoint's own
    two-independent-notebooks comparison, and not restricted to two
    versions of the *same* notebook the way that endpoint's own "against"
    is. Before this, answering "what changed between the version of
    production.ipynb we deployed last week and what's in staging.ipynb
    right now" -- comparing two different notebooks where at least one
    side needs to be pinned to a past snapshot, not either notebook's
    current content -- had no way to happen server-side at all: a caller
    had to GET .../versions/{version_id} to download the pinned side
    locally first, then fall back to the CLI's own local `diff` against a
    second, separately-downloaded copy of the other side, losing the
    "entirely server-side, no download" property this endpoint's own
    docstring already promises for the current-content-only case. Omitted
    (the default), that side is `old`/`new`'s own current content,
    exactly as before this.

    "content" (optional, default false) additionally returns
    "content_diff" -- a line-level unified diff of both sides' own raw
    code cell source, via diff_notebook_source (backend/inspector.py),
    the same distinct-from-structural-diff report GET
    /api/notebooks/{filename}/versions/{version_id}/diff's own "content"
    now offers. Off by default since it's real extra work (and a
    potentially large response) most callers of this endpoint's existing
    structural report don't need.

    Also always includes "compatible" and "breaking_changes" -- a verdict
    on whether "added"/"removed"/"changed" above would break an existing
    caller of the compiled API, via classify_notebook_diff (backend/
    inspector.py). See that function's own docstring for exactly what
    counts as breaking.

    "only"/"exclude" (each an optional comma-separated list of function
    names) restrict "added"/"removed"/"changed"/"unchanged" (and
    "breaking_changes") to whichever functions actually appear in either
    side of the diff, via _filter_notebook_diff_by_name above -- the same
    only/exclude restriction POST /api/inspect and GET .../versions/
    {version_id}/inspect already apply to a single notebook's own report,
    just applied here to a two-sided diff instead. Before this, comparing
    two notebooks that share plenty of unrelated functions -- but where a
    caller (e.g. a CI check) only actually cares whether a couple of
    specific ones changed shape -- meant fetching the entire diff and
    filtering "added"/"removed"/"changed"/"unchanged" down client-side by
    hand. Unlike that inspect pair's own only/exclude (checked against
    one notebook's own functions), a name is accepted here as long as it
    appears on *either* side -- a function only "old" defines (reported
    under "removed") or only "new" does (under "added") is still a valid
    thing to filter to. An unrecognized name, or both given together, is
    rejected with 400, before either side is even resolved.

    "tags" (optional, a comma-separated list of OpenAPI tags) narrows the
    same report by tag instead of name, via _resolve_diff_tag_selection
    above -- combines with only/exclude exactly the way apply_tag_
    selection's own identical combination already does for a single
    notebook.
    """

    only_names = {name.strip() for name in only.split(",") if name.strip()} if only else None
    exclude_names = (
        {name.strip() for name in exclude.split(",") if name.strip()} if exclude else None
    )
    tag_list = [tag.strip() for tag in tags.split(",") if tag.strip()] if tags else None

    if only_names and exclude_names:

        raise HTTPException(
            status_code=400,
            detail="only and exclude can't both be given -- choose one."
        )

    if not old or not new:

        raise HTTPException(
            status_code=400,
            detail="old and new are both required"
        )

    old_path = _resolve_diff_side_path(old, old_version)
    new_path = _resolve_diff_side_path(new, new_version)

    for label, path in (("old", old_path), ("new", new_path)):

        try:

            load_notebook(str(path))

        except MALFORMED_NOTEBOOK_ERRORS as e:

            raise HTTPException(
                status_code=400,
                detail=(
                    f"'{label}' notebook is not a valid Jupyter "
                    f"notebook: {e}"
                )
            )

    only_names, exclude_names = _resolve_diff_tag_selection(
        (old_path, new_path), tag_list, only_names, exclude_names
    )

    diff = diff_notebook_functions(str(old_path), str(new_path))
    diff = _filter_notebook_diff_by_name(diff, only_names, exclude_names)
    diff.update(classify_notebook_diff(diff))

    response = {
        "status": "success",
        "old": old,
        "new": new,
        "old_version": old_version,
        "new_version": new_version,
        **diff,
    }

    if content:

        old_label = f"'{old}' version '{old_version}'" if old_version else old
        new_label = f"'{new}' version '{new_version}'" if new_version else new

        response["content_diff"] = diff_notebook_source(
            str(old_path), str(new_path),
            old_label=old_label, new_label=new_label,
        )

    return response


_STORAGE_SORT_KEYS = frozenset(
    {"name", "notebook_bytes", "version_bytes", "version_count", "total_bytes"}
)


@router.get("/notebooks/storage")
def notebook_storage_usage(
    tag: str = None, tags: str = None, tags_match: str = "any",
    limit: int = None, offset: int = 0, format: str = "json",
    sort: str = "total_bytes", order: str = "desc",
):
    """How much disk space UPLOAD_DIR is actually using, broken down per
    notebook -- its own current bytes plus everything its snapshotted
    version history (see _notebook_versions_dir/_snapshot_current_notebook_version
    above) is holding onto -- and as running totals across the whole
    catalog.

    Nothing in this file previously had any notion of "how much space is
    this dashboard's UPLOAD_DIR actually using": GET /api/notebooks
    already reports each notebook's own "size_bytes", but that's silent
    about its version history entirely, which POST /api/upload
    ?overwrite=true and POST .../versions/{version_id}/restore both grow
    on every overwrite, up to MAX_NOTEBOOK_VERSIONS-many snapshots per
    notebook -- and there's no cap at all on how many notebooks a
    dashboard can accumulate. An operator noticing UPLOAD_DIR's disk
    usage climbing (or wanting to catch it before it becomes a problem)
    had no way to see where that space was actually going short of
    shelling into the server and running `du` by hand -- this dashboard's
    own API had nothing to answer that with.

    Each entry's "total_bytes" is its own current content plus its full
    version history combined -- the same combination an operator would
    actually want to reclaim via DELETE .../versions (clear a notebook's
    history) or DELETE /api/notebooks/{filename} (remove the notebook
    outright) -- and "notebooks" is sorted by "total_bytes" descending,
    biggest first, the same "show me what's actually worth acting on"
    ordering `du -sh | sort -rh` already gives an operator on the
    command line, rather than GET /api/notebooks' own default
    alphabetical-by-filename order, which has nothing to do with what
    this endpoint exists to surface.

    Read-only and never touches GENERATED_DIR, so this needs no
    COMPILE_LOCK -- unlike GET /api/notebooks?sort=size, which orders by
    a single notebook's own bytes alone, this is the first place a
    notebook's version history is actually sized and summed at all.

    "tag" (optional) scopes both the per-notebook "notebooks" list and
    every running total to only notebooks currently carrying that exact
    tag, the same exact-match GET /api/notebooks?tag= already filters by
    -- an operator asking "how much space are my *production* notebooks
    (plus their version history) actually using" previously had to fetch
    every notebook's own entry here and filter/re-sum the response down
    client-side, since totals computed over the whole catalog can't be
    narrowed after the fact. Applied before a notebook's own bytes (or
    its version directory) are ever read, so an out-of-tag notebook
    contributes nothing to "notebooks" or any running total at all.

    "tags" (optional, a comma-separated list) plus "tags_match" ("any",
    the default -- an OR, or "all" -- an AND) scope the same way "tag"
    does but across several tags at once, the identical pair GET
    /api/notebooks and GET /api/notebooks/duplicates already accept --
    "tag" alone can only ever match one exact tag, and running totals
    computed over the whole catalog can't be narrowed to "production
    AND v2" after the fact. Composes with "tag" as an AND; an
    unrecognized "tags_match" is rejected with 400.

    "limit"/"offset" page the returned "notebooks" list the identical way
    GET /api/notebooks' own "limit"/"offset" already page the notebook
    catalog -- before this, a large catalog always returned every
    notebook's own entry in one response, with no way to ask for just
    "the 10 biggest notebooks" short of fetching everything and slicing it
    client-side, even though "notebooks" is already sorted biggest-first
    for exactly that use case. Applied after sorting, so "limit"
    (optional) and "offset" (default 0) page the same biggest-first order
    "notebooks" already has; a negative "offset" is rejected with 400 and
    a non-positive "limit" the same way GET /api/notebooks' own do.
    Deliberately does NOT scope any running total to the current page --
    "total_notebook_bytes"/"total_version_bytes"/"total_version_count"/
    "total_bytes" (and "notebook_count") always reflect every
    "tag"-matching notebook, the same "totals describe the whole matching
    set, never just one page of it" reasoning GET /api/notebooks' own
    "total_count" already follows for its identically-paginated list.

    "format" (optional, default "json") returns "csv" instead -- the
    same "csv"/"json" choice GET /api/deploy/history and GET
    /api/compile/history's own "format" already offer for their own
    history logs, just applied here to this dashboard's own disk-usage
    report instead. This endpoint's own docstring already compares
    "notebooks"' own biggest-first order to `du -sh | sort -rh` on the
    command line -- an operator who'd actually pipe that into a
    spreadsheet or a reporting tool previously had no equivalent for
    this dashboard's own version of it. Applies to the exact same
    already-filtered, already-sorted, already-paginated "notebooks" the
    "json" response would return, so "tag"/"offset"/"limit" compose with
    "format" identically. Column order is "filename,notebook_bytes,
    version_bytes,version_count,total_bytes" -- every field each
    "notebooks" entry already carries, none renamed or reordered. The
    catalog-wide running totals ("total_notebook_bytes" and friends) are
    deliberately NOT included as a CSV row of their own: they're a
    single summary figure over the whole matching set, not one more
    per-notebook record, and a caller who wants them can always sum the
    exported "total_bytes" column itself, or just fetch "format": "json"
    for those five numbers directly. An unrecognized "format" is
    rejected with 400 before a single notebook is even read.

    "max_notebooks" and "notebooks_remaining" (JSON only, the same
    "catalog-wide singleton figure, not a per-notebook CSV column"
    reasoning "total_notebook_bytes" and friends already follow above)
    are MAX_NOTEBOOKS (see its own comment above) and how many more
    notebooks the catalog can accept before that cap rejects a new one --
    already independently readable via GET /api/config's own
    "max_notebooks" field, but pairing it with actual current usage
    previously meant a second, separate call just to compute
    "notebook_count / max_notebooks" by hand. Deliberately computed from
    _current_notebook_count() -- the exact same catalog-wide (never
    "tag"-scoped) count POST /api/upload's own MAX_NOTEBOOKS check
    already enforces against -- not from this endpoint's own
    "notebook_count" above, which narrows to "tag" when given: comparing
    a tag-scoped count against a catalog-wide cap would silently
    understate how close the *whole* catalog actually is to it. "null"
    when MAX_NOTEBOOKS is 0 (the cap disabled) -- there's no meaningful
    "remaining" figure against a limit that doesn't exist -- and can go
    negative if the cap was lowered after the catalog already exceeded
    it, an honest signal of that state rather than a misleadingly
    clamped 0.

    "max_total_storage_bytes" and "storage_bytes_remaining" mirror
    "max_notebooks"/"notebooks_remaining" immediately above, for
    MAX_TOTAL_STORAGE_BYTES (the whole-catalog byte budget
    _save_uploaded_notebook enforces) instead of MAX_NOTEBOOKS -- same
    catalog-wide (never "tag"-scoped) computation via
    _current_total_storage_bytes(), same "null" when the cap is disabled,
    same "can go negative" honesty if the cap was lowered after the
    catalog already exceeded it.

    "sort" and "order" mirror GET /api/notebooks' own identical pair --
    before this, "notebooks" was always ordered by "total_bytes"
    descending (see above) with no way to change it, unlike every other
    listing endpoint in this file, each of which lets a caller choose at
    least a filename/date order. An operator auditing version-history
    bloat specifically had no way to ask for "sort by version_bytes" or
    "version_count" -- a notebook with a small current file but years of
    snapshotted versions ranks the same as, or below, a large notebook
    with none at all under the fixed "total_bytes" order, even though
    it's "version_bytes"/"version_count" that DELETE .../versions would
    actually reclaim. "sort" is one of "name", "notebook_bytes",
    "version_bytes", "version_count", or "total_bytes" (the previous, and
    still default, key); "order" is "asc" or "desc" (the previous, and
    still default, direction). Composes with "tag" identically -- applied
    after every notebook has already been sized, before "limit"/"offset"
    page the result. An invalid "sort"/"order" value is rejected with
    400, the same way GET /api/notebooks' own already is.
    """

    if format not in ("json", "csv"):

        raise HTTPException(
            status_code=400,
            detail="format must be 'json' or 'csv'"
        )

    if tags_match not in ("any", "all"):

        raise HTTPException(
            status_code=400,
            detail="tags_match must be 'any' or 'all'"
        )

    tags_filter = (
        {t.strip() for t in tags.split(",") if t.strip()} if tags else None
    )

    if sort not in _STORAGE_SORT_KEYS:

        raise HTTPException(
            status_code=400,
            detail=f"sort must be one of {sorted(_STORAGE_SORT_KEYS)}"
        )

    if order not in _NOTEBOOK_SORT_ORDERS:

        raise HTTPException(
            status_code=400,
            detail=f"order must be one of {sorted(_NOTEBOOK_SORT_ORDERS)}"
        )

    if offset < 0:

        raise HTTPException(
            status_code=400,
            detail="offset must be a non-negative integer"
        )

    if limit is not None and limit <= 0:

        raise HTTPException(
            status_code=400,
            detail="limit must be a positive integer"
        )

    upload_root = Path(UPLOAD_DIR)

    notebooks = []
    total_notebook_bytes = 0
    total_version_bytes = 0
    total_version_count = 0

    for entry in sorted(upload_root.iterdir()):

        if not (entry.is_file() and entry.suffix == ".ipynb"):
            continue

        if tag and tag not in _read_notebook_tags(entry.name):
            continue

        if tags_filter is not None:

            notebook_tags_set = set(_read_notebook_tags(entry.name))

            if tags_match == "all":
                if not tags_filter.issubset(notebook_tags_set):
                    continue
            elif not tags_filter & notebook_tags_set:
                continue

        notebook_bytes = entry.stat().st_size

        versions_dir = _notebook_versions_dir(entry.name)

        version_files = (
            [f for f in versions_dir.iterdir() if f.is_file()]
            if versions_dir.is_dir() else []
        )

        version_bytes = sum(f.stat().st_size for f in version_files)
        version_count = len(version_files)

        notebooks.append({
            "filename": entry.name,
            "notebook_bytes": notebook_bytes,
            "version_bytes": version_bytes,
            "version_count": version_count,
            "total_bytes": notebook_bytes + version_bytes,
        })

        total_notebook_bytes += notebook_bytes
        total_version_bytes += version_bytes
        total_version_count += version_count

    sort_field = "filename" if sort == "name" else sort

    notebooks.sort(
        key=lambda entry: entry[sort_field],
        reverse=(order == "desc"),
    )

    notebook_count = len(notebooks)

    paginated_notebooks = (
        notebooks[offset:offset + limit] if limit is not None else notebooks[offset:]
    )

    if format == "csv":

        buffer = io.StringIO()
        writer = csv.writer(buffer)

        writer.writerow([
            "filename", "notebook_bytes", "version_bytes",
            "version_count", "total_bytes",
        ])

        for entry in paginated_notebooks:

            writer.writerow([
                entry["filename"],
                entry["notebook_bytes"],
                entry["version_bytes"],
                entry["version_count"],
                entry["total_bytes"],
            ])

        return StreamingResponse(
            iter([buffer.getvalue()]),
            media_type="text/csv",
            headers={
                "Content-Disposition": 'attachment; filename="notebook_storage.csv"',
            },
        )

    notebooks_remaining = (
        MAX_NOTEBOOKS - _current_notebook_count() if MAX_NOTEBOOKS else None
    )

    # Catalog-wide (via _current_total_storage_bytes(), never narrowed to
    # "tag") the identical way notebooks_remaining above is deliberately
    # computed from _current_notebook_count() rather than this response's
    # own (possibly "tag"-scoped) notebook_count/total_bytes -- so
    # "storage_bytes_remaining" always answers "how much room is actually
    # left against MAX_TOTAL_STORAGE_BYTES", the exact check POST
    # /api/upload's own MAX_TOTAL_STORAGE_BYTES enforcement makes, not a
    # narrower figure a "tag" filter would understate.
    storage_bytes_remaining = (
        MAX_TOTAL_STORAGE_BYTES - _current_total_storage_bytes()
        if MAX_TOTAL_STORAGE_BYTES else None
    )

    return {
        "status": "success",
        "notebooks": paginated_notebooks,
        "notebook_count": notebook_count,
        "limit": limit,
        "offset": offset,
        "total_notebook_bytes": total_notebook_bytes,
        "total_version_bytes": total_version_bytes,
        "total_version_count": total_version_count,
        "total_bytes": total_notebook_bytes + total_version_bytes,
        "max_notebooks": MAX_NOTEBOOKS,
        "notebooks_remaining": notebooks_remaining,
        "max_total_storage_bytes": MAX_TOTAL_STORAGE_BYTES,
        "storage_bytes_remaining": storage_bytes_remaining,
        "free_disk_bytes": _free_disk_bytes(),
        "min_free_disk_bytes": MIN_FREE_DISK_BYTES,
    }


@router.delete("/notebooks")
@_lifecycle_audited("notebook.delete", batch=True)
def delete_all_notebooks(
    confirm: bool = False, tag: str = None, sha256: str = None, dry_run: bool = False,
    modified_after: str = None, modified_before: str = None,
    tags: str = None, tags_match: str = "any",
):
    """Remove every uploaded notebook in UPLOAD_DIR at once.

    GET /api/notebooks and DELETE /api/generated already form a
    "list what's here" / "clear all of it" pair for GENERATED_DIR, but
    UPLOAD_DIR only ever had the single-file DELETE /api/notebooks/{filename}
    -- no bulk equivalent. An operator wanting to reset the uploads
    directory entirely (e.g. before a demo, to reclaim disk space after
    accumulating scratch notebooks, or to clear out everything before a
    fresh batch of uploads) had to call DELETE /api/notebooks/{filename}
    once per file, discovering each name from a separate GET
    /api/notebooks first -- there was no single call that emptied it.

    Unlike DELETE /api/generated (whose target is reproducible build
    output -- recompiling regenerates it), the notebooks here are the only
    copy of a user's original uploaded source on this server, so this
    requires an explicit "?confirm=true" opt-in before it does anything,
    the same explicit-confirmation pattern /api/upload's own "overwrite"
    and /api/deploy's "force"/"push" already use elsewhere in this file
    for actions with real, hard-to-undo consequences -- a plain DELETE
    /api/notebooks with no query string is rejected with 400 rather than
    silently wiping every uploaded notebook.

    Deliberately leaves GENERATED_DIR completely untouched, the same way
    the single-file DELETE /api/notebooks/{filename} already does: the
    compiled app currently running keeps running exactly as before. The
    response's "currently_compiled_notebook_deleted" flag mirrors that
    endpoint's own "was_currently_compiled" flag for the same reason --
    without it, a caller had no way to know this bulk delete had just
    orphaned whatever's currently compiled, short of a separate GET
    /api/notebooks call beforehand to check every entry's
    "currently_compiled" flag itself.

    Only ever removes ".ipynb" files directly inside UPLOAD_DIR -- the
    same set GET /api/notebooks already lists -- so an in-flight upload's
    own hidden ".part" temp file (see _cleanup_stale_upload_temp_files
    above) is never touched by this.

    Also removes each deleted notebook's tags sidecar file, description
    sidecar file, and version history directory, if it has any of them
    (see _tags_sidecar_path, _description_sidecar_path, and
    _notebook_versions_dir above) -- without this, a notebook re-uploaded
    later under the same filename would silently inherit tags or a
    description, or gain "previous versions" to restore, left behind by a
    completely different, previously-deleted notebook that just happened
    to share its name.

    "tag" (optional) scopes deletion to only notebooks currently carrying
    that exact tag, the same exact-match GET /api/notebooks?tag= already
    filters by, and the identical gap "tag" already closes for DELETE
    /api/notebooks/versions, GET /api/notebooks/duplicates, GET
    /api/notebooks/search-content, GET /api/functions, GET
    /api/notebooks/storage, and GET /api/validate-all elsewhere in this
    file. Before this, wiping just a "scratch" set of notebooks (without
    touching every other, differently- or un-tagged notebook) meant a
    separate GET /api/notebooks?tag=scratch to discover their filenames,
    then feeding that list into POST /api/notebooks/delete-batch by hand
    -- this does the identical filter-then-delete in one call, still
    behind the same "?confirm=true" opt-in this endpoint already
    requires regardless of scope. Applied before a notebook is even
    considered for deletion, so an out-of-tag notebook (and its own tags/
    description/version history) is left completely untouched, the same
    "never touched at all" guarantee GET /api/notebooks?tag= already
    gives an out-of-tag entry in its own response. Omitted, every
    notebook is deleted exactly as before "tag" existed.

    "sha256" (optional) scopes deletion to only notebooks whose content
    hashes to that exact value, the same exact-match GET
    /api/notebooks?sha256= and GET /api/notebooks/duplicates?sha256=
    already filter by -- composes with "tag" exactly like those two
    already do (both given: a notebook must match both to be deleted).
    GET /api/notebooks/duplicates' own docstring already notes a
    notebook can be renamed or re-uploaded under a completely different
    filename while keeping the same content, so filename alone can't
    answer "delete every copy of this exact content" -- before this, an
    operator who found a bad or unwanted content hash via GET
    /api/notebooks/duplicates (which reports every filename sharing it)
    had no way to remove all of them in one call the way "tag" already
    lets a caller do for the tag axis, only a separate GET
    /api/notebooks?sha256= to discover their filenames first, then
    feeding that list into POST /api/notebooks/delete-batch by hand.
    Applied before a notebook is even considered for deletion, the
    identical "never touched at all" guarantee "tag" above already
    gives a non-matching entry. Omitted, no notebook is excluded by
    content on this basis, exactly as before "sha256" existed here.

    "modified_after"/"modified_before" (optional, ISO 8601 datetimes, see
    _parse_iso_datetime_query_param) scope the sweep by each notebook's
    own last-modified time, the identical date-range pair GET
    /api/notebooks, GET /api/notebooks/duplicates and GET
    /api/notebooks/export already accept. Before this, "delete every
    notebook I haven't touched since <date>" (the age-based cleanup
    every other retention-style endpoint here already offers, e.g.
    DELETE .../versions' "older_than_days") meant a separate GET
    /api/notebooks?modified_before= to discover the filenames first,
    then feeding that list into POST /api/notebooks/delete-batch by
    hand. Applied before a notebook is even considered for deletion, the
    identical "never touched at all" guarantee "tag"/"sha256" already
    give a non-matching entry; composes with both as an AND. A "modified_after"
    later than "modified_before" is rejected with 400 before anything is
    scanned, so a swapped pair can never silently delete nothing (or
    everything) by accident.

    "tags" (optional, a comma-separated list) plus "tags_match" ("any",
    the default -- an OR, or "all" -- an AND) scope the sweep the way
    "tag" does but across several tags at once, the identical pair GET
    /api/notebooks, GET /api/notebooks/duplicates and GET
    /api/notebooks/storage already accept. Before this, "delete every
    notebook tagged both 'scratch' and 'v1'" (or the 'scratch'-or-'tmp'
    equivalent) could not be expressed here at all -- only one exact
    "tag" -- so an operator had to GET /api/notebooks?tags=... first and
    feed the filenames into POST /api/notebooks/delete-batch by hand.
    Applied before a notebook is considered for deletion, composing with
    "tag"/"sha256"/"modified_*" as an AND; an unrecognized "tags_match"
    is rejected with 400 before anything is scanned or deleted, and a
    request omitting both behaves exactly as before.

    "dry_run" (optional, default false) reports the exact same
    "deleted_filenames"/"currently_compiled_notebook_deleted" a real call
    would, without removing a single file -- the identical preview POST
    /api/notebooks/delete-batch's own "dry_run" already provides for a
    caller-chosen list of notebooks, applied here to this endpoint's own
    catalog-wide (optionally "tag"-scoped) sweep instead. Bypasses the
    "?confirm=true" requirement above entirely: that opt-in exists to
    gate an actual, irreversible deletion, and a dry run never deletes
    anything -- requiring it too would just be friction against the one
    thing "dry_run" exists for, previewing what a real call (with
    "confirm=true") would do before deciding whether to send it at all.
    """

    if not confirm and not dry_run:

        raise HTTPException(
            status_code=400,
            detail=(
                "This deletes every uploaded notebook. Pass "
                '"?confirm=true" to proceed, or "?dry_run=true" to preview '
                "what would be deleted without deleting anything."
            )
        )

    if tags_match not in ("any", "all"):

        raise HTTPException(
            status_code=400,
            detail="tags_match must be 'any' or 'all'"
        )

    tags_filter = (
        {t.strip() for t in tags.split(",") if t.strip()} if tags else None
    )

    modified_after_dt = _parse_iso_datetime_query_param(modified_after, "modified_after")
    modified_before_dt = _parse_iso_datetime_query_param(modified_before, "modified_before")

    if (
        modified_after_dt is not None and modified_before_dt is not None
        and modified_after_dt > modified_before_dt
    ):
        raise HTTPException(
            status_code=400,
            detail="modified_after must not be later than modified_before"
        )

    upload_root = Path(UPLOAD_DIR)

    compiled_path, _, _, _ = _currently_compiled_notebook_metadata()

    deleted_filenames = []
    currently_compiled_notebook_deleted = False

    for entry in sorted(upload_root.iterdir()):

        if not entry.is_file() or entry.suffix != ".ipynb":
            continue

        if tag and tag not in _read_notebook_tags(entry.name):
            continue

        if tags_filter is not None:

            notebook_tags_set = set(_read_notebook_tags(entry.name))

            if tags_match == "all":
                if not tags_filter.issubset(notebook_tags_set):
                    continue
            elif not tags_filter & notebook_tags_set:
                continue

        if sha256 and hash_notebook_file(entry) != sha256:
            continue

        if modified_after_dt is not None or modified_before_dt is not None:

            entry_modified_at = datetime.fromtimestamp(
                entry.stat().st_mtime, tz=timezone.utc
            )

            if modified_after_dt is not None and entry_modified_at < modified_after_dt:
                continue

            if modified_before_dt is not None and entry_modified_at > modified_before_dt:
                continue

        if compiled_path is not None and entry.resolve() == compiled_path:
            currently_compiled_notebook_deleted = True

        if not dry_run:

            os.remove(entry)
            _tags_sidecar_path(entry.name).unlink(missing_ok=True)
            _description_sidecar_path(entry.name).unlink(missing_ok=True)
            _source_url_sidecar_path(entry.name).unlink(missing_ok=True)
            _version_notes_sidecar_path(entry.name).unlink(missing_ok=True)
            shutil.rmtree(_notebook_versions_dir(entry.name), ignore_errors=True)
            _remove_notebook_app(entry.name)
            _remove_companion_files(entry.name)

        deleted_filenames.append(entry.name)

    return {
        "status": "success",
        "dry_run": dry_run,
        "deleted_count": len(deleted_filenames),
        "deleted_filenames": deleted_filenames,
        "currently_compiled_notebook_deleted": currently_compiled_notebook_deleted,
    }


@router.delete("/notebooks/versions")
def prune_all_notebook_versions(
    older_than_days: int = None, tag: str = None, sha256: str = None,
    tags: str = None, tags_match: str = "any",
    saved_after: str = None, saved_before: str = None,
    note_search: str = None, content_search: str = None, regex: bool = False,
    dry_run: bool = False, keep_latest: int = None,
):
    """Permanently discard every notebook's snapshotted versions older
    than "older_than_days" days, across the whole catalog at once,
    without touching any notebook's own current content, tags, or
    currently-compiled status.

    DELETE /api/notebooks/{filename}/versions already clears one
    notebook's *entire* version history in one call, and
    _prune_notebook_versions (above) already trims the oldest snapshots
    automatically once a single notebook accumulates more than
    MAX_NOTEBOOK_VERSIONS -- but neither helps an operator who wants to
    reclaim space from *old* snapshots specifically, across *every*
    notebook, while still keeping each notebook's own recent history
    intact: that meant GET .../versions per notebook to find every
    version_id old enough to discard, then one DELETE
    .../versions/{version_id} call per stale snapshot -- mirroring
    exactly the gap DELETE /api/notebooks/delete-batch already closed for
    deleting several *notebooks* at once, just applied one level down, to
    every notebook's own version history, and age-based rather than
    all-or-nothing the way DELETE /api/notebooks/{filename}/versions is.

    A version's own age is its "saved_at" -- the exact same on-disk
    mtime GET /api/notebooks/{filename}/versions already reports for each
    entry (see list_notebook_versions above) -- so a version reported
    there as, say, "saved 40 days ago" is exactly what "older_than_days":
    30 would catch here; nothing about what counts as a version's age is
    redefined for this endpoint.

    Held per-notebook under the same _version_lock_for
    restore_notebook_version's own snapshot-then-copy sequence already
    uses, for the identical reason: without it, this could delete a
    version file a concurrent restore is mid-snapshot into, or race
    another concurrent prune of the same notebook.

    A notebook with no version history at all, or none old enough to
    prune, simply contributes nothing to "results" -- an empty
    "results" list is still a valid (if uneventful) outcome of a bulk
    operation like this, not an error, the same "nothing to act on is
    still a valid outcome" reasoning DELETE /api/tags/{tag}'s own empty
    "affected_notebooks" already follows.

    "tag" (optional) scopes the prune to only notebooks currently
    carrying that exact tag, the same exact-match GET /api/notebooks?tag=
    already filters by -- an operator wanting to reclaim old snapshots
    from just, say, its "scratch" notebooks (without touching a
    "production" notebook's own older-but-still-wanted history) had no
    way to ask for that short of pruning the entire catalog. Applied
    before a notebook's version directory is ever touched, so an
    out-of-tag notebook's own version history is left untouched and
    never contributes to "results" or total_deleted_count.

    "sha256" (optional) scopes the prune the identical way "tag" does,
    but to only the notebook(s) whose exact *current* content hashes to
    it -- the same exact-content filter GET /api/notebooks?sha256=
    already offers, and DELETE /api/notebooks/delete-batch already
    extends this exact reasoning to for its own bulk deletion: a
    notebook can be renamed or re-uploaded under a different filename
    while keeping the same bytes, and a duplicate-content group found
    via GET /api/notebooks/duplicates commonly carries different tags
    across its own copies, or none at all, so "tag" alone can't scope
    this irreversible, catalog-wide prune to "just these copies" the way
    an operator reclaiming space from one known duplicate-content group
    (without touching any other notebook's own version history, however
    old) would want. Composes with "tag" as an AND, the same composition
    GET /api/notebooks already gives the same two filters together.

    "tags" (optional, a comma-separated list) plus "tags_match" ("any",
    the default -- an OR, or "all" -- an AND) scope the prune the way
    "tag" does but across several tags at once, the identical pair GET
    /api/notebooks, GET /api/notebooks/duplicates, GET
    /api/notebooks/storage, DELETE /api/notebooks, GET
    /api/notebooks/export and POST /api/notebooks/duplicates/resolve
    already accept. Before this, reclaiming old snapshots from "every
    notebook tagged both 'scratch' and 'v1'" (an AND), or the
    'scratch'-or-'tmp' equivalent (an OR), could not be expressed here
    at all -- only one exact "tag" -- so an operator had to GET
    /api/notebooks?tags=... first and prune each matching notebook's
    history one at a time via DELETE
    /api/notebooks/{filename}/versions. Applied before a notebook's
    version directory is even touched, composing with "tag"/"sha256" as
    an AND; an unrecognized "tags_match" is rejected with 400 before a
    single notebook is scanned, and a request omitting both behaves
    exactly as before.

    "saved_after"/"saved_before" (each an optional ISO 8601 datetime,
    parsed/validated by _parse_iso_datetime_query_param exactly like GET
    .../versions' own identically-named pair) further narrow the prune to
    versions whose own "saved_at" falls on or after/on or before the
    given bound, inclusive on both ends -- composing with the mandatory
    "older_than_days" as an AND, the same "purge a specific bounded
    window" gap DELETE /api/deploy/history's own "deployed_after"/
    "deployed_before" already close alongside its own "older_than_days".
    "older_than_days" alone can only ever express a relative, open-ended
    cutoff ("everything before N days ago"); an operator wanting to purge
    old versions across the whole catalog but also bound how far back
    that purge reaches (e.g. "everything older than 30 days, but nothing
    from before this catalog's own migration date") had no way to
    express that second bound at all. A "saved_after" later than
    "saved_before" is rejected with 400, the same way it already is for
    GET .../versions' own identical pair.

    "note_search"/"content_search" (each optional) further narrow the
    prune to only versions whose own note or code matches, the identical
    pair DELETE /api/notebooks/{filename}/versions' own "clear" already
    offers for pruning a *single* notebook's own history by content --
    applied here across the whole catalog at once instead. An operator
    wanting to reclaim space from every notebook's own version older
    than "older_than_days" that also mentions a specific stale
    experiment, or one already noted "safe to discard" (rather than
    every old version regardless of what it actually contains), had no
    way to ask for that catalog-wide -- only a `clear` per notebook,
    after first working out which notebooks even had a matching version
    at all. Composes with "older_than_days"/"tag"/"sha256"/"saved_after"/
    "saved_before" as an AND, the same as every filter here already does
    among themselves; "note_search" reads that notebook's own
    version-notes sidecar once per notebook (never per version), and
    "content_search" parses each still-candidate version's own .ipynb
    content via load_notebook/extract_code_cells, the same way `clear`
    already does -- a version that fails to parse is treated as not
    matching (kept, not deleted), erring on the side of never discarding
    something this can't actually inspect. "regex" (optional, default
    false) treats both as case-insensitive Python regular expressions,
    the same shared toggle `clear`'s own identical pair already uses; an
    invalid pattern is rejected with 400 before a single notebook is
    even scanned.

    "dry_run" (optional, default false) reports the exact same "results"
    a real prune would -- which notebooks are affected, each one's own
    "deleted_version_ids"/"deleted_count" -- without deleting a single
    version file, the identical preview POST
    /api/notebooks/duplicates/resolve's own "dry_run" already provides
    for that endpoint's own irreversible batch deletion. This prune is
    permanent and catalog-wide (age- and, with "tag", category-scoped,
    but with no per-version undo), so an operator wanting to check
    "older_than_days"/"tag" actually catch what they expect -- before any
    version is gone for good -- had no safe way to preview that first
    short of a separate GET .../versions per notebook and working out
    each entry's own age by hand. The top-level response's own "dry_run"
    field echoes back whether this call actually deleted anything.

    "keep_latest" (optional, a positive integer) protects each notebook's
    own N newest versions (the same newest-first order GET
    .../versions lists) from this prune no matter how old they are or
    what else matches. Before this, an age-based prune was blunt for
    exactly the notebooks that most need care: one that hasn't changed
    in months has *only* old versions, so "older_than_days=30" discarded
    its entire history, leaving nothing to restore -- while a busy
    notebook lost only its stale tail. Ranked over the notebook's whole
    history (never just the versions the other filters would otherwise
    select), so "keep_latest=3" always leaves at least the 3 newest
    snapshots on disk; "dry_run" reflects it, and a non-positive value
    is rejected with 400 before anything is scanned. Omitted, nothing is
    protected, exactly as before. The response echoes it back.
    """

    if keep_latest is not None and keep_latest <= 0:

        raise HTTPException(
            status_code=400,
            detail="keep_latest must be a positive integer"
        )

    if older_than_days is None or older_than_days <= 0:

        raise HTTPException(
            status_code=400,
            detail="older_than_days is required and must be a positive integer"
        )

    if tags_match not in ("any", "all"):

        raise HTTPException(
            status_code=400,
            detail="tags_match must be 'any' or 'all'"
        )

    tags_filter = (
        {t.strip() for t in tags.split(",") if t.strip()} if tags else None
    )

    saved_after_dt = _parse_iso_datetime_query_param(saved_after, "saved_after")
    saved_before_dt = _parse_iso_datetime_query_param(saved_before, "saved_before")

    if (
        saved_after_dt is not None and saved_before_dt is not None
        and saved_after_dt > saved_before_dt
    ):
        raise HTTPException(
            status_code=400,
            detail="saved_after must not be later than saved_before"
        )

    if regex:

        note_search_pattern = (
            _compile_search_regex(note_search, "note_search") if note_search else None
        )
        content_search_pattern = (
            _compile_search_regex(content_search, "content_search")
            if content_search else None
        )
        note_search_lower = content_search_lower = None

    else:

        note_search_pattern = content_search_pattern = None
        note_search_lower = note_search.lower() if note_search else None
        content_search_lower = content_search.lower() if content_search else None

    cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)

    upload_root = Path(UPLOAD_DIR)

    results = []
    total_deleted_count = 0

    for entry in sorted(upload_root.iterdir()):

        if not (entry.is_file() and entry.suffix == ".ipynb"):
            continue

        if tag and tag not in _read_notebook_tags(entry.name):
            continue

        if tags_filter is not None:

            notebook_tags_set = set(_read_notebook_tags(entry.name))

            if tags_match == "all":
                if not tags_filter.issubset(notebook_tags_set):
                    continue
            elif not tags_filter & notebook_tags_set:
                continue

        if sha256 and hash_notebook_file(entry) != sha256:
            continue

        versions_dir = _notebook_versions_dir(entry.name)

        if not versions_dir.is_dir():
            continue

        all_notes = (
            _read_all_version_notes(entry.name) if note_search else None
        )

        with _version_lock_for(entry.name):

            deleted_version_ids = []

            # Newest-first by name, the same order GET .../versions
            # lists a notebook's history in, computed over the whole
            # history so "keep_latest" never depends on what the other
            # filters would select.
            protected_version_names = (
                {
                    candidate.name for candidate in sorted(
                        (v for v in versions_dir.iterdir() if v.is_file()),
                        reverse=True,
                    )[:keep_latest]
                }
                if keep_latest is not None else set()
            )

            for version_file in versions_dir.iterdir():

                if not version_file.is_file():
                    continue

                if version_file.name in protected_version_names:
                    continue

                saved_at = datetime.fromtimestamp(
                    version_file.stat().st_mtime, tz=timezone.utc
                )

                if saved_at >= cutoff:
                    continue

                if saved_after_dt is not None and saved_at < saved_after_dt:
                    continue

                if saved_before_dt is not None and saved_at > saved_before_dt:
                    continue

                if note_search:

                    note_text = all_notes.get(version_file.name, "")

                    if note_search_pattern is not None:
                        if not note_search_pattern.search(note_text):
                            continue
                    elif note_search_lower not in note_text.lower():
                        continue

                if content_search:

                    try:
                        version_notebook = load_notebook(str(version_file))

                    except MALFORMED_NOTEBOOK_ERRORS:
                        continue

                    content_matched = False

                    for cell in extract_code_cells(version_notebook):

                        if content_search_pattern is not None:
                            if content_search_pattern.search(cell):
                                content_matched = True
                                break
                        elif content_search_lower in cell.lower():
                            content_matched = True
                            break

                    if not content_matched:
                        continue

                if not dry_run:
                    version_file.unlink()
                    _remove_version_note(entry.name, version_file.name)
                deleted_version_ids.append(version_file.name)

        if deleted_version_ids:

            deleted_version_ids.sort()

            results.append({
                "filename": entry.name,
                "deleted_version_ids": deleted_version_ids,
                "deleted_count": len(deleted_version_ids),
            })
            total_deleted_count += len(deleted_version_ids)

    return {
        "status": "success",
        "dry_run": dry_run,
        "older_than_days": older_than_days,
        "keep_latest": keep_latest,
        "results": results,
        "notebook_count_affected": len(results),
        "total_deleted_count": total_deleted_count,
    }


def _soft_delete_default():
    """Deletion moves notebooks to the trash unless an operator opts out with NOTEBOOK_API_SOFT_DELETE=false."""
    return os.getenv("NOTEBOOK_API_SOFT_DELETE", "").strip().lower() not in {"0", "false", "no", "off"}


def _trash_retention_days():
    try:
        return max(float(os.getenv("NOTEBOOK_API_TRASH_RETENTION_DAYS", "30")), 0.0)
    except ValueError:
        return 30.0


def _trash_root():
    return Path(UPLOAD_DIR) / ".trash"


def _trash_roots():
    return {"uploads": Path(UPLOAD_DIR), "apps": Path(GENERATED_APPS_DIR)}


def _notebook_trash_entries(name):
    """What belongs to the notebook `name`: [(root kind, path relative to that root)]."""
    root = Path(UPLOAD_DIR)
    paths = [
        Path(UPLOAD_DIR) / name, _tags_sidecar_path(name), _description_sidecar_path(name),
        _source_url_sidecar_path(name), _version_notes_sidecar_path(name), _notebook_versions_dir(name),
        _companion_dir(name), _notebook_uid_path(name),
    ]
    entries = [("uploads", Path(os.path.relpath(path, root)).as_posix()) for path in paths]
    return entries + [("apps", _notebook_app_id(name))]


def _trash_count():
    from backend import notebook_trash

    return len(notebook_trash.active_entries(_trash_root()))


def _soft_delete_notebook(file_path, was_compiled):
    from backend import notebook_trash

    name = file_path.name
    try:
        record = notebook_trash.soft_delete(
            _trash_root(), _trash_roots(), _notebook_trash_entries(name),
            {"filename": name, "sha256": hash_notebook_file(str(file_path)), "was_currently_compiled": was_compiled},
            _trash_retention_days(),
        )
    except notebook_trash.TrashError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return {"soft": True, "trash_id": record["trash_id"], "expires_at": record["expires_at"]}


def purge_expired_trash_now():
    """Remove trash entries past their retention window and record one audit entry for the sweep
    (nothing is recorded when nothing expired). Returns the purged ids; never raises."""
    from backend import notebook_trash

    try:
        purged = notebook_trash.purge_expired(_trash_root())
    except OSError as exc:
        logging.getLogger("uvicorn.error").warning("automatic trash purge failed (%s)", type(exc).__name__)
        return []
    if purged:
        _lifecycle_event(None, "notebook.trash_purge", None, "success",
                         {"purged": len(purged), "everything": False, "automatic": True}, "trash")
    return purged


@router.get("/notebooks/trash")
def list_trashed_notebooks():
    """Soft-deleted notebooks still inside their retention window, newest first. Read-only: expired
    entries are hidden here and removed only by POST /api/notebooks/trash/purge (audited)."""
    from backend import notebook_trash

    return {"status": "success", "retention_days": _trash_retention_days(),
            "items": [{k: m[k] for k in ("trash_id", "filename", "deleted_at", "expires_at", "sha256")} for m in notebook_trash.active_entries(_trash_root())]}


@router.post("/notebooks/trash/purge")
@_lifecycle_audited("notebook.trash_purge", resource="trash", name=lambda k, r: None,
                    extra=lambda k, r: {"purged": len((r or {}).get("purged", [])), "everything": bool(k.get("everything"))})
def purge_trashed_notebooks(everything: bool = False):
    """Permanently remove expired trash entries (all of them with ?everything=true)."""
    from backend import notebook_trash

    return {"status": "success", "purged": notebook_trash.purge_expired(_trash_root(), everything=everything)}


@router.post("/notebooks/trash/{trash_id}/restore")
@_lifecycle_audited("notebook.undelete", name=lambda k, r: (r or {}).get("filename") or None,
                    extra=lambda k, r: {"trash_id": k.get("trash_id")})
def restore_trashed_notebook(trash_id: str):
    """Put a soft-deleted notebook back with its versions, data files, sidecars and compiled app.
    409 when its name is taken (or differs from a stored name only by case): nothing is changed."""
    from backend import notebook_trash

    meta = notebook_trash.get_entry(_trash_root(), trash_id)
    if meta is not None and notebook_trash.is_expired(meta):
        meta = None
    if meta is None:
        raise HTTPException(status_code=404, detail="No such trashed notebook (it may have expired)")
    name = meta["filename"]
    with _notebook_lifecycle(name):
        target = resolve_new_notebook_path(name)
        if target.exists():
            raise HTTPException(status_code=409, detail=f"A notebook named {name!r} already exists; rename or delete it first")
        try:
            notebook_trash.restore(_trash_root(), _trash_roots(), trash_id)
        except notebook_trash.TrashError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
    return {"status": "success", "filename": name, "trash_id": trash_id, "sha256": meta.get("sha256")}


@router.delete("/notebooks/{filename}")
@_lifecycle_audited("notebook.delete", name=lambda k, r: k.get("filename"),
                    extra=lambda k, r: {"soft": True, "trash_id": r.get("trash_id")} if isinstance(r, dict) and r.get("soft") else {})
def delete_notebook(
    filename: str, dry_run: bool = False, expected_sha256: str = None, soft: bool = None, permanent: bool = False
):
    """Delete a previously uploaded notebook (and its per-notebook app), excluding a
    compile or rename of the same notebook while it happens."""
    with _notebook_lifecycle(filename):
        return _delete_notebook_locked(
            filename, dry_run, expected_sha256,
            False if permanent else (_soft_delete_default() if soft is None else soft),
        )


def _delete_notebook_locked(filename: str, dry_run: bool = False, expected_sha256: str = None, soft: bool = False):
    """Delete a previously uploaded notebook.

    Reuses resolve_upload_path for the same traversal protection already
    applied to /inspect and /compile's notebook_path -- a filename here
    comes from the URL path, but is exactly as much client input as a
    JSON body field, and must be rejected the same way if it tries to
    escape UPLOAD_DIR.

    The response's "was_currently_compiled" flag says whether the file
    just deleted was the notebook that produced whatever's still running
    in GENERATED_DIR (see the identical currently_compiled check in
    list_notebooks above). Deleting it doesn't touch the already-compiled
    app -- it keeps running exactly as before -- but silently orphans it:
    there's no longer an uploaded notebook a caller could re-inspect,
    diff, or recompile from to confirm what's currently being served.
    Without this, a caller had no way to know that had just happened
    short of a separate GET /api/notebooks call beforehand to check.

    Also removes this notebook's tags sidecar file, description sidecar
    file, version-notes sidecar file (see _version_notes_sidecar_path),
    and version history directory, if it has any of them -- see
    delete_all_notebooks' own identical cleanup above for why any one
    left behind must not silently carry over to a future notebook
    re-uploaded under the same filename.

    "dry_run" (optional, default false) reports the exact same
    "was_currently_compiled" a real delete would, without removing the
    file or any sidecar/version-history alongside it -- the identical
    preview POST /api/notebooks/delete-batch's own "dry_run" already
    provides for deleting several notebooks at once, applied here to
    this endpoint's own single notebook instead.

    "expected_sha256" (optional query parameter), see
    _verify_expected_notebook_sha256 above, rejects the request with 400
    -- deleting nothing -- unless `filename`'s own current content still
    matches. Deletion here is the most permanent action any of this
    file's "act on a notebook purely by name" endpoints can take: unlike
    POST /api/compile/inspect/validate or a preview, which only ever
    *read* stale content, or POST /api/notebooks/{filename}/copy, which
    at worst duplicates it, a delete discards `filename`'s own current
    bytes, tags, description, and entire version history all at once,
    with no undo. A caller who listed notebooks (or a duplicate group),
    noted a specific filename's own sha256 as the one they meant to
    remove, then deleted that filename by name alone had no way to guard
    against a concurrent overwrite (POST /api/upload?overwrite=true, a
    rename onto this filename, ...) landing in between and silently
    deleting different content than the caller had just confirmed --
    exactly the race _verify_expected_notebook_sha256 already closes for
    every other name-based endpoint in this file, just never for the one
    where getting it wrong is least recoverable.
    """

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    _verify_expected_notebook_sha256(file_path, expected_sha256)

    compiled_path, _, _, _ = _currently_compiled_notebook_metadata()

    was_currently_compiled = (
        compiled_path is not None and file_path.resolve() == compiled_path
    )

    trashed = {}

    if not dry_run and soft:

        # Everything that belongs to the notebook moves into the trash together (or nothing does).
        trashed = _soft_delete_notebook(file_path, was_currently_compiled)

    elif not dry_run:

        try:

            os.remove(file_path)
            _tags_sidecar_path(file_path.name).unlink(missing_ok=True)
            _description_sidecar_path(file_path.name).unlink(missing_ok=True)
            _source_url_sidecar_path(file_path.name).unlink(missing_ok=True)
            _version_notes_sidecar_path(file_path.name).unlink(missing_ok=True)
            shutil.rmtree(_notebook_versions_dir(file_path.name), ignore_errors=True)
            _remove_notebook_app(file_path.name)
            _remove_companion_files(file_path.name)

        except Exception as e:

            raise HTTPException(
                status_code=500,
                detail=str(e)
            )

    return {
        "status": "success",
        "dry_run": dry_run,
        "filename": filename,
        "was_currently_compiled": was_currently_compiled,
        **trashed,
    }


@router.post("/notebooks/delete-batch")
@_lifecycle_audited("notebook.delete", batch=True)
def delete_notebooks_batch(data: dict):
    """Delete several notebooks; each is excluded from its own compile and rename while the
    batch runs (see _delete_notebooks_batch_locked for the request fields)."""
    names = data.get("filenames") if isinstance(data, dict) else None
    with _notebook_lifecycle(*(names if isinstance(names, list) else [])):
        return _delete_notebooks_batch_locked(data)


def _delete_notebooks_batch_locked(data: dict):
    """Delete a caller-chosen set of already-uploaded notebooks in one
    call.

    DELETE /api/notebooks/{filename} already deletes one notebook, and
    DELETE /api/notebooks (with "?confirm=true") deletes literally every
    uploaded notebook -- but there was nothing in between: discarding a
    handful of specific notebooks (e.g. everything a preceding GET
    /api/notebooks?search=... turned up as stale scratch work) meant
    calling DELETE /api/notebooks/{filename} once per filename, or reaching
    for DELETE /api/notebooks and losing every *other* uploaded notebook
    along with them.

    Deliberately takes an explicit "filenames" list rather than a
    search/tag filter, the same reasoning POST /api/tags/{tag}/apply's own
    docstring already gives for its identical "filenames" body field: the
    caller already knows exactly which notebooks to remove, typically from
    a preceding GET /api/notebooks?search=... of its own, and an explicit
    list keeps this endpoint's effect fully predictable from its own
    request body alone.

    Reuses the exact per-file "one bad entry doesn't abort the batch"
    contract POST /api/upload/batch and POST /api/tags/{tag}/apply already
    established: each filename is processed independently, and "results"
    reports one {"filename", "status", ...} entry per filename --
    "success" (with that notebook's own "was_currently_compiled" flag, the
    same field DELETE /api/notebooks/{filename} already returns) or
    "error" (with the HTTPException detail that filename's own single-file
    delete would have raised on its own, e.g. a 404 for a filename that
    doesn't exist). The response is always 200 -- the batch request itself
    was handled, even if every filename in it failed -- with
    "succeeded_count"/"failed_count" summarizing "results" the same way
    those two endpoints' own identical fields already do.

    Also removes each successfully-deleted notebook's tags sidecar file,
    description sidecar file, and version history directory, exactly like
    DELETE /api/notebooks/{filename} and DELETE /api/notebooks already do
    -- a notebook re-uploaded later under the same filename must not
    silently inherit any of them left behind by this bulk delete.

    "dry_run" (optional, default false, in the request body) reports the
    exact same "results" a real batch would -- each filename's own
    "success" (with "was_currently_compiled") or "error" (with the same
    detail a real delete would raise, e.g. a 404 for a typo'd filename)
    -- without deleting anything at all, the identical preview POST
    /api/notebooks/duplicates/resolve's and DELETE
    /api/notebooks/versions's own "dry_run" already provide for their own
    irreversible batch operations. A caller building "filenames" from a
    preceding GET /api/notebooks?search=... had no way to confirm that
    list actually matches what they intended -- or catch a typo'd
    filename before it's reported as an error only *after* every other
    filename in the same batch was already deleted for good -- short of
    checking each one against a separate GET /api/notebooks/{filename}
    first. The top-level response's own "dry_run" field echoes back
    whether this call actually deleted anything.
    """

    filenames = data.get("filenames")

    if (
        not isinstance(filenames, list)
        or not filenames
        or not all(isinstance(f, str) for f in filenames)
    ):
        raise HTTPException(
            status_code=400,
            detail="filenames must be a non-empty list of strings"
        )

    _validate_batch_entry_count(filenames, noun="filenames")

    dry_run = bool(data.get("dry_run", False))
    soft = False if data.get("permanent") is True else data.get("soft", _soft_delete_default())

    if not isinstance(soft, bool):

        raise HTTPException(status_code=400, detail="soft must be a boolean")

    compiled_path, _, _, _ = _currently_compiled_notebook_metadata()

    results = []
    succeeded_count = 0
    failed_count = 0

    for filename in filenames:

        try:

            file_path = resolve_upload_path(filename)

            if not file_path.is_file():

                raise HTTPException(
                    status_code=404,
                    detail="Notebook file not found"
                )

            was_currently_compiled = (
                compiled_path is not None and file_path.resolve() == compiled_path
            )

            trashed = {}
            if not dry_run and soft:
                trashed = _soft_delete_notebook(file_path, was_currently_compiled)
            elif not dry_run:
                os.remove(file_path)
                _tags_sidecar_path(file_path.name).unlink(missing_ok=True)
                _description_sidecar_path(file_path.name).unlink(missing_ok=True)
                _source_url_sidecar_path(file_path.name).unlink(missing_ok=True)
                _version_notes_sidecar_path(file_path.name).unlink(missing_ok=True)
                shutil.rmtree(_notebook_versions_dir(file_path.name), ignore_errors=True)
                _remove_notebook_app(file_path.name)
                _remove_companion_files(file_path.name)

            results.append({
                "filename": filename,
                "status": "success",
                "was_currently_compiled": was_currently_compiled,
                **trashed,
            })
            succeeded_count += 1

        except HTTPException as exc:

            results.append({
                "filename": filename,
                "status": "error",
                "detail": exc.detail,
            })
            failed_count += 1

    return {
        "status": "success",
        "dry_run": dry_run,
        "results": results,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
    }


def _if_none_match_satisfied(request: Request, etag_value: str) -> bool:
    """True if `request`'s own "If-None-Match" header already names
    `etag_value` (or "*") -- the standard HTTP conditional-GET signal a
    caller who already has a previous response's own "ETag" sends back
    to ask "has this changed since I last fetched it", so GET
    /api/notebooks/{filename}, GET /api/notebooks/{filename}/versions/
    {version_id}, GET /api/download, and GET /api/generated/{filename}
    can each answer with a bodyless 304 instead of re-sending content a
    caller already has an identical copy of.

    Every one of those endpoints already computes this exact same
    content hash unconditionally, for the "X-Content-SHA256"/
    "X-Bundle-SHA256" response header this project's own content-
    integrity convention already established -- reused here as the ETag
    value itself (RFC 7232's own "strong validator") rather than a
    second, independently-computed value that could disagree with what
    that header already reports for the same bytes. Unlike Starlette's
    own FileResponse, which sets a *weak*, stat-based ETag from mtime +
    size on every response it builds (see set_stat_headers) but never
    itself checks "If-None-Match" against anything at all -- confirmed
    against the installed starlette source: FileResponse.__call__ only
    ever branches on the "Range"/"If-Range" headers, so every one of
    these endpoints re-sent a downloaded notebook/bundle's full body on
    every request before this, even to a caller that already had a
    byte-for-byte identical copy and said so.

    A caller with more than one ETag cached for the same URL (e.g. a
    browser that fetched it under different query params, or simply
    hasn't evicted an old one yet) may send several, comma-separated,
    per RFC 7232 -- matched against any of them, not just the first.
    Each candidate's own optional surrounding quotes and "W/" (weak
    validator) prefix are stripped before comparing -- this project's
    own ETag values are always strong, but a caller echoing one back
    with either doesn't change whether the underlying content actually
    matches, so neither should make an otherwise-matching request miss.
    """
    if_none_match = request.headers.get("if-none-match")

    if not if_none_match:
        return False

    if if_none_match.strip() == "*":
        return True

    for candidate in if_none_match.split(","):

        candidate = candidate.strip()

        if candidate.startswith("W/"):
            candidate = candidate[2:]

        candidate = candidate.strip('"')

        if candidate == etag_value:
            return True

    return False


@router.get("/notebooks/{filename}")
def get_notebook(filename: str, request: Request):
    """Download a previously uploaded notebook's raw content.

    GET /api/notebooks lists what's been uploaded and DELETE removes it,
    but there was previously no way to retrieve a specific notebook's
    actual content again through the API -- a dashboard frontend could
    show a list of uploaded notebooks but never let a user view or
    re-download one, only re-upload a fresh copy from scratch.

    The "X-Content-SHA256" response header reports the exact bytes'
    own sha256 -- the same hash_notebook_file (backend/compiler.py)
    POST /api/upload's own response, GET /api/notebooks?sha256=, and GET
    /api/notebooks/duplicates already compute for identical content --
    so a caller downloading a notebook to verify its integrity (a CI
    pipeline, a backup script, or a plain `download`-then-verify
    workflow) can confirm it in this one request instead of a second,
    redundant GET /api/notebooks/{filename}/info call just to read a
    hash this endpoint already has the bytes in hand to compute anyway.
    The identical "avoid a second round trip for a fact already
    computed while serving the file" reasoning GET /api/download's own
    "X-Notebook-Changed-Since-Compile" header already established.

    Also now sent as a real "ETag" header (quoted, per RFC 7232), and
    honored right back via "If-None-Match" -- see
    _if_none_match_satisfied's own docstring for why this endpoint
    previously always re-sent the full notebook regardless of whether a
    caller already had an identical copy. A caller re-polling this
    endpoint (a sync tool, a CI step re-checking before acting) that
    already has the current content gets a bodyless 304 instead of the
    same bytes all over again.
    """

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    content_sha256 = hash_notebook_file(file_path)

    if _if_none_match_satisfied(request, content_sha256):

        return Response(
            status_code=304,
            headers={
                "ETag": f'"{content_sha256}"',
                "X-Content-SHA256": content_sha256,
                "Cache-Control": "no-cache",
            },
        )

    return FileResponse(
        path=file_path,
        media_type="application/x-ipynb+json",
        filename=filename,
        headers={
            "X-Content-SHA256": content_sha256,
            "ETag": f'"{content_sha256}"',
            "Cache-Control": "no-cache",
        },
    )


@router.get("/notebooks/{filename}/files")
def list_notebook_companion_files(filename: str):
    """The data and model files stored with a notebook (imported from a zip alongside it)."""
    file_path = resolve_upload_path(filename)
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Notebook not found")
    files = _list_companion_files(file_path.name)
    return {"status": "success", "filename": file_path.name, "files": files, "total_count": len(files),
            "total_bytes": sum(f["bytes"] for f in files)}


@router.get("/notebooks/{filename}/info")
def get_notebook_info(filename: str):
    """Return one previously uploaded notebook's own metadata -- the
    exact entry GET /api/notebooks' own "notebooks" list already returns
    for it (filename, size_bytes, modified_at, currently_compiled, tags,
    and, only when it's the currently-compiled notebook,
    notebook_changed_since_compile/compiled_at) -- without fetching or
    filtering the entire list just to find one notebook's own record.

    GET /api/notebooks/{filename} already exists, but returns the
    notebook's raw *content* (a file download), not its metadata -- the
    same distinction GET /api/notebooks/{filename}/tags already draws
    for tags specifically. A caller wanting to know, say, whether one
    particular notebook is the one currently backing GENERATED_DIR (and
    whether it's since drifted from that compile) had to fetch every
    uploaded notebook via an unfiltered GET /api/notebooks and search the
    response for a matching "filename" itself -- wasteful, and requiring
    the exact same "search" trick GET /api/notebooks/{filename}/tags'
    own docstring already rejected for a single notebook's tags, applied
    here for its metadata as a whole instead.

    Reuses _notebook_metadata_entry -- the same helper list_notebooks
    itself now calls -- so this can never drift from what the identical
    notebook's own entry in that list already reports.

    Always includes "sha256" -- unlike GET /api/notebooks' own opt-in
    "checksums" (a bulk listing, where hashing every matching notebook is
    real work most callers don't need), this endpoint already only ever
    hashes the one notebook it's already reading, the same "a single-item
    fetch can afford what a bulk one can't" reasoning GET
    /api/notebooks/{filename}'s own unconditional "X-Content-SHA256"
    header already follows.
    """

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    compiled_path, compiled_sha256, compiled_at, compiled_version_id = (
        _currently_compiled_notebook_metadata()
    )

    return {
        "status": "success",
        **_notebook_metadata_entry(
            file_path, compiled_path, compiled_sha256, compiled_at, compiled_version_id,
            checksums=True,
        ),
    }


@router.post("/notebooks/info-batch")
def get_notebooks_info_batch(data: dict):
    """Return several previously uploaded notebooks' own metadata --
    each the exact entry GET /api/notebooks/{filename}/info already
    returns for it -- in one call.

    GET /api/notebooks/{filename}/info already avoids fetching or
    filtering the *entire* catalog just to find one notebook's own
    record, but a caller that already has a specific *set* of filenames
    in hand -- e.g. from a preceding GET /api/functions or GET
    /api/notebooks/search-content match, or GET /api/notebooks/duplicates'
    own "filenames" for one group -- had no way to fetch all of their
    metadata in one round trip either: it was back to one GET
    .../{filename}/info call per name, or falling back to the same
    unfiltered GET /api/notebooks that single-notebook endpoint's own
    docstring already calls wasteful for exactly one name.

    Deliberately takes an explicit "filenames" list rather than a
    search/tag filter, the same reasoning POST /api/tags/{tag}/apply's
    own docstring already gives for its identical "filenames" body field:
    the caller already knows exactly which notebooks it wants, and an
    explicit list keeps this endpoint's own result fully predictable from
    its own request body alone.

    Reuses the exact per-file "one bad entry doesn't abort the batch"
    contract POST /api/upload/batch and POST /api/tags/{tag}/apply already
    established: each filename is looked up independently, and "results"
    reports one {"filename", "status", ...} entry per filename --
    "success" (with that notebook's own full metadata entry, from the
    same _notebook_metadata_entry helper GET /api/notebooks and GET
    /api/notebooks/{filename}/info themselves already share, so this can
    never drift from either) or "error" (a 404-equivalent detail for a
    filename that doesn't exist). The response is always 200 -- the batch
    request itself was handled, even if every filename in it failed --
    with "succeeded_count"/"failed_count" summarizing "results" the same
    way those two endpoints' own identical fields already do.

    Every successful entry also always includes "sha256", the same way
    GET /api/notebooks/{filename}/info's own identical field always does
    now -- see that endpoint's own docstring for why a bounded, explicit
    fetch like this one (unlike GET /api/notebooks' own opt-in
    "checksums" for an unbounded catalog scan) can afford to hash
    unconditionally.
    """

    filenames = data.get("filenames")

    if (
        not isinstance(filenames, list)
        or not filenames
        or not all(isinstance(f, str) for f in filenames)
    ):
        raise HTTPException(
            status_code=400,
            detail="filenames must be a non-empty list of strings"
        )

    _validate_batch_entry_count(filenames, noun="filenames")

    compiled_path, compiled_sha256, compiled_at, compiled_version_id = (
        _currently_compiled_notebook_metadata()
    )

    results = []
    succeeded_count = 0
    failed_count = 0

    for filename in filenames:

        try:

            file_path = resolve_upload_path(filename)

            if not file_path.is_file():

                raise HTTPException(
                    status_code=404,
                    detail="Notebook file not found"
                )

            results.append({
                "status": "success",
                **_notebook_metadata_entry(
                    file_path, compiled_path, compiled_sha256, compiled_at,
                    compiled_version_id, checksums=True,
                ),
            })
            succeeded_count += 1

        except HTTPException as exc:

            results.append({
                "filename": filename,
                "status": "error",
                "detail": exc.detail,
            })
            failed_count += 1

    return {
        "status": "success",
        "results": results,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
    }


# Serializes rename_notebook's own check-then-write critical section per
# *destination* filename within UPLOAD_DIR -- see _rename_lock_for's own
# docstring below for why this exists. A plain threading.Lock, not an
# asyncio.Lock like upload_notebook's own _upload_lock_for (routes/
# upload.py): rename_notebook is a plain `def`, not `async def` (see
# test_blocking_endpoints_are_declared_as_plain_def_not_async_def), so
# FastAPI runs concurrent calls to it in its worker threadpool -- genuine
# OS-thread parallelism, not single-event-loop cooperative scheduling --
# and an asyncio.Lock's `acquire()` isn't safe to call from a plain,
# non-async function running outside any event loop at all.
_rename_locks_by_filename = {}


def _rename_lock_for(filename: str) -> threading.Lock:
    """threading.Lock scoped to a single *destination* filename within
    UPLOAD_DIR, created lazily and kept for the lifetime of this process.

    Without this, two concurrent PATCH /api/notebooks/{filename} requests
    renaming two different notebooks to the same new_filename raced this
    endpoint's own check-then-write sequence -- confirmed exploitable,
    reproduced directly: two threads renaming two different existing
    notebooks to the same brand-new destination filename, fired against a
    live server in a tight loop, produced two 200s (no 409 from either)
    in 19 of 20 trials -- far more reliably than the identical class of
    bug in upload_notebook (see _upload_lock_for above), precisely
    because this endpoint's genuine OS-thread parallelism (see this
    variable's own comment above) makes the two requests' interleaving
    far less timing-sensitive than upload_notebook's single-event-loop
    cooperative scheduling. Worse still, this endpoint had no re-check at
    all immediately before its own os.replace() -- unlike upload_notebook,
    which at least re-checked right before its swap (closing the
    *sequential* case, if not the concurrent one) -- so this collision was
    even easier to hit than upload's was before its own fix: one rename
    silently clobbers the other's just-renamed file, and *both* callers
    see "status": "success", directly contradicting this endpoint's own
    explicit contract (see rename_notebook's own docstring: renaming onto
    an existing filename is supposed to be rejected with 409 unless the
    caller opts in via "overwrite": true).

    Scoped per destination filename, not a single global lock: two
    concurrent renames landing on two *different* destination filenames
    -- the overwhelmingly common case -- must stay fully concurrent; only
    genuinely colliding renames need to serialize at all.

    Never removed once created -- same deliberately simple tradeoff
    _upload_lock_for's own docstring already explains for the identical
    pattern there.
    """
    return _rename_locks_by_filename.setdefault(filename, threading.Lock())


@router.patch("/notebooks/{filename}")
@_lifecycle_audited("notebook.rename", name=lambda k, r: (r or {}).get("new_filename") or k.get("filename"), extra=lambda k, r: {"from": k.get("filename"), "to": (r or {}).get("new_filename")})
def rename_notebook(filename: str, data: dict):
    """Rename a previously uploaded notebook in place, keeping its bytes
    untouched.

    Before this, the only way to change an uploaded notebook's name was to
    download it, delete it, and re-upload it under the new name -- and
    doing that to the notebook currently backing GENERATED_DIR silently
    broke every "currently_compiled"/staleness check this dashboard makes
    (see _currently_compiled_notebook_metadata above): the delete step
    left .compile_metadata.json's "source_notebook" pointing at a path
    that no longer existed, so GET /api/notebooks would report
    "currently_compiled": false for every uploaded notebook afterward,
    with none of them any longer identifiable as the one that actually
    produced what's still running in GENERATED_DIR.

    Renaming in place (os.replace, same directory) avoids that entirely:
    it's the same file, so its content hash never changes, and -- if it
    *was* the currently-compiled notebook --
    update_compile_metadata_source_notebook (backend/compiler.py) keeps
    .compile_metadata.json's "source_notebook" pointing at wherever it now
    lives, so "currently_compiled" keeps tracking it correctly under its
    new name instead of going dark.

    Same explicit-overwrite opt-in as /api/upload's own reupload
    collision: renaming onto an existing filename is rejected with 409
    unless the caller passes "overwrite": true -- held for the whole
    check-then-write sequence by _rename_lock_for (see its own docstring
    for the concurrent collision this closes, keyed by destination
    filename).

    A notebook's tags (see PUT /api/notebooks/{filename}/tags) and its
    description (see PUT /api/notebooks/{filename}/description) both move
    along with it: without this, a rename would silently orphan the old
    filename's sidecar file(s) (never read again -- nothing looks up
    tags or a description by a name that no longer exists) while the
    notebook's new name read back as untagged/undescribed. If "overwrite":
    true replaces an existing destination notebook, that destination's
    own previous tags and description are discarded along with the rest
    of the file it belonged to, rather than left to be silently inherited
    by the just-renamed notebook.

    A notebook's version history (see PUT /api/upload?overwrite=true and
    GET/POST /api/notebooks/{filename}/versions[/{version_id}[/restore]])
    moves along with it for the identical reason -- otherwise a rename
    would silently strand a notebook's own undo history under a filename
    nothing points at anymore, while its new name reads back as never
    having been overwritten at all. The same overwrite semantics apply:
    the destination's own previous version history, if any, is discarded
    rather than merged with the just-renamed notebook's.

    "dry_run" (optional, default false) reports the exact same
    "new_filename"/"was_currently_compiled" a real rename would,
    including the 409 a same-name collision without "overwrite": true
    would raise, without moving the file or any sidecar/version-history
    alongside it -- _rename_notebook_to's own "dry_run" already provides
    this for POST /api/notebooks/rename-batch's own per-entry preview;
    this was the one caller of that helper that never actually passed it
    through.
    """

    old_path = resolve_upload_path(filename)

    if not old_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    overwrite = bool(data.get("overwrite", False))
    dry_run = bool(data.get("dry_run", False))

    result = _rename_notebook_to(
        old_path, data.get("new_filename"), overwrite, dry_run=dry_run
    )

    return {
        "status": "success",
        "dry_run": dry_run,
        "filename": filename,
        "new_filename": result["new_filename"],
        "was_currently_compiled": result["was_currently_compiled"],
        "generated_app_removed": result.get("generated_app_removed", False),
    }


def _rename_notebook_to(old_path: Path, new_filename, overwrite: bool, dry_run: bool = False) -> dict:
    """Rename `old_path` to `new_filename`, excluding compiles and deletes of both names."""
    with _notebook_lifecycle(old_path.name, new_filename):
        return _rename_notebook_to_locked(old_path, new_filename, overwrite, dry_run)


def _rename_notebook_to_locked(old_path: Path, new_filename, overwrite: bool, dry_run: bool = False) -> dict:
    """Rename `old_path` (an already-verified existing notebook file) to
    `new_filename` within UPLOAD_DIR, applying the exact same validation,
    overwrite semantics, sidecar/version-history moves, and
    compile-metadata update rename_notebook's own docstring above
    documents.

    Factored out of rename_notebook so POST /api/notebooks/rename-batch
    (below) can reuse it once per entry instead of a second, inevitably-
    drifting copy of this logic -- the identical split
    _copy_notebook_to already establishes between copy_notebook and POST
    /api/notebooks/{filename}/copy-batch/POST /api/notebooks/copy-batch.
    rename_notebook itself now just calls this once, unchanged behavior
    for its own single-destination caller except that a request combining
    a missing source *and* an invalid new_filename now reports the 404
    (checked by rename_notebook before calling this) rather than the 400
    this raises -- the identical, not otherwise observable tradeoff
    _copy_notebook_to's own docstring already accepts for the same
    reason: no caller depends on which of two independently-wrong things
    about the same request gets reported first.

    Raises the identical HTTPException rename_notebook always raised for
    each failure mode. rename_notebooks_batch instead catches that
    HTTPException per entry, so one bad entry in a batch doesn't abort
    every other rename. Returns {"new_filename", "was_currently_compiled"}
    on success -- including the "renaming onto its own current name" no-op,
    where "was_currently_compiled" is always False since nothing moved.

    `dry_run` (default False) runs every check above -- including the
    destination collision check and the "was this the currently-compiled
    notebook" read, still held under _rename_lock_for so a dry-run
    preview can't itself race a real concurrent rename -- without
    actually calling os.replace or moving any sidecar/version-history
    file, the same "report what a real batch would do without doing it"
    preview _copy_notebook_to's own "dry_run" already provides for a
    copy.
    """

    if not isinstance(new_filename, str) or not new_filename:

        raise HTTPException(
            status_code=400,
            detail="new_filename is required"
        )

    if not new_filename.endswith(".ipynb"):

        raise HTTPException(
            status_code=400,
            detail="new_filename must be a .ipynb notebook"
        )

    new_path = resolve_new_notebook_path(new_filename, exclude=old_path)

    if new_path == old_path:

        # Renaming a notebook to its own current name is a no-op --
        # nothing moved, so there's nothing for the metadata update below
        # to do either, and it must not be rejected by the collision check
        # below (the destination "already exists" precisely because it's
        # the same file). No locking needed either: nothing is written.
        return {
            "new_filename": new_filename,
            "was_currently_compiled": False,
        }

    with _rename_lock_for(new_path.name):

        if new_path.exists() and not overwrite:

            raise HTTPException(
                status_code=409,
                detail=(
                    f"A notebook named '{new_filename}' already exists. "
                    'Pass "overwrite": true to replace it.'
                )
            )

        compiled_path, _, _, _ = _currently_compiled_notebook_metadata()

        was_currently_compiled = (
            compiled_path is not None and old_path.resolve() == compiled_path
        )

        if dry_run:
            return {
                "new_filename": new_filename,
                "was_currently_compiled": was_currently_compiled,
            }

        try:

            os.replace(old_path, new_path)

        except OSError as e:

            raise HTTPException(
                status_code=500,
                detail=str(e)
            )

        old_tags_path = _tags_sidecar_path(old_path.name)
        new_tags_path = _tags_sidecar_path(new_path.name)

        if old_tags_path.is_file():
            os.replace(old_tags_path, new_tags_path)
        else:
            new_tags_path.unlink(missing_ok=True)

        old_description_path = _description_sidecar_path(old_path.name)
        new_description_path = _description_sidecar_path(new_path.name)

        if old_description_path.is_file():
            os.replace(old_description_path, new_description_path)
        else:
            new_description_path.unlink(missing_ok=True)

        old_source_url_path = _source_url_sidecar_path(old_path.name)
        new_source_url_path = _source_url_sidecar_path(new_path.name)

        if old_source_url_path.is_file():
            os.replace(old_source_url_path, new_source_url_path)
        else:
            new_source_url_path.unlink(missing_ok=True)

        # A version's own note (see PUT .../versions/{version_id}/note) is
        # keyed by version_id, and version_id itself never changes across
        # a rename -- so this moves along with the rest of a notebook's
        # version-history metadata for the exact same reason the versions
        # directory itself does just below: without this, a rename would
        # silently strand every note this notebook's versions carry under
        # a filename nothing points at anymore, while its new name reads
        # back as never having had any at all.
        old_version_notes_path = _version_notes_sidecar_path(old_path.name)
        new_version_notes_path = _version_notes_sidecar_path(new_path.name)

        if old_version_notes_path.is_file():
            os.replace(old_version_notes_path, new_version_notes_path)
        else:
            new_version_notes_path.unlink(missing_ok=True)

        old_versions_dir = _notebook_versions_dir(old_path.name)
        new_versions_dir = _notebook_versions_dir(new_path.name)

        if new_versions_dir.exists():
            shutil.rmtree(new_versions_dir)

        if old_versions_dir.is_dir():
            shutil.move(str(old_versions_dir), str(new_versions_dir))

        # A compiled app embeds its own directory name as its package, so it
        # cannot simply be moved: the old one is removed and the renamed
        # notebook is recompiled (POST /api/compile) to get a fresh app.
        generated_app_removed = _remove_notebook_app(old_path.name)

        # The companion files follow the notebook to its new name.
        _remove_companion_files(new_path.name)
        if _companion_dir(old_path.name).is_dir():
            shutil.move(str(_companion_dir(old_path.name)), str(_companion_dir(new_path.name)))

        if was_currently_compiled:

            # Held for the same reason every other read/write of
            # .compile_metadata.json already does (see COMPILE_LOCK in
            # backend/compiler.py): without it, a concurrent POST
            # /api/compile racing this rename could write a fresh
            # .compile_metadata.json for an unrelated notebook and have
            # this call immediately clobber it with the just-renamed path
            # instead.
            with COMPILE_LOCK:

                update_compile_metadata_source_notebook(
                    GENERATED_DIR, str(new_path.resolve())
                )

        return {
            "new_filename": new_filename,
            "was_currently_compiled": was_currently_compiled,
            "generated_app_removed": generated_app_removed,
        }


@router.post("/notebooks/rename-batch")
@_lifecycle_audited("notebook.rename", batch=True)
def rename_notebooks_batch(data: dict):
    """Rename a caller-chosen set of *different* notebooks in one call,
    each to its own new filename.

    PATCH /api/notebooks/{filename} already renames one notebook at a
    time -- exactly right for that, but reorganizing several unrelated
    notebooks' own names at once (e.g. applying a new naming convention
    across a batch of them, or undoing a bulk mis-name) meant one PATCH
    call per notebook, with no way to submit the whole plan in a single
    request -- the identical gap POST /api/notebooks/tags-batch, POST
    /api/notebooks/description-batch, POST /api/notebooks/copy-batch, and
    POST /api/notebooks/versions/restore-batch already closed for
    replacing several different notebooks' own tags/description/content/
    version at once.

    Takes "entries", a list of {"filename", "new_filename"} objects (with
    an optional per-entry "overwrite", default false) -- the same
    {"filename", ...} shape those endpoints already establish, each entry
    carrying its own independent destination and, since one entry's
    destination may already exist while another's doesn't, its own
    independent "overwrite" too.

    Reuses _rename_notebook_to (above) -- the exact same validation,
    overwrite semantics, sidecar/version-history moves, and
    compile-metadata update every other rename path here already goes
    through -- once per entry, so a notebook renamed this way is
    indistinguishable from one renamed individually. One bad entry (an
    unknown source filename, an invalid new_filename, or a same-name
    collision without that entry's own "overwrite": true) doesn't abort
    the rest of the batch; "results" reports one {"filename",
    "new_filename", "status", ...} entry per input entry -- "success"
    (with that entry's own "was_currently_compiled") or "error" (the
    identical HTTPException detail a standalone PATCH call would have
    raised for that same entry). The response is always 200 -- the batch
    request itself was handled, even if every entry in it failed -- with
    "succeeded_count"/"failed_count" summarizing "results" the same way
    every other batch endpoint here already does.

    Two entries renaming two different source notebooks onto the same
    destination are each handled independently and safely (still
    serialized by _rename_lock_for, keyed by destination filename, the
    identical concurrent-collision protection PATCH
    /api/notebooks/{filename} itself already relies on) -- whichever
    entry's own rename runs second simply sees the first's result as an
    existing destination, and is rejected with the same 409 (or replaces
    it, given its own "overwrite": true) a standalone second PATCH call
    would have gotten.

    "dry_run" (optional, default false, applies to every entry alike)
    reports the exact same per-entry "results" a real batch would --
    including each entry's own "was_currently_compiled" and the 409 a
    same-name collision without that entry's own "overwrite": true would
    raise -- without renaming a single notebook, the identical preview
    POST /api/notebooks/copy-batch's own "dry_run" already provides for
    copying several notebooks at once.
    """

    entries = data.get("entries")

    if not isinstance(entries, list) or not entries:

        raise HTTPException(
            status_code=400,
            detail="entries must be a non-empty list of objects"
        )

    _validate_batch_entry_count(entries)

    for entry in entries:

        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("filename"), str)
            or not isinstance(entry.get("new_filename"), str)
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    "each entry must be an object with a string "
                    "'filename' and a string 'new_filename'"
                )
            )

    dry_run = bool(data.get("dry_run", False))

    results = []
    succeeded_count = 0
    failed_count = 0

    for entry in entries:

        filename = entry["filename"]
        new_filename = entry["new_filename"]
        overwrite = bool(entry.get("overwrite", False))

        try:

            old_path = resolve_upload_path(filename)

            if not old_path.is_file():

                raise HTTPException(
                    status_code=404,
                    detail="Notebook file not found"
                )

            result = _rename_notebook_to(old_path, new_filename, overwrite, dry_run=dry_run)

            results.append({
                "filename": filename,
                "new_filename": result["new_filename"],
                "status": "success",
                "was_currently_compiled": result["was_currently_compiled"],
                "generated_app_removed": result.get("generated_app_removed", False),
            })
            succeeded_count += 1

        except HTTPException as exc:

            results.append({
                "filename": filename,
                "new_filename": new_filename,
                "status": "error",
                "detail": exc.detail,
            })
            failed_count += 1

    return {
        "status": "success",
        "dry_run": dry_run,
        "results": results,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
    }


@router.post("/notebooks/{filename}/copy")
def copy_notebook(filename: str, data: dict):
    """Duplicate a previously uploaded notebook under a new filename,
    leaving the source notebook (and whatever it currently backs in
    GENERATED_DIR) completely untouched.

    Before this, the only way to get an independent, editable variant of
    an uploaded notebook -- e.g. to try a risky change without touching a
    known-good "production" copy, or to start a new notebook from an
    existing one as a template -- was to download it and re-upload it
    under a new name by hand. PATCH /api/notebooks/{filename} (rename)
    doesn't help here: it moves the one notebook it operates on, it
    doesn't leave a second copy behind.

    Same "new_filename ends in .ipynb"/"reject a same-named collision
    unless 'overwrite': true is passed" validation as rename_notebook
    above, and reuses its own _rename_lock_for for the identical
    destination-filename check-then-write race that closes -- copying
    onto a destination is exactly the same kind of check-then-write as
    renaming onto one, just via shutil.copy2 instead of os.replace, and
    with the source left behind afterward instead of gone.

    Unlike a rename, copying `filename` onto itself is never a
    meaningful no-op -- there's no "new" copy to speak of -- so it's
    rejected with 400 rather than silently succeeding.

    A notebook's tags (see PUT /api/notebooks/{filename}/tags) and its
    description (see PUT /api/notebooks/{filename}/description) are both
    copied along with it by default: they describe the notebook's
    *content* (e.g. "production", "v2", "quarterly churn model"), and the
    copy starts out as an identical copy of that content, so inheriting
    them is more useful than the copy silently reading back as
    untagged/undescribed. Optional "tags" (a list of strings, validated
    the same way PUT /api/notebooks/{filename}/tags' own "tags" already
    is) and "description" (validated the same way PUT
    /api/notebooks/{filename}/description's own already is) override
    that inheritance instead -- e.g. copying a "production" notebook into
    a scratch variant that shouldn't carry the "production" tag along,
    without a separate PUT .../tags round trip immediately after this
    call succeeds. Its version history (see GET/POST
    /api/notebooks/{filename}/versions[/{version_id}[/restore]]) is
    deliberately NOT copied, though -- that history belongs to
    `filename`'s own past overwrites, not to content in the abstract, and
    the new copy has no overwrites of its own yet to have a history of.
    If "overwrite": true replaces an existing destination notebook, that
    destination's own previous tags, description, and version history are
    discarded along with the rest of the file it belonged to, the same
    overwrite semantics rename_notebook already applies.

    "source_url" (the URL a notebook was originally imported from, if
    any -- see POST /api/notebooks/import-url) is always inherited too,
    unconditionally: unlike tags/description, there's no "override"
    concept for it here, since a copy's own bytes are byte-identical to
    the source's, so wherever those bytes originally came from is
    exactly as true of the copy.

    Never touches .compile_metadata.json: the source notebook's own
    identity (and whatever it currently backs in GENERATED_DIR, if
    anything) doesn't change at all just because a copy of it now exists
    elsewhere. If "overwrite": true happens to replace the notebook
    currently backing GENERATED_DIR with a copy of a *different*
    notebook's content, GET /api/notebooks' own existing
    "notebook_changed_since_compile" staleness check (a content-hash
    comparison, not an identity one) already reports that correctly with
    no special-casing needed here -- the same way it already reports
    staleness for a currently-compiled notebook edited via POST
    /api/upload?overwrite=true.

    "dry_run" (optional, default false) reports the exact same
    "new_filename" a real copy would, including the 409 a same-name
    collision without "overwrite": true would raise, without copying a
    single byte -- _copy_notebook_to's own "dry_run" already provides
    this for POST /api/notebooks/{filename}/copy-batch's own per-
    destination preview; this was the one caller of that helper that
    never actually passed it through.

    "expected_sha256" (optional), see _verify_expected_notebook_sha256
    above, rejects the request with 400 before copying a single byte if
    `filename`'s own current content doesn't match -- the identical
    concurrent-overwrite guard POST /api/compile, /api/inspect, /api/
    validate, and every preview endpoint in this file already give a
    caller acting on a notebook purely by name. Without it, a caller that
    listed notebooks (or a duplicate group), noted a specific filename's
    own sha256, then copied that filename by name alone had no way to
    guard against a concurrent overwrite (POST /api/upload
    ?overwrite=true, a rename onto this filename, ...) landing in
    between -- the copy would silently duplicate whatever content now
    sits under that name instead, with no error at all, even though this
    endpoint's own docstring already promises "leaving the source
    notebook ... completely untouched" -- untouched, but not necessarily
    the content the caller thought it was.
    """

    overwrite = bool(data.get("overwrite", False))
    dry_run = bool(data.get("dry_run", False))

    tags = data.get("tags")
    normalized_tags = _validate_and_normalize_tags(tags) if tags is not None else None

    description = data.get("description")
    normalized_description = (
        _validate_and_normalize_description(description)
        if description is not None else None
    )

    expected_sha256 = data.get("expected_sha256")

    if expected_sha256 is not None and not isinstance(expected_sha256, str):

        raise HTTPException(
            status_code=400,
            detail="expected_sha256 must be a string"
        )

    source_path = resolve_upload_path(filename)

    if not source_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    _verify_expected_notebook_sha256(source_path, expected_sha256)

    new_filename = _copy_notebook_to(
        source_path, data.get("new_filename"), overwrite, dry_run=dry_run,
        tags=normalized_tags, description=normalized_description,
    )

    return {
        "status": "success",
        "dry_run": dry_run,
        "filename": filename,
        "new_filename": new_filename,
    }


def _copy_notebook_to(
    source_path: Path, new_filename, overwrite: bool, dry_run: bool = False,
    tags=None, description=None,
) -> str:
    """Copy `source_path` (an already-verified existing notebook file) to
    `new_filename` within UPLOAD_DIR, applying the exact same validation,
    overwrite semantics, and tag inheritance copy_notebook's own
    docstring above documents.

    `tags`/`description` (each optional, already validated/normalized by
    the caller -- see _validate_and_normalize_tags/
    _validate_and_normalize_description) override the source's own tags/
    description on the new copy instead of inheriting them, when given.
    None (the default, for every caller before this) means "inherit from
    source", preserving the previous unconditional-inheritance behavior
    exactly.

    Factored out of copy_notebook so POST
    /api/notebooks/{filename}/copy-batch (below) can reuse it once per
    destination instead of a second, inevitably-drifting copy of this
    logic -- copy_notebook itself now just calls this once, unchanged
    behavior for its own single-destination caller except that a request
    combining a missing source *and* an invalid new_filename now reports
    the 404 (checked by copy_notebook before calling this) rather than
    the 400 this raises -- not otherwise observable, since no caller
    depends on which of two independently-wrong things about the same
    request gets reported first.

    Raises the identical HTTPException copy_notebook always raised for
    each failure mode. copy_notebook_batch instead catches that
    HTTPException per destination, so one bad destination in a batch
    doesn't abort every other copy. Returns the validated new_filename on
    success.

    `dry_run` (default False) runs every check above -- including the
    "does the destination already exist" collision check, still held
    under _rename_lock_for so a dry-run preview can't itself race a real
    concurrent copy -- without actually calling shutil.copy2 or writing
    anything, the same "report what a real batch would do without doing
    it" preview POST /api/notebooks/{filename}/versions/delete-batch's
    own "dry_run" already provides one level down from here.

    Also enforces MAX_NOTEBOOKS (for a brand-new destination filename)
    and MAX_TOTAL_STORAGE_BYTES (always, since a copy duplicates
    `source_path`'s own bytes onto disk a second time regardless of
    whether the destination is new or an overwrite) -- the identical two
    catalog-wide caps _save_uploaded_notebook already enforces for a real
    upload. Confirmed exploitable before this: neither cap was ever
    checked here at all, so an operator relying on either
    NOTEBOOK_API_MAX_NOTEBOOKS or NOTEBOOK_API_MAX_TOTAL_STORAGE_BYTES to
    bound the catalog had both silently bypassed by copying an existing
    notebook under a new filename instead of uploading one -- an
    operation this function's own docstring above already compares
    directly to "download it and re-upload it under a new name by hand",
    which *would* have been caught by either cap. Checked here (both
    checks apply to POST /api/notebooks/{filename}/copy-batch and POST
    /api/notebooks/copy-batch too, which call this function once per
    destination) rather than once per caller, for the identical reason
    every other check in this function already lives here instead of
    duplicated across its three call sites.
    """

    if not isinstance(new_filename, str) or not new_filename:

        raise HTTPException(
            status_code=400,
            detail="new_filename is required"
        )

    if not new_filename.endswith(".ipynb"):

        raise HTTPException(
            status_code=400,
            detail="new_filename must be a .ipynb notebook"
        )

    dest_path = resolve_new_notebook_path(new_filename)

    if dest_path == source_path:

        raise HTTPException(
            status_code=400,
            detail="new_filename must be different from filename"
        )

    with _rename_lock_for(dest_path.name):

        if dest_path.exists() and not overwrite:

            raise HTTPException(
                status_code=409,
                detail=(
                    f"A notebook named '{new_filename}' already exists. "
                    'Pass "overwrite": true to replace it.'
                )
            )

        if (
            MAX_NOTEBOOKS
            and not dest_path.exists()
            and _current_notebook_count() >= MAX_NOTEBOOKS
        ):

            raise HTTPException(
                status_code=400,
                detail=(
                    f"This dashboard already has the maximum of "
                    f"{MAX_NOTEBOOKS} notebook(s) allowed "
                    "(NOTEBOOK_API_MAX_NOTEBOOKS) -- delete an existing "
                    "one first, or overwrite one instead of adding a new "
                    "one."
                )
            )

        if (
            MAX_TOTAL_STORAGE_BYTES
            and _current_total_storage_bytes() + source_path.stat().st_size
            > MAX_TOTAL_STORAGE_BYTES
        ):

            raise HTTPException(
                status_code=413,
                detail=(
                    f"This copy would exceed the maximum total storage of "
                    f"{MAX_TOTAL_STORAGE_BYTES} bytes "
                    "(NOTEBOOK_API_MAX_TOTAL_STORAGE_BYTES) -- delete or "
                    "prune some existing notebooks/versions first."
                )
            )

        if dry_run:
            return new_filename

        try:

            shutil.copy2(source_path, dest_path)

        except OSError as e:

            raise HTTPException(
                status_code=500,
                detail=str(e)
            )

        dest_versions_dir = _notebook_versions_dir(dest_path.name)

        if dest_versions_dir.exists():
            shutil.rmtree(dest_versions_dir)

        # A copy starts with its own copy of the source's companion files (never shared).
        _remove_companion_files(dest_path.name)
        if _companion_dir(source_path.name).is_dir():
            shutil.copytree(_companion_dir(source_path.name), _companion_dir(dest_path.name), symlinks=False)

        _write_notebook_tags(
            dest_path.name,
            tags if tags is not None else _read_notebook_tags(source_path.name),
        )
        _write_notebook_description(
            dest_path.name,
            description if description is not None
            else _read_notebook_description(source_path.name),
        )
        # Unlike tags/description above, there's no "override" concept
        # for source_url in a copy request -- a copy's own bytes are
        # byte-identical to its source's (shutil.copy2 just above), so
        # wherever the source's own content originally came from is
        # exactly as true of the copy, unconditionally inherited.
        _write_notebook_source_url(
            dest_path.name, _read_notebook_source_url(source_path.name)
        )

    return new_filename


@router.post("/notebooks/{filename}/copy-batch")
def copy_notebook_batch(filename: str, data: dict):
    """Duplicate a previously uploaded notebook under several new
    filenames in one call, leaving the source notebook (and whatever it
    currently backs in GENERATED_DIR) completely untouched.

    POST /api/notebooks/{filename}/copy already duplicates a notebook
    under one new name -- exactly right for that, but seeding several
    variants from the same known-good template at once (e.g. a handful
    of per-customer demo notebooks from one template, or a batch of
    named starting points for a workshop) meant calling it once per
    desired name, each a separate round trip. Unlike POST
    /api/notebooks/delete-batch, POST /api/tags/{tag}/apply, and POST
    /api/notebooks/info-batch -- each of which fan a request out across
    several *source* notebooks named in its own "filenames" list -- this
    is the mirror shape: one fixed source (`filename`, from the URL path,
    same as the single-destination POST /api/notebooks/{filename}/copy
    already uses) fanned out across several *destinations* named in
    "new_filenames" instead.

    Reuses _copy_notebook_to (above) -- the exact same validation,
    overwrite semantics, and tag inheritance the single-destination
    POST /api/notebooks/{filename}/copy itself now calls too -- once per
    destination, so a notebook copied this way is indistinguishable from
    one copied individually. Follows the identical per-entry "one bad
    entry doesn't abort the batch" contract those three endpoints already
    established: each destination is attempted independently, and
    "results" reports one {"new_filename", "status", ...} entry per
    destination -- "success" or "error" (the HTTPException detail that
    destination's own single-copy call would have raised on its own,
    e.g. 409 for a same-name collision without "overwrite": true). The
    response is always 200 -- the batch request itself was handled, even
    if every destination in it failed -- with "succeeded_count"/
    "failed_count" summarizing "results" the same way those endpoints'
    own identical fields already do.

    "overwrite" applies uniformly to every destination, the same single
    flag POST /api/notebooks/{filename}/copy itself takes -- there's no
    per-destination override. "tags"/"description" (optional, each
    validated the same way POST /api/notebooks/{filename}/copy's own
    identical fields already are) apply uniformly too, the same "one
    shared value across every destination" reasoning "overwrite" already
    follows here -- overriding the default inheritance from `filename`
    for every destination alike, since they all come from the same
    single source.

    "dry_run" (optional, default false) reports the exact same per-
    destination "results" a real batch would -- each destination's own
    "success" or "error" (including the 409 a same-name collision without
    "overwrite": true would raise) -- without copying a single byte, the
    identical preview POST /api/notebooks/{filename}/versions/delete-batch's
    own "dry_run" already provides for deleting several versions at once.

    "expected_sha256" (optional) is the identical concurrent-overwrite
    guard POST /api/notebooks/{filename}/copy's own singular counterpart
    already applies to `filename`'s own current content before copying
    it -- checked once, against the one shared source every destination
    here copies from, the same "one shared value across every
    destination" reasoning "overwrite"/"tags"/"description" above
    already follow. Before this, a caller that verified `filename`'s own
    sha256 before fanning it out to several destinations at once had no
    way to guard against a concurrent overwrite of the *source* landing
    in between and being silently duplicated into every destination
    instead of the content actually checked -- even though the single-
    destination endpoint this fans out from already closed that exact
    race. Rejects the whole request with 400 -- copying nothing -- if
    `filename`'s current content doesn't match, checked once before any
    destination is even attempted, not per destination (there is only
    one source to check here).
    """

    new_filenames = data.get("new_filenames")

    if (
        not isinstance(new_filenames, list)
        or not new_filenames
        or not all(isinstance(f, str) for f in new_filenames)
    ):
        raise HTTPException(
            status_code=400,
            detail="new_filenames must be a non-empty list of strings"
        )

    _validate_batch_entry_count(new_filenames, noun="new_filenames")

    overwrite = bool(data.get("overwrite", False))
    dry_run = bool(data.get("dry_run", False))

    tags = data.get("tags")
    normalized_tags = _validate_and_normalize_tags(tags) if tags is not None else None

    description = data.get("description")
    normalized_description = (
        _validate_and_normalize_description(description)
        if description is not None else None
    )

    expected_sha256 = data.get("expected_sha256")

    if expected_sha256 is not None and not isinstance(expected_sha256, str):

        raise HTTPException(
            status_code=400,
            detail="expected_sha256 must be a string"
        )

    source_path = resolve_upload_path(filename)

    if not source_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    _verify_expected_notebook_sha256(source_path, expected_sha256)

    results = []
    succeeded_count = 0
    failed_count = 0

    for new_filename in new_filenames:

        try:

            _copy_notebook_to(
                source_path, new_filename, overwrite, dry_run=dry_run,
                tags=normalized_tags, description=normalized_description,
            )

            results.append({
                "new_filename": new_filename,
                "status": "success",
            })
            succeeded_count += 1

        except HTTPException as exc:

            results.append({
                "new_filename": new_filename,
                "status": "error",
                "detail": exc.detail,
            })
            failed_count += 1

    return {
        "status": "success",
        "dry_run": dry_run,
        "filename": filename,
        "results": results,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
    }


@router.post("/notebooks/copy-batch")
def copy_notebooks_batch(data: dict):
    """Duplicate a caller-chosen set of *different* notebooks in one call,
    each into its own new filename, leaving every source notebook (and
    whatever it currently backs in GENERATED_DIR) completely untouched.

    POST /api/notebooks/{filename}/copy-batch's own docstring already
    names the shape it deliberately doesn't cover: it fans one *fixed*
    source out across several destinations, "the mirror shape" of POST
    /api/notebooks/delete-batch, POST /api/tags/{tag}/apply, and POST
    /api/notebooks/info-batch, which each fan out across several
    *sources* instead. That mirror shape -- several different source
    notebooks, each copied to its own independent destination, in one
    call -- was still missing here: seeding several unrelated new
    notebooks each from its own distinct existing template (e.g. cloning
    a handful of notebooks into a new project all at once) meant one
    POST .../copy call per source, with no way to submit the whole plan
    in a single request. This closes it, the same way POST
    /api/notebooks/tags-batch, POST /api/notebooks/description-batch, and
    POST /api/notebooks/versions/restore-batch already closed the
    identical "several different notebooks, each its own independent
    value" gap for replacing several notebooks' own tags/description/
    version at once.

    Takes "entries", a list of {"filename", "new_filename"} objects (with
    an optional per-entry "overwrite", default false, and optional
    per-entry "tags"/"description") -- the same {"filename", ...} shape
    those three endpoints already establish, plus its own "overwrite"/
    "tags"/"description" here since, unlike POST
    /api/notebooks/{filename}/copy-batch's single shared source and
    single shared "overwrite"/"tags"/"description" applied to every
    destination alike, each entry here names its own independent source
    *and* destination, so whether that one destination may already
    exist -- and what it should be tagged/described as -- is its own
    entry's own business, not a batch-wide setting. Each entry's own
    "tags"/"description" is validated the same way POST
    /api/notebooks/{filename}/copy's own identical fields already are,
    with an invalid one reported as that entry's own "error" result
    rather than aborting the rest of the batch, the same "one bad entry"
    contract every other per-entry field here already follows.

    Reuses _copy_notebook_to (above) -- the exact same validation,
    overwrite semantics, and tag/description inheritance every other
    copy path here already goes through -- once per entry, so a notebook
    copied this way is indistinguishable from one copied individually.
    One bad entry (an unknown source filename, an invalid new_filename,
    or a same-name collision without that entry's own "overwrite": true)
    doesn't abort the rest of the batch; "results" reports one
    {"filename", "new_filename", "status", ...} entry per input entry --
    "success" or "error" (the identical HTTPException detail a standalone
    POST .../copy call would have raised for that same entry). The
    response is always 200 -- the batch request itself was handled, even
    if every entry in it failed -- with "succeeded_count"/"failed_count"
    summarizing "results" the same way every other batch endpoint here
    already does.

    "dry_run" (optional, default false, applies to every entry alike)
    reports the exact same per-entry "results" a real batch would --
    including the 409 an entry's own same-name collision without its own
    "overwrite": true would raise -- without copying a single byte, the
    identical preview POST /api/notebooks/{filename}/copy-batch's own
    "dry_run" already provides one level up from here.

    Each entry's own optional "expected_sha256" is the identical
    concurrent-overwrite guard POST /api/notebooks/{filename}/copy's own
    singular counterpart already applies to its own source -- checked
    against that entry's own "filename", since each entry here names its
    own independent source (unlike POST /api/notebooks/{filename}/copy-
    batch's single shared source, which checks it once for the whole
    batch instead). A mismatch fails only that one entry's own "error"
    result, with the identical 400 detail a standalone POST .../copy call
    would have raised, rather than aborting the rest of the batch.
    """

    entries = data.get("entries")

    if not isinstance(entries, list) or not entries:

        raise HTTPException(
            status_code=400,
            detail="entries must be a non-empty list of objects"
        )

    _validate_batch_entry_count(entries)

    for entry in entries:

        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("filename"), str)
            or not isinstance(entry.get("new_filename"), str)
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    "each entry must be an object with a string "
                    "'filename' and a string 'new_filename'"
                )
            )

    dry_run = bool(data.get("dry_run", False))

    results = []
    succeeded_count = 0
    failed_count = 0

    for entry in entries:

        filename = entry["filename"]
        new_filename = entry["new_filename"]
        overwrite = bool(entry.get("overwrite", False))

        try:

            entry_tags = entry.get("tags")
            normalized_entry_tags = (
                _validate_and_normalize_tags(entry_tags)
                if entry_tags is not None else None
            )

            entry_description = entry.get("description")
            normalized_entry_description = (
                _validate_and_normalize_description(entry_description)
                if entry_description is not None else None
            )

            source_path = resolve_upload_path(filename)

            if not source_path.is_file():

                raise HTTPException(
                    status_code=404,
                    detail="Notebook file not found"
                )

            entry_expected_sha256 = entry.get("expected_sha256")

            if entry_expected_sha256 is not None and not isinstance(entry_expected_sha256, str):

                raise HTTPException(
                    status_code=400,
                    detail="expected_sha256 must be a string"
                )

            _verify_expected_notebook_sha256(source_path, entry_expected_sha256)

            _copy_notebook_to(
                source_path, new_filename, overwrite, dry_run=dry_run,
                tags=normalized_entry_tags, description=normalized_entry_description,
            )

            results.append({
                "filename": filename,
                "new_filename": new_filename,
                "status": "success",
            })
            succeeded_count += 1

        except HTTPException as exc:

            results.append({
                "filename": filename,
                "new_filename": new_filename,
                "status": "error",
                "detail": exc.detail,
            })
            failed_count += 1

    return {
        "status": "success",
        "dry_run": dry_run,
        "results": results,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
    }


@router.get("/notebooks/{filename}/tags")
def get_notebook_tags(filename: str):
    """Return the tags currently recorded for a previously uploaded
    notebook.

    GET /api/notebooks already lists every notebook's "tags" field
    alongside its other metadata, but had no equivalent for a single
    notebook without re-fetching (and re-filtering) the entire list --
    the same gap GET /api/notebooks/{filename} already closes for a
    notebook's raw content, just for its tags instead.
    """

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    return {
        "status": "success",
        "filename": filename,
        "tags": _read_notebook_tags(file_path.name),
    }


@router.put("/notebooks/{filename}/tags")
def set_notebook_tags(filename: str, data: dict):
    """Replace the full set of tags recorded for a previously uploaded
    notebook.

    Before this, there was no way to categorize or group uploaded
    notebooks at all beyond their filename -- GET /api/notebooks' own
    "search" only ever matches a substring of it. A dashboard with many
    uploaded notebooks (production ones, scratch experiments, notebooks
    for a specific project, ...) had no way to label and later filter by
    that beyond renaming files to encode it, which collides with
    filenames already being how a notebook's own identity is tracked
    elsewhere in this file (currently_compiled, .compile_metadata.json's
    "source_notebook", ...).

    A PUT, not a PATCH that adds/removes individual tags: this always
    replaces the notebook's entire tag set with "tags" from the request
    body, the simplest contract for a caller to reason about ("this is
    now the complete list") without needing separate add/remove
    endpoints. Pass an empty list to clear every tag.

    "tags" must be a list of non-empty, non-whitespace-only strings (see
    _validate_and_normalize_tags), each at most _MAX_TAG_LENGTH
    characters, with at most _MAX_TAGS_PER_NOTEBOOK distinct tags in
    total -- an invalid "tags" value is rejected with 400, the same way
    /api/deploy's own "tag" (a Docker image tag, an unrelated concept)
    and "platform" fields already are elsewhere in this file for a
    non-string value.

    "dry_run" (optional, default false) reports the exact same
    validated, normalized "tags" a real call would, without replacing
    the notebook's own recorded tags -- the identical preview POST
    /api/notebooks/tags-batch's own "dry_run" already provides for
    replacing several notebooks' tags at once, applied here to this
    endpoint's own single notebook instead. Useful for the same reason
    it's useful there: this is a full replace that silently discards
    whatever tags the notebook already had, and there was previously no
    way to check what a call would validate/normalize "tags" down to
    without actually overwriting the notebook's existing set first.

    "expected_sha256" (optional), see _verify_expected_notebook_sha256
    above, rejects the request with 400 -- replacing nothing -- unless
    `filename`'s own current content still matches, checked before
    "tags" is even validated. The same concurrent-overwrite guard POST
    /api/compile, /api/inspect, /api/validate, and POST
    /api/notebooks/{filename}/copy already give a caller acting on a
    notebook purely by name -- this is a full replace acting on
    `filename` by name alone exactly like those do, so a caller who
    decided on a new "tags" value based on a notebook's own current
    content (e.g. tagging it "large" past some size threshold) had no
    way to guard against a concurrent overwrite (POST /api/upload
    ?overwrite=true, a restore, ...) landing in between and having its
    tags silently applied to content other than what was actually
    checked.
    """

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    expected_sha256 = data.get("expected_sha256")

    if expected_sha256 is not None and not isinstance(expected_sha256, str):

        raise HTTPException(
            status_code=400,
            detail="expected_sha256 must be a string"
        )

    _verify_expected_notebook_sha256(file_path, expected_sha256)

    tags = _validate_and_normalize_tags(data.get("tags", []))

    dry_run = bool(data.get("dry_run", False))

    if not dry_run:
        _write_notebook_tags(file_path.name, tags)

    return {
        "status": "success",
        "dry_run": dry_run,
        "filename": filename,
        "tags": tags,
    }


@router.post("/notebooks/tags-batch")
def set_notebook_tags_batch(data: dict):
    """Replace the full tag set for a caller-chosen set of already-
    uploaded notebooks in one call, each notebook getting its own
    explicit tags.

    PUT /api/notebooks/{filename}/tags already replaces one notebook's
    entire tag set at a time, and POST /api/tags/{tag}/apply/POST
    /api/tags/{tag}/remove already add or remove a single *shared* tag
    across several notebooks at once -- but neither helps a caller
    re-establishing a whole tagging scheme across many notebooks in one
    pass (e.g. importing a filename->tags mapping from an external
    source, or restoring a previously exported one), where each notebook
    needs its *own*, potentially completely different, tag set replaced
    all at once. Before this, that meant one PUT
    /api/notebooks/{filename}/tags call per notebook -- no way to submit
    the whole mapping in a single request.

    Takes "entries", a list of {"filename", "tags"} objects rather than
    the single shared "tag" POST /api/tags/{tag}/apply/remove take, or the
    single shared "filenames" POST /api/notebooks/delete-batch and POST
    /api/notebooks/info-batch take -- each entry here carries its own
    independent value, the same shape restore/replace-many-different-
    things-at-once operations need that a single shared value/filter
    can't express.

    "entries" itself (a non-empty list, each element an object with a
    string "filename") is validated once, up front, as a 400 covering the
    whole request -- a malformed *shape* is this request's own fault, not
    any one entry's. Each entry's own "tags", though, is validated
    independently via _validate_and_normalize_tags (the exact same
    per-tag rules PUT .../tags already enforces) as part of that entry's
    own per-entry result, since -- unlike POST /api/tags/{tag}/apply's
    single shared tag string -- a bad "tags" value here belongs to
    exactly the one entry that supplied it, not the batch as a whole.
    Reuses the identical per-entry "one bad entry doesn't abort the
    batch" contract those endpoints already established: "results"
    reports one {"filename", "status", ...} entry per input entry --
    "success" (with that notebook's resulting tag set) or "error" (a 404
    for an unknown filename, or the same 400 a bad "tags" value alone
    would raise through PUT .../tags directly).

    "dry_run" (optional, default false) reports the exact same per-entry
    "results" a real batch would -- each entry's own validated,
    normalized "tags" on success, or the identical "error" a real write
    would raise -- without replacing a single notebook's own tags, the
    same preview POST /api/notebooks/copy-batch's own "dry_run" already
    provides for a batch that, like this one, silently discards an
    existing value (there, a destination's previous tags/description/
    version history on "overwrite": true; here, every entry's own
    previous tag set unconditionally) if a caller gets an entry wrong.

    Each entry's own optional "expected_sha256" is the identical
    concurrent-overwrite guard PUT .../tags' own singular counterpart
    just gained -- checked against that entry's own "filename", since
    each entry here names its own independent notebook. A mismatch fails
    only that one entry's own "error" result, with the identical 400
    detail a standalone PUT .../tags call would have raised, rather than
    aborting the rest of the batch.
    """

    entries = data.get("entries")

    if not isinstance(entries, list) or not entries:

        raise HTTPException(
            status_code=400,
            detail="entries must be a non-empty list of objects"
        )

    _validate_batch_entry_count(entries)

    for entry in entries:

        if not isinstance(entry, dict) or not isinstance(entry.get("filename"), str):

            raise HTTPException(
                status_code=400,
                detail="each entry must be an object with a string 'filename'"
            )

    dry_run = bool(data.get("dry_run", False))

    results = []
    succeeded_count = 0
    failed_count = 0

    for entry in entries:

        filename = entry["filename"]

        try:

            file_path = resolve_upload_path(filename)

            if not file_path.is_file():

                raise HTTPException(
                    status_code=404,
                    detail="Notebook file not found"
                )

            entry_expected_sha256 = entry.get("expected_sha256")

            if entry_expected_sha256 is not None and not isinstance(entry_expected_sha256, str):

                raise HTTPException(
                    status_code=400,
                    detail="expected_sha256 must be a string"
                )

            _verify_expected_notebook_sha256(file_path, entry_expected_sha256)

            tags = _validate_and_normalize_tags(entry.get("tags", []))

            if not dry_run:
                _write_notebook_tags(file_path.name, tags)

            results.append({
                "filename": filename,
                "status": "success",
                "tags": tags,
            })
            succeeded_count += 1

        except HTTPException as exc:

            results.append({
                "filename": filename,
                "status": "error",
                "detail": exc.detail,
            })
            failed_count += 1

    return {
        "status": "success",
        "dry_run": dry_run,
        "results": results,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
    }


@router.get("/notebooks/{filename}/description")
def get_notebook_description(filename: str):
    """Return the freeform description currently recorded for a
    previously uploaded notebook, or "" if it has none.

    Tags (GET/PUT .../tags, just above) are good for categorizing and
    filtering a catalog of notebooks -- "production", "v2" -- but say
    nothing about *why* a given notebook exists, what it's for, or
    whether it's still needed. Before this, the only place that context
    could live was the notebook's own filename or its cells' own markdown
    -- neither of which is visible from GET /api/notebooks or any other
    listing endpoint without downloading and opening the notebook itself.
    """

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    return {
        "status": "success",
        "filename": filename,
        "description": _read_notebook_description(file_path.name),
    }


@router.put("/notebooks/{filename}/description")
def set_notebook_description(filename: str, data: dict):
    """Replace the freeform description recorded for a previously
    uploaded notebook.

    A PUT, not a PATCH that appends to or edits existing text: this
    always replaces the notebook's entire description with "description"
    from the request body, the same full-replace contract PUT
    .../tags already establishes for a notebook's tags, for the identical
    reason -- the simplest contract for a caller to reason about ("this
    is now the complete description") without a separate append/clear
    endpoint. Pass "" (or omit "description" entirely) to clear it.

    "description" must be a string, at most _MAX_DESCRIPTION_LENGTH
    characters after stripping leading/trailing whitespace -- an invalid
    value is rejected with 400, the same way PUT .../tags' own "tags"
    field already is for a non-list value.

    "dry_run" (optional, default false) reports the exact same
    validated, normalized "description" a real call would, without
    replacing the notebook's own recorded description -- the identical
    preview POST /api/notebooks/description-batch's own "dry_run"
    already provides for replacing several notebooks' descriptions at
    once, applied here to this endpoint's own single notebook instead,
    the same reasoning PUT .../tags' own "dry_run" now provides there
    too.
    """

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    description = _validate_and_normalize_description(data.get("description", ""))

    dry_run = bool(data.get("dry_run", False))

    if not dry_run:
        _write_notebook_description(file_path.name, description)

    return {
        "status": "success",
        "dry_run": dry_run,
        "filename": filename,
        "description": description,
    }


@router.post("/notebooks/description-batch")
def set_notebook_description_batch(data: dict):
    """Replace the description for a caller-chosen set of already-
    uploaded notebooks in one call, each notebook getting its own
    explicit description.

    PUT /api/notebooks/{filename}/description already replaces one
    notebook's description at a time, and POST /api/notebooks/tags-batch
    already does the analogous "several notebooks, each its own value"
    replacement for tags -- but there was no equivalent for descriptions,
    so re-establishing descriptions across many notebooks at once (e.g.
    importing a filename->description mapping from an external source, or
    restoring a previously exported one) meant one PUT .../description
    call per notebook.

    Takes "entries", a list of {"filename", "description"} objects, the
    identical shape POST /api/notebooks/tags-batch takes for the same
    reason: each entry here carries its own independent value, unlike the
    single shared "tag" POST /api/tags/{tag}/apply/remove take.

    "entries" itself (a non-empty list, each element an object with a
    string "filename") is validated once, up front, as a 400 covering the
    whole request. Each entry's own "description", though, is validated
    independently -- must be a string, at most _MAX_DESCRIPTION_LENGTH
    characters after stripping -- as part of that entry's own per-entry
    result, since a bad "description" value here belongs to exactly the
    one entry that supplied it, not the batch as a whole. Reuses the
    identical per-entry "one bad entry doesn't abort the batch" contract
    POST /api/notebooks/tags-batch already established: "results" reports
    one {"filename", "status", ...} entry per input entry -- "success"
    (with that notebook's resulting description) or "error" (a 404 for an
    unknown filename, or the same 400 a bad "description" value alone
    would raise through PUT .../description directly). Omitting
    "description" from an entry clears it, the same default PUT
    .../description itself already applies.

    "dry_run" (optional, default false) reports the exact same per-entry
    "results" a real batch would -- each entry's own validated,
    normalized "description" on success, or the identical "error" a real
    write would raise -- without replacing a single notebook's own
    description, the same preview POST /api/notebooks/tags-batch's own
    "dry_run" already provides for its own identical
    replace-every-entry-unconditionally batch.
    """

    entries = data.get("entries")

    if not isinstance(entries, list) or not entries:

        raise HTTPException(
            status_code=400,
            detail="entries must be a non-empty list of objects"
        )

    _validate_batch_entry_count(entries)

    for entry in entries:

        if not isinstance(entry, dict) or not isinstance(entry.get("filename"), str):

            raise HTTPException(
                status_code=400,
                detail="each entry must be an object with a string 'filename'"
            )

    dry_run = bool(data.get("dry_run", False))

    results = []
    succeeded_count = 0
    failed_count = 0

    for entry in entries:

        filename = entry["filename"]

        try:

            file_path = resolve_upload_path(filename)

            if not file_path.is_file():

                raise HTTPException(
                    status_code=404,
                    detail="Notebook file not found"
                )

            description = _validate_and_normalize_description(
                entry.get("description", "")
            )

            if not dry_run:
                _write_notebook_description(file_path.name, description)

            results.append({
                "filename": filename,
                "status": "success",
                "description": description,
            })
            succeeded_count += 1

        except HTTPException as exc:

            results.append({
                "filename": filename,
                "status": "error",
                "detail": exc.detail,
            })
            failed_count += 1

    return {
        "status": "success",
        "dry_run": dry_run,
        "results": results,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
    }


@router.get("/notebooks/{filename}/versions")
def list_notebook_versions(
    filename: str, limit: int = None, offset: int = 0, format: str = "json",
    saved_after: str = None, saved_before: str = None, checksums: bool = False,
    notes: bool = False, note_search: str = None, content_search: str = None,
    companions: bool = False,
    regex: bool = False, sort: str = "saved", order: str = "desc",
):
    """List a previously uploaded notebook's snapshotted previous
    versions, newest first.

    Every overwrite of `filename` (POST /api/upload?overwrite=true) now
    snapshots the content it's about to replace (see
    _snapshot_current_notebook_version above) rather than destroying it
    outright -- but before this endpoint, there was no way to see what had
    actually been captured, or with what version_id to pass to GET/POST
    below.

    "limit"/"offset" page the returned "versions" the identical way GET
    /api/notebooks' own "limit"/"offset" already page the notebook
    catalog: before this, a notebook whose own NOTEBOOK_API_MAX_VERSIONS_PER_NOTEBOOK
    (MAX_NOTEBOOK_VERSIONS above) had been raised well past its default
    always returned every one of its snapshots in a single response, with
    no way for a caller -- e.g. a dashboard frontend rendering one page of
    "versions list" at a time -- to fetch only a slice of an otherwise
    long-lived notebook's own history. "offset" (default 0) skips this
    many of the newest-first entries before "limit" is applied; a
    negative "offset" is rejected with 400, the same way GET
    /api/notebooks' own negative "offset" already is. "limit" (optional)
    caps how many entries follow; omitted, every remaining version after
    "offset" is returned exactly as before. "total_count" reports how many
    versions exist in total (before "offset"/"limit" are applied), so a
    caller can tell whether it has reached the end of a notebook's own
    history without a separate, unpaginated request.

    "format" (optional, default "json") returns "csv" instead -- the same
    "csv"/"json" choice every catalog-wide report in this file already
    offers, just applied here to one notebook's own version history.
    Applies to the exact same already-paginated "versions" the "json"
    response would return, so "limit"/"offset" compose with "format"
    identically. Column order is "version_id,size_bytes,saved_at", every
    field each "versions" entry already carries. An unrecognized "format"
    is rejected with 400 before "filename" is even resolved.

    "saved_after"/"saved_before" (each an optional ISO 8601 datetime,
    parsed/validated by _parse_iso_datetime_query_param exactly like GET
    /api/notebooks' own "modified_after"/"modified_before") narrow
    "versions" to snapshots whose own "saved_at" falls on or after/before
    the given bound -- inclusive on both ends, the identical semantics
    those query params already give the notebook catalog. Before this, a
    caller wanting only the versions saved within some window (e.g.
    "everything captured during last night's bad deploy, to restore or
    export just those") had to fetch every snapshot and filter
    client-side. Both compose with "limit"/"offset"/"format": "total_count"
    reports how many versions match "saved_after"/"saved_before" before
    "limit"/"offset" are applied, and CSV export reflects the same
    filtered, paginated set the JSON response would return. A
    "saved_after" later than "saved_before" is rejected with 400, the
    same way GET /api/notebooks already rejects that combination for
    "modified_after"/"modified_before".

    "checksums" (optional, default false) additionally pairs each
    "versions" entry with its own "sha256" -- the same hash_notebook_file
    (backend/compiler.py) GET /api/generated's own "checksums" already
    computes for a compiled output file, just applied here to one of a
    notebook's past snapshots instead. Before this, telling two version
    snapshots apart by content (e.g. spotting a redundant overwrite that
    produced byte-identical content, or verifying a specific historical
    version against a known-good hash before POST .../restore-ing it)
    meant downloading each snapshot individually and hashing it locally
    -- N+1 requests for what this field now answers in the one already-
    paginated `versions list` call. Applies to the exact same paginated
    "versions" every other field here already reflects, so it composes
    with "limit"/"offset"/"saved_after"/"saved_before" identically; CSV
    export gains a matching "sha256" column only when "checksums" is
    given, so a plain `format=csv` request's own column set is unchanged
    from before this existed. Off by default -- hashing every snapshot is
    real work this endpoint's existing listing never needed, most callers
    don't need either.

    "notes" (optional, default false) additionally pairs each "versions"
    entry with its own "note" -- whatever a caller last set via PUT
    .../versions/{version_id}/note (see _read_version_note), "" for a
    version that's never had one. Before this endpoint had a "notes"
    field at all, telling one snapshot apart from another beyond its bare
    "version_id"/"saved_at" (e.g. "which of these five is the one I
    labeled 'before the refactor'") meant either remembering version_ids
    by heart or issuing one GET .../note per entry -- the identical N+1
    round trip "checksums" above already closes for a version's own
    content hash, just for its note instead. Applies to the exact same
    paginated "versions" every other field here already reflects, so it
    composes with "limit"/"offset"/"saved_after"/"saved_before"/
    "checksums" identically; CSV export gains a matching "note" column
    only when "notes" is given, so a plain `format=csv` request's own
    column set is unchanged from before this existed. Off by default --
    reading a notebook's whole version-notes sidecar file is real work
    this endpoint's existing listing never needed, most callers don't
    need either.

    "note_search" (optional) narrows "versions" to only snapshots whose
    own note contains this text, case-insensitively -- a version with no
    note at all ("" -- the same default "notes" above already reports)
    never matches a non-empty "note_search", the same way an untagged
    notebook already never matches GET /api/notebooks' own "tag". Before
    this, finding "the version I labeled 'before the refactor'" among a
    notebook with many snapshots meant fetching every one of them with
    "notes": true and searching the response by hand, the identical
    "server never let a caller narrow by this text at all" gap GET
    /api/notebooks' own "description_search" already closed for a
    notebook's description. Reads the same version-notes sidecar file
    "notes" itself already does (only once, shared with "notes" when
    both are given, never twice) -- applied before "limit"/"offset" page
    the result, so "total_count" reflects only the matching versions, the
    same "totals describe the whole matching set" reasoning every other
    filter here already follows. Composes with "saved_after"/
    "saved_before" as an AND. Does NOT itself imply "notes": true -- a
    plain "note_search" response still omits each entry's own "note"
    field unless "notes" is also given, exactly as before this existed.

    "content_search" (optional) narrows "versions" to only snapshots
    whose own *code* -- not the note attached to it, see "note_search"
    above -- contains this text, case-insensitively. Every code cell of
    the version's own snapshotted .ipynb file is checked, via the same
    load_notebook/extract_code_cells (backend/parser/notebook_parser.py)
    GET /api/notebooks/search-content already uses to scan a notebook's
    *current* content -- applied here to a past snapshot's content
    instead, the identical "current content only, never a past
    snapshot's own" gap that endpoint's own docstring leaves open for
    exactly this case. Before this, telling whether -- and since when --
    a notebook's version history had ever contained a particular line of
    code (e.g. "which snapshot was the last one still calling this
    deprecated function before it was removed", answerable today only by
    GET /api/notebooks/search-content on *current* content) meant
    downloading every one of a notebook's own snapshots individually
    (GET .../versions/{version_id}) and grepping each by hand. A
    snapshot whose own .ipynb content fails to parse at all is silently
    excluded from "versions" rather than failing the whole request, the
    same "one bad entry doesn't sink a bulk listing" precedent GET
    /api/notebooks/search-content's own docstring already establishes.
    Applied before "limit"/"offset" page the result, so "total_count"
    reflects only the matching versions; composes with "saved_after"/
    "saved_before"/"note_search" as an AND. Does not itself imply
    "notes" or add any field to a matching entry -- a "content_search"
    response's own "versions" entries look exactly like a plain request's
    would, just narrowed down to the ones whose code actually matched.

    "regex" (optional, default false) treats "note_search" *and*
    "content_search" as a case-insensitive Python regular expression
    instead of a plain substring -- the identical "regex" GET
    /api/notebooks' own "search"/"description_search" already shares
    across two different text fields at once, just applied here to a
    version's own note and its own code instead. Useful for the same
    kind of pattern a plain substring can't express (e.g. every note
    matching "^hotfix" to find a specific category of snapshot, or
    "content_search" matching "return \\d+" to find a call signature
    that changed shape, rather than one specific unchanged literal). A
    "note_search"/"content_search" that isn't a valid
    pattern under "regex" is rejected with 400, naming the underlying
    re.error, before a single version is even read. Leaving "regex"
    false (the default) behaves exactly as before this -- a plain
    substring match, byte for byte identical to the previous
    implementation. Ignored (has no effect) when neither "note_search"
    nor "content_search" is given.

    "sort" ("saved", the default, or "size") plus "order" ("desc", the
    default, or "asc") reorder "versions" before "limit"/"offset" page
    them: "saved"/"desc" is the previous, fixed newest-first order,
    "saved"/"asc" oldest-first (so "limit=5&order=asc" is "the 5 oldest
    snapshots" -- what an operator pruning history wants, and what a
    newest-first-only listing could only answer by fetching everything
    and reading from the far end), and "size" ranks snapshots by their
    own "size_bytes" ("sort=size&limit=1" is the biggest one). Ties under
    "size" keep newest-first order in either direction, so paging stays
    deterministic. Applied after every filter above, so "total_count"
    and "note_search"/"content_search" are unaffected. An unrecognized
    "sort"/"order" is rejected with 400 before the history is read.
    """

    if format not in ("json", "csv"):

        raise HTTPException(
            status_code=400,
            detail="format must be 'json' or 'csv'"
        )

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    if sort not in ("saved", "size"):

        raise HTTPException(
            status_code=400,
            detail="sort must be 'saved' or 'size'"
        )

    if order not in _NOTEBOOK_SORT_ORDERS:

        raise HTTPException(
            status_code=400,
            detail=f"order must be one of {sorted(_NOTEBOOK_SORT_ORDERS)}"
        )

    if offset < 0:

        raise HTTPException(
            status_code=400,
            detail="offset must be a non-negative integer"
        )

    if limit is not None and limit <= 0:

        raise HTTPException(
            status_code=400,
            detail="limit must be a positive integer"
        )

    saved_after_dt = _parse_iso_datetime_query_param(saved_after, "saved_after")
    saved_before_dt = _parse_iso_datetime_query_param(saved_before, "saved_before")

    if (
        saved_after_dt is not None and saved_before_dt is not None
        and saved_after_dt > saved_before_dt
    ):
        raise HTTPException(
            status_code=400,
            detail="saved_after must not be later than saved_before"
        )

    versions_dir = _notebook_versions_dir(file_path.name)

    versions = []

    if versions_dir.is_dir():

        for entry in sorted(versions_dir.iterdir(), reverse=True):

            if not entry.is_file():
                continue

            entry_stat = entry.stat()

            entry_saved_at = datetime.fromtimestamp(
                entry_stat.st_mtime, tz=timezone.utc
            )

            if saved_after_dt is not None and entry_saved_at < saved_after_dt:
                continue

            if saved_before_dt is not None and entry_saved_at > saved_before_dt:
                continue

            versions.append({
                "version_id": entry.name,
                "size_bytes": entry_stat.st_size,
                "saved_at": entry_saved_at.isoformat(),
                **(
                    {"companion_files": _count_version_companions(file_path.name, entry.name)}
                    if companions else {}
                ),
            })

    # Read once, shared by "note_search" (to filter, below) and "notes"
    # (to pair onto each entry, further below) alike when both are
    # given -- never twice for the same request.
    all_notes = (
        _read_all_version_notes(file_path.name) if (notes or note_search) else None
    )

    if note_search:

        if regex:

            note_search_pattern = _compile_search_regex(note_search, "note_search")

            versions = [
                entry for entry in versions
                if note_search_pattern.search(all_notes.get(entry["version_id"], ""))
            ]

        else:

            note_search_lower = note_search.lower()

            versions = [
                entry for entry in versions
                if note_search_lower in all_notes.get(entry["version_id"], "").lower()
            ]

    if content_search:

        if regex:

            content_search_pattern = _compile_search_regex(
                content_search, "content_search"
            )
            content_search_lower = None

        else:

            content_search_pattern = None
            content_search_lower = content_search.lower()

        def _version_content_matches(version_id):

            try:
                version_notebook = load_notebook(str(versions_dir / version_id))

            except MALFORMED_NOTEBOOK_ERRORS:
                return False

            for cell in extract_code_cells(version_notebook):

                if content_search_pattern is not None:

                    if content_search_pattern.search(cell):
                        return True

                elif content_search_lower in cell.lower():
                    return True

            return False

        versions = [
            entry for entry in versions
            if _version_content_matches(entry["version_id"])
        ]

    # "versions" is already newest-first here, so "saved"/"desc" needs no
    # work and "size" is a stable sort over that order (ties stay newest-
    # first for either direction, since reverse=True preserves stability).
    if sort == "size":
        versions.sort(key=lambda entry: entry["size_bytes"], reverse=(order == "desc"))
    elif order == "asc":
        versions.reverse()

    total_count = len(versions)

    paginated_versions = (
        versions[offset:offset + limit] if limit is not None else versions[offset:]
    )

    # Hashed only for the already-paginated subset actually being
    # returned, not every version in "versions" -- a snapshot "saved_after"/
    # "saved_before"/"limit"/"offset" already filtered out is never worth
    # the real work of hashing it just to discard the result unread.
    if checksums:

        for entry in paginated_versions:
            entry["sha256"] = hash_notebook_file(
                str(versions_dir / entry["version_id"])
            )

    # Read once per request, not once per entry -- the same "one sidecar
    # read, not N" reasoning _read_all_version_notes' own single-file
    # storage already makes this cheap for, unlike "checksums" above
    # (which has no equivalent whole-notebook shortcut: hashing one
    # version's content says nothing about another's). Reuses the same
    # `all_notes` "note_search" above already read, rather than reading
    # the identical sidecar file a second time when both are given.
    if notes:

        if all_notes is None:
            all_notes = _read_all_version_notes(file_path.name)

        for entry in paginated_versions:
            entry["note"] = all_notes.get(entry["version_id"], "")

    if format == "csv":

        buffer = io.StringIO()
        writer = csv.writer(buffer)

        header = ["version_id", "size_bytes", "saved_at"]
        if checksums:
            header.append("sha256")
        if notes:
            header.append("note")

        writer.writerow(header)

        for entry in paginated_versions:

            row = [entry["version_id"], entry["size_bytes"], entry["saved_at"]]
            if checksums:
                row.append(entry["sha256"])
            if notes:
                row.append(entry["note"])

            writer.writerow(row)

        return StreamingResponse(
            iter([buffer.getvalue()]),
            media_type="text/csv",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{filename}_versions.csv"'
                ),
            },
        )

    return {
        "status": "success",
        "filename": filename,
        "versions": paginated_versions,
        "total_count": total_count,
        "limit": limit,
        "offset": offset,
    }


@router.get("/notebooks/{filename}/versions/export")
def export_notebook_versions(
    filename: str, version_ids: str = None,
    saved_after: str = None, saved_before: str = None,
):
    """Download a previously uploaded notebook's current content together
    with its entire snapshotted version history, bundled into a single
    .zip -- a complete, restorable backup of everything POST
    /api/upload?overwrite=true and POST .../restore have ever produced
    for this one notebook.

    GET /api/notebooks/export already bundles several *different*
    notebooks' own current content into one zip, and GET
    /api/notebooks/{filename}/versions/{version_id} already downloads one
    snapshot's raw bytes at a time -- but there was no way to get a
    complete backup of a single notebook's own full history (current
    content plus every past version) in one call: a caller wanting that
    (e.g. before DELETE /api/notebooks/{filename}/versions clears it, or
    just to archive a notebook's edit history off this server entirely)
    had to first GET .../versions to enumerate every version_id, then one
    GET .../versions/{version_id} call per snapshot plus a separate GET
    .../{filename} for the current content -- N+1 requests to reconstruct
    what this endpoint now returns in one.

    The archive's top-level entry is `filename` itself (the current
    content, exactly as GET /api/notebooks/{filename} already returns
    it), with every snapshot underneath a "versions/" prefix, named by its
    own "version_id" (the same name GET .../versions/{version_id} already
    downloads it by) -- so re-uploading the top-level entry and restoring
    from any "versions/<version_id>" entry (via POST
    .../versions/{version_id}/restore, after re-uploading it as a new
    version through some other means) reconstructs this notebook's exact
    prior state.

    A notebook with no version history at all still exports successfully
    -- just its current content, no "versions/" entries -- the same "an
    empty/absent version history is a valid state, not an error"
    reasoning GET /api/notebooks/{filename}/versions' own empty list
    already follows.

    The notebook's own tags and description (see PUT
    /api/notebooks/{filename}/tags and PUT
    /api/notebooks/{filename}/description) are also bundled in, as
    "tags.json"/"description.txt" (see
    _notebook_metadata_archive_entry_names above) -- before this, this
    endpoint's own "complete, restorable backup" was silently missing
    them: POST .../versions/import had nothing to restore either from,
    since this endpoint never wrote them into the archive at all. A
    notebook with neither set contributes no entry for either, the same
    "empty/absent is a valid state, not an error" reasoning "versions/"
    above already follows.

    "version_ids" (optional, a comma-separated list -- the same format
    GET /api/notebooks/export's own "filenames" already uses) narrows
    the bundled history to just those snapshots instead of every one
    this notebook has -- the identical caller-chosen-subset shape that
    endpoint already offers for picking which *notebooks* go into a
    catalog-wide export, just applied here to which *versions* of one
    notebook go into its own. Before this, archiving only a few
    known-good snapshots (e.g. release candidates worth keeping) ahead
    of DELETE .../versions clearing the rest -- without also dragging
    along every scratch/junk save in between -- meant downloading the
    *entire* history and discarding the unwanted entries locally, or one
    GET .../versions/{version_id} call per snapshot actually wanted,
    losing the one-request convenience this endpoint exists to provide.
    An unknown version_id is rejected with 404, naming every one that
    doesn't exist, before a single byte is written to the archive --
    the identical all-or-nothing "filenames" already gives GET
    /api/notebooks/export, rather than silently exporting a smaller
    archive than the caller actually asked for. The notebook's own
    current content and tags/description are always included regardless
    -- "version_ids" narrows only which *past* snapshots are bundled,
    the same way it never had anything to say about the current content
    even before this. Omitted (the default), every version is bundled,
    exactly as before this.

    "saved_after"/"saved_before" (each an optional ISO 8601 datetime,
    parsed/validated by _parse_iso_datetime_query_param -- added
    alongside this same docstring's original feature, not a separate
    change) narrow the bundled history to snapshots whose own "saved_at"
    falls on or after/before the given bound, the identical inclusive
    date-range GET /api/notebooks/{filename}/versions' own "saved_after"/
    "saved_before" already filters by -- reusing that same mtime-based
    "saved_at" derivation here rather than re-deriving it a second way.
    Before this, archiving only "everything captured during last night's
    bad deploy" (that endpoint's own docstring gives this exact case)
    ahead of DELETE .../versions clearing the rest meant first calling
    GET .../versions?saved_after=...&saved_before=... just to enumerate
    the matching version_ids, then passing that list back into
    "version_ids" here -- the identical two-request gap GET
    /api/notebooks/export's own "modified_after"/"modified_before"
    already closed for exporting several *notebooks* by when they were
    last touched, just one level down, for a single notebook's own past
    *versions* instead. Mutually exclusive with "version_ids", for the
    identical reason "filenames" and "modified_after"/"modified_before"
    already are on that sibling endpoint: each already selects the
    bundled set a completely different way. A range matching no version
    at all simply bundles none -- the notebook's own current content and
    tags/description are still always included, the same "narrows only
    which past snapshots are bundled" contract "version_ids" above
    already has. "saved_after" later than "saved_before" is rejected
    with 400, the same way GET .../versions already rejects that
    combination.

    The "X-Bundle-SHA256" response header is the same _bundle_sha256 GET
    /api/download's own identical header already summarizes a compiled
    bundle's own file set with, computed here over the archive's own
    top-level content entry plus every bundled "versions/<version_id>"
    entry (not the "tags.json"/"description.txt" sidecars) -- so a
    caller who downloaded this backup can confirm it matches this
    notebook's own current content and version history in one
    comparison, without re-fetching or re-hashing anything.
    """

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    if version_ids and (saved_after or saved_before):

        raise HTTPException(
            status_code=400,
            detail=(
                "version_ids and saved_after/saved_before can't both be "
                "given -- choose one."
            )
        )

    saved_after_dt = _parse_iso_datetime_query_param(saved_after, "saved_after")
    saved_before_dt = _parse_iso_datetime_query_param(saved_before, "saved_before")

    if (
        saved_after_dt is not None and saved_before_dt is not None
        and saved_after_dt > saved_before_dt
    ):
        raise HTTPException(
            status_code=400,
            detail="saved_after must not be later than saved_before"
        )

    versions_dir = _notebook_versions_dir(file_path.name)

    if version_ids:

        requested = [v.strip() for v in version_ids.split(",") if v.strip()]

        if not requested:

            raise HTTPException(
                status_code=400,
                detail="version_ids must not be empty"
            )

        missing = []
        version_paths = []

        for version_id in requested:

            version_path = _resolve_path_within(
                str(versions_dir), version_id, "notebook version"
            )

            if not version_path.is_file():
                missing.append(version_id)
            else:
                version_paths.append(version_path)

        if missing:

            raise HTTPException(
                status_code=404,
                detail=f"Notebook version(s) not found: {', '.join(missing)}"
            )

    elif saved_after_dt is not None or saved_before_dt is not None:

        version_paths = []

        if versions_dir.is_dir():

            for entry in sorted(versions_dir.iterdir()):

                if not entry.is_file():
                    continue

                entry_saved_at = datetime.fromtimestamp(
                    entry.stat().st_mtime, tz=timezone.utc
                )

                if saved_after_dt is not None and entry_saved_at < saved_after_dt:
                    continue

                if saved_before_dt is not None and entry_saved_at > saved_before_dt:
                    continue

                version_paths.append(entry)

    else:

        version_paths = (
            sorted(entry for entry in versions_dir.iterdir() if entry.is_file())
            if versions_dir.is_dir() else []
        )

    buffer = io.BytesIO()

    bundled_file_details = [
        {"filename": filename, "sha256": hash_notebook_file(file_path)}
    ]

    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:

        archive.write(file_path, filename)

        for version_path in version_paths:

            archive.write(version_path, f"versions/{version_path.name}")

            bundled_file_details.append({
                "filename": f"versions/{version_path.name}",
                "sha256": hash_notebook_file(version_path),
            })

        _write_notebook_metadata_to_archive(
            archive, file_path.name, *_notebook_metadata_archive_entry_names()
        )

    buffer.seek(0)

    return StreamingResponse(
        buffer,
        media_type="application/zip",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{filename}.versions.zip"'
            ),
            "X-Bundle-SHA256": _bundle_sha256(bundled_file_details),
        },
    )


def _stage_archive_versions(archive, entry_names, notebook_bytes=0):
    """Validate every version entry and write it into a private staging directory beside UPLOAD_DIR.

    Nothing live is touched: an oversized, corrupt, empty or unsafe entry raises before any notebook,
    version or metadata is written. Returns (staging_dir, {version_id: staged_path})."""
    names = sorted(entry_names)
    _enforce_min_free_disk()

    if MAX_TOTAL_STORAGE_BYTES:
        incoming = notebook_bytes + sum(archive.getinfo(n).file_size for n in names)

        if _current_total_storage_bytes() + incoming > MAX_TOTAL_STORAGE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=(
                    "Restoring this archive's version history would exceed the maximum total storage of "
                    f"{MAX_TOTAL_STORAGE_BYTES} bytes (NOTEBOOK_API_MAX_TOTAL_STORAGE_BYTES) -- delete "
                    "or prune some existing notebooks/versions first."
                ),
            )

    Path(UPLOAD_DIR).mkdir(parents=True, exist_ok=True)
    staging = Path(UPLOAD_DIR) / f".import-{uuid.uuid4().hex}.tmp"
    staging.mkdir()
    staged = {}

    try:
        for entry_name in names:
            version_id = os.path.basename(entry_name)

            if not version_id:
                continue

            target = _resolve_path_within(str(staging), version_id, "notebook version")

            try:
                data = _read_archive_member(archive, entry_name)
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(
                    status_code=400, detail=f"Archive entry '{entry_name}' is corrupt and cannot be read"
                ) from None

            if not data:
                raise HTTPException(
                    status_code=400, detail=f"Archive entry '{entry_name}' is empty; refusing to import it"
                )

            target.write_bytes(data)
            staged[version_id] = target
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    return staging, staged


async def _import_archive_all_or_nothing(
    archive, version_entries, upload_file, filename, overwrite, tags, description, source_url
):
    """Apply a notebook version archive completely or not at all.

    Every entry is validated and staged first. Then the live notebook, its versions and its metadata
    are written, and any failure along the way puts the previous notebook, version files and metadata
    back byte-for-byte."""
    staging, staged = _stage_archive_versions(
        archive, version_entries, len(upload_file.file.getvalue())
    )
    file_path = resolve_upload_path(filename)
    versions_dir = _notebook_versions_dir(file_path.name)

    try:
        previous_bytes = file_path.read_bytes() if file_path.is_file() else None
        previous_versions = (
            {p.name: p.read_bytes() for p in versions_dir.iterdir() if p.is_file()} if versions_dir.is_dir() else {}
        )
        previous_meta = None

        if previous_bytes is not None:
            previous_meta = (
                _read_notebook_tags(file_path.name),
                _read_notebook_description(file_path.name),
                _read_notebook_source_url(file_path.name),
            )

        installed = []

        try:
            result = await _save_uploaded_notebook(upload_file, overwrite, dry_run=False)

            with _version_lock_for(file_path.name):
                versions_dir.mkdir(parents=True, exist_ok=True)

                for version_id, source in staged.items():
                    destination = _resolve_path_within(str(versions_dir), version_id, "notebook version")
                    os.replace(source, destination)
                    installed.append(version_id)

                    try:
                        saved_at = datetime.strptime(
                            version_id.split("_", 1)[0], "%Y%m%dT%H%M%S%f"
                        ).replace(tzinfo=timezone.utc).timestamp()
                        os.utime(destination, (saved_at, saved_at))
                    except ValueError:
                        pass

                _prune_notebook_versions(versions_dir)

            if tags is not None:
                _write_notebook_tags(file_path.name, tags)

            if description is not None:
                _write_notebook_description(file_path.name, description)

            if source_url is not None:
                _write_notebook_source_url(file_path.name, source_url)
        except BaseException:
            _rollback_archive_import(file_path, versions_dir, previous_bytes, previous_versions, previous_meta)
            raise

        return sorted(installed), result
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _rollback_archive_import(file_path, versions_dir, previous_bytes, previous_versions, previous_meta):
    """Best-effort restore of the state captured before an archive import began."""
    try:
        if previous_bytes is None:
            file_path.unlink(missing_ok=True)
        else:
            file_path.write_bytes(previous_bytes)

        if versions_dir.is_dir():
            for entry in list(versions_dir.iterdir()):
                if entry.is_file() and entry.name not in previous_versions:
                    entry.unlink(missing_ok=True)

        for name, data in previous_versions.items():
            if not (versions_dir / name).is_file():
                versions_dir.mkdir(parents=True, exist_ok=True)
                (versions_dir / name).write_bytes(data)

        if previous_bytes is None:
            _write_notebook_tags(file_path.name, [])
            _write_notebook_description(file_path.name, "")
        elif previous_meta is not None:
            _write_notebook_tags(file_path.name, previous_meta[0] or [])
            _write_notebook_description(file_path.name, previous_meta[1] or "")

            if previous_meta[2]:
                _write_notebook_source_url(file_path.name, previous_meta[2])
    except Exception:  # noqa: BLE001 - best effort; the caller sees the original error
        logging.getLogger("uvicorn.error").warning("could not fully roll back a failed archive import")


@router.post("/notebooks/{filename}/versions/import")
async def import_notebook_versions(
    filename: str, file: UploadFile = File(...), overwrite: bool = False,
    expected_sha256: str = None, dry_run: bool = False,
):
    """Restore a notebook's current content together with its entire
    snapshotted version history from a single .zip -- the counterpart to
    GET /api/notebooks/{filename}/versions/export, which produces exactly
    this archive shape.

    GET .../versions/export's own docstring already describes the archive
    it produces as "a complete, restorable backup", but restoring one back
    onto a dashboard meant unzipping it locally, re-uploading the
    top-level entry by hand, then one POST .../versions/{version_id}/copy
    (after somehow re-uploading each "versions/<version_id>" entry as its
    own version first) per snapshot to rebuild the history -- tedious
    enough that a caller archiving a notebook's history off this server
    (the exact use case that docstring names) had no practical way back
    in. This endpoint takes that same archive directly, restoring both
    halves in one call.

    `filename` (the path segment, not whatever name the archive's own
    top-level entry happens to carry -- GET .../versions/export always
    names it after the notebook it was exported from, but this endpoint
    doesn't require that to still match) is where the archive's
    current-content entry is written, via the identical
    _save_uploaded_notebook validation/atomic-write/versioning path POST
    /api/upload and POST /api/notebooks/import already share -- so a
    backup can be restored under its original name or a new one (e.g.
    recovering a notebook that was since renamed or deleted) equally well.
    "overwrite" (default false) is the identical query param POST
    /api/upload already takes: without it, restoring onto a filename that
    already exists is a 409, exactly as overwriting it any other way
    already is; with it, the pre-restore content is itself snapshotted
    first (via _snapshot_current_notebook_version, the same as any other
    overwrite), so restoring never silently destroys whatever was already
    at `filename`.

    Every "versions/<version_id>" entry is then written into `filename`'s
    own version history under that identical version_id -- the same name
    GET .../versions/{version_id} already downloads it by -- so a
    subsequent GET .../versions lists exactly the snapshots the archive
    carried, immediately restorable via POST .../versions/{version_id}/
    restore. Each one's "saved_at" (see list_notebook_versions above) is
    reconstructed from the timestamp already encoded in its own version_id
    (see _snapshot_current_notebook_version's own naming scheme) rather
    than left at this call's own import time, so a restored history still
    reports when each snapshot was *originally* saved, not when it was
    re-imported; a version_id that doesn't match that naming scheme (e.g.
    a hand-built archive) simply keeps whatever mtime writing it produced.
    Subject to the same MAX_NOTEBOOK_VERSIONS cap _prune_notebook_versions
    already enforces everywhere else -- restoring an archive whose own
    history is longer than the cap (or that lands on top of a notebook
    whose pre-restore content was itself just snapshotted) discards the
    oldest entries first, exactly as an ordinary overwrite already would.

    The archive must contain exactly one .ipynb entry outside a
    "versions/" prefix -- GET .../versions/export never produces anything
    else, so zero or several such entries means this isn't that kind of
    archive (or is corrupt) and the whole request is rejected with 400
    before anything is written, rather than guessing which one is the
    "real" current content.

    The archive's own "tags.json"/"description.txt" entries (see
    _notebook_metadata_archive_entry_names above) are restored onto
    `filename` too, when present -- completing the round trip GET
    .../versions/export's own docstring now describes for the export
    side; an archive that predates this feature (or was simply exported
    from a notebook with neither set) just has neither restored, exactly
    as before this. "restored_tags"/"restored_description" report
    exactly what was restored, null when the archive carried nothing for
    that field.

    "expected_sha256" (optional) rejects the whole restore with 400 if
    the uploaded archive's own bytes don't match -- see
    _verify_expected_archive_sha256's own docstring for why this closes
    the same "did I get exactly the bytes I meant to" gap POST
    /api/upload's identical query param already closes for a single
    notebook, applied here to GET .../versions/export's own
    "X-Bundle-SHA256".

    "dry_run" (optional, default false) validates the archive's own shape
    (exactly one current-content entry, "expected_sha256" if given) and
    reports the identical "overwritten"/"imported_version_count"/
    "restored_tags"/"restored_description"/"restored_source_url" a real
    restore would, without writing `filename`'s own current content,
    snapshotting whatever's there now, restoring a single version entry,
    or touching its tags/description/source_url -- the same "confirm
    what a real run would do without doing it" contract POST
    /api/notebooks/import's own "dry_run" already provides for restoring
    several notebooks from a catalog-wide export at once, which this
    endpoint never picked up despite being that same operation's
    single-notebook counterpart (the same "batch has it, the operation it
    batches doesn't" gap Commit #9's own restore_notebook_version fix
    already closed for POST .../versions/restore-batch). Before this, a
    caller wanting to confirm an archive is actually well-formed and
    would land where expected -- e.g. before scripting an unattended
    restore across many notebooks -- had no way to check short of doing
    the restore for real. "imported_version_ids" under a dry run is
    every archive entry's own would-be version_id (its basename, sorted,
    duplicates collapsed) -- the identical value _restore_version_
    snapshots_from_archive would itself compute for each one, but without
    that function's own traversal-safety re-check (_resolve_path_within)
    that only a real write actually exercises, the same "a dry run
    previews, it doesn't fully replicate every write-path safety check"
    trade-off POST /api/notebooks/import's own dry-run branch already
    makes (there, reporting only a count for the identical reason).
    """

    if not file.filename.endswith(".zip"):

        raise HTTPException(
            status_code=400,
            detail="File must be a .zip archive"
        )

    try:

        zip_bytes = await _read_uploaded_archive(file)

    except HTTPException:

        raise

    except Exception as e:

        raise HTTPException(
            status_code=500,
            detail=str(e)
        )

    try:

        archive = zipfile.ZipFile(io.BytesIO(zip_bytes))

    except zipfile.BadZipFile:

        raise HTTPException(
            status_code=400,
            detail="Uploaded file is not a valid zip archive"
        )

    _verify_expected_archive_sha256(zip_bytes, expected_sha256)

    version_entries = [
        name for name in archive.namelist()
        if name.startswith("versions/") and not name.endswith("/")
    ]

    current_content_entries = [
        name for name in archive.namelist()
        if (
            name.endswith(".ipynb")
            and not name.startswith("versions/")
            and not name.endswith("/")
        )
    ]

    if len(current_content_entries) != 1:

        raise HTTPException(
            status_code=400,
            detail=(
                "Zip archive must contain exactly one current-content "
                ".ipynb entry outside 'versions/' (found "
                f"{len(current_content_entries)}) -- the same shape GET "
                "/api/notebooks/{filename}/versions/export produces"
            )
        )

    current_content_bytes = _read_archive_member(archive, current_content_entries[0])
    upload_file = UploadFile(
        file=io.BytesIO(current_content_bytes), filename=filename
    )

    archived_tags, archived_description, archived_source_url = (
        _read_notebook_metadata_from_archive(
            archive, *_notebook_metadata_archive_entry_names()
        )
    )

    if dry_run:
        result = await _save_uploaded_notebook(upload_file, overwrite, dry_run=True)
        imported_version_ids = sorted({
            os.path.basename(name)
            for name in version_entries
            if os.path.basename(name)
        })
    else:
        imported_version_ids, result = await _import_archive_all_or_nothing(
            archive, version_entries, upload_file, filename, overwrite,
            archived_tags, archived_description, archived_source_url,
        )

    return {
        "status": "success",
        "filename": filename,
        "dry_run": dry_run,
        "overwritten": result["overwritten"],
        "imported_version_ids": imported_version_ids,
        "imported_version_count": len(imported_version_ids),
        "restored_tags": archived_tags,
        "restored_description": archived_description,
        "restored_source_url": archived_source_url,
    }


@router.delete("/notebooks/{filename}/versions")
def clear_notebook_versions(
    filename: str, dry_run: bool = False, older_than_days: int = None,
    saved_after: str = None, saved_before: str = None,
    note_search: str = None, content_search: str = None, regex: bool = False,
    keep_latest: int = None,
):
    """Permanently discard every one of a notebook's snapshotted previous
    versions at once, without touching the notebook's own current content,
    tags, or currently-compiled status.

    DELETE /api/notebooks/{filename}/versions/{version_id} already removes
    one snapshot at a time, and _prune_notebook_versions (above) already
    trims the oldest ones automatically once a notebook accumulates more
    than MAX_NOTEBOOK_VERSIONS -- but there was no way to clear a
    notebook's entire version history in one call. An operator wanting to
    reclaim the disk space an actively-edited notebook's history has
    built up, or to discard a run of snapshots that turn out to contain
    something sensitive, had to first GET .../versions to enumerate every
    version_id, then call the single-version DELETE once per entry --
    mirroring exactly the gap DELETE /api/notebooks/delete-batch already
    closed for deleting several *notebooks* at once, just one level down,
    for a single notebook's own *version history* instead.

    Held under the same _version_lock_for restore_notebook_version's own
    snapshot-then-copy sequence already uses, for the identical reason:
    without it, this could rmtree a versions directory a concurrent
    POST .../restore is in the middle of snapshotting the current content
    into (see _snapshot_current_notebook_version), losing that snapshot
    before it was ever listed here.

    A no-op success (not a 404) when the notebook has no version history
    at all -- "nothing to clear" is a valid outcome of a bulk operation
    like this, not an error, the same reasoning DELETE /api/tags/{tag}'s
    own empty "affected_notebooks" already applies when nothing matched.

    "dry_run" (optional, default false) reports the exact same
    "deleted_version_ids"/"deleted_count" a real clear would, without
    discarding a single snapshot, the identical preview DELETE
    /api/notebooks/versions's own "dry_run" already provides for pruning
    every notebook's own old versions at once -- an operator wanting to
    confirm just how much of a single notebook's own history `clear`
    would wipe out (e.g. before reaching for it over the narrower
    `versions delete-batch`) had no safe way to check that first short of
    a separate GET .../versions of their own. The top-level response's
    own "dry_run" field echoes back whether this call actually deleted
    anything.

    "older_than_days" (optional) narrows the clear to only this
    notebook's own versions older than that many days -- the same
    age-based cutoff DELETE /api/notebooks/versions already applies
    catalog-wide via its own "older_than_days", just scoped to one
    notebook instead of every notebook at once. Before this, trimming
    just one actively-edited notebook's own bloated history down to its
    recent snapshots meant either discarding the *entire* history via a
    plain `clear` (losing every recent version too) or first GETting
    .../versions to find every stale version_id by hand and deleting them
    one at a time via `versions delete-batch`. Omitted (the default),
    every version is discarded regardless of age, exactly as before this.
    A version's own age is its "saved_at" -- the identical on-disk mtime
    GET .../versions already reports for each entry -- so nothing about
    what counts as a version's age is redefined here.

    "saved_after"/"saved_before" (each an optional ISO 8601 datetime,
    parsed/validated by _parse_iso_datetime_query_param exactly like GET
    .../versions' own identically-named pair) narrow the clear to
    versions whose own "saved_at" falls on or after/on or before the
    given bound, inclusive on both ends -- composing with
    "older_than_days" as an AND, the same "purge a specific bounded
    window" gap DELETE /api/deploy/history's own "deployed_after"/
    "deployed_before" already close alongside its own "older_than_days",
    just applied here to a notebook's version history instead. Before
    this, "older_than_days" alone could only ever express a relative,
    open-ended cutoff ("everything before N days ago") -- an operator
    wanting to discard just the run of versions saved during one bad
    editing session (e.g. "everything from Tuesday's two-hour incident,
    and nothing before or after it") had no way to express that window's
    own end bound at all, short of a plain `clear` (destroying every
    other version too) or GETting .../versions and deleting each stale
    version_id by hand via `versions delete-batch`. A "saved_after"
    later than "saved_before" is rejected with 400, the same way it
    already is for GET .../versions' own identical pair.

    "note_search"/"content_search" (each optional) narrow the clear the
    identical way GET .../versions' own identically-named pair narrows
    *listing* down to matching versions -- here, discarding only the
    versions that match instead of merely reporting them. Composes with
    "older_than_days"/"saved_after"/"saved_before" as an AND, the same as
    every other filter here already does among themselves. Before this,
    purging a run of snapshots by what they actually contain -- e.g.
    every version whose note reads "contains a leaked key, do not
    restore" or whose code still references a since-revoked credential
    -- meant first GETting .../versions with "note_search"/
    "content_search" of its own to find the matching version_ids, then
    discarding each one individually via `versions delete-batch`, two
    round trips (and a race between them) for what this now does in one.
    "note_search" reads the same version-notes sidecar file GET
    .../versions' own identical field already does; "content_search"
    parses each candidate version's own .ipynb content the same way,
    via load_notebook/extract_code_cells -- a version that fails to
    parse is treated as not matching (kept, not deleted), the same "one
    bad entry doesn't sink a bulk listing" precedent GET
    /api/notebooks/search-content already establishes elsewhere in this
    file, applied here to erring on the side of *not* discarding
    something this can't actually inspect. "regex" (optional, default
    false) treats "note_search"/"content_search" as a case-insensitive
    Python regular expression instead of a plain substring, the
    identical shared toggle GET .../versions' own "regex" already is
    for the same two fields; an invalid pattern is rejected with 400
    before a single version is even read, let alone deleted. Ignored
    (has no effect) when neither "note_search" nor "content_search" is
    given -- a plain `clear` (or one scoped only by "older_than_days"/
    "saved_after"/"saved_before") behaves exactly as before this.

    "keep_latest" (optional, a positive integer) discards everything
    *except* the notebook's own N newest versions -- the standard "trim
    this history to its last N snapshots" retention operation, which
    this endpoint could not express at all: with no filter it cleared
    every version, and "older_than_days" only ever measures age, so
    "keep the last 5" meant a GET .../versions to find the 6th-newest
    snapshot's age (or one DELETE per version_id) and hoping no
    "saved_at" ties made an age cutoff land in the wrong place. The N
    newest (the same newest-first order GET .../versions lists) are
    protected from every other filter here too, ranked over the whole
    history, and given alone it deletes every older version -- so it
    also works as the same safety net DELETE /api/notebooks/versions'
    own "keep_latest" is. "dry_run" reflects it, and a non-positive value
    is rejected with 400 before anything is touched. The response echoes
    it back.
    """

    if keep_latest is not None and keep_latest <= 0:

        raise HTTPException(
            status_code=400,
            detail="keep_latest must be a positive integer"
        )

    if older_than_days is not None and older_than_days <= 0:

        raise HTTPException(
            status_code=400,
            detail="older_than_days must be a positive integer"
        )

    saved_after_dt = _parse_iso_datetime_query_param(saved_after, "saved_after")
    saved_before_dt = _parse_iso_datetime_query_param(saved_before, "saved_before")

    if (
        saved_after_dt is not None and saved_before_dt is not None
        and saved_after_dt > saved_before_dt
    ):
        raise HTTPException(
            status_code=400,
            detail="saved_after must not be later than saved_before"
        )

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    if regex:

        note_search_pattern = (
            _compile_search_regex(note_search, "note_search") if note_search else None
        )
        content_search_pattern = (
            _compile_search_regex(content_search, "content_search")
            if content_search else None
        )
        note_search_lower = content_search_lower = None

    else:

        note_search_pattern = content_search_pattern = None
        note_search_lower = note_search.lower() if note_search else None
        content_search_lower = content_search.lower() if content_search else None

    versions_dir = _notebook_versions_dir(file_path.name)

    with _version_lock_for(file_path.name):

        if (
            older_than_days is None and saved_after_dt is None
            and saved_before_dt is None and not note_search and not content_search
            and keep_latest is None
        ):

            deleted_version_ids = sorted(
                entry.name for entry in versions_dir.iterdir()
                if entry.is_file()
            ) if versions_dir.is_dir() else []

            if not dry_run:
                shutil.rmtree(versions_dir, ignore_errors=True)
                _version_notes_sidecar_path(file_path.name).unlink(missing_ok=True)

        else:

            cutoff = (
                datetime.now(timezone.utc) - timedelta(days=older_than_days)
                if older_than_days is not None else None
            )

            # Read once, shared by every candidate's own "note_search" check
            # below -- the identical "one sidecar read, not N" reasoning GET
            # .../versions' own "note_search" already follows.
            all_notes = (
                _read_all_version_notes(file_path.name) if note_search else None
            )

            deleted_version_ids = []

            # Newest-first by name over the whole history, the same order
            # GET .../versions lists it in.
            protected_version_names = (
                {
                    candidate.name for candidate in sorted(
                        (v for v in versions_dir.iterdir() if v.is_file()),
                        reverse=True,
                    )[:keep_latest]
                }
                if keep_latest is not None and versions_dir.is_dir() else set()
            )

            if versions_dir.is_dir():

                for version_file in versions_dir.iterdir():

                    if not version_file.is_file():
                        continue

                    if version_file.name in protected_version_names:
                        continue

                    saved_at = datetime.fromtimestamp(
                        version_file.stat().st_mtime, tz=timezone.utc
                    )

                    if cutoff is not None and saved_at >= cutoff:
                        continue

                    if saved_after_dt is not None and saved_at < saved_after_dt:
                        continue

                    if saved_before_dt is not None and saved_at > saved_before_dt:
                        continue

                    if note_search:

                        note_text = all_notes.get(version_file.name, "")

                        if note_search_pattern is not None:
                            if not note_search_pattern.search(note_text):
                                continue
                        elif note_search_lower not in note_text.lower():
                            continue

                    if content_search:

                        try:
                            version_notebook = load_notebook(str(version_file))

                        except MALFORMED_NOTEBOOK_ERRORS:
                            # Can't tell whether this one matches -- erring
                            # on the side of keeping it, not discarding
                            # something this couldn't actually inspect.
                            continue

                        content_matched = False

                        for cell in extract_code_cells(version_notebook):

                            if content_search_pattern is not None:
                                if content_search_pattern.search(cell):
                                    content_matched = True
                                    break
                            elif content_search_lower in cell.lower():
                                content_matched = True
                                break

                        if not content_matched:
                            continue

                    if not dry_run:
                        version_file.unlink()
                        _remove_version_note(file_path.name, version_file.name)

                    deleted_version_ids.append(version_file.name)

            deleted_version_ids.sort()

    return {
        "status": "success",
        "dry_run": dry_run,
        "filename": filename,
        "older_than_days": older_than_days,
        "keep_latest": keep_latest,
        "deleted_version_ids": deleted_version_ids,
        "deleted_count": len(deleted_version_ids),
    }


@router.post("/notebooks/{filename}/versions/delete-batch")
def delete_notebook_versions_batch(filename: str, data: dict):
    """Permanently discard a caller-chosen set of a notebook's own
    snapshotted versions in one call.

    DELETE /api/notebooks/{filename}/versions/{version_id} already
    discards one snapshot at a time, and DELETE
    /api/notebooks/{filename}/versions already discards a notebook's
    *entire* version history at once -- but there was nothing in
    between: discarding a handful of specific, known-bad snapshots (e.g.
    a run of versions a `versions list` review turned up as accidentally
    containing something sensitive) while keeping the rest of that same
    notebook's history intact meant one DELETE
    .../versions/{version_id} call per snapshot, or reaching for the
    "clear everything" endpoint and losing every *other* version along
    with them. delete_notebook_version's own docstring already names
    this exact gap ("an operator wanting that already has it, via
    `versions list` piped into one call per version_id") -- this closes
    it, the identical "several specific ones" middle ground POST
    /api/notebooks/delete-batch already provides one level up, for
    notebooks themselves.

    Deliberately takes an explicit "version_ids" list rather than a
    filter, the same reasoning POST /api/notebooks/delete-batch's own
    docstring already gives for its identical "filenames" field: the
    caller already knows exactly which versions to remove, typically
    from a preceding GET .../versions of its own.

    Reuses the exact per-entry "one bad entry doesn't abort the batch"
    contract POST /api/notebooks/delete-batch and POST
    /api/tags/{tag}/apply already established: each version_id is
    processed independently, and "results" reports one {"version_id",
    "status", ...} entry per version_id -- "success" or "error" (with the
    HTTPException detail that version_id's own single-version delete
    would have raised on its own, e.g. a 404 for an unknown version_id).
    The response is always 200 -- the batch request itself was handled,
    even if every version_id in it failed -- with
    "succeeded_count"/"failed_count" summarizing "results" the same way
    those two endpoints' own identical fields already do.

    Held under the same _version_lock_for restore_notebook_version's own
    snapshot-then-copy sequence already uses, for the whole batch (not
    reacquired per version_id) -- the identical reason
    delete_notebook_version's own single-entry delete already holds it,
    just for the batch's own full duration instead of one unlink.

    "dry_run" (optional, default false, in the request body) reports the
    exact same per-"version_id" "results" a real batch would -- each
    entry's own "success" or "error" (with the identical detail a real
    delete would raise, e.g. a 404 for a typo'd version_id) -- without
    discarding a single snapshot, the identical preview POST
    /api/notebooks/delete-batch's own "dry_run" already provides for
    deleting several *notebooks* at once. The top-level response's own
    "dry_run" field echoes back whether this call actually deleted
    anything.
    """

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    version_ids = data.get("version_ids")

    if (
        not isinstance(version_ids, list)
        or not version_ids
        or not all(isinstance(v, str) for v in version_ids)
    ):
        raise HTTPException(
            status_code=400,
            detail="version_ids must be a non-empty list of strings"
        )

    _validate_batch_entry_count(version_ids, noun="version_ids")

    dry_run = bool(data.get("dry_run", False))

    versions_dir = _notebook_versions_dir(file_path.name)

    results = []
    succeeded_count = 0
    failed_count = 0

    with _version_lock_for(file_path.name):

        for version_id in version_ids:

            try:

                version_path = _resolve_path_within(
                    str(versions_dir), version_id, "notebook version"
                )

                if not version_path.is_file():

                    raise HTTPException(
                        status_code=404,
                        detail="Notebook version not found"
                    )

                if not dry_run:
                    version_path.unlink()
                    _remove_version_note(file_path.name, version_id)

                results.append({
                    "version_id": version_id,
                    "status": "success",
                })
                succeeded_count += 1

            except HTTPException as exc:

                results.append({
                    "version_id": version_id,
                    "status": "error",
                    "detail": exc.detail,
                })
                failed_count += 1

    return {
        "status": "success",
        "dry_run": dry_run,
        "filename": filename,
        "results": results,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
    }


@router.get("/notebooks/{filename}/versions/{version_id}")
def get_notebook_version(filename: str, version_id: str, request: Request):
    """Download the raw content of one of a notebook's previously
    snapshotted versions, by the "version_id" GET
    /api/notebooks/{filename}/versions already lists.

    Reuses _resolve_path_within for the same traversal protection
    resolve_upload_path/resolve_generated_path already apply to their own
    respective root directories -- `version_id` here is exactly as much
    client input as an uploaded file's own name, just rooted at this one
    notebook's own version directory instead of UPLOAD_DIR or
    GENERATED_DIR directly.

    The "X-Content-SHA256" response header reports the exact bytes' own
    sha256 -- the same hash GET /api/notebooks/{filename}'s own identical
    header now reports for a notebook's current content, just applied
    here to one of its past snapshots instead. A caller downloading a
    specific historical version (e.g. to archive it, or to verify it
    before POST .../restore-ing it back over the notebook's current
    content) had the identical "no way to verify integrity without a
    second round trip" gap that endpoint's own header already closed for
    current content -- this closes it for a version-pinned download too.

    Also honors "If-None-Match" against that same hash, sent back as a
    real "ETag" header -- the identical conditional-GET support GET
    /api/notebooks/{filename} now has (see _if_none_match_satisfied's own
    docstring), applied here so re-fetching an already-downloaded past
    version (a version_id is immutable once snapshotted, so this can
    only ever be a wasted re-transfer, never a real change) gets a
    bodyless 304 instead.
    """

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    versions_dir = _notebook_versions_dir(file_path.name)

    version_path = _resolve_path_within(
        str(versions_dir), version_id, "notebook version"
    )

    if not version_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook version not found"
        )

    content_sha256 = hash_notebook_file(version_path)

    if _if_none_match_satisfied(request, content_sha256):

        return Response(
            status_code=304,
            headers={
                "ETag": f'"{content_sha256}"',
                "X-Content-SHA256": content_sha256,
                "Cache-Control": "no-cache",
            },
        )

    return FileResponse(
        path=version_path,
        media_type="application/x-ipynb+json",
        filename=version_id,
        headers={
            "X-Content-SHA256": content_sha256,
            "ETag": f'"{content_sha256}"',
            "Cache-Control": "no-cache",
        },
    )


@router.get("/notebooks/{filename}/versions/{version_id}/note")
def get_notebook_version_note(filename: str, version_id: str):
    """The freeform note, if any, a caller has previously attached to one
    of `filename`'s own snapshotted versions -- via PUT on this exact
    same URL, below.

    A snapshotted version (see GET .../versions above) carries nothing
    describing it beyond its own "version_id"/"size_bytes"/"saved_at" --
    an auto-generated timestamp, not something a human picked. Before
    this, telling apart *why* a particular snapshot mattered (e.g. "this
    is the one right before the bad refactor", "known-good, keep this
    one around") meant remembering it out-of-band -- a chat message, a
    spreadsheet kept alongside this dashboard -- since nothing about the
    version itself, or this dashboard's own record of it, could hold that
    context. The same gap PUT /api/notebooks/{filename}/description
    already closed for a whole notebook, just for one specific historical
    snapshot of it instead.

    Returns "" (not 404) for a version that exists but has never had a
    note set -- the identical "absence of a note is a valid, ordinary
    state, not an error" reasoning GET /api/notebooks/{filename}/
    description's own docstring already establishes for a notebook with
    no description; a 404 here is reserved for `filename` or `version_id`
    itself not actually existing, checked the same way GET
    .../versions/{version_id} already does.
    """

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    versions_dir = _notebook_versions_dir(file_path.name)

    version_path = _resolve_path_within(
        str(versions_dir), version_id, "notebook version"
    )

    if not version_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook version not found"
        )

    return {
        "status": "success",
        "filename": filename,
        "version_id": version_id,
        "note": _read_version_note(file_path.name, version_id),
    }


@router.put("/notebooks/{filename}/versions/{version_id}/note")
def set_notebook_version_note(filename: str, version_id: str, data: dict):
    """Set (or clear) the freeform note attached to one of `filename`'s
    own snapshotted versions -- see GET on this exact same URL, above,
    for why this exists.

    "note" (required in the request body) replaces this version's own
    previously-recorded note outright, the same "PUT means replace, not
    merge" contract PUT /api/notebooks/{filename}/description already
    follows for a whole notebook's description -- there is no separate
    "append"/"clear" verb; passing "" clears it, the identical "empty
    string means no note, not a real empty one" contract
    _write_version_note's own docstring already documents. Validated the
    same way -- must be a string, at most _MAX_VERSION_NOTE_LENGTH
    characters after stripping surrounding whitespace -- via
    _validate_and_normalize_version_note, a 400 (not 500) for anything
    else, the identical validation PUT .../description already performs
    for its own field via _validate_and_normalize_description.

    404s on an unknown `filename` or `version_id` exactly like GET on
    this same URL does, checked before "note" is even read from the
    request body -- a caller can't accidentally create a note for a
    version_id that was never actually snapshotted (e.g. a typo'd one),
    unlike a notebook's tags/description, which exist independently of
    any single version and so have no equivalent existence check to make
    here.

    "dry_run" (optional, default false, in the request body) reports the
    exact same "note" (validated and normalized) a real call would,
    without actually replacing the version's own previously-recorded
    note -- the same preview POST /api/notebooks/{filename}/versions/
    note-batch's own "dry_run" already provides for setting several
    versions' own notes at once, which this single-version counterpart
    (the one every note-batch entry itself ultimately reduces to) never
    picked up, the same "batch has it, the operation it batches doesn't"
    gap already closed for restore_notebook_version and POST .../
    versions/import elsewhere in this file. Before this, a caller wanting
    to confirm a specific `note` value would actually validate (or that
    `version_id` was typed correctly) before overwriting whatever note
    was already recorded had no way to check that short of doing the
    write for real.
    """

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    versions_dir = _notebook_versions_dir(file_path.name)

    version_path = _resolve_path_within(
        str(versions_dir), version_id, "notebook version"
    )

    if not version_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook version not found"
        )

    note = _validate_and_normalize_version_note(data.get("note"))

    dry_run = bool(data.get("dry_run", False))

    if not dry_run:
        _write_version_note(file_path.name, version_id, note)

    return {
        "status": "success",
        "filename": filename,
        "version_id": version_id,
        "note": note,
        "dry_run": dry_run,
    }


@router.post("/notebooks/{filename}/versions/note-batch")
def set_notebook_version_notes_batch(filename: str, data: dict):
    """Set (or clear) the note attached to a caller-chosen set of one
    notebook's own snapshotted versions in one call, each version getting
    its own explicit note.

    PUT /api/notebooks/{filename}/versions/{version_id}/note already sets
    one version's own note at a time -- but re-annotating several
    snapshots in one pass (e.g. reviewing a `versions list` and labeling
    "known-good, keep this one" on three of them, or restoring a
    previously exported filename/version_id->note mapping) meant one PUT
    call per version_id, no way to submit the whole mapping in a single
    request. The identical "several specific ones, each with its own
    value" middle ground POST /api/notebooks/tags-batch already provides
    for a notebook's own tags, applied here one level down to a single
    notebook's own versions instead.

    Takes "entries", a list of {"version_id", "note"} objects rather than
    a single shared "note" -- the same reasoning POST
    /api/notebooks/tags-batch's own docstring already gives for its
    identical "entries" shape: each entry here carries its own
    independent value a single shared one can't express.

    "entries" itself (a non-empty list, each element an object with a
    string "version_id") is validated once, up front, as a 400 covering
    the whole request -- a malformed *shape* is this request's own fault,
    not any one entry's. Each entry's own "note", though, is validated
    independently via _validate_and_normalize_version_note (the exact
    same rules PUT .../note already enforces) as part of that entry's own
    per-entry result, since a bad "note" value belongs to exactly the one
    entry that supplied it, not the batch as a whole. Reuses the
    identical per-entry "one bad entry doesn't abort the batch" contract
    POST /api/notebooks/tags-batch/POST
    /api/notebooks/{filename}/versions/delete-batch already established:
    "results" reports one {"version_id", "status", ...} entry per input
    entry -- "success" (with that version's resulting note) or "error"
    (a 404 for an unknown version_id, or the same 400 a bad "note" value
    alone would raise through PUT .../note directly).

    "dry_run" (optional, default false) reports the exact same per-entry
    "results" a real batch would -- each entry's own validated,
    normalized "note" on success, or the identical "error" a real write
    would raise -- without changing a single version's own note, the same
    preview POST /api/notebooks/tags-batch's own "dry_run" already
    provides for a batch that, like this one, silently discards an
    existing value (each entry's own previous note, unconditionally) if a
    caller gets an entry wrong.

    Held under the same _version_lock_for PUT .../note itself has no
    equivalent need for (a single entry's own read-modify-write of the
    shared per-notebook sidecar file is self-contained) but this batch
    does: several entries in the same request each read-modify-write that
    identical sidecar file via _write_version_note, so without a lock
    held across the whole batch, one entry's write could race another's
    and silently clobber it -- held for the batch's own full duration,
    the same "whole batch, not reacquired per entry" scope
    delete_notebook_versions_batch's own identical lock already uses.
    """

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    entries = data.get("entries")

    if not isinstance(entries, list) or not entries:

        raise HTTPException(
            status_code=400,
            detail="entries must be a non-empty list of objects"
        )

    _validate_batch_entry_count(entries)

    for entry in entries:

        if not isinstance(entry, dict) or not isinstance(entry.get("version_id"), str):

            raise HTTPException(
                status_code=400,
                detail="each entry must be an object with a string 'version_id'"
            )

    dry_run = bool(data.get("dry_run", False))

    versions_dir = _notebook_versions_dir(file_path.name)

    results = []
    succeeded_count = 0
    failed_count = 0

    with _version_lock_for(file_path.name):

        for entry in entries:

            version_id = entry["version_id"]

            try:

                version_path = _resolve_path_within(
                    str(versions_dir), version_id, "notebook version"
                )

                if not version_path.is_file():

                    raise HTTPException(
                        status_code=404,
                        detail="Notebook version not found"
                    )

                note = _validate_and_normalize_version_note(entry.get("note"))

                if not dry_run:
                    _write_version_note(file_path.name, version_id, note)

                results.append({
                    "version_id": version_id,
                    "status": "success",
                    "note": note,
                })
                succeeded_count += 1

            except HTTPException as exc:

                results.append({
                    "version_id": version_id,
                    "status": "error",
                    "detail": exc.detail,
                })
                failed_count += 1

    return {
        "status": "success",
        "dry_run": dry_run,
        "filename": filename,
        "results": results,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
    }


@router.get("/notebooks/{filename}/versions/{version_id}/inspect")
def inspect_notebook_version(
    filename: str, version_id: str, expected_sha256: str = None,
    only: str = None, exclude: str = None, tags: str = None,
):
    """Inspect one of a notebook's previously snapshotted versions --
    its functions, dependencies, reserved-name conflicts, would-be
    endpoints, and skipped functions -- exactly as POST /api/inspect
    already reports for an *uploaded* notebook, but for a past snapshot's
    own content instead.

    resolve_upload_path (used by POST /api/inspect, POST /api/validate,
    POST /api/requirements-preview, POST /api/app-preview, and POST
    /api/curl-preview for their own "notebook_path") deliberately rejects
    any value with a directory component of its own (see its own
    docstring) -- so none of those endpoints can be pointed at a version
    snapshot at all: they live under UPLOAD_DIR/.versions/<filename>/,
    not directly inside UPLOAD_DIR as a flat filename. Before this,
    answering "would this old version still compile cleanly, and what
    would it expose" meant first POST .../versions/{version_id}/restore-
    ing it over the notebook's own current content (destructive, even
    though restoring is itself undoable) or GET .../versions/{version_id}
    downloading it locally just to run the CLI's own `inspect` against
    that local copy.

    GET .../versions/{version_id}/diff already answers "what changed"
    between a version and something else -- this answers the
    complementary "what does this version look like on its own", the
    same full picture POST /api/inspect already gives for a live
    notebook, not just the function-level comparison diff reports.

    Reuses inspect_notebook_data (backend/inspector.py) completely
    unchanged, pointed at the version snapshot's own file path instead of
    an uploaded notebook's -- the exact same {"functions", "dependencies",
    "generated_files", "reserved_name_conflicts", "endpoints",
    "skipped_functions"} shape POST /api/inspect already returns, so this
    can never drift from what that endpoint already reports for
    identical content. "generated_files" still reflects whatever's
    currently sitting in GENERATED_DIR -- informational context about
    this dashboard's own current compiled state, the same way POST
    /api/inspect's own "generated_files" already is regardless of which
    notebook_path was actually inspected, not something tied to this
    particular version.

    "expected_sha256" (optional), see _verify_expected_notebook_sha256
    above, rejects the request with 400 before inspecting anything if
    this version snapshot's own content doesn't match -- the same
    "did I get exactly the content I meant to" guard POST /api/compile,
    /api/inspect, and /api/validate's own "expected_sha256" already give
    for a notebook's current content.

    "only"/"exclude" (each an optional comma-separated list of function
    names -- a query-param-friendly rendering of the identical JSON-body
    list field POST /api/inspect's own "only"/"exclude" just gained,
    since this is a GET endpoint) restrict "functions", "endpoints",
    "reserved_name_conflicts", and "functions_without_docstrings" to
    whichever functions _filter_functions_by_name (backend/compiler.py)
    would actually leave compiled -- the identical filtering POST
    /api/inspect's own docstring already explains in full, applied here
    to a version snapshot's own content instead of a notebook's current
    one. An unrecognized name, or both given together, is rejected with
    400, the same way POST /api/inspect's own already is.

    "tags" (optional, a comma-separated list of OpenAPI tags -- a query-
    param-friendly rendering of POST /api/inspect's own identical "tags"
    field) narrows the same way, via apply_tag_selection -- previously
    missing here, so `remote-inspect --tag` had no way to reach a version
    snapshot at all.
    """

    only_names = [name.strip() for name in only.split(",") if name.strip()] if only else None
    exclude_names = (
        [name.strip() for name in exclude.split(",") if name.strip()] if exclude else None
    )
    tag_list = [tag.strip() for tag in tags.split(",") if tag.strip()] if tags else None

    if only_names and exclude_names:

        raise HTTPException(
            status_code=400,
            detail="only and exclude can't both be given -- choose one."
        )

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    versions_dir = _notebook_versions_dir(file_path.name)

    version_path = _resolve_path_within(
        str(versions_dir), version_id, "notebook version"
    )

    if not version_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook version not found"
        )

    _verify_expected_notebook_sha256(version_path, expected_sha256)

    try:

        load_notebook(str(version_path))

    except MALFORMED_NOTEBOOK_ERRORS as e:

        raise HTTPException(
            status_code=400,
            detail=f"Uploaded file is not a valid Jupyter notebook: {_public_error_text(e)}"
        )

    # Held for the same reason POST /api/inspect's identical
    # inspect_notebook_data call already is (see its own comment): a
    # concurrent POST /api/compile's clear_stale_export_artifacts can
    # rmtree the sdk/ subdirectory this call's own "generated_files"
    # field walks, mid-walk.
    with COMPILE_LOCK:

        inspection = inspect_notebook_data(
            str(version_path),
            GENERATED_DIR
        )

    if tag_list:

        try:

            only_names, exclude_names = apply_tag_selection(
                str(version_path), tag_list, only_names, exclude_names
            )

        except ValueError as e:

            raise HTTPException(
                status_code=400,
                detail=str(e)
            )

    if only_names or exclude_names:

        try:

            kept_names = {
                func["name"]
                for func in _filter_functions_by_name(
                    inspection["functions"], only_names, exclude_names
                )
            }

        except ValueError as e:

            raise HTTPException(
                status_code=400,
                detail=str(e)
            )

        inspection["functions"] = [
            func for func in inspection["functions"] if func["name"] in kept_names
        ]
        inspection["endpoints"] = [
            endpoint for endpoint in inspection["endpoints"]
            if endpoint["path"].lstrip("/") in kept_names
        ]
        inspection["reserved_name_conflicts"] = [
            name for name in inspection["reserved_name_conflicts"] if name in kept_names
        ]
        inspection["functions_without_docstrings"] = [
            name for name in inspection["functions_without_docstrings"] if name in kept_names
        ]

    return {
        "status": "success",
        "filename": filename,
        "version_id": version_id,
        **inspection,
    }


@router.get("/notebooks/{filename}/versions/{version_id}/files")
def list_notebook_version_files(filename: str, version_id: str):
    """The data files saved with one version: path, size and SHA-256. "recorded" is false for a
    version saved before companion files were versioned (its files are unknown, not absent)."""
    file_path = resolve_upload_path(filename)
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Notebook file not found")
    version_path = _resolve_path_within(str(_notebook_versions_dir(file_path.name)), version_id, "notebook version")
    if not version_path.is_file():
        raise HTTPException(status_code=404, detail="Notebook version not found")
    manifest = _version_files_manifest(file_path.name, version_id)
    files = manifest or []
    return {"status": "success", "filename": file_path.name, "version_id": version_id, "recorded": manifest is not None,
            "files": files, "total_count": len(files), "total_bytes": sum(f["bytes"] for f in files)}


@router.get("/notebooks/{filename}/versions/{version_id}/files/{file_path:path}")
def download_notebook_version_file(filename: str, version_id: str, file_path: str):
    """Download one data file exactly as it was saved with a version (a path from
    GET .../versions/{version_id}/files). 404 when the version, its snapshot or the file is
    missing; paths that leave the snapshot, and symlinks, are refused."""
    notebook = resolve_upload_path(filename)
    if not notebook.is_file():
        raise HTTPException(status_code=404, detail="Notebook file not found")
    version_path = _resolve_path_within(str(_notebook_versions_dir(notebook.name)), version_id, "notebook version")
    if not version_path.is_file():
        raise HTTPException(status_code=404, detail="Notebook version not found")
    snapshot = _version_companion_dir(notebook.name, version_id)
    if not snapshot.is_dir():
        raise HTTPException(status_code=404, detail="This version has no recorded data files")
    target = _resolve_path_within(str(snapshot), file_path, "version data file")
    if target.is_symlink() or not target.is_file():
        raise HTTPException(status_code=404, detail="Data file not found in this version")
    return FileResponse(str(target), media_type="application/octet-stream", filename=target.name)


@router.get("/notebooks/{filename}/versions/{version_id}/diff")
def diff_notebook_version(
    filename: str, version_id: str, against: str = None, content: bool = False,
    only: str = None, exclude: str = None, tags: str = None,
):
    """Compare the top-level functions a snapshotted version of `filename`
    would compile into endpoints against either another snapshotted
    version (`against`, a version_id) or -- if `against` is omitted --
    `filename`'s own current live content. Entirely server-side, without
    downloading either side.

    The CLI's own `versions diff` already computes this same comparison,
    but only by GETting both sides' raw bytes (GET
    /api/notebooks/{filename}/versions/{version_id} and/or GET
    /api/notebooks/{filename}) down to temporary files and diffing those
    local copies itself -- the same round trip GET /api/notebooks/diff's
    own docstring already closed for comparing two independently-uploaded
    notebooks. A caller that just wants to know "what would restoring this
    snapshot actually change" (a dashboard frontend's `versions list`
    entry showing an inline preview before a restore, for instance) had no
    way to get that without pulling the full notebook JSON for both sides
    across the wire first.

    Reuses diff_notebook_functions (backend/inspector.py) unchanged -- the
    exact same {"added", "removed", "changed", "unchanged"} report
    `versions diff`/`diff`/`remote-diff`/`diff-notebooks` already produce
    -- so this can never drift from what any of those already report for
    the same two sides.

    Both sides are resolved and validated (existence, then parseability)
    before diffing, each labeled by exactly which side it is ("version
    '<version_id>'" or "the current live content of '<filename>'"), the
    same per-side labeling GET /api/notebooks/diff's own "old"/"new"
    validation already applies -- so a 404 or 400 names exactly which side
    is the problem rather than one ambiguous error covering both.

    "content" (optional, default false) additionally returns
    "content_diff" -- a line-level unified diff of both sides' own raw
    code cell source, via diff_notebook_source (backend/inspector.py),
    reusing the identical per-side labels this endpoint already builds
    above for its own validation errors, rather than either side's own
    on-disk path (which, for a version, sits under UPLOAD_DIR/.versions/
    -- dashboard-internal layout no API response elsewhere in this
    project exposes). The same distinct-from-structural-diff report GET
    /api/notebooks/diff's own "content" now offers.

    Also always includes "compatible" and "breaking_changes", the same
    classify_notebook_diff (backend/inspector.py) verdict GET
    /api/notebooks/diff's own identical fields already provide.

    "only"/"exclude" (each an optional comma-separated list of function
    names) restrict "added"/"removed"/"changed"/"unchanged" (and
    "breaking_changes") to whichever functions actually appear on either
    side, via _filter_notebook_diff_by_name above -- the exact same
    restriction GET /api/notebooks/diff's own identically-named pair just
    gained, applied here to a version-pinned comparison instead of two
    independently-uploaded notebooks. A name is accepted as long as it
    appears in "added", "removed", "changed", or "unchanged" -- not just
    the version_id side's own functions -- since a function only the
    current live content defines (reported under "added") is still a
    valid thing to filter to. An unrecognized name, or both given
    together, is rejected with 400, before either side is even resolved.

    "tags" (optional, a comma-separated list of OpenAPI tags) narrows the
    same report by tag instead of name, via _resolve_diff_tag_selection
    above -- the same addition GET /api/notebooks/diff's own identical
    field just gained.
    """

    only_names = {name.strip() for name in only.split(",") if name.strip()} if only else None
    exclude_names = (
        {name.strip() for name in exclude.split(",") if name.strip()} if exclude else None
    )
    tag_list = [tag.strip() for tag in tags.split(",") if tag.strip()] if tags else None

    if only_names and exclude_names:

        raise HTTPException(
            status_code=400,
            detail="only and exclude can't both be given -- choose one."
        )

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    versions_dir = _notebook_versions_dir(file_path.name)

    old_path = _resolve_path_within(
        str(versions_dir), version_id, "notebook version"
    )

    if not old_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook version not found"
        )

    if against is None:
        new_path = file_path
        new_label = f"the current live content of '{filename}'"
    else:

        new_path = _resolve_path_within(
            str(versions_dir), against, "notebook version"
        )

        if not new_path.is_file():

            raise HTTPException(
                status_code=404,
                detail="Notebook version not found"
            )

        new_label = f"version '{against}'"

    for label, path in (
        (f"version '{version_id}'", old_path),
        (new_label, new_path),
    ):

        try:

            load_notebook(str(path))

        except MALFORMED_NOTEBOOK_ERRORS as e:

            raise HTTPException(
                status_code=400,
                detail=f"{label} is not a valid Jupyter notebook: {_public_error_text(e)}"
            )

    only_names, exclude_names = _resolve_diff_tag_selection(
        (old_path, new_path), tag_list, only_names, exclude_names
    )

    diff = diff_notebook_functions(str(old_path), str(new_path))
    diff = _filter_notebook_diff_by_name(diff, only_names, exclude_names)
    diff.update(classify_notebook_diff(diff))

    new_files = (
        _file_manifest(_companion_dir(file_path.name)) if against is None and _companion_dir(file_path.name).is_dir()
        else ([] if against is None else _version_files_manifest(file_path.name, against))
    )

    response = {
        "status": "success",
        "filename": filename,
        "version_id": version_id,
        "against": against,
        **diff,
        "files": _diff_file_manifests(_version_files_manifest(file_path.name, version_id), new_files),
    }

    if content:

        response["content_diff"] = diff_notebook_source(
            str(old_path), str(new_path),
            old_label=f"version '{version_id}'", new_label=new_label,
        )

    return response


@router.post("/notebooks/{filename}/versions/{version_id}/copy")
def copy_notebook_version(filename: str, version_id: str, data: dict):
    """Duplicate one of `filename`'s snapshotted past versions into a
    brand-new notebook under `new_filename`, leaving `filename`'s own
    current content, tags, and version history completely untouched.

    POST /notebooks/{filename}/versions/{version_id}/restore already lets
    a caller make a past version `filename`'s own current content again
    -- but that's inherently destructive to whatever `filename` currently
    holds (even though restoring is itself undoable, per its own
    docstring): there was no way to get an *independent* copy of an old
    snapshot to branch off of or compare against side-by-side without
    first overwriting the live notebook a caller might still be actively
    using. This is the version-history equivalent of what POST
    /notebooks/{filename}/copy already provides for a notebook's current
    content -- just sourced from one of its past snapshots instead.

    `new_filename` must differ from `filename` itself: copying a version
    "onto" its own source notebook is exactly what `.../restore` already
    exists for (and does properly -- snapshotting the current content
    first, which this endpoint has no reason to do for an unrelated
    destination), so that's rejected with 400 pointing there instead of
    silently overwriting `filename`'s own live content without a
    snapshot.

    Deliberately does NOT inherit `filename`'s current tags or
    description the way POST /notebooks/{filename}/copy inherits the
    source notebook's for a same-content copy: a tag like "production" or
    a description like "the model currently in prod" describes
    `filename`'s *current* content, which this snapshot may no longer
    match at all -- inheriting either here would misrepresent old content
    as whatever the live notebook happens to be tagged/described as
    today. The new copy starts untagged and undescribed, exactly like any
    other brand-new upload, unless optional "tags" (a list of strings,
    validated the same way PUT /api/notebooks/{filename}/tags' own "tags"
    already is) and/or "description" (validated the same way PUT
    /api/notebooks/{filename}/description's own already is) are given --
    e.g. tagging a snapshot recovered while investigating a regression
    without a separate PUT .../tags round trip immediately after this
    call succeeds. If "overwrite": true replaces an existing destination
    notebook, that destination's own previous tags, description, and
    version history are discarded along with the rest of the file it
    belonged to, the same overwrite semantics copy_notebook/
    rename_notebook already apply.

    Same new_filename validation (".ipynb" suffix, collision rejected
    with 409 unless "overwrite": true) and _rename_lock_for(dest) usage
    as _copy_notebook_to, applied here to a version snapshot's bytes
    instead of a notebook's current ones.

    "dry_run" (optional, default false) reports the exact same
    "new_filename" a real copy would, including the 409 a same-name
    collision without "overwrite": true would raise, without copying a
    single byte -- _copy_notebook_version_to's own "dry_run" already
    provides this for POST /api/notebooks/{filename}/versions/copy-batch's
    own per-entry preview; this was the one caller of that helper that
    never actually passed it through.

    "expected_sha256" (optional), see _verify_expected_notebook_sha256
    above, rejects the request with 400 -- copying nothing -- unless
    `new_filename` already exists AND its own current content still
    matches. The mirror case POST .../restore's own identical
    "expected_sha256" just closed for that endpoint's own destination:
    every other "expected_sha256" guard in this file protects a caller
    from acting on stale *source* content, but "overwrite": true here
    discards whatever `new_filename` currently holds -- its own bytes,
    tags, description, and version history all at once -- exactly the
    destination-clobbering restore's own guard already protects against,
    just reached via "overwrite" instead of an implicit same-name target.
    A caller who checked `new_filename`'s own current sha256 before
    overwriting it with an old snapshot had no way to guard against a
    concurrent edit landing in between and silently being discarded
    instead. Has no effect when `new_filename` doesn't exist yet (a
    brand-new destination has no current content to protect) or when
    "overwrite" isn't given at all (nothing will be discarded either
    way).
    """

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    versions_dir = _notebook_versions_dir(file_path.name)

    overwrite = bool(data.get("overwrite", False))
    dry_run = bool(data.get("dry_run", False))

    tags = data.get("tags")
    normalized_tags = _validate_and_normalize_tags(tags) if tags is not None else None

    description = data.get("description")
    normalized_description = (
        _validate_and_normalize_description(description)
        if description is not None else None
    )

    expected_sha256 = data.get("expected_sha256")

    if expected_sha256 is not None and not isinstance(expected_sha256, str):

        raise HTTPException(
            status_code=400,
            detail="expected_sha256 must be a string"
        )

    new_filename = _copy_notebook_version_to(
        file_path, versions_dir, version_id, data.get("new_filename"), overwrite,
        dry_run=dry_run, tags=normalized_tags, description=normalized_description,
        expected_sha256=expected_sha256,
    )

    return {
        "status": "success",
        "dry_run": dry_run,
        "filename": filename,
        "version_id": version_id,
        "new_filename": new_filename,
    }


def _copy_notebook_version_to(
    file_path: Path, versions_dir: Path, version_id, new_filename, overwrite: bool,
    dry_run: bool = False, tags=None, description=None, expected_sha256=None,
) -> str:
    """Copy `version_id` (one of `file_path`'s own snapshotted past
    versions, in `versions_dir`) to `new_filename` within UPLOAD_DIR,
    applying the exact same validation and overwrite semantics
    copy_notebook_version's own docstring above documents.

    `tags`/`description` (each optional, already validated/normalized by
    the caller -- see _validate_and_normalize_tags/
    _validate_and_normalize_description) set the new copy's own tags/
    description instead of the previous unconditional "starts untagged
    and undescribed" default. None (for either, the default, and every
    caller before this) preserves that previous behavior exactly.

    Factored out of copy_notebook_version so POST
    /api/notebooks/{filename}/versions/copy-batch (below) can reuse it
    once per entry instead of a second, inevitably-drifting copy of this
    logic -- the identical split _copy_notebook_to already establishes
    between copy_notebook and its own batch siblings.

    Raises the identical HTTPException copy_notebook_version always
    raised for each failure mode. copy_notebook_versions_batch instead
    catches that HTTPException per entry, so one bad entry in a batch
    doesn't abort every other copy. Returns the validated new_filename on
    success.

    `dry_run` (default False) runs every check above -- including the
    destination collision check, still held under _rename_lock_for so a
    dry-run preview can't itself race a real concurrent copy -- without
    actually calling shutil.copy2, the same "report what a real batch
    would do without doing it" preview _copy_notebook_to's own "dry_run"
    already provides for copying a notebook's current content.

    Also enforces MAX_NOTEBOOKS/MAX_TOTAL_STORAGE_BYTES exactly as
    _copy_notebook_to's own identical checks do -- see that function's
    own docstring for the exact gap this closes; a version snapshot's
    own bytes landing at a brand-new filename via this endpoint is the
    identical unbounded-growth path that one already fixed for a
    current-content copy.
    """

    version_path = _resolve_path_within(
        str(versions_dir), version_id, "notebook version"
    )

    if not version_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook version not found"
        )

    if not isinstance(new_filename, str) or not new_filename:

        raise HTTPException(
            status_code=400,
            detail="new_filename is required"
        )

    if not new_filename.endswith(".ipynb"):

        raise HTTPException(
            status_code=400,
            detail="new_filename must be a .ipynb notebook"
        )

    dest_path = resolve_new_notebook_path(new_filename)

    if dest_path == file_path:

        raise HTTPException(
            status_code=400,
            detail=(
                "new_filename must be different from filename -- to make "
                "this version filename's own current content again, use "
                "POST .../versions/{version_id}/restore instead."
            )
        )

    with _rename_lock_for(dest_path.name):

        if dest_path.exists() and not overwrite:

            raise HTTPException(
                status_code=409,
                detail=(
                    f"A notebook named '{new_filename}' already exists. "
                    'Pass "overwrite": true to replace it.'
                )
            )

        if dest_path.exists() and overwrite:
            _verify_expected_notebook_sha256(dest_path, expected_sha256)

        if (
            MAX_NOTEBOOKS
            and not dest_path.exists()
            and _current_notebook_count() >= MAX_NOTEBOOKS
        ):

            raise HTTPException(
                status_code=400,
                detail=(
                    f"This dashboard already has the maximum of "
                    f"{MAX_NOTEBOOKS} notebook(s) allowed "
                    "(NOTEBOOK_API_MAX_NOTEBOOKS) -- delete an existing "
                    "one first, or overwrite one instead of adding a new "
                    "one."
                )
            )

        if (
            MAX_TOTAL_STORAGE_BYTES
            and _current_total_storage_bytes() + version_path.stat().st_size
            > MAX_TOTAL_STORAGE_BYTES
        ):

            raise HTTPException(
                status_code=413,
                detail=(
                    f"This copy would exceed the maximum total storage of "
                    f"{MAX_TOTAL_STORAGE_BYTES} bytes "
                    "(NOTEBOOK_API_MAX_TOTAL_STORAGE_BYTES) -- delete or "
                    "prune some existing notebooks/versions first."
                )
            )

        if dry_run:
            return new_filename

        try:

            shutil.copy2(version_path, dest_path)

        except OSError as e:

            raise HTTPException(
                status_code=500,
                detail=str(e)
            )

        dest_versions_dir = _notebook_versions_dir(dest_path.name)

        if dest_versions_dir.exists():
            shutil.rmtree(dest_versions_dir)

        _write_notebook_tags(dest_path.name, tags if tags is not None else [])
        _write_notebook_description(
            dest_path.name, description if description is not None else ""
        )

    return new_filename


@router.post("/notebooks/{filename}/versions/copy-batch")
def copy_notebook_versions_batch(filename: str, data: dict):
    """Duplicate several of `filename`'s own snapshotted past versions
    into brand-new notebooks in one call, leaving `filename`'s own
    current content, tags, and version history completely untouched.

    POST /notebooks/{filename}/versions/{version_id}/copy already does
    this for one version at a time -- exactly right for that, but
    branching off several old snapshots at once (e.g. recovering a
    handful of accidentally-overwritten historical states as independent
    notebooks after auditing `versions list`, or splitting a few
    milestones out of one long-lived notebook's history into their own
    standalone files) meant one POST .../copy call per version_id, each
    a separate round trip. The identical "one fixed source, several
    destinations" shape POST /api/notebooks/{filename}/copy-batch already
    provides for a notebook's *current* content, just sourced from
    several of its past snapshots instead.

    Takes "entries", a list of {"version_id", "new_filename"} objects
    (with an optional per-entry "overwrite", default false, and optional
    per-entry "tags"/"description") -- the same {"version_id", ...} shape
    POST /api/notebooks/{filename}/versions/delete-batch already
    establishes for acting on several of one notebook's own versions at
    once, plus its own per-entry "new_filename"/"overwrite"/"tags"/
    "description" since, unlike that endpoint's uniform deletion, each
    entry here names its own independent destination that may or may not
    already exist -- and, per POST .../{version_id}/copy's own docstring
    above, may want its own distinct tags/description rather than the
    "untagged and undescribed" default. Each entry's own "tags"/
    "description" is validated the same way that single-entry endpoint's
    own identical fields already are, with an invalid one reported as
    that entry's own "error" result rather than aborting the rest of the
    batch, the same "one bad entry" contract every other per-entry field
    here already follows.

    Reuses _copy_notebook_version_to (above) -- the exact same
    validation and overwrite semantics the single-entry POST
    .../{version_id}/copy itself now calls too -- once per entry, so a
    version copied this way is indistinguishable from one copied
    individually. One bad entry (an unknown version_id, an invalid
    new_filename, or a same-name collision without that entry's own
    "overwrite": true) doesn't abort the rest of the batch; "results"
    reports one {"version_id", "new_filename", "status", ...} entry per
    input entry -- "success" or "error" (the identical HTTPException
    detail a standalone POST .../copy call would have raised for that
    same entry). The response is always 200 -- the batch request itself
    was handled, even if every entry in it failed -- with
    "succeeded_count"/"failed_count" summarizing "results" the same way
    every other batch endpoint here already does.

    "dry_run" (optional, default false, applies to every entry alike)
    reports the exact same per-entry "results" a real batch would --
    including the 409 an entry's own same-name collision without its own
    "overwrite": true would raise -- without copying a single byte, the
    identical preview POST /api/notebooks/copy-batch's own "dry_run"
    already provides for copying several notebooks' current content at
    once.

    Each entry's own optional "expected_sha256" is the identical
    concurrent-overwrite guard POST .../{version_id}/copy's own singular
    counterpart already applies to its own "overwrite": true destination
    -- this batch endpoint reuses the exact same _copy_notebook_version_to
    (above), so it silently never enforced this at all before now, even
    though the single-entry copy this reduces to already did. Has no
    effect on an entry without its own "overwrite": true, or one whose
    "new_filename" doesn't exist yet, the same as that endpoint's own
    identical field. A mismatch fails only that one entry's own "error"
    result -- with the identical 400 detail a standalone POST .../copy
    call would have raised -- rather than aborting the rest of the batch.
    """

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    entries = data.get("entries")

    if not isinstance(entries, list) or not entries:

        raise HTTPException(
            status_code=400,
            detail="entries must be a non-empty list of objects"
        )

    _validate_batch_entry_count(entries)

    for entry in entries:

        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("version_id"), str)
            or not isinstance(entry.get("new_filename"), str)
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    "each entry must be an object with a string "
                    "'version_id' and a string 'new_filename'"
                )
            )

    dry_run = bool(data.get("dry_run", False))

    versions_dir = _notebook_versions_dir(file_path.name)

    results = []
    succeeded_count = 0
    failed_count = 0

    for entry in entries:

        version_id = entry["version_id"]
        new_filename = entry["new_filename"]
        overwrite = bool(entry.get("overwrite", False))

        try:

            entry_tags = entry.get("tags")
            normalized_entry_tags = (
                _validate_and_normalize_tags(entry_tags)
                if entry_tags is not None else None
            )

            entry_description = entry.get("description")
            normalized_entry_description = (
                _validate_and_normalize_description(entry_description)
                if entry_description is not None else None
            )

            _copy_notebook_version_to(
                file_path, versions_dir, version_id, new_filename, overwrite,
                dry_run=dry_run,
                tags=normalized_entry_tags, description=normalized_entry_description,
                expected_sha256=entry.get("expected_sha256"),
            )

            results.append({
                "version_id": version_id,
                "new_filename": new_filename,
                "status": "success",
            })
            succeeded_count += 1

        except HTTPException as exc:

            results.append({
                "version_id": version_id,
                "new_filename": new_filename,
                "status": "error",
                "detail": exc.detail,
            })
            failed_count += 1

    return {
        "status": "success",
        "dry_run": dry_run,
        "filename": filename,
        "results": results,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
    }


@router.post("/notebooks/{filename}/versions/{version_id}/restore")
@_lifecycle_audited("notebook.restore", name=lambda k, r: k.get("filename"), extra=lambda k, r: {"version_id": k.get("version_id")})
def restore_notebook_version(
    filename: str, version_id: str, dry_run: bool = False, expected_sha256: str = None,
):
    """Make a previously snapshotted version `filename`'s current content
    again, undoing one or more overwrites (POST
    /api/upload?overwrite=true).

    The content currently in place is itself snapshotted first (via the
    same _snapshot_current_notebook_version every overwrite already goes
    through) before being replaced by the requested version -- so
    restoring is itself undoable, exactly like the overwrite it's
    reversing, rather than a one-way trip that could just as easily lose
    work if the wrong version_id were picked.

    Held under _version_lock_for(filename) for the same reason
    rename_notebook's own check-then-write sequence is held under
    _rename_lock_for: without it, two concurrent restores of the same
    notebook could interleave their own snapshot-then-copy steps.

    "dry_run" (optional, default false) confirms `filename` and
    `version_id` both exist -- the exact same 404s a real restore would
    raise -- without actually snapshotting the current content or
    copying the version over it. POST /api/notebooks/versions/restore-
    batch's own "dry_run" already provides this same preview for
    restoring several different notebooks at once, but this single-
    notebook counterpart (the one every restore-batch entry itself
    ultimately reduces to) never picked it up -- a caller wanting to
    confirm a specific restore is even possible (e.g. `version_id` was
    typed correctly) before actually overwriting a notebook's current
    content had no way to check that short of doing the restore for
    real. The response's own "dry_run" field echoes back whether this
    call actually restored anything, the same convention every other
    "dry_run" response in this file already follows.

    "was_currently_compiled" is the identical flag DELETE
    /api/notebooks/{filename} already reports -- a restore overwrites
    `filename`'s own current content exactly like POST
    /api/upload?overwrite=true already does, with the identical
    staleness effect if it's the notebook currently backing
    GENERATED_DIR, but previously gave no signal of that at all short of
    a separate GET /api/notebooks call to check
    "notebook_changed_since_compile" for the same filename afterward.

    Also enforces MAX_TOTAL_STORAGE_BYTES, via _restore_notebook_version_
    onto's own identical check -- see its own docstring for the gap this
    closes (the exact write path POST /api/upload?overwrite=true's own
    check already covers for an ordinary overwrite, silently bypassed
    here before this fix).

    "expected_sha256" (optional query parameter), see
    _verify_expected_notebook_sha256 above, rejects the request with 400
    -- restoring nothing -- unless `filename`'s own *current* content
    still matches, checked before version_id is even resolved. Every
    other "expected_sha256" guard in this file protects a caller from
    acting on stale *source* content read purely by name (a compile, an
    inspect, a copy, a delete) -- this is the mirror case: a restore
    overwrites `filename`'s own current content with `version_id`'s own
    (itself immutable and content-addressed by version_id once
    snapshotted, so it needs no guard of its own), so what needs
    protecting here is the *destination* about to be discarded, not the
    source being applied. A caller who checked `filename`'s own current
    sha256 (e.g. to confirm nothing important had been overwritten since
    they last touched it) before restoring an old version over it had no
    way to guard against a concurrent edit -- another POST
    /api/upload?overwrite=true, or a different restore -- landing in
    between and silently being discarded by this restore instead of the
    content the caller actually verified. Restoring does snapshot
    whatever's currently in place first (see above), so a wrongly-
    clobbered edit is itself recoverable via a second restore -- but only
    for a caller who notices, which "expected_sha256" lets them avoid
    needing to in the first place.
    """

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    _verify_expected_notebook_sha256(file_path, expected_sha256)

    versions_dir = _notebook_versions_dir(file_path.name)

    version_path = _resolve_path_within(
        str(versions_dir), version_id, "notebook version"
    )

    if not version_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook version not found"
        )

    compiled_path, _, _, _ = _currently_compiled_notebook_metadata()

    was_currently_compiled = (
        compiled_path is not None and file_path.resolve() == compiled_path
    )

    if not dry_run:

        with _version_lock_for(file_path.name):

            _restore_notebook_version_onto(file_path, version_path)

    return {
        "status": "success",
        "filename": filename,
        "restored_version_id": version_id,
        "dry_run": dry_run,
        "was_currently_compiled": was_currently_compiled,
    }


@router.post("/notebooks/versions/restore-batch")
@_lifecycle_audited("notebook.restore", batch=True)
def restore_notebook_versions_batch(data: dict):
    """Roll back a caller-chosen set of *different* notebooks, each to its
    own specified snapshotted version, in one call.

    POST /api/notebooks/{filename}/versions/{version_id}/restore already
    restores a single notebook to a single version -- but a caller
    rolling back several notebooks at once after the same bad event (a
    batch upload that clobbered more than one notebook, or a deploy built
    from a bad compile) had no way to do that in one request: one POST
    .../restore call per notebook, same as before POST
    /api/notebooks/tags-batch and POST /api/notebooks/description-batch
    closed the identical gap for replacing several different notebooks'
    own tags/description at once.

    Takes "entries", a list of {"filename", "version_id"} objects -- the
    same shape POST /api/notebooks/tags-batch's own docstring already
    explains for a restore/replace-many-different-things-at-once
    operation: each entry names its own independent notebook *and* its
    own independent version_id, unlike the single shared "filenames" POST
    /api/notebooks/delete-batch takes for one identical operation applied
    to every one of them.

    "entries" itself (a non-empty list, each element an object with
    string "filename" and "version_id") is validated once, up front, as a
    400 covering the whole request, the same split
    set_notebook_tags_batch's own docstring already establishes between a
    malformed *shape* (this request's own fault) and a per-entry failure
    below. Each entry is then restored independently, reusing
    restore_notebook_version's own snapshot-current-then-copy sequence
    under that notebook's own _version_lock_for -- so a bad entry (an
    unknown filename or version_id) doesn't abort the rest of the batch,
    and two entries naming the same notebook can't interleave their own
    snapshot-then-copy steps. "results" reports one {"filename",
    "version_id", "status", ...} entry per input entry -- "success" (with
    that notebook's own "restored_version_id") or "error" (the same
    HTTPException detail restoring that one entry on its own would have
    raised, e.g. a 404 for an unknown filename or version_id) --
    "succeeded_count"/"failed_count" summarize "results" identically to
    every other batch endpoint here. The response is always 200: the
    batch request itself was handled, even if every entry in it failed.

    "dry_run" (optional, default false, in the request body) reports the
    exact same per-entry "results" a real batch would -- each entry's own
    "success" or "error" -- without restoring anything, the identical
    preview POST /api/notebooks/{filename}/versions/delete-batch's own
    "dry_run" already provides for deleting several versions at once.

    Each successful entry's own "was_currently_compiled" is the identical
    flag POST /api/notebooks/{filename}/versions/{version_id}/restore's
    own singular counterpart already reports -- see its own docstring for
    why. "compiled_path" itself is resolved once, before the loop, not
    once per entry -- it can't change mid-request (nothing here ever
    triggers a compile), so re-reading .compile_metadata.json for every
    entry would be pure repeated work for the same answer.

    Also enforces MAX_TOTAL_STORAGE_BYTES per entry (via the same shared
    _restore_notebook_version_onto both this and the singular restore
    call), reported as that one entry's own "error" rather than aborting
    the rest of the batch -- the identical per-entry isolation every
    other check in this loop already gets.

    Each entry's own optional "expected_sha256" is the identical
    concurrent-overwrite guard POST .../{version_id}/restore's own
    singular counterpart already applies to `filename`'s own current
    content before restoring over it -- this batch endpoint reused none
    of that check at all before now, even though the single-entry
    restore this reduces to already did. Checked before that entry's own
    version_id is even resolved, the same order the singular endpoint's
    own docstring already establishes; a mismatch fails only that one
    entry's own "error" result, with the identical 400 detail a
    standalone POST .../restore call would have raised, rather than
    aborting the rest of the batch.
    """

    entries = data.get("entries")

    if not isinstance(entries, list) or not entries:

        raise HTTPException(
            status_code=400,
            detail="entries must be a non-empty list of objects"
        )

    _validate_batch_entry_count(entries)

    for entry in entries:

        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("filename"), str)
            or not isinstance(entry.get("version_id"), str)
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    "each entry must be an object with a string "
                    "'filename' and a string 'version_id'"
                )
            )

    dry_run = bool(data.get("dry_run", False))

    compiled_path, _, _, _ = _currently_compiled_notebook_metadata()

    results = []
    succeeded_count = 0
    failed_count = 0

    for entry in entries:

        filename = entry["filename"]
        version_id = entry["version_id"]

        try:

            file_path = resolve_upload_path(filename)

            if not file_path.is_file():

                raise HTTPException(
                    status_code=404,
                    detail="Notebook file not found"
                )

            _verify_expected_notebook_sha256(file_path, entry.get("expected_sha256"))

            versions_dir = _notebook_versions_dir(file_path.name)

            version_path = _resolve_path_within(
                str(versions_dir), version_id, "notebook version"
            )

            if not version_path.is_file():

                raise HTTPException(
                    status_code=404,
                    detail="Notebook version not found"
                )

            was_currently_compiled = (
                compiled_path is not None and file_path.resolve() == compiled_path
            )

            if not dry_run:

                with _version_lock_for(file_path.name):

                    _restore_notebook_version_onto(file_path, version_path)

            results.append({
                "filename": filename,
                "version_id": version_id,
                "status": "success",
                "restored_version_id": version_id,
                "was_currently_compiled": was_currently_compiled,
            })
            succeeded_count += 1

        except HTTPException as exc:

            results.append({
                "filename": filename,
                "version_id": version_id,
                "status": "error",
                "detail": exc.detail,
            })
            failed_count += 1

    return {
        "status": "success",
        "dry_run": dry_run,
        "results": results,
        "succeeded_count": succeeded_count,
        "failed_count": failed_count,
    }


@router.delete("/notebooks/{filename}/versions/{version_id}")
@_lifecycle_audited("notebook.version_delete", name=lambda k, r: k.get("filename"), extra=lambda k, r: {"version_id": k.get("version_id")})
def delete_notebook_version(filename: str, version_id: str, dry_run: bool = False):
    """Permanently discard one of a notebook's snapshotted previous
    versions, by the "version_id" GET
    /api/notebooks/{filename}/versions already lists.

    _prune_notebook_versions (above) already discards a notebook's
    *oldest* snapshots once it accumulates more than MAX_NOTEBOOK_VERSIONS
    -- but that's an automatic, age-based eviction with no way for a
    caller to act sooner or more selectively: purging a specific
    snapshot immediately (e.g. one that turns out to contain something
    sensitive, without waiting for MAX_NOTEBOOK_VERSIONS more overwrites
    to age it out) or discarding a handful of known-bad snapshots to keep
    `versions list` legible had no way to happen at all short of waiting.

    Reuses _resolve_path_within for the same traversal protection
    GET/POST .../versions/{version_id} already apply to `version_id`, and
    _version_lock_for for the same reason restore_notebook_version's own
    write to this notebook's version history is already held under it --
    without it, this could race restore_notebook_version's own
    snapshot-then-copy sequence, deleting the very version_id it's in the
    middle of copying from.

    Deliberately narrower than DELETE /api/notebooks (which removes a
    notebook's version history *as a side effect* of removing the
    notebook itself): this only ever removes one snapshot, never the
    notebook it belongs to, and has no bulk/"delete every version"
    equivalent -- an operator wanting that already has it, via `versions
    list` piped into one call per version_id.

    "dry_run" (optional, default false) confirms `version_id` exists and
    reports the exact same "deleted_version_id" a real call would,
    without discarding it -- the identical preview POST
    /api/notebooks/{filename}/versions/delete-batch's own "dry_run"
    already provides for discarding several versions at once, applied
    here to this endpoint's own single version instead.
    """

    file_path = resolve_upload_path(filename)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    versions_dir = _notebook_versions_dir(file_path.name)

    version_path = _resolve_path_within(
        str(versions_dir), version_id, "notebook version"
    )

    if not version_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook version not found"
        )

    if not dry_run:

        with _version_lock_for(file_path.name):

            version_path.unlink()
            _remove_version_note(file_path.name, version_id)

    return {
        "status": "success",
        "dry_run": dry_run,
        "filename": filename,
        "deleted_version_id": version_id,
    }


def _verify_expected_notebook_sha256(content_path, expected_sha256):
    """Raise HTTPException(400) unless `expected_sha256` (when given) is
    exactly `content_path`'s own sha256 (see hash_notebook_file,
    backend/compiler.py) -- the same "did I get exactly the content I
    meant to" guard POST /api/upload's own "expected_sha256" already
    gives a caller writing a notebook, applied here to a caller reading
    one purely by name (POST /api/compile, /api/inspect, /api/validate,
    and GET .../versions/{version_id}/inspect).

    Without this, a caller that lists notebooks (or a duplicate group),
    notes a specific filename's sha256, then later compiles/inspects/
    validates that filename by name alone has no way to guard against a
    concurrent overwrite (POST /api/upload?overwrite=true, a rename onto
    this filename, ...) landing in between -- it would silently act on
    whatever content now sits under that name instead, with no error
    anywhere. This closes that race the same way "expected_sha256"
    already closes it for every upload/download pair in this file,
    checked before any of these four endpoints does real work.

    Compared case-insensitively against sha256's own always-lowercase
    hexdigest, the same tolerance every other "expected_sha256" check in
    this file already extends to a caller's own locally-computed value.
    """
    if expected_sha256 is None:
        return

    actual_sha256 = hash_notebook_file(str(content_path))

    if expected_sha256.lower() != actual_sha256:

        raise HTTPException(
            status_code=400,
            detail=(
                f"Notebook does not match expected_sha256: "
                f"expected {expected_sha256}, got {actual_sha256}"
            )
        )


@router.post("/inspect")
@_with_companion_files
def inspect_notebook_endpoint(
    data: dict
):
    """Inspect notebook and return extracted functions, dependencies, and
    any files already produced by a prior compile.

    Delegates to inspect_notebook_data (backend/inspector.py), which was
    written specifically to back a JSON endpoint like this one -- its
    docstring literally says "Perfect for FastAPI endpoints and frontend
    dashboards" -- but was never actually wired to any route. This
    endpoint previously duplicated a subset of that same parsing logic
    inline and only ever returned "functions", so callers had no way to
    get a notebook's third-party dependencies or the compiled output file
    list from the API at all.

    "expected_sha256" (optional), see _verify_expected_notebook_sha256
    above, rejects the request with 400 before inspecting anything if the
    notebook's current content doesn't match.

    "only"/"exclude" (each an optional list of function names, validated
    and composed the identical way POST /api/validate's own already are)
    restrict "functions", "endpoints", "reserved_name_conflicts", and
    "functions_without_docstrings" to whichever functions
    _filter_functions_by_name (backend/compiler.py) -- the exact function
    POST /api/compile itself calls -- would actually leave compiled.
    Every other endpoint in this file that previews a would-be compile
    (POST /api/validate, every artifact-preview endpoint, POST
    /api/compile itself) already accepts "only"/"exclude" so its own
    preview reflects a restricted compile rather than an unrestricted
    one; this was the one "preview what compiling will do" endpoint left
    out, so `POST /api/compile {"only": [...]}` and `POST /api/inspect
    {"notebook_path": ...}` against the identical notebook disagreed
    about how many endpoints the notebook actually produces, with no way
    to preview the restricted count without compiling for real first. An
    unrecognized name in "only"/"exclude" is rejected with 400, the same
    "fail loudly on a typo'd name" behavior a real compile already has;
    "only" and "exclude" both given is rejected with 400 too, before a
    single notebook is even read. "dependencies", "apt_packages",
    "generated_files", "skipped_functions", "private_functions",
    "excluded_imports", and "duplicate_functions" are deliberately left
    untouched -- they describe the notebook's own content and directives,
    not which functions end up with an endpoint, the identical
    "notebook-level fact, not endpoint-level" reasoning
    print_compile_summary's own identical "only"/"exclude" handling
    (backend/inspector.py) already follows for the CLI's own `compile`/
    `serve` output.
    """

    notebook_path = data.get(
        "notebook_path"
    )

    if not notebook_path:

        raise HTTPException(
            status_code=400,
            detail="notebook_path is required"
        )

    only = data.get("only")
    exclude = data.get("exclude")
    tags = data.get("tags")
    expected_sha256 = data.get("expected_sha256")

    if expected_sha256 is not None and not isinstance(expected_sha256, str):

        raise HTTPException(
            status_code=400,
            detail="expected_sha256 must be a string"
        )

    for field_name, field_value in (("only", only), ("exclude", exclude)):

        if field_value is not None and (
            not isinstance(field_value, list)
            or not all(isinstance(item, str) for item in field_value)
        ):
            raise HTTPException(
                status_code=400,
                detail=f"{field_name} must be a list of strings"
            )

    # Mirrors POST /api/compile's own identical "tags" validation -- see
    # apply_tag_selection below for the gap this closes here too.
    if tags is not None and (
        not isinstance(tags, list)
        or not all(isinstance(tag, str) and tag for tag in tags)
    ):
        raise HTTPException(
            status_code=400,
            detail="tags must be a list of non-empty strings"
        )

    if only and exclude:

        raise HTTPException(
            status_code=400,
            detail="only and exclude can't both be given -- choose one."
        )

    full_path = resolve_upload_path(notebook_path)

    # .is_file(), not the previous .exists() -- confirmed exploitable:
    # .exists() is also true for a directory, and UPLOAD_DIR itself is a
    # valid, in-bounds resolution target for notebook_path (e.g. "."
    # resolves right back to it via resolve_upload_path). The
    # load_notebook call just below raises IsADirectoryError (an OSError
    # subclass) for one, which isn't in MALFORMED_NOTEBOOK_ERRORS -- so it
    # propagated completely unhandled, past both try blocks in this
    # function, into FastAPI's generic, detail-free 500. Every other
    # route in this file that resolves a client-supplied path to a file
    # it's about to read already checks .is_file() before doing so
    # (get_notebook, delete_notebook, rename_notebook,
    # get_generated_file) -- this endpoint (and POST /api/compile, just
    # below) were the two exceptions.
    if not full_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    _verify_expected_notebook_sha256(full_path, expected_sha256)

    try:

        load_notebook(str(full_path))

    except MALFORMED_NOTEBOOK_ERRORS as e:

        raise HTTPException(
            status_code=400,
            detail=f"Uploaded file is not a valid Jupyter notebook: {_public_error_text(e)}"
        )

    try:

        # inspect_notebook_data's "generated_files" field walks
        # GENERATED_DIR (see _list_generated_files in backend/inspector.py)
        # -- every other route that reads GENERATED_DIR's compiled output
        # already holds COMPILE_LOCK while doing so (POST
        # /api/export-openapi, POST /api/export-sdk, POST /api/deploy,
        # GET /api/download, GET /api/generated/{filename} -- see
        # COMPILE_LOCK in backend/compiler.py), but this endpoint held it
        # nowhere. Without it, a concurrent POST /api/compile racing this
        # on another thread runs clear_stale_export_artifacts as part of
        # every recompile, which rmtree's the sdk/ subdirectory --
        # os.walk (inside _list_generated_files) can raise
        # FileNotFoundError if that subdirectory is removed out from
        # under it mid-walk, an avoidable 500 for what both call this
        # endpoint's own "preview what compiling will do" step.
        with COMPILE_LOCK:

            inspection = inspect_notebook_data(
                str(full_path),
                GENERATED_DIR
            )

            # GENERATED_DIR holds one compile's output. When it was produced from a
            # different notebook, those files are not this notebook's: reporting them
            # would claim a generation that never happened.
            compiled_source = _currently_compiled_notebook_metadata()[0]

        if compiled_source is not None and compiled_source != full_path.resolve():
            inspection["generated_files"] = []
            inspection["generated_files_status"] = "other_notebook"
        else:
            inspection["generated_files_status"] = (
                "generated" if inspection["generated_files"] else "none"
            )

        # The notebook's own per-notebook app (POST /api/compile with
        # per_notebook) is reported when the shared directory holds nothing of it.
        inspection["per_notebook_app"] = _per_notebook_app_info(full_path.name, full_path)
        inspection["startup_warnings"] = startup_warning_lines(inspection)
        if inspection["per_notebook_app"] and inspection["generated_files_status"] != "generated":
            with COMPILE_LOCK:
                own = inspect_notebook_data(
                    str(full_path), _generated_root(full_path.name)
                )["generated_files"]
            if own:
                inspection["generated_files"] = own
                inspection["generated_files_status"] = "generated"

    except Exception as e:

        raise HTTPException(
            status_code=500,
            detail=f"Inspection error: {str(e)}"
        )

    if tags:

        try:

            only, exclude = apply_tag_selection(str(full_path), tags, only, exclude)

        except ValueError as e:

            raise HTTPException(
                status_code=400,
                detail=str(e)
            )

    if only or exclude:

        try:

            kept_names = {
                func["name"]
                for func in _filter_functions_by_name(inspection["functions"], only, exclude)
            }

        except ValueError as e:

            raise HTTPException(
                status_code=400,
                detail=str(e)
            )

        inspection["functions"] = [
            func for func in inspection["functions"] if func["name"] in kept_names
        ]
        inspection["endpoints"] = [
            endpoint for endpoint in inspection["endpoints"]
            if endpoint["path"].lstrip("/") in kept_names
        ]
        inspection["reserved_name_conflicts"] = [
            name for name in inspection["reserved_name_conflicts"] if name in kept_names
        ]
        inspection["functions_without_docstrings"] = [
            name for name in inspection["functions_without_docstrings"] if name in kept_names
        ]

    return {
        "status": "success",
        **inspection
    }


def _resolve_preview_content_path(notebook_path, version_id=None):
    """Resolve the file POST /api/validate, /api/requirements-preview,
    /api/app-preview, and /api/curl-preview should each read
    `notebook_path`'s content from -- its own current content, or, with
    `version_id` given, one of its previously snapshotted versions
    instead.

    resolve_upload_path (which every one of those four already calls for
    "notebook_path") deliberately rejects any value with a directory
    component of its own (see its own docstring) -- so none of them could
    previously be pointed at a version snapshot at all: those live under
    UPLOAD_DIR/.versions/<filename>/, not directly inside UPLOAD_DIR as a
    flat filename. inspect_notebook_version and
    .../versions/{version_id}/diff (above) already closed this identical
    gap for POST /api/inspect and for diffing a version against something
    else; before this, answering "would this old version still validate/
    compile cleanly, and what would its requirements.txt/app.py/curl
    commands actually look like" meant first POST
    .../versions/{version_id}/restore-ing it over the notebook's own
    current content (destructive, even though restoring is itself
    undoable) or GET .../versions/{version_id} downloading it locally
    just to run the CLI's own local equivalents against that copy.

    `version_id` reuses the exact same _resolve_path_within traversal
    protection GET/POST .../versions/{version_id}[/...] already apply to
    it. Raises the identical 404s each of these four endpoints already
    raised for a missing `notebook_path` on its own (now also covering an
    unknown `version_id` once one is given), so an invalid version_id
    doesn't read back as a different failure mode than an invalid
    notebook_path always has.
    """

    file_path = resolve_upload_path(notebook_path)

    if not file_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    if version_id is None:
        return file_path

    versions_dir = _notebook_versions_dir(file_path.name)

    version_path = _resolve_path_within(
        str(versions_dir), version_id, "notebook version"
    )

    if not version_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook version not found"
        )

    return version_path


@router.post("/validate")
@_with_companion_files
def validate_notebook_endpoint(
    data: dict
):
    """CI-friendly pass/warn/fail verdict on whether a notebook already
    uploaded to this dashboard would compile cleanly -- without actually
    compiling it, or touching GENERATED_DIR at all.

    The CLI's own local `validate` already does exactly this (see
    _dispatch_core_command in cli.py) for a notebook on the caller's own
    filesystem, reusing inspect_notebook_data's existing
    "reserved_name_conflicts"/"skipped_functions" checks rather than a
    separate pass -- but there was no equivalent for a notebook already
    living on a running dashboard: a CI pipeline (or any other caller)
    that uploads a notebook here first had to either run `remote-compile`
    just to find out whether it would fail (mutating GENERATED_DIR, and
    the currently-compiled app along with it, just to ask a yes/no
    question), or download the notebook back down to disk purely to run
    the local `validate` against that downloaded copy.

    "status" is "fail" when the notebook has a reserved-name conflict
    (compilation would fail outright), "warn" when it has skipped
    functions but "strict" wasn't passed (compilation would still
    succeed for every other function), or "pass" otherwise -- identical
    to the CLI's own local verdict logic, so a caller sees the same
    answer regardless of which one it asks. Unlike sys.exit(1)/
    sys.exit(2) there, a "warn"/"fail" verdict here is still a normal 200
    response: the notebook itself failing this check is an expected,
    valid outcome of asking the question, not a server error -- the same
    reasoning GET /api/notebooks' own "currently_compiled" already
    follows for reporting a fact about a notebook's state rather than
    raising over it.

    "version_id" (optional, see _resolve_preview_content_path above) runs
    this same check against one of "notebook_path"'s own previously
    snapshotted versions instead of its current content -- e.g. to check
    whether an old version would still validate cleanly before POST
    .../versions/{version_id}/restore-ing it back over the notebook's
    current content.

    "only"/"exclude" (validated the same way POST /api/app-preview's own
    identical fields already are) narrow "reserved_name_conflicts" to
    just the names that would still actually be compiled under them,
    the same way compile_notebook_to_api itself already applies
    only/exclude *before* generate_fastapi_code's own reserved-name
    check (see _filter_functions_by_name, backend/compiler.py). Before
    this, a notebook with a reserved-name-conflicting function (e.g. one
    named "health_check") always reported "status": "fail" here, even
    for a caller whose own intended compile passes "exclude":
    ["health_check"] and would succeed cleanly -- this endpoint's own
    "would this notebook compile cleanly" promise silently didn't hold
    for a filtered compile, the identical drift POST /api/curl-preview's
    own missing only/exclude support used to let it happen for. Omitted,
    every function is considered, exactly as before either existed.
    "skipped_functions" is deliberately left unfiltered -- the identical
    choice POST /api/compile's own response already makes for its
    otherwise-identical "skipped_functions" field, since a skipped
    function was never a candidate to become an endpoint in the first
    place, whether or not only/exclude names it.

    "tags" (optional, a list of OpenAPI tags -- see apply_tag_selection,
    backend/inspector.py) narrows "only"/"exclude" the same way POST
    /api/compile's own identical field already does, before the
    reserved-name-conflict filtering above -- previously missing here
    even though this endpoint's whole job is predicting what a compile
    of the same selection would do.

    "duplicate_functions" (see inspect_notebook_data's own field of the
    same name, backend/inspector.py) also contributes to "status" the
    same way "skipped_functions" does: "warn" without "strict", "fail"
    with it. A notebook defining the same function name more than once
    still compiles cleanly (deduplicate_functions_by_name silently keeps
    only the last definition), but that's exactly the kind of accidental
    footgun -- a copy-pasted cell, a typo'd name reused by mistake -- a
    CI validation gate exists to catch before it ships, not silently wave
    through as "pass" alongside a real compile-time failure like a
    reserved-name conflict.

    "requirements_conflict" (null when there's no conflict) contributes
    to "status" the same unconditional way "reserved_name_conflicts"
    does -- always "fail", never gated by "strict" -- via
    _extract_explicit_requirements (backend/compiler.py), which raises
    when two different "# notebook-to-api: requires" directives name the
    same package (e.g. "requires numpy==1.24.0" and "requires
    numpy==1.26.0" in different cells): pip refuses two requirements for
    the same package, so a notebook with this conflict is guaranteed to
    fail the very next real compile. POST /api/compile and POST
    /api/requirements-preview already surface this as a 400; this
    endpoint's own "would this notebook compile cleanly" promise
    previously didn't hold for it at all, always reporting "pass" for a
    notebook that would actually never compile.

    "expected_sha256" (optional), see _verify_expected_notebook_sha256
    above, rejects the request with 400 before validating anything if the
    resolved content ("notebook_path"'s current content, or "version_id"'s
    snapshot when given) doesn't match.
    """

    notebook_path = data.get(
        "notebook_path"
    )

    if not notebook_path:

        raise HTTPException(
            status_code=400,
            detail="notebook_path is required"
        )

    strict = bool(data.get("strict", False))
    version_id = data.get("version_id")
    only = data.get("only")
    exclude = data.get("exclude")
    tags = data.get("tags")
    expected_sha256 = data.get("expected_sha256")

    if expected_sha256 is not None and not isinstance(expected_sha256, str):

        raise HTTPException(
            status_code=400,
            detail="expected_sha256 must be a string"
        )

    for field_name, field_value in (("only", only), ("exclude", exclude)):

        if field_value is not None and (
            not isinstance(field_value, list)
            or not all(isinstance(item, str) for item in field_value)
        ):
            raise HTTPException(
                status_code=400,
                detail=f"{field_name} must be a list of strings"
            )

    # Mirrors POST /api/compile's own identical "tags" validation -- see
    # its docstring for the "would this notebook compile cleanly" gap
    # this closes here too: without it, a reserved-name conflict or
    # skipped/duplicate function outside a caller's intended tag
    # selection always reported "fail"/"warn", even when the tag-scoped
    # compile it's meant to predict would succeed cleanly.
    if tags is not None and (
        not isinstance(tags, list)
        or not all(isinstance(tag, str) and tag for tag in tags)
    ):
        raise HTTPException(
            status_code=400,
            detail="tags must be a list of non-empty strings"
        )

    if only and exclude:

        raise HTTPException(
            status_code=400,
            detail="only and exclude can't both be given -- choose one."
        )

    full_path = _resolve_preview_content_path(notebook_path, version_id)

    _verify_expected_notebook_sha256(full_path, expected_sha256)

    try:

        notebook = load_notebook(str(full_path))

    except MALFORMED_NOTEBOOK_ERRORS as e:

        raise HTTPException(
            status_code=400,
            detail=f"Uploaded file is not a valid Jupyter notebook: {_public_error_text(e)}"
        )

    # Held for the same reason POST /api/inspect's identical
    # inspect_notebook_data call already is -- see its own docstring: a
    # concurrent POST /api/compile's clear_stale_export_artifacts can
    # rmtree the sdk/ subdirectory this call's own "generated_files"
    # field walks, mid-walk.
    with COMPILE_LOCK:

        inspection = inspect_notebook_data(
            str(full_path),
            GENERATED_DIR
        )

    # Narrows only/exclude before the reserved-name-conflict filtering
    # below, exactly like an explicit "only"/"exclude" already does.
    if tags:

        try:

            only, exclude = apply_tag_selection(
                str(full_path), tags, only, exclude
            )

        except ValueError as e:

            raise HTTPException(
                status_code=400,
                detail=str(e)
            )

    reserved_name_conflicts = inspection["reserved_name_conflicts"]
    skipped_functions = inspection["skipped_functions"]
    duplicate_functions = inspection["duplicate_functions"]

    if only or exclude:

        try:

            kept_names = {
                func["name"]
                for func in _filter_functions_by_name(inspection["functions"], only, exclude)
            }

        except ValueError as e:

            raise HTTPException(
                status_code=400,
                detail=str(e)
            )

        reserved_name_conflicts = [
            name for name in reserved_name_conflicts if name in kept_names
        ]

    # A conflicting "# notebook-to-api: requires" directive (see
    # _extract_explicit_requirements, backend/compiler.py) always fails a
    # real compile -- POST /api/compile, POST /api/requirements-preview,
    # and every other endpoint that actually calls
    # _extract_explicit_requirements already surface this as a 400 -- but
    # this endpoint's own "would this notebook compile cleanly" check
    # never called it at all, so a notebook with two conflicting
    # "requires" directives always reported "status": "pass" here despite
    # being guaranteed to fail the very next POST /api/compile or
    # POST /api/deploy. Reported as "requirements_conflict" (the caught
    # ValueError's own message, null when there's no conflict) rather
    # than a 400: the notebook itself failing this specific check is
    # exactly the kind of expected, valid outcome this endpoint's own
    # docstring already says a reserved-name conflict is, not a server
    # error. Always blocking (not gated by "strict", the same way
    # "reserved_name_conflicts" isn't) -- a requirements conflict is a
    # hard compile failure, not a soft footgun like a skipped/duplicate
    # function.
    code_cells = [
        cell for cell in extract_code_cells(notebook)
        if is_parseable_python(cell)
    ]

    try:
        _extract_explicit_requirements(code_cells)
        requirements_conflict = None
    except ValueError as e:
        requirements_conflict = str(e)

    # A notebook (or an only/exclude/tags selection) that leaves no endpoint
    # at all still compiles "successfully", into an app with no routes --
    # which used to validate as a clean "pass". A warning, or a failure
    # under "strict", the same treatment a skipped function gets.
    no_endpoints = (
        len(kept_names) if (only or exclude) else len(inspection["functions"])
    ) == 0

    has_blocking_issues = (
        bool(reserved_name_conflicts)
        or requirements_conflict is not None
        or (strict and (bool(skipped_functions) or bool(duplicate_functions) or no_endpoints))
    )
    has_warnings = (
        bool(skipped_functions) or bool(duplicate_functions) or no_endpoints
    ) and not has_blocking_issues

    if has_blocking_issues:
        status = "fail"
    elif has_warnings:
        status = "warn"
    else:
        status = "pass"

    return {
        "status": status,
        "notebook": notebook_path,
        "version_id": version_id,
        "reserved_name_conflicts": reserved_name_conflicts,
        "skipped_functions": skipped_functions,
        "duplicate_functions": duplicate_functions,
        "requirements_conflict": requirements_conflict,
        # Informational, never part of "status" -- the same fields GET
        # /api/validate-all already reports per notebook, which this
        # single-notebook check previously lacked.
        "deprecated_functions": inspection["deprecated_functions"],
        "past_sunset_functions": past_sunset_functions(
            inspection["deprecated_functions"]
        ),
        # Informational too: every timeout directive -- see
        # inspect_notebook_data.
        "timeout_overrides": inspection["timeout_overrides"],
        "rate_limit_overrides": inspection["rate_limit_overrides"],
        "cache_overrides": inspection["cache_overrides"],
        "ignored_cache_directives": inspection["ignored_cache_directives"],
        "unrecognized_directives": inspection["unrecognized_directives"],
        "import_time_hazards": inspection["import_time_hazards"],
        "cells_with_errors": inspection["cells_with_errors"],
        "no_endpoints": no_endpoints,
        **_diagnostic_fields(inspection),
    }


@router.get("/validate-all")
def validate_all_notebooks(
    strict: bool = False, tag: str = None, sha256: str = None,
    tags: str = None, tags_match: str = "any",
    modified_after: str = None, modified_before: str = None,
    limit: int = None, offset: int = 0,
    format: str = "json", checksums: bool = False, status: str = None,
    sunset_within_days: int = None,
):
    """Run the identical pass/warn/fail check POST /api/validate already
    performs for one notebook, across every notebook already uploaded to
    this dashboard at once.

    POST /api/validate answers "would this one notebook compile cleanly"
    without a caller needing to already suspect which notebook to ask
    about -- but a CI job wanting to catch a reserved-name conflict or a
    newly-broken function *anywhere* in the catalog before it's compiled
    and deployed had no way to ask that in one call: it would have to
    already know every uploaded filename (a separate GET /api/notebooks)
    and then issue one POST /api/validate per name, aborting its own loop
    early only by choice, and stitching the per-notebook verdicts back
    together itself.

    Deliberately does NOT silently skip a notebook that fails to parse at
    all, the way GET /api/functions' own search across every notebook
    already does for a malformed one -- that precedent exists there
    because a parse failure is incidental to what that endpoint is
    answering (which notebooks define a matching function); here, a
    notebook that can't even be parsed is exactly the kind of problem
    this endpoint exists to surface, so it's reported as its own "fail"
    result (with a "detail" explaining why) rather than dropped from the
    report entirely.

    "strict" applies uniformly to every notebook, the same single flag
    POST /api/validate itself takes -- there's no per-notebook override.

    "tag" (optional) scopes the scan to only notebooks currently carrying
    that exact tag, the same exact-match GET /api/notebooks?tag= and GET
    /api/functions?tag= already filter by -- a CI job that only cares
    about, say, its "production" notebooks previously had to validate
    the entire catalog and filter the response down client-side
    afterward. Applied before a notebook is even parsed, so an
    out-of-tag notebook (including one that would otherwise fail to
    parse) never contributes a result or counts toward
    pass_count/warn_count/fail_count at all.

    "tags" (optional, a comma-separated list) plus "tags_match" ("any",
    the default -- an OR, or "all" -- an AND) scope the scan the way
    "tag" does but across several tags at once, the identical pair GET
    /api/notebooks, GET /api/notebooks/duplicates, GET
    /api/notebooks/storage, DELETE /api/notebooks, GET
    /api/notebooks/export, DELETE /api/notebooks/versions and POST
    /api/notebooks/duplicates/resolve already accept. Before this, a CI
    job wanting "only my notebooks tagged both 'production' and 'v2'"
    (an AND), or the "staging'-or-'canary'" equivalent (an OR), could not
    express that scope here at all -- only one exact "tag" -- so it had
    to validate the entire catalog and filter the response down
    client-side by re-fetching each result's own tags separately.
    Composes with "tag"/"sha256"/"modified_*" as an AND, and is applied
    before a notebook is even parsed, the same "out-of-scope notebook
    never contributes a result" treatment "tag" above already gets; an
    unrecognized "tags_match" is rejected with 400 before a single
    notebook is read.

    "sha256" (optional) scopes the scan to at most the notebook(s) whose
    exact content hashes to this digest -- the same exact-content-match
    filter GET /api/notebooks?sha256=/GET /api/functions?sha256=/GET
    /api/notebooks/duplicates?sha256= already offer, applied here for the
    identical reason "tag" above is: a CI job that already has a hash in
    hand (read back from GET /api/notebooks/duplicates, say, after
    finding a duplicate-content group and wanting to re-validate just
    that exact content) can't reach it by "tag" alone, since a group's
    own copies commonly carry different tags, or none at all, and a
    notebook can be renamed or re-uploaded under a different filename
    between validations, at which point "tag" (or a remembered filename)
    can no longer answer "was *this exact content* actually
    revalidated". Composes with "tag" as an AND, and is applied before a
    notebook is even parsed, the same "out-of-scope notebook never
    contributes a result" treatment "tag" above already gets.

    "modified_after"/"modified_before" (each an optional ISO 8601
    datetime, see _parse_iso_datetime_query_param) scope the scan the
    identical way GET /api/functions'/GET /api/notebooks/search-content's/
    GET /api/notebooks/duplicates' own "modified_after"/"modified_before"
    already do -- to only notebooks whose own file mtime falls on or
    after/on or before that instant, inclusive on both ends, composing
    with "tag"/"sha256" as an AND. Before this, a CI job wanting to
    re-validate just the notebooks touched in a specific incident window
    -- narrowing down which recent change actually introduced a reserved-
    name conflict, say -- had no way to scope this endpoint's own scan to
    that window at all, only the entire catalog. A naive value (no UTC
    offset) is assumed to already be UTC; "modified_after" later than
    "modified_before" is rejected with 400, the same way it already is
    for GET /api/notebooks' own identical pair.

    "limit"/"offset" page the returned "results" the identical way GET
    /api/notebooks' own "limit"/"offset" already page the notebook
    catalog -- before this, a large catalog always validated (and
    returned a result for) every notebook in one response, with no way
    to page through it. Applied last, after every "tag"-matching notebook
    has already been validated (still needed in full to compute
    "pass_count"/"warn_count"/"fail_count" correctly) -- a negative
    "offset" is rejected with 400 and a non-positive "limit" the same way
    GET /api/notebooks' own do. "pass_count"/"warn_count"/"fail_count"
    (and "result_count") always reflect every "tag"-matching notebook,
    never just the current page, the same "totals describe the whole
    matching set" reasoning GET /api/notebooks/storage's own identically-
    paginated running totals already follow.

    "format" (optional, default "json") returns "csv" instead -- the same
    "csv"/"json" choice every catalog-wide report in this file already
    offers, applied here to feed a CI job's own audit trail or a
    spreadsheet straight from this endpoint instead of reshaping the JSON
    response by hand. Applies to the exact same already-filtered,
    already-paginated "results" the "json" response would return, so
    "strict"/"tag"/"limit"/"offset" compose with "format" identically.
    Column order is "filename,status,reserved_name_conflicts,
    skipped_functions,duplicate_functions,requirements_conflict,detail"
    -- one row per notebook (not one per conflict/skipped/duplicate
    function): each of "reserved_name_conflicts"/"duplicate_functions"
    is every name joined with "; ", and "skipped_functions" is every
    "<name>: <reason>" joined the same way, so a notebook with several of
    any of them still fits in a single row instead of the
    "duplicates"/"functions" CSVs' own one-row-per-leaf-entry convention,
    which would otherwise repeat "filename"/"status" across rows for no
    benefit here. An unrecognized
    "format" is rejected with 400 before a single notebook is even read.

    "checksums" (optional, default false) additionally pairs each
    "results" entry with its own "sha256" -- the identical opt-in GET
    /api/notebooks, GET /api/functions, and GET
    /api/notebooks/search-content already provide, reusing "sha256"'s
    own filter hash when both are given rather than hashing twice. A CI
    caller whose scan turns up several failing/warning notebooks had no
    way to tell which were byte-identical (e.g. to feed the duplicates
    into GET /api/notebooks/duplicates?sha256=) without a separate GET
    /api/notebooks?checksums=true round trip per result. CSV export
    gains a matching "sha256" column only when "checksums" is given.

    "status" (optional, a comma-separated subset of "pass", "warn",
    "fail") keeps only results with one of those verdicts -- e.g.
    "status=fail" for "which notebooks are actually broken", instead of
    a CI job fetching (and paging through) every passing notebook too
    just to find the few that aren't. Applied after each notebook has
    been validated but before "limit"/"offset" page the results, so
    paging walks only the matching set and "result_count" is the number
    of matching results. "pass_count"/"warn_count"/"fail_count"
    deliberately stay whole-scan totals (still narrowed by
    "tag"/"sha256"/"modified_*", never by "status"), the same "totals
    describe the whole scanned set, never just one page/filter of it"
    reasoning GET /api/notebooks/storage's own running totals follow --
    so a caller filtering to "fail" can still see how many passed. An
    unrecognized value is rejected with 400 before a notebook is read.

    Each result also carries "deprecated_functions" -- the identical
    {name: reason_or_None} dict inspect_notebook_data's own field of the
    same name already reports for that one notebook (read here for free,
    since this endpoint already calls inspect_notebook_data per notebook
    for "reserved_name_conflicts"/"skipped_functions"/
    "duplicate_functions") -- and the response's own top-level
    "deprecated_notebook_count" totals how many *scanned* notebooks have
    at least one ("pass"/"warn"/"fail" alike, and never narrowed by
    "status", the same whole-scan-total treatment "pass_count"/
    "warn_count"/"fail_count" already get). Before this, a CI job (or an
    operator) already running this catalog-wide scan had no way to also
    learn "which of my notebooks currently expose a deprecated endpoint"
    without a separate POST /api/inspect per notebook.
    """

    if format not in ("json", "csv"):

        raise HTTPException(
            status_code=400,
            detail="format must be 'json' or 'csv'"
        )

    status_filter = None

    if status:

        status_filter = {v.strip() for v in status.split(",") if v.strip()}

        unknown_statuses = status_filter - {"pass", "warn", "fail"}

        if unknown_statuses:

            raise HTTPException(
                status_code=400,
                detail=(
                    "status must be a comma-separated list of 'pass', "
                    f"'warn', or 'fail', not {sorted(unknown_statuses)}"
                )
            )

    if offset < 0:

        raise HTTPException(
            status_code=400,
            detail="offset must be a non-negative integer"
        )

    if limit is not None and limit <= 0:

        raise HTTPException(
            status_code=400,
            detail="limit must be a positive integer"
        )

    if tags_match not in ("any", "all"):

        raise HTTPException(
            status_code=400,
            detail="tags_match must be 'any' or 'all'"
        )

    tags_filter = (
        {t.strip() for t in tags.split(",") if t.strip()} if tags else None
    )

    modified_after_dt = _parse_iso_datetime_query_param(modified_after, "modified_after")
    modified_before_dt = _parse_iso_datetime_query_param(modified_before, "modified_before")

    if (
        modified_after_dt is not None and modified_before_dt is not None
        and modified_after_dt > modified_before_dt
    ):
        raise HTTPException(
            status_code=400,
            detail="modified_after must not be later than modified_before"
        )

    upload_root = Path(UPLOAD_DIR)

    results = []
    pass_count = 0
    warn_count = 0
    fail_count = 0
    deprecated_notebook_count = 0
    # A deprecated function whose own "sunset: YYYY-MM-DD" (the date the
    # compiled app sends as its RFC 8594 Sunset header) is today or
    # earlier, but which is still in the notebook -- a promised removal
    # that was missed. Detectable here from source alone, before any
    # compiled app is even running (unlike `app-deprecations
    # --fail-if-past-sunset`, which needs a live deployment). UTC, the
    # same timezone the Sunset header itself is expressed in.
    past_sunset_notebook_count = 0
    today_utc = datetime.now(timezone.utc).date().isoformat()

    # ?sunset_within_days=N: deprecated functions whose sunset date is
    # still ahead but within the next N days (inclusive) -- the removals
    # coming due soon, so they can be scheduled before they turn into
    # past_sunset_functions above. Omitted entirely unless asked for.
    if sunset_within_days is not None and sunset_within_days < 0:
        raise HTTPException(
            status_code=400,
            detail="sunset_within_days must be zero or a positive number of days.",
        )
    upcoming_sunset_notebook_count = 0
    upcoming_cutoff = (
        (datetime.now(timezone.utc).date() + timedelta(days=sunset_within_days)).isoformat()
        if sunset_within_days is not None else None
    )

    for entry in sorted(upload_root.iterdir()):

        if not (entry.is_file() and entry.suffix == ".ipynb"):
            continue

        if tag and tag not in _read_notebook_tags(entry.name):
            continue

        if tags_filter is not None:

            notebook_tags_set = set(_read_notebook_tags(entry.name))

            if tags_match == "all":
                if not tags_filter.issubset(notebook_tags_set):
                    continue
            elif not tags_filter & notebook_tags_set:
                continue

        entry_sha256 = hash_notebook_file(entry) if (sha256 or checksums) else None

        if sha256 and entry_sha256 != sha256:
            continue

        if modified_after_dt is not None or modified_before_dt is not None:

            entry_modified_at = datetime.fromtimestamp(
                entry.stat().st_mtime, tz=timezone.utc
            )

            if modified_after_dt is not None and entry_modified_at < modified_after_dt:
                continue

            if modified_before_dt is not None and entry_modified_at > modified_before_dt:
                continue

        try:

            notebook = load_notebook(str(entry))

        except MALFORMED_NOTEBOOK_ERRORS as e:

            malformed_result = {
                "filename": entry.name,
                "status": "fail",
                "reserved_name_conflicts": [],
                "skipped_functions": [],
                "duplicate_functions": [],
                "requirements_conflict": None,
                "unrecognized_directives": [],
                "ignored_cache_directives": [],
                "import_time_hazards": [],
                "cells_with_errors": [],
                "inferred_background": [],
                "startup_warnings": [],
                "detail": f"Uploaded file is not a valid Jupyter notebook: {_public_error_text(e)}",
            }
            if checksums:
                malformed_result["sha256"] = entry_sha256
            results.append(malformed_result)
            fail_count += 1
            continue

        # Held per-notebook, not once around this whole loop, for the
        # same reason POST /api/validate's identical inspect_notebook_data
        # call already holds it (see that endpoint's own comment): a
        # concurrent POST /api/compile's clear_stale_export_artifacts can
        # rmtree the sdk/ subdirectory this walks, mid-walk. Scoping it
        # per notebook instead of around the whole loop lets a concurrent
        # compile still interleave between notebooks rather than blocking
        # on this endpoint for as long as the entire catalog takes to walk.
        with COMPILE_LOCK:

            inspection = inspect_notebook_data(str(entry), GENERATED_DIR)

        reserved_name_conflicts = inspection["reserved_name_conflicts"]
        skipped_functions = inspection["skipped_functions"]
        duplicate_functions = inspection["duplicate_functions"]

        # See POST /api/validate's own identical check (and its
        # docstring's own "requirements_conflict" paragraph) for why this
        # is here at all -- a conflicting "# notebook-to-api: requires"
        # directive always fails a real compile, but was never checked by
        # this endpoint's own pass/warn/fail verdict before this.
        code_cells = [
            cell for cell in extract_code_cells(notebook)
            if is_parseable_python(cell)
        ]

        try:
            _extract_explicit_requirements(code_cells)
            requirements_conflict = None
        except ValueError as e:
            requirements_conflict = str(e)

        no_endpoints = not inspection["functions"]

        has_blocking_issues = (
            bool(reserved_name_conflicts)
            or requirements_conflict is not None
            or (strict and (bool(skipped_functions) or bool(duplicate_functions) or no_endpoints))
        )
        has_warnings = (
            bool(skipped_functions) or bool(duplicate_functions) or no_endpoints
        ) and not has_blocking_issues

        if has_blocking_issues:
            status = "fail"
            fail_count += 1
        elif has_warnings:
            status = "warn"
            warn_count += 1
        else:
            status = "pass"
            pass_count += 1

        deprecated_functions = inspection["deprecated_functions"]

        if deprecated_functions:
            deprecated_notebook_count += 1

        past_sunset_functions = {}
        for name, reason in deprecated_functions.items():
            sunset = _deprecation_sunset_date(reason)
            if sunset and sunset <= today_utc:
                past_sunset_functions[name] = sunset

        if past_sunset_functions:
            past_sunset_notebook_count += 1

        upcoming_sunset_functions = {}
        if upcoming_cutoff is not None:
            for name, reason in deprecated_functions.items():
                sunset = _deprecation_sunset_date(reason)
                if sunset and today_utc < sunset <= upcoming_cutoff:
                    upcoming_sunset_functions[name] = sunset
            if upcoming_sunset_functions:
                upcoming_sunset_notebook_count += 1

        result = {
            "filename": entry.name,
            "status": status,
            "reserved_name_conflicts": reserved_name_conflicts,
            "skipped_functions": skipped_functions,
            "duplicate_functions": duplicate_functions,
            "requirements_conflict": requirements_conflict,
            "deprecated_functions": deprecated_functions,
            "past_sunset_functions": past_sunset_functions,
            # Informational, never part of "status" -- the same fields POST
            # /api/validate reports for one notebook: catalog-wide, a typo'd
            # directive ("cahce 60") or a cache directive on a background
            # endpoint is otherwise silently ignored.
            "unrecognized_directives": inspection["unrecognized_directives"],
            "ignored_cache_directives": inspection["ignored_cache_directives"],
            "import_time_hazards": inspection["import_time_hazards"],
            "cells_with_errors": inspection["cells_with_errors"],
            "no_endpoints": no_endpoints,
            **_diagnostic_fields(inspection),
            "detail": None,
        }
        if upcoming_cutoff is not None:
            result["upcoming_sunset_functions"] = upcoming_sunset_functions
        if checksums:
            result["sha256"] = entry_sha256
        results.append(result)

    if status_filter is not None:
        results = [r for r in results if r["status"] in status_filter]

    result_count = len(results)

    paginated_results = (
        results[offset:offset + limit] if limit is not None else results[offset:]
    )

    if format == "csv":

        buffer = io.StringIO()
        writer = csv.writer(buffer)

        header = [
            "filename", "status", "reserved_name_conflicts",
            "skipped_functions", "duplicate_functions",
            "requirements_conflict", "deprecated_functions", "detail",
        ]
        if checksums:
            header.append("sha256")
        writer.writerow(header)

        for entry in paginated_results:

            row = [
                entry["filename"],
                entry["status"],
                "; ".join(entry["reserved_name_conflicts"]),
                "; ".join(
                    f"{skipped['name']}: {skipped['reason']}"
                    for skipped in entry["skipped_functions"]
                ),
                "; ".join(entry["duplicate_functions"]),
                entry["requirements_conflict"] or "",
                "; ".join(
                    f"{name}: {reason}" if reason else name
                    for name, reason in entry["deprecated_functions"].items()
                ),
                entry["detail"] or "",
            ]
            if checksums:
                row.append(entry["sha256"])

            writer.writerow(row)

        return StreamingResponse(
            iter([buffer.getvalue()]),
            media_type="text/csv",
            headers={
                "Content-Disposition": 'attachment; filename="validate_all.csv"',
            },
        )

    return {
        "status": "success",
        "results": paginated_results,
        "result_count": result_count,
        "limit": limit,
        "offset": offset,
        "pass_count": pass_count,
        "warn_count": warn_count,
        "fail_count": fail_count,
        "deprecated_notebook_count": deprecated_notebook_count,
        "past_sunset_notebook_count": past_sunset_notebook_count,
        **(
            {"upcoming_sunset_notebook_count": upcoming_sunset_notebook_count}
            if upcoming_cutoff is not None else {}
        ),
    }


@router.post("/requirements-preview")
def requirements_preview_endpoint(data: dict):
    """The exact, sorted requirements.txt lines POST /api/compile would
    write for an already-uploaded notebook -- without actually compiling
    it, or touching GENERATED_DIR at all.

    POST /api/inspect's own "dependencies" field already lists a
    notebook's third-party imports, resolved to their real PyPI
    distribution names (see _third_party_dependencies, backend/
    inspector.py) -- but that's deliberately not the same thing as
    requirements.txt: it's missing every one of write_requirements' own
    unconditional core_dependencies (fastapi/uvicorn/pydantic, shipped in
    every compiled app whether or not the notebook itself imports them),
    isn't version-pinned, and doesn't include anything a notebook author
    declared via a "# notebook-to-api: requires <spec>" directive (see
    _extract_explicit_requirements). A caller wanting to know exactly
    what `pip install -r requirements.txt` -- and from there `deploy`'s
    own Docker build -- would actually install for this notebook had no
    way to ask that short of actually compiling it first and then
    reading GENERATED_DIR/requirements.txt back, mutating GENERATED_DIR
    (and whatever it currently backs) just to answer a question that
    doesn't require compiling anything at all.

    Reuses extract_third_party_imports and resolve_requirements (backend/
    compiler.py) -- the exact same import-collection and pinning logic
    compile_notebook_to_api itself now calls before writing
    requirements.txt -- so this can never drift from what an actual
    compile of the same notebook would produce, the same "can't drift
    from the real thing" guarantee POST /api/validate's own reuse of
    inspect_notebook_data already provides for compile-success/failure.

    "version_id" (optional, see _resolve_preview_content_path above)
    previews requirements.txt for one of "notebook_path"'s own previously
    snapshotted versions instead of its current content -- e.g. to check
    whether an old version would still need a dependency that's since
    been removed, before restoring it back over the notebook's current
    content.

    "explicit_requirements" is the subset of "requirements" that came
    from a "# notebook-to-api: requires <spec>" directive in the
    notebook itself (see _extract_explicit_requirements, backend/
    compiler.py) rather than being auto-detected from an `import`
    statement and pinned via _pinned_requirement -- resolve_requirements
    already computes and merges both into the single "requirements" list
    this endpoint has always returned, but which of those lines came
    from which source was discarded the moment they were merged, with no
    way to tell them apart afterward. Before this, a notebook mixing
    ordinary imports with an explicit directive (e.g. for a private
    package, an extras spec, or a pin this tool's own auto-resolution
    can't express) left a caller staring at one flat, alphabetically-
    sorted list with no way to audit which lines it actually wrote
    itself versus which the tool inferred -- useful before trusting an
    auto-resolved pin, or double-checking a hand-written directive for a
    typo, since _extract_explicit_requirements' own docstring notes
    those are copied through verbatim, unvalidated. Every entry here is
    also present in "requirements" -- this narrows that list, it never
    adds anything "requirements" wouldn't already have. Empty for a
    notebook with no such directive at all.

    "excluded_imports" is the complementary directive:
    extract_third_party_imports (backend/compiler.py) silently drops any
    import a "# notebook-to-api: exclude <import-name>" directive names
    (see _extract_excluded_imports) before "requirements" is ever
    resolved from what's left -- so an import a notebook author
    explicitly opted out of requirements.txt was previously invisible
    here, indistinguishable from one that was simply never imported at
    all. inspect_notebook_data's own "private_functions" field already
    surfaces the identical "# notebook-to-api: private" directive's
    effect the same way (a function silently dropped before "functions"
    is computed, only visible again via a field naming what was
    removed) -- this closes the same gap for the "exclude" directive,
    which "dependencies"/"requirements" never had until now. Unlike
    "explicit_requirements", never a subset of "requirements": these are
    import names deliberately kept *out* of it. Empty for a notebook with
    no such directive at all.

    "expected_sha256" (optional), see _verify_expected_notebook_sha256
    above, rejects the request with 400 before previewing anything if
    the resolved content ("notebook_path"'s current content, or
    "version_id"'s snapshot when given) doesn't match -- the same
    concurrent-overwrite guard POST /api/compile/POST /api/validate
    already give a caller previewing by name alone.
    """

    notebook_path = data.get("notebook_path")

    if not notebook_path:

        raise HTTPException(
            status_code=400,
            detail="notebook_path is required"
        )

    version_id = data.get("version_id")
    expected_sha256 = data.get("expected_sha256")

    if expected_sha256 is not None and not isinstance(expected_sha256, str):

        raise HTTPException(
            status_code=400,
            detail="expected_sha256 must be a string"
        )

    full_path = _resolve_preview_content_path(notebook_path, version_id)

    _verify_expected_notebook_sha256(full_path, expected_sha256)

    try:

        notebook = load_notebook(str(full_path))

    except MALFORMED_NOTEBOOK_ERRORS as e:

        raise HTTPException(
            status_code=400,
            detail=f"Uploaded file is not a valid Jupyter notebook: {_public_error_text(e)}"
        )

    code_cells = [
        cell for cell in extract_code_cells(notebook)
        if is_parseable_python(cell)
    ]

    try:

        explicit_requirements = _extract_explicit_requirements(code_cells)

    except ValueError as e:

        # _extract_explicit_requirements (backend/compiler.py) raises this
        # for two conflicting "# notebook-to-api: requires" directives
        # naming the same package -- the notebook itself is the problem,
        # not this server, so this is a 400 the caller can act on (fix
        # the conflicting directive and retry), not an unhandled 500 --
        # the same distinction POST /api/compile's own ReservedFunctionNameError/
        # ValueError handling already draws for a different kind of
        # notebook-content problem.
        raise HTTPException(
            status_code=400,
            detail=str(e)
        )

    excluded_imports = sorted(_extract_excluded_imports(code_cells))

    try:

        requirements = resolve_requirements(
            extract_third_party_imports(code_cells),
            explicit_requirements=explicit_requirements,
            excluded_imports=excluded_imports,
        )

    except ValueError as e:

        # resolve_requirements (backend/compiler.py) raises this for a
        # "# notebook-to-api: requires" directive naming the same package
        # a "# notebook-to-api: exclude" directive opts out -- the
        # identical "notebook's own content is the problem, not this
        # server" 400 treatment the explicit_requirements extraction
        # above already gets for its own conflicting-directive case.
        raise HTTPException(
            status_code=400,
            detail=str(e)
        )

    return {
        "status": "success",
        "notebook": notebook_path,
        "version_id": version_id,
        "requirements": requirements,
        "explicit_requirements": explicit_requirements,
        "excluded_imports": excluded_imports,
    }


@router.post("/app-preview")
def app_preview_endpoint(data: dict):
    """The exact FastAPI application source code POST /api/compile would
    write to app.py for an already-uploaded notebook -- without actually
    compiling it, or touching GENERATED_DIR (or whatever it currently
    backs) at all.

    POST /api/requirements-preview and POST /api/curl-preview already let
    a caller preview what compiling a notebook would produce without a
    real compile -- but neither shows the one thing a caller most likely
    wants to review before actually committing to it: the generated
    Python source itself. Before this, seeing that meant POST
    /api/compile-ing the notebook for real -- replacing whatever
    GENERATED_DIR currently serves, live, for every other caller of this
    dashboard -- and only then reading it back via
    GET /api/generated/app.py, just to answer "what would this actually
    generate."

    Reuses the exact same function-building steps compile_notebook_to_api
    itself performs, in the same order (extract_code_cells ->
    is_parseable_python filter -> extract_functions_from_code ->
    deduplicate_functions_by_name -> _drop_private_functions ->
    _filter_functions_by_name via "only"/"exclude" -> generate_fastapi_code),
    stopping right before its write phase -- so "app_code" here can never
    drift from what an actual compile of the same notebook (with the
    same only/exclude) would write
    to app.py. generate_fastapi_code (backend/generator/api_generator.py)
    is a pure function -- it returns a string and writes nothing to disk
    on its own -- so nothing here ever touches GENERATED_DIR, needs
    COMPILE_LOCK, or has any observable effect on whatever this dashboard
    currently has compiled.

    "package_name" always reflects GENERATED_DIR's own basename (see
    package_name_for_output_dir, backend/compiler.py) -- the same package
    name an actual POST /api/compile of this notebook would use, since
    every compile through this dashboard always targets that one fixed
    directory.

    "only"/"exclude" and their validation mirror POST /api/compile's own
    exactly (see its docstring) -- an invalid value gets the identical 400
    here that it would there.

    "version_id" (optional, see _resolve_preview_content_path above)
    previews app.py for one of "notebook_path"'s own previously
    snapshotted versions instead of its current content -- e.g. to review
    what an old version would generate before restoring it back over the
    notebook's current content.
    """

    notebook_path = data.get("notebook_path")

    if not notebook_path:

        raise HTTPException(
            status_code=400,
            detail="notebook_path is required"
        )

    only = data.get("only")
    exclude = data.get("exclude")
    tags = data.get("tags")
    # "drop_past_sunset": preview exactly what POST /api/compile would
    # produce with its own identical option -- see
    # _drop_past_sunset_selection.
    drop_past_sunset = bool(data.get("drop_past_sunset", False))
    version_id = data.get("version_id")
    expected_sha256 = data.get("expected_sha256")

    if expected_sha256 is not None and not isinstance(expected_sha256, str):

        raise HTTPException(
            status_code=400,
            detail="expected_sha256 must be a string"
        )

    for field_name, field_value in (("only", only), ("exclude", exclude)):

        if field_value is not None and (
            not isinstance(field_value, list)
            or not all(isinstance(item, str) for item in field_value)
        ):
            raise HTTPException(
                status_code=400,
                detail=f"{field_name} must be a list of strings"
            )

    # Mirrors POST /api/compile's own identical "tags" validation -- see
    # apply_tag_selection below for the "exact preview a real compile
    # would produce" gap this closes here too.
    if tags is not None and (
        not isinstance(tags, list)
        or not all(isinstance(tag, str) and tag for tag in tags)
    ):
        raise HTTPException(
            status_code=400,
            detail="tags must be a list of non-empty strings"
        )

    if only and exclude:

        raise HTTPException(
            status_code=400,
            detail="only and exclude can't both be given -- choose one."
        )

    full_path = _resolve_preview_content_path(notebook_path, version_id)

    _verify_expected_notebook_sha256(full_path, expected_sha256)

    try:

        notebook = load_notebook(str(full_path))

        if tags:
            only, exclude = apply_tag_selection(
                str(full_path), tags, only, exclude
            )

        only, exclude, dropped_past_sunset = _drop_past_sunset_selection(
            str(full_path), only, exclude, drop_past_sunset,
        )

        code_cells = [
            cell for cell in extract_code_cells(notebook)
            if is_parseable_python(cell)
        ]

        functions = []

        for cell in code_cells:
            functions.extend(extract_functions_from_code(cell))

        functions = deduplicate_functions_by_name(functions)

        functions, exclude = _drop_private_functions(
            functions, code_cells, only, exclude
        )

        functions = _filter_functions_by_name(functions, only, exclude)

        package_name = _next_compile_package_name(GENERATED_DIR)

        # Same "# notebook-to-api: background"/"# notebook-to-api: sync"
        # directive compile_notebook_to_api (backend/compiler.py) already
        # honors -- without this, a preview built by independently
        # re-parsing code_cells here (rather than going through
        # compile_notebook_to_api itself) would silently fall back to
        # LONG_RUNNING_KEYWORDS' own unoverridden guess, showing this
        # endpoint's whole reason to exist -- "the exact app.py a real
        # compile would produce" -- something a real compile wouldn't
        # actually generate for a function whose classification a
        # notebook explicitly corrected.
        background_overrides = _extract_background_overrides(code_cells)

        # Same "# notebook-to-api: deprecated" directive a real compile
        # already honors -- without this, a deprecated function's own
        # OpenAPI "deprecated": true would show up only after actually
        # compiling, not in this "exact app.py a real compile would
        # produce" preview.
        deprecated_overrides = _extract_deprecated_functions(code_cells)

        app_code = generate_fastapi_code(
            functions, package_name,
            source_notebook_sha256=hash_notebook_file(full_path),
            notebook_to_api_version=NOTEBOOK_TO_API_VERSION,
            background_overrides=background_overrides,
            deprecated_overrides=deprecated_overrides,
            timeout_overrides=_extract_timeout_overrides(code_cells),
            rate_limit_overrides=_extract_rate_limit_overrides(code_cells),
            cache_overrides=_extract_cache_overrides(code_cells),
            tag_overrides=_extract_tag_overrides(code_cells),
        )

    except ReservedFunctionNameError as e:

        raise HTTPException(
            status_code=400,
            detail=str(e)
        )

    except MALFORMED_NOTEBOOK_ERRORS as e:

        raise HTTPException(
            status_code=400,
            detail=f"Uploaded file is not a valid Jupyter notebook: {_public_error_text(e)}"
        )

    except ValueError as e:

        raise HTTPException(
            status_code=400,
            detail=str(e)
        )

    except Exception as e:

        raise HTTPException(
            status_code=500,
            detail=f"Preview error: {str(e)}"
        )

    return {
        "status": "success",
        "notebook": notebook_path,
        "version_id": version_id,
        "dropped_past_sunset": dropped_past_sunset,
        "package_name": package_name,
        "app_code": app_code,
    }


@router.post("/readme-preview")
def readme_preview_endpoint(data: dict):
    """The exact README.md text POST /api/compile would write for an
    already-uploaded notebook -- without actually compiling it, or
    touching GENERATED_DIR (or whatever it currently backs) at all.

    Every other artifact a real compile writes already has a preview of
    its own -- POST /api/app-preview (app.py), POST
    /api/requirements-preview (requirements.txt), GET
    /api/dockerfile-preview/GET /api/docker-compose-preview/GET
    /api/env-example-preview/GET /api/k8s-preview -- except this one:
    README.md was the one real compile-produced artifact with no way to
    see ahead of time at all, short of actually POST /api/compile-ing the
    notebook for real (replacing whatever GENERATED_DIR currently serves,
    live, for every other caller of this dashboard) and only then reading
    it back via GET /api/generated/README.md.

    Reuses the exact same function-building steps POST /api/app-preview
    already does, in the same order, up to and including
    generate_fastapi_code itself -- not because "app_code" is needed here
    (it's discarded), but because generate_fastapi_code is the one place
    ReservedFunctionNameError is actually raised, and a real compile of a
    notebook with a reserved-name collision fails there too, before ever
    reaching the point where it would write README.md at all. Skipping
    that check here would let this endpoint preview a README a real
    compile of the same notebook could never actually produce -- the
    exact "preview drifts from what a real compile would produce"
    failure mode every sibling preview endpoint in this file already
    guards against for its own artifact.

    Reuses readme_content directly -- the same pure string-building
    helper generate_readme itself calls before ever touching disk -- so
    "readme" below can never drift from what an actual compile of the
    same notebook (with the same only/exclude) would write to
    GENERATED_DIR/README.md.

    "package_name" always reflects GENERATED_DIR's own basename, the
    same package name an actual POST /api/compile of this notebook would
    use, since every compile through this dashboard always targets that
    one fixed directory -- and the same name POST /api/app-preview's own
    identical field already reports.

    "only"/"exclude"/"version_id" mirror POST /api/app-preview's own
    exactly (see its docstring) -- an invalid value gets the identical
    400 here that it would there, and "version_id" previews the README
    for one of "notebook_path"'s own previously snapshotted versions
    instead of its current content.
    """

    notebook_path = data.get("notebook_path")

    if not notebook_path:

        raise HTTPException(
            status_code=400,
            detail="notebook_path is required"
        )

    only = data.get("only")
    exclude = data.get("exclude")
    tags = data.get("tags")
    # "drop_past_sunset": preview exactly what POST /api/compile would
    # produce with its own identical option -- see
    # _drop_past_sunset_selection.
    drop_past_sunset = bool(data.get("drop_past_sunset", False))
    version_id = data.get("version_id")
    expected_sha256 = data.get("expected_sha256")

    if expected_sha256 is not None and not isinstance(expected_sha256, str):

        raise HTTPException(
            status_code=400,
            detail="expected_sha256 must be a string"
        )

    for field_name, field_value in (("only", only), ("exclude", exclude)):

        if field_value is not None and (
            not isinstance(field_value, list)
            or not all(isinstance(item, str) for item in field_value)
        ):
            raise HTTPException(
                status_code=400,
                detail=f"{field_name} must be a list of strings"
            )

    # Mirrors POST /api/compile's own identical "tags" validation -- see
    # apply_tag_selection below for the "exact preview a real compile
    # would produce" gap this closes here too.
    if tags is not None and (
        not isinstance(tags, list)
        or not all(isinstance(tag, str) and tag for tag in tags)
    ):
        raise HTTPException(
            status_code=400,
            detail="tags must be a list of non-empty strings"
        )

    if only and exclude:

        raise HTTPException(
            status_code=400,
            detail="only and exclude can't both be given -- choose one."
        )

    full_path = _resolve_preview_content_path(notebook_path, version_id)

    _verify_expected_notebook_sha256(full_path, expected_sha256)

    try:

        notebook = load_notebook(str(full_path))

        if tags:
            only, exclude = apply_tag_selection(
                str(full_path), tags, only, exclude
            )

        only, exclude, dropped_past_sunset = _drop_past_sunset_selection(
            str(full_path), only, exclude, drop_past_sunset,
        )

        code_cells = [
            cell for cell in extract_code_cells(notebook)
            if is_parseable_python(cell)
        ]

        functions = []

        for cell in code_cells:
            functions.extend(extract_functions_from_code(cell))

        functions = deduplicate_functions_by_name(functions)

        functions, exclude = _drop_private_functions(
            functions, code_cells, only, exclude
        )

        functions = _filter_functions_by_name(functions, only, exclude)

        package_name = _next_compile_package_name(GENERATED_DIR)

        # Same "# notebook-to-api: background"/"# notebook-to-api: sync"
        # directive compile_notebook_to_api already honors for its own
        # generate_readme call -- without this, readme_content's own
        # "(background task)" markers below would reflect only
        # LONG_RUNNING_KEYWORDS' unoverridden guess, not what a real
        # compile of this same notebook would actually produce.
        background_overrides = _extract_background_overrides(code_cells)

        # Same "# notebook-to-api: deprecated" directive compile_notebook_
        # to_api already honors for its own generate_readme call --
        # without this, readme_content's own "**Deprecated.**" markers
        # would never appear, even for a function a real compile would
        # mark deprecated.
        deprecated_overrides = _extract_deprecated_functions(code_cells)

        # Discarded -- see this endpoint's own docstring for why this is
        # still called: it's the one place a reserved-name collision is
        # actually caught, and a real compile of this same notebook would
        # fail here too, before ever reaching README.md.
        generate_fastapi_code(
            functions, package_name,
            source_notebook_sha256=hash_notebook_file(full_path),
            notebook_to_api_version=NOTEBOOK_TO_API_VERSION,
            background_overrides=background_overrides,
            deprecated_overrides=deprecated_overrides,
            timeout_overrides=_extract_timeout_overrides(code_cells),
            rate_limit_overrides=_extract_rate_limit_overrides(code_cells),
            cache_overrides=_extract_cache_overrides(code_cells),
            tag_overrides=_extract_tag_overrides(code_cells),
        )

        readme = readme_content(
            package_name, functions, GENERATED_APP_ENV_VARS,
            background_overrides=background_overrides,
            deprecated_overrides=deprecated_overrides,
            timeout_overrides=_extract_timeout_overrides(code_cells),
            rate_limit_overrides=_extract_rate_limit_overrides(code_cells),
            cache_overrides=_extract_cache_overrides(code_cells),
            tag_overrides=_extract_tag_overrides(code_cells),
            notebook_env_vars=_find_notebook_env_vars(code_cells, full_path),
        )

    except ReservedFunctionNameError as e:

        raise HTTPException(
            status_code=400,
            detail=str(e)
        )

    except MALFORMED_NOTEBOOK_ERRORS as e:

        raise HTTPException(
            status_code=400,
            detail=f"Uploaded file is not a valid Jupyter notebook: {_public_error_text(e)}"
        )

    except ValueError as e:

        raise HTTPException(
            status_code=400,
            detail=str(e)
        )

    except Exception as e:

        raise HTTPException(
            status_code=500,
            detail=f"Preview error: {str(e)}"
        )

    return {
        "status": "success",
        "notebook": notebook_path,
        "version_id": version_id,
        "dropped_past_sunset": dropped_past_sunset,
        "package_name": package_name,
        "readme": readme,
    }


def _drop_past_sunset_selection(notebook_path, only, exclude, drop_past_sunset):
    """(only, exclude, dropped) for a preview route's own
    "drop_past_sunset" -- apply_drop_past_sunset (backend/inspector.py),
    the same selection `compile`/`deploy --drop-past-sunset` use, plus the
    names it dropped so the response can say so. A ValueError (an "only"
    list it would leave empty) propagates to the caller's own 400."""
    if not drop_past_sunset:
        return only, exclude, []
    dropped = sorted(past_sunset_functions(
        inspect_notebook_data(notebook_path=notebook_path)["deprecated_functions"]
    ))
    only, exclude = apply_drop_past_sunset(notebook_path, only, exclude)
    return only, exclude, dropped


@router.post("/curl-preview")
def curl_preview_endpoint(data: dict):
    """A ready-to-run `curl` command for every function an already-
    uploaded notebook would compile into an endpoint -- without
    compiling it, or a caller needing to first download its raw bytes.

    The CLI's own `remote-curl` already gets this same result for a
    notebook already on a dashboard, but only by downloading the whole
    notebook first (GET /api/notebooks/{filename}), writing it to a local
    temp file, and running generate_curl_commands (backend/inspector.py)
    against that local copy -- a caller that just wants a quick preview
    (a web frontend showing "try it" snippets for an uploaded notebook,
    for instance) had no way to get the same list without also fetching
    and locally re-parsing the entire notebook itself. This runs
    generate_curl_commands server-side instead, against the notebook
    already sitting in UPLOAD_DIR, and returns just its own "commands"
    list -- no notebook bytes, no local temp file, no script written to
    disk (unlike `remote-curl`, which always writes one).

    "host"/"port"/"api_key" mirror generate_curl_commands' own identical
    keyword arguments -- see its docstring for their defaults ("localhost",
    8000, and the generated app's own DEFAULT_DEV_API_KEY respectively)
    and why a caller would override any of them (a non-default `serve`
    host/port, or a NOTEBOOK_API_KEY already configured to something other
    than the default dev key).

    generate_curl_commands internally calls inspect_notebook_data with
    its own default output_dir ("generated") rather than this dashboard's
    own configured GENERATED_DIR -- harmless in practice since it never
    reads inspect_notebook_data's "generated_files" field at all, only
    "functions" and "reserved_name_conflicts" -- but held under
    COMPILE_LOCK regardless, the same protection POST /api/inspect's own
    identical inspect_notebook_data call already needs against a
    concurrent recompile: under this dashboard's *default* configuration,
    "generated" (the relative default both GENERATED_DIR and
    inspect_notebook_data's own output_dir default to) are the exact same
    directory, so a concurrent POST /api/compile really can clear it
    mid-walk unless this holds the same lock that endpoint already does.

    "version_id" (optional, see _resolve_preview_content_path above)
    previews curl commands for one of "notebook_path"'s own previously
    snapshotted versions instead of its current content -- e.g. to see
    what an old version would have exposed before restoring it back over
    the notebook's current content.

    "only"/"exclude" and their validation mirror POST /api/compile's own
    (see its docstring) -- an invalid value gets the identical 400 here
    that it would there. Before these existed, this endpoint always
    previewed a command for *every* function the notebook defines, even
    one a caller's own --only/--exclude compile would never actually
    expose as an endpoint -- silently wrong output for anyone previewing
    curl commands ahead of a filtered compile, generate_curl_commands'
    own docstring now explains in full.

    "callback_url" (optional) previews a background function's own
    ?callback_url= webhook option -- see generate_curl_commands' own
    docstring for the gap this closes (the generated Python/TypeScript
    SDK clients already accept a matching callback_url/callbackUrl for a
    background method; this preview never demonstrated the option at
    all). Rejected with 400 for a non-string value before generate_curl_
    commands is ever called, the same "malformed request input is a
    whole-request 400" reasoning every other client-supplied field on
    this endpoint already gets; a value that's a string but not an
    http://or https:// URL still gets 400, via the identical ValueError
    generate_curl_commands itself raises (caught below the same way an
    invalid "only"/"exclude" already is).
    """

    notebook_path = data.get("notebook_path")

    if not notebook_path:

        raise HTTPException(
            status_code=400,
            detail="notebook_path is required"
        )

    version_id = data.get("version_id")
    only = data.get("only")
    exclude = data.get("exclude")
    # "drop_past_sunset": leave out every deprecated function past its own
    # sunset date -- matching an app compiled with it (POST /api/compile's
    # own identical option) -- see _drop_past_sunset_selection.
    drop_past_sunset = bool(data.get("drop_past_sunset", False))
    # "tags": only the functions whose endpoint tag is one of these
    # (apply_tag_selection) -- the same selection export-curl/
    # export-postman --tag make.
    tags = data.get("tags")
    if tags is not None and (
        not isinstance(tags, list) or not all(isinstance(t, str) and t for t in tags)
    ):
        raise HTTPException(status_code=400, detail="tags must be a list of non-empty strings")
    callback_url = data.get("callback_url")
    expected_sha256 = data.get("expected_sha256")

    if expected_sha256 is not None and not isinstance(expected_sha256, str):

        raise HTTPException(
            status_code=400,
            detail="expected_sha256 must be a string"
        )

    if callback_url is not None and not isinstance(callback_url, str):

        raise HTTPException(
            status_code=400,
            detail="callback_url must be a string"
        )

    for field_name, field_value in (("only", only), ("exclude", exclude)):

        if field_value is not None and (
            not isinstance(field_value, list)
            or not all(isinstance(item, str) for item in field_value)
        ):
            raise HTTPException(
                status_code=400,
                detail=f"{field_name} must be a list of strings"
            )

    if only and exclude:

        raise HTTPException(
            status_code=400,
            detail="only and exclude can't both be given -- choose one."
        )

    full_path = _resolve_preview_content_path(notebook_path, version_id)

    _verify_expected_notebook_sha256(full_path, expected_sha256)

    try:

        load_notebook(str(full_path))

    except MALFORMED_NOTEBOOK_ERRORS as e:

        raise HTTPException(
            status_code=400,
            detail=f"Uploaded file is not a valid Jupyter notebook: {_public_error_text(e)}"
        )

    host = data.get("host", "localhost")
    port = data.get("port", 8000)
    api_key = data.get("api_key")

    if not isinstance(host, str):

        raise HTTPException(
            status_code=400,
            detail="host must be a string"
        )

    if not isinstance(port, int) or isinstance(port, bool):

        raise HTTPException(
            status_code=400,
            detail="port must be an integer"
        )

    if api_key is not None and not isinstance(api_key, str):

        raise HTTPException(
            status_code=400,
            detail="api_key must be a string"
        )

    try:

        with COMPILE_LOCK:

            only, exclude = apply_tag_selection(str(full_path), tags, only, exclude)
            only, exclude, dropped_past_sunset = _drop_past_sunset_selection(
                str(full_path), only, exclude, drop_past_sunset,
            )
            commands = generate_curl_commands(
                str(full_path), host=host, port=port, api_key=api_key,
                only=only, exclude=exclude, callback_url=callback_url,
            )

    except ValueError as e:

        raise HTTPException(
            status_code=400,
            detail=str(e)
        )

    return {
        "status": "success",
        "notebook": notebook_path,
        "version_id": version_id,
        "dropped_past_sunset": dropped_past_sunset,
        "commands": commands,
    }


@router.post("/postman-preview")
def postman_preview_endpoint(data: dict):
    """A Postman Collection v2.1.0 for every function an already-uploaded
    notebook would compile into an endpoint -- the same "no compile step,
    no local temp file" preview POST /api/curl-preview already gives a
    caller reaching for curl, for a caller reaching for Postman instead.
    Body fields, validation, and behavior otherwise mirror that endpoint
    exactly (see its own docstring above); the only difference is which
    generator this calls -- generate_postman_collection (backend/
    inspector.py) instead of generate_curl_commands -- and what it
    returns.

    "collection_name" (optional) becomes the returned collection's own
    "info.name" -- omitted, generate_postman_collection falls back to
    "notebook_path"'s own filename stem, the same default it already
    applies for any other caller (e.g. `export-postman`) that doesn't
    supply one either.

    Returns the generated collection under "collection", a plain JSON
    object a caller can hand straight to Postman's own "Import" dialog,
    or write to a `.postman_collection.json` file itself -- this endpoint
    writes nothing to disk on either side.

    "callback_url" (optional) is also inherited from POST
    /api/curl-preview's own identical field -- see its docstring, and
    generate_postman_collection's own, for what it does here: a
    background function's own request gains a "?callback_url=" query
    param (backed by a "callback_url" collection variable) instead of
    only ever documenting GET /tasks/{task_id} polling.
    """

    notebook_path = data.get("notebook_path")

    if not notebook_path:

        raise HTTPException(
            status_code=400,
            detail="notebook_path is required"
        )

    version_id = data.get("version_id")
    only = data.get("only")
    exclude = data.get("exclude")
    # "drop_past_sunset": leave out every deprecated function past its own
    # sunset date -- matching an app compiled with it (POST /api/compile's
    # own identical option) -- see _drop_past_sunset_selection.
    drop_past_sunset = bool(data.get("drop_past_sunset", False))
    # "tags": only the functions whose endpoint tag is one of these
    # (apply_tag_selection) -- the same selection export-curl/
    # export-postman --tag make.
    tags = data.get("tags")
    if tags is not None and (
        not isinstance(tags, list) or not all(isinstance(t, str) and t for t in tags)
    ):
        raise HTTPException(status_code=400, detail="tags must be a list of non-empty strings")
    callback_url = data.get("callback_url")
    group_by_tag = bool(data.get("group_by_tag", False))
    expected_sha256 = data.get("expected_sha256")

    if expected_sha256 is not None and not isinstance(expected_sha256, str):

        raise HTTPException(
            status_code=400,
            detail="expected_sha256 must be a string"
        )

    for field_name, field_value in (("only", only), ("exclude", exclude)):

        if field_value is not None and (
            not isinstance(field_value, list)
            or not all(isinstance(item, str) for item in field_value)
        ):
            raise HTTPException(
                status_code=400,
                detail=f"{field_name} must be a list of strings"
            )

    if only and exclude:

        raise HTTPException(
            status_code=400,
            detail="only and exclude can't both be given -- choose one."
        )

    if callback_url is not None and not isinstance(callback_url, str):

        raise HTTPException(
            status_code=400,
            detail="callback_url must be a string"
        )

    full_path = _resolve_preview_content_path(notebook_path, version_id)

    _verify_expected_notebook_sha256(full_path, expected_sha256)

    try:

        load_notebook(str(full_path))

    except MALFORMED_NOTEBOOK_ERRORS as e:

        raise HTTPException(
            status_code=400,
            detail=f"Uploaded file is not a valid Jupyter notebook: {_public_error_text(e)}"
        )

    host = data.get("host", "localhost")
    port = data.get("port", 8000)
    api_key = data.get("api_key")
    collection_name = data.get("collection_name")

    if not isinstance(host, str):

        raise HTTPException(
            status_code=400,
            detail="host must be a string"
        )

    if not isinstance(port, int) or isinstance(port, bool):

        raise HTTPException(
            status_code=400,
            detail="port must be an integer"
        )

    if api_key is not None and not isinstance(api_key, str):

        raise HTTPException(
            status_code=400,
            detail="api_key must be a string"
        )

    if collection_name is not None and not isinstance(collection_name, str):

        raise HTTPException(
            status_code=400,
            detail="collection_name must be a string"
        )

    try:

        with COMPILE_LOCK:

            only, exclude = apply_tag_selection(str(full_path), tags, only, exclude)
            only, exclude, dropped_past_sunset = _drop_past_sunset_selection(
                str(full_path), only, exclude, drop_past_sunset,
            )
            collection = generate_postman_collection(
                str(full_path), host=host, port=port, api_key=api_key,
                only=only, exclude=exclude, collection_name=collection_name,
                callback_url=callback_url, group_by_tag=group_by_tag,
            )

    except ValueError as e:

        raise HTTPException(
            status_code=400,
            detail=str(e)
        )

    return {
        "status": "success",
        "notebook": notebook_path,
        "version_id": version_id,
        "dropped_past_sunset": dropped_past_sunset,
        "collection": collection,
    }


@router.get("/dockerfile-preview")
def dockerfile_preview_endpoint(notebook_path: str = None, version_id: str = None):
    """The exact Dockerfile and .dockerignore text POST /api/compile
    would write for whatever notebook is next compiled -- without
    actually compiling anything, or touching GENERATED_DIR (or whatever
    it currently serves) at all.

    POST /api/requirements-preview, POST /api/app-preview, and POST
    /api/curl-preview already let a caller preview a compile's other
    artifacts ahead of time, each keyed to one particular notebook's own
    cells -- the Dockerfile mostly isn't: generate_dockerfile (backend/
    generator/docker_generator.py) depends only on this dashboard's own
    fixed "package_name" (_dashboard_package_name(), the
    same directory name every compile targets) and
    compiling_python_version() (the interpreter this dashboard process is
    actually running under) for the overwhelming majority of notebooks --
    never on which notebook is being compiled -- which is why
    "notebook_path" (optional query parameter, unlike every POST-with-a-
    body preview endpoint in this file) is exactly that: optional. GET
    /api/config's own docstring already surfaces
    "compiling_python_version" and says as much: a caller wanting to know
    which Python version a compile would target, "to sanity-check a
    pinned dependency's own wheel availability before compiling", had "no
    way to ask that short of triggering a real POST /api/compile and
    reading the resulting Dockerfile (or GET /api/generated/Dockerfile)
    back afterward" -- mutating GENERATED_DIR, and whatever it currently
    backs for every other caller of this dashboard, just to answer a
    question that doesn't require compiling anything at all. Omitting
    "notebook_path" entirely preserves that exact "no input needed" shape
    unchanged.

    "notebook_path" (optional, with "version_id" exactly like every other
    preview endpoint's own -- see _resolve_preview_content_path) is only
    needed at all because of one real exception to "never varies by
    notebook": a "# notebook-to-api: apt-requires <package>" directive
    (see _extract_explicit_apt_packages, backend/compiler.py) adds a
    system-package "RUN apt-get install" line to the generated Dockerfile
    that -- unlike everything else in it -- genuinely does depend on the
    specific notebook being compiled. Before this parameter existed, this
    endpoint's own "dockerfile" field was silently wrong (missing that
    line entirely) for any notebook using the directive, the exact
    "preview drifts from what a real compile would actually produce"
    failure mode every other preview endpoint in this file already
    guards against for its own artifact. Given, the preview reflects that
    notebook's own directives; omitted (the default), "apt_packages" is
    empty and the response is identical to before this parameter existed
    -- correct for the overwhelming majority of notebooks, which use no
    such directive at all.

    Reuses dockerfile_content/dockerignore_content directly -- the same
    pure string-building helpers generate_dockerfile/generate_dockerignore
    themselves now call before ever touching disk -- so the "dockerfile"
    and "dockerignore" fields below can never drift from what an actual
    compile of any notebook would write to GENERATED_DIR/Dockerfile and
    GENERATED_DIR/.dockerignore, the same "can't drift from the real
    thing" guarantee every other preview endpoint in this file already
    provides for its own artifact.
    """

    package_name = _next_compile_package_name(GENERATED_DIR)
    python_version = compiling_python_version()

    apt_packages = []
    hub_models = []
    language_data = {"spacy": [], "nltk": [], "tiktoken": [], "tiktoken_models": [], "easyocr": [], "gensim": [], "keras": [], "whisper": [], "sklearn": [], "stanza": [], "ultralytics": [], "rembg": [], "open_clip": []}
    torch_weights = []

    if notebook_path:

        full_path = _resolve_preview_content_path(notebook_path, version_id)

        try:

            notebook = load_notebook(str(full_path))

        except MALFORMED_NOTEBOOK_ERRORS as e:

            raise HTTPException(
                status_code=400,
                detail=f"Uploaded file is not a valid Jupyter notebook: {_public_error_text(e)}"
            )

        code_cells = [
            cell for cell in extract_code_cells(notebook)
            if is_parseable_python(cell)
        ]

        apt_packages = _extract_explicit_apt_packages(code_cells)
        # The Hub models a compile prefetches into the image (see
        # hub_model_ids, backend/compiler.py) vary by notebook too.
        hub_models = hub_model_ids(code_cells)
        language_data = language_data_packages(code_cells)
        torch_weights = torch_weight_prefetches(code_cells)

    elif version_id:

        raise HTTPException(
            status_code=400,
            detail="version_id requires notebook_path"
        )

    return {
        "status": "success",
        "package_name": package_name,
        "compiling_python_version": python_version,
        "dockerfile": dockerfile_content(
            package_name, python_version, apt_packages, hub_models, language_data,
            torch_weights,
        ),
        "dockerignore": dockerignore_content(),
        "hub_models": hub_models,
        "language_data": language_data,
        "torch_weights": torch_weights,
        "notebook": notebook_path,
        "version_id": version_id,
    }


@router.get("/docker-compose-preview")
def docker_compose_preview_endpoint():
    """The exact docker-compose.yml text POST /api/compile now also
    writes into GENERATED_DIR on every compile (alongside the Dockerfile/
    .dockerignore) -- without actually compiling anything, or touching
    GENERATED_DIR at all.

    Like GET /api/dockerfile-preview above (whose own Dockerfile
    similarly never varies by notebook), takes no notebook_path:
    docker_compose_content only ever depends on this dashboard's own
    fixed "package_name" (the same package_name_for_output_dir(
    GENERATED_DIR) GET /api/dockerfile-preview already reuses) and
    GENERATED_APP_ENV_VARS (backend/generator/api_generator.py) -- never
    on which notebook is being compiled.

    Reuses docker_compose_content directly -- the same pure string-
    building helper generate_docker_compose itself now calls before ever
    touching disk -- so "docker_compose" below can never drift from what
    an actual compile writes to GENERATED_DIR/docker-compose.yml, the
    same "can't drift from the real thing" guarantee GET
    /api/dockerfile-preview/GET /api/env-vars-preview already provide for
    their own artifacts. Passing GENERATED_APP_ENV_VARS straight through
    also means this response's own "environment:" list is exactly what
    GET /api/env-vars-preview already reports back, just rendered as a
    ready-to-use compose file instead of a name/default/description list
    a caller would otherwise have to transcribe into one by hand.
    """

    package_name = _next_compile_package_name(GENERATED_DIR)

    return {
        "status": "success",
        "package_name": package_name,
        "docker_compose": docker_compose_content(
            package_name, GENERATED_APP_ENV_VARS
        ),
    }


@router.get("/env-example-preview")
def env_example_preview_endpoint():
    """The exact .env.example text POST /api/compile now also writes into
    GENERATED_DIR on every compile (alongside the Dockerfile/
    .dockerignore/docker-compose.yml) -- without actually compiling
    anything, or touching GENERATED_DIR at all.

    Like GET /api/docker-compose-preview above (whose own docker-
    compose.yml similarly never varies by notebook), takes no
    notebook_path: env_example_content only ever depends on
    GENERATED_APP_ENV_VARS (backend/generator/api_generator.py) -- never
    on which notebook is being compiled.

    Reuses env_example_content directly -- the same pure string-building
    helper generate_env_example itself now calls before ever touching
    disk -- so "env_example" below can never drift from what an actual
    compile writes to GENERATED_DIR/.env.example, the same "can't drift
    from the real thing" guarantee GET /api/docker-compose-preview/GET
    /api/env-vars-preview already provide for their own artifacts.
    """

    return {
        "status": "success",
        "env_example": env_example_content(GENERATED_APP_ENV_VARS),
    }


@router.get("/k8s-preview")
def k8s_preview_endpoint(image: str = None):
    """The exact kubernetes.yaml text POST /api/compile now also writes
    into GENERATED_DIR on every compile (alongside the Dockerfile/
    .dockerignore/docker-compose.yml/.env.example) -- without actually
    compiling anything, or touching GENERATED_DIR at all.

    Like GET /api/docker-compose-preview above (whose own docker-
    compose.yml similarly never varies by notebook), takes no
    notebook_path: kubernetes_manifest_content only ever depends on this
    dashboard's own fixed "package_name" (the same
    _dashboard_package_name() GET /api/dockerfile-preview/
    GET /api/docker-compose-preview already reuse) and
    GENERATED_APP_ENV_VARS (backend/generator/api_generator.py) -- never on
    which notebook is being compiled.

    Reuses kubernetes_manifest_content directly -- the same pure string-
    building helper generate_kubernetes_manifest itself now calls before
    ever touching disk -- so "kubernetes_manifest" below can never drift
    from what an actual compile writes to GENERATED_DIR/kubernetes.yaml,
    the same "can't drift from the real thing" guarantee GET
    /api/docker-compose-preview/GET /api/env-vars-preview already provide
    for their own artifacts.

    "image" (optional) previews the manifest's own "image:" reference
    under a tag other than the "{package_name.lower()}:latest" default --
    the exact tag a caller intends to `docker build -t`/`docker push` via
    POST /api/deploy's own "tag", so the manifest they'll actually
    `kubectl apply -f` can be checked *before* ever running that deploy,
    the same "preview before committing to a real compile" relationship
    every other preview endpoint here already has with its own real
    counterpart. Omitted, this reports the identical default
    kubernetes_manifest_content itself now falls back to -- lowercased,
    since a Docker image repository name must itself be all-lowercase
    (see that function's own docstring, backend/generator/
    kubernetes_generator.py) -- matching POST /api/deploy's own tag
    default (`generated_path.name.lower()`) rather than the raw,
    potentially-uppercase "package_name" this preview reported before
    that fix: a caller who never overrides "image" here would otherwise
    have seen this preview's own default silently disagree with what a
    real deploy would actually tag the image, the exact drift this
    endpoint's own docstring above says reusing kubernetes_manifest_
    content directly is supposed to make impossible.
    """

    package_name = _next_compile_package_name(GENERATED_DIR)

    return {
        "status": "success",
        "package_name": package_name,
        "image": image or default_k8s_image(package_name),
        "kubernetes_manifest": kubernetes_manifest_content(
            package_name, GENERATED_APP_ENV_VARS, image
        ),
    }


@router.get("/env-vars-preview")
def env_vars_preview_endpoint():
    """Every environment variable a compiled app itself recognizes to
    configure a runtime limit or credential -- name, default value, and
    what it controls -- without compiling anything, or touching
    GENERATED_DIR at all.

    generate_fastapi_code (backend/generator/api_generator.py) embeds
    eight of these (NOTEBOOK_API_KEY, NOTEBOOK_API_ALLOWED_ORIGINS,
    NOTEBOOK_API_MAX_REQUEST_BYTES, NOTEBOOK_API_TASK_TTL_SECONDS,
    NOTEBOOK_API_MAX_TASKS, NOTEBOOK_API_RATE_LIMIT_PER_MINUTE,
    NOTEBOOK_API_PUBLIC_URL, NOTEBOOK_API_DISABLE_DOCS) as os.getenv(...)
    calls directly into every compiled app.py -- but, unlike this
    dashboard's own equivalent limits (see GET /api/config), nothing ever
    surfaced what they even are short of reading the generated app.py's
    own source (or this generator's) line by line. An operator writing a
    docker-compose.yml, a Kubernetes manifest, or a plain .env file for a
    notebook they didn't compile themselves -- and have no reason to have
    read either file -- had no way to discover any of this except by
    trial and error against a running deploy.

    Like GET /api/dockerfile-preview (whose own Dockerfile similarly never
    varies by notebook), takes no notebook_path: none of these eight
    depends on which notebook is compiled, only on generate_fastapi_code's
    own fixed GENERATED_APP_ENV_VARS -- so this is a plain no-argument GET,
    and its own response would be identical whether or not any notebook
    has ever been compiled on this dashboard at all.

    Reuses GENERATED_APP_ENV_VARS (backend/generator/api_generator.py)
    directly -- the exact same list codegen itself now builds every one of
    its own os.getenv(name, default) calls from (see
    _generated_app_env_var_default there) -- so "environment_variables"
    below can never drift from what a real compile's own app.py would
    actually read, the same "can't drift from the real thing" guarantee
    GET /api/dockerfile-preview's own docstring already gives for its
    artifact.

    Deliberately omits $PORT: unlike the six above, it's read by the
    Dockerfile's own CMD/HEALTHCHECK (see dockerfile_content, backend/
    generator/docker_generator.py), never by the compiled app.py itself --
    already visible in GET /api/dockerfile-preview's own "dockerfile"
    field, so repeating it here would just be a second, driftable copy of
    the same fact.
    """

    return {
        "status": "success",
        "environment_variables": GENERATED_APP_ENV_VARS,
    }


@router.post("/openapi-preview")
def openapi_preview_endpoint(data: dict):
    """The exact OpenAPI schema POST /api/export-openapi would produce for
    an already-uploaded notebook -- without actually compiling it,
    touching GENERATED_DIR (or whatever it currently backs) at all, or
    requiring a prior POST /api/compile to have ever run.

    Every other compile-produced artifact already has a preview reachable
    before a real compile -- POST /api/app-preview (app.py), POST
    /api/requirements-preview (requirements.txt), POST /api/readme-preview
    (README.md), GET /api/dockerfile-preview/GET
    /api/docker-compose-preview/GET /api/env-example-preview/GET
    /api/k8s-preview -- but the OpenAPI schema itself, the one artifact a
    caller most likely actually wants before ever compiling (exact
    parameter names/types, which fields are required, response models,
    the {401, 429} error responses every notebook-function endpoint
    carries -- see _auth_and_rate_limit_error_responses), had no preview
    at all. Before this, seeing it meant POST /api/compile-ing the
    notebook for real (replacing whatever GENERATED_DIR currently serves,
    live, for every other caller of this dashboard), then POST
    /api/export-openapi-ing that compile, just to answer "what would this
    actually generate" -- a much heavier round trip than POST
    /api/app-preview's own source-level answer to the same question, and
    the one POST /api/app-preview's own docstring explicitly couldn't
    give: generate_fastapi_code returns Python *source text*, not a
    computed schema -- reading exact request/response shapes back out of
    that text means mentally executing FastAPI/Pydantic's own schema
    generation by eye.

    Unlike every sibling preview endpoint above, an OpenAPI schema isn't a
    pure function of generate_fastapi_code's own output -- app.openapi()
    is FastAPI's own runtime introspection of a live, imported
    `FastAPI()` app object, the identical mechanism export_openapi_schema
    (backend/exporters/openapi_exporter.py) already relies on for an
    actually-compiled app. So this writes the exact same app_code
    POST /api/app-preview would return -- plus the runtime module
    write_runtime_module already writes on every real compile -- into a
    throwaway temporary directory (never GENERATED_DIR) under a random,
    single-use package name, imports it, calls its own app.openapi(), and
    removes every trace of it (the temporary directory itself, and the
    random package name's own entries in sys.modules/sys.path) before
    returning -- the same "import the compiled app in-process" technique
    POST /api/compile's own "smoke_test" (see _run_compile_smoke_test
    above) and `compile --smoke-test` (see _run_local_compile_smoke_test,
    cli.py) already use, just against a disposable directory instead of a
    real compile's own output. The random package name exists solely to
    dodge sys.modules collisions with whatever GENERATED_DIR's own
    package name (e.g. "generated") might already be cached as in this
    long-running dashboard process -- generate_fastapi_code never embeds
    package_name anywhere the schema itself could observe (it's used only
    for the runtime module's own import line), so the schema this returns
    is identical to what a real compile under GENERATED_DIR's own
    package_name would produce.

    Same caveat _run_compile_smoke_test's own docstring already spells
    out: this imports the generated app inside *this dashboard process's
    own* Python environment, not inside a fresh container built from a
    real compile's own requirements.txt. A notebook importing a
    third-party package genuinely only ever installed in a real deploy
    target's own image (never on the machine running this dashboard) will
    legitimately fail this preview with a 422, even though an actual
    compile -- which never imports the notebook's own code at all, only
    parses it -- would still succeed.

    "package_name" always reflects GENERATED_DIR's own basename -- the
    same package name an actual POST /api/compile of this notebook would
    use, and the same value POST /api/app-preview's own identical field
    already reports -- not the random, disposable one actually used to
    perform the import above.

    "only"/"exclude"/"version_id" mirror POST /api/app-preview's own
    exactly (see its docstring) -- an invalid value gets the identical
    400 here that it would there, a reserved-name collision the identical
    400 POST /api/compile itself would raise for the same notebook, and
    "version_id" previews the schema for one of "notebook_path"'s own
    previously snapshotted versions instead of its current content.

    "format" (optional, default "json") returns "content" (a YAML
    rendering, via _to_yaml, backend/exporters/openapi_exporter.py)
    instead of "schema" -- the identical "json"/"yaml" choice POST
    /api/export-openapi's own "format" already offers for a real
    compile's schema, closing the one gap left between this preview and
    its own real-compile counterpart: every other field this endpoint
    already mirrors from POST /api/export-openapi, but a caller wanting
    to preview the YAML rendering (e.g. to diff against a checked-in
    openapi.yaml, or feed straight into a YAML-based OpenAPI tool)
    previously had no way to get it without compiling for real. An
    unrecognized "format" is rejected with 400, the identical message
    POST /api/export-openapi's own check already gives.
    """

    notebook_path = data.get("notebook_path")

    if not notebook_path:

        raise HTTPException(
            status_code=400,
            detail="notebook_path is required"
        )

    only = data.get("only")
    exclude = data.get("exclude")
    tags = data.get("tags")
    # "drop_past_sunset": preview exactly what POST /api/compile would
    # produce with its own identical option -- see
    # _drop_past_sunset_selection.
    drop_past_sunset = bool(data.get("drop_past_sunset", False))
    version_id = data.get("version_id")

    for field_name, field_value in (("only", only), ("exclude", exclude)):

        if field_value is not None and (
            not isinstance(field_value, list)
            or not all(isinstance(item, str) for item in field_value)
        ):
            raise HTTPException(
                status_code=400,
                detail=f"{field_name} must be a list of strings"
            )

    # Mirrors POST /api/compile's own identical "tags" validation -- see
    # apply_tag_selection below for the "exact schema a real compile
    # would produce" gap this closes here too.
    if tags is not None and (
        not isinstance(tags, list)
        or not all(isinstance(tag, str) and tag for tag in tags)
    ):
        raise HTTPException(
            status_code=400,
            detail="tags must be a list of non-empty strings"
        )

    if only and exclude:

        raise HTTPException(
            status_code=400,
            detail="only and exclude can't both be given -- choose one."
        )

    export_format = data.get("format", "json")

    if export_format not in ("json", "yaml"):

        raise HTTPException(
            status_code=400,
            detail="format must be 'json' or 'yaml'"
        )

    expected_sha256 = data.get("expected_sha256")

    if expected_sha256 is not None and not isinstance(expected_sha256, str):

        raise HTTPException(
            status_code=400,
            detail="expected_sha256 must be a string"
        )

    full_path = _resolve_preview_content_path(notebook_path, version_id)

    _verify_expected_notebook_sha256(full_path, expected_sha256)

    # Unique per call -- never GENERATED_DIR's own package_name -- so this
    # can never collide with (or evict) whatever this long-running
    # dashboard process may already have cached in sys.modules for a real
    # compiled app. See this endpoint's own docstring for why the schema
    # itself is unaffected by which package name is actually used here.
    temp_package_name = f"_notebook_to_api_openapi_preview_{uuid.uuid4().hex}"

    try:

        notebook = load_notebook(str(full_path))

        if tags:
            only, exclude = apply_tag_selection(
                str(full_path), tags, only, exclude
            )

        only, exclude, dropped_past_sunset = _drop_past_sunset_selection(
            str(full_path), only, exclude, drop_past_sunset,
        )

        code_cells = [
            cell for cell in extract_code_cells(notebook)
            if is_parseable_python(cell)
        ]

        functions = []

        for cell in code_cells:
            functions.extend(extract_functions_from_code(cell))

        functions = deduplicate_functions_by_name(functions)

        functions, exclude = _drop_private_functions(
            functions, code_cells, only, exclude
        )

        functions = _filter_functions_by_name(functions, only, exclude)

        package_name = _next_compile_package_name(GENERATED_DIR)

        # Same "# notebook-to-api: background"/"# notebook-to-api: sync"
        # directive compile_notebook_to_api already honors -- without
        # this, the schema built below (via a real app.openapi() call
        # against the generated app -- see this endpoint's own docstring)
        # would carry the wrong "x-notebook-to-api-async"/task_id response
        # shape for a function whose classification a notebook explicitly
        # corrected, contradicting what a real compile of the same
        # notebook would actually produce.
        background_overrides = _extract_background_overrides(code_cells)

        # Same "# notebook-to-api: deprecated" directive a real compile
        # already honors -- without this, this schema's own served
        # "deprecated": true would never reflect it, contradicting what a
        # real compile of the same notebook would actually produce.
        deprecated_overrides = _extract_deprecated_functions(code_cells)

        app_code = generate_fastapi_code(
            functions, temp_package_name,
            source_notebook_sha256=hash_notebook_file(full_path),
            notebook_to_api_version=NOTEBOOK_TO_API_VERSION,
            background_overrides=background_overrides,
            deprecated_overrides=deprecated_overrides,
            timeout_overrides=_extract_timeout_overrides(code_cells),
            rate_limit_overrides=_extract_rate_limit_overrides(code_cells),
            cache_overrides=_extract_cache_overrides(code_cells),
            tag_overrides=_extract_tag_overrides(code_cells),
        )

    except ReservedFunctionNameError as e:

        raise HTTPException(
            status_code=400,
            detail=str(e)
        )

    except MALFORMED_NOTEBOOK_ERRORS as e:

        raise HTTPException(
            status_code=400,
            detail=f"Uploaded file is not a valid Jupyter notebook: {_public_error_text(e)}"
        )

    except ValueError as e:

        raise HTTPException(
            status_code=400,
            detail=str(e)
        )

    except Exception as e:

        raise HTTPException(
            status_code=500,
            detail=f"Preview error: {str(e)}"
        )

    with tempfile.TemporaryDirectory(
        prefix="notebook_to_api_openapi_preview_"
    ) as temp_root:

        temp_output_dir = os.path.join(temp_root, temp_package_name)

        # Creates temp_output_dir itself (parents=True) along with
        # temp_output_dir/runtime/ -- identical layout a real compile
        # writes under GENERATED_DIR, just rooted at a throwaway
        # directory instead.
        write_runtime_module(code_cells, temp_output_dir)

        with open(
            os.path.join(temp_output_dir, "app.py"), "w", encoding="utf-8"
        ) as f:
            f.write(app_code)

        try:

            from backend.exporters.openapi_exporter import OpenAPIBuildBusy, isolated_openapi_schema

            # Importing the generated app runs the uploaded notebook's top-level code, so it
            # happens in a child process, never in this dashboard.
            schema = isolated_openapi_schema(temp_output_dir, temp_package_name)

        except OpenAPIBuildBusy as e:

            raise HTTPException(status_code=503, detail=str(e), headers={"Retry-After": "5"})

        except Exception as e:

            raise HTTPException(
                status_code=422,
                detail=(
                    "Generated app failed to import while building the "
                    f"OpenAPI preview: {_public_error_text(e)}. If the notebook imports a "
                    "third-party package not installed in this dashboard's "
                    "own Python environment, this can fail here even "
                    "though a real POST /api/compile (which never imports "
                    "the notebook's own code, only parses it) would still "
                    "succeed -- see this endpoint's own docstring."
                )
            )

    response = {
        "status": "success",
        "notebook": notebook_path,
        "version_id": version_id,
        "dropped_past_sunset": dropped_past_sunset,
        "package_name": package_name,
        "format": export_format,
    }

    if export_format == "json":
        response["schema"] = schema
    else:
        from backend.exporters.openapi_exporter import _to_yaml
        response["content"] = _to_yaml(schema)

    return response


def _notebook_storage_status():
    """Whether notebooks, versions and generated apps survive a restart (no paths in the answer)."""
    from backend.dashboard_storage import notebook_storage_status

    return notebook_storage_status({
        "uploads": UPLOAD_DIR, "generated": GENERATED_DIR, "generated_apps": GENERATED_APPS_DIR,
    })


def _notebook_storage_prometheus():
    try:
        durable = 1 if _notebook_storage_status()["durable"] else 0
    except Exception:  # noqa: BLE001 - metrics must never break the scrape
        return ""
    return (
        "# HELP notebook_to_api_notebook_storage_durable 1 when uploaded notebooks, versions and generated apps survive a restart.\n"
        "# TYPE notebook_to_api_notebook_storage_durable gauge\n"
        f"notebook_to_api_notebook_storage_durable {durable}\n"
    )


def _audit_health_prometheus():
    from backend.observability.deployment_governance_audit_health import audit_health

    try:
        return audit_health.prometheus_text()
    except Exception:  # noqa: BLE001 - metrics must never break the scrape
        return ""


def _record_governance(action, data, outcome, response=None, error=None, idempotency_key=None, actor="dashboard"):
    """Append one compile/deploy outcome to the governance audit chain.

    Uses the same audit service GET /governance/audit reads. A recording failure never
    changes the operation's own outcome (the compile/deploy really happened or really
    failed); it is logged and reported to the caller in "governance_audit_error"."""
    try:
        from backend.observability.deployment_governance_api import _build_audit_service

        data = data if isinstance(data, dict) else {}
        notebook = data.get("notebook") or data.get("notebook_path")
        notebook = os.path.basename(notebook) if isinstance(notebook, str) and notebook else None
        resp = response if isinstance(response, dict) else {}
        metadata = {"notebook": notebook, "per_notebook": bool(data.get("per_notebook") or data.get("notebook"))}
        for key in ("version", "tag", "image", "pushed", "sha256", "compiled_sha256"):
            if isinstance(resp.get(key), (str, int, bool)):
                metadata[key] = resp[key]
        if error is not None:
            metadata["error"] = str(error)[:300]
        service = _build_audit_service()
        fields = dict(
            action=action,
            actor=actor,
            resource=f"notebook:{notebook}" if notebook else "generated",
            outcome=outcome,
            metadata=metadata,
        )
        if idempotency_key is None:
            return service.record(**fields)
        # One record per request id and outcome: a retry of the same request (a lost response, a
        # restart in between) points at the record it already produced instead of adding a second.
        record, created = service.record_once(idempotency_key=f"{idempotency_key}:{outcome}", **fields)
        return types.SimpleNamespace(
            sequence=record.sequence, record_hash=record.record_hash, replayed=not created
        )
    except Exception as exc:  # noqa: BLE001 - auditing must not break the operation
        if not getattr(exc, "audit_failure_counted", False):
            from backend.observability.deployment_governance_audit_health import audit_health

            audit_health.record_failure(exc)  # failed before the store was reached (e.g. misconfigured)
        logging.getLogger("uvicorn.error").warning("governance audit record failed (%s)", type(exc).__name__)
        return exc


_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def _idempotency_key(request):
    key = request.headers.get("Idempotency-Key")
    if key is None:
        return None
    if not _IDEMPOTENCY_KEY.match(key):
        raise HTTPException(status_code=400, detail="Idempotency-Key must be 1-128 characters of letters, digits and . _ : -")
    return key


def _request_actor(request):
    """The authenticated dashboard key's name (see NOTEBOOK_API_DASHBOARD_KEYS), else "dashboard"."""
    return getattr(getattr(request, "state", None), "dashboard_actor", None) or "dashboard"


def _audited(action, data, run, idempotency_key=None, actor="dashboard"):
    """Run `run()`, record its success or failure exactly once, and re-raise failures.

    The record's stable reference goes back to the caller: as "governance_audit" in a success
    body, and as the X-Governance-Audit-Sequence header on an HTTP failure. If the audit store
    itself failed, the operation's own result is returned unchanged plus "governance_audit_error"."""
    try:
        result = run()
    except BaseException as exc:
        recorded = _record_governance(
            action, data, "failure", error=getattr(exc, "detail", exc), idempotency_key=idempotency_key, actor=actor
        )
        if isinstance(exc, HTTPException) and not isinstance(recorded, Exception):
            exc.headers = {**(exc.headers or {}), "X-Governance-Audit-Sequence": str(recorded.sequence)}
        raise
    recorded = _record_governance(action, data, "success", response=result, idempotency_key=idempotency_key, actor=actor)
    if isinstance(result, dict):
        if isinstance(recorded, Exception):
            result = {**result, "governance_audit_error": "governance audit record could not be written"}
        else:
            result = {**result, "governance_audit": {
                "sequence": recorded.sequence, "record_hash": recorded.record_hash,
                **({"replayed": True} if getattr(recorded, "replayed", False) else {}),
            }}
    return result


def _dashboard_package_name(directory=None):
    """The package name of the app that is in GENERATED_DIR: the name its compile recorded, or the directory's
    name for output compiled the legacy way."""
    return package_name_for_output_dir(directory or GENERATED_DIR)


def _next_compile_package_name(directory=None):
    """The package name the next compile will give the app, which is what a preview must show."""
    from backend.compiler import DETERMINISTIC_PACKAGE_NAME, deterministic_enabled

    if deterministic_enabled():
        return DETERMINISTIC_PACKAGE_NAME
    return package_name_for_output_dir(directory or GENERATED_DIR)


def _build_summary(output_dir):
    """What the compile recorded about the build, for the dashboard: security profile, dependency lock, artifact
    identity and whether it was deterministic. Read from .compile_metadata.json, so the UI shows what was actually
    written, never a default; {} when the file is missing or unreadable."""
    try:
        with open(os.path.join(output_dir, ".compile_metadata.json"), encoding="utf-8") as f:
            metadata = json.load(f)
    except (OSError, ValueError):
        return {}
    return {key: metadata[key] for key in ("security_profile", "dependency_lock", "artifact_identity", "deterministic",
                                           "package_name") if key in metadata}


def _boolean_option(data, name):
    value = data.get(name, False)
    if not isinstance(value, bool):
        raise HTTPException(status_code=400, detail=f"{name} must be a boolean")
    return value


def _dependency_pin_summary(output_dir, resolution=None):
    """{"pinned": [...], "unpinned": [...]} for the requirements.txt in `output_dir`, plus the
    resolver's own outcome ("resolution") when version resolution ran for this request."""
    path = Path(output_dir) / "requirements.txt"
    lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines()] if path.is_file() else []
    lines = [line for line in lines if line and not line.startswith("#")]
    unpinned = set(unpinned_requirements(str(path))) if path.is_file() else set()
    summary = {"pinned": [l for l in lines if l not in unpinned], "unpinned": [l for l in lines if l in unpinned]}
    from backend.compiler import dependency_lock_state

    summary["lock"] = dependency_lock_state(str(output_dir))
    if resolution is not None:
        summary["resolution"] = resolution.get("result") or {"status": "nothing_to_resolve"}
    return summary


def _unpinned_detail(summary):
    detail = "requirements.txt is not reproducible: " + ", ".join(summary["unpinned"]) + " are not version-pinned."
    result = summary.get("resolution") or {}
    if result.get("status") == "unresolved":
        detail += f" Version resolution failed ({result.get('reason')}); check the network and recompile."
    elif summary.get("resolution") is None:
        detail += " Set resolve_versions or install the libraries where the dashboard runs, then recompile."
    return detail + " The compiled files were written."




@router.post("/compile")
def compile_notebook_endpoint(data: dict, request: Request):
    """Compile an uploaded notebook; the outcome is recorded in the governance audit trail
    (once per Idempotency-Key and outcome, when that header is sent)."""
    idempotency_key = _idempotency_key(request)
    # The dashboard's CompileSlotMiddleware (backend/dashboard_compile_slots.py) bounds how many of these
    # run at once and stops queueing a request whose client has gone.
    return _audited("notebook.compile", data, lambda: _compile_with_lifecycle(data), idempotency_key, _request_actor(request))


def _compile_with_lifecycle(data: dict):
    """Compile an uploaded notebook (see _compile_notebook_locked for the request fields).

    Serialized with that notebook's own delete and rename: a compile can no longer run
    against a notebook that is being removed, publish an app for a notebook that was just
    deleted, or leave behind an empty app directory when it fails."""
    name = data.get("notebook_path") if isinstance(data, dict) else None
    if not isinstance(name, str) or not name:
        return _compile_notebook_locked(data)  # the usual validation error
    base = os.path.basename(name)
    per_notebook = bool(data.get("per_notebook"))
    with _notebook_lifecycle(base):
        app_dir = Path(GENERATED_APPS_DIR) / _notebook_app_id(base) if per_notebook else None
        existed = app_dir is not None and app_dir.is_dir()
        from backend.compile_transaction import compile_transaction

        try:
            # Whatever makes this compile fail, the app that was being served from the directory stays as it was.
            with compile_transaction(app_dir or GENERATED_DIR) as transaction:
                response = _compile_notebook_locked(data)
                if isinstance(response, JSONResponse) and response.status_code >= 400:
                    transaction.fail()
            if transaction.failed and app_dir is not None and not existed:
                shutil.rmtree(app_dir, ignore_errors=True)
            return response
        except BaseException:
            if app_dir is not None and not existed:
                shutil.rmtree(app_dir, ignore_errors=True)  # only what this failed compile created
            raise


@_with_companion_files
def _compile_notebook_locked(
    data: dict
):
    """Compile notebook to API.

    "only"/"exclude" (each an optional list of function names) restrict
    which functions become endpoints, the same --only/--exclude the CLI's
    own local `compile`, `deploy`, `serve`, and `watch` commands already
    accept (see _filter_functions_by_name, backend/compiler.py) -- before
    this, a notebook uploaded to a running dashboard and compiled via this
    endpoint (or the CLI's `remote-compile`, which calls it) always
    exposed every function as its own endpoint, with no way to keep a
    slow or still-broken function's endpoint out of the compiled app
    short of deleting it from the notebook outright, then re-uploading.

    "version_id" (optional, see _resolve_preview_content_path above)
    compiles one of "notebook_path"'s own previously snapshotted versions
    instead of its current content. POST /api/validate,
    /api/requirements-preview, /api/app-preview, and /api/curl-preview
    already let a caller check/preview an old version this same way --
    but actually *serving* one meant first POST
    .../versions/{version_id}/restore-ing it over the notebook's own
    current content (permanently overwriting whatever was there, even
    though that's itself undoable) just to get GENERATED_DIR to reflect
    it. This compiles the version's own content directly into
    GENERATED_DIR, with the notebook's current content on disk left
    completely untouched.

    The compiled app's own .compile_metadata.json still records this
    notebook (not the version snapshot's own internal path under
    UPLOAD_DIR/.versions/) as "source_notebook" -- see
    write_compile_metadata's own docstring -- so every existing
    "currently_compiled"/staleness check (GET /api/notebooks,
    /api/health, /api/generated, ...) keeps recognizing this notebook as
    the one currently served, correctly flagged as changed-since-compile
    (its current content really does differ from what's now running)
    until it's recompiled from its current content or this same version
    again.

    "smoke_test" (optional, default false) additionally imports the just-
    written "<package_name>.app" in this dashboard process itself and
    calls its own GET /health, adding a "smoke_test":
    {"passed", "status_code", "detail"} field to the response -- see
    _run_compile_smoke_test's own docstring for exactly what this catches
    (and its caveat) that every purely-static check this endpoint already
    performs can't. Off by default: importing and actually running the
    compiled app has a real cost this endpoint didn't previously pay on
    every compile, and a caller not asking for it sees this response
    completely unchanged.

    "expected_sha256" (optional), see _verify_expected_notebook_sha256
    above, rejects the request with 400 before compiling anything -- and
    before GENERATED_DIR is touched at all -- if the resolved content
    ("notebook_path"'s current content, or "version_id"'s snapshot when
    given) doesn't match.
    """

    notebook_path = data.get(
        "notebook_path"
    )

    if not notebook_path:

        raise HTTPException(
            status_code=400,
            detail="notebook_path is required"
        )

    only = data.get("only")
    per_notebook = bool(data.get("per_notebook"))
    GENERATED_DIR = _generated_root(notebook_path if per_notebook else None, create=True)

    exclude = data.get("exclude")
    version_id = data.get("version_id")
    smoke_test = bool(data.get("smoke_test", False))
    data_allow_import_errors = bool(data.get("allow_import_errors", False))
    # "drop_past_sunset": the same `compile --drop-past-sunset` the CLI
    # already offers locally -- leave out every deprecated function whose
    # own "sunset: YYYY-MM-DD" is today (UTC) or earlier, so a dashboard
    # rebuild actually carries out the removal the Sunset header promised.
    drop_past_sunset = bool(data.get("drop_past_sunset", False))
    expected_sha256 = data.get("expected_sha256")
    # "tags": compile only the endpoints carrying one of these OpenAPI
    # tags (a "# notebook-to-api: tag <Name>" override or the inferred
    # Training/Inference/... tag) -- resolved into "only" below.
    tags = data.get("tags")

    if version_id is not None and not isinstance(version_id, str):

        raise HTTPException(
            status_code=400,
            detail="version_id must be a string"
        )

    if expected_sha256 is not None and not isinstance(expected_sha256, str):

        raise HTTPException(
            status_code=400,
            detail="expected_sha256 must be a string"
        )

    # Mirrors the "tag"/"platform" string-type checks POST /api/deploy
    # already makes on its own client-supplied fields: `only`/`exclude`
    # flow straight into set(...) inside _filter_functions_by_name below,
    # so a non-list value (a bare string, a number, ...) would otherwise
    # either misbehave silently (a string iterates character-by-character)
    # or crash with an unhandled TypeError, instead of a clean 400.
    for field_name, field_value in (("only", only), ("exclude", exclude)):

        if field_value is not None and (
            not isinstance(field_value, list)
            or not all(isinstance(item, str) for item in field_value)
        ):
            raise HTTPException(
                status_code=400,
                detail=f"{field_name} must be a list of strings"
            )

    if tags is not None and (
        not isinstance(tags, list)
        or not all(isinstance(tag, str) and tag for tag in tags)
    ):
        raise HTTPException(
            status_code=400,
            detail="tags must be a list of non-empty strings"
        )

    # Same contract as the CLI: resolve and pin by default; "resolve_versions": false (or
    # NOTEBOOK_API_RESOLVE_VERSIONS=0) deliberately leaves libraries floating.
    from backend.compiler import resolve_versions_enabled

    resolve_versions = (
        _boolean_option(data, "resolve_versions") if "resolve_versions" in data else resolve_versions_enabled()
    )
    require_pinned = _boolean_option(data, "require_pinned")
    allow_network = _boolean_option(data, "allow_network")
    deterministic = _boolean_option(data, "deterministic") if "deterministic" in data else None
    hash_lock = _boolean_option(data, "hash_lock") if "hash_lock" in data else None

    if only and exclude:

        raise HTTPException(
            status_code=400,
            detail="only and exclude can't both be given -- choose one."
        )

    full_path = resolve_upload_path(notebook_path)

    # .is_file(), not .exists() -- see the identical fix and its docstring
    # on POST /api/inspect's own resolve_upload_path check above. This
    # endpoint doesn't crash unhandled the way that one did (the
    # IsADirectoryError load_notebook raises for a directory lands inside
    # this function's own broad `except Exception` below), but it still
    # surfaced as an unhelpful `500 {"detail": "Compilation error: [Errno
    # 21] Is a directory: ..."}` instead of the same clean 404 a missing
    # or otherwise-invalid notebook_path already gets.
    if not full_path.is_file():

        raise HTTPException(
            status_code=404,
            detail="Notebook file not found"
        )

    # Only resolved once "notebook_path" itself is confirmed to exist
    # (the check just above) -- an unknown version_id against a real
    # notebook gets its own clear 404 ("Notebook version not found") from
    # _resolve_preview_content_path, rather than the notebook's own
    # "Notebook file not found" one.
    content_path = (
        _resolve_preview_content_path(notebook_path, version_id)
        if version_id is not None else full_path
    )

    _verify_expected_notebook_sha256(content_path, expected_sha256)

    try:

        # A cheap up-front validity check (mirroring the identical
        # load_notebook call every other route in this file makes before
        # doing anything else) so a malformed notebook is reported as the
        # MALFORMED_NOTEBOOK_ERRORS 400 below, rather than surfacing from
        # deep inside compile_notebook as an unrelated-looking failure.
        load_notebook(
            str(content_path)
        )

        # Folded into "exclude" -- or, when "only" was given instead (the
        # two are mutually exclusive above), removed from "only" -- before
        # compile_notebook ever sees either list.
        if tags:
            only, exclude = apply_tag_selection(
                str(content_path), tags, only, exclude
            )

        dropped_past_sunset = []
        if drop_past_sunset:
            dropped_past_sunset = sorted(past_sunset_functions(
                inspect_notebook_data(notebook_path=str(content_path))[
                    "deprecated_functions"
                ]
            ))
        if dropped_past_sunset:
            if only:
                only = [name for name in only if name not in dropped_past_sunset]
                if not only:
                    # ValueError, not HTTPException: this runs inside the
                    # try below, whose `except ValueError` already maps to
                    # a 400 (a bare HTTPException would hit the catch-all
                    # `except Exception` and surface as a 500).
                    raise ValueError(
                        "Every function in \"only\" is past its sunset "
                        "date, so drop_past_sunset left nothing to compile."
                    )
            else:
                exclude = sorted(set(exclude or []) | set(dropped_past_sunset))

        # Request-scoped: resolving_versions sets a ContextVar for this call only, so concurrent
        # compiles (each in its own worker thread) can neither inherit nor leak resolver state.
        from backend.compiler import deterministic_compilation, deterministic_enabled
        from backend.generator.security_profile import declaring_network_access

        with (resolving_versions() if resolve_versions else contextlib.nullcontext()) as resolution, \
                declaring_network_access(True if allow_network else None), \
                (deterministic_compilation() if deterministic_enabled(deterministic) else contextlib.nullcontext()):
            compile_notebook(
                str(content_path),
                GENERATED_DIR,
                only=only,
                exclude=exclude,
                source_notebook_path=str(full_path),
                version_id=version_id,
            )
        dependency_pins = _dependency_pin_summary(GENERATED_DIR, resolution)
        if require_pinned and dependency_pins["unpinned"]:
            raise HTTPException(
                status_code=422,
                detail=_unpinned_detail(dependency_pins),
            )

        # Hash-lock by default, like the CLI: complete lock when it can be resolved, otherwise the honest weaker state.
        from backend.compiler import VersionResolutionError, apply_hash_lock, dependency_lock_state, hash_lock_enabled
        if hash_lock_enabled(hash_lock):
            try:
                apply_hash_lock(GENERATED_DIR)
                dependency_pins["hash_lock"] = {"status": "locked"}
            except VersionResolutionError as exc:
                dependency_pins["hash_lock"] = {"status": "unavailable", "reason": str(exc)[:300]}
                if hash_lock is True:
                    raise HTTPException(status_code=422, detail=f"hash_lock was requested but could not be made: {exc}") from None
        else:
            dependency_pins["hash_lock"] = {"status": "disabled"}
        dependency_pins["lock"] = dependency_lock_state(GENERATED_DIR)

        # inspect_notebook_data (backend/inspector.py) already computes
        # everything this response needs -- functions, endpoints,
        # skipped_functions, dependencies, generated_files -- and is
        # exactly what the CLI's `compile --json` already returns for the
        # identical operation (see _dispatch_core_command in cli.py).
        # Before this, this endpoint hand-rolled its own, separate
        # extraction of functions/endpoints/skipped_functions instead of
        # reusing it, which meant its response was a strict *subset* of
        # what `compile --json` gives for the same compile: no
        # "dependencies" (what actually got pinned into requirements.txt,
        # and from there the Docker image `deploy`/`docker build` would
        # ship) and no "generated_files" (what a caller could go fetch via
        # GET /api/download or /api/generated/{filename}) -- a dashboard
        # frontend showing "here's what your notebook compiled into" had
        # no way to answer either question without a separate, redundant
        # POST /api/inspect call right after.
        #
        # compile_notebook (just above) only holds COMPILE_LOCK for its
        # own write phase, releasing it before returning -- so this read
        # needs its own lock, the same way POST /api/inspect's identical
        # call into inspect_notebook_data now does. Without it, a
        # concurrent POST /api/compile for a *different* notebook racing
        # in this exact window runs clear_stale_export_artifacts as part
        # of its own recompile, which rmtree's the sdk/ subdirectory --
        # the os.walk inside inspect_notebook_data's "generated_files"
        # field (_list_generated_files) can raise FileNotFoundError if
        # that subdirectory disappears out from under it mid-walk.
        with COMPILE_LOCK:

            data = inspect_notebook_data(
                str(content_path),
                GENERATED_DIR
            )

        # inspect_notebook_data re-parses the notebook fresh, with no idea
        # only/exclude just restricted which functions the compile above
        # actually turned into endpoints -- the same fix-up the CLI's own
        # `compile --json --only ...` already applies to its identical
        # inspect_notebook_data call (see _dispatch_core_command in
        # cli.py). Without it, this response's "functions"/"endpoints"
        # would list every *other* function the notebook defines too,
        # claiming endpoints exist for functions the compiled app doesn't
        # actually have.
        if only or exclude:

            data["functions"] = _filter_functions_by_name(
                data["functions"], only, exclude
            )

            kept_names = {func["name"] for func in data["functions"]}

            data["endpoints"] = [
                endpoint for endpoint in data["endpoints"]
                if endpoint["path"].lstrip("/") in kept_names
            ]

        _append_compile_history_entry({
            "compiled_at": datetime.now(timezone.utc).isoformat(),
            "notebook_filename": notebook_path,
            "source_notebook_sha256": hash_notebook_file(str(content_path)),
            "version_id": version_id,
            "only": only,
            "exclude": exclude,
            # The request's own "tags" -- "only"/"exclude" above are recorded
            # post-tag-resolution, so without this a tag-scoped compile is
            # indistinguishable from one that named those functions itself.
            "tags": tags or None,
            # Which of "exclude" drop_past_sunset added (vs. the caller's own
            # names) -- otherwise indistinguishable in this record.
            "dropped_past_sunset": dropped_past_sunset,
            "endpoint_count": len(data["endpoints"]),
            "dependency_count": len(data["dependencies"]),
            "skipped_function_count": len(data["skipped_functions"]),
        })

        response = {
            "status": "success",
            "notebook": notebook_path,
            "version_id": version_id,
            "dropped_past_sunset": dropped_past_sunset,
            "functions": data["functions"],
            "endpoints": data["endpoints"],
            "skipped_functions": data["skipped_functions"],
            "dependencies": data["dependencies"],
            "dependency_pins": dependency_pins,
            "build": _build_summary(GENERATED_DIR),
            "generated_files": data["generated_files"],
            # Things that compile fine but will break or be ignored when the
            # compiled app starts -- see POST /api/validate for each.
            "unrecognized_directives": data["unrecognized_directives"],
            "import_time_hazards": data["import_time_hazards"],
            "cells_with_errors": data["cells_with_errors"],
            **_diagnostic_fields(data, [e["path"] for e in data["endpoints"]]),
            "failure_location": None,
            "message": "Notebook compiled successfully"
        }

        # "allow_import_errors" accepts a notebook that fails on import; the check still runs, so that the answer says
        # which cell fails, and a check that could not run at all is never turned into a success by it.
        # Held for the same reason export-openapi's identical
        # import-then-read already does (see its own comment above):
        # without it, a concurrent POST /api/compile for a
        # *different* notebook racing in this exact window could
        # rewrite GENERATED_DIR out from under this import, or run
        # clear_stale_export_artifacts against it mid-import.
        with COMPILE_LOCK:

            package_name = _dashboard_package_name(GENERATED_DIR)

            _evict_compiled_app_from_module_cache(package_name)

            probe = _run_compile_smoke_test(
                package_name,
                str(Path(GENERATED_DIR).resolve().parent) if per_notebook else None,
                GENERATED_DIR,
            )

        if smoke_test:
            response["smoke_test"] = probe

        validation = import_validation(probe, GENERATED_DIR, package_name)
        response["import_validation"] = validation
        if validation["status"] in ("failed", "unverified"):
            response["failure_location"] = notebook_position(validation["reason"], str(full_path), GENERATED_DIR)
        from backend.validation_stages import contract_entry, record_validation

        response["validation"] = [contract_entry("sandbox_import", validation["status"], validation["reason"],
                                                 validation["code"], str(full_path), response.get("failure_location"))]
        record_validation(GENERATED_DIR, response["validation"])
        where = describe_position(response["failure_location"])
        if validation["status"] == "unverified":
            response["message"] = f"Notebook compiled; its import was NOT verified here: {validation['reason']}{where}"
        if validation["status"] == "unavailable":
            # The check itself could not run, so nothing is known about this app: never call that a success.
            return JSONResponse(status_code=422, content={
                **{key: value for key, value in response.items() if key != "message"},
                "status": "failure", "stage": "import_validation", "error": "import_validation_unavailable",
                "detail": f"The compiled app could not be checked, so it was not accepted: {validation['reason']}",
                "hint": "Fix the cause and compile again.",
            })
        if not data_allow_import_errors and validation["status"] == "failed":
            # The compile itself worked, but the app it wrote cannot import the notebook: every endpoint would
            # fail. Say so instead of "success"; "allow_import_errors": true compiles anyway.
            # Everything the compile learned (skipped functions, inferred background tasks, warnings) stays in the
            # body, exactly as in a success: those diagnostics often explain the failure.
            return JSONResponse(status_code=422, content={
                **{key: value for key, value in response.items() if key != "message"},
                "status": "failure", "stage": "import_validation", "error": "notebook_import_failed",
                "detail": str(probe["detail"]).split(" | child stderr")[0] + where,
                "import_error": probe.get("import_error"),
                "hint": "Fix the notebook's top-level code, or send \"allow_import_errors\": true to compile anyway.",
            })
        if validation["status"] == "failed":
            response["message"] = f"Notebook compiled anyway, but its endpoints will fail: {validation['reason']}{where}"

        return response

    except ReservedFunctionNameError as e:

        # The notebook itself is the problem (a function name collides
        # with an identifier the generated app defines -- see
        # RESERVED_INFRASTRUCTURE_NAMES in generator/api_generator.py),
        # not this server, so this is a 400 the caller can act on by
        # renaming the function and recompiling -- not a 500, which
        # previously made this look like a server-side bug and would
        # misfire any 5xx-based alerting watching this endpoint.
        raise HTTPException(
            status_code=400,
            detail=str(e)
        )

    except MALFORMED_NOTEBOOK_ERRORS as e:

        # load_notebook (the first thing this try block does) is the
        # only thing above that can raise these -- the notebook itself is
        # malformed (invalid JSON, or valid JSON missing required
        # notebook keys), not this server, so this is a 400 the caller
        # can act on the same way ReservedFunctionNameError's 400 already
        # is, not a 500.
        raise HTTPException(
            status_code=400,
            detail=f"Uploaded file is not a valid Jupyter notebook: {_public_error_text(e)}"
        )

    except ValueError as e:

        # _filter_functions_by_name (backend/compiler.py) raises this for
        # an only/exclude name this notebook doesn't actually define --
        # the request's own fault, not this server's, so this is a 400
        # the caller can act on (fix the typo'd name and recompile), not
        # a 500. Also covers compile_notebook_to_api's own "only and
        # exclude can't both be given" ValueError, as a defense-in-depth
        # backstop behind the identical check already made above, before
        # the compile even starts. Ordered after ReservedFunctionNameError
        # and MALFORMED_NOTEBOOK_ERRORS -- both include ValueError
        # subclasses of their own (see their definitions) -- so this only
        # ever catches a "plain" ValueError neither of those already
        # handled with its own, more specific message.
        raise HTTPException(
            status_code=400,
            detail=str(e)
        )

    except HTTPException:

        raise

    except Exception as e:

        raise HTTPException(
            status_code=500,
            detail=f"Compilation error: {str(e)}"
        )


def _evict_compiled_app_from_module_cache(package_name):
    """Remove `package_name` and every submodule already imported from it
    (e.g. "<package_name>.app", "<package_name>.runtime.notebook_module")
    from sys.modules, so the next import re-reads whatever is currently on
    disk instead of returning what got cached from an earlier import in
    this same long-running dashboard process.

    export_openapi_schema (backend/exporters/openapi_exporter.py) imports
    "<package_name>.app" with plain importlib.import_module, which Python
    resolves from sys.modules -- not from disk -- the moment that name has
    already been imported once. Without this, the second /api/compile ->
    /api/export-openapi round trip in the same process silently exported
    the *previous* compile's schema: confirmed by compiling a notebook
    exposing `add`, exporting it, then recompiling to expose `multiply`
    instead and exporting again -- the second export still returned `add`
    in its paths, with the freshly-written app.py on disk never actually
    read. Not applicable to the CLI's own export-openapi/export-sdk
    commands -- each CLI invocation is a fresh Python process with an
    empty sys.modules, so this staleness can only happen here.
    """
    prefix = f"{package_name}."

    for name in list(sys.modules):

        if name == package_name or name.startswith(prefix):
            del sys.modules[name]


SMOKE_TEST_TIMEOUT_SECONDS = int(os.getenv("NOTEBOOK_API_SMOKE_TEST_TIMEOUT_SECONDS", "60"))

_SMOKE_TEST_RESULT_PREFIX = "NOTEBOOK_API_SMOKE_RESULT="

# Run in a child process (see _run_compile_smoke_test): imports the compiled app
# and calls GET /health in-process, then prints one JSON result line.
_SMOKE_TEST_CHILD_SCRIPT = """
import importlib, json, sys
# Only the project root, and last: the parent's sys.path can hold directories such as backend/
# whose platform/ or security/ packages would shadow the standard library and site-packages.
sys.path.append(sys.argv[2])
import os
def _recorded_package(directory):
    try:
        with open(os.path.join(directory, ".compile_metadata.json"), encoding="utf-8") as f:
            return json.load(f).get("package_name")
    except (OSError, ValueError, AttributeError):
        return None
if (len(sys.argv) > 3 and os.path.basename(os.path.abspath(sys.argv[3])) != sys.argv[1]
        and _recorded_package(sys.argv[3]) == sys.argv[1]):
    # only a directory whose compile metadata records this package name may answer to it (as ensure_package_alias)
    import importlib.machinery, importlib.util
    _spec = importlib.machinery.ModuleSpec(sys.argv[1], None, is_package=True)
    _spec.submodule_search_locations = [os.path.abspath(sys.argv[3])]
    sys.modules[sys.argv[1]] = importlib.util.module_from_spec(_spec)
def emit(result):
    print("__PREFIX__" + json.dumps(result), flush=True)
def _confine(path):
    # The notebook's top-level code runs on import: give it what an isolated notebook call gets (no network, no
    # service paths, no credentials, bounded files, memory and processes) before a line of it executes.
    import importlib.util
    spec = importlib.util.spec_from_file_location("_n2a_isolation", path)
    ie = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ie)
    ie.hide_protected_paths()
    ie.scrub_service_secrets()
    ie.block_network()
    ie._apply_file_limits(512, 256)
    headroom = float(os.environ.get("NOTEBOOK_API_SMOKE_TEST_MEMORY_HEADROOM_MB", "4096") or 0)
    if headroom > 0:
        ie._apply_memory_headroom(headroom)
    ie._apply_process_limit(256)
    # Writable: only a scratch directory of its own (tempfile works), as `compile` from the CLI probes the import
    # (NOTEBOOK_API_ISOLATE_SCRATCH_ONLY): a top-level write beside the notebook, or into a folder under /tmp, fails
    # here as it would in the read-only image instead of passing on the dashboard host. The app stays readable.
    import atexit, shutil, tempfile
    try:
        scratch = tempfile.mkdtemp(prefix="n2a-probe-")
    except OSError:  # no writable temp folder at all (a read-only image): nothing is writable, tempfile included
        scratch = None
    if scratch:
        atexit.register(shutil.rmtree, scratch, True)
        for name in ("TMPDIR", "TEMP", "TMP"):
            os.environ[name] = scratch
        tempfile.tempdir = scratch
    if len(sys.argv) > 3:
        os.environ["NOTEBOOK_API_ISOLATE_READ_ALLOW"] = os.pathsep.join(
            p for p in (os.environ.get("NOTEBOOK_API_ISOLATE_READ_ALLOW", ""), os.path.abspath(sys.argv[3])) if p)
    ie.restrict_filesystem()
try:
    _confine(sys.argv[4])
except BaseException as e:
    emit({"passed": False, "status_code": None,
          "detail": "The smoke test was not run: notebook code is only imported inside the same confinement isolated "
                    f"calls get, and it could not be set up ({type(e).__name__}: {e}). Set "
                    "NOTEBOOK_API_SMOKE_TEST_ALLOW_NETWORK=1 only if the notebook must reach the network at import."})
    sys.exit(0)
def location_of(exc):
    # Imported only now: loading backend.compiler first would run before, and could
    # disturb, the import of the compiled app's own dependencies.
    try:
        from backend.compiler import notebook_failure_location
        return notebook_failure_location(exc)
    except Exception:
        return ""
try:
    app = importlib.import_module(sys.argv[1] + ".app").app
except (Exception, SystemExit) as e:
    if isinstance(e, SystemExit):
        detail = (f"Compiled app failed to import: it called sys.exit({e.code!r}) at the top level, "
                  "so a real server would exit on startup")
    else:
        cause = e.__cause__ or e.__context__
        why = f" (caused by {type(cause).__name__}: {cause})" if cause is not None else ""
        detail = f"Compiled app failed to import: {type(e).__name__}: {e}{why}{location_of(e)}"
    import traceback
    traceback.print_exc()
    _p = sys.modules.get("pydantic")
    print(f"child sys.path={sys.path!r} pydantic={getattr(_p, '__file__', None)!r} "
          f"has_BaseModel={hasattr(_p, 'BaseModel')} cwd={__import__('os').getcwd()!r}", file=sys.stderr)
    emit({"passed": False, "status_code": None, "detail": detail})
    sys.exit(0)
try:
    from fastapi.testclient import TestClient
    response = TestClient(app).get("/health")
except Exception as e:
    emit({"passed": False, "status_code": None,
          "detail": f"Compiled app raised handling GET /health: {type(e).__name__}: {e}"})
    sys.exit(0)
if response.status_code == 200:
    # /health is liveness only: with isolated execution the notebook's top-level code runs in a child on first use,
    # so an import-time failure shows up only in /ready (503, notebook_import_failed).
    try:
        ready = TestClient(app).get("/ready")
        body = ready.json() if ready.status_code == 503 else {}
    except Exception:
        body = {}
    if isinstance(body, dict) and body.get("reason") == "notebook_import_failed":
        err = body.get("import_error") or {}
        where = f" at {err['location']}" if err.get("location") else ""
        emit({"passed": False, "status_code": 503, "import_error": err,
              "detail": f"Notebook cannot be imported ({err.get('category', 'error')}): {err.get('error_type', 'Error')}: "
                        f"{err.get('message', '')}{where}. Every endpoint would fail and /ready reports not_ready."})
        sys.exit(0)
emit({"passed": response.status_code == 200, "status_code": response.status_code,
      "detail": None if response.status_code == 200 else response.text})
""".replace("__PREFIX__", _SMOKE_TEST_RESULT_PREFIX)


# Names whose values are never passed to the smoke-test child: it runs uploaded notebook code.
_SMOKE_TEST_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|DASHBOARD", re.IGNORECASE)


def _smoke_test_allows_network():
    return os.getenv("NOTEBOOK_API_SMOKE_TEST_ALLOW_NETWORK", "").strip().lower() in {"1", "true", "yes"}


def _smoke_test_environment():
    """The smoke-test child's environment: no credentials (the rule isolated children use) and the settings its
    confinement reads. The paths to hide are resolved here, in the dashboard's own working directory, because the
    child runs elsewhere and no longer sees the variables that name them."""
    from backend.runtime import isolated_execution

    env = {k: v for k, v in os.environ.items() if not (_SMOKE_TEST_SECRET_NAME.search(k) or isolated_execution._is_hidden_env(k, os.environ))}
    hidden = [p for p in env.get("NOTEBOOK_API_ISOLATE_HIDE_PATHS", "").split(os.pathsep) if p.strip()]
    hidden += isolated_execution.protected_paths(os.environ)
    env["NOTEBOOK_API_ISOLATE_HIDE_PATHS"] = os.pathsep.join(dict.fromkeys(hidden))
    allowed = _smoke_test_allows_network()
    env["NOTEBOOK_API_ISOLATE_ALLOW_NETWORK"] = "1" if allowed else "0"
    env["NOTEBOOK_API_ISOLATE_EXECUTION"] = "0"  # this child is confined itself; import must run the notebook's top-level code
    env["NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK"] = "0" if allowed else "1"
    env["NOTEBOOK_API_ISOLATE_RESTRICT_READS"] = "1"  # the child confines its own filesystem view (see _confine)
    env["NOTEBOOK_API_ISOLATE_SCRATCH_ONLY"] = "1"
    return env


def _kill_process_group(pid, sig=None):
    sig = sig if sig is not None else getattr(signal, "SIGKILL", signal.SIGTERM)
    try:
        if hasattr(os, "killpg"):
            os.killpg(pid, sig)
        else:
            os.kill(pid, sig)
    except OSError:
        pass


def _terminate_process_group(process, grace_seconds=2):
    """SIGTERM the child's whole process group, SIGKILL it if it ignores that, then reap it."""
    _kill_process_group(process.pid, signal.SIGTERM)
    try:
        process.communicate(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        _kill_process_group(process.pid)
        process.communicate()


def _stage_app_for_confined_child(app_dir):
    """A private copy of the app that the smoke-test child can read, as (temp folder, copy); None when it can read the
    app where it is. There are two reasons it cannot, neither the notebook's fault: a dashboard running as root (the
    child gives up root before it imports the notebook, so an app under an owner-only directory is closed to it) and
    NOTEBOOK_API_ISOLATE_HIDE_STORAGE, set in the dashboard's own image, which hides every compiled app from notebook
    code, this one included. The copy holds no .env and no backups, and other apps stay hidden."""
    from backend.runtime import isolated_execution

    drops_root = hasattr(os, "geteuid") and os.geteuid() == 0 and isolated_execution.can_drop_privileges()
    real = os.path.realpath(app_dir)
    hidden = any(os.path.commonpath([real, path]) == path for path in isolated_execution.protected_paths(os.environ))
    if not drops_root and not hidden:
        return None
    folder = tempfile.mkdtemp(prefix="n2a-smoke-")
    try:
        copy = os.path.join(folder, os.path.basename(os.path.abspath(app_dir)))
        shutil.copytree(app_dir, copy, symlinks=True,
                        ignore=shutil.ignore_patterns(".env", ".env.local", ".compile-backups", "__pycache__", "sdk"))
        owner = isolated_execution._UNPRIVILEGED_ID
        for root, directories, files in os.walk(folder) if drops_root else ():
            for path in [root, *(os.path.join(root, name) for name in directories + files)]:
                os.chown(path, owner, owner, follow_symlinks=False)
    except OSError:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return folder, copy


def _run_compile_smoke_test(package_name, app_parent=None, app_dir=None):
    """_smoke_test_app on an app the child is certain to be able to read (see _stage_app_for_confined_child)."""
    app_dir = app_dir or GENERATED_DIR
    try:
        staged = _stage_app_for_confined_child(app_dir) if os.path.isdir(app_dir) else None
    except OSError as e:
        return {"passed": False, "status_code": None, "detail": f"Could not start the smoke test: {e}"}
    if staged is None:
        return _smoke_test_app(package_name, app_parent, app_dir)
    try:
        return _smoke_test_app(package_name, staged[0], staged[1])
    finally:
        shutil.rmtree(staged[0], ignore_errors=True)


def _smoke_test_app(package_name, app_parent=None, app_dir=None):
    """Actually import the just-compiled "<package_name>.app" module and
    call its own GET /health in-process, to catch a class of failure
    nothing else at compile time can: every check POST /api/compile
    already performs (the reserved-name-collision check, inspect_notebook_data's
    own AST-level parsing) is purely static -- none of them actually
    execute a single line of the generated Python source. A bug in
    generate_fastapi_code itself (this project's own commit history has
    fixed more than one "confirmed exploitable" SyntaxError from an
    unescaped quote embedded in a hand-written f-string there) can still
    write a syntactically-broken app.py that every one of those static
    checks passes cleanly, only to fail the moment anything -- `deploy`'s
    own `docker build`, or a real `uvicorn <package>.app:app` -- actually
    tries to run it.

    Returns {"passed": bool, "status_code": int | None, "detail": str |
    None} -- never raises. A failed smoke test does not mean the compile
    itself failed: every file compile_notebook_to_api wrote is still on
    disk exactly as it was, and still what POST /api/deploy would build
    from -- this is a diagnostic on top of an already-successful compile,
    not a retroactive verdict on it.

    The import and request run in a child Python process bounded by
    SMOKE_TEST_TIMEOUT_SECONDS: notebook code runs at import time, so a
    notebook that hangs or calls os._exit() would otherwise block this
    endpoint (holding COMPILE_LOCK) or kill the whole dashboard.

    Caveat, spelled out here since it's easy to misread a failure as a
    codegen bug when it isn't one: this imports the compiled app inside
    *this dashboard process's own* Python environment, not inside a
    fresh container built from the requirements.txt this same compile
    just pinned. A dependency genuinely only ever installed in the
    deploy target's own image (never on the machine running this
    dashboard) will legitimately fail this smoke test even though a real
    `docker build`/deploy would succeed against it. A passing smoke test
    is a strong signal; a failing one is only ever a prompt to check
    why, not proof the compile itself is broken.
    """
    try:
        process = subprocess.Popen(
            [sys.executable, "-c", _SMOKE_TEST_CHILD_SCRIPT, package_name, str(Path(__file__).resolve().parents[2]),
             str(Path(app_dir or GENERATED_DIR).resolve()),
             str(Path(__file__).resolve().parents[1] / "runtime" / "isolated_execution.py")],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=app_parent or os.getcwd(),
            env=_smoke_test_environment(),
            start_new_session=True,
        )
    except OSError as e:
        return {"passed": False, "status_code": None, "detail": f"Could not start the smoke test: {e}"}

    deadline = time.monotonic() + SMOKE_TEST_TIMEOUT_SECONDS
    try:
        while True:
            try:
                stdout, stderr = process.communicate(timeout=max(0.01, min(0.2, deadline - time.monotonic())))
                break
            except subprocess.TimeoutExpired:
                if compile_cancellation.cancelled():  # the slot lease was lost: stop the child now, not after its timeout
                    _terminate_process_group(process)
                    raise compile_cancellation.CompileCancelled("the compile slot lease was lost; the compile was stopped") from None
                if time.monotonic() < deadline:
                    continue
                _terminate_process_group(process)
                return {
                    "passed": False,
                    "status_code": None,
                    "detail": (
                        f"Compiled app did not answer GET /health within {SMOKE_TEST_TIMEOUT_SECONDS} "
                        "seconds (its notebook code may block at import); set "
                        "NOTEBOOK_API_SMOKE_TEST_TIMEOUT_SECONDS to allow longer"
                    ),
                }
    except BaseException:
        _terminate_process_group(process)
        raise
    finally:
        # Anything the notebook left running in the child's session goes with it.
        _kill_process_group(process.pid)

    completed = subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)

    for line in reversed(completed.stdout.splitlines()):
        if line.startswith(_SMOKE_TEST_RESULT_PREFIX):
            try:
                result = json.loads(line[len(_SMOKE_TEST_RESULT_PREFIX):])
            except ValueError:
                break
            if not result.get("passed") and stderr.strip():
                # The child's traceback: the one-line detail alone can hide which import failed.
                result["detail"] = f"{result.get('detail')} | child stderr: {stderr.strip()[-3500:]}"
            return result
    tail = (completed.stderr or completed.stdout).strip().splitlines()[-1:] or [""]
    return {
        "passed": False,
        "status_code": None,
        "detail": (
            f"Compiled app exited with status {completed.returncode} before answering "
            f"GET /health (the notebook may call exit at import): {tail[0]}"
        ),
    }


@router.post("/export-openapi")
def export_openapi_endpoint(
    data: dict = None
):
    """Export the OpenAPI schema for the most recently compiled app and
    return it inline, so the dashboard frontend can show/download it
    without shelling out to the `export-openapi` CLI command."""

    from backend.exporters.openapi_exporter import export_openapi_schema

    data = data or {}

    GENERATED_DIR = _generated_root(data.get("notebook"))

    export_format = data.get("format", "json")

    if export_format not in ("json", "yaml"):

        raise HTTPException(
            status_code=400,
            detail="format must be 'json' or 'yaml'"
        )

    output_path = os.path.join(
        GENERATED_DIR,
        f"openapi.{export_format}"
    )

    try:

        # Held for the same reason POST /api/compile's writes hold it
        # (see COMPILE_LOCK in backend/compiler.py): without it, this
        # could import "<package_name>.app" mid-write from a concurrent
        # compile racing it on another thread, reading a torn mix of the
        # old and new compiled output instead of a consistent one.
        #
        # Extended to cover the read-back below too, not just the write --
        # confirmed exploitable: releasing the lock right after
        # export_openapi_schema writes output_path and only then reading
        # it back left a window where a concurrent POST /api/compile
        # racing in could run clear_stale_export_artifacts as part of its
        # own recompile, which unlinks openapi.json/.yaml unconditionally.
        # Reproduced directly against clear_stale_export_artifacts: a file
        # written successfully one moment raised a bare FileNotFoundError
        # on the very next read, immediately after -- this endpoint's own
        # write succeeding gave no guarantee its own read-back, a few
        # lines later, still would.
        with COMPILE_LOCK:

            package_name = _dashboard_package_name(GENERATED_DIR)

            export_openapi_schema(
                output_path,
                package_name,
                format=export_format,
                app_dir=GENERATED_DIR,
                isolated=True,
            )

            with open(output_path, "r", encoding="utf-8") as f:
                content = f.read()

    except ModuleNotFoundError:

        raise HTTPException(
            status_code=404,
            detail="No compiled app found. Run /api/compile first."
        )

    except HTTPException:

        raise

    except Exception as e:

        if type(e).__name__ == "OpenAPIBuildBusy":

            raise HTTPException(status_code=503, detail=str(e), headers={"Retry-After": "5"})

        raise HTTPException(
            status_code=500,
            detail=f"OpenAPI export error: {str(e)}"
        )

    response = {
        "status": "success",
        "format": export_format,
        "path": _artifact_name(output_path, GENERATED_DIR),
    }

    if export_format == "json":
        response["schema"] = json.loads(content)
    else:
        response["content"] = content

    return response


def _require_conforming_sdk(findings):
    """Never hand out a client that disagrees with its contract: the same check `export-sdk` exits 1 on."""
    if findings:
        raise HTTPException(
            status_code=500,
            detail="The generated client does not match the exported OpenAPI schema: " + "; ".join(findings[:10]),
        )


@router.post("/export-sdk")
def export_sdk_endpoint(
    data: dict = None
):
    """Generate an SDK client from the exported OpenAPI schema and return
    its source inline, so the dashboard frontend can show/download it
    without shelling out to the `export-sdk` CLI command."""

    from backend.exporters.sdk_generator import (
        generate_python_sdk,
        generate_typescript_sdk,
    )
    from backend.exporters.sdk_conformance import check_sdk_conformance, check_sdk_package_conformance

    data = data or {}

    GENERATED_DIR = _generated_root(data.get("notebook"))

    language = data.get("language", "python")

    if language not in ("python", "python-async", "typescript"):

        raise HTTPException(
            status_code=400,
            detail="language must be 'python', 'python-async' or 'typescript'"
        )

    openapi_json_path = os.path.join(GENERATED_DIR, "openapi.json")
    openapi_yaml_path = os.path.join(GENERATED_DIR, "openapi.yaml")

    # Confirmed exploitable before this fix: this only ever checked for
    # "openapi.json", hardcoded, even though POST /api/export-openapi
    # (just above) can just as validly write "openapi.yaml" instead, via
    # {"format": "yaml"}. A caller who exported yaml and then called this
    # endpoint got a 404 saying "Run /api/export-openapi first" -- wrong,
    # they already had, in the only other format this same API offers --
    # instead of ever reaching _load_openapi_schema
    # (exporters/sdk_generator.py), whose ValueError message was written
    # specifically to explain this exact situation ("This looks like a
    # YAML export ... export-sdk only reads JSON schemas; re-export with
    # --format json first") but could only ever fire for the CLI's
    # `export-sdk --openapi <path>`, never for this endpoint, since this
    # 404 short-circuited before that check ever ran.
    #
    # Falls back to the yaml file specifically so that hint actually
    # reaches an API caller too -- generate_python_sdk/
    # generate_typescript_sdk below will still refuse to read it (SDK
    # generation needs the JSON schema), but now via the same clear,
    # actionable 400 the CLI already gets, not a misleading 404 that says
    # the opposite of what actually happened.
    if language == "typescript":
        output_path = os.path.join(GENERATED_DIR, "sdk", "typescript_client.ts")
    elif language == "python-async":
        output_path = os.path.join(GENERATED_DIR, "sdk", "python_async_client.py")
    else:
        output_path = os.path.join(GENERATED_DIR, "sdk", "python_client.py")

    # Held across the existence check, the read, and the generated SDK's
    # own write -- every other route that touches GENERATED_DIR's
    # compiled output already holds this (POST /api/export-openapi's own
    # write, POST /api/deploy's build, GET /api/download's zip, GET
    # /api/generated/{filename}'s read -- see COMPILE_LOCK in
    # backend/compiler.py), but this endpoint held it nowhere at all.
    # Without it, a concurrent POST /api/compile racing this on another
    # thread can run clear_stale_export_artifacts (backend/compiler.py)
    # mid-read -- it unlinks openapi.json/.yaml and rmtree's the sdk/
    # directory as part of every recompile -- so this could read a
    # half-deleted openapi export (a bare FileNotFoundError where the
    # existence check above just said the file was there) or write its
    # generated client into a sdk/ directory a concurrent recompile is
    # simultaneously removing out from under it.
    with COMPILE_LOCK:

        if os.path.isfile(openapi_json_path):
            openapi_path = openapi_json_path
        elif os.path.isfile(openapi_yaml_path):
            openapi_path = openapi_yaml_path
        else:

            raise HTTPException(
                status_code=404,
                detail="No exported OpenAPI schema found. Run /api/export-openapi first."
            )

        if data.get("package"):

            from backend.exporters.sdk_generator import generate_sdk_package

            package_dir = os.path.join(GENERATED_DIR, "sdk", f"{language}-package")

            try:
                # The installable Python package carries both clients (client.py and async_client.py).
                files = generate_sdk_package(
                    openapi_path, package_dir, language="python" if language == "python-async" else language,
                    package_name=data.get("package_name"),
                )
            except ValueError as e:
                raise HTTPException(status_code=400, detail=f"SDK generation error: {e}")
            _require_conforming_sdk(check_sdk_package_conformance(openapi_path, package_dir))

            return {
                "status": "success",
                "language": language,
                "path": _artifact_name(package_dir, GENERATED_DIR),
                "files": files,
            }

        try:

            if language == "typescript":
                generate_typescript_sdk(openapi_path, output_path)
            elif language == "python-async":
                from backend.exporters.async_python_sdk import generate_python_async_sdk

                generate_python_async_sdk(openapi_path, output_path)
            else:
                generate_python_sdk(openapi_path, output_path)

        except ValueError as e:

            # _load_openapi_schema (exporters/sdk_generator.py) raises this
            # specifically when openapi_path's content isn't valid JSON --
            # the schema itself is the problem (most commonly: a yaml-only
            # export, per the fallback above, or a JSON file corrupted/
            # truncated by a concurrent write), not this server, so this is a
            # 400 the caller can act on (re-run /api/export-openapi with
            # format=json), the same distinction ReservedFunctionNameError
            # and MALFORMED_NOTEBOOK_ERRORS already get elsewhere in this file
            # instead of a 500 that looks like a server-side bug.
            raise HTTPException(
                status_code=400,
                detail=f"SDK generation error: {str(e)}"
            )

        except Exception as e:

            raise HTTPException(
                status_code=500,
                detail=f"SDK generation error: {str(e)}"
            )

        _require_conforming_sdk(check_sdk_conformance(
            openapi_path, output_path, "typescript" if language == "typescript" else "python"))

        with open(output_path, "r", encoding="utf-8") as f:
            code = f.read()

    return {
        "status": "success",
        "language": language,
        "path": _artifact_name(output_path, GENERATED_DIR),
        "code": code,
    }


def _deploy_history_path() -> Path:
    """Path to the hidden JSON file recording this dashboard's own past
    POST /api/deploy invocations.

    Stored directly inside UPLOAD_DIR (a hidden ".deploy_history.json",
    the same hidden-sidecar-file convention _tags_sidecar_path and
    _description_sidecar_path already use for their own per-notebook
    metadata), not inside GENERATED_DIR: every successful POST
    /api/compile already clears GENERATED_DIR down to a fresh build via
    clear_stale_export_artifacts (backend/compiler.py), and DELETE
    /api/generated removes it entirely -- neither should also wipe out a
    dashboard's own deploy history, which is bookkeeping about *this
    dashboard's* past deploys, not part of any one compile's own output.
    Unlike the per-notebook tags/description sidecars, this one isn't
    keyed to any single notebook's filename: a dashboard's deploy history
    spans every notebook ever compiled and deployed through it, so it
    isn't moved/copied/removed by rename_notebook/copy_notebook/
    delete_notebook the way those are.
    """
    return Path(UPLOAD_DIR) / ".deploy_history.json"


def _deploy_history_or_http(include_archive=False, mark_archived=False):
    try:
        return _read_deploy_history(include_archive=include_archive, mark_archived=mark_archived)
    except DeployHistoryError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


class DeployHistoryError(RuntimeError):
    """The deploy history file exists but cannot be trusted; it is never treated as empty."""


_DEPLOY_HISTORY_LOCK = threading.RLock()
DEPLOY_HISTORY_VERSION = 2


def _deploy_history_archive_path() -> Path:
    """Append-only JSON-lines file holding rollback-relevant (digest-pinned) entries that aged out of the bounded
    history, so a rollback target is never lost to the 50-entry cap."""
    return Path(UPLOAD_DIR) / ".deploy_history_archive.jsonl"


def _rollback_relevant(entry) -> bool:
    return isinstance(entry, dict) and bool(entry.get("image_digest")) and "@sha256:" in str(entry.get("image_reference", ""))


def _read_deploy_history(include_archive: bool = False, mark_archived: bool = False) -> list:
    """This dashboard's past deploys, oldest first, or [] when nothing was ever deployed.

    A missing file is an empty history. A file that exists but is unreadable, not JSON, or not the expected shape
    raises DeployHistoryError (it is not silently treated as empty: that would let the next deploy overwrite a
    history that may still be recoverable). Files written before schema version 2 hold the same {"entries": [...]}
    and are read as is. With include_archive the rollback-relevant entries that aged out are included first."""
    history_path = _deploy_history_path()
    entries: list = []
    if history_path.is_file():
        try:
            with open(history_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as exc:
            raise DeployHistoryError(f"The deploy history {history_path.name} could not be read ({exc}); fix or move it aside.") from exc
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise DeployHistoryError(f"The deploy history {history_path.name} does not have the expected shape; fix or move it aside.")
    if include_archive:
        archived = _read_archive_entries(_deploy_history_archive_path())
        # One record per (digest, time, tag): an entry the archive holds twice (an interrupted write) is listed once, and one
        # still in the live file (archived just before a failed rewrite) is not repeated from the archive.
        live_keys = {_deploy_record_key(e) for e in entries if isinstance(e, dict)}
        unique = []
        for old in archived:
            key = _deploy_record_key(old)
            if not isinstance(old, dict) or key in live_keys:
                continue
            live_keys.add(key)
            unique.append({**old, "archived": True} if mark_archived else old)
        entries = unique + [{**e, "archived": False} if mark_archived and isinstance(e, dict) else e for e in entries]
    return entries


def _write_json_atomically(path: Path, payload) -> None:
    temp_path = path.parent / f".{path.name}.{uuid.uuid4().hex}.part"
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, path)
    finally:
        try:
            temp_path.unlink()
        except OSError:
            pass


def _deploy_record_key(entry) -> tuple:
    """The identity of one deployment record: what was deployed, when, under which tag. Two lines with the same key are
    the same record (a retried write), however many times they were appended."""
    if not isinstance(entry, dict):
        return (None, None, None)
    return (entry.get("image_digest"), entry.get("deployed_at"), entry.get("tag"))


def _read_archive_entries(archive: Path) -> list:
    """The archive's records, oldest first. A final line without its newline is a write in progress (or one a crash
    cut short) and is not a record yet; any other unreadable line is an error, never silently skipped."""
    if not archive.is_file():
        return []
    try:
        text = archive.read_text(encoding="utf-8")
    except OSError as exc:
        raise DeployHistoryError(f"The deploy history archive {archive.name} could not be read ({exc}).") from exc
    lines = text.split("\n")
    lines.pop()  # whatever follows the last newline: empty, or a partial line
    try:
        return [json.loads(line) for line in lines if line.strip()]
    except ValueError as exc:
        raise DeployHistoryError(f"The deploy history archive {archive.name} could not be read ({exc}).") from exc


def _rewrite_deploy_archive(archive: Path, entries: list) -> None:
    """Replace the archive with `entries` atomically, so a reader sees the old file or the new one, never a mix."""
    temp = archive.parent / f".{archive.name}.{uuid.uuid4().hex}.part"
    try:
        with open(temp, "w", encoding="utf-8") as f:
            f.write("".join(json.dumps(e) + "\n" for e in entries))
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, archive)
    finally:
        try:
            temp.unlink()
        except OSError:
            pass


def _archive_overflow(overflow: list) -> None:
    """Add the rollback-relevant `overflow` entries to the archive: only those it does not hold yet (so a retried or
    interrupted append never duplicates a record), then rotate so it keeps at most MAX_DEPLOY_ARCHIVE_ENTRIES (the newest)."""
    keep = [e for e in overflow if _rollback_relevant(e)]
    if not keep:
        return
    archive = _deploy_history_archive_path()
    existing = _read_archive_entries(archive)
    known = {_deploy_record_key(e) for e in existing}
    fresh = []
    for entry in keep:
        key = _deploy_record_key(entry)
        if key not in known:
            known.add(key)
            fresh.append(entry)
    if not fresh:
        return
    if len(existing) + len(fresh) > MAX_DEPLOY_ARCHIVE_ENTRIES:
        # Rotation: rewrite atomically with the newest records, so a reader sees the old file or the new one, never a mix.
        kept = (existing + fresh)[-MAX_DEPLOY_ARCHIVE_ENTRIES:]
        temp = archive.parent / f".{archive.name}.{uuid.uuid4().hex}.part"
        try:
            with open(temp, "w", encoding="utf-8") as f:
                f.write("".join(json.dumps(e) + "\n" for e in kept))
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, archive)
        finally:
            try:
                temp.unlink()
            except OSError:
                pass
        return
    payload = "".join(json.dumps(e) + "\n" for e in fresh).encode("utf-8")
    fd = os.open(archive, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, payload)  # one append: a concurrent reader sees whole lines or an unterminated tail it ignores
        os.fsync(fd)
    finally:
        os.close(fd)


def _append_deploy_history_entry(entry: dict) -> None:
    """Record `entry` as the most recent deploy, idempotently.

    The file keeps the MAX_DEPLOY_HISTORY_ENTRIES most recent entries; entries that age out but are rollback targets
    (a pushed, digest-pinned image) move to a bounded archive (MAX_DEPLOY_ARCHIVE_ENTRIES, newest kept) instead of being
    dropped. The order is: archive first (skipping records it already holds), then the atomic rewrite of the live file,
    so a crash between the two loses nothing and the retry duplicates nothing. Recording the same record twice is a
    no-op. The read-modify-write is serialised across threads and processes. A corrupt file raises DeployHistoryError
    and is left untouched."""
    with _DEPLOY_HISTORY_LOCK, _deploy_history_file_lock():
        entries = _read_deploy_history()
        if entry is not None and any(_deploy_record_key(e) == _deploy_record_key(entry) and e == entry for e in entries):
            return
        entries.append(entry)
        overflow, entries = entries[:-MAX_DEPLOY_HISTORY_ENTRIES], entries[-MAX_DEPLOY_HISTORY_ENTRIES:]
        _archive_overflow(overflow)
        _write_json_atomically(_deploy_history_path(), {"version": DEPLOY_HISTORY_VERSION, "entries": entries})


@contextlib.contextmanager
def _deploy_history_file_lock():
    """An exclusive advisory lock shared by every dashboard process using this upload directory."""
    try:
        import fcntl
    except ImportError:  # no fcntl on this platform: the in-process lock still serialises threads
        yield
        return
    with open(Path(UPLOAD_DIR) / ".deploy_history.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _compile_history_path() -> Path:
    """Path to the hidden JSON file recording this dashboard's own past
    POST /api/compile invocations.

    Stored directly inside UPLOAD_DIR, the identical hidden-sidecar-file
    convention _deploy_history_path already uses for this dashboard's
    deploy history -- for the same reason: every successful compile
    already clears GENERATED_DIR down to a fresh build via
    clear_stale_export_artifacts (backend/compiler.py), and DELETE
    /api/generated removes it entirely, neither of which should also
    wipe out a dashboard's own compile history. .compile_metadata.json
    (write_compile_metadata, backend/compiler.py) only ever tracks the
    single most recent compile's own source notebook -- there was
    previously nowhere a dashboard recorded that a compile had happened
    at all once superseded by the next one, the same gap
    _deploy_history_path's own docstring already named for deploys before
    GET /api/deploy/history closed it.
    """
    return Path(UPLOAD_DIR) / ".compile_history.json"


def _read_compile_history() -> list:
    """This dashboard's own past compiles, oldest first -- the same
    fixed-width list _append_compile_history_entry below maintains, or []
    if nothing has ever been compiled through this dashboard yet, or the
    history file is missing/unreadable/corrupt. Compile history is
    optional, best-effort bookkeeping, the identical reasoning
    _read_deploy_history already applies to deploy history -- a bad
    history file should never break POST /api/compile or GET
    /api/compile/history over it.
    """
    history_path = _compile_history_path()

    if not history_path.is_file():
        return []

    try:

        with open(history_path, "r", encoding="utf-8") as f:
            data = json.load(f)

    except (OSError, ValueError):
        return []

    entries = data.get("entries")

    if not isinstance(entries, list):
        return []

    return entries


def _append_compile_history_entry(entry: dict) -> None:
    """Record `entry` as this dashboard's most recent compile, keeping at
    most the MAX_COMPILE_HISTORY_ENTRIES most recent entries -- the same
    bounded-history, oldest-dropped-first policy _append_deploy_history_
    entry already applies to deploy history, just applied to compile
    history instead.

    Writes via the identical temp-file-then-os.replace atomic swap in
    UPLOAD_DIR _append_deploy_history_entry itself already uses, so a
    concurrent GET /api/compile/history never observes a
    partially-written history file.
    """
    entries = _read_compile_history()
    entries.append(entry)
    entries = entries[-MAX_COMPILE_HISTORY_ENTRIES:]

    upload_root = Path(UPLOAD_DIR).resolve()
    temp_path = upload_root / f".compile_history.{uuid.uuid4().hex}.part"

    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump({"entries": entries}, f)

    os.replace(temp_path, _compile_history_path())


def _docker_inspect(tag, template, cwd):
    """One field of `docker image inspect` for `tag`, or None when Docker cannot say (never fatal)."""
    try:
        result = _run_docker_command(["docker", "image", "inspect", "--format", template, tag], cwd)
    except HTTPException:
        return None
    out = getattr(result, "stdout", None)
    if getattr(result, "returncode", 1) != 0 or not isinstance(out, str):
        return None
    out = out.strip()
    return out or None


def _run_docker_command(args, cwd):
    """Run a `docker ...` subprocess for /api/deploy, translating the two
    ways it can fail to even complete into a clean HTTPException instead
    of an uncaught exception surfacing as FastAPI's generic 500.

    Before this, only the `docker build` call was wrapped at all, and only
    for FileNotFoundError -- `docker push` had no handling whatsoever (a
    missing Docker CLI between a successful build and the push step
    crashed the request), and neither call handled
    subprocess.TimeoutExpired, so a build or push that ran past
    DEPLOY_SUBPROCESS_TIMEOUT_SECONDS also crashed the request instead of
    returning an actionable error.
    """
    try:

        # run_subprocess kills the command's whole process group when the slot lease is lost (or on timeout), so
        # a cancelled build never keeps running while another request takes its capacity.
        return compile_cancellation.run_subprocess(
            args,
            cwd=str(cwd),
            timeout=DEPLOY_SUBPROCESS_TIMEOUT_SECONDS,
        )

    except FileNotFoundError:

        raise HTTPException(
            status_code=500,
            detail="Docker CLI not found on the server. Install Docker to use /api/deploy."
        )

    except subprocess.TimeoutExpired:

        raise HTTPException(
            status_code=504,
            detail=(
                f"`{' '.join(args)}` did not finish within "
                f"{DEPLOY_SUBPROCESS_TIMEOUT_SECONDS} seconds. Set "
                "NOTEBOOK_API_DEPLOY_TIMEOUT_SECONDS to allow more time."
            )
        )


def _run_deploy_smoke_test(tag, cwd):
    """Actually run the just-built `tag` image in a real, throwaway
    container and poll its own GET /health until it responds (or
    DEPLOY_SMOKE_TEST_TIMEOUT_SECONDS elapses), for POST /api/deploy's
    own optional "smoke_test" below -- catching a class of failure
    _run_compile_smoke_test's own docstring already says it can't:
    that one only ever imports the compiled app inside *this dashboard
    process's own* Python environment, never inside a fresh container
    built from the exact requirements.txt this compile pinned. A system
    library the base image is missing, a `pip install` that behaves
    differently inside the container's own environment, or a Dockerfile
    bug that only manifests once the image actually runs (a bad CMD, a
    port the app doesn't actually bind to) -- a successful `docker build`
    alone catches none of these; only actually running the image does.

    Returns {"passed": bool, "status_code": int | None, "detail": str |
    None} -- never raises. A failed smoke test does not mean the deploy
    itself failed: the image is still built (and, with "push": true,
    still pushed) exactly as it would be without this -- this is a
    diagnostic on top of an already-successful build, not a retroactive
    verdict on it, the identical "diagnostic, not gating" relationship
    _run_compile_smoke_test's own docstring already establishes between
    a failed smoke test and an already-successful compile.

    Binds the container's own port 8000 (the Dockerfile's own EXPOSE,
    and what its CMD binds to when $PORT isn't set -- neither `docker
    run` invocation below sets one) to an ephemeral host port
    ("-p 127.0.0.1::8000", an empty host port before the colon) rather
    than a fixed one, so two smoke tests -- or a smoke test racing an
    unrelated process already bound to a fixed port -- can never collide.
    "--rm" removes the container as soon as it stops, so a failed smoke
    test never leaves a stopped container behind to clean up by hand.
    """
    try:

        run_result = compile_cancellation.run_subprocess(
            smoke_test_run_command(tag),
            cwd=str(cwd),
            timeout=DEPLOY_SUBPROCESS_TIMEOUT_SECONDS,
        )

    except FileNotFoundError:

        return {
            "passed": False,
            "status_code": None,
            "detail": "Docker CLI not found on the server.",
        }

    except subprocess.TimeoutExpired:

        return {
            "passed": False,
            "status_code": None,
            "detail": (
                "`docker run` did not finish within "
                f"{DEPLOY_SUBPROCESS_TIMEOUT_SECONDS} seconds."
            ),
        }

    if run_result.returncode != 0:

        return {
            "passed": False,
            "status_code": None,
            "detail": f"Docker run failed: {run_result.stderr.strip()}",
        }

    container_id = run_result.stdout.strip()

    try:

        return _poll_deploy_smoke_test_container(container_id)

    finally:

        # Best-effort: "--rm" above already removes the container once it
        # stops on its own, but a still-running container (the common
        # case -- a healthy app just keeps serving until told to stop)
        # needs an explicit stop or it would otherwise keep running,
        # bound to its ephemeral port, forever.
        # Deliberately plain subprocess.run, not the cancellable one: this must still run when the operation was
        # cancelled (the container would otherwise outlive the request), and running it twice is harmless
        # (`docker rm -f` of a gone container just fails, which is ignored).
        try:
            subprocess.run(
                ["docker", "rm", "-f", container_id],
                capture_output=True,
                text=True,
                timeout=DEPLOY_SUBPROCESS_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass


def _poll_deploy_smoke_test_container(container_id):
    """The actual GET /health polling loop _run_deploy_smoke_test above
    delegates to, once its own container is already running -- split out
    so that function's own `finally: docker stop` always runs, whether
    this returns normally or raises.

    `docker port` (not a value already known ahead of time) is how the
    ephemeral host port _run_deploy_smoke_test's own "-p 127.0.0.1::8000"
    was actually assigned is discovered -- Docker doesn't report it back
    from `docker run` itself.
    """
    port_result = compile_cancellation.run_subprocess(
        ["docker", "port", container_id, "8000/tcp"],
        timeout=DEPLOY_SUBPROCESS_TIMEOUT_SECONDS,
    )

    if port_result.returncode != 0:

        return {
            "passed": False,
            "status_code": None,
            "detail": f"Could not determine the container's own port: {port_result.stderr.strip()}",
        }

    # "docker port" prints one "host:port" (or "host:port\n" for more
    # than one mapping, e.g. an IPv4 and an IPv6 listener) -- the first
    # line is always the one this container's own single "-p" mapping
    # above produced.
    host_port = port_result.stdout.strip().splitlines()[0]

    deadline = time.monotonic() + DEPLOY_SMOKE_TEST_TIMEOUT_SECONDS
    last_status_code = None
    last_error = None

    exited = None

    while time.monotonic() < deadline:

        # No --rm: a container that crashed at startup is still here, with its logs, so stop
        # waiting as soon as it has exited.
        compile_cancellation.check()
        state = compile_cancellation.run_subprocess(
            ["docker", "inspect", "--format", "{{.State.Running}} {{.State.ExitCode}}", container_id],
            timeout=DEPLOY_SUBPROCESS_TIMEOUT_SECONDS,
        )
        parts = state.stdout.split()
        if state.returncode == 0 and len(parts) == 2 and parts[0] == "false":
            exited = parts[1]
            break

        try:

            response = httpx.get(f"http://{host_port}/health", timeout=2)

        except httpx.HTTPError as e:

            last_error = str(e)

        else:

            last_status_code = response.status_code

            if response.status_code == 200:

                not_ready = smoke_test_readiness_failure(host_port, lambda url: httpx.get(url, timeout=5))
                if not_ready:
                    return {"passed": False, "status_code": 503, "detail": not_ready}

                return {
                    "passed": True,
                    "status_code": 200,
                    "detail": None,
                }

        time.sleep(_DEPLOY_SMOKE_TEST_POLL_INTERVAL_SECONDS)

    logs_result = compile_cancellation.run_subprocess(
        ["docker", "logs", container_id],
        timeout=DEPLOY_SUBPROCESS_TIMEOUT_SECONDS,
    )
    container_logs = (logs_result.stdout + logs_result.stderr).strip()

    if exited is not None:
        reason = f"The container exited with code {exited} before /health answered"
    elif last_status_code is not None:
        reason = f"GET /health last responded {last_status_code}"
    elif last_error is not None:
        reason = f"GET /health never responded: {last_error}"
    else:
        reason = "GET /health was never reached"

    return {
        "passed": False,
        "status_code": last_status_code,
        "detail": (
            (f"{reason}. " if exited is not None else f"{reason} within {DEPLOY_SMOKE_TEST_TIMEOUT_SECONDS}s. ")
            + f"Container logs:\n{container_logs}"
        ),
    }


@router.post("/deploy")
def deploy_generated_app(request: Request, data: dict = None):
    """Build (and optionally push) a Docker image; the outcome is recorded in the governance audit trail
    (once per Idempotency-Key and outcome, when that header is sent)."""
    return _audited("notebook.deploy", data, lambda: _deploy_under_cancellation(data), _idempotency_key(request), _request_actor(request))


def _deploy_under_cancellation(data):
    """_deploy_generated_app counted as running work of the request's slot lease, so losing the lease stops it."""
    with compile_cancellation.working():
        return _deploy_generated_app(data)


def _deploy_generated_app(data: dict = None):
    """Build (and optionally push) a Docker image from the compiled app.

    The CLI's `deploy` command already does this (compile + `docker
    build`, optionally `docker push` -- see the deploy --push feature),
    but the dashboard REST API had no equivalent: a user could compile a
    notebook through the dashboard but had to drop back to a CLI/shell on
    the server to actually build or push a deployable image.

    Operates on the fixed `generated` directory like /api/export-openapi,
    /api/export-sdk, and /api/download already do, rather than accepting
    a client-supplied directory or Dockerfile to build.

    Unlike the CLI's `deploy` command -- which always recompiles from the
    given notebook path as its own first step, so it can never build a
    stale image -- this endpoint deliberately builds whatever is already
    sitting in GENERATED_DIR from an earlier, separate /api/compile call.
    If the source notebook has since been edited (e.g. re-uploaded via
    /api/upload?overwrite=true) without a matching recompile, that gap
    previously went completely unchecked: this could silently build (and,
    with "push": true, publish) a Docker image reflecting outdated code,
    the exact staleness list_notebooks' notebook_changed_since_compile
    field already exists to warn about elsewhere -- just never enforced
    at the one place actually shipping that stale build somewhere. Pass
    "force": true to deploy the stale build anyway (e.g. deliberately
    re-deploying a known-good previous compile).

    Every successful deploy (a successful build, and -- with "push": true
    -- a successful push) is also appended to this dashboard's own
    persistent deploy history (see _append_deploy_history_entry above),
    readable back via GET /api/deploy/history. Before this, a POST
    /api/deploy's own result was only ever visible in that one request's
    response, gone the moment it scrolled off a terminal or wasn't
    otherwise recorded by the caller -- an operator asking "when was this
    last deployed, with what tag, was it actually pushed" had nothing on
    this dashboard itself to answer that; .compile_metadata.json only
    ever tracks the most recent *compile*, not any deploy.

    "dry_run" (optional, default false) still runs every check above --
    a compiled app actually exists (404 otherwise) and isn't stale
    against its source notebook unless "force": true (409 otherwise),
    both held under the identical COMPILE_LOCK a real deploy already
    holds for them -- without ever invoking `docker build`/`docker push`
    or appending a deploy history entry. Every other mutating endpoint in
    this file already has a "dry_run" of its own; this was the one
    remaining operation with real, potentially expensive side effects
    (an actual Docker build, and -- with "push": true -- a push to a
    registry) and no way to preview it at all. A CI pipeline gating "is
    this notebook deployable right now" -- Dockerfile present, not stale
    -- previously had to actually run the build (and eat its cost) just
    to find out, or reason about GET /api/notebooks' own
    "notebook_changed_since_compile" field by hand instead of asking this
    endpoint directly. "tag" and "pushed" report the exact same values a
    real deploy would have used/produced -- "pushed" reflecting whether a
    real run would have pushed (not that anything actually was), the same
    "the field always reports what a real run would produce, only
    "dry_run" itself signals nothing actually happened" convention every
    other "dry_run" response in this file already follows.

    "no_cache" (optional, default false) passes `docker build --no-cache`
    -- forcing a clean rebuild of every layer instead of reusing Docker's
    own cache, the same escape hatch an operator debugging a suspected
    stale cached layer (e.g. requirements.txt changed but a pinned
    version's wheel was silently re-published, or a floating base image
    tag moved without a local re-pull) would otherwise only have by
    dropping to a shell on the server and running `docker build
    --no-cache` directly in GENERATED_DIR, bypassing this dashboard's own
    deploy history/staleness-check machinery entirely.

    "smoke_test" (optional, default false) additionally runs the just-
    built image in a real, throwaway container (see
    _run_deploy_smoke_test) and polls its own GET /health until it
    responds, adding a "smoke_test": {"passed", "status_code", "detail"}
    field to the response -- catching a class of failure POST
    /api/compile's own identically-named "smoke_test" cannot: that one
    only ever imports the compiled app inside *this dashboard process's
    own* Python environment, never inside a fresh container built from
    the exact requirements.txt this compile pinned, so a missing system
    library, a container-only `pip install` failure, or a Dockerfile bug
    that only manifests once the image actually runs would all pass it
    cleanly. Purely diagnostic, like that one -- a failed smoke test
    never blocks (or undoes) an already-successful build, and still
    doesn't block "push": true from publishing it; the same "diagnostic,
    not gating" relationship POST /api/compile's own "smoke_test"
    already has with a successful compile. Skipped entirely under
    "dry_run": true, since there is no built image yet to run.

    On every successful build (dry_run excepted -- nothing was actually
    built to reference), GENERATED_DIR/kubernetes.yaml is also
    regenerated with this exact "tag" as its own "image:" reference,
    reported back as "kubernetes_manifest_image" -- see
    generate_kubernetes_manifest's "image" parameter for the drift this
    closes: without it, that file's "image:" stayed the hardcoded
    "{package_name}:latest" a real compile always bakes in, silently
    disagreeing with whatever this deploy actually just built the moment
    a custom "tag" was given.
    """

    GENERATED_DIR = _generated_root((data or {}).get("notebook"))

    generated_path = Path(GENERATED_DIR)

    data = data or {}

    dry_run = bool(data.get("dry_run", False))

    force = bool(data.get("force", False))

    tag = data.get("tag")

    # tag flows straight into a `docker build`/`docker push` subprocess
    # argument list below -- subprocess.run requires every element to be
    # str/bytes/PathLike, so a non-string "tag" (a number, a list, ...)
    # crashed with an unhandled TypeError from deep inside subprocess
    # internals before this check existed, instead of the same clean 400
    # a bad "force"/"push" already can't produce (bool() never raises).
    if tag is not None and not isinstance(tag, str):
        raise HTTPException(
            status_code=400,
            detail="tag must be a string"
        )

    tag = tag or (
        _per_notebook_image_tag(data["notebook"]) if data.get("notebook")
        else default_image_tag(generated_path.name)
    )
    push = bool(data.get("push", False))

    platform = data.get("platform")

    # Same reasoning as the "tag" check above: platform flows straight
    # into the `docker build` subprocess argument list below, so a
    # non-string value would otherwise crash with an unhandled TypeError
    # instead of a clean 400.
    if platform is not None and not isinstance(platform, str):
        raise HTTPException(
            status_code=400,
            detail="platform must be a string"
        )

    no_cache = bool(data.get("no_cache", False))
    smoke_test = bool(data.get("smoke_test", False))
    require_pinned = _boolean_option(data, "require_pinned")

    # `docker build`'s own default target platform is whatever the local
    # Docker daemon's host architecture is -- correct for a plain `docker
    # run` on that same machine, but not for the common case of building
    # on one architecture (e.g. Apple Silicon) for a deploy target that
    # runs another, which almost every cloud PaaS does (linux/amd64).
    # Without this, the dashboard's /api/deploy had no way to override it
    # at all, unlike the CLI's own `deploy --platform` (added alongside
    # this same feature).
    build_args = ["docker", "build", "-t", tag]
    if platform:
        build_args += ["--platform", platform]
    # Docker's own layer cache can silently reuse a stale `pip install
    # -r requirements.txt` layer even after requirements.txt changed --
    # a pinned version's wheel got re-published under the same tag, a
    # private index changed what it serves for an unpinned/loosely-pinned
    # spec, or the base image tag this Dockerfile references moved
    # without Docker ever re-pulling it locally. Before this, an operator
    # who suspected (or wanted to rule out) a stale cached layer had no
    # way to force a clean rebuild through this endpoint at all -- the
    # only escape hatch was dropping to a shell on the server and running
    # `docker build --no-cache` directly in GENERATED_DIR, bypassing this
    # dashboard's own deploy history/staleness-check machinery entirely.
    if no_cache:
        build_args.append("--no-cache")
    build_args.append(".")

    # Held from the staleness check through the build itself (see
    # COMPILE_LOCK in backend/compiler.py): `docker build`'s context is
    # every file `generated_path` contains at the moment it reads them,
    # so a concurrent POST /api/compile rewriting that same directory
    # mid-build could ship an image built from a torn mix of the old and
    # new compile. Released before `docker push`, which only pushes the
    # already-built local image by tag and no longer reads the
    # directory, so it doesn't need to block a compile that arrives
    # while the push itself is still in flight.
    with COMPILE_LOCK:

        if not (generated_path / "Dockerfile").is_file():

            raise HTTPException(
                status_code=404,
                detail="No compiled app found. Run /api/compile first."
            )

        if require_pinned:
            pins = _dependency_pin_summary(GENERATED_DIR)
            if pins["unpinned"]:
                raise HTTPException(
                    status_code=422,
                    detail=_unpinned_detail(pins).replace(" The compiled files were written.", " Nothing was built."),
                )

        if not force and _currently_compiled_notebook_is_stale(GENERATED_DIR):

            raise HTTPException(
                status_code=409,
                detail=(
                    "The currently-compiled app no longer matches its source "
                    "notebook's current content -- it was edited since the "
                    "last compile. Run /api/compile again first, or pass "
                    '"force": true to deploy the stale build anyway.'
                )
            )

        # Before anything is built or pushed: the image must install a complete hash lock, or the caller must have said
        # ("allow_unlocked": true) that a build that is not reproducible is acceptable. The outcome is recorded below.
        from backend.compiler import UnlockedDeploymentError, enforce_deploy_lock

        try:
            dependency_lock = enforce_deploy_lock(GENERATED_DIR, _boolean_option(data, "allow_unlocked") if "allow_unlocked" in data else None)
        except UnlockedDeploymentError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

        if dry_run:

            return {
                "status": "success",
                "dry_run": True,
                "tag": tag,
                "pushed": push,
                "dependency_lock": dependency_lock,
            }

        build_result = _run_docker_command(
            build_args, generated_path
        )

        if build_result.returncode != 0:

            raise HTTPException(
                status_code=500,
                detail=f"Docker build failed: {build_result.stderr}"
            )

        # GET /api/k8s-preview's own docstring already promises its
        # "kubernetes_manifest" can never drift from what an actual
        # compile writes to GENERATED_DIR/kubernetes.yaml -- but until
        # now that written copy's own "image:" was always the hardcoded
        # "{package_name}:latest" a real compile bakes in, never the tag
        # a deploy actually just built it under. A caller who deployed
        # under any other tag (a custom "tag" above, the overwhelmingly
        # common case for anything beyond a purely local test) got a
        # kubernetes.yaml sitting right there in GENERATED_DIR --
        # downloadable via GET /api/download, GET /api/generated/
        # kubernetes.yaml, or this same GET /api/k8s-preview -- that
        # `kubectl apply -f` would happily accept and then either pull an
        # unrelated ":latest" image nothing here just built, or fail
        # outright against a registry never pushed to. Regenerated here,
        # still under COMPILE_LOCK (the identical protection the build
        # itself already holds against a concurrent /api/compile
        # rewriting GENERATED_DIR mid-write), so the file this dashboard
        # actually serves back never disagrees with the image this exact
        # deploy just built -- independent of whether "push" below even
        # succeeds, since the local image itself already exists under
        # this tag regardless.
        from backend.compiler import read_notebook_env_vars, refresh_generated_files_sha256

        generate_kubernetes_manifest(
            str(generated_path / "kubernetes.yaml"),
            _dashboard_package_name(GENERATED_DIR),
            GENERATED_APP_ENV_VARS,
            image=tag,
            notebook_env_vars=read_notebook_env_vars(generated_path),
        )
        refresh_generated_files_sha256(str(generated_path))

        compiled_path, compiled_sha256, _, _ = _currently_compiled_notebook_metadata(GENERATED_DIR)

    # The content-addressed ID of what was just built: it, not the tag, says which image a deploy produced.
    image_id = _docker_inspect(tag, "{{.Id}}", generated_path)
    if image_id is not None and not image_id.startswith("sha256:"):
        image_id = None

    response = {
        "status": "success",
        "tag": tag,
        "pushed": False,
        "kubernetes_manifest_image": tag,
        "image_id": image_id,
        "image_digest": None,
        "dependency_lock": dependency_lock,
    }

    if smoke_test:
        response["smoke_test"] = _run_deploy_smoke_test(tag, generated_path)

    if push:

        push_result = _run_docker_command(
            ["docker", "push", tag], generated_path
        )

        if push_result.returncode != 0:

            raise HTTPException(
                status_code=500,
                detail=f"Docker push failed: {push_result.stderr}"
            )

        response["pushed"] = True
        # The registry's digest of the pushed image (`repo@sha256:...`): immutable, unlike the tag. The
        # manifest is regenerated to pin it, so `kubectl apply` runs exactly what this deploy pushed.
        pinned = _docker_inspect(tag, "{{index .RepoDigests 0}}", generated_path)
        if pinned and "@sha256:" in pinned:
            response["image_digest"] = pinned.split("@", 1)[1]
            response["kubernetes_manifest_image"] = pinned
            with COMPILE_LOCK:
                generate_kubernetes_manifest(
                    str(generated_path / "kubernetes.yaml"),
                    _dashboard_package_name(GENERATED_DIR),
                    GENERATED_APP_ENV_VARS,
                    image=pinned,
                    notebook_env_vars=read_notebook_env_vars(generated_path),
                )
                refresh_generated_files_sha256(str(generated_path))

    source_notebook_filename = None

    if compiled_path is not None:

        try:
            source_notebook_filename = str(
                compiled_path.relative_to(Path(UPLOAD_DIR).resolve())
            )
        except ValueError:
            source_notebook_filename = None

    try:
        _append_deploy_history_entry({
            "deployed_at": datetime.now(timezone.utc).isoformat(),
            "tag": tag,
            "platform": platform,
            "pushed": response["pushed"],
            "image_id": response["image_id"],
            "image_digest": response["image_digest"],
            "image_reference": response["kubernetes_manifest_image"],
            "source_notebook_filename": source_notebook_filename,
            "source_notebook_sha256": compiled_sha256,
            "dependency_lock": {k: dependency_lock[k] for k in ("status", "state", "allow_unlocked")},
        })
    except DeployHistoryError as exc:  # the image is already built and pushed: report that the record was not kept
        response["history_recorded"] = False
        response["history_error"] = str(exc)

    return response


_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


@router.get("/deploy/rollback/targets")
def rollback_targets_endpoint():
    """The clusters a rollback may be applied to: this server's allowlist (NOTEBOOK_API_K8S_ROLLBACK_TARGETS), as
    {"targets": [{"context", "namespace", "deployment"}], "policy_error"}. Names only; the dashboard offers them as
    choices, and POST /deploy/rollback still enforces the allowlist on every request."""
    try:
        allowed = _rollback_target_allowlist()
    except RollbackTargetPolicyError as exc:
        return {"targets": [], "policy_error": str(exc)}
    targets = [{"context": None if context == "-" else context, "namespace": namespace, "deployment": deployment}
               for context, namespace, deployment in sorted(allowed)]
    return {"targets": targets, "policy_error": None}


@router.post("/deploy/rollback")
def rollback_deployment(request: Request, data: dict = None):
    """Point kubernetes.yaml back at an image digest a previous push recorded (admin scope; the outcome is
    recorded in the governance audit trail). Body: {"image_digest": "sha256:...", "confirm": true}."""
    return _audited("notebook.deploy.rollback", data, lambda: _rollback_deployment(data), _idempotency_key(request), _request_actor(request))


_ROLLBACK_LOCK = threading.Lock()
ROLLBACK_LOCK_WAIT_SECONDS = 60.0


@contextlib.contextmanager
def _cluster_target_lock(cluster, wait_seconds=None):
    """An exclusive advisory lock on one (context, namespace, deployment), shared by every dashboard worker process using
    this upload directory, so two workers never roll the same workload back at once (each would read the other's
    half-applied image as "previous"). A wait past `wait_seconds` is a 409 with Retry-After; nothing was changed."""
    if not cluster:
        yield
        return
    try:
        import fcntl
    except ImportError:  # no fcntl: the in-process lock still serialises threads
        yield
        return
    key = hashlib.sha256("/".join(str(cluster.get(k) or "-") for k in ("context", "namespace", "deployment")).encode()).hexdigest()[:24]
    limit = ROLLBACK_LOCK_WAIT_SECONDS if wait_seconds is None else wait_seconds
    with open(Path(UPLOAD_DIR) / f".rollback-{key}.lock", "a+") as handle:
        deadline = time.monotonic() + limit
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise HTTPException(status_code=409, headers={"Retry-After": "30"},
                                        detail="Another rollback of this cluster workload is in progress; nothing was changed.") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _deploy_history_or_none():
    try:
        return _read_deploy_history()
    except DeployHistoryError:
        return None


_K8S_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
_K8S_CONTEXT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,127}$")
KUBECTL_TIMEOUT_SECONDS = int(os.getenv("NOTEBOOK_API_KUBECTL_TIMEOUT_SECONDS", "120"))


KUBECTL_ROLLOUT_GRACE_SECONDS = 15  # a rollout wait outlives kubectl's own --timeout by this, so kubectl reports its own timeout first


def _run_kubectl(args, cwd, timeout=None):
    """Run `kubectl ...` for a rollback, killed with its process group on timeout or when the lease is lost."""
    try:
        return compile_cancellation.run_subprocess(["kubectl", *args], cwd=str(cwd), timeout=timeout or KUBECTL_TIMEOUT_SECONDS)
    except FileNotFoundError:
        raise HTTPException(status_code=503, detail="kubectl was not found on the server, so the rollback cannot be applied to a cluster.") from None
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail=f"`kubectl {' '.join(args[:4])} ...` did not finish within {KUBECTL_TIMEOUT_SECONDS} seconds.") from None


def _cluster_target(cluster, package_name):
    """The validated {namespace, deployment, container, context, dry_run} of a rollback's optional "cluster" object."""
    if not isinstance(cluster, dict):
        raise HTTPException(status_code=422, detail='"cluster" must be an object such as {"namespace": "prod", "deployment": "app"}.')
    unknown = set(cluster) - {"namespace", "deployment", "container", "context", "dry_run"}
    if unknown:
        raise HTTPException(status_code=422, detail=f'Unknown "cluster" field(s): {", ".join(sorted(unknown))}.')
    from backend.generator.kubernetes_generator import _k8s_resource_name

    default_name = _k8s_resource_name(package_name)
    target = {
        "namespace": cluster.get("namespace"),
        "deployment": cluster.get("deployment") or default_name,
        "container": cluster.get("container") or cluster.get("deployment") or default_name,
        "context": cluster.get("context"),
        "dry_run": cluster.get("dry_run", False),
    }
    if not isinstance(target["namespace"], str) or not _K8S_NAME_RE.match(target["namespace"]):
        raise HTTPException(status_code=422, detail='"cluster.namespace" is required and must be a Kubernetes name (lowercase letters, digits and "-").')
    for field in ("deployment", "container"):
        if not isinstance(target[field], str) or not _K8S_NAME_RE.match(target[field]):
            raise HTTPException(status_code=422, detail=f'"cluster.{field}" must be a Kubernetes name (lowercase letters, digits and "-").')
    if target["context"] is not None and (not isinstance(target["context"], str) or not _K8S_CONTEXT_RE.match(target["context"])):
        raise HTTPException(status_code=422, detail='"cluster.context" is not a valid kubeconfig context name.')
    if not isinstance(target["dry_run"], bool):
        raise HTTPException(status_code=422, detail='"cluster.dry_run" must be true or false.')
    _require_allowed_rollback_target(target)
    return target


ROLLBACK_TARGETS_SETTING = "NOTEBOOK_API_K8S_ROLLBACK_TARGETS"


class RollbackTargetPolicyError(ValueError):
    """The rollback allowlist setting is malformed; cluster rollback then refuses everything."""


def _rollback_target_allowlist(environ=None) -> frozenset:
    """The (context, namespace, deployment) triples a cluster rollback may touch, from NOTEBOOK_API_K8S_ROLLBACK_TARGETS: a
    comma-separated list of `context/namespace/deployment`, where the context `-` means the server's current kubeconfig
    context (no --context is passed). Exact names only, no wildcards. Unset or empty: no target is allowed."""
    raw = ((os.environ if environ is None else environ).get(ROLLBACK_TARGETS_SETTING) or "").strip()
    allowed = set()
    for entry in (e.strip() for e in raw.split(",")):
        if not entry:
            continue
        head, _, deployment = entry.rpartition("/")
        context, _, namespace = head.rpartition("/")
        context_ok = context == "-" or bool(_K8S_CONTEXT_RE.match(context))
        if not (context_ok and _K8S_NAME_RE.match(namespace) and _K8S_NAME_RE.match(deployment)):
            raise RollbackTargetPolicyError(f"{ROLLBACK_TARGETS_SETTING} entry {entry!r} must look like context/namespace/deployment (context '-' for the current one)")
        allowed.add((context, namespace, deployment))
    return frozenset(allowed)


def _require_allowed_rollback_target(target, environ=None):
    """Authorise the complete (context, namespace, deployment) tuple against the server-side allowlist. Name patterns only
    make a request well-formed; this decides whether it is permitted, for a dry run exactly as for a real rollback."""
    try:
        allowed = _rollback_target_allowlist(environ)
    except RollbackTargetPolicyError as exc:
        raise HTTPException(status_code=403, detail=f"Cluster rollback is refused: {exc}. Fix the setting; nothing was changed.") from None
    if not allowed:
        raise HTTPException(
            status_code=403,
            detail=f"Cluster rollback is disabled: {ROLLBACK_TARGETS_SETTING} lists no targets. An admin key alone cannot choose a cluster.")
    if (target["context"] or "-", target["namespace"], target["deployment"]) not in allowed:
        raise HTTPException(
            status_code=403,
            detail="That context, namespace and deployment are not on this server's cluster rollback allowlist; nothing was changed.")


def _apply_rollback_to_cluster(target, reference, cwd):
    """Point the cluster's Deployment at the exact digest reference and wait for the rollout. Nothing is reported as
    applied unless kubectl says so; a failed apply raises (the caller then changes no local state)."""
    base = ["--context", target["context"]] if target["context"] else []
    base += ["--namespace", target["namespace"]]
    workload = f"deployment/{target['deployment']}"
    found = _run_kubectl([*base, "get", workload, "-o", "jsonpath={.spec.template.spec.containers[*].name}"], cwd)
    if found.returncode != 0:
        raise HTTPException(status_code=404, detail=f"{workload} was not found in namespace {target['namespace']}: {str(found.stderr or '').strip()}")
    if target["container"] not in str(found.stdout or "").split():
        raise HTTPException(status_code=404, detail=f"{workload} has no container named {target['container']} (it has: {str(found.stdout or '').strip()}).")
    assignment = f"{target['container']}={reference}"
    if target["dry_run"]:
        planned = _run_kubectl([*base, "set", "image", workload, assignment, "--dry-run=server", "-o", "name"], cwd)
        if planned.returncode != 0:
            raise HTTPException(status_code=502, detail=f"The cluster rejected the rollback in a dry run: {str(planned.stderr or '').strip()}")
        return {"applied": False, "dry_run": True, **{k: target[k] for k in ("namespace", "deployment", "container")}, "image": reference}
    # What the workload runs now, read before anything is changed: a rollout that then fails is put back to exactly this.
    current = _run_kubectl([*base, "get", workload, "-o", f"jsonpath={{.spec.template.spec.containers[?(@.name==\"{target['container']}\")].image}}"], cwd)
    previous = str(current.stdout or "").strip()
    if current.returncode != 0 or not previous:
        raise HTTPException(
            status_code=502,
            detail=f"The image {workload} runs now could not be read ({str(current.stderr or '').strip() or 'empty answer'}), so a failed rollout could not be undone; nothing was changed.")
    failure = None
    try:
        done = _run_kubectl([*base, "set", "image", workload, assignment], cwd)
        if done.returncode != 0:
            raise HTTPException(status_code=502, detail=f"kubectl could not update {workload}; nothing was rolled back: {str(done.stderr or '').strip()}")
        rollout = _run_rollout_status(base, workload, cwd)
        if rollout.returncode != 0:
            failure = str(rollout.stderr or rollout.stdout or "").strip() or f"kubectl exited with {rollout.returncode}"
    except HTTPException as exc:  # a timeout or a kubectl that could not start: the new image is still unverified
        if exc.status_code == 502 and "nothing was rolled back" in str(exc.detail):
            raise  # kubectl itself refused the change, so the cluster still runs the previous image
        failure = f"{exc.detail} (the apply step may or may not have taken effect)"
    except Exception as exc:  # noqa: BLE001 - any failure to verify must still lead to a restore
        failure = f"{type(exc).__name__}: {exc}"
    if failure is not None:
        restored, outcome = _restore_previous_image(base, workload, target["container"], previous, reference, cwd)
        raise HTTPException(
            status_code=502,
            detail=f"The image of {workload} was set to {reference} but the rollout did not complete: {failure}. {outcome}",
            headers={"X-Rollback-Restored": "true" if restored else "false"},
        )
    return {"applied": True, "dry_run": False, **{k: target[k] for k in ("namespace", "deployment", "container")}, "image": reference}


def _run_rollout_status(base, workload, cwd):
    return _run_kubectl([*base, "rollout", "status", workload, f"--timeout={KUBECTL_TIMEOUT_SECONDS}s"], cwd,
                        timeout=KUBECTL_TIMEOUT_SECONDS + KUBECTL_ROLLOUT_GRACE_SECONDS)


def _restore_previous_image(base, workload, container, previous, attempted, cwd):
    """Put `previous` back after a rollout to `attempted` failed. Returns (restored, a sentence saying exactly what the
    cluster runs now); a failure to restore never hides the original failure, which the caller reports first."""
    if previous == attempted:
        return True, f"The workload already ran {previous}, so there was nothing to restore."
    try:
        undo = _run_kubectl([*base, "set", "image", workload, f"{container}={previous}"], cwd)
        if undo.returncode == 0:
            settled = _run_rollout_status(base, workload, cwd)
            if settled.returncode == 0:
                return True, f"The previous image {previous} was restored and its rollout completed."
            return False, (f"Restoring the previous image {previous} was applied but its rollout did not complete "
                           f"({str(settled.stderr or settled.stdout or '').strip()}); the cluster needs attention.")
        reason = str(undo.stderr or "").strip()
    except HTTPException as exc:
        reason = str(exc.detail)
    except Exception as exc:  # noqa: BLE001 - the restore outcome is always reported, never raised
        reason = f"{type(exc).__name__}: {exc}"
    return False, (f"Restoring the previous image {previous} FAILED ({reason}); the cluster may still be running {attempted} "
                   "and needs manual attention.")


def _rollback_deployment(data):
    data = data or {}
    digest = data.get("image_digest")
    if not isinstance(digest, str) or not _DIGEST_RE.match(digest):
        raise HTTPException(status_code=422, detail='"image_digest" must be a recorded digest such as "sha256:" followed by 64 hex digits.')
    if data.get("confirm") is not True:
        raise HTTPException(status_code=400, detail='Rolling back replaces the image kubernetes.yaml deploys; pass "confirm": true to proceed.')

    generated_path = Path(GENERATED_DIR)
    cluster = _cluster_target(data["cluster"], _dashboard_package_name(GENERATED_DIR)) if data.get("cluster") is not None else None

    def resolve_target():
        try:
            history = _read_deploy_history(include_archive=True)
        except DeployHistoryError as exc:
            raise HTTPException(status_code=409, detail=f"{exc} Nothing was changed.") from exc
        recorded = next((e for e in reversed(history) if e.get("image_digest") == digest and "@sha256:" in str(e.get("image_reference", ""))), None)
        if recorded is None:
            raise HTTPException(status_code=404, detail="No recorded deploy pushed an image with that digest. Nothing was changed.")
        if not recorded["image_reference"].endswith("@" + digest):
            raise HTTPException(status_code=409, detail="The recorded image reference does not end in the requested digest; refusing to apply it.")
        if not (generated_path / "kubernetes.yaml").is_file():
            raise HTTPException(status_code=404, detail="No compiled app found. Run /api/compile first.")
        return history, recorded

    # Network operations (the registry check, kubectl) never run under COMPILE_LOCK: a slow registry would stall every
    # compile and deploy. The target is a digest-pinned reference, which cannot change underneath us; it is looked up
    # again under the lock before anything local is written.
    _, recorded = resolve_target()
    reference = recorded["image_reference"]
    check = _run_docker_command(["docker", "manifest", "inspect", reference], generated_path)
    if check.returncode != 0:
        raise HTTPException(
            status_code=409,
            detail=f"The image {reference} can no longer be found in its registry, so it cannot be rolled back to. "
                   f"Nothing was changed. {str(getattr(check, 'stderr', '') or '').strip()}".strip(),
        )
    with _ROLLBACK_LOCK, _cluster_target_lock(cluster):  # only rollbacks queue behind each other, in this process and across workers
        cluster_result = _apply_rollback_to_cluster(cluster, reference, generated_path) if cluster else None
        if cluster_result is not None and cluster_result["dry_run"]:
            return {"status": "dry_run", "image_digest": digest, "intended_image": reference,
                    "rolled_back_from": (_deploy_history_or_none() or [{}])[-1].get("image_reference"), "cluster": cluster_result}
        with COMPILE_LOCK:  # held only for the local files and the history, which are read and rewritten together
            history, again = resolve_target()
            if again.get("image_reference") != reference:
                raise HTTPException(status_code=409, detail="The deploy history changed while the rollback was prepared; nothing local was written.")
            previous = history[-1].get("image_reference") if history else None
            from backend.compiler import read_notebook_env_vars, refresh_generated_files_sha256

            manifest_path = generated_path / "kubernetes.yaml"
            manifest_before = manifest_path.read_bytes()
            try:
                generate_kubernetes_manifest(
                    str(manifest_path),
                    _dashboard_package_name(GENERATED_DIR),
                    GENERATED_APP_ENV_VARS,
                    image=reference,
                    notebook_env_vars=read_notebook_env_vars(generated_path),
                )
                refresh_generated_files_sha256(str(generated_path))
            except Exception as exc:
                # Never leave a half-written manifest that no longer matches the recorded hashes: restore the previous one.
                manifest_path.write_bytes(manifest_before)
                try:
                    refresh_generated_files_sha256(str(generated_path))
                except Exception:  # noqa: BLE001 - the restore itself is best effort; the original error is what matters
                    pass
                applied = " The cluster was already updated; re-run the rollback to record it." if cluster_result else ""
                raise HTTPException(status_code=500, detail=f"Rolling back could not write kubernetes.yaml ({type(exc).__name__}); "
                                    f"the previous manifest was restored.{applied}") from exc
            history_error = None
            try:
                _append_deploy_history_entry({
                "deployed_at": datetime.now(timezone.utc).isoformat(),
                "tag": recorded.get("tag"),
                "platform": recorded.get("platform"),
                "pushed": True,
                "image_id": recorded.get("image_id"),
                "image_digest": digest,
                "image_reference": reference,
                "rolled_back_from": previous,
                "applied_to_cluster": ({k: cluster_result[k] for k in ("namespace", "deployment", "container")} if cluster_result else None),
                "source_notebook_filename": recorded.get("source_notebook_filename"),
                "source_notebook_sha256": recorded.get("source_notebook_sha256"),
                })
            except DeployHistoryError as exc:  # the rollback itself is done; say that its record was not kept
                history_error = str(exc)
    result = {"status": "success", "image_digest": digest, "kubernetes_manifest_image": reference, "rolled_back_from": previous}
    if cluster_result is not None:
        result["cluster"] = cluster_result
    if history_error:
        result["history_recorded"] = False
        result["history_error"] = history_error
    return result


DEFAULT_DEPLOY_HISTORY_PAGE_SIZE = 50
MAX_DEPLOY_HISTORY_PAGE_SIZE = 200


def _deploy_history_cursor(entry) -> str:
    """An opaque cursor naming `entry`: its time and a digest of its record key."""
    key = hashlib.sha256(json.dumps(_deploy_record_key(entry)).encode()).hexdigest()[:16]
    raw = json.dumps({"t": entry.get("deployed_at"), "k": key}).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _deploy_history_cursor_position(entries, cursor) -> int:
    """The index in the newest-first `entries` just after the entry `cursor` names. If that entry is gone (cleared, or
    aged out of the history), the first entry not newer than its time, so a page never repeats an entry."""
    try:
        decoded = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        stamp, key = decoded["t"], decoded["k"]
        if not isinstance(stamp, str) or not isinstance(key, str):
            raise ValueError("cursor fields")
        moment = datetime.fromisoformat(stamp)
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=400, detail="cursor is not a cursor this server issued") from exc
    for index, entry in enumerate(entries):
        if _deploy_history_cursor(entry) == cursor:
            return index + 1
    for index, entry in enumerate(entries):
        try:
            if datetime.fromisoformat(entry["deployed_at"]) < moment:
                return index
        except (KeyError, TypeError, ValueError):
            continue
    return len(entries)


@router.get("/deploy/history")
def deploy_history_endpoint(
    source_notebook_filename: str = None,
    source_notebook_sha256: str = None,
    platform: str = None,
    tag: str = None,
    pushed: bool = None,
    deployed_after: str = None,
    deployed_before: str = None,
    limit: int = None,
    offset: int = 0,
    format: str = "json",
    include_archive: bool = False,
    rollback_targets: bool = False,
    cursor: str = None,
):
    """This dashboard's own past POST /api/deploy invocations, most
    recent first -- up to the last MAX_DEPLOY_HISTORY_ENTRIES.

    Every field mirrors exactly what the POST /api/deploy call that
    produced it either received or returned at the time: "tag" and
    "platform" are the request's own values (platform null when not
    given, the same way the request itself treats it), "pushed" is the
    response's own "pushed" flag, and "source_notebook_filename"/
    "source_notebook_sha256" identify which notebook (and which exact
    content of it) was actually compiled into the image that got built --
    the same "source_notebook_filename" GET /api/generated already
    resolves relative to UPLOAD_DIR, null if whatever was compiled came
    from outside UPLOAD_DIR entirely, or if nothing was compiled at all
    (confirmed unreachable in practice: POST /api/deploy itself already
    404s before ever reaching a build when no Dockerfile exists in
    GENERATED_DIR).

    "source_notebook_filename"/"platform"/"tag"/"pushed" filter the
    returned entries to ones with an exact match on that field before
    "offset"/"limit" are applied -- before this, a caller wanting only a
    specific notebook's own deploy history (e.g. to answer "when did we
    last deploy this one") had to fetch the entire log and filter it
    client-side, the same gap GET /api/notebooks' own "search"/"tag"
    query params already close for the notebook catalog.

    "tag" matches exactly against each entry's own "tag" -- the Docker
    image tag POST /api/deploy actually built (its own request "tag", or
    the "{generated_dir_name}:latest" default when omitted), not a
    notebook's category tag as GET /api/notebooks?tag= filters by. A
    caller who always deploys under one fixed image tag but rotates
    through several source notebooks now has an exact-match filter of
    its own, the same way "source_notebook_filename" already gives the
    inverse -- both compose with each other and every other filter
    below identically, since each only ever narrows by its own entry
    field.

    "source_notebook_sha256" matches exactly against each entry's own
    "source_notebook_sha256" -- the exact notebook *content* deployed,
    the same digest GET /api/notebooks/duplicates already groups uploads
    by and GET /api/compile/history's own "source_notebook_sha256" query
    param already filters compile history by -- rather than
    "source_notebook_filename"'s current name. A notebook can be renamed
    (PATCH /api/notebooks/{filename}) or overwritten (POST
    /api/upload?overwrite=true) between deploys, at which point
    "source_notebook_filename" alone can no longer answer "was *this
    exact content* ever actually deployed, and under what tag", since
    that content may now sit under a different filename, or several.
    Composes with every other filter here identically; an unknown or
    never-deployed hash simply yields no matching entries, not an error.

    "deployed_after"/"deployed_before" (each an optional ISO 8601
    datetime, see _parse_iso_datetime_query_param -- the same parsing
    GET /api/notebooks' own "modified_after"/"modified_before" already
    use) narrow to entries whose own "deployed_at" falls on or after/on
    or before that instant, inclusive on both ends -- composing with
    every filter above identically. Before this, answering "what got
    deployed last week" (an incident review, an audit) meant fetching
    the entire log and inspecting each entry's own "deployed_at" by
    hand, the identical gap GET /api/notebooks' own "modified_after"/
    "modified_before" just closed for the notebook catalog's own
    "modified_at". A naive value (no UTC offset) is assumed to already
    be UTC, matching how "deployed_at" itself is always rendered
    (datetime.now(timezone.utc).isoformat()). "deployed_after" later
    than "deployed_before" is rejected with 400, the same way it
    already is there.

    "offset" (default 0) is how many of the (already-filtered) entries,
    still most-recent-first, to skip before "limit" is applied -- the
    identical pagination GET /api/notebooks' own "offset" already
    provides over the notebook catalog, closing the same gap here: without
    it, a caller paging through a deploy history longer than one page had
    no way to ask for "the next N" short of re-fetching everything up to
    that point via a larger "limit" and discarding the entries it had
    already seen. "limit" caps how many of the (already-offset) entries
    are returned, same "most recent first" ordering, without needing
    MAX_DEPLOY_HISTORY_ENTRIES raised or lowered just to change how many a
    single call gets back. A non-positive "limit" -- zero included, not
    just negative -- is rejected with 400 "limit must be a positive
    integer", the identical "limit" validation GET /api/notebooks, GET
    /api/functions, and every other paginated listing endpoint in this
    file already apply; a negative "offset" is rejected with 400 too.

    Deliberately read-only: this dashboard's deploy history is a record
    of what already happened, not something a caller edits or replays
    through this endpoint -- an entry age out only once
    MAX_DEPLOY_HISTORY_ENTRIES more deploys have happened since, the same
    fixed-window retention _prune_notebook_versions already applies to a
    single notebook's own version snapshots.

    "format" (optional, default "json") returns "csv" instead -- the
    same "csv"/"json" choice this codebase's own governance audit log
    export already treats as a legitimate export format for a durable
    history log like this one, just previously never offered here. An
    operator wanting to open this dashboard's own deploy history in a
    spreadsheet for a manual audit, or feed it into an existing
    reporting pipeline built around CSV, previously had to write its own
    JSON-to-CSV conversion externally, the same round trip GET
    /api/notebooks/export's own docstring already describes closing for
    downloading several notebooks' raw content, just for this endpoint's
    own tabular history instead. Applies to the exact same
    already-filtered, already-paginated "entries" the "json" response
    would return -- every "source_notebook_filename"/"platform"/"tag"/
    "pushed"/"offset"/"limit" above composes with "format" identically,
    so a caller can page or narrow a CSV export exactly like a JSON one.
    Column order is "deployed_at,tag,platform,pushed,
    source_notebook_filename,source_notebook_sha256" -- every field the
    "json" response's own "entries" already carry per entry, none
    renamed or reordered. An unrecognized "format" is rejected with 400
    before this dashboard's own deploy history is even read.
    """

    if format not in ("json", "csv"):

        raise HTTPException(
            status_code=400,
            detail="format must be 'json' or 'csv'"
        )

    deployed_after_dt = _parse_iso_datetime_query_param(deployed_after, "deployed_after")
    deployed_before_dt = _parse_iso_datetime_query_param(deployed_before, "deployed_before")

    if (
        deployed_after_dt is not None and deployed_before_dt is not None
        and deployed_after_dt > deployed_before_dt
    ):
        raise HTTPException(
            status_code=400,
            detail="deployed_after must not be later than deployed_before"
        )

    # "include_archive" adds the digest-pinned entries that aged out of the bounded live history (each entry then carries
    # "archived": true/false), so an older rollback target can be found; "rollback_targets" keeps only the entries
    # POST /api/deploy/rollback can restore (a pushed image with a recorded digest) and implies the archive.
    include_archive = include_archive or rollback_targets
    entries = list(reversed(_deploy_history_or_http(include_archive=include_archive, mark_archived=include_archive)))
    if rollback_targets:
        entries = [entry for entry in entries if _rollback_relevant(entry)]

    if source_notebook_filename is not None:
        entries = [
            entry for entry in entries
            if entry.get("source_notebook_filename") == source_notebook_filename
        ]

    if source_notebook_sha256 is not None:
        entries = [
            entry for entry in entries
            if entry.get("source_notebook_sha256") == source_notebook_sha256
        ]

    if platform is not None:
        entries = [entry for entry in entries if entry.get("platform") == platform]

    if tag is not None:
        entries = [entry for entry in entries if entry.get("tag") == tag]

    if pushed is not None:
        entries = [entry for entry in entries if entry.get("pushed") == pushed]

    if deployed_after_dt is not None or deployed_before_dt is not None:

        filtered_entries = []

        for entry in entries:

            entry_deployed_at = datetime.fromisoformat(entry["deployed_at"])

            if deployed_after_dt is not None and entry_deployed_at < deployed_after_dt:
                continue

            if deployed_before_dt is not None and entry_deployed_at > deployed_before_dt:
                continue

            filtered_entries.append(entry)

        entries = filtered_entries

    if offset < 0:

        raise HTTPException(
            status_code=400,
            detail="offset must be a non-negative integer"
        )

    # "cursor" pages through the (filtered, newest-first) list stably: it names the last entry of the previous page, so
    # deploys recorded or aged out in between never repeat or skip an entry the way an offset does. A page is at most
    # MAX_DEPLOY_HISTORY_PAGE_SIZE entries (default DEFAULT_DEPLOY_HISTORY_PAGE_SIZE once a cursor is used), and the
    # response's "next_cursor" is null on the last page. The cursor is opaque; it cannot be combined with "offset".
    paged = cursor is not None or limit is not None
    if cursor is not None:
        if offset:
            raise HTTPException(status_code=400, detail="cursor and offset cannot be combined")
        entries = entries[_deploy_history_cursor_position(entries, cursor):]
        if limit is None:
            limit = DEFAULT_DEPLOY_HISTORY_PAGE_SIZE
    else:
        entries = entries[offset:]

    if limit is not None:

        if limit <= 0:

            raise HTTPException(
                status_code=400,
                detail="limit must be a positive integer"
            )

        if cursor is not None and limit > MAX_DEPLOY_HISTORY_PAGE_SIZE:
            raise HTTPException(status_code=400, detail=f"limit must not exceed {MAX_DEPLOY_HISTORY_PAGE_SIZE} when paging with a cursor")

        more = len(entries) > limit
        entries = entries[:limit]
        next_cursor = _deploy_history_cursor(entries[-1]) if more else None
    else:
        next_cursor = None

    if format == "csv":

        buffer = io.StringIO()
        writer = csv.writer(buffer)

        writer.writerow([
            "deployed_at", "tag", "platform", "pushed",
            "source_notebook_filename", "source_notebook_sha256",
        ])

        for entry in entries:

            writer.writerow([
                entry.get("deployed_at"),
                entry.get("tag"),
                entry.get("platform"),
                entry.get("pushed"),
                entry.get("source_notebook_filename"),
                entry.get("source_notebook_sha256"),
            ])

        return StreamingResponse(
            iter([buffer.getvalue()]),
            media_type="text/csv",
            headers={
                "Content-Disposition": 'attachment; filename="deploy_history.csv"',
            },
        )

    result = {
        "status": "success",
        "entries": entries,
        "entry_count": len(entries),
    }
    if paged:
        result["next_cursor"] = next_cursor
    if include_archive:
        result["include_archive"] = True
        result["archived_count"] = sum(1 for entry in entries if entry.get("archived"))
    return result


def _deploy_history_entry_is_older_than(entry, cutoff):
    """Whether `entry`'s own "deployed_at" is older than `cutoff` -- the
    same "saved_at" vs. cutoff age check prune_all_notebook_versions
    already applies per version file, just applied to a deploy history
    entry's own recorded timestamp instead of an on-disk mtime.

    An entry with a missing or unparseable "deployed_at" (never produced
    by _append_deploy_history_entry itself, but not worth crashing the
    whole clear over) is treated as not old enough to touch, the same
    "when in doubt, don't discard" bias DELETE /api/notebooks/versions'
    own age filter already has by only ever discarding what it can
    positively confirm is old enough.
    """
    deployed_at = entry.get("deployed_at")

    if not deployed_at:
        return False

    try:
        return datetime.fromisoformat(deployed_at) < cutoff
    except ValueError:
        return False


def _deploy_history_entry_is_within_date_range(entry, after_dt, before_dt):
    """Whether `entry`'s own "deployed_at" falls on or after `after_dt`
    and on or before `before_dt` (either bound optional) -- the DELETE
    /api/deploy/history-side counterpart of the identical inline
    "deployed_after"/"deployed_before" comparison GET /api/deploy/history
    already applies to each entry it returns, needed here as its own
    function since clear_deploy_history filters via a single
    _should_discard predicate per entry rather than a sequence of
    list-rebuilding passes.

    An entry with a missing or unparseable "deployed_at" is treated as
    not matching -- the same "when in doubt, don't discard" bias
    _deploy_history_entry_is_older_than above already applies for its own
    age-based filter.
    """
    deployed_at = entry.get("deployed_at")

    if not deployed_at:
        return False

    try:
        entry_deployed_at = datetime.fromisoformat(deployed_at)
    except ValueError:
        return False

    if after_dt is not None and entry_deployed_at < after_dt:
        return False

    if before_dt is not None and entry_deployed_at > before_dt:
        return False

    return True


@router.delete("/deploy/history")
@_lifecycle_audited("history.purge", resource="deploy_history", name=lambda k, r: k.get("source_notebook_filename"))
def clear_deploy_history(
    source_notebook_filename: str = None,
    source_notebook_sha256: str = None,
    platform: str = None,
    tag: str = None,
    pushed: bool = None,
    older_than_days: int = None,
    deployed_after: str = None,
    deployed_before: str = None,
    dry_run: bool = False,
    purge_archive: bool = False,
):
    """Permanently discard this dashboard's deploy history log.

    The read-modify-write runs under the same in-process and file locks as every append (a deploy that lands meanwhile is
    never lost), keeps the schema version, and replaces the file atomically. The archive of rollback targets that aged out
    of the bounded history is left alone by an ordinary clear; "purge_archive" (default false) discards the archived
    records matching the same filters too, so they stop being rollback targets ("archive_deleted_count" says how many;
    "archive_retained", present when archived records remain, says how many are still rollback targets).

    GET /api/deploy/history's own docstring already notes it's read-only
    -- no way to edit or replay an individual entry through it -- but that
    left no way to discard the log *as a whole* either, short of an
    entry aging out only once MAX_DEPLOY_HISTORY_ENTRIES more deploys
    happen. An operator wanting to reclaim it sooner (e.g. before handing
    a dashboard instance off to someone else, or after a tag/platform
    value in it turns out to have been sensitive) had no way to act on
    that at all -- this dashboard's deploy history, unlike a notebook's
    own version history (DELETE /api/notebooks/{filename}/versions), had
    no bulk-clear equivalent whatsoever.

    Never touches GENERATED_DIR, whatever it currently backs, or any
    uploaded notebook's own tags/description/version history -- this
    dashboard's deploy history is bookkeeping about past POST /api/deploy
    calls, entirely independent of all of those (see
    _deploy_history_path's own docstring for why it isn't even stored
    alongside either one). A no-op success (not a 404) when nothing has
    ever been deployed yet -- "nothing to clear" is a valid outcome of a
    bulk operation like this, not an error, the same reasoning DELETE
    /api/notebooks/{filename}/versions' own no-op-for-no-history case
    already follows.

    "source_notebook_filename", when given, discards only entries with an
    exact match on that field (the same field GET /api/deploy/history's
    own "source_notebook_filename" already filters by) and leaves every
    other notebook's own deploy history entries in place -- the same
    all-or-nothing gap DELETE /api/compile/history's own
    "notebook_filename" query param already closes for compile history,
    just applied to deploy history instead: an operator wanting to drop
    just one deleted/renamed notebook's now-stale deploy history
    previously had no choice but to wipe every other notebook's history
    along with it. Omitted, this clears the entire log exactly as before.

    "source_notebook_sha256", when given, discards only entries with an
    exact match on that field -- the same field GET /api/deploy/history's
    own "source_notebook_sha256" already filters by, matching the exact
    notebook *content* deployed rather than whichever filename it
    happened to be uploaded under at the time. "source_notebook_filename"
    above can't answer this: a notebook renamed or re-uploaded under a
    different filename since being deployed leaves its own deploy history
    entries permanently unreachable by filename, with no way to discard
    just those without wiping every other notebook's history too.
    Composes with "source_notebook_filename"/"older_than_days" as an AND
    -- given more than one, only entries matching all of them are
    discarded, the same narrowing every other multi-filter endpoint here
    already applies. Omitted, content plays no part in what's discarded,
    exactly as before this parameter existed.

    "platform", "tag", and "pushed" -- the three GET /api/deploy/history
    already filters *listing* by, but this endpoint never picked up for
    *discarding* -- close the identical all-or-nothing gap
    "source_notebook_filename"/"source_notebook_sha256" already close
    above, just for a deploy's own build metadata instead of which
    notebook produced it. "platform" and "tag" match exactly against
    each entry's own field of the same name (the Docker image tag a
    deploy actually built, e.g. "myapp:latest" -- not a notebook's own
    category tag); "pushed" (true/false) matches whether that deploy's
    own image was actually pushed to a registry. Before this, an
    operator wanting to discard just one bad --platform's worth of
    deploy history, or every never-pushed local-only test deploy, had to
    wipe the entire log (or every entry for one filename/content) to get
    there, even though GET /api/deploy/history could already show them
    exactly which entries those were. All three compose with every other
    filter here as an AND, identically.

    "older_than_days", when given, discards only entries whose own
    "deployed_at" is older than that many days ago -- the identical
    age-based gap DELETE /api/notebooks/versions' own "older_than_days"
    already closes for a notebook's version snapshots, just applied to
    this dashboard's deploy history log instead: before this, reclaiming
    space from old deploy history while keeping recent entries meant
    wiping the entire log (there was no way to keep only what's recent).
    Composes with "source_notebook_filename"/"source_notebook_sha256" --
    given more than one, only entries matching all of them are discarded,
    the same narrowing every other multi-filter endpoint here already
    applies. Must be a positive integer; omitted, age plays no part in
    what's discarded, exactly as before this parameter existed.

    "deployed_after"/"deployed_before" (each an optional ISO 8601
    datetime, see _parse_iso_datetime_query_param) discard only entries
    whose own "deployed_at" falls on or after/on or before that instant,
    inclusive on both ends -- the identical absolute-date-range filter
    GET /api/deploy/history's own "deployed_after"/"deployed_before"
    already provide for *listing* entries, just applied here to which
    ones get *discarded* instead. "older_than_days" alone can only ever
    express a relative, open-ended cutoff ("everything before N days
    ago") -- an operator wanting to purge a specific bounded window (e.g.
    "everything from Tuesday's two-hour bad rollout, and nothing before
    or after it") had no way to express that end bound at all: they'd
    either overshoot with --older-than-days (discarding good history
    along with the bad) or have no way to stop the purge at the window's
    own end. Composes with "source_notebook_filename"/
    "source_notebook_sha256"/"older_than_days" as an AND, the same
    narrowing every other multi-filter endpoint here already applies. A
    naive value (no UTC offset) is assumed to already be UTC, matching
    how "deployed_at" itself is always rendered. "deployed_after" later
    than "deployed_before" is rejected with 400, the same way it already
    is for GET /api/deploy/history's own identical pair.

    "dry_run" (optional, default false) reports the exact same
    "deleted_count" a real clear would, without discarding a single
    entry -- the identical preview DELETE /api/notebooks/versions' own
    "dry_run" already provides for that endpoint's own irreversible
    catalog-wide prune.
    """

    if older_than_days is not None and older_than_days <= 0:

        raise HTTPException(
            status_code=400,
            detail="older_than_days must be a positive integer"
        )

    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=older_than_days)
        if older_than_days is not None else None
    )

    deployed_after_dt = _parse_iso_datetime_query_param(deployed_after, "deployed_after")
    deployed_before_dt = _parse_iso_datetime_query_param(deployed_before, "deployed_before")

    if (
        deployed_after_dt is not None and deployed_before_dt is not None
        and deployed_after_dt > deployed_before_dt
    ):
        raise HTTPException(
            status_code=400,
            detail="deployed_after must not be later than deployed_before"
        )

    filtered = (
        source_notebook_filename is not None or source_notebook_sha256 is not None or platform is not None
        or tag is not None or pushed is not None or cutoff is not None
        or deployed_after_dt is not None or deployed_before_dt is not None
    )

    def _should_discard(entry):
        if not filtered:
            return True
        if not isinstance(entry, dict):
            return False
        if source_notebook_filename is not None and entry.get("source_notebook_filename") != source_notebook_filename:
            return False
        if source_notebook_sha256 is not None and entry.get("source_notebook_sha256") != source_notebook_sha256:
            return False
        if platform is not None and entry.get("platform") != platform:
            return False
        if tag is not None and entry.get("tag") != tag:
            return False
        if pushed is not None and entry.get("pushed") != pushed:
            return False
        if cutoff is not None and not _deploy_history_entry_is_older_than(entry, cutoff):
            return False
        if (deployed_after_dt is not None or deployed_before_dt is not None) and not _deploy_history_entry_is_within_date_range(
            entry, deployed_after_dt, deployed_before_dt
        ):
            return False
        return True

    with _DEPLOY_HISTORY_LOCK, _deploy_history_file_lock():
        entries = _deploy_history_or_http()
        remaining = [entry for entry in entries if not _should_discard(entry)]
        archive_path = _deploy_history_archive_path()
        try:
            archived = _read_archive_entries(archive_path)
        except DeployHistoryError as exc:
            if purge_archive:
                raise HTTPException(status_code=500, detail=str(exc)) from exc
            archived = []  # an ordinary clear never touches the archive, so an unreadable one does not block it
        archive_remaining = [entry for entry in archived if not _should_discard(entry)] if purge_archive else archived
        result = {
            "status": "success",
            "dry_run": dry_run,
            "deleted_count": len(entries) - len(remaining),
        }
        if purge_archive:
            result["archive_deleted_count"] = len(archived) - len(archive_remaining)
        if archive_remaining:
            result["archive_retained"] = len(archive_remaining)
        if dry_run:
            return result
        # The archive first: a failure after it leaves the live history whole, and the same request can simply be repeated.
        if purge_archive and len(archive_remaining) != len(archived):
            if archive_remaining:
                _rewrite_deploy_archive(archive_path, archive_remaining)
            else:
                archive_path.unlink(missing_ok=True)
        if len(remaining) != len(entries):
            if remaining:
                _write_json_atomically(_deploy_history_path(), {"version": DEPLOY_HISTORY_VERSION, "entries": remaining})
            else:
                _deploy_history_path().unlink(missing_ok=True)
        return result


@router.get("/compile/history")
def compile_history_endpoint(
    notebook_filename: str = None,
    source_notebook_sha256: str = None,
    compiled_after: str = None,
    compiled_before: str = None,
    tag: str = None,
    version_id: str = None,
    limit: int = None,
    offset: int = 0,
    format: str = "json",
):
    """This dashboard's own past POST /api/compile invocations, most
    recent first -- up to the last MAX_COMPILE_HISTORY_ENTRIES.

    .compile_metadata.json (write_compile_metadata, backend/compiler.py)
    only ever tracks the single most recent compile's own source
    notebook -- overwritten by the very next one, the same way
    GENERATED_DIR's own contents are. An operator asking "how many times
    has this notebook been recompiled", "when did we last compile with
    --exclude", or "did compiling this notebook actually change what it
    exposed" had nothing on the dashboard itself to answer that once a
    later compile had superseded the one they cared about -- the exact
    gap GET /api/deploy/history already closed for this dashboard's past
    deploys, just for compiles instead.

    Every field mirrors exactly what the POST /api/compile call that
    produced it either received or computed at the time:
    "notebook_filename" is the request's own "notebook_path",
    "source_notebook_sha256" is that notebook's exact content at compile
    time (see hash_notebook_file, backend/compiler.py -- the same digest
    GET /api/notebooks/duplicates and GET /api/notebooks' own
    "notebook_changed_since_compile" already use), "only"/"exclude" are
    the request's own values (null when neither was given), and
    "endpoint_count"/"dependency_count"/"skipped_function_count" are
    computed from that compile's own response.

    "notebook_filename"/"offset"/"limit" filter and page the returned
    entries the identical way GET /api/deploy/history's own
    "source_notebook_filename"/"offset"/"limit" query params already do
    for deploy history -- an operator wanting only one specific notebook's
    own compile history (e.g. "how many times has this one actually been
    recompiled") had to fetch the entire log and filter it client-side
    otherwise. "notebook_filename" matches exactly against each entry's
    own "notebook_filename" (a 404-free filter -- an unknown or
    never-compiled filename just yields no matching entries, not an
    error); "offset" (default 0) skips this many of the matching entries,
    still most-recent-first, before "limit" is applied, the same
    "next page" gap GET /api/deploy/history's own "offset" already closes;
    "limit" applies after that, on the same most-recent-first ordering. A
    non-positive "limit" -- zero included, not just negative -- is
    rejected with 400 "limit must be a positive integer", the identical
    "limit" validation GET /api/deploy/history's own "limit" already
    applies; a negative "offset" is rejected with 400 too.

    "source_notebook_sha256" matches exactly against each entry's own
    "source_notebook_sha256" -- the exact notebook *content* compiled,
    the same digest GET /api/notebooks/duplicates already groups uploads
    by -- rather than "notebook_filename"'s current name. A notebook can
    be renamed (PATCH /api/notebooks/{filename}) or overwritten
    (POST /api/upload?overwrite=true) between compiles, at which point
    "notebook_filename" alone can no longer answer "was *this exact
    content* -- the bytes I'm holding right now, or that GET
    /api/notebooks/duplicates just grouped under this hash -- ever
    actually compiled, and with what result", since that content may now
    sit under a different filename, or several. Composes with
    "notebook_filename"/"offset"/"limit" identically to every other
    filter here; an unknown or never-compiled hash simply yields no
    matching entries, not an error, the same as "notebook_filename".

    "compiled_after"/"compiled_before" (each an optional ISO 8601
    datetime, see _parse_iso_datetime_query_param) narrow to entries
    whose own "compiled_at" falls on or after/on or before that instant,
    inclusive on both ends -- the identical filter GET /api/deploy/
    history's own "deployed_after"/"deployed_before" already provide for
    "deployed_at", just applied here to this endpoint's own "compiled_at"
    instead. A naive value (no UTC offset) is assumed to already be UTC,
    matching how "compiled_at" itself is always rendered.
    "compiled_after" later than "compiled_before" is rejected with 400,
    the same way it already is there.

    "tag" matches entries whose own "tags" (the OpenAPI tags the POST
    /api/compile request scoped itself to) include that exact tag; entries
    recorded before "tags" existed, or compiled without any, never match.

    "version_id" matches exactly against each entry's own "version_id" --
    the snapshotted notebook version POST /api/compile was asked to
    compile (null for a compile of the notebook's current content) -- so
    "was this exact old version ever compiled" no longer needs the whole
    log filtered client-side. Composes with every other filter as an AND.

    Deliberately read-only, the same reasoning GET /api/deploy/history's
    own docstring already gives: this dashboard's compile history is a
    record of what already happened, not something a caller edits or
    replays through this endpoint. Only recorded for POST /api/compile
    (a dashboard-tracked compile) -- the CLI's own local `compile` never
    touches a dashboard's UPLOAD_DIR at all, so it has nothing to record
    this history into.

    "format" (optional, default "json") returns "csv" instead, the
    identical "csv"/"json" choice GET /api/deploy/history's own "format"
    already offers for its own history log -- an operator wanting to
    open this dashboard's own compile history in a spreadsheet, or feed
    it into the same CSV-based reporting pipeline a "format": "csv"
    deploy-history export already would, had this endpoint's own history
    left out entirely, even though both are the identical "durable
    history log" shape. Applies to the exact same already-filtered,
    already-paginated "entries" the "json" response would return, every
    filter/"offset"/"limit" above composing with "format" identically.
    Column order is "compiled_at,notebook_filename,
    source_notebook_sha256,only,exclude,endpoint_count,
    dependency_count,skipped_function_count" -- every field the "json"
    response's own "entries" already carry per entry, none renamed or
    reordered; "only"/"exclude" (each a list, or null when neither was
    given) are written as a single semicolon-joined cell (empty when
    null) rather than one CSV column per function name, since the
    number of named functions varies entry to entry and CSV rows must
    share one fixed column count. An unrecognized "format" is rejected
    with 400 before this dashboard's own compile history is even read.
    """

    if format not in ("json", "csv"):

        raise HTTPException(
            status_code=400,
            detail="format must be 'json' or 'csv'"
        )

    compiled_after_dt = _parse_iso_datetime_query_param(compiled_after, "compiled_after")
    compiled_before_dt = _parse_iso_datetime_query_param(compiled_before, "compiled_before")

    if (
        compiled_after_dt is not None and compiled_before_dt is not None
        and compiled_after_dt > compiled_before_dt
    ):
        raise HTTPException(
            status_code=400,
            detail="compiled_after must not be later than compiled_before"
        )

    entries = list(reversed(_read_compile_history()))

    if notebook_filename is not None:
        entries = [
            entry for entry in entries
            if entry.get("notebook_filename") == notebook_filename
        ]

    if source_notebook_sha256 is not None:
        entries = [
            entry for entry in entries
            if entry.get("source_notebook_sha256") == source_notebook_sha256
        ]

    if version_id is not None:
        entries = [
            entry for entry in entries
            if entry.get("version_id") == version_id
        ]

    if tag is not None:
        entries = [
            entry for entry in entries
            if tag in (entry.get("tags") or [])
        ]

    if compiled_after_dt is not None or compiled_before_dt is not None:

        filtered_entries = []

        for entry in entries:

            entry_compiled_at = datetime.fromisoformat(entry["compiled_at"])

            if compiled_after_dt is not None and entry_compiled_at < compiled_after_dt:
                continue

            if compiled_before_dt is not None and entry_compiled_at > compiled_before_dt:
                continue

            filtered_entries.append(entry)

        entries = filtered_entries

    if offset < 0:

        raise HTTPException(
            status_code=400,
            detail="offset must be a non-negative integer"
        )

    entries = entries[offset:]

    if limit is not None:

        if limit <= 0:

            raise HTTPException(
                status_code=400,
                detail="limit must be a positive integer"
            )

        entries = entries[:limit]

    if format == "csv":

        buffer = io.StringIO()
        writer = csv.writer(buffer)

        writer.writerow([
            "compiled_at", "notebook_filename", "source_notebook_sha256",
            "only", "exclude", "endpoint_count", "dependency_count",
            "skipped_function_count", "dropped_past_sunset", "tags",
        ])

        for entry in entries:

            writer.writerow([
                entry.get("compiled_at"),
                entry.get("notebook_filename"),
                entry.get("source_notebook_sha256"),
                ";".join(entry.get("only") or []),
                ";".join(entry.get("exclude") or []),
                entry.get("endpoint_count"),
                entry.get("dependency_count"),
                entry.get("skipped_function_count"),
                # .get(): entries recorded before this field existed.
                ";".join(entry.get("dropped_past_sunset") or []),
                ";".join(entry.get("tags") or []),
            ])

        return StreamingResponse(
            iter([buffer.getvalue()]),
            media_type="text/csv",
            headers={
                "Content-Disposition": 'attachment; filename="compile_history.csv"',
            },
        )

    return {
        "status": "success",
        "entries": entries,
        "entry_count": len(entries),
    }


def _compile_history_entry_is_older_than(entry, cutoff):
    """Whether `entry`'s own "compiled_at" is older than `cutoff` -- the
    exact counterpart _deploy_history_entry_is_older_than already
    provides for a deploy history entry's own "deployed_at", just applied
    to a compile history entry's own recorded timestamp instead.
    """
    compiled_at = entry.get("compiled_at")

    if not compiled_at:
        return False

    try:
        return datetime.fromisoformat(compiled_at) < cutoff
    except ValueError:
        return False


def _compile_history_entry_is_within_date_range(entry, after_dt, before_dt):
    """Whether `entry`'s own "compiled_at" falls on or after `after_dt`
    and on or before `before_dt` (either bound optional) -- the exact
    counterpart _deploy_history_entry_is_within_date_range already
    provides for a deploy history entry's own "deployed_at", just applied
    to a compile history entry's own recorded timestamp instead.
    """
    compiled_at = entry.get("compiled_at")

    if not compiled_at:
        return False

    try:
        entry_compiled_at = datetime.fromisoformat(compiled_at)
    except ValueError:
        return False

    if after_dt is not None and entry_compiled_at < after_dt:
        return False

    if before_dt is not None and entry_compiled_at > before_dt:
        return False

    return True


@router.delete("/compile/history")
@_lifecycle_audited("history.purge", resource="compile_history", name=lambda k, r: k.get("notebook_filename"))
def clear_compile_history(
    notebook_filename: str = None,
    source_notebook_sha256: str = None,
    older_than_days: int = None,
    compiled_after: str = None,
    compiled_before: str = None,
    tag: str = None,
    version_id: str = None,
    dry_run: bool = False,
):
    """Permanently discard this dashboard's compile history log, the exact
    counterpart DELETE /api/deploy/history already provides for this
    dashboard's deploy history.

    An operator wanting to reclaim it sooner than
    MAX_COMPILE_HISTORY_ENTRIES more compiles would age it out on its own
    (e.g. before handing a dashboard instance off to someone else) had no
    way to act on that at all. Never touches GENERATED_DIR, whatever it
    currently backs, .compile_metadata.json, or any uploaded notebook's
    own tags/description/version history -- compile history is
    bookkeeping about past POST /api/compile calls, entirely independent
    of all of those. A no-op success (not a 404) when nothing has ever
    been compiled through this dashboard yet, the same "nothing to clear
    is still a valid outcome" reasoning DELETE /api/deploy/history's own
    no-op-for-no-history case already follows.

    "notebook_filename", when given, discards only entries with an exact
    match on that field (the same field GET /api/compile/history's own
    "notebook_filename" already filters by) and leaves every other
    notebook's own compile history entries in place -- before this, an
    operator wanting to drop just one notebook's stale history (e.g.
    after it was deleted or renamed) had no choice but to wipe the whole
    log, discarding every other notebook's history along with it, the
    same all-or-nothing gap DELETE /api/notebooks/{filename}/versions
    already solves for a single notebook's own version snapshots (as
    opposed to DELETE /api/notebooks/versions' own catalog-wide prune).
    Omitted, this clears the entire log exactly as before.

    "source_notebook_sha256", when given, discards only entries with an
    exact match on that field -- the same field GET /api/compile/history's
    own "source_notebook_sha256" already filters by, matching the exact
    notebook *content* compiled rather than whichever filename it
    happened to be uploaded under at the time. "notebook_filename" above
    can't answer this: a notebook renamed or re-uploaded under a
    different filename since being compiled leaves its own compile
    history entries permanently unreachable by filename, with no way to
    discard just those without wiping every other notebook's history
    too -- the identical gap DELETE /api/deploy/history's own
    "source_notebook_sha256" just closed for deploy history. Composes
    with "notebook_filename"/"older_than_days" as an AND, the same
    narrowing every other multi-filter endpoint here already applies.
    Omitted, content plays no part in what's discarded, exactly as
    before this parameter existed.

    "older_than_days" and "dry_run" mirror the identical two fields
    DELETE /api/deploy/history just gained -- discarding only entries
    whose own "compiled_at" is older than that many days ago (composing
    with "notebook_filename"/"source_notebook_sha256" the same "only
    entries matching all of them" way that endpoint's own filters already
    compose), and previewing "deleted_count" without discarding anything,
    respectively. Before this, reclaiming space from old compile history
    while keeping recent entries meant wiping the entire log, the
    identical gap that endpoint docstring already describes for deploy
    history.

    "compiled_after"/"compiled_before" mirror the identical pair DELETE
    /api/deploy/history's own "deployed_after"/"deployed_before" just
    gained -- discarding only entries whose own "compiled_at" falls on or
    after/on or before that instant (inclusive, composing with every
    other filter above as an AND), the same bounded-window purge that
    endpoint's own docstring already motivates ("everything from a
    specific bad window, and nothing before or after it"), just applied
    to this dashboard's compile history instead. A naive value is assumed
    UTC; "compiled_after" later than "compiled_before" is rejected with
    400, identically.

    "tag" mirrors GET /api/compile/history's own "tag": discard only
    entries whose recorded "tags" include that exact tag (an AND with every
    other filter); entries without "tags" are never matched.

    "version_id" mirrors GET /api/compile/history's own "version_id": discard
    only entries recorded for that exact snapshotted notebook version.
    """

    if older_than_days is not None and older_than_days <= 0:

        raise HTTPException(
            status_code=400,
            detail="older_than_days must be a positive integer"
        )

    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=older_than_days)
        if older_than_days is not None else None
    )

    compiled_after_dt = _parse_iso_datetime_query_param(compiled_after, "compiled_after")
    compiled_before_dt = _parse_iso_datetime_query_param(compiled_before, "compiled_before")

    if (
        compiled_after_dt is not None and compiled_before_dt is not None
        and compiled_after_dt > compiled_before_dt
    ):
        raise HTTPException(
            status_code=400,
            detail="compiled_after must not be later than compiled_before"
        )

    entries = _read_compile_history()

    if (
        notebook_filename is not None
        or source_notebook_sha256 is not None
        or cutoff is not None
        or compiled_after_dt is not None
        or compiled_before_dt is not None
        or tag is not None
        or version_id is not None
    ):

        def _should_discard(entry):

            if (
                notebook_filename is not None
                and entry.get("notebook_filename") != notebook_filename
            ):
                return False

            if (
                source_notebook_sha256 is not None
                and entry.get("source_notebook_sha256") != source_notebook_sha256
            ):
                return False

            if version_id is not None and entry.get("version_id") != version_id:
                return False
            if tag is not None and tag not in (entry.get("tags") or []):
                return False
            if cutoff is not None and not _compile_history_entry_is_older_than(entry, cutoff):
                return False

            if (
                (compiled_after_dt is not None or compiled_before_dt is not None)
                and not _compile_history_entry_is_within_date_range(
                    entry, compiled_after_dt, compiled_before_dt
                )
            ):
                return False

            return True

        remaining = [entry for entry in entries if not _should_discard(entry)]
        deleted_count = len(entries) - len(remaining)

        if not dry_run:

            if remaining:

                upload_root = Path(UPLOAD_DIR).resolve()
                temp_path = upload_root / f".compile_history.{uuid.uuid4().hex}.part"

                with open(temp_path, "w", encoding="utf-8") as f:
                    json.dump({"entries": remaining}, f)

                os.replace(temp_path, _compile_history_path())

            else:
                _compile_history_path().unlink(missing_ok=True)

        return {
            "status": "success",
            "dry_run": dry_run,
            "deleted_count": deleted_count,
        }

    if not dry_run:
        _compile_history_path().unlink(missing_ok=True)

    return {
        "status": "success",
        "dry_run": dry_run,
        "deleted_count": len(entries),
    }


@router.get("/download")
def download_generated_app(request: Request, notebook: str = None):
    """Download the compiled app as a zip archive.

    /api/compile only ever returned metadata (the function list and
    endpoint names) -- it never gave the dashboard frontend any way to
    retrieve the actual compiled artifacts (app.py, requirements.txt,
    Dockerfile, .dockerignore, the runtime module) short of CLI or
    filesystem access to the server. This packages the whole `generated`
    output directory as a single zip so the frontend can offer a direct
    download after compiling.

    Excludes EXCLUDED_GENERATED_DIR_NAMES subtrees (currently just
    __pycache__) the same way inspect_notebook_data's "generated_files"
    field does -- __pycache__ is created by Python itself the first time
    the compiled app or its runtime module gets imported (e.g. by a prior
    /api/export-openapi call, which does exactly that), not by the
    compiler, and its .pyc filenames are tied to whichever Python version
    happened to import it. Left unfiltered, a downloaded "compiled app"
    bundle could ship a stale, non-portable bytecode cache alongside the
    actual deliverable (app.py, requirements.txt, Dockerfile, ...).

    Also excludes EXCLUDED_GENERATED_FILE_NAMES (currently just
    .compile_metadata.json) for the same reason: it's dashboard-internal
    bookkeeping, not a compiled deliverable, and its "source_notebook"
    field is the source notebook's absolute filesystem path on the
    compiling server -- not something a "download the compiled app" caller
    has any business receiving.

    Unlike POST /api/deploy, this never refuses a stale build outright
    (there's no "force" escape hatch to speak of, and a zip download --
    unlike a Docker build -- doesn't ship the stale build anywhere on its
    own): a caller downloading the zip to poke around locally,
    intentionally re-fetching a known-good previous compile, or simply
    not caring yet has no reason to be blocked. The
    "X-Notebook-Changed-Since-Compile" response header instead reports
    the identical _currently_compiled_notebook_is_stale() check
    POST /api/deploy already makes before building, as "true"/"false", so
    a caller who *does* care (like this CLI's own `remote-build`, which
    warns on it) can act on it without a separate, redundant GET
    /api/notebooks call just to read back the currently-compiled entry's
    own "notebook_changed_since_compile" field.

    The "X-Bundle-SHA256" response header is the same _bundle_sha256
    (below) already summarizes GET /api/generated's own "checksums"
    listing with, computed here over this exact zip's own file set --
    so a caller who downloaded this zip (via `remote-build`, or a script
    driving this endpoint directly) can confirm it byte-for-byte matches
    what this dashboard currently has compiled in one comparison, the
    same way GET /api/generated?checksums=true's own "bundle_sha256"
    already lets a caller verify a bundle assembled from individual GET
    /api/generated/{filename} calls without re-fetching everything.
    Unlike that query param, computed unconditionally here rather than
    behind an opt-in flag: this endpoint already reads every one of
    these files' full bytes to compress them into the zip, so hashing
    them too is a comparatively small addition, not the "real work this
    endpoint's existing listing never needed" GET /api/generated's own
    checksums=false default exists to avoid.

    Also honors "If-None-Match" against "X-Bundle-SHA256", sent back as a
    real "ETag" header -- the identical conditional-GET support GET
    /api/notebooks/{filename} now has (see _if_none_match_satisfied's own
    docstring). "bundle_sha256" is resolved *before* this zip is actually
    built (every file's own bytes are still read exactly once either
    way, just for hashing before compressing instead of during it) so a
    caller re-`remote-build`-ing an unchanged compile gets a bodyless 304
    without this endpoint ever spending the (potentially real, for a
    large compiled app) work of compressing a zip nobody was going to
    read.
    """

    GENERATED_DIR = _generated_root(notebook)

    generated_path = Path(GENERATED_DIR)

    # Held while reading generated_path (see COMPILE_LOCK in
    # backend/compiler.py) so a concurrent POST /api/compile can't
    # rewrite it mid-walk, which could zip up a torn mix of files from
    # the old and new compile instead of one consistent output. Also
    # covers the staleness check just below, for the same reason: without
    # it, a concurrent recompile could race between the zip being built
    # and the staleness check running, reporting a header that no longer
    # matches the bytes just zipped.
    with COMPILE_LOCK:

        if not (generated_path / "app.py").is_file():

            raise HTTPException(
                status_code=404,
                detail="No compiled app found. Run /api/compile first."
            )

        is_stale = _currently_compiled_notebook_is_stale()

        bundle_file_paths = []
        bundled_file_details = []

        for file_path in sorted(generated_path.rglob("*")):

            if (
                file_path.is_file()
                and file_path.name not in EXCLUDED_GENERATED_FILE_NAMES
                and not is_secret_bearing_file(file_path.name)
                and not (
                    EXCLUDED_GENERATED_DIR_NAMES & set(file_path.relative_to(generated_path).parts)
                )
            ):

                relative_name = file_path.relative_to(generated_path)

                bundle_file_paths.append((file_path, relative_name))

                bundled_file_details.append({
                    "filename": str(relative_name),
                    "sha256": hash_notebook_file(str(file_path)),
                })

        bundle_sha256 = _bundle_sha256(bundled_file_details)

        if _if_none_match_satisfied(request, bundle_sha256):

            return Response(
                status_code=304,
                headers={
                    "ETag": f'"{bundle_sha256}"',
                    "X-Notebook-Changed-Since-Compile": "true" if is_stale else "false",
                    "X-Bundle-SHA256": bundle_sha256,
                    "Cache-Control": "no-cache",
                },
            )

        buffer = io.BytesIO()

        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:

            for file_path, relative_name in bundle_file_paths:
                archive.write(file_path, relative_name)

    buffer.seek(0)

    return StreamingResponse(
        buffer,
        media_type="application/zip",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{generated_path.name}.zip"'
            ),
            "X-Notebook-Changed-Since-Compile": "true" if is_stale else "false",
            "X-Bundle-SHA256": bundle_sha256,
            "ETag": f'"{bundle_sha256}"',
            "Cache-Control": "no-cache",
        }
    )


def _bundle_sha256(file_details_with_sha256):
    """A single SHA-256 summarizing an entire compiled bundle -- one hash
    over every file's own "filename"/"sha256" pair, sorted by filename
    (already true of `generated_files`/`file_details`'s own order, but
    re-sorted here defensively so this can never silently depend on
    caller order) so it's the same value regardless of os.walk's own
    incidental directory-traversal order.

    Lets a caller compare "is the bundle I fetched via GET /api/download
    (or built from GET /api/generated/{filename} calls) byte-for-byte the
    one this dashboard currently has compiled" with one short string,
    instead of comparing every file's own sha256 one at a time -- the
    same "one summary value instead of N per-item ones" GET
    /api/notebooks/storage's own running totals already provide over its
    own per-notebook entries, just applied to file content hashes instead
    of byte counts.
    """
    hasher = hashlib.sha256()

    for entry in sorted(file_details_with_sha256, key=lambda e: e["filename"]):
        hasher.update(f"{entry['filename']}:{entry['sha256']}\n".encode("utf-8"))

    return hasher.hexdigest()


@router.get("/apps")
def list_generated_apps():
    """List every per-notebook compiled app (see POST /api/compile with
    "per_notebook"): its notebook, status, compile time, and whether that
    notebook is still uploaded. Legacy shared-directory output is not listed."""
    apps = _list_per_notebook_apps()
    return {"status": "success", "apps": apps, "total_count": len(apps)}


@router.get("/generated")
def list_generated_files_endpoint(checksums: bool = False, format: str = "json", notebook: str = None):
    """List the files currently sitting in GENERATED_DIR, without requiring
    a notebook_path -- unlike POST /api/inspect, which can also list this
    same generated_files set, but only alongside a full inspection of a
    notebook that must still exist in UPLOAD_DIR.

    GET /api/notebooks already reports "currently_compiled" and
    "compiled_at" for whichever *uploaded* notebook produced GENERATED_DIR's
    current contents -- but DELETE /api/notebooks/{filename} (its own
    "was_currently_compiled" flag documents this) doesn't touch
    GENERATED_DIR at all when that notebook is removed: the compiled app
    keeps running exactly as before, just with no uploaded notebook left to
    ask /api/inspect about. Previously, that left no way to even list
    what's still in GENERATED_DIR short of GET /api/download's zip (opaque
    bytes, not a listing) or already knowing an exact filename to pass GET
    /api/generated/{filename}. A dashboard frontend showing "here's what's
    currently deployed" after a page refresh -- with the notebook that
    produced it possibly long since deleted -- had no endpoint to ask for
    that.

    "source_notebook_filename" is the currently-compiled notebook's name
    relative to UPLOAD_DIR, for a direct GET /api/notebooks/{filename}
    follow-up -- or null if nothing has been compiled yet, or if whatever
    was compiled came from outside UPLOAD_DIR entirely (e.g. compiled by
    the CLI directly against an arbitrary path, not through /api/upload).
    "source_notebook_exists" says whether that notebook still exists on
    disk right now -- distinct from and independent of
    "source_notebook_filename", since a notebook can be deleted (this goes
    false) without GENERATED_DIR's own contents changing at all.

    "compiled_version_id" (added alongside this same docstring's original
    feature, not a separate change) is the same field GET /api/notebooks'
    own currently-compiled entry now reports -- null for an ordinary
    compile of "source_notebook_filename"'s own current content, or the
    version_id of one of that notebook's own previously snapshotted
    versions POST /api/compile was pinned to instead (see POST
    /api/compile's own "version_id" and write_compile_metadata's own
    docstring, backend/compiler.py). Before this, an operator asking
    "what is actually running right now" from this endpoint alone -- with
    no separate compile-history lookup -- had no way to tell a
    version-pinned compile apart from an ordinary one.

    "file_details" carries the same filenames as "generated_files" (kept
    for backward compatibility -- and because inspect_notebook_data's own
    "generated_files" field, shared by POST /api/inspect and POST
    /api/compile, is a plain list of names too, and this stays consistent
    with it), each paired with its "size_bytes" and "modified_at" --
    exactly the level of detail GET /api/notebooks already reports per
    uploaded notebook (see list_notebooks above), which this endpoint's
    own "generated_files" never had. Before this, a dashboard frontend
    wanting to show "here's what's compiled" as a real file browser (file
    sizes, most-recently-touched-first, ...) had to issue a separate GET
    /api/generated/{filename} call per file just to learn how big each one
    is -- N+1 requests for what "list what's in GENERATED_DIR" should
    answer in one.

    "checksums" (optional, default false) additionally pairs each
    "file_details" entry with its own "sha256" -- the same
    hash_notebook_file (backend/compiler.py) already computes for an
    uploaded notebook's own content, just applied to a compiled output
    file instead -- and adds a top-level "bundle_sha256" summarizing the
    whole bundle in one hash (see _bundle_sha256 above). Before this,
    verifying that a compiled bundle fetched earlier (via GET
    /api/download, or a series of GET /api/generated/{filename} calls)
    still byte-for-byte matches what this dashboard currently has
    compiled meant re-downloading and re-diffing it, the exact
    "answer a yes/no integrity question without fetching everything
    again" gap GET /api/notebooks?sha256= already closes for an uploaded
    notebook's own content. Off by default -- hashing every generated
    file is real work this endpoint's existing size/mtime listing never
    needed, most callers of the plain listing don't need either.

    "generated_files_modified_since_compile" (unconditional, unlike
    "checksums"' own opt-in fields above -- see
    _generated_files_modified_since_compile's own docstring for why this
    one is cheap enough to always compute: a fixed handful of known
    files, not every file "checksums" would hash) is the output-side
    mirror of "notebook_changed_since_compile" GET /api/notebooks already
    reports for the currently-compiled entry: that one catches the
    *source notebook* having changed since the last compile, this one
    catches the compiled *output itself* -- app.py, requirements.txt,
    Dockerfile, .dockerignore, docker-compose.yml, kubernetes.yaml,
    .env.example, README.md, the runtime module -- having been hand-edited on the server since then,
    which nothing before this could detect at all. True/False once a
    compile with this field has actually happened; null if nothing has
    been compiled yet, or if GENERATED_DIR was produced by a compile that
    predates this field entirely.

    "format" (optional, default "json") returns "csv" instead -- the same
    "csv"/"json" choice GET /api/notebooks, GET /api/functions, GET
    /api/notebooks/search-content, GET /api/notebooks/storage, GET
    /api/deploy/history, and GET /api/compile/history's own "format"
    already offer for their own listings, just applied here to this
    endpoint's own "file_details" -- the one file listing in this project
    that never got a CSV export at all. Column order is "filename,
    size_bytes,modified_at", with a trailing "sha256" column only when
    "checksums" is also given -- the same "checksums"-gated column every
    other CSV export with a "checksums" opt-in already adds. The
    singleton, bundle-level fields the "json" response also carries
    ("compiled_at", "source_notebook_filename",
    "generated_files_modified_since_compile", "bundle_sha256", ...) have
    no per-row home in a CSV shaped around "file_details" and are left
    out, the same way "status"/"total_count" are already left out of
    every other endpoint's own CSV export here. An unrecognized "format"
    is rejected with 400 before GENERATED_DIR is even read, the same
    validation every other "format"-accepting endpoint here already
    applies.
    """

    GENERATED_DIR = _generated_root(notebook)

    if format not in ("json", "csv"):

        raise HTTPException(
            status_code=400,
            detail="format must be 'json' or 'csv'"
        )

    with COMPILE_LOCK:

        generated_files = list_generated_files(GENERATED_DIR)

        # Stat'd (and, with "checksums", hashed) under the same
        # COMPILE_LOCK hold as the listing above -- not a separate, later
        # acquisition -- so a concurrent POST /api/compile racing in on
        # another thread can't remove or replace one of these files (see
        # clear_stale_export_artifacts, backend/compiler.py) in the gap
        # between listing it and stat'ing/hashing it, which would
        # otherwise raise an avoidable FileNotFoundError for what's
        # supposed to be this endpoint's own safe, read-only listing
        # step.
        generated_file_details = []

        for relative_name in generated_files:

            file_path = Path(GENERATED_DIR) / relative_name
            file_stat = file_path.stat()

            file_entry = {
                "filename": relative_name,
                "size_bytes": file_stat.st_size,
                "modified_at": datetime.fromtimestamp(
                    file_stat.st_mtime, tz=timezone.utc
                ).isoformat(),
            }

            if checksums:
                file_entry["sha256"] = hash_notebook_file(str(file_path))

            generated_file_details.append(file_entry)

        bundle_sha256 = (
            _bundle_sha256(generated_file_details) if checksums else None
        )

        compiled_path, _, compiled_at, compiled_version_id = (
            _currently_compiled_notebook_metadata()
        )

        generated_files_modified_since_compile = (
            _generated_files_modified_since_compile()
        )

    source_notebook_filename = None
    source_notebook_exists = False

    if compiled_path is not None:

        source_notebook_exists = compiled_path.is_file()

        try:
            source_notebook_filename = str(
                compiled_path.relative_to(Path(UPLOAD_DIR).resolve())
            )
        except ValueError:
            source_notebook_filename = None

    if format == "csv":

        buffer = io.StringIO()
        writer = csv.writer(buffer)

        header = ["filename", "size_bytes", "modified_at"]
        if checksums:
            header.append("sha256")
        writer.writerow(header)

        for file_entry in generated_file_details:

            row = [
                file_entry["filename"],
                file_entry["size_bytes"],
                file_entry["modified_at"],
            ]
            if checksums:
                row.append(file_entry["sha256"])

            writer.writerow(row)

        return StreamingResponse(
            iter([buffer.getvalue()]),
            media_type="text/csv",
            headers={
                "Content-Disposition": 'attachment; filename="generated.csv"',
            },
        )

    response = {
        "status": "success",
        "generated_files": generated_files,
        "file_details": generated_file_details,
        "compiled_at": compiled_at,
        "compiled_version_id": compiled_version_id,
        "source_notebook_filename": source_notebook_filename,
        "source_notebook_exists": source_notebook_exists,
        "generated_files_modified_since_compile": generated_files_modified_since_compile,
    }

    if checksums:
        response["bundle_sha256"] = bundle_sha256

    return response


@router.delete("/generated")
@_lifecycle_audited("generated.delete", name=lambda k, r: k.get("notebook"), extra=lambda k, r: {"all_apps": bool(k.get("all_apps"))})
def delete_generated_app(dry_run: bool = False, notebook: str = None, all_apps: bool = False):
    """Remove GENERATED_DIR and everything compiled into it, resetting the
    dashboard's compiled-app state back to "nothing compiled yet".

    Every write path in this codebase already handles a *stale* compiled
    output (clear_stale_export_artifacts in backend/compiler.py replaces
    the previous notebook's app.py/exports on every recompile), but there
    was previously no way to remove one outright: the only ways to make
    GENERATED_DIR empty again were to delete it by hand on the server's
    filesystem, or to recompile some other notebook over it, which still
    leaves *a* compiled app sitting there -- just a different one. An
    operator who has deleted the notebook that produced the current
    compile (DELETE /api/notebooks/{filename}'s "was_currently_compiled"
    flag, or GET /api/generated's "source_notebook_exists": false, already
    surface this orphaned state) and wants to actually reclaim the disk
    space or reset the dashboard to a clean slate had no endpoint to call
    for it.

    Mirrors GET /api/download's own "is there anything to act on"
    check (app.py must exist) rather than a bare directory existence
    check, and the same 404 message /api/deploy and /api/download already
    use for "nothing compiled yet" -- so a caller can't tell this apart
    from those by response shape alone.

    Also evicts the compiled app from sys.modules the same way POST
    /api/export-openapi already does before every import of it (see
    _evict_compiled_app_from_module_cache above): once GENERATED_DIR is
    gone, a cached import of it in a long-running dashboard process no
    longer corresponds to anything on disk at all, not just a stale
    version of it.

    "dry_run" (optional, default false) reports "file_count",
    "total_size_bytes", and the same "source_notebook_filename" GET
    /api/generated already reports, without actually removing
    GENERATED_DIR or evicting anything from sys.modules -- the identical
    preview DELETE /api/notebooks/{filename}, DELETE
    /api/notebooks/{filename}/versions, and every other destructive
    delete/prune endpoint in this file already offers before a caller
    commits to the real thing, extended here to the one endpoint in that
    set that had no way to see what "everything compiled into it" (whole
    files, real disk space) actually amounted to before wiping it
    irreversibly.
    """

    if all_apps:
        # Clears every per-notebook app (never the shared GENERATED_DIR).
        apps = _list_per_notebook_apps()
        if not dry_run:
            with COMPILE_LOCK:
                # Only the app directories themselves, never the root wholesale:
                # whatever else sits under GENERATED_APPS_DIR is not ours to delete.
                for app_info in apps:
                    app_dir = Path(GENERATED_APPS_DIR) / app_info["app_id"]
                    if app_dir.is_dir() and not app_dir.is_symlink():
                        shutil.rmtree(app_dir, ignore_errors=True)
                try:
                    Path(GENERATED_APPS_DIR).rmdir()  # only succeeds when empty
                except OSError:
                    pass
        return {"status": "success", "dry_run": dry_run, "removed_apps": [a["app_id"] for a in apps]}


    GENERATED_DIR = _generated_root(notebook)

    generated_path = Path(GENERATED_DIR)

    # Held for the same reason every other route that touches
    # GENERATED_DIR's compiled output already does (see COMPILE_LOCK in
    # backend/compiler.py): without it, a concurrent POST /api/compile
    # racing this on another thread could be left writing into a
    # directory this request is simultaneously deleting out from under
    # it, or this could delete a directory a concurrent compile just
    # finished writing to. Held for "dry_run" too, so its own preview
    # numbers can't be invalidated by a compile racing in between the
    # read and the response.
    with COMPILE_LOCK:

        if not (generated_path / "app.py").is_file():

            raise HTTPException(
                status_code=404,
                detail="No compiled app found. Run /api/compile first."
            )

        generated_files = list_generated_files(GENERATED_DIR)

        file_count = len(generated_files)
        total_size_bytes = sum(
            (generated_path / relative_name).stat().st_size
            for relative_name in generated_files
        )

        compiled_path, _, _, _ = _currently_compiled_notebook_metadata()

        source_notebook_filename = None

        if compiled_path is not None:

            try:
                source_notebook_filename = str(
                    compiled_path.relative_to(Path(UPLOAD_DIR).resolve())
                )
            except ValueError:
                source_notebook_filename = None

        if dry_run:

            return {
                "status": "success",
                "dry_run": True,
                "generated_dir": str(generated_path),
                "file_count": file_count,
                "total_size_bytes": total_size_bytes,
                "source_notebook_filename": source_notebook_filename,
            }

        try:
            package_name = _dashboard_package_name(GENERATED_DIR)
        except ValueError:
            # GENERATED_DIR's basename isn't a valid Python package name
            # (e.g. NOTEBOOK_API_GENERATED_DIR was reconfigured to
            # something unusual after the compile that produced this
            # directory) -- nothing could have been imported under an
            # invalid name in the first place, so there's nothing to
            # evict from sys.modules.
            pass
        else:
            _evict_compiled_app_from_module_cache(package_name)

        shutil.rmtree(generated_path)

    return {
        "status": "success",
        "dry_run": False,
        "generated_dir": str(generated_path),
        "file_count": file_count,
        "total_size_bytes": total_size_bytes,
        "source_notebook_filename": source_notebook_filename,
    }


@router.get("/generated/{filename:path}")
def get_generated_file(filename: str, request: Request, notebook: str = None):
    """Preview a single compiled output file's raw text content by name
    (e.g. "app.py", "requirements.txt", "Dockerfile", or
    "runtime/notebook_module.py").

    GET /api/download already lets a caller retrieve the whole compiled
    output as a zip, and inspect_notebook_data's "generated_files" field
    already lists what's in it by name -- but there was previously no way
    to actually read any *one* of those files' content through the API: a
    dashboard frontend wanting to show "here's the app.py you're about to
    deploy" (or requirements.txt, or the Dockerfile) had no choice but to
    download and unzip the entire bundle client-side just to display a
    single file, or shell out to the server's filesystem directly.

    Reuses resolve_generated_path for the same traversal protection
    resolve_upload_path already applies to UPLOAD_DIR -- `filename` here
    comes straight from the URL path, exactly as much client input as an
    uploaded file's own name. `{filename:path}` (not the plain
    `{filename}` GET /api/notebooks/{filename} uses) so a nested path like
    "runtime/notebook_module.py" is accepted as a single path parameter
    instead of only ever matching a single path segment.

    The "sha256" response field is the same hash_notebook_file
    (backend/compiler.py) already computes for an uploaded notebook's own
    content (GET /api/notebooks/{filename}'s "X-Content-SHA256" header,
    GET /api/generated's own per-entry "checksums") -- applied here to
    this one compiled file's content. Before this, verifying a single
    file previewed through this endpoint meant a separate GET
    /api/generated?checksums=true call just to look up its entry, even
    though this endpoint already reads the exact same bytes to answer the
    request in the first place.

    Also now sent as a real "ETag" header (quoted, per RFC 7232), and
    honored right back via "If-None-Match" -- the identical conditional-
    GET support GET /api/notebooks/{filename}, GET
    /api/notebooks/{filename}/versions/{version_id}, and GET
    /api/download already provide (see _if_none_match_satisfied's own
    docstring), just applied here to a single compiled file's own preview
    instead of a raw file/bundle download. This was the one content-
    serving endpoint in this project that still always re-sent its full
    body on every request, even to a caller re-polling it (e.g. watching
    one compiled file for a hand-edit -- see GET /api/generated's own
    "generated_files_modified_since_compile" -- or re-checking after a
    recompile) that already had an identical copy and said so via its own
    previous response's "sha256". A caller with a matching "If-None-
    Match" now gets a bodyless 304 (with the same "ETag"/
    "X-Content-SHA256" headers, no "content"/"filename"/"sha256" JSON
    body) instead.
    """

    GENERATED_DIR = _generated_root(notebook)

    file_path = resolve_generated_path(filename, GENERATED_DIR)

    generated_root = Path(GENERATED_DIR).resolve()

    # Same __pycache__ exclusion inspect_notebook_data's "generated_files"
    # field and GET /api/download already apply (see
    # EXCLUDED_GENERATED_DIR_NAMES) -- it's a Python-created, non-portable
    # implementation artifact never actually written by the compiler, not
    # a real deliverable this endpoint should ever serve back.
    #
    # .compile_metadata.json (EXCLUDED_GENERATED_FILE_NAMES) is excluded
    # for a sharper reason: it's dashboard-internal bookkeeping whose
    # "source_notebook" field is the source notebook's absolute filesystem
    # path on the compiling server -- this endpoint has no business handing
    # server-side filesystem layout back to a caller who just asked to
    # preview a compiled output file.
    if (
        file_path.name in EXCLUDED_GENERATED_FILE_NAMES
        or is_secret_bearing_file(file_path.name)
        or EXCLUDED_GENERATED_DIR_NAMES
        & set(file_path.relative_to(generated_root).parts)
    ):
        raise HTTPException(
            status_code=404,
            detail="Generated file not found"
        )

    # Held while reading (see COMPILE_LOCK in backend/compiler.py) so a
    # concurrent POST /api/compile can't rewrite this exact file out from
    # under a read in progress, which could otherwise return a torn mix
    # of the old and new compile's bytes instead of one consistent file.
    with COMPILE_LOCK:

        if not file_path.is_file():

            raise HTTPException(
                status_code=404,
                detail="Generated file not found. Run /api/compile first."
            )

        try:

            content = file_path.read_text(encoding="utf-8")

        except UnicodeDecodeError:

            raise HTTPException(
                status_code=415,
                detail=f"'{filename}' is not a text file"
            )

        sha256 = hash_notebook_file(str(file_path))

    if _if_none_match_satisfied(request, sha256):

        return Response(
            status_code=304,
            headers={
                "ETag": f'"{sha256}"',
                "X-Content-SHA256": sha256,
                "Cache-Control": "no-cache",
            },
        )

    return JSONResponse(
        content={
            "status": "success",
            "filename": filename,
            "content": content,
            "sha256": sha256,
        },
        headers={
            "ETag": f'"{sha256}"',
            "X-Content-SHA256": sha256,
            "Cache-Control": "no-cache",
        },
    )


def _directory_is_writable(path: str) -> bool:
    """Whether `path` -- or, if it doesn't exist yet, its nearest
    existing ancestor -- actually accepts a write right now, for
    health_check's own "upload_dir_writable"/"generated_dir_writable"
    below.

    Checked by actually creating and immediately removing a small,
    uniquely-named probe file, not by inspecting permission bits (e.g.
    os.access): those can claim a directory is writable while a
    read-only bind mount, a full disk, or a filesystem quota still
    rejects every real write to it -- exactly the failure modes this
    exists to catch before they surface as a raw, unhelpful 500 from
    POST /api/upload or POST /api/compile instead.

    GENERATED_DIR (unlike UPLOAD_DIR, always created eagerly at import
    time above) doesn't exist at all until the first successful compile
    -- probing its nearest existing ancestor instead answers the
    question a health check actually cares about here ("would creating
    it right now succeed") rather than failing the probe outright just
    because nothing has been compiled yet.
    """

    directory = Path(path)

    while not directory.is_dir():
        directory = directory.parent

    probe_path = directory / f".health_write_probe_{uuid.uuid4().hex[:8]}"

    try:

        probe_path.write_bytes(b"")
        probe_path.unlink()

    except OSError:
        return False

    return True


_DEPLOYMENT_CHECKS_LOCKS: "dict[str, threading.Lock]" = {}
_DEPLOYMENT_CHECKS_GUARD = threading.Lock()
# Checks that describe the dashboard's own shell (its environment, its PATH), not the compiled app: shown, but they
# do not decide whether the app's checks passed.
_HOST_ONLY_CHECKS = ("runtime-config", "tool:")


def _deployment_checks_fingerprint(root: str) -> tuple:
    """What the checks of `root` depend on: every file under it (path, size, mtime) and whether a key is set. A
    recompile, an edited openapi.json or a removed Dockerfile changes it; nothing else re-runs the checks."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in ("__pycache__", ".git", "node_modules"))
        for name in sorted(filenames):
            try:
                info = os.stat(os.path.join(dirpath, name))
            except OSError:
                continue
            found.append((os.path.relpath(os.path.join(dirpath, name), root), info.st_size, info.st_mtime_ns))
    return (tuple(found), bool(os.environ.get("NOTEBOOK_API_KEY")))


def _is_host_only_check(name: str) -> bool:
    name = str(name).rsplit(": ", 1)[-1]  # "<service>: runtime-config" in a compile-project folder
    return name.startswith(_HOST_ONLY_CHECKS)


@router.get("/deployment-checks")
def deployment_checks(notebook: str | None = None, refresh: bool = False):
    """What the compiled app's own checks say before it is deployed: the validation contract the compile recorded
    (sandbox import: passed / failed / unverified / not_run, with notebook cell and line) and the static preflight
    of its deployment files, the same results `notebook-to-api preflight` and `validate-project` report. `notebook`
    selects a per-notebook compile; without it, the shared generated app. 404 when nothing was compiled there.

    The checks import the notebook (to compare the served schema with openapi.json), which costs what a compile
    does, so they run once per compiled state: the answer is kept until a file of the app changes, concurrent
    requests share one run, and that run holds a compile slot. "cached" says whether this answer was kept from an
    earlier run; ?refresh=true runs them again anyway and needs a compile-scope key."""
    root = _generated_root(notebook)
    if not os.path.isfile(os.path.join(root, "app.py")):
        raise HTTPException(status_code=404, detail="No compiled app to check; compile the notebook first.")
    key = os.path.realpath(root)
    with _DEPLOYMENT_CHECKS_GUARD:
        lock = _DEPLOYMENT_CHECKS_LOCKS.setdefault(key, threading.Lock())
    with lock:  # one run per app at a time in this worker; whoever waited gets that run's answer
        from backend.dashboard_check_cache import shared_answer
        from backend.dashboard_compile_slots import acquire

        def run() -> dict:
            with acquire():
                return _run_deployment_checks(root)

        # Shared by every dashboard worker (SQLite, one run per app state across workers; see dashboard_check_cache).
        answer, cached = shared_answer(key, lambda: _deployment_checks_fingerprint(root), run, refresh=refresh)
        return {**answer, "cached": cached}


def _run_deployment_checks(root: str) -> dict:
    from backend.deployment_preflight import preflight
    from backend.project_validation import FAIL, WARN, validate_project
    from backend.validation_stages import recorded_validation

    validation = recorded_validation(root)
    findings = preflight(root)
    errors = sum(f["severity"] == "error" for f in findings)
    imported = next((e.get("status") for e in validation if isinstance(e, dict) and e.get("stage") == "sandbox_import"), None)
    # The checks `notebook-to-api validate-project` runs (API contract, compile record and integrity, generated
    # clients, ...), so the dashboard and the CLI agree on pass and fail.
    checks = validate_project(root)
    decisive = [c for c in checks if not _is_host_only_check(c["check"])]
    project_failed = any(c["status"] == FAIL for c in decisive)
    project_warned = any(c["status"] == WARN for c in decisive)
    if errors or imported == "failed" or project_failed:
        status = "failed"
    elif imported != "passed" or findings or project_warned:
        status = "warnings"
    else:
        status = "passed"
    return {"status": status, "validation": validation,
            "preflight": {"status": "failed" if errors else "passed", "errors": errors,
                          "warnings": sum(f["severity"] == "warning" for f in findings), "findings": findings},
            "project": {"status": "failed" if project_failed else "warnings" if project_warned else "passed", "checks": checks,
                        "host_only_checks": [c["check"] for c in checks if _is_host_only_check(c["check"])]},
            "checked_at": time.time()}


@router.post("/release-checks", status_code=202)
def start_release_check(data: dict):
    """Start release acceptance in the background: {"notebook": "<uploaded>.ipynb"} for one notebook, or
    {"notebooks": [...]} for several released together as a compile-project; "live" (default true) runs the compiled
    app and its generated clients; "reproducible" (default false) also compiles twice and compares the builds, as
    `release-check --reproducible` does. Answers 202 with the task (task_id, status "running"); poll GET
    /api/release-checks/{task_id} for its stages, DELETE it to cancel. 429 when too many already run."""
    from backend import dashboard_release_tasks as tasks

    data = data if isinstance(data, dict) else {}
    names = data.get("notebooks") if data.get("notebooks") is not None else [data.get("notebook")]
    if not isinstance(names, list) or not names or not all(isinstance(n, str) and n for n in names):
        raise HTTPException(status_code=400, detail='Give "notebook" (a name) or "notebooks" (a list of names).')
    if len(set(names)) != len(names):
        raise HTTPException(status_code=400, detail="A notebook is listed twice.")
    live = data.get("live", True)
    if not isinstance(live, bool):
        raise HTTPException(status_code=400, detail='"live" must be true or false.')
    reproducible = data.get("reproducible", False)
    if not isinstance(reproducible, bool):
        raise HTTPException(status_code=400, detail='"reproducible" must be true or false.')
    paths = []
    for name in names:
        path = resolve_upload_path(name)
        if not path.is_file():
            raise HTTPException(status_code=404, detail=f"Notebook not found: {name}")
        paths.append(str(path))
    try:
        return tasks.start(paths, live=live, reproducible=reproducible)
    except tasks.Busy:
        raise HTTPException(status_code=429, detail=f"{tasks.max_running()} release check(s) are already running; try again later.",
                            headers={"Retry-After": "30"}) from None


@router.get("/release-checks")
def list_release_checks(notebook: str | None = None, limit: int = 10):
    """Recent release checks, newest first (at most `limit`, 1 to 50; default 10), with their status, verdict and
    stages; `notebook` keeps only the checks that include that uploaded notebook. The dashboard reads it to show a
    check that is still running, and the history, after a reload."""
    from backend import dashboard_release_tasks as tasks

    if limit < 1 or limit > 50:
        raise HTTPException(status_code=400, detail="limit must be between 1 and 50.")
    return {"checks": tasks.list_tasks(notebook, limit)}


@router.get("/release-checks/{task_id}")
def get_release_check(task_id: str):
    """A release check started with POST /api/release-checks: its status (running, cancelling, passed, failed,
    cancelled, error), every stage finished so far, and when it ended."""
    from backend import dashboard_release_tasks as tasks

    task = tasks.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="No such release check.")
    return task


@router.delete("/release-checks/{task_id}")
def cancel_release_check(task_id: str):
    """Cancel a running release check; it stops at its next step, and its status becomes "cancelled"."""
    from backend import dashboard_release_tasks as tasks

    task = tasks.cancel(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="No such release check.")
    return task


@router.get("/health")
def health_check(check_writable: bool = False):
    """Liveness/readiness probe for the dashboard API.

    Before this, GET /api/health returned the exact same static
    {"status": "healthy", ...} body whether or not a notebook had ever
    been compiled -- a load balancer or Kubernetes readinessProbe pointed
    at it could only ever confirm the dashboard process itself was up,
    never that it actually had a compiled app ready to serve traffic for
    (e.g. right after a fresh deploy, before the first POST /api/compile
    has run). "compiled_app_present" and "compiled_at" close that gap,
    reusing the exact same .compile_metadata.json read list_notebooks
    already does for its own "compiled_at" field, so this never drifts
    from what that endpoint already reports.

    Deliberately omits .compile_metadata.json's "source_notebook" field
    (an absolute filesystem path on the compiling server) -- the same
    field EXCLUDED_GENERATED_FILE_NAMES already keeps out of GET
    /api/download, GET /api/generated/{filename}, and the generated
    Docker image, for the same reason: a health probe has no business
    leaking server-side filesystem layout to whatever's polling it.

    "version" is this tool's own NOTEBOOK_TO_API_VERSION (backend/
    compiler.py) -- the identical value GET / (the FastAPI app's own
    root endpoint, outside the /api/* prefix this dashboard's actual
    client traffic uses) already reports, just reachable from the one
    endpoint a caller checking on a dashboard's state -- the CLI's own
    `status`, chief among them -- already calls. Before this, telling
    which dashboard version a CLI (or any other client) was actually
    talking to meant a separate, undocumented GET / call outside this
    API's own surface, or reading the server's source directly -- the
    single most common "is my tooling out of sync with what's actually
    running" question this project's own CLI had no way to answer for
    itself.

    "check_writable" (optional, default false) additionally probes
    UPLOAD_DIR/GENERATED_DIR (see _directory_is_writable above) and
    reports the result as "upload_dir_writable"/"generated_dir_writable".
    Neither "compiled_app_present" nor a plain "the process is up"
    liveness check catches a data volume that's gone read-only, hit a
    disk quota, or had its permissions changed out from under this
    process after startup -- a dashboard in that state keeps reporting
    "healthy" here right up until the first real POST /api/upload or
    POST /api/compile fails with a raw, unhelpful 500, with nothing
    beforehand to warn a caller anything was wrong. Off by default --
    creating and removing a real probe file on every call is real work
    a plain liveness check (most callers of this endpoint, hit
    frequently by a load balancer or Kubernetes probe) doesn't need; a
    readiness check that specifically wants this can opt in.

    "compiled_version_id" mirrors "compiled_at" -- present (non-null)
    only when "compiled_app_present" is true, and null for an ordinary
    compile of the source notebook's own current content rather than one
    of its previously snapshotted versions (see write_compile_metadata's
    own docstring, backend/compiler.py, for what a non-null value means).
    GET /api/notebooks and GET /api/generated already report this same
    fact for the currently-compiled entry, but this endpoint's own
    _currently_compiled_notebook_metadata() call already resolves it
    too -- it was simply discarded here before this, leaving a caller
    polling only this one liveness/readiness endpoint (a Kubernetes
    probe, a load balancer, this CLI's own `status`) no way to tell a
    version-pinned compile apart from an ordinary one without a second,
    separate GET /api/notebooks or GET /api/generated call.

    "generated_files_modified_since_compile" mirrors
    "compiled_version_id" above -- present (non-null) only when
    "compiled_app_present" is true, and reused, not recomputed, from
    _generated_files_modified_since_compile (see its own docstring) --
    the same output-side integrity check GET /api/generated already
    exposes, just reachable from this one probe too. A compiled app
    that's been hand-tampered with directly on the server (app.py
    patched in a hurry, say) previously kept reporting "healthy" here
    indefinitely -- "compiled_app_present"/"compiled_at" only ever
    confirm *a* compile happened at some point, never that what's
    actually being served still matches it -- with no way for a
    Kubernetes probe, a load balancer, or this CLI's own `status`
    polling only this one endpoint to catch that short of a second,
    separate GET /api/generated call.
    """

    _, _, compiled_at, compiled_version_id = _currently_compiled_notebook_metadata()

    compiled_app_present = (Path(GENERATED_DIR) / "app.py").is_file()

    response = {
        "status": "healthy",
        "service": "notebook-to-api",
        "version": NOTEBOOK_TO_API_VERSION,
        "compiled_app_present": compiled_app_present,
        "per_notebook_apps_count": len(_list_per_notebook_apps()),
        "compiled_at": compiled_at if compiled_app_present else None,
        "compiled_version_id": compiled_version_id if compiled_app_present else None,
        "generated_files_modified_since_compile": (
            _generated_files_modified_since_compile() if compiled_app_present else None
        ),
    }

    response["notebook_storage"] = _notebook_storage_status()
    from backend.runtime.isolated_execution import isolation_status

    response["isolation"] = isolation_status()
    from backend.runtime.isolated_execution import verified_network_status

    response["network"] = verified_network_status()
    from backend.dashboard_rate_limit import auth_store_status

    response["auth_throttle"] = auth_store_status()

    if check_writable:

        response["upload_dir_writable"] = _directory_is_writable(UPLOAD_DIR)
        response["generated_dir_writable"] = _directory_is_writable(GENERATED_DIR)

    return response


@router.get("/metrics/prometheus")
def dashboard_metrics_prometheus():
    """This dashboard's own operational metrics -- how many notebooks it
    holds, whether it currently has a compiled app, how many deploys/
    compiles it's recorded, and how long it's been running -- rendered as
    real Prometheus text exposition format, so a real Prometheus (or
    anything else speaking its own scrape format -- Grafana Agent,
    VictoriaMetrics, ...) can monitor this dashboard process the same way
    every *generated* app's own identically-named GET /metrics/prometheus
    already lets it monitor a compiled app's own background-task
    throughput.

    Before this, none of this dashboard's own operational state was
    exposed as a time series at all: GET /api/health already answers "is
    a compiled app present right now" as a single point-in-time snapshot,
    and GET /api/notebooks/GET /api/deploy/history/GET /api/compile/history
    each already carry this exact same information buried inside a much
    larger response an operator would have to fetch and parse just to
    extract one number from -- there was no single, cheap, scrape-shaped
    endpoint a monitoring stack could poll on a timer to graph "notebooks
    over time" or "deploys per day" without hitting this dashboard's own
    full notebook catalog or history log on every scrape interval.

    "notebook_to_api_dashboard_notebooks_total" is the same ".ipynb file
    directly inside UPLOAD_DIR" count GET /api/notebooks' own
    "total_count" (with no filters applied) already reports, just without
    needing to actually build that endpoint's own full per-notebook
    "notebooks" list first.

    "notebook_to_api_dashboard_compiled_app_present" mirrors GET
    /api/health's own identically-named field -- 1/0 rather than
    true/false, the numeric encoding Prometheus' own gauge type requires
    (it has no native boolean).

    "notebook_to_api_dashboard_compile_history_total"/
    "..._deploy_history_total" are _read_compile_history()/
    _read_deploy_history()'s own length -- the exact same entries GET
    /api/compile/history/GET /api/deploy/history already page through,
    just counted rather than returned.

    "notebook_to_api_dashboard_uptime_seconds" is measured from
    _DASHBOARD_START_TIME (this module's own import time, i.e. process
    startup) -- the identical "process' own moment of birth" convention
    every generated app's own START_TIME already uses for its own
    uptime.

    Deliberately unauthenticated, the same choice every generated app's
    own GET /metrics/GET /metrics/prometheus/GET /health already make:
    a Prometheus scrape target is hit unattended on a timer by a scraper
    whose own config supports only a handful of fixed auth schemes, not
    this dashboard's own bespoke rate-limiting (there is no API-key
    concept on this dashboard at all, unlike a generated app), so
    requiring one here would make this endpoint unreachable from a real
    Prometheus instance's default configuration.
    """

    upload_root = Path(UPLOAD_DIR)

    notebook_count = sum(
        1 for entry in upload_root.iterdir()
        if entry.is_file() and entry.suffix == ".ipynb"
    ) if upload_root.is_dir() else 0

    version_count = sum(
        1 for entry in upload_root.iterdir()
        if entry.is_file() and entry.suffix == ".ipynb"
        and _notebook_versions_dir(entry.name).is_dir()
        for snapshot in _notebook_versions_dir(entry.name).iterdir()
        if snapshot.is_file()
    ) if upload_root.is_dir() else 0

    compiled_app_present = (Path(GENERATED_DIR) / "app.py").is_file()

    uptime_seconds = time.time() - _DASHBOARD_START_TIME

    body = (
        "# HELP notebook_to_api_dashboard_notebooks_total Total number "
        "of notebooks currently uploaded to this dashboard.\n"
        "# TYPE notebook_to_api_dashboard_notebooks_total gauge\n"
        f"notebook_to_api_dashboard_notebooks_total {notebook_count}\n"
        "# HELP notebook_to_api_dashboard_compiled_app_present Whether "
        "this dashboard currently has a compiled app ready to serve.\n"
        "# TYPE notebook_to_api_dashboard_compiled_app_present gauge\n"
        "notebook_to_api_dashboard_compiled_app_present "
        f"{1 if compiled_app_present else 0}\n"
        "# HELP notebook_to_api_dashboard_compile_history_total Total "
        "number of compile history entries this dashboard has recorded.\n"
        "# TYPE notebook_to_api_dashboard_compile_history_total gauge\n"
        "notebook_to_api_dashboard_compile_history_total "
        f"{len(_read_compile_history())}\n"
        "# HELP notebook_to_api_dashboard_deploy_history_total Total "
        "number of deploy history entries this dashboard has recorded.\n"
        "# TYPE notebook_to_api_dashboard_deploy_history_total gauge\n"
        "notebook_to_api_dashboard_deploy_history_total "
        f"{len(_deploy_history_or_http())}\n"
        "# HELP notebook_to_api_dashboard_notebook_versions_total Total "
        "number of snapshotted previous notebook versions kept across "
        "every uploaded notebook.\n"
        "# TYPE notebook_to_api_dashboard_notebook_versions_total gauge\n"
        f"notebook_to_api_dashboard_notebook_versions_total {version_count}\n"
        "# HELP notebook_to_api_dashboard_storage_bytes Bytes used by "
        "uploaded notebooks plus their version snapshots.\n"
        "# TYPE notebook_to_api_dashboard_storage_bytes gauge\n"
        f"notebook_to_api_dashboard_storage_bytes {_current_total_storage_bytes()}\n"
        "# HELP notebook_to_api_dashboard_uptime_seconds Seconds since "
        "this dashboard process started.\n"
        "# TYPE notebook_to_api_dashboard_uptime_seconds counter\n"
        f"notebook_to_api_dashboard_uptime_seconds {uptime_seconds}\n"
    ) + auth_metrics.prometheus_text() + _audit_health_prometheus() + _notebook_storage_prometheus()

    return Response(
        content=body, media_type="text/plain; version=0.0.4; charset=utf-8"
    )


@router.get("/config")
def get_config():
    """Expose this dashboard's own configured limits and accepted
    parameter values, so a client (a frontend, or a script driving this
    API directly) can adapt to them instead of hardcoding a guess that
    silently drifts from whatever the server is actually enforcing.

    Before this, every one of these limits was only discoverable the hard
    way: attempt the operation and read the resulting error. A dashboard
    frontend wanting to reject an oversized file before even starting the
    upload (rather than waiting on a real request just to get back the
    same 413 POST /api/upload already raises), grey out a batch-upload
    "add more files" control once MAX_BATCH_UPLOAD_FILES is reached, warn
    a user approaching PUT /api/notebooks/{filename}/tags' own per-tag or
    per-notebook caps, or populate a "sort by" control from
    GET /api/notebooks' own actual accepted "sort"/"order" values instead
    of a second, hardcoded copy of _NOTEBOOK_SORT_KEYS/_NOTEBOOK_SORT_ORDERS
    that could drift out of sync with this file's own definitions -- had
    no way to know any of this ahead of time.

    "search_sort_keys" and "storage_sort_keys" mirror "notebook_sort_keys"
    immediately below (see its own paragraph just above) for GET
    /api/functions/GET /api/notebooks/search-content's own "sort" (backed
    by _SEARCH_SORT_KEYS) and GET /api/notebooks/storage's own "sort"
    (backed by _STORAGE_SORT_KEYS) respectively -- each a distinct set
    from "notebook_sort_keys" itself ("match_count" has no meaning for a
    plain catalog listing; "notebook_bytes"/"version_bytes"/
    "version_count" only exist once a notebook's version history is
    being sized at all), so a client populating a "sort by" control for
    either of those two endpoints previously had no accepted-values list
    of its own to read, only "notebook_sort_keys" -- silently wrong for
    both. "order" is shared unchanged: every "sort"-accepting endpoint in
    this file already validates "order" against the identical
    _NOTEBOOK_SORT_ORDERS ({"asc", "desc"}), so "notebook_sort_orders"
    alone already covers all three.

    Every one of these is already independently configurable via its own
    NOTEBOOK_API_* environment variable (see each constant's own comment
    above) -- this endpoint doesn't add any new configuration, only a way
    to read back whatever was actually configured, in one place, without
    an operator or a client needing separate access to the server's own
    environment to know what it is.

    "max_deploy_history_entries" and "max_compile_history_entries" (added
    alongside this same docstring's original feature, not a separate
    change) close the identical gap for GET /api/deploy/history and GET
    /api/compile/history's own retention window: both were already
    independently configurable via NOTEBOOK_API_MAX_DEPLOY_HISTORY_ENTRIES/
    NOTEBOOK_API_MAX_COMPILE_HISTORY_ENTRIES since the endpoints
    themselves were added, but this endpoint predated both and never
    picked them up -- a caller wanting to know "how far back can this
    dashboard's own compile/deploy history actually go" (e.g. before
    deciding whether to also archive it elsewhere) had no way to ask
    that short of reading the server's own environment directly, the
    exact access this endpoint's own docstring already says a client
    shouldn't need.

    "url_import_timeout_seconds" (added alongside this same docstring's
    original feature, not a separate change) closes the identical gap
    for POST /api/notebooks/import-url's own outbound fetch:
    independently configurable via NOTEBOOK_API_URL_IMPORT_TIMEOUT_SECONDS
    since that endpoint itself was added (see URL_IMPORT_TIMEOUT_SECONDS'
    own comment above), but never picked up here either -- a caller
    about to hand that endpoint a URL, and deciding how long to wait on
    its own side for the response, had no way to know how long this
    dashboard itself is willing to wait on the remote server before
    giving up, short of the same direct environment access this
    endpoint exists to avoid.

    "deploy_smoke_test_timeout_seconds" closes the identical gap for
    POST /api/deploy's own "smoke_test": true -- independently
    configurable via NOTEBOOK_API_DEPLOY_SMOKE_TEST_TIMEOUT_SECONDS (see
    DEPLOY_SMOKE_TEST_TIMEOUT_SECONDS' own comment above) the same way
    its sibling "deploy_subprocess_timeout_seconds" already is, but
    never actually surfaced here -- a caller opting into "smoke_test"
    had no way to know how long this dashboard itself is willing to
    poll the throwaway container's own health check before giving up,
    short of the same direct environment access this endpoint exists to
    avoid.

    Deliberately omits UPLOAD_DIR and GENERATED_DIR: those are absolute
    (or process-relative) filesystem paths on the compiling server, the
    same category of information GET /api/health's own docstring already
    explains has no business leaking out of a dashboard API response.

    "allowed_origins" (added alongside this same docstring's original
    feature, not a separate change) is allowed_origins()'s (backend/
    dashboard.py) own resolved list -- already independently configurable
    via NOTEBOOK_API_ALLOWED_ORIGINS exactly like every other field here,
    but never itself surfaced through this endpoint: an operator wanting
    to confirm which origins this dashboard is actually configured to
    accept credentialed cross-origin requests from -- e.g. before adding
    a new frontend's own origin, or auditing that an old one was actually
    removed -- had no way to ask that short of reading the server's own
    environment directly, the exact access this endpoint's own docstring
    already says a client shouldn't need. Imported here rather than at
    module scope: backend.dashboard itself imports this module's own
    `router` to mount it, so importing back at import time would form a
    cycle -- safe here since both modules are already fully loaded by
    the time any request handler actually runs.

    "compiling_python_version" (added alongside this same docstring's
    original feature, not a separate change) is compiling_python_version's
    (backend/compiler.py) own "<major>.<minor>" reading of the interpreter
    actually running this dashboard process -- already passed straight
    through to generate_dockerfile by every POST /api/compile so the
    generated Dockerfile's own base image always matches the interpreter
    that resolved requirements.txt's pins (see that function's own
    docstring for why a mismatch there can silently break `docker build`),
    but never itself surfaced anywhere before this: a caller wanting to
    know which Python version a compile would actually target -- e.g. to
    sanity-check a pinned dependency's own wheel availability before
    compiling, or to reproduce this dashboard's exact interpreter locally
    -- had no way to ask that short of triggering a real POST /api/compile
    and reading the resulting Dockerfile (or GET
    /api/generated/Dockerfile) back afterward. Unlike UPLOAD_DIR/
    GENERATED_DIR above, this isn't a filesystem path -- it's the same
    kind of operationally-relevant fact every other field here already is,
    just not independently configurable via its own NOTEBOOK_API_*
    environment variable the way they are: it's whatever interpreter this
    process actually happens to be running under.

    "stale_upload_temp_file_seconds" (added alongside this same
    docstring's original feature, not a separate change) is
    STALE_UPLOAD_TEMP_FILE_SECONDS -- already independently configurable
    via NOTEBOOK_API_STALE_UPLOAD_TEMP_FILE_SECONDS since
    _cleanup_stale_upload_temp_files' own opportunistic sweep was added,
    and now also DELETE /api/upload/temp-files' own default
    "older_than_seconds" threshold -- but never itself picked up here
    either: an operator deciding whether to pass an explicit
    ?older_than_seconds= override to that endpoint (rather than relying
    on its default), or simply wanting to confirm how long a crashed
    upload's own leftover ".part" file sits before the opportunistic
    sweep would have reclaimed it anyway, had no way to ask that short of
    the same direct environment access this endpoint's own docstring
    already says a client shouldn't need.

    "max_notebooks" (added alongside this same docstring's original
    feature, not a separate change) is MAX_NOTEBOOKS -- already
    independently configurable via NOTEBOOK_API_MAX_NOTEBOOKS since the
    catalog-wide cap itself was added to POST /api/upload (and every
    other notebook-creating endpoint that shares its own
    _save_uploaded_notebook), but never itself picked up here: 0 means
    the cap is disabled, the same "0 means off" value
    "rate_limit_per_minute" (GET /api/env-vars-preview) already uses for
    the generated app's own rate limiter, so a caller can't tell "no cap
    configured" apart from "some real, nonzero cap" without reading this
    field back.

    "max_total_storage_bytes" (added alongside this same docstring's
    original feature, not a separate change) is MAX_TOTAL_STORAGE_BYTES --
    the whole-catalog byte budget _save_uploaded_notebook enforces
    (shared by POST /api/upload/every other notebook-creating endpoint
    built on it, the identical set "max_notebooks" above already lists),
    distinct from "max_notebooks" itself: that one caps how many
    *distinct* notebooks the catalog can hold, exempting every overwrite,
    while this caps their combined disk footprint (current content plus
    version history) regardless of how many distinct notebooks that's
    spread across. 0 means the cap is disabled, the same convention
    "max_notebooks" above already follows. GET /api/notebooks/storage's
    own "storage_bytes_remaining" pairs this with actual current usage
    the same way that endpoint's "notebooks_remaining" already pairs
    "max_notebooks" with _current_notebook_count().

    "dashboard_rate_limit_per_minute" (added alongside this same
    docstring's original feature, not a separate change) is
    dashboard_rate_limit_per_minute's (backend/dashboard.py) own reading
    of NOTEBOOK_API_DASHBOARD_RATE_LIMIT_PER_MINUTE -- already
    independently configurable since this dashboard's own rate-limiting
    middleware was added, but never itself surfaced through this
    endpoint: a caller (a frontend backing off before it actually gets a
    429, or an operator confirming the limit they set actually took
    effect) had no way to ask that short of the same direct environment
    access this endpoint's own docstring already says a client
    shouldn't need. null when disabled (the default), the same
    "rate_limit_per_minute" (GET /api/env-vars-preview) already uses for
    the *generated* app's own identically-shaped limiter, rather than a
    bare 0 a caller could misread as "zero requests allowed".

    "max_version_note_length" (added alongside this same docstring's
    original feature, not a separate change) is _MAX_VERSION_NOTE_LENGTH
    -- the identical per-field length cap "max_description_length"
    already surfaces here for PUT .../description, just for PUT
    .../versions/{version_id}/note's own "note" field instead: a caller
    wanting to validate a version note client-side before submitting it
    (the same reason this endpoint's own docstring already gives for
    every other field here) had no way to ask that short of triggering a
    real 400 from that endpoint first.

    "max_source_url_length" (added alongside this same docstring's
    original feature, not a separate change) is _MAX_SOURCE_URL_LENGTH --
    the identical per-field length cap "max_description_length" already
    surfaces here for PUT .../description, just for PUT
    .../source-url's own "source_url" field instead: a caller wanting to
    validate a source_url client-side before submitting it (the same
    reason this endpoint's own docstring already gives for every other
    field here) had no way to ask that short of triggering a real 400
    first.

    "max_search_regex_length" (added alongside this same docstring's
    original feature, not a separate change) is MAX_SEARCH_REGEX_LENGTH --
    already independently configurable via
    NOTEBOOK_API_MAX_SEARCH_REGEX_LENGTH since GET /api/functions, GET
    /api/notebooks' own "search"/"description_search", and GET
    /api/notebooks/search-content's own "regex": true opt-in were all
    given this same length cap (see _compile_search_regex above), but
    never itself picked up here: a caller building a "regex": true
    request client-side, wanting to validate a pattern's own length
    before submitting it (the same reason every other length cap here
    already exists), or simply confirming what an operator configured
    the limit to, had no way to ask that short of triggering a real 400
    first.

    "dashboard_json_logs_enabled" (added alongside this same docstring's
    original feature, not a separate change) is
    dashboard_json_logs_enabled's (backend/dashboard.py) own reading of
    NOTEBOOK_API_DASHBOARD_JSON_LOGS -- already independently
    configurable since this dashboard's own structured-JSON-access-log
    middleware was added, but never itself surfaced through this
    endpoint: an operator wanting to confirm whether this dashboard is
    actually emitting a request_id-bearing JSON line per request before
    pointing a log-aggregation pipeline at its stdout (rather than
    discovering the log format is still plain-text uvicorn output once
    nothing shows up), or a caller of GET /api/config wanting the same
    "is this feature actually on" answer every *generated* app's own
    GET /config -- with its identically-named "json_logs_enabled" field
    -- already gives for that app's own NOTEBOOK_API_JSON_LOGS, had no
    way to ask that short of the same direct environment access this
    endpoint's own docstring already says a client shouldn't need.

    "dashboard_max_request_body_bytes" (added alongside this same
    docstring's original feature, not a separate change) is
    dashboard_max_request_body_bytes's (backend/dashboard.py) own reading
    of NOTEBOOK_API_DASHBOARD_MAX_REQUEST_BYTES -- already independently
    configurable since this dashboard's own _enforce_dashboard_max_request_body_bytes
    middleware was added, but never itself surfaced through this
    endpoint: a caller wanting to check a JSON body's own size against
    this dashboard's real configured ceiling before sending it (rather
    than discovering it's too large only after paying the cost of a
    round trip that ends in 413), or an operator confirming the value
    they configured actually took effect, had no way to ask that short
    of the same direct environment access this endpoint's own docstring
    already says a client shouldn't need -- the identical gap
    "max_upload_bytes" just below already closes for POST /api/upload's
    own, separate multipart size limit.
    """

    from backend.dashboard import (
        allowed_origins,
        dashboard_json_logs_enabled,
        dashboard_max_request_body_bytes,
        dashboard_rate_limit_per_minute,
    )

    return {
        "status": "success",
        "allowed_origins": allowed_origins(),
        "dashboard_rate_limit_per_minute": dashboard_rate_limit_per_minute() or None,
        "dashboard_json_logs_enabled": dashboard_json_logs_enabled(),
        "dashboard_max_request_body_bytes": dashboard_max_request_body_bytes(),
        "max_upload_bytes": MAX_UPLOAD_BYTES,
        "max_batch_upload_files": MAX_BATCH_UPLOAD_FILES,
        "max_notebooks": MAX_NOTEBOOKS,
        "max_total_storage_bytes": MAX_TOTAL_STORAGE_BYTES,
        "min_free_disk_bytes": MIN_FREE_DISK_BYTES,
        "max_notebook_versions": MAX_NOTEBOOK_VERSIONS,
        "max_tag_length": _MAX_TAG_LENGTH,
        "max_tags_per_notebook": _MAX_TAGS_PER_NOTEBOOK,
        "max_description_length": _MAX_DESCRIPTION_LENGTH,
        "max_version_note_length": _MAX_VERSION_NOTE_LENGTH,
        "max_source_url_length": _MAX_SOURCE_URL_LENGTH,
        "max_search_regex_length": MAX_SEARCH_REGEX_LENGTH,
        "max_deploy_history_entries": MAX_DEPLOY_HISTORY_ENTRIES,
        "max_compile_history_entries": MAX_COMPILE_HISTORY_ENTRIES,
        "deploy_subprocess_timeout_seconds": DEPLOY_SUBPROCESS_TIMEOUT_SECONDS,
        "deploy_smoke_test_timeout_seconds": DEPLOY_SMOKE_TEST_TIMEOUT_SECONDS,
        "url_import_timeout_seconds": URL_IMPORT_TIMEOUT_SECONDS,
        "url_import_total_seconds": URL_IMPORT_TOTAL_SECONDS,
        "url_import_batch_total_seconds": URL_IMPORT_BATCH_TOTAL_SECONDS,
        "stale_upload_temp_file_seconds": STALE_UPLOAD_TEMP_FILE_SECONDS,
        "notebook_sort_keys": sorted(_NOTEBOOK_SORT_KEYS),
        "notebook_sort_orders": sorted(_NOTEBOOK_SORT_ORDERS),
        "search_sort_keys": sorted(_SEARCH_SORT_KEYS),
        "storage_sort_keys": sorted(_STORAGE_SORT_KEYS),
        "compiling_python_version": compiling_python_version(),
    }