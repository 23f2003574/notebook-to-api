"""Process-isolated callable execution with enforceable timeouts."""
from __future__ import annotations

import json
import contextvars
import logging
import math
import multiprocessing as mp
import multiprocessing.connection
import os
import select
import signal
import stat
import struct
import sys
import threading
import time
import uuid
from typing import Any, Callable, Mapping, Sequence


_LOG = logging.getLogger("uvicorn.error")  # same logger the generated app uses


_MEMORY_HINT = (" - raise NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB (how much resident memory one call may add, default 1024) "
                "or NOTEBOOK_API_ISOLATE_MEMORY_LIMIT_MB (address-space cap) if the notebook legitimately needs more")
_CPU_HINT = (" - raise NOTEBOOK_API_ISOLATE_CPU_LIMIT_SECONDS (CPU time one process of a call may use, default 120; 0 means "
             "no limit) if the notebook legitimately needs more")


def _explain_cpu_kill(text: str) -> str:
    """A library whose worker process ran into the CPU limit (joblib's `n_jobs`) reports only the signal, and guesses at a
    segmentation fault; say which limit it was, first, because long messages are cut."""
    return f"CPU limit exceeded in a worker process{_CPU_HINT}. {text}" if "SIGXCPU" in text else text


def _log_safely(level: str, message: str, *args: Any) -> None:
    """Log through _LOG; a failing log handler is swallowed, so a diagnostic can never replace a call's result, hide the
    exception it raised, or stop cleanup (only non-critical diagnostics use it)."""
    try:
        getattr(_LOG, level)(message, *args)
    except Exception:  # noqa: BLE001
        pass


# --- bounded, non-executable wire protocol for results sent by untrusted children (never pickle) ---
_IPC_PROTOCOL_VERSION = 1
_IPC_MAX_FRAME_BYTES = 8 * 1024 * 1024
_IPC_MAX_DEPTH = 64
_IPC_MESSAGE_TYPES = {"started": {"rss"}, "ok": {"value"}, "error": {"message"}, "progress": {"fraction", "message"}}
_PROGRESS_MESSAGE_CHARS = 200  # a progress message longer than this is cut
_PROGRESS_MIN_INTERVAL_SECONDS = 0.1  # progress reported faster than this is coalesced (the final 1.0 always goes)
# The pipe to the parent while a child runs a notebook call (set in _child); None in the server process.
_CHILD_PROGRESS: dict[str, Any] = {"conn": None, "sent_at": 0.0}


def _progress_values(fraction: Any, message: Any = None) -> tuple:
    """(fraction clamped to [0, 1], message as bounded text or None); TypeError for a fraction that is not a number."""
    if isinstance(fraction, bool) or not isinstance(fraction, (int, float)) or fraction != fraction:
        raise TypeError("notebook_progress(fraction): fraction must be a number between 0 and 1")
    fraction = min(1.0, max(0.0, float(fraction)))
    return fraction, None if message is None else str(message)[:_PROGRESS_MESSAGE_CHARS]


def notebook_progress(fraction: Any, message: Any = None) -> None:
    """Report how far the running background task is (0.0 to 1.0, with an optional short message): GET /tasks/{id}
    shows it as "progress" while the task runs. Outside a background task it does nothing."""
    fraction, message = _progress_values(fraction, message)
    conn = _CHILD_PROGRESS["conn"]
    if conn is not None:  # in the isolated child: sent to the server, which records it on the task
        now = time.monotonic()
        if fraction < 1.0 and now - _CHILD_PROGRESS["sent_at"] < _PROGRESS_MIN_INTERVAL_SECONDS:
            _CHILD_PROGRESS["pending"] = (fraction, message)  # sent when the call ends, so the last report is never lost
            return
        _CHILD_PROGRESS["sent_at"] = now
        _CHILD_PROGRESS["pending"] = None
        _ipc_send_frame(conn, {"type": "progress", "fraction": fraction, "message": message})
        return
    sink = globals().get("_NB_PROGRESS_SINK")  # the generated app's per-task recorder (in-process execution)
    record = sink.get() if sink is not None else None
    if record is not None:
        record(fraction, message)


class _IpcProtocolError(Exception):
    """The peer sent something that is not a valid frame."""


class _IpcSerializationError(_IpcProtocolError):
    """A value cannot be represented in the wire protocol."""


def _ipc_check(value: Any, depth: int = 0) -> Any:
    if depth > _IPC_MAX_DEPTH:
        raise _IpcSerializationError("value is nested too deeply")
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _IpcSerializationError("non-finite float is not supported")
        return value
    if isinstance(value, (list, tuple)):
        return [_ipc_check(v, depth + 1) for v in value]
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise _IpcSerializationError("mapping keys must be strings")
            out[key] = _ipc_check(item, depth + 1)
        return out
    raise _IpcSerializationError(f"unsupported result type: {type(value).__name__}")


def _ipc_max_result_bytes(environ: Any = None) -> int:
    """Largest result frame accepted from a child (NOTEBOOK_API_ISOLATE_MAX_RESULT_BYTES, default 8 MiB, 1 KiB..256 MiB)."""
    env = os.environ if environ is None else environ
    try:
        return min(256 * 1024 * 1024, max(1024, int(float(env.get("NOTEBOOK_API_ISOLATE_MAX_RESULT_BYTES", _IPC_MAX_FRAME_BYTES)))))
    except (TypeError, ValueError):
        return _IPC_MAX_FRAME_BYTES


def _ipc_encode_frame(message: dict, max_bytes: int = _IPC_MAX_FRAME_BYTES) -> bytes:
    data = json.dumps({"v": _IPC_PROTOCOL_VERSION, **_ipc_check(message)}, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(data) > max_bytes:
        raise _IpcSerializationError("result is too large")
    return data


def _ipc_reject_constant(name: str) -> Any:
    raise _IpcProtocolError(f"invalid JSON constant {name}")


def _ipc_decode_frame(data: bytes, max_bytes: int = _IPC_MAX_FRAME_BYTES) -> dict:
    if len(data) > max_bytes:
        raise _IpcProtocolError("frame too large")
    try:
        message = json.loads(data.decode("utf-8"), parse_constant=_ipc_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise _IpcProtocolError("malformed frame") from exc
    if not isinstance(message, dict) or message.get("v") != _IPC_PROTOCOL_VERSION:
        raise _IpcProtocolError("unsupported or missing protocol version")
    return message


def _ipc_send_frame(conn: Any, message: dict, max_bytes: int = _IPC_MAX_FRAME_BYTES) -> None:
    conn.send_bytes(_ipc_encode_frame(message, max_bytes))


class _IpcDeadlineError(Exception):
    """The deadline passed (or the call was cancelled) before a whole frame arrived."""

    def __init__(self, message: str, cancelled: bool = False) -> None:
        super().__init__(message)
        self.cancelled = cancelled


_IPC_FRAME_STALL_SECONDS = 30.0  # once a frame has begun, all of it must arrive within this long (no call deadline needed)


def _ipc_read_exact(conn: Any, size: int, deadline: float | None, cancel_event: Any, started: bool) -> bytes:
    """Read exactly ``size`` bytes without ever blocking past ``deadline`` (a time.monotonic() value) or a cancel.
    EOF before the first byte of a frame raises EOFError; EOF inside a frame is a protocol error."""
    fd = conn.fileno()
    chunks: list[bytes] = []
    got = 0
    while got < size:
        now = time.monotonic()
        if cancel_event is not None and cancel_event.is_set():
            raise _IpcDeadlineError("execution cancelled", cancelled=True)
        if deadline is not None and now >= deadline:
            raise _IpcDeadlineError("frame was not completed before the deadline")
        wait = 0.05 if cancel_event is not None else 1.0
        if deadline is not None:
            wait = min(wait, deadline - now)
        if not select.select([fd], [], [], max(wait, 0.0))[0]:
            continue
        data = os.read(fd, min(65536, size - got))
        if not data:
            if got == 0 and not started:
                raise EOFError
            raise _IpcProtocolError("truncated frame")
        chunks.append(data)
        got += len(data)
    return b"".join(chunks)


def _ipc_recv_frame(conn: Any, max_bytes: int = _IPC_MAX_FRAME_BYTES, deadline: float | None = None,
                    cancel_event: Any = None) -> dict:
    """Read one frame within ``deadline`` (time.monotonic()), honouring ``cancel_event``. EOFError propagates on a clean
    EOF; oversize, truncated or garbled input raises _IpcProtocolError (the length is checked before any allocation);
    a frame that does not complete in time raises _IpcDeadlineError. A started frame must finish within
    _IPC_FRAME_STALL_SECONDS even when the call has no deadline, so a stalled writer cannot hold the parent forever."""
    first = _ipc_read_exact(conn, 1, deadline, cancel_event, False)
    limit = time.monotonic() + _IPC_FRAME_STALL_SECONDS
    end = limit if deadline is None else min(deadline, limit)
    header = first + _ipc_read_exact(conn, 3, end, cancel_event, True)
    (size,) = struct.unpack("!i", header)
    if size == -1:
        (size,) = struct.unpack("!Q", _ipc_read_exact(conn, 8, end, cancel_event, True))
    if size < 0 or size > max_bytes:
        raise _IpcProtocolError("frame too large or channel broken")
    return _ipc_decode_frame(_ipc_read_exact(conn, size, end, cancel_event, True) if size else b"", max_bytes)


def _ipc_parse_child_message(message: dict) -> tuple:
    """Validate a child result message and return ``(type, payload)``."""
    kind = message.get("type")
    fields = _IPC_MESSAGE_TYPES.get(kind) if isinstance(kind, str) else None
    optional = {"location", "error_type"} if kind == "error" else set()
    if fields is None or not (fields | {"v", "type"} <= set(message) <= fields | {"v", "type"} | optional):
        raise _IpcProtocolError("unexpected message type or fields")
    if kind == "started":
        rss = message["rss"]
        if rss is not None and (isinstance(rss, bool) or not isinstance(rss, (int, float))):
            raise _IpcProtocolError("invalid rss")
        return kind, rss
    if kind == "progress":
        try:
            return kind, _progress_values(message["fraction"], message["message"])
        except TypeError:
            raise _IpcProtocolError("invalid progress") from None
    if kind == "error" and not isinstance(message["message"], str):
        raise _IpcProtocolError("invalid error message")
    if kind == "error":
        text = _ChildErrorText(message["message"])
        place = message.get("location")
        text.location = place[:200] if isinstance(place, str) else None
        name = message.get("error_type")
        # Only a plain class name crosses the boundary: the notebook's own exception type, never child internals.
        text.error_type = name if isinstance(name, str) and len(name) <= 100 and name.isidentifier() and name.isascii() else None
        return kind, text
    return kind, message["value"] if kind == "ok" else message["message"]


def _deliver_progress(on_progress: Any, values: tuple) -> None:
    if on_progress is not None:
        try:
            on_progress(*values)
        except Exception:  # noqa: BLE001 - recording progress must never fail the call
            pass


class _ChildErrorText(str):
    """The child's error text, carrying the notebook line it failed at (None when it is not in notebook code)."""

    location: "str | None" = None
    error_type: "str | None" = None  # the notebook exception's class name; None for a failure of the sandbox itself


def _notebook_failure_location(exc: BaseException) -> "str | None":
    found = None
    tb = exc.__traceback__
    while tb is not None:
        if os.path.basename(tb.tb_frame.f_code.co_filename) == "notebook_module.py":
            found = f"notebook_module.py:{tb.tb_lineno} in {tb.tb_frame.f_code.co_name}"
            cell_line = _notebook_cell_line(tb.tb_frame.f_code.co_filename, tb.tb_lineno)
            if cell_line:
                found = f"{found} (notebook cell {cell_line[0]}, line {cell_line[1]})"
        else:
            found = _run_notebook_location(tb.tb_frame.f_code.co_filename, tb.tb_lineno, tb.tb_frame.f_code.co_name) or found
        tb = tb.tb_next
    return found


_RUN_CELL_MARK = ("# --- from ", ", code cell ", " ---")  # the comment opening each cell of a shipped %run notebook


def _run_notebook_location(filename: str, lineno: int, function: str) -> "str | None":
    """"helper.py:7 in inner (helper.ipynb cell 1, line 2)" for a line of a `%run` notebook the compile shipped in
    runtime/_notebooks, found from the comment that opens each of its cells; None for any other file."""
    if os.path.basename(os.path.dirname(filename)) != "_notebooks" and "/_notebooks/" not in filename.replace(os.sep, "/"):
        return None
    try:
        with open(filename, encoding="utf-8", errors="replace") as handle:
            lines = handle.read().split("\n")[:max(0, lineno)]
    except OSError:
        return None
    start, between, end = _RUN_CELL_MARK
    for index in range(len(lines) - 1, -1, -1):
        text = lines[index].strip()
        if text.startswith(start) and text.endswith(end) and between in text:
            shown, number = text[len(start):-len(end)].rsplit(between, 1)
            if number.isdigit() and index + 1 < lineno:
                return f"{os.path.basename(filename)}:{lineno} in {function} ({shown} cell {number}, line {lineno - index - 1})"
            return None
    return None


def _notebook_cell_line(module_file: str, lineno: int) -> "list[int] | None":
    """[code cell, line] of a runtime module line, from the runtime/notebook_line_map.json the compile wrote."""
    import json

    try:
        with open(os.path.join(os.path.dirname(module_file), "notebook_line_map.json"), encoding="utf-8") as handle:
            mapping = json.load(handle)
    except (OSError, ValueError):
        return None
    if isinstance(mapping, list) and 1 <= lineno <= len(mapping) and isinstance(mapping[lineno - 1], list):
        return mapping[lineno - 1]
    return None


def _emit_event(event: str, execution_id: str, started: float, **fields: Any) -> None:
    """Log one structured event. Only fixed, non-sensitive fields are ever
    included (ids, timings, outcome, exit code) -- never arguments, results,
    source, or exception text. A logging failure is swallowed so it can never
    break execution or cleanup."""
    try:
        record = {"event": event, "execution_id": execution_id,
                  "elapsed_ms": round((time.monotonic() - started) * 1000, 1), **fields}
        _LOG.info("isolated_execution %s", json.dumps(record, sort_keys=True))
    except Exception:  # noqa: BLE001
        pass


_METRICS_LOCK = threading.Lock()
OUTCOMES = ("completed", "error", "timeout", "cancelled", "memory_limit_exceeded", "cpu_limit_exceeded", "terminated", "start_failed")
QUEUE_WAIT_BUCKETS_S = (0.005, 0.05, 0.25, 1.0, 5.0, 30.0)
_OUTCOME_COUNTS: dict[str, int] = dict.fromkeys(OUTCOMES, 0)
_QUEUE_STATS: dict[str, Any] = {"buckets": [0] * (len(QUEUE_WAIT_BUCKETS_S) + 1), "sum": 0.0, "rejected": 0}


def _record_outcome(outcome: str) -> None:
    """Count one finished call under a fixed label (anything unknown is "error"); a metrics failure never reaches the caller."""
    try:
        with _METRICS_LOCK:
            key = outcome if outcome in _OUTCOME_COUNTS else "error"
            _OUTCOME_COUNTS[key] += 1
    except Exception:  # noqa: BLE001
        pass


def _record_queue_wait(seconds: float, rejected: bool = False) -> None:
    try:
        with _METRICS_LOCK:
            if rejected:
                _QUEUE_STATS["rejected"] += 1
            for index, bound in enumerate(QUEUE_WAIT_BUCKETS_S):
                if seconds <= bound:
                    _QUEUE_STATS["buckets"][index] += 1
                    break
            else:
                _QUEUE_STATS["buckets"][-1] += 1
            _QUEUE_STATS["sum"] += seconds
    except Exception:  # noqa: BLE001
        pass


def execution_metrics() -> dict:
    """A consistent snapshot: {"outcomes": {label: n}, "queue_wait": {"bounds", "buckets" (per bucket, last is +Inf), "sum", "count", "rejected"}}."""
    with _METRICS_LOCK:
        buckets = list(_QUEUE_STATS["buckets"])
        return {"outcomes": dict(_OUTCOME_COUNTS),
                "queue_wait": {"bounds": list(QUEUE_WAIT_BUCKETS_S), "buckets": buckets, "sum": _QUEUE_STATS["sum"],
                               "count": sum(buckets), "rejected": _QUEUE_STATS["rejected"]}}


class IsolatedExecutionError(RuntimeError):
    """Raised when the child process fails, crashes, or cannot return a result."""


class IsolatedExecutionCancelled(IsolatedExecutionError):
    """The caller's ``cancel_event`` was set; the child was terminated and reaped."""


class IsolatedExecutionBusy(IsolatedExecutionError):
    """The call's deadline passed while it waited for the isolated-call slot; no child was started."""

    def __init__(self, message: str, retry_after: int = 1) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class IsolatedExecutionTimeout(IsolatedExecutionError):
    """Raised when the child process exceeds its timeout and is terminated."""


def _context() -> mp.context.BaseContext:
    methods = mp.get_all_start_methods()
    return mp.get_context("fork" if "fork" in methods else "spawn")


def _is_service_secret(name: str, allowed: Any = ()) -> bool:
    """Whether `name` is a credential that must not reach notebook code: any NOTEBOOK_API_* variable whose name
    contains KEY, SECRET, TOKEN, PASSWORD or CREDENTIAL, and any other variable that names a credential as a whole
    word (OPENAI_API_KEY, GITHUB_TOKEN, AWS_SECRET_ACCESS_KEY, DB_PASSWORD, ...). Whole words, so that settings
    such as TOKENIZERS_PARALLELISM are kept. NOTEBOOK_API_ISOLATE_ALLOW_ENV (comma separated names) lists the
    variables a deployment deliberately passes through."""
    import re  # local: this module's source is embedded in generated apps

    if name == "NOTEBOOK_API_ISOLATE_ALLOW_ENV" or name in allowed:
        return False
    prefix = "NOTEBOOK_API_"
    if name.startswith(prefix) and re.search(r"(KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|DSN|CONN|AUTH|COOKIE|SESSION|PRIVATE)", name[len(prefix):], re.IGNORECASE):
        return True
    return re.search(r"(^|_)(API_?KEY|KEY|SECRET|TOKENS?|PASSWORD|PASSWD|CREDENTIALS?|PRIVATE_KEY|DSN|CONNECTION_?STRINGS?|CONN_?STR|COOKIES?|SESSION_?(ID|KEY|TOKEN))(_|$)", name, re.IGNORECASE) is not None


def _carries_embedded_credentials(value: Any) -> bool:
    """Whether a value is a connection string with a password in it (scheme://user:password@host/...)."""
    import re  # local: this module's source is embedded in generated apps

    return isinstance(value, str) and re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*://[^/\s:@]+:[^/\s@]+@", value) is not None


def _allowed_names(env: Any) -> set:
    return {n.strip() for n in env.get("NOTEBOOK_API_ISOLATE_ALLOW_ENV", "").split(",") if n.strip()}


# What an isolated child inherits from the host, by name (NOTEBOOK_API_ISOLATE_ENV_MODE=allowlist, the default): the
# interpreter, locale, temp-directory, thread-count and cache-location settings that ordinary notebook code needs,
# plus the variables the notebook itself declares it reads (_DECLARED_ENV) and those a deployment lists in
# NOTEBOOK_API_ISOLATE_ALLOW_ENV. Everything else -- cloud, CI, developer-tool and database settings, host metadata --
# is removed, whatever it is called. A name that looks like a credential is removed even when declared, unless it is
# listed in NOTEBOOK_API_ISOLATE_ALLOW_ENV.
_SAFE_ENV_NAMES = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "PWD", "LANG", "LANGUAGE", "TZ", "TERM", "TMPDIR", "TEMP", "TMP",
    "VIRTUAL_ENV", "LD_LIBRARY_PATH", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
    "TOKENIZERS_PARALLELISM", "MPLCONFIGDIR", "MPLBACKEND", "HF_HOME", "TRANSFORMERS_CACHE", "NUMBA_CACHE_DIR",
    "JOBLIB_TEMP_FOLDER", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
})
_SAFE_ENV_PREFIXES = ("LC_", "XDG_", "PYTHON", "NOTEBOOK_API_")
_NOTEBOOK_API_PUBLIC: set = set()  # filled by a generated app with the documented non-secret NOTEBOOK_API_* settings
_DECLARED_ENV: set = set()  # filled by a generated app with the names its notebook reads


def _env_allowlist_enabled(env: Any) -> bool:
    return str(env.get("NOTEBOOK_API_ISOLATE_ENV_MODE", "allowlist")).strip().lower() not in {"denylist", "off", "0", "false"}


def _is_hidden_env(name: str, env: Any) -> bool:
    """Whether `name` must not reach isolated notebook code: a credential by name, or (in allowlist mode) simply not
    approved. The app's own NOTEBOOK_API_* settings stay (its credentials among them are caught by the name rule)."""
    allowed = _allowed_names(env)
    if _is_service_secret(name, allowed):
        return True
    # The server's own NOTEBOOK_API_* settings are protected by default: only the isolation settings the child itself reads
    # and the documented non-secret runtime settings (_NOTEBOOK_API_PUBLIC, filled by the generator) are passed on.
    if name.startswith("NOTEBOOK_API_") and name not in allowed and not name.startswith("NOTEBOOK_API_ISOLATE_") and name not in _NOTEBOOK_API_PUBLIC:
        return True
    if not _env_allowlist_enabled(env) or name in allowed:
        # Denylist mode keeps what is not a credential, but still withholds a connection string that carries a password.
        return name not in _DECLARED_ENV and name not in _SAFE_ENV_NAMES and name not in allowed and _carries_embedded_credentials(env.get(name))
    if name in _SAFE_ENV_NAMES or name.startswith(_SAFE_ENV_PREFIXES):
        return False
    return not (name in _DECLARED_ENV and not name.startswith("NOTEBOOK_API_"))


def scrub_service_secrets(environ: Any = None) -> list[str]:
    """Remove the service's own credentials from `environ` (default
    os.environ) and return the removed names. Names listed (comma
    separated) in NOTEBOOK_API_ISOLATE_ALLOW_ENV are kept."""
    env = os.environ if environ is None else environ
    allowed = _allowed_names(env)
    removed = [name for name in list(env) if _is_hidden_env(name, env)]
    secrets = set()
    for name in removed:
        if not _is_service_secret(name, allowed):
            continue  # only credentials are remembered for blanking in memory
        value = env[name]
        if value:
            secrets.add(value)
        secrets.update(part.strip() for part in value.split(",") if part.strip())  # NOTEBOOK_API_KEY=a,b
    for name in removed:
        del env[name]
    if environ is None and secrets:
        _blank_secrets_in_loaded_modules(secrets)
    return removed


def _blank_secrets_in_loaded_modules(secrets: set) -> int:
    """Forget the service's credentials the app already copied into module globals.

    A forked child shares a copy of the whole app, so notebook code could read
    `API_KEYS` or a webhook secret from the app module. Only attributes whose
    name looks like a credential (KEY, SECRET, TOKEN, PASSWORD, CREDENTIAL) and
    whose value is, or is a short tuple/list/set/dict holding, one of
    `secrets` are replaced by an empty value -- in this child only, never in the
    service. Returns how many attributes were blanked. Best effort: it does
    not zero memory the interpreter may still hold, and it cannot protect
    against code that reaches the original process by other means."""
    import re
    import sys

    sensitive = re.compile(r"(KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL)", re.IGNORECASE)

    def holds(value: Any, depth: int = 0) -> bool:
        if isinstance(value, (str, bytes)):
            text = value.decode("utf-8", "replace") if isinstance(value, bytes) else value
            return text in secrets
        if depth < 2 and isinstance(value, (tuple, list, set, frozenset)):
            return any(holds(item, depth + 1) for item in value)
        if depth < 2 and isinstance(value, dict):
            return any(holds(item, depth + 1) for item in list(value.keys()) + list(value.values()))
        return False

    def empty(value: Any) -> Any:
        if isinstance(value, bytes):
            return b""
        if isinstance(value, str):
            return ""
        if isinstance(value, (list, set, dict)):
            value.clear()
            return value
        return type(value)()  # tuple / frozenset

    blanked = 0
    for module in list(sys.modules.values()):
        namespace = getattr(module, "__dict__", None)
        if not isinstance(namespace, dict):
            continue
        for attribute in [a for a in list(namespace) if isinstance(a, str) and sensitive.search(a)]:
            try:
                if holds(namespace[attribute]):
                    namespace[attribute] = empty(namespace[attribute])
                    blanked += 1
            except Exception:  # noqa: BLE001 - a hostile __eq__/__hash__ must not abort the scrub
                continue
    return blanked


def hide_service_secrets_in_proc_environ() -> list[str]:
    """Blank the service's credentials in this process's own initial
    environment block, which Linux exposes as /proc/<pid>/environ.

    Removing a variable from os.environ does not touch that block, so a child
    (or any same-user process) could still read the key from
    /proc/self/environ and from its parent's /proc/<ppid>/environ. The block
    is overwritten in place with NULs, keeping its length; os.environ is not
    changed (the app already holds its settings in memory). Returns the names
    blanked. A no-op where /proc is unavailable. Raises IsolatedExecutionError
    when a credential is still readable afterwards, so isolation fails closed.

    What this does NOT cover: values the app keeps in memory (a forked child
    shares a copy of them) -- see the isolated execution notes in the README.
    """
    import ctypes

    try:
        with open("/proc/self/stat", "rb") as handle:
            fields = handle.read().rsplit(b")", 1)[1].split()
        env_start, env_end = int(fields[47]), int(fields[48])  # stat fields 50 and 51
        # Read the block from our own memory: a non-dumpable process (see restrict_process_inspection)
        # cannot open /proc/self/environ, which then belongs to root.
        visible = ctypes.string_at(env_start, env_end - env_start) if env_end > env_start else b""
    except (OSError, ValueError, IndexError):
        return []
    if env_end <= env_start or env_end - env_start != len(visible):
        return []

    blanked = []
    offset = 0
    for entry in visible.split(b"\0"):
        name, _, value = entry.partition(b"=")
        if value and _is_hidden_env(name.decode("utf-8", "replace"), os.environ):
            ctypes.memset(env_start + offset, 0, len(entry))
            blanked.append(name.decode("utf-8", "replace"))
        offset += len(entry) + 1
    if blanked:
        remaining = ctypes.string_at(env_start, env_end - env_start)
        for entry in remaining.split(b"\0"):
            name, _, value = entry.partition(b"=")
            if value and _is_hidden_env(name.decode("utf-8", "replace"), os.environ):
                raise IsolatedExecutionError(
                    "could not hide the service credentials from /proc/self/environ; refusing to run isolated code"
                )
    return blanked


def restrict_process_inspection() -> bool:
    """Make this process non-dumpable (prctl PR_SET_DUMPABLE=0) so that same-user processes,
    notebook children included, cannot open its /proc/<pid>/mem or attach to it with ptrace.

    Scrubbing environment variables does not stop a forked child from reading the service's
    memory (API keys, audit key); /proc/<ppid>/mem is readable by the same user unless the parent
    is non-dumpable. The flag is inherited by forked children. Returns True once the flag is
    verified, False where the platform has no such control (not Linux). Raises
    IsolatedExecutionError on Linux when the flag cannot be set, so isolation fails closed."""
    import ctypes
    import sys

    if not sys.platform.startswith("linux"):
        return False
    pr_set_dumpable, pr_get_dumpable = 4, 3
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        failed = libc.prctl(pr_set_dumpable, 0, 0, 0, 0) != 0 or libc.prctl(pr_get_dumpable, 0, 0, 0, 0) != 0
    except (OSError, AttributeError):
        failed = True
    if failed:
        raise IsolatedExecutionError("could not make the service non-dumpable; refusing to run isolated code")
    return True


_LANDLOCK_DIR_RIGHTS = 0x1FFF  # every ABI-1 filesystem right (execute, read, write, remove, make-*)
_LANDLOCK_FILE_RIGHTS = 0x7     # execute, write file, read file: all a file rule may carry
_HIDDEN: list[str] | None = None  # set in a child once its Landlock ruleset is enforced
_SIDECARS = ("", "-wal", "-shm", "-journal")


def default_compile_slot_dir(environ: Any = None) -> str:
    """Where compile slots live when NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_DIR is unset: beside the governance
    database, in the service's own data directory. (Not the system temp directory: hiding a folder there would
    stop notebooks creating their own temporary files.)"""
    env = os.environ if environ is None else environ
    database = env.get("NOTEBOOK2API_GOVERNANCE_DATABASE_PATH") or "data/notebook2api.db"
    return os.path.join(os.path.dirname(os.path.abspath(database)), "compile-slots")


def _service_paths(env: Any) -> tuple[str, list[str], str]:
    """(keys database, shared rate-limit databases, compile-slot directory) as configured or defaulted."""
    database = env.get("NOTEBOOK2API_GOVERNANCE_DATABASE_PATH") or "data/notebook2api.db"
    keys_db = env.get("NOTEBOOK_API_DASHBOARD_KEYS_DB", "").strip() or os.path.join(
        os.path.dirname(database) or ".", "dashboard_keys.db")
    rate_db = env.get("NOTEBOOK_API_DASHBOARD_RATE_LIMIT_DB", "").strip()
    slots = env.get("NOTEBOOK_API_DASHBOARD_COMPILE_SLOT_DIR", "").strip() or default_compile_slot_dir(env)
    # The default slot directory is hidden too, so notebook code cannot forge or hold compile slots.
    return keys_db, [rate_db] if rate_db else [], slots


def _beyond_reach(path: str) -> bool:
    """True when this identity may not even look at ``path`` (a directory it cannot enter): the path is already hidden
    from it by ordinary permissions, which is the situation of a dropped child under the server's owner-only stores."""
    try:
        os.lstat(path)
    except PermissionError:
        return True
    except OSError:
        pass
    return False


def reserve_service_paths(environ: Any = None) -> list[str]:
    """Create, with owner-only permissions, the service-owned stores that do not exist yet.

    Landlock can only hide a path that exists when the child starts: a store created later (the first
    key, the first rate-limited request) would sit in a directory the child is allowed to use, and could
    be read or replaced. Reserving an empty database (a valid empty SQLite file) or directory first puts
    it, and the siblings its sidecars will become, behind the ruleset. Only done when hiding is requested.
    Returns the paths created."""
    env = os.environ if environ is None else environ
    if not (_truthy(env, "NOTEBOOK_API_ISOLATE_HIDE_STORAGE") or _truthy(env, "NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN")):
        return []
    keys_db, rate_dbs, slots = _service_paths(env)
    created = []
    for path in [keys_db, *rate_dbs]:
        real = os.path.realpath(path)
        if os.path.lexists(real) or _beyond_reach(real):
            continue
        try:
            os.makedirs(os.path.dirname(real), mode=0o700, exist_ok=True)
            try:
                os.close(os.open(real, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
                created.append(real)
            except FileExistsError:
                if not os.path.exists(real):  # lost a race to another process that created it: fine
                    raise
        except OSError as exc:
            if _truthy(env, "NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN"):
                raise IsolatedExecutionError(f"cannot reserve {path} to hide it from isolated code: {exc.strerror}") from None
            _log_safely("warning", "isolated_execution reserve_failed path=%s reason=%s", path, exc.strerror)
    real = os.path.realpath(slots) if slots else ""
    if real and not os.path.isdir(real) and not _beyond_reach(real):
        try:
            os.makedirs(real, mode=0o700, exist_ok=True)
            created.append(real)
        except OSError as exc:
            if _truthy(env, "NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN"):
                raise IsolatedExecutionError(f"cannot reserve {slots} to hide it from isolated code: {exc.strerror}") from None
            _log_safely("warning", "isolated_execution reserve_failed path=%s reason=%s", slots, exc.strerror)
    return created


def protected_paths(environ: Any = None) -> list[str]:
    """Absolute, existing paths a notebook child must not reach: the governance audit database
    (and its SQLite sidecars), every path in NOTEBOOK_API_ISOLATE_HIDE_PATHS (os.pathsep
    separated) and, with NOTEBOOK_API_ISOLATE_HIDE_STORAGE=1, the dashboard's notebook storage
    directories."""
    env = os.environ if environ is None else environ
    raw = [p for p in env.get("NOTEBOOK_API_ISOLATE_HIDE_PATHS", "").split(os.pathsep) if p.strip()]
    database = env.get("NOTEBOOK2API_GOVERNANCE_DATABASE_PATH") or "data/notebook2api.db"
    raw += [database + suffix for suffix in _SIDECARS]
    # Other service-owned state: the dashboard key store (it may sit in any directory), the shared
    # rate-limit database, the configured key file and the compile-slot directory. Only paths that
    # exist when the child starts can be hidden.
    keys_db = env.get("NOTEBOOK_API_DASHBOARD_KEYS_DB", "").strip() or os.path.join(
        os.path.dirname(database) or ".", "dashboard_keys.db")
    raw += [keys_db + suffix for suffix in _SIDECARS]
    rate_db = env.get("NOTEBOOK_API_DASHBOARD_RATE_LIMIT_DB", "").strip()
    if rate_db:
        raw += [rate_db + suffix for suffix in _SIDECARS]
    if env.get("NOTEBOOK_API_DASHBOARD_KEYS_FILE", "").strip():
        raw.append(env["NOTEBOOK_API_DASHBOARD_KEYS_FILE"].strip())
    if _service_paths(env)[2]:
        raw.append(_service_paths(env)[2])
    if env.get("NOTEBOOK_API_ISOLATE_HIDE_STORAGE", "").strip().lower() in {"1", "true", "yes"}:
        raw += [env[n] for n in ("NOTEBOOK_API_UPLOAD_DIR", "NOTEBOOK_API_GENERATED_DIR",
                                 "NOTEBOOK_API_GENERATED_APPS_DIR") if env.get(n)]
    found = []
    for path in raw:
        real = os.path.realpath(path)
        if os.path.exists(real) and real not in found:
            found.append(real)
    return found


class _ListedRules(list):
    """The rules `_landlock_rules` made, and which of their paths it found by listing a folder (`listed`): one of those can be
    removed by another process before its rule is installed, which a rule that only grants access does not need."""

    listed: frozenset[str] = frozenset()


def _landlock_rules(protected: Sequence[str], root: str = os.sep, dir_rights: int = _LANDLOCK_DIR_RIGHTS,
                    file_rights: int = _LANDLOCK_FILE_RIGHTS) -> list[tuple[str, int]]:
    """(path, rights) rules that together allow everything under `root` (the whole filesystem by default)
    except `protected`: walk down each protected path's ancestors, allowing every sibling that leads
    nowhere protected."""
    rules = _ListedRules()
    found: set[str] = set()

    def walk(directory: str) -> None:
        try:
            entries = list(os.scandir(directory))
        except OSError:
            return
        for entry in entries:
            path = entry.path
            if entry.is_symlink() or path in protected:
                continue  # a symlink resolves to its target, which is judged on its own
            if any(p.startswith(path + os.sep) for p in protected):
                walk(path)
            elif entry.is_dir(follow_symlinks=False):
                rules.append((path, dir_rights))
                found.add(path)
            else:
                rules.append((path, file_rights))
                found.add(path)

    if root in protected:
        return rules
    if any(p.startswith(root.rstrip(os.sep) + os.sep) for p in protected):
        walk(root)
    elif os.path.isdir(root):
        rules.append((root, dir_rights))
    else:
        rules.append((root, file_rights))
    rules.listed = frozenset(found)
    return rules


# Defaults a generated application compiles in for the network settings (backend/generator/security_profile.py);
# the dashboard leaves it empty. An environment variable always wins over them.
_NETWORK_DEFAULTS: dict = {}


def _network_flag(env: Any, name: str) -> bool:
    """A network-isolation setting: the environment's value, else the compiled-in default of the application."""
    if name in env:
        return _truthy(env, name)
    return str(_NETWORK_DEFAULTS.get(name, "")).strip().lower() in {"1", "true", "yes", "on"}


def _truthy(env: Any, name: str) -> bool:
    return env.get(name, "").strip().lower() in {"1", "true", "yes"}


def landlock_available() -> bool:
    """True when this kernel and runtime accept the Landlock syscalls (a seccomp profile can block them)."""
    import ctypes
    import sys

    if not sys.platform.startswith("linux"):
        return False
    try:
        return ctypes.CDLL(None, use_errno=True).syscall(444, None, 0, 1) >= 1
    except (OSError, AttributeError):
        return False


def isolation_status(environ: Any = None) -> dict:
    """What storage hiding this process can really enforce, for /api/health and startup checks.
    state: "enforced" (configured and Landlock works), "unavailable" (configured but this host cannot
    enforce it) or "disabled" (not configured)."""
    env = os.environ if environ is None else environ
    configured = _truthy(env, "NOTEBOOK_API_ISOLATE_HIDE_STORAGE")
    available = landlock_available()
    state = "disabled" if not configured else ("enforced" if available else "unavailable")
    return {"state": state, "storage_hiding_configured": configured, "landlock_available": available,
            "hiding_required": _truthy(env, "NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN")}


def check_isolation_for_startup(environ: Any = None) -> dict:
    """isolation_status(), raising IsolatedExecutionError when hiding is required but cannot be enforced."""
    status = isolation_status(environ)
    net = network_status(environ)
    if net["required"] and net["state"] != "enforced":
        raise IsolatedExecutionError(
            f"NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK is set but network blocking is {net['state']} on this host "
            "(seccomp missing, blocked by the container runtime, or an unsupported architecture).")
    if net["required"]:
        proof = verify_network_isolation(environ)
        if proof["state"] != "verified":
            raise IsolatedExecutionError(
                "NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK is set but the probe could not prove network blocking "
                f"({proof.get('detail', proof['state'])}).")
    if _network_flag(os.environ if environ is None else environ, "NOTEBOOK_API_ISOLATE_REQUIRE_SIGNAL_ISOLATION"):
        proof = signal_isolation_status(environ)
        if proof["state"] != "verified":
            raise IsolatedExecutionError("NOTEBOOK_API_ISOLATE_REQUIRE_SIGNAL_ISOLATION is set but the probe could not prove signal "
                                         f"isolation ({proof.get('detail', proof['state'])}).")
    if _network_flag(os.environ if environ is None else environ, "NOTEBOOK_API_ISOLATE_REQUIRE_RESTRICTED_READS"):
        fs = filesystem_restriction_status(environ)
        if not fs["verified"]:
            raise IsolatedExecutionError(
                "NOTEBOOK_API_ISOLATE_REQUIRE_RESTRICTED_READS is set but notebook reads are not restricted "
                f"({fs['state']}: {fs.get('detail', 'NOTEBOOK_API_ISOLATE_RESTRICT_READS is off' if fs['state'] == 'disabled' else 'no detail')}). "
                "Run where Landlock is available, or set NOTEBOOK_API_ISOLATE_REQUIRE_RESTRICTED_READS=0 to accept running unconfined.")
    if _network_flag(os.environ if environ is None else environ, "NOTEBOOK_API_ISOLATE_REQUIRE_UNPRIVILEGED_CHILD"):
        identity = child_identity_status(environ)
        if not identity["verified"]:
            raise IsolatedExecutionError(
                "NOTEBOOK_API_ISOLATE_REQUIRE_UNPRIVILEGED_CHILD is set but a notebook call would not run unprivileged "
                f"(identity {identity['state']}, capabilities {identity.get('child_capabilities')}, {identity.get('detail', 'no detail')}).")
    if status["hiding_required"] and status["state"] != "enforced":
        raise IsolatedExecutionError(
            f"NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN is set but storage hiding is {status['state']} on this host "
            "(Landlock missing or blocked by the container's seccomp profile). Run on a kernel/runtime that allows it, "
            "or set NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN=0 to accept running without the protection.")
    return status


def hide_protected_paths(environ: Any = None) -> list[str]:
    """Deny this process every access to the service's audit database (and other configured
    paths) with a Landlock ruleset; irreversible for the process and its children. Returns the
    paths hidden ([] when none exist). On Linux without Landlock it raises IsolatedExecutionError
    -- isolation fails closed -- when NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN=1; otherwise (and on other
    platforms) it logs a warning that nothing is hidden and returns []. Setting no-new-privileges is part of the contract."""
    import ctypes
    import struct
    import sys

    global _HIDDEN
    env = os.environ if environ is None else environ
    if _HIDDEN is not None and environ is None:
        return _HIDDEN  # already enforced in this process; a second ruleset would see nothing to allow
    reserve_service_paths(env)
    protected = protected_paths(env)
    if not protected:
        return []
    required = env.get("NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN", "").strip().lower() in {"1", "true", "yes"}
    if not sys.platform.startswith("linux"):
        if required:
            raise IsolatedExecutionError("NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN is set but this platform cannot hide paths")
        _log_safely("warning", "isolated_execution storage_not_hidden reason=unsupported_platform")
        return []
    libc = ctypes.CDLL(None, use_errno=True)
    machine_syscalls = {"x86_64": (444, 445, 446), "aarch64": (444, 445, 446)}
    import platform
    numbers = machine_syscalls.get(platform.machine(), (444, 445, 446))

    def fail(reason: str):
        if required:
            raise IsolatedExecutionError(
                f"cannot hide the service storage from isolated code ({reason}) and "
                "NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN is set")
        # Not enforceable here (old kernel, container runtime that blocks Landlock): keep running, but
        # say so on every start so the mode is never mistaken for a protected one.
        _log_safely("warning", "isolated_execution storage_not_hidden reason=%s", reason.replace(" ", "_"))
        return []

    if libc.syscall(numbers[0], None, 0, 1) < 1:  # LANDLOCK_CREATE_RULESET_VERSION
        return fail("Landlock is not available in this kernel")
    attr = struct.pack("Q", _LANDLOCK_DIR_RIGHTS)
    ruleset = libc.syscall(numbers[0], attr, len(attr), 0)
    if ruleset < 0:
        return fail("Landlock ruleset could not be created")
    failed: list[str] = []
    installed = 0
    try:
        # Another isolated call's private folder (n2a-*) listed a moment ago can be gone by the time its rule is
        # installed: those calls remove their folders as they end, at any moment. A rule only grants access, so a
        # folder that no longer exists needs none and is skipped, which can only grant less. Any other path that
        # cannot be opened still stops the ruleset.
        rules = _landlock_rules(protected)
        listed: frozenset[str] = getattr(rules, "listed", frozenset())
        for path, rights in rules:
            try:
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC | os.O_NOFOLLOW)
            except FileNotFoundError as exc:
                if (os.path.basename(path.rstrip(os.sep)).startswith("n2a-")
                        or os.path.dirname(path.rstrip(os.sep)) in ("/tmp", "/var/tmp")
                        or (path in listed and not os.path.lexists(path))):
                    continue  # listed a moment ago and removed since by another process (and still gone): nothing left to hide
                failed.append(f"{path}: {exc.strerror}")
                continue
            except OSError as exc:
                failed.append(f"{path}: {exc.strerror}")
                continue
            try:
                rule = struct.pack("=Qi", rights, fd)  # packed landlock_path_beneath_attr
                if libc.syscall(numbers[1], ruleset, 1, rule, 0) != 0:  # LANDLOCK_RULE_PATH_BENEATH
                    failed.append(f"{path}: {os.strerror(ctypes.get_errno())}")
                else:
                    installed += 1
            finally:
                os.close(fd)
        if failed:
            # Nothing is enforced yet, so a partial ruleset is never applied: either refuse to go on
            # (required) or run, loudly, with nothing hidden.
            return fail(f"{len(failed)} of {len(failed) + installed} Landlock rules could not be installed, first: {failed[0]}")
        if libc.prctl(38, 1, 0, 0, 0) != 0 or libc.syscall(numbers[2], ruleset, 0) != 0:  # NO_NEW_PRIVS
            return fail("the ruleset could not be enforced")
    finally:
        os.close(ruleset)
    # Trust the kernel's answer, not the return codes: every protected path must now refuse to open.
    leaked = []
    for path in protected:
        try:
            os.close(os.open(path, os.O_RDONLY))
            leaked.append(path)
        except OSError:
            pass
    if leaked:
        # The ruleset is already enforced and cannot be undone: the process must not run notebook code.
        if required:
            raise IsolatedExecutionError(f"Landlock is enforced but {leaked[0]} is still readable; refusing to run isolated code")
        _log_safely("warning", "isolated_execution storage_not_hidden reason=still_readable path_count=%d", len(leaked))
        protected = [p for p in protected if p not in leaked]
    if environ is None:
        _HIDDEN = protected
    return protected


_READ_DIR_RIGHTS = 0xD   # execute, read file, read directory
_READ_FILE_RIGHTS = 0x5  # execute, read file
_RESTRICTED: list[str] | None = None
_SYSTEM_READ_PATHS = ("/usr", "/lib", "/lib32", "/lib64", "/bin", "/sbin", "/proc", "/sys/devices/system/cpu", "/sys/fs/cgroup",
                      "/etc/ld.so.cache", "/etc/ld.so.conf", "/etc/ld.so.conf.d", "/etc/localtime", "/etc/timezone",
                      "/etc/os-release", "/etc/ssl", "/etc/pki", "/etc/ca-certificates", "/etc/mime.types", "/etc/alternatives")
_SYSTEM_WRITE_FILES = ("/dev/null", "/dev/zero", "/dev/full", "/dev/urandom", "/dev/random", "/dev/tty")


def readable_roots(environ: Any = None) -> tuple[list[str], list[str]]:
    """(read-only roots, read-write roots) a restricted child may use: the Python installation and every
    import path, the system libraries, the working directory, the temporary directories, plus
    NOTEBOOK_API_ISOLATE_READ_ALLOW / NOTEBOOK_API_ISOLATE_WRITE_ALLOW (os.pathsep separated). Existing paths only."""
    import sys
    import sysconfig
    import tempfile

    env = os.environ if environ is None else environ
    split = lambda name: [p for p in (env[name] if name in env else str(_NETWORK_DEFAULTS.get(name, ""))).split(os.pathsep) if p.strip()]  # noqa: E731
    read = list(_SYSTEM_READ_PATHS) + [sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix, os.path.dirname(sys.executable)]
    read += [p for p in sys.path if p] + [sysconfig.get_paths().get(k, "") for k in ("stdlib", "platstdlib", "purelib", "platlib")]
    confine = split("NOTEBOOK_API_ISOLATE_CONFINE_TO")  # a plugin policy's allowed_paths: the only readable/writable data
    cwd = os.path.realpath(os.getcwd())
    if cwd != os.sep and not confine:
        read.append(cwd)
    if confine:
        write = list(_SYSTEM_WRITE_FILES) + confine  # no temporary directories: they would let the plugin reach data outside its policy
    else:
        read += split("NOTEBOOK_API_ISOLATE_READ_ALLOW")
        # The compile-time import probe writes only to its own scratch directory (TMPDIR, set before this runs): with
        # every temp root writable, a notebook compiled from a folder under /tmp could write beside itself and pass,
        # then fail where the app really runs (a read-only /app).
        scratch_only = env.get("NOTEBOOK_API_ISOLATE_SCRATCH_ONLY") == "1"
        temp_roots = ["/dev/shm"] if scratch_only else ["/tmp", "/var/tmp", "/dev/shm"]
        if scratch_only:  # still readable: the app being probed (and its %run notebooks) may itself be compiled under /tmp
            read += ["/tmp", "/var/tmp"]
        try:
            scratch = tempfile.gettempdir()
        except OSError:  # no writable temp folder at all (a read-only image whose /tmp is closed to this child)
            scratch = ""
        if scratch_only and os.path.realpath(scratch) in ("/tmp", "/var/tmp"):  # no scratch directory of its own: a
            scratch = ""  # temp root here would undo the whole restriction (dashboard probes inherit TMPDIR=/tmp)
        write = [scratch] + temp_roots + list(_SYSTEM_WRITE_FILES) + split("NOTEBOOK_API_ISOLATE_WRITE_ALLOW")

    def existing(paths: list[str]) -> list[str]:
        out: list[str] = []
        for path in paths:
            real = os.path.realpath(path) if path else ""
            if real and real != os.sep and os.path.exists(real) and real not in out:
                out.append(real)
        return out

    writable = existing(write)
    return [p for p in existing(read) if p not in writable], writable


def restrict_filesystem(environ: Any = None) -> list[str]:
    """Deny this process every filesystem access outside an allow-list (see readable_roots), by stacking a
    second Landlock ruleset: reads of /etc/passwd, host credentials and other users' files fail, and so does
    writing anywhere except the temporary directories and NOTEBOOK_API_ISOLATE_WRITE_ALLOW. Enabled by
    NOTEBOOK_API_ISOLATE_RESTRICT_READS (on in generated applications). Irreversible for the process and its
    children. Returns the allowed roots ([] when disabled or not enforceable). Without Landlock it raises
    IsolatedExecutionError when NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN=1 and otherwise logs a warning."""
    import ctypes
    import platform
    import struct
    import sys

    global _RESTRICTED
    env = os.environ if environ is None else environ
    if not _network_flag(env, "NOTEBOOK_API_ISOLATE_RESTRICT_READS"):
        return []
    if _RESTRICTED is not None and environ is None:
        return _RESTRICTED
    required = _truthy(env, "NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN") or _network_flag(env, "NOTEBOOK_API_ISOLATE_REQUIRE_RESTRICTED_READS")

    def fail(reason: str) -> list[str]:
        if required:
            raise IsolatedExecutionError(f"cannot restrict the notebook's filesystem access ({reason}) and "
                                         "NOTEBOOK_API_ISOLATE_REQUIRE_HIDDEN or NOTEBOOK_API_ISOLATE_REQUIRE_RESTRICTED_READS is set")
        _log_safely("warning", "isolated_execution filesystem_not_restricted reason=%s", reason.replace(" ", "_"))
        return []

    if not sys.platform.startswith("linux"):
        return fail("unsupported platform")
    libc = ctypes.CDLL(None, use_errno=True)
    numbers = (444, 445, 446)
    if platform.machine() not in ("x86_64", "aarch64") or libc.syscall(numbers[0], None, 0, 1) < 1:
        return fail("Landlock is not available in this kernel")
    read_roots, write_roots = readable_roots(env)
    # The service's own stores stay hidden by the ruleset hide_protected_paths() already enforced; rulesets
    # stack (a path must pass both), so no exclusions are needed here and new files can be created in any
    # writable directory, even one that contains a hidden store.
    rules: list[tuple[str, int]] = []
    for root in read_roots:
        rules += _landlock_rules([], root, _READ_DIR_RIGHTS, _READ_FILE_RIGHTS)
    for root in write_roots:
        rules += _landlock_rules([], root)
    attr = struct.pack("Q", _LANDLOCK_DIR_RIGHTS)
    ruleset = libc.syscall(numbers[0], attr, len(attr), 0)
    if ruleset < 0:
        return fail("Landlock ruleset could not be created")
    try:
        for path, rights in rules:
            try:
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC | os.O_NOFOLLOW)
            except OSError:
                continue  # vanished or unreadable: it stays denied
            try:
                if libc.syscall(numbers[1], ruleset, 1, struct.pack("=Qi", rights, fd), 0) != 0:
                    return fail(f"{path}: {os.strerror(ctypes.get_errno())}")
            finally:
                os.close(fd)
        if libc.prctl(38, 1, 0, 0, 0) != 0 or libc.syscall(numbers[2], ruleset, 0) != 0:
            return fail("the ruleset could not be enforced")
    finally:
        os.close(ruleset)
    for probe in ("/etc/passwd", "/etc/shadow"):  # trust the kernel's answer, not the return codes
        if os.path.exists(probe) and probe not in read_roots + write_roots:
            try:
                os.close(os.open(probe, os.O_RDONLY))
            except OSError:
                continue
            if required:
                raise IsolatedExecutionError(f"Landlock is enforced but {probe} is still readable; refusing to run isolated code")
            _log_safely("warning", "isolated_execution filesystem_not_restricted reason=still_readable")
            return []
    allowed = read_roots + write_roots
    if environ is None:
        _RESTRICTED = allowed
    return allowed


def _apply_memory_limit(limit_mb: float) -> None:
    """Cap the child's address space (RLIMIT_AS) before any notebook code runs.

    POSIX only; the OS refuses allocations beyond the cap, so the child gets a
    MemoryError instead of growing unbounded. The cap covers the whole address
    space inherited from the parent, so pick a value above the app's baseline.
    Some platforms (notably macOS) do not enforce RLIMIT_AS.
    """
    import resource

    limit = int(limit_mb * 1024 * 1024)
    _, hard = resource.getrlimit(resource.RLIMIT_AS)
    if hard != resource.RLIM_INFINITY:
        limit = min(limit, hard)
    # hard limit lowered too: unprivileged code cannot raise a cap it was started with
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))


# Defaults a generated application compiles in for limits it applies when the environment does not set them.
_LIMIT_DEFAULTS: dict = {}


def _limit_value(name: str) -> float:
    raw = os.environ.get(name)
    if raw is None:
        raw = _LIMIT_DEFAULTS.get(name, "")
    try:
        return float(raw or 0)
    except (TypeError, ValueError):
        return 0.0


def _current_address_space_mb() -> float | None:
    """The address space this process occupies now (what a forked child inherits), in MB; None when unknown."""
    try:
        with open("/proc/self/statm", encoding="ascii") as handle:
            pages = int(handle.read().split()[0])
        return pages * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024)
    except (OSError, ValueError, IndexError, AttributeError):
        return None


_MALLOC_ARENAS = 4
_THREAD_STACK_MB = 16  # per CPU: a thread's 8 MB stack, with room for a second thread per core


def _limit_malloc_arenas(count: int) -> bool:
    """Cap glibc's malloc arenas (M_ARENA_MAX) for this process, so threads share them instead of each reserving 64 MB
    of address space. False where mallopt is not available (musl, macOS)."""
    try:
        import ctypes

        return bool(ctypes.CDLL(None).mallopt(-8, count))  # M_ARENA_MAX
    except (OSError, AttributeError):
        return False


def _apply_memory_headroom(headroom_mb: float) -> bool:
    """Cap the child's address space at what it inherited plus `headroom_mb`. Unlike an absolute limit this stays valid
    however large the application already is (an absolute 1 GB cap would refuse every call of an app that imports numpy
    or torch before it forks). Returns False where the address space cannot be measured or capped."""
    baseline = _current_address_space_mb()
    if baseline is None:
        return False
    # Address space is not memory in use: every thread reserves a stack (8 MB) and, for malloc, an arena (64 MB) the
    # moment it starts, and glibc allows eight arenas per CPU (1 GB of address space on two CPUs, 4 GB on eight), so a
    # library that starts a thread per core (CatBoost, XGBoost, OpenMP, BLAS) needs address space in proportion to the
    # machine, not to its data; a CatBoost notebook hit "can't start new thread" or a failed allocation under the
    # default cap on a two-core laptop. So the child keeps at most four malloc arenas and the cap allows for them and
    # for a stack per CPU. The resident-memory watchdog (rss_headroom_mb) is unaffected, so what a call may actually
    # use stays the configured headroom.
    allowance = 0
    if headroom_mb > 0:
        _limit_malloc_arenas(_MALLOC_ARENAS)
        allowance = _MALLOC_ARENAS * 64 + _THREAD_STACK_MB * (os.cpu_count() or 1)
    try:
        _apply_memory_limit(baseline + headroom_mb + allowance)
    except (ImportError, ValueError, OSError):
        return False
    return True


def _apply_cpu_limit(limit_seconds: float) -> None:
    """Cap the child's CPU time (RLIMIT_CPU), not wall-clock time.

    Exceeding the soft limit delivers SIGXCPU, which terminates the child; the
    hard limit one second later is a SIGKILL backstop. POSIX only (idle or
    blocked time does not count; use ``timeout`` for wall-clock limits).
    """
    import math
    import resource

    soft = max(1, math.ceil(limit_seconds))
    _, hard = resource.getrlimit(resource.RLIMIT_CPU)
    new_hard = soft + 1 if hard == resource.RLIM_INFINITY else min(hard, soft + 1)  # not raisable by the notebook
    resource.setrlimit(resource.RLIMIT_CPU, (min(soft, new_hard), new_hard))


# --- network isolation -------------------------------------------------------------------------------
# A seccomp-bpf filter, installed in the isolated child before any notebook code runs, makes socket() fail for
# every address family (so no listener or connection, abstract UNIX sockets included, can be created) and
# socketpair() fail for every family except AF_UNIX (anonymous local IPC), and blocks io_uring (which can open sockets).
# It is enforced by the kernel below Python, so no import trick, ctypes call or subprocess can undo it:
# the filter is inherited by everything the notebook starts. Filtering is by architecture, so only x86_64
# and aarch64 are supported; elsewhere the "required" setting refuses to run isolated code.
_SECCOMP_ARCH = {"x86_64": (0xC000003E, 41, 53), "aarch64": (0xC00000B7, 198, 199)}  # audit arch, socket, socketpair
_IO_URING_SETUP = 425
_AF_UNIX = 1
_SECCOMP_RET_ALLOW = 0x7FFF0000
_SECCOMP_RET_ERRNO_EPERM = 0x00050000 | 1
_NETWORK_BLOCKED = False  # set in a child once its filter is installed


def _seccomp_program(arch: str) -> bytes:
    """The classic-BPF program for `arch`, packed as struct sock_filter[]."""
    audit_arch, nr_socket, nr_socketpair = _SECCOMP_ARCH[arch]
    LD, JEQ, JGE, RET = 0x20, 0x15, 0x35, 0x06
    # (opcode, jump-if-true label, jump-if-false label, k); a string is a label, None falls through
    code = [
        (LD, None, None, 4),                      # arch
        (JEQ, None, "deny", audit_arch),
        (LD, None, None, 0),                      # syscall number
        (JGE, "deny", None, 0x40000000),          # x32 ABI on x86_64
        (JEQ, "deny", None, _IO_URING_SETUP),
        (JEQ, "deny", None, nr_socket),            # no new socket of any family, UNIX-domain included
        (JEQ, "family", None, nr_socketpair),
        (RET, None, None, _SECCOMP_RET_ALLOW),
        ("family", LD, None, None, 16),           # first argument: the address family
        (JEQ, "allow", "deny", _AF_UNIX),
        ("deny", RET, None, None, _SECCOMP_RET_ERRNO_EPERM),
        ("allow", RET, None, None, _SECCOMP_RET_ALLOW),
    ]
    return _assemble_bpf(code)


def _assemble_bpf(code: list) -> bytes:
    """Resolve the labels of `code` ((label,) opcode, jump-if-true, jump-if-false, k) and pack struct sock_filter[]."""
    import struct

    labels: dict[Any, int] = {}
    rows: list[tuple] = []
    for entry in code:
        if isinstance(entry[0], str):
            labels[entry[0]] = len(rows)
            entry = entry[1:]
        rows.append(entry)
    out = b""
    for index, (op, jt, jf, k) in enumerate(rows):
        out += struct.pack("=HBBI", op, 0 if jt is None else labels[jt] - index - 1, 0 if jf is None else labels[jf] - index - 1, k)
    return out


def network_status(environ: Any = None) -> dict:
    """What network isolation this process can enforce on isolated code, for /api/health and startup checks.
    state: "enforced" (blocking is available and not opted out), "allowed" (explicitly opted out with
    NOTEBOOK_API_ISOLATE_ALLOW_NETWORK=1) or "unavailable" (this host cannot install the filter)."""
    import platform

    env = os.environ if environ is None else environ
    allowed = _network_flag(env, "NOTEBOOK_API_ISOLATE_ALLOW_NETWORK")
    available = False
    if sys.platform.startswith("linux") and platform.machine() in _SECCOMP_ARCH:
        try:
            import ctypes

            available = ctypes.CDLL(None, use_errno=True).prctl(21, 0, 0, 0, 0) >= 0  # PR_GET_SECCOMP
        except (OSError, AttributeError):
            available = False
    state = "allowed" if allowed else ("enforced" if available else "unavailable")
    return {"state": state, "seccomp_available": available, "required": _network_flag(env, "NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK")}


def block_network(environ: Any = None) -> bool:
    """Irreversibly deny this process (and everything it starts) every socket except AF_UNIX. Returns True when
    the filter is installed, False when the deployment opted out or it could not be (a warning is logged).
    With NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK=1 a filter that cannot be installed raises IsolatedExecutionError,
    so no notebook code runs unconfined."""
    global _NETWORK_BLOCKED
    import ctypes
    import platform
    import struct

    env = os.environ if environ is None else environ
    required = _network_flag(env, "NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK")
    if _network_flag(env, "NOTEBOOK_API_ISOLATE_ALLOW_NETWORK"):
        if required:
            raise IsolatedExecutionError("NOTEBOOK_API_ISOLATE_ALLOW_NETWORK conflicts with NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK")
        _log_safely("warning", "isolated_execution network_allowed reason=explicit_opt_out")
        return False
    if _NETWORK_BLOCKED and environ is None:
        return True

    def fail(reason: str) -> bool:
        if required:
            raise IsolatedExecutionError(f"cannot block network access for isolated code ({reason}) and "
                                         "NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK is set")
        _log_safely("warning", "isolated_execution network_not_blocked reason=%s", reason.replace(" ", "_"))
        return False

    machine = platform.machine()
    if not sys.platform.startswith("linux") or machine not in _SECCOMP_ARCH:
        return fail("seccomp filtering is unsupported on this platform")
    program = _seccomp_program(machine)
    buffer = ctypes.create_string_buffer(program, len(program))
    fprog = struct.pack("=HxxxxxxQ", len(program) // 8, ctypes.addressof(buffer))  # struct sock_fprog
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
        return fail("no_new_privs could not be set")
    if libc.prctl(22, 2, ctypes.c_char_p(fprog), 0, 0) != 0:  # PR_SET_SECCOMP, SECCOMP_MODE_FILTER
        return fail(f"the seccomp filter was refused: {os.strerror(ctypes.get_errno())}")
    # Trust the kernel, not the return code: an internet socket must now be refused.
    import socket

    try:
        socket.socket(socket.AF_INET, socket.SOCK_STREAM).close()
    except OSError:
        if environ is None:
            _NETWORK_BLOCKED = True
        return True
    raise IsolatedExecutionError("the seccomp filter is installed but internet sockets still open; refusing to run isolated code")


# --- signal isolation --------------------------------------------------------------------------------
# Notebook code runs with the server's own identity (or one shared by every call), so by default it could kill() the
# server or a concurrent call. Before any notebook code runs the child therefore enters its own PID namespace: the
# notebook runs as that namespace's init, no host process (the server included) is addressable by pid, and its
# subprocesses die with it. A user namespace with every capability dropped is used when a plain PID namespace is not
# allowed. Where namespaces are refused (a container's default seccomp profile), a seccomp filter denies signalling the
# server's pids, broadcasts and other process groups; that mode protects the server but not sibling calls, which only
# a per-call identity can. /ready reports what a probe proved, never what is configured.
_CLONE_NEWUSER, _CLONE_NEWPID = 0x10000000, 0x20000000
_SIGNAL_ARCH = {"x86_64": (0xC000003E, 62, 200, 234, 129, 297), "aarch64": (0xC00000B7, 129, 130, 131, 138, 240)}
_PIDFD_SEND_SIGNAL = 424
_IN_USER_NAMESPACE = False  # this process unshared a user namespace (RLIMIT_NPROC is then counted inside it)
_SIGNAL_MODE = "none"  # "namespace", "seccomp" or "none"; set in a child once its boundary exists
_SIGNAL_CACHE: dict = {}


def _signal_filter_program(arch: str, protected: Sequence[int], own_group: int) -> bytes:
    """Deny (EPERM): kill/tgkill/rt_sigqueueinfo/rt_tgsigqueueinfo aimed at a protected pid, kill() of every
    process (-1) or of any group but `own_group`, and tkill and pidfd_send_signal outright."""
    audit_arch, nr_kill, nr_tkill, nr_tgkill, nr_sigqueue, nr_tgsigqueue = _SIGNAL_ARCH[arch]
    LD, JEQ, JGE, RET = 0x20, 0x15, 0x35, 0x06
    code: list = [
        (LD, None, None, 4), (JEQ, None, "deny", audit_arch),
        (LD, None, None, 0), (JGE, "deny", None, 0x40000000),
        (JEQ, "deny", None, nr_tkill), (JEQ, "deny", None, _PIDFD_SEND_SIGNAL),
        (JEQ, "kill", None, nr_kill),
        (JEQ, "target", None, nr_tgkill), (JEQ, "target", None, nr_sigqueue), (JEQ, "target", None, nr_tgsigqueue),
        (RET, None, None, _SECCOMP_RET_ALLOW),
        ("kill", LD, None, None, 16),  # kill(pid, sig): the pid is the low half of the first argument
    ]
    code += [(JEQ, "deny", None, pid) for pid in protected]
    code += [(JGE, "neg", "allow", 0x80000000), ("neg", JEQ, "allow", "deny", (-own_group) & 0xFFFFFFFF),
             ("target", LD, None, None, 16)]
    code += [(JEQ, "deny", None, pid) for pid in protected]
    code += [(RET, None, None, _SECCOMP_RET_ALLOW),
             ("deny", RET, None, None, _SECCOMP_RET_ERRNO_EPERM), ("allow", RET, None, None, _SECCOMP_RET_ALLOW)]
    return _assemble_bpf(code)


def _install_seccomp(program: bytes) -> bool:
    import ctypes
    import struct

    buffer = ctypes.create_string_buffer(program, len(program))
    fprog = struct.pack("=HxxxxxxQ", len(program) // 8, ctypes.addressof(buffer))
    libc = ctypes.CDLL(None, use_errno=True)
    return libc.prctl(38, 1, 0, 0, 0) == 0 and libc.prctl(22, 2, ctypes.c_char_p(fprog), 0, 0) == 0


_SESSION_SYSCALLS = {"x86_64": (0xC000003E, 112, 109), "aarch64": (0xC00000B7, 157, 154)}  # audit arch, setsid, setpgid


def _deny_new_sessions() -> bool:
    """Make setsid() and setpgid() fail (EPERM) for this process and everything it starts. A process that leaves the call's
    process group could outlive the call's kill and keep running for the next call: stay in the group, and the kill
    reaches it. NOTEBOOK_API_ISOLATE_ALLOW_DETACHED_PROCESSES=1 opts out. False where the filter cannot be installed."""
    import platform

    if _network_flag(os.environ, "NOTEBOOK_API_ISOLATE_ALLOW_DETACHED_PROCESSES"):
        return False
    machine = platform.machine()
    if machine not in _SESSION_SYSCALLS:
        return False
    audit_arch, nr_setsid, nr_setpgid = _SESSION_SYSCALLS[machine]
    LD, JEQ, RET = 0x20, 0x15, 0x06
    program = _assemble_bpf([
        (LD, None, None, 4),
        (JEQ, None, "allow", audit_arch),
        (LD, None, None, 0),
        (JEQ, "deny", None, nr_setsid),
        (JEQ, "deny", None, nr_setpgid),
        (RET, None, None, _SECCOMP_RET_ALLOW),
        ("deny", RET, None, None, _SECCOMP_RET_ERRNO_EPERM),
        ("allow", RET, None, None, _SECCOMP_RET_ALLOW),
    ])
    return _install_seccomp(program)


def _write_proc(path: str, text: str) -> None:
    with open(path, "w") as fh:
        fh.write(text)


def _drop_all_capabilities() -> None:
    import ctypes
    import struct

    libc = ctypes.CDLL(None, use_errno=True)
    header = ctypes.create_string_buffer(struct.pack("=Ii", 0x20080522, 0), 8)  # capability version 3, this process
    data = ctypes.create_string_buffer(24)  # two zeroed 32-bit sets: nothing effective, permitted or inheritable
    if libc.capset(header, data) != 0:
        raise OSError(ctypes.get_errno(), "capset failed")


_USERNS_USABLE: bool | None = None


def _userns_usable() -> bool:
    """Whether an unprivileged user namespace can be set up here, found out once by a throwaway forked probe (a failed
    attempt half-way, such as a denied /proc/self/setgroups under AppArmor, cannot be undone in the real child, so the
    real attempt is only made when the probe succeeded). The answer is cached and inherited by forked children."""
    global _USERNS_USABLE
    if _USERNS_USABLE is not None:
        return _USERNS_USABLE
    import ctypes

    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            uid, gid = os.getuid(), os.getgid()
            if libc.unshare(_CLONE_NEWUSER | _CLONE_NEWPID) == 0:
                libc.prctl(4, 1, 0, 0, 0)
                _write_proc("/proc/self/setgroups", "deny")
                _write_proc("/proc/self/gid_map", f"{gid} {gid} 1")
                _write_proc("/proc/self/uid_map", f"{uid} {uid} 1")
                code = 0
        except Exception:  # noqa: BLE001 - any failure means "not usable"
            code = 1
        finally:
            os._exit(code)
    _, status = os.waitpid(pid, 0)
    _USERNS_USABLE = os.waitstatus_to_exitcode(status) == 0
    return _USERNS_USABLE


def _enter_pid_namespace() -> bool:
    """Move this process into a new PID namespace. True in the process that goes on to run notebook code (the
    namespace's init, a forked grandchild); the intermediate process never returns: it waits and exits with its status.
    False, with nothing changed, when the kernel or container refuses."""
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    uid, gid = os.getuid(), os.getgid()
    if libc.unshare(_CLONE_NEWPID) != 0:
        if not _userns_usable() or libc.unshare(_CLONE_NEWUSER | _CLONE_NEWPID) != 0:
            return False
        global _IN_USER_NAMESPACE
        _IN_USER_NAMESPACE = True
        previous = libc.prctl(3, 0, 0, 0, 0)  # PR_GET_DUMPABLE: a non-dumpable process cannot write its own id maps
        libc.prctl(4, 1, 0, 0, 0)
        try:
            _write_proc("/proc/self/setgroups", "deny")
            _write_proc("/proc/self/gid_map", f"{gid} {gid} 1")
            _write_proc("/proc/self/uid_map", f"{uid} {uid} 1")
            _drop_all_capabilities()
        except OSError as exc:
            raise IsolatedExecutionError(f"the signal-isolation user namespace could not be set up ({exc})") from exc
        finally:
            if previous in (0, 1, 2):
                libc.prctl(4, previous, 0, 0, 0)
    pid = os.fork()
    if pid:
        code = 1
        try:
            _, status = os.waitpid(pid, 0)
            code = os.waitstatus_to_exitcode(status)
            code = 128 - code if code < 0 else code
        finally:
            os._exit(code)
    libc.prctl(1, 9, 0, 0, 0)  # PR_SET_PDEATHSIG SIGKILL: the init dies with the intermediate process
    return True


def _parent_of(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return int(fh.read().rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return 0


def _signal_isolation_disabled(env: Any) -> bool:
    return str(env.get("NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION", "1")).strip().lower() in {"0", "false", "no", "off"}


def isolate_signals(environ: Any = None) -> str:
    """Establish the strongest signal boundary this host allows before notebook code runs; returns "namespace",
    "seccomp" or "none" (also stored in _SIGNAL_MODE). With NOTEBOOK_API_ISOLATE_REQUIRE_SIGNAL_ISOLATION set, "none"
    raises IsolatedExecutionError so no notebook code runs unconfined. NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION=0 opts out;
    "filter" skips the PID namespace (a call then sees real pids, which the filter alone cannot hide from sibling calls)."""
    global _SIGNAL_MODE
    import platform

    env = os.environ if environ is None else environ
    required = _network_flag(env, "NOTEBOOK_API_ISOLATE_REQUIRE_SIGNAL_ISOLATION")
    if _signal_isolation_disabled(env):
        if required:
            raise IsolatedExecutionError("NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION=0 conflicts with NOTEBOOK_API_ISOLATE_REQUIRE_SIGNAL_ISOLATION")
        return "none"
    mode = "none"
    machine = platform.machine()
    if sys.platform.startswith("linux") and hasattr(os, "fork"):
        parent = os.getppid()
        if str(env.get("NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION", "1")).strip().lower() != "filter" and _enter_pid_namespace():
            mode = "namespace"
        elif machine in _SIGNAL_ARCH:
            protected = sorted({p for p in (parent, _parent_of(parent), 1) if p > 0 and p != os.getpid()})
            if _install_seccomp(_signal_filter_program(machine, protected, os.getpgrp())):
                mode = "seccomp"
    if mode == "none" and required:
        raise IsolatedExecutionError("signal isolation is required (NOTEBOOK_API_ISOLATE_REQUIRE_SIGNAL_ISOLATION) but this host "
                                     "allows neither a PID namespace nor a seccomp signal filter")
    _SIGNAL_MODE = mode
    return mode


def _signal_probe(server_pid: int) -> dict:
    try:
        os.kill(server_pid, 0)
        reachable = True
    except OSError:
        reachable = False
    return {"mode": _SIGNAL_MODE, "server_reachable": reachable}


def signal_isolation_status(environ: Any = None, force: bool = False) -> dict:
    """What a throwaway isolated child PROVED, for /ready: the boundary mode and whether it could still reach the server.
    state: "verified" (a boundary exists and the server was unreachable; only "namespace" also protects sibling
    calls), "failed" (no boundary, or the server was reachable) or "disabled" (opted out)."""
    env = os.environ if environ is None else environ
    required = _network_flag(env, "NOTEBOOK_API_ISOLATE_REQUIRE_SIGNAL_ISOLATION")
    if _signal_isolation_disabled(env):
        return {"state": "disabled", "mode": "none", "verified": False, "required": required, "protects_sibling_calls": False}
    key = (required, os.getpid())
    if not force and key in _SIGNAL_CACHE:
        return _SIGNAL_CACHE[key]
    try:
        _GATE_STATE.skip = True
        try:
            result = run_isolated(_signal_probe, (os.getpid(),), timeout=20)
        finally:
            _GATE_STATE.skip = False
        mode, reachable = result["mode"], result["server_reachable"]
        verified = mode != "none" and not reachable
        out = {"state": "verified" if verified else "failed", "mode": mode, "verified": verified, "required": required,
               "protects_sibling_calls": verified and mode == "namespace"}
        out["sibling_protection"] = "namespace" if out["protects_sibling_calls"] else ("per_call_user" if can_drop_privileges(env) else "serialized")
    except Exception as exc:  # noqa: BLE001 - report, never raise out of readiness
        out = {"state": "failed", "mode": "none", "verified": False, "required": required, "protects_sibling_calls": False,
               "detail": type(exc).__name__}
    _SIGNAL_CACHE[key] = out
    return out


def _filesystem_probe() -> dict:
    """Runs inside an isolated child, after restrict_filesystem(): whether a file outside the allow-list is still readable."""
    readable = []
    for path in ("/etc/passwd", "/etc/shadow"):
        if os.path.exists(path):
            try:
                os.close(os.open(path, os.O_RDONLY))
                readable.append(path)
            except OSError:
                pass
    return {"readable": readable, "roots": len(_RESTRICTED or [])}


_FS_CACHE: dict = {}


def filesystem_restriction_status(environ: Any = None, force: bool = False) -> dict:
    """What a throwaway isolated child PROVED about its reads, for /ready. state: "enforced" (files outside the allow-list
    were refused), "unconfined" (restriction is switched on but the child could still read them: Landlock missing or
    blocked), "disabled" (NOTEBOOK_API_ISOLATE_RESTRICT_READS is off) or "failed" (the child could not be started, which
    includes a required restriction that could not be applied). `verified` is true only for "enforced"."""
    env = os.environ if environ is None else environ
    required = _network_flag(env, "NOTEBOOK_API_ISOLATE_REQUIRE_RESTRICTED_READS")
    if not _network_flag(env, "NOTEBOOK_API_ISOLATE_RESTRICT_READS"):
        return {"state": "disabled", "verified": False, "required": required, "landlock_available": landlock_available()}
    key = (os.getpid(), required)
    if not force and key in _FS_CACHE:
        return _FS_CACHE[key]
    try:
        seen = run_isolated(_filesystem_probe, timeout=20)
        state = "unconfined" if seen["readable"] else "enforced"
        out = {"state": state, "verified": state == "enforced", "required": required, "allowed_roots": seen["roots"],
               "landlock_available": landlock_available()}
        if seen["readable"]:
            out["detail"] = "readable: " + ", ".join(seen["readable"])
    except Exception as exc:  # noqa: BLE001 - report, never raise out of readiness
        out = {"state": "failed", "verified": False, "required": required, "landlock_available": landlock_available(),
               "detail": f"{type(exc).__name__}: {exc}"}
    _FS_CACHE[key] = out
    return out


# --- proof that the network filter really works ------------------------------------------------------
# network_status() only says the kernel offers seccomp. The probe below runs the same setup an isolated notebook
# child gets (block_network) in a disposable child that executes no notebook code, then tries to open a socket of
# every family a notebook could use and reports what the kernel allowed. Only a probe in which all of them were
# refused counts as "verified". The result is cached per kernel, architecture and configuration.
_PROBE_FAMILIES = (("inet", "AF_INET"), ("inet6", "AF_INET6"), ("unix", "AF_UNIX"), ("packet", "AF_PACKET"))
_PROBE_CACHE: dict = {}


def _probe_main(conn: Any, env: Mapping[str, str], nonce: str) -> None:
    try:
        if not block_network(dict(env)):
            _ipc_send_frame(conn, {"type": "probe", "nonce": nonce, "status": "not_installed", "checks": {}})
            return
        import socket

        checks = {}
        for name, attribute in _PROBE_FAMILIES:
            family = getattr(socket, attribute, None)
            if family is None:
                continue
            try:
                socket.socket(family, socket.SOCK_STREAM).close()
                checks[name] = "open"
            except OSError:
                checks[name] = "denied"
        try:
            socket.socketpair(socket.AF_INET)
            checks["inet_socketpair"] = "open"
        except (OSError, ValueError):
            checks["inet_socketpair"] = "denied"
        _ipc_send_frame(conn, {"type": "probe", "nonce": nonce, "status": "probed", "checks": checks})
    except BaseException as exc:  # noqa: BLE001 - report, never raise out of the probe
        try:
            _ipc_send_frame(conn, {"type": "probe", "nonce": nonce, "status": "error", "checks": {"error": type(exc).__name__}})
        except BaseException:
            pass
    finally:
        conn.close()


def verify_network_isolation(environ: Any = None, force: bool = False, timeout: float = 15.0) -> dict:
    """Prove the network filter in a probe child. state: "verified", "failed" (installed or probed wrongly),
    "unavailable" (this host cannot install it) or "allowed" (explicit opt-out). `checks` lists what the probe saw."""
    import platform
    import secrets

    env = dict(os.environ if environ is None else environ)
    if _network_flag(env, "NOTEBOOK_API_ISOLATE_ALLOW_NETWORK"):
        return {"state": "allowed", "checks": {}}
    if not network_status(env)["seccomp_available"]:
        return {"state": "unavailable", "checks": {}}
    key = (platform.release(), platform.machine(), _network_flag(env, "NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK"))
    if not force and key in _PROBE_CACHE:
        return _PROBE_CACHE[key]
    nonce = secrets.token_hex(16)
    context: Any = _context()
    parent_conn, child_conn = context.Pipe(duplex=False)
    process = context.Process(target=_probe_main, args=(child_conn, env, nonce), daemon=True)
    process.start()
    child_conn.close()
    reply = None
    try:
        if parent_conn.poll(timeout):
            frame = _ipc_recv_frame(parent_conn, 65536, time.monotonic() + timeout)
            if frame.get("type") == "probe" and isinstance(frame.get("checks"), dict) and isinstance(frame.get("status"), str):
                reply = (frame.get("nonce"), frame["status"], frame["checks"])
    except (EOFError, OSError, _IpcProtocolError, _IpcDeadlineError):
        reply = None
    finally:
        parent_conn.close()
        process.join(2)
        if process.is_alive():
            process.kill()
            process.join()
    if not (isinstance(reply, tuple) and len(reply) == 3 and reply[0] == nonce):
        result = {"state": "failed", "checks": {}, "detail": "the probe did not answer"}
    elif reply[1] != "probed":
        result = {"state": "failed", "checks": reply[2], "detail": f"the filter could not be installed ({reply[1]})"}
    else:
        open_ = sorted(name for name, seen in reply[2].items() if seen != "denied")
        result = {"state": "failed" if open_ else "verified", "checks": reply[2]}
        if open_:
            result["detail"] = "the kernel still allowed: " + ", ".join(open_)
    _PROBE_CACHE[key] = result
    return result


def verified_network_status(environ: Any = None) -> dict:
    """network_status() whose state reports what was proven: "verified" or "failed" instead of "enforced",
    plus `verified` and the probe's `checks` (fixed labels only; nothing a notebook controls)."""
    status = network_status(environ)
    proof = verify_network_isolation(environ)
    state = status["state"]
    if state == "enforced":
        state = "verified" if proof["state"] == "verified" else "failed"
    status.update({"state": state, "verified": proof["state"] == "verified", "checks": proof.get("checks", {})})
    if proof.get("detail") and state == "failed":
        status["detail"] = proof["detail"]
    return status


def _coverage_descriptors() -> list[int]:
    """Descriptors of coverage.py's data files, only while coverage is measuring this process.

    The test run measures code executed in forked children (see coverage_floors.json); closing the
    measurement database under the tracer would discard everything the child executed. Outside a
    coverage run the module is not imported and this returns nothing, so production closes everything."""
    import sys

    if "coverage" not in sys.modules:
        return []
    found = []
    try:
        for name in os.listdir("/proc/self/fd"):
            try:
                if os.path.basename(os.readlink(f"/proc/self/fd/{name}")).startswith(".coverage"):
                    found.append(int(name))
            except OSError:
                continue
    except OSError:
        pass
    return found


def _close_inherited_descriptors(keep: Sequence[int]) -> None:
    """Close every descriptor this forked child inherited except 0-2 and ``keep``.

    A forked child holds copies of whatever the parent had open: its listening socket, the audit
    database, other workers' pipes. Notebook code must not be able to read or write those, and
    they also count against RLIMIT_NOFILE, so a low cap could leave the child unable to open its
    first file. Best effort and POSIX only: a failure to enumerate or close never stops the run.
    """
    if not hasattr(os, "closerange"):
        return
    protected = sorted({0, 1, 2, *(fd for fd in [*keep, *_coverage_descriptors()] if isinstance(fd, int) and fd >= 0)})
    try:
        import resource
        soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        top = 1 << 16 if soft == resource.RLIM_INFINITY else min(int(soft), 1 << 20)
    except (ImportError, ValueError, OSError):
        top = 1 << 16
    start = 0
    for fd in protected + [top]:
        if fd > start:
            try:
                os.closerange(start, fd)
            except OSError:
                pass
        start = max(start, fd + 1)


def _apply_file_limits(max_file_mb: float | None = None, max_open_files: float | None = None) -> None:
    """Disable core dumps and apply the optional file-size / open-file caps in the child.

    Explicit arguments win; otherwise read from the environment (NOTEBOOK_API_ISOLATE_MAX_FILE_MB,
    NOTEBOOK_API_ISOLATE_MAX_OPEN_FILES; 0 or unset = unlimited) so every child, including pooled workers, gets them. A write past the
    file cap raises OSError (and SIGXFSZ is ignored so it surfaces as that error, not a kill).
    """
    import resource

    def number(name):
        try:
            return float(os.environ.get(name, "") or 0)
        except ValueError:
            return 0.0

    try:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ValueError, OSError):
        pass
    if max_file_mb is None:
        max_file_mb = number("NOTEBOOK_API_ISOLATE_MAX_FILE_MB")
    if max_file_mb > 0:
        _, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        limit = int(max_file_mb * 1024 * 1024)
        if hard != resource.RLIM_INFINITY:
            limit = min(limit, hard)
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
    max_open = int(number("NOTEBOOK_API_ISOLATE_MAX_OPEN_FILES") if max_open_files is None else max_open_files)
    if max_open > 0:
        _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if hard != resource.RLIM_INFINITY:
            max_open = min(max_open, hard)
        resource.setrlimit(resource.RLIMIT_NOFILE, (max_open, max_open))


def process_limit_enforceable() -> bool:
    """Whether RLIMIT_NPROC can bind this process: it needs /proc to count the user's tasks, and root or a process
    holding CAP_SYS_RESOURCE / CAP_SYS_ADMIN is exempt from the limit (then it is not enforced, and says so)."""
    if not os.path.isdir("/proc/self") or not hasattr(os, "geteuid"):
        return False
    if os.geteuid() == 0:
        return False
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("CapEff:"):
                    caps = int(line.split()[1], 16)
                    return not (caps & (1 << 24) or caps & (1 << 21))  # CAP_SYS_RESOURCE, CAP_SYS_ADMIN
    except (OSError, ValueError):
        return False
    return True


_CAP_SETGID, _CAP_SETUID = 6, 7
_UNPRIVILEGED_ID = 65534  # nobody / nogroup


def _effective_caps() -> int | None:
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("CapEff:"):
                    return int(line.split()[1], 16)
    except (OSError, ValueError):
        pass
    return None


def _privilege_drop_enabled(environ: Any = None) -> bool:
    env = os.environ if environ is None else environ
    return str(env.get("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", "1")).strip().lower() not in {"0", "false", "no", "off"}


def can_drop_privileges(environ: Any = None) -> bool:
    """Whether a root child can become an unprivileged user (root is exempt from RLIMIT_NPROC, so the cap only binds
    after the drop). Needs CAP_SETUID and CAP_SETGID and is switched off by NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES=0."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0 or not _privilege_drop_enabled(environ):
        return False
    caps = _effective_caps()
    return caps is not None and bool(caps & (1 << _CAP_SETUID)) and bool(caps & (1 << _CAP_SETGID))


def process_limit_will_bind(environ: Any = None) -> bool:
    """What /ready reports: the per-call process cap binds either directly or after a root child drops privileges."""
    return process_limit_enforceable() or can_drop_privileges(environ)


def drop_privileges(uid: int = _UNPRIVILEGED_ID) -> None:
    """Become `uid` irrevocably. Raises (so the call fails closed, running no notebook code) if any step is refused or
    if root can still be regained afterwards."""
    os.setgroups([])
    os.setgid(uid)
    os.setuid(uid)
    try:
        os.setuid(0)
    except OSError:
        return
    raise PermissionError("privilege drop did not hold: root could be regained")


_CALL_UID_BASE = 100000  # a call's identity is this plus its (live, hence unique) process id; no such user needs to exist
_IDENTITY_CACHE: dict = {}


def drop_to_call_user(group_id: int, environ: Any = None) -> int | None:
    """When the server runs as root, make this child an unprivileged user of its own (uid = _CALL_UID_BASE + the child's
    unique pid), whether or not a process cap is configured, so the call neither holds host-root privileges nor shares
    an identity with a concurrent call. Returns the uid, or None when nothing was changed (the server is not root, or
    NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES=0 opted out). Raises IsolatedExecutionError, running no notebook code, when
    root cannot be given up."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0 or not _privilege_drop_enabled(environ):
        return None
    if not can_drop_privileges(environ):
        raise IsolatedExecutionError("the isolated child runs as root and cannot become an unprivileged user (CAP_SETUID and CAP_SETGID "
                                     "are missing); refusing to run notebook code as root")
    uid = _CALL_UID_BASE + int(group_id)
    try:
        drop_privileges(uid)
    except OSError as exc:
        raise IsolatedExecutionError(f"the isolated child could not drop root privileges ({exc})") from exc
    return uid


def _identity_probe() -> dict:
    return {"uid": os.getuid(), "euid": os.geteuid(), "gid": os.getgid(), "caps": _effective_caps()}


def child_identity_status(environ: Any = None, force: bool = False) -> dict:
    """What identity a throwaway isolated child PROVED it runs under, for /ready. state: "per_call_user" (the server is
    root and each call becomes its own unprivileged uid), "unprivileged" (the server is not root, so calls run as its
    user and cannot be told apart from it by uid; the signal boundary separates them), "root" (a call would run as root:
    the drop is opted out) or "failed" (the child could not be started, e.g. root cannot be dropped)."""
    env = os.environ if environ is None else environ
    required = _network_flag(env, "NOTEBOOK_API_ISOLATE_REQUIRE_UNPRIVILEGED_CHILD")
    key = (os.getpid(), str(env.get("NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES", "1")), required)
    if not force and key in _IDENTITY_CACHE:
        return _IDENTITY_CACHE[key]
    server_uid = os.getuid() if hasattr(os, "getuid") else None
    try:
        seen = run_isolated(_identity_probe, timeout=20)
        if seen["uid"] == 0 or seen["euid"] == 0:
            state = "root"
        elif server_uid == 0:
            state = "per_call_user"
        else:
            state = "unprivileged"
        caps = seen.get("caps")
        # A uid other than 0 is not enough: a child that still holds capabilities is not unprivileged.
        out = {"state": state, "server_uid": server_uid, "child_uid": seen["uid"], "child_gid": seen.get("gid"),
               "child_capabilities": caps, "required": required, "verified": state != "root" and not caps}
    except Exception as exc:  # noqa: BLE001 - report, never raise out of readiness
        out = {"state": "failed", "server_uid": server_uid, "child_uid": None, "required": required, "verified": False,
               "detail": type(exc).__name__}
    _IDENTITY_CACHE[key] = out
    return out


def _uid_task_count() -> int:
    """Processes and threads the current user runs: what RLIMIT_NPROC is compared with. Inside the signal-isolation
    user namespace the kernel counts only that namespace's own tasks (this process and its parent), not the host's."""
    uid, count = os.getuid(), 0
    if _IN_USER_NAMESPACE:  # this process's threads plus the intermediate process that waits for it
        return len(os.listdir("/proc/self/task")) + 1
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            if os.stat(f"/proc/{name}").st_uid == uid:
                count += len(os.listdir(f"/proc/{name}/task"))
        except OSError:
            continue  # exited while we looked
    return count


def _can_start_a_thread() -> bool:
    import _thread

    done = _thread.allocate_lock()
    done.acquire()
    try:
        _thread.start_new_thread(done.release, ())
    except (RuntimeError, MemoryError):
        return False
    done.acquire()
    return True


def _tasks_counted_by_the_kernel(visible: int, hard: int) -> int:
    """How many tasks RLIMIT_NPROC is really compared with, given the `visible` ones. In a container the kernel also counts
    what the same user id runs on the host (uid 1000 is both this image's user and the usual first user of a desktop), which
    /proc does not show: a limit based on /proc alone left no room to start even one thread. So the kernel is asked: the
    lowest soft limit at which a thread can be started is one more than its count. Costs one thread when nothing is hidden."""
    import resource

    ceiling = hard if hard != resource.RLIM_INFINITY else 1 << 22

    def fits(count: int) -> bool:
        resource.setrlimit(resource.RLIMIT_NPROC, (min(count + 1, ceiling), hard))
        return _can_start_a_thread()

    if fits(visible + 2):  # 2: a task or two may have come or gone since they were counted
        return visible
    low, step = visible + 2, 16
    while not fits(low + step):
        if low + step >= ceiling:
            return visible  # not the process limit: something else keeps threads from starting
        low, step = low + step, step * 2
    high = low + step
    while high - low > 8:
        middle = (low + high) // 2
        low, high = (low, middle) if fits(middle) else (middle, high)
    return high


def _apply_process_limit(max_child_processes: float | None, long_lived: bool = False) -> None:
    """Allow this child, and what it starts, at most `max_child_processes` more processes or threads.

    RLIMIT_NPROC is counted per user across every process of that user, so the cap is the current count plus the
    allowance. It is a kernel limit: fork() and thread creation fail with EAGAIN beyond it. A no-op where it
    cannot bind (see process_limit_enforceable), which /ready reports instead of claiming enforcement.

    `long_lived`: the warm worker, whose limit is set once and holds for all its calls. Tasks of the same user that it
    cannot see (the host's, seen from a container) may become more meanwhile, so it leaves them room to double."""
    if not max_child_processes:
        return
    if not process_limit_enforceable() and hasattr(os, "geteuid") and os.geteuid() == 0 and _privilege_drop_enabled():
        drop_privileges()  # root is exempt from RLIMIT_NPROC: become nobody first, failing closed if that is refused
    if not process_limit_enforceable():
        return
    import resource

    _, hard = resource.getrlimit(resource.RLIMIT_NPROC)
    visible = _uid_task_count()
    counted = _tasks_counted_by_the_kernel(visible, hard)
    limit = counted + int(max_child_processes) + (counted - visible if long_lived else 0)
    if hard != resource.RLIM_INFINITY:
        limit = min(limit, hard)
    resource.setrlimit(resource.RLIMIT_NPROC, (limit, limit))


def _live_group_members(pgid: int) -> list[int] | None:
    """Pids of the non-zombie processes still in process group `pgid`, or None where /proc cannot say."""
    try:
        names = os.listdir("/proc")
    except OSError:
        return None
    members = []
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat") as fh:
                fields = fh.read().rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            continue  # exited while we looked
        if fields[0] != "Z" and int(fields[2]) == pgid:  # state, then ppid, then pgrp
            members.append(int(name))
    return members


_RSS_POLL_SECONDS = 0.1


def _group_rss_mb(pgid: int) -> float | None:
    """Resident memory, in MB, of every live process in group `pgid`; None where /proc cannot say."""
    members = _live_group_members(pgid)
    if members is None:
        return None
    kib = 0
    for pid in members:
        try:
            with open(f"/proc/{pid}/status") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        kib += int(line.split()[1])
                        break
        except (OSError, ValueError, IndexError):
            continue
    return kib / 1024


def memory_enforcement_status(environ: Any = None) -> dict:
    """What actually bounds one call's memory here, for readiness: the absolute address-space cap, the headroom cap
    (address space) and the resident-memory watchdog. `enforced` is true only when a mechanism is configured AND this
    platform can apply it; nothing is reported as enforced because a variable is set."""
    env = os.environ if environ is None else environ
    def number(name: str) -> float:
        try:
            return float(env.get(name) or _LIMIT_DEFAULTS.get(name, "") or 0)
        except (TypeError, ValueError):
            return 0.0
    absolute = number("NOTEBOOK_API_ISOLATE_MEMORY_LIMIT_MB")
    headroom = number("NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB")
    try:
        import resource  # noqa: F401
        rlimit = sys.platform != "darwin" and os.path.exists("/proc/self/statm")
    except ImportError:
        rlimit = False
    watchdog = bool(headroom > 0 and hasattr(os, "killpg") and os.path.isdir("/proc") and _group_rss_mb(os.getpgrp()) is not None)
    return {
        "configured": absolute or None,
        "headroom_mb": headroom or None,
        "mechanisms": {"address_space": bool(absolute > 0 or headroom > 0) and rlimit, "rss_watchdog": watchdog},
        "enforced": bool(((absolute > 0 or headroom > 0) and rlimit) or watchdog),
    }


def _exited_child_cpu_seconds(pid: int) -> float | None:
    """CPU seconds (user + system) the exited, not yet reaped child `pid` used, from /proc; None where that is unknown."""
    deadline = time.monotonic() + 1.0
    while True:
        try:
            with open(f"/proc/{pid}/stat") as fh:
                fields = fh.read().rsplit(")", 1)[1].split()
            if fields[0] == "Z":  # state, then utime, stime, cutime and cstime at 11 to 14
                return sum(int(fields[i]) for i in (11, 12, 13, 14)) / os.sysconf("SC_CLK_TCK")  # own + waited-for children (the namespace's inner process)
        except (OSError, IndexError, ValueError):
            return None
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.005)


def _kill_process_group(pid: int | None, wait_seconds: float = 0.0) -> bool:
    """SIGKILL the child's process group so subprocesses started by notebook code
    cannot outlive a timeout or crash. No-op when the child never became a group
    leader (non-POSIX, or it died before setsid).

    With `wait_seconds`, signal again until no live member is left in the group (a signal alone proves
    nothing: the caller must know the descendants are gone before it gives the execution slot back).
    Returns False when members were still alive after the wait, True otherwise."""
    if pid is None or not hasattr(os, "killpg"):
        return True
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass
        if wait_seconds <= 0:
            return True
        members = _live_group_members(pid)
        if not members:  # none left, or no /proc to ask
            return True
        if time.monotonic() >= deadline:
            _log_safely("warning", "process group %s still has live members %s after %.1fs", pid, members, wait_seconds)
            return False
        time.sleep(0.01)


_ACTIVE: dict[int, Any] = {}
_ACTIVE_LOCK = threading.Lock()

# fork() copies only the calling thread, so a lock another thread of the server
# holds at that instant stays locked forever in the child. Forks are serialized
# (no two threads fork at once), and a child must prove it came up (the "started"
# message) within this many seconds or the call fails explicitly instead of hanging.
_FORK_LOCK = threading.Lock()
_START_TIMEOUT_SECONDS = 10.0


_WORKERS: dict[int, Any] = {}


def terminate_active_processes(grace_seconds: float = 2.0) -> int:
    """Stop every isolated child still running; returns how many were signalled.

    For application shutdown. Each ``run_isolated`` call owns reaping its own
    child (two threads reaping one process race), so this only signals: SIGTERM
    to each child's process group, wait up to ``grace_seconds`` for the owners
    to finish and deregister, then SIGKILL what is left. Their calls report a
    controlled failure and free their capacity slot. Idle workers have no
    owner thread, so they are shut down here.
    """
    with _ACTIVE_LOCK:
        procs = dict(_ACTIVE)
        workers = list(_WORKERS.values())
    total = len(procs)
    for worker in workers:
        if worker._lock.acquire(blocking=False):  # idle: nobody else will reap it
            try:
                worker._discard()
            finally:
                worker._lock.release()
        elif worker._proc is not None:
            procs[worker._proc.pid] = worker._proc
            total += 1

    def _signal(sig: int) -> None:
        for pid, proc in procs.items():
            try:
                if hasattr(os, "killpg"):
                    os.killpg(pid, sig)
                else:
                    os.kill(pid, sig)
            except (OSError, ValueError):
                pass

    def _remaining() -> list[int]:
        with _ACTIVE_LOCK:
            return [pid for pid in procs if pid in _ACTIVE or pid in _WORKERS]

    _signal(signal.SIGTERM)
    deadline = time.monotonic() + max(0.0, grace_seconds)
    while _remaining() and time.monotonic() < deadline:
        time.sleep(0.02)
    if _remaining():
        _signal(signal.SIGKILL)
        deadline = time.monotonic() + 2.0
        while _remaining() and time.monotonic() < deadline:
            time.sleep(0.02)
    return total


def _ipc_harden_child_process(keep_fds: Sequence[int], max_file_mb: float | None = None, max_open_files: float | None = None,
                         group_id: int | None = None, environ: Any = None) -> None:
    """The confinement every untrusted child gets, in order: give up root, enter the signal boundary, hide service
    paths, restrict the filesystem, scrub secrets, block the network, close inherited descriptors, apply file limits.
    Shared by notebook calls and plugin calls; raises IsolatedExecutionError when a required control cannot be applied."""
    group_id = os.getpid() if group_id is None else group_id
    # First, while /proc is still writable (Landlock would forbid the id maps): give up root and enter the signal boundary.
    extra = () if environ is None else (environ,)  # the default (None) is the process environment, as before
    drop_to_call_user(group_id, *extra)  # before the namespace: an unprivileged user can still unshare a user namespace
    isolate_signals(*extra)  # before any untrusted code; may fork (the namespace's init carries on)
    hide_protected_paths(*extra)  # before scrubbing: the paths come from credential-named variables
    restrict_filesystem(*extra)
    scrub_service_secrets(*extra)
    block_network(*extra)
    _close_inherited_descriptors(keep_fds)
    try:
        _apply_file_limits(max_file_mb, max_open_files)
    except ImportError:  # no `resource` module on this platform
        pass
    if _PRIVATE_TEMP_USERNS:  # the private /tmp's user namespace gave this process capabilities: notebook code gets none
        _drop_all_capabilities()


def _make_call_scratch_dir() -> str | None:
    """A fresh temporary directory for one isolated call (None when one cannot be made: the call then shares the
    system temporary directory, as before). World-writable with the sticky bit like /tmp, because the child may
    run as another user."""
    import tempfile

    try:
        path = tempfile.mkdtemp(prefix="n2a-call-")
        os.chmod(path, 0o1777)
        return path
    except OSError:
        return None


def _remove_call_scratch_dir(path: str | None) -> None:
    if path:
        import shutil

        shutil.rmtree(path, ignore_errors=True)


_CALL_TEMP_ROOTS = ("/tmp", "/var/tmp", "/dev/shm")


def _remove_call_user_files(uid: int) -> list[str]:
    """Delete what a finished call's own uid left directly in the shared temporary directories (a notebook writing
    a fixed path such as /tmp/cache.json). Each call runs as a uid of its own when the server is root, and /tmp is
    sticky: a file one call left there could never be replaced by the next call (PermissionError on every call after
    the first), and it would pile up on the host. Only entries that uid owns are touched; a no-op unless root."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return []
    import shutil

    removed = []
    for root in _CALL_TEMP_ROOTS:
        try:
            entries = list(os.scandir(root))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.stat(follow_symlinks=False).st_uid != uid:
                    continue
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.path, ignore_errors=True)
                else:
                    os.unlink(entry.path)
                removed.append(entry.path)
            except OSError:
                continue
    return removed


_CREATED_JOURNAL = ".n2a-created"  # in the call's scratch directory: the shared temp paths the call created


_CLONE_NEWNS = 0x00020000
_PRIVATE_TEMP_ROOTS = ("/tmp", "/var/tmp")
_PRIVATE_TEMP_MODE = "none"  # "overlay" once this child's temp roots are private copy-on-write views
_PRIVATE_TEMP_USERNS = False  # this child made its own user namespace for the overlay (its capabilities are dropped later)


def _private_temp_roots(scratch_dir: str, environ: Any = None) -> str:
    """Give this call, and every process it starts (a shell, a compiler, any subprocess), an empty /dev/shm of its
    own and its own copy-on-write view of /tmp and /var/tmp: an overlay whose lower layer is the real directory, so files that exist stay readable, and
    whose upper layer is a tmpfs that disappears with the call's mount namespace. Nothing the call writes there, by
    Python or by a subprocess, is visible to a later call or left behind. Returns "overlay", or "journal" when the
    host refuses a mount namespace (only Python-level writes are then removed, see _record_created_temp_paths);
    with NOTEBOOK_API_ISOLATE_REQUIRE_PRIVATE_TMP=1 that refusal raises IsolatedExecutionError instead."""
    global _PRIVATE_TEMP_MODE, _PRIVATE_TEMP_USERNS
    env = os.environ if environ is None else environ
    required = str(env.get("NOTEBOOK_API_ISOLATE_REQUIRE_PRIVATE_TMP", "")).strip().lower() in {"1", "true", "yes", "on"}
    reason: "str | None" = "not Linux"
    if sys.platform.startswith("linux") and str(env.get("NOTEBOOK_API_ISOLATE_PRIVATE_TMP", "1")).strip().lower() not in {"0", "false", "no", "off"}:
        reason = _mount_private_temp_roots(scratch_dir)
        if reason is None:
            _PRIVATE_TEMP_MODE = "overlay"
            return "overlay"
    elif sys.platform.startswith("linux"):
        reason = "NOTEBOOK_API_ISOLATE_PRIVATE_TMP=0"
    if required:
        raise IsolatedExecutionError(f"a private /tmp is required (NOTEBOOK_API_ISOLATE_REQUIRE_PRIVATE_TMP) but could not be set up: {reason}")
    _PRIVATE_TEMP_MODE = "journal"
    return "journal"


def _mount_private_temp_roots(scratch_dir: str) -> "str | None":
    """None once /tmp and /var/tmp are private overlays in a new mount namespace, else why not (nothing is changed
    in this process's view when the namespace itself cannot be made)."""
    import ctypes

    global _PRIVATE_TEMP_USERNS, _IN_USER_NAMESPACE
    libc = ctypes.CDLL(None, use_errno=True)
    uid, gid = os.getuid(), os.getgid()
    if os.geteuid() == 0:
        if libc.unshare(_CLONE_NEWNS) != 0:
            return f"unshare(CLONE_NEWNS): {os.strerror(ctypes.get_errno())}"
    else:
        if not _userns_usable() or libc.unshare(_CLONE_NEWUSER | _CLONE_NEWNS) != 0:
            return "this host allows no unprivileged user namespace"
        _PRIVATE_TEMP_USERNS = _IN_USER_NAMESPACE = True
        previous = libc.prctl(3, 0, 0, 0, 0)
        libc.prctl(4, 1, 0, 0, 0)
        try:
            _write_proc("/proc/self/setgroups", "deny")
            _write_proc("/proc/self/gid_map", f"{gid} {gid} 1")
            _write_proc("/proc/self/uid_map", f"{uid} {uid} 1")
        except OSError as exc:
            raise IsolatedExecutionError(f"the private /tmp user namespace could not be set up ({exc})") from exc
        finally:
            if previous in (0, 1, 2):
                libc.prctl(4, previous, 0, 0, 0)
    # From here on this process has its own mount namespace: a failure below leaves the real roots untouched.
    if libc.mount(b"none", b"/", None, 0x4000 | (1 << 18), None) != 0:  # MS_REC | MS_PRIVATE: nothing propagates out
        return f"cannot make the mount namespace private: {os.strerror(ctypes.get_errno())}"
    upper_root = os.path.join(scratch_dir, ".n2a-private-tmp")
    try:
        os.makedirs(upper_root, mode=0o700, exist_ok=True)
    except OSError as exc:
        return f"cannot create {upper_root}: {exc.strerror}"
    if libc.mount(b"tmpfs", upper_root.encode(), b"tmpfs", 0, b"mode=0700") != 0:
        return f"cannot mount a tmpfs for the private /tmp: {os.strerror(ctypes.get_errno())}"
    # Only what the call creates at the top of a temp root is its own, as with the journal: folders that already
    # exist there (another service's, this call's scratch directory, a NOTEBOOK_API_ISOLATE_WRITE_ALLOW folder) stay
    # shared, held open now and bound back over the private view once it exists.
    wanted = [os.path.join(root, name) for root in _PRIVATE_TEMP_ROOTS if os.path.isdir(root) for name in _listdir(root)]
    wanted += [a for a in str(os.environ.get("NOTEBOOK_API_ISOLATE_WRITE_ALLOW", "")).split(os.pathsep) if a.strip()]
    keep: list = []
    for candidate in wanted:
        real = os.path.realpath(candidate)
        if os.path.isdir(real) and not os.path.islink(candidate) and real not in [k[0] for k in keep] and any(
                real.startswith(r + os.sep) for r in _PRIVATE_TEMP_ROOTS):
            if len(keep) >= _MAX_SHARED_TEMP_DIRS:
                for _, handle in keep:
                    os.close(handle)
                return f"more than {_MAX_SHARED_TEMP_DIRS} folders in the temp roots to keep shared"
            try:
                keep.append((real, os.open(real, os.O_PATH | os.O_DIRECTORY)))
            except OSError:
                continue  # gone meanwhile, or not ours to open: the call sees the folder as it was, privately
    mounted: list[str] = []
    for index, root in enumerate(_PRIVATE_TEMP_ROOTS):
        if not os.path.isdir(root) or os.path.islink(root):
            continue
        upper, work = os.path.join(upper_root, f"u{index}"), os.path.join(upper_root, f"w{index}")
        os.mkdir(upper, 0o755)
        os.mkdir(work, 0o700)
        os.chmod(upper, os.stat(root).st_mode & 0o7777)  # the merged root keeps the real one's mode (1777 for /tmp)
        options = f"lowerdir={root},upperdir={upper},workdir={work}".encode()
        if libc.mount(b"overlay", root.encode(), b"overlay", 0, options) != 0:
            errno = ctypes.get_errno()
            # Some filesystems refuse to be an overlay's lower layer (a container's own overlay root, for /var/tmp):
            # an empty private tmpfs keeps that root private too, only hiding what was there before the call. /tmp
            # must stay readable (an app may be compiled under it), so it has no such second choice.
            mode = f"mode={os.stat(root).st_mode & 0o7777:o}".encode()
            if root == "/tmp" or libc.mount(b"tmpfs", root.encode(), b"tmpfs", 0, mode) != 0:
                for done in mounted:  # all or nothing: a half-private set of roots would mislead
                    libc.umount2(done.encode(), 2)
                return f"cannot mount an overlay on {root}: {os.strerror(errno)}"
        mounted.append(root)
    # /dev/shm (POSIX shared memory, multiprocessing's semaphores): an empty tmpfs of the call's own, the same size
    # as the host's, so nothing one call puts there reaches another call or stays on the host. All or nothing again:
    # when it cannot be made private the call falls back to the journal, which also covers /dev/shm.
    if os.path.isdir(_PRIVATE_SHM_ROOT) and not os.path.islink(_PRIVATE_SHM_ROOT):
        try:
            found = os.statvfs(_PRIVATE_SHM_ROOT)
            size = f",size={found.f_blocks * found.f_frsize}" if found.f_blocks else ""
        except OSError:
            size = ""
        if libc.mount(b"tmpfs", _PRIVATE_SHM_ROOT.encode(), b"tmpfs", 0x2 | 0x8, f"mode=1777{size}".encode()) != 0:  # MS_NOSUID | MS_NOEXEC
            errno = ctypes.get_errno()
            for done in mounted:
                libc.umount2(done.encode(), 2)
            for _, handle in keep:
                os.close(handle)
            return f"cannot mount a private {_PRIVATE_SHM_ROOT}: {os.strerror(errno)}"
        mounted.append(_PRIVATE_SHM_ROOT)
    for real, handle in keep:
        os.makedirs(real, exist_ok=True)  # a mount point on a root that became an empty tmpfs
        failed = libc.mount(f"/proc/self/fd/{handle}".encode(), real.encode(), None, 0x1000 | 0x4000, None) != 0  # MS_BIND | MS_REC
        errno = ctypes.get_errno() if failed else 0
        os.close(handle)
        if failed and errno == 2:  # ENOENT: the folder was removed after it was listed (another call's scratch ended)
            try:
                os.rmdir(real)  # only the empty mount point made above, in the private view
            except OSError:
                pass
            continue
        if failed:
            return f"cannot keep {real} shared: {os.strerror(errno)}"
    return None


_PRIVATE_SHM_ROOT = "/dev/shm"
_MAX_SHARED_TEMP_DIRS = 4096  # one bind mount each; past this the call falls back to the journal


def _listdir(path: str) -> list:
    try:
        return os.listdir(path)
    except OSError:
        return []


_PRIVATE_TEMP_PROBE: "bool | None" = None


def private_temp_available() -> bool:
    """Whether isolated calls here get a private /tmp (see _private_temp_roots), found out once in a throwaway child."""
    global _PRIVATE_TEMP_PROBE
    if _PRIVATE_TEMP_PROBE is None:
        import tempfile

        scratch = tempfile.mkdtemp(prefix="n2a-private-tmp-probe-")
        pid = os.fork()
        if pid == 0:
            code = 1
            try:
                code = 0 if _mount_private_temp_roots(scratch) is None else 1
            except BaseException:  # noqa: BLE001 - any failure means "not available"
                code = 1
            finally:
                os._exit(code)
        _, status = os.waitpid(pid, 0)
        _PRIVATE_TEMP_PROBE = os.waitstatus_to_exitcode(status) == 0
        import shutil

        shutil.rmtree(scratch, ignore_errors=True)
    return _PRIVATE_TEMP_PROBE


def _record_created_temp_paths(scratch_dir: str) -> None:
    """In the child: note, before it happens, each entry the notebook creates directly in a shared temporary directory
    (open(..., "w"), os.open with O_CREAT, mkdir, rename/copy targets), in a journal kept in this call's own scratch
    directory. The parent removes them when the call ends however it ends, so a fixed /tmp path one call writes is never
    readable by the next, also when every call runs as the same user (a non-root server, as in the Docker image).
    Python-level file creation is seen; a C extension writing through its own system calls is not."""
    roots = [os.path.realpath(r) + os.sep for r in _CALL_TEMP_ROOTS]
    scratch = os.path.realpath(scratch_dir) + os.sep
    journal = os.path.join(scratch_dir, _CREATED_JOURNAL)
    state = threading.local()
    creating = os.O_CREAT | os.O_WRONLY | os.O_RDWR

    def note(target: Any) -> None:
        if isinstance(target, bytes):
            target = os.fsdecode(target)
        if not isinstance(target, str):
            target = os.fspath(target) if hasattr(target, "__fspath__") else None
        if not isinstance(target, str):
            return
        path = os.path.realpath(target)
        root = next((r for r in roots if path.startswith(r)), None)
        if root is None or path.startswith(scratch):
            return
        top = path  # the highest missing ancestor below the temp root is what the call brings into existence
        while os.path.dirname(top) + os.sep != root and not os.path.lexists(os.path.dirname(top)):
            top = os.path.dirname(top)
        if os.path.lexists(top) or os.path.dirname(top) + os.sep != root:
            return  # only entries made directly in the temp root: a folder that already existed there is someone's on purpose
        fd = os.open(journal, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (top + "\n").encode("utf-8", "surrogateescape"))
        finally:
            os.close(fd)

    commands = os.path.join(scratch_dir, _COMMANDS_JOURNAL)

    def command(event: str, args: tuple) -> None:
        # a program the call starts (a shell, a compiler): its words, so the parent can tell which new temp entries
        # the call named (see _remove_unjournaled_temp_entries); a program writes outside Python's view
        index = _COMMAND_EVENTS[event]
        words = args[index] if index < len(args) else None
        if isinstance(words, (str, bytes, os.PathLike)):
            words = [words]
        text = "\0".join(os.fsdecode(w) if isinstance(w, (bytes, os.PathLike)) else str(w) for w in (words or []))
        fd = os.open(commands, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (text.replace("\n", "\0") + "\n").encode("utf-8", "surrogateescape"))
        finally:
            os.close(fd)

    def hook(event: str, args: tuple) -> None:
        if getattr(state, "busy", False):
            return
        state.busy = True
        try:
            if event == "open" and len(args) >= 3:
                mode, flags = args[1], args[2]
                if (isinstance(mode, str) and any(c in mode for c in "wax+")) or (isinstance(flags, int) and flags & creating):
                    note(args[0])
            elif event in ("os.mkdir", "os.symlink", "os.link"):
                note(args[1] if event in ("os.symlink", "os.link") else args[0])
            elif event in ("os.rename", "shutil.copyfile", "shutil.copytree", "shutil.move"):
                note(args[1])
            elif event in _COMMAND_EVENTS:
                command(event, args)
        except Exception:  # noqa: BLE001 - bookkeeping must never change what the notebook's own call does
            pass
        finally:
            state.busy = False

    sys.addaudithook(hook)


_TEMP_MODE_FILE = ".n2a-temp-mode"  # in the call's scratch directory: "overlay" or "journal", as the child set it up
_COMMANDS_JOURNAL = ".n2a-commands"  # in the call's scratch directory: the command lines of programs the call started
# audit event -> index of its argument that holds the program's words (a list, or one command string)
_COMMAND_EVENTS = {"subprocess.Popen": 1, "os.system": 0, "os.exec": 1, "os.posix_spawn": 1, "os.spawn": 2}
_CALL_STARTS = [0]  # isolated calls started by this process so far (under _ACTIVE_LOCK): tells overlapping calls apart
_UNATTRIBUTED_TEMP_ENTRIES = [0]  # new entries left in place because nothing ties them to the call that ended


def _temp_root_snapshot() -> "dict[str, set] | None":
    """{root: {(name, inode)}} of the shared temporary directories, taken before a call that may run in journal mode
    (see _remove_unjournaled_temp_entries); None where every call gets private temp roots anyway."""
    off = str(os.environ.get("NOTEBOOK_API_ISOLATE_PRIVATE_TMP", "1")).strip().lower() in {"0", "false", "no", "off"}
    if not sys.platform.startswith("linux") or not (off or not private_temp_available()):
        return None
    found: dict = {}
    for root in _CALL_TEMP_ROOTS:
        try:
            found[root] = {(entry.name, entry.inode()) for entry in os.scandir(root)}
        except OSError:
            found[root] = None
    return found


def _remove_unjournaled_temp_entries(scratch_dir: "str | None", before: "dict[str, set] | None", began: float, exclusive: bool) -> list[str]:
    """In the parent, after the call's whole process group is dead: what a journal-mode call's programs (a shell, a
    compiler) made directly in a shared temp root, which the Python-level journal cannot see. Other processes of the
    same user (other workers, the server itself) create entries there at the same time, so an entry goes only when the
    call itself named it: it did not exist when the call started, its full path appears in the command line of a
    program the call started, it belongs to the user the call ran as, and no descriptor of this process has it open.
    New entries nothing ties to the call are left in place and counted (_UNATTRIBUTED_TEMP_ENTRIES) when no other call
    of this server overlapped it, never guessed at. `exclusive` (no overlapping call) only decides that count."""
    if before is None or not scratch_dir:
        return []
    try:
        with open(os.path.join(scratch_dir, _TEMP_MODE_FILE), encoding="utf-8") as handle:
            if handle.read().strip() != "journal":
                return []
    except OSError:
        return []
    try:
        with open(os.path.join(scratch_dir, _COMMANDS_JOURNAL), encoding="utf-8", errors="surrogateescape") as handle:
            named = handle.read()
    except OSError:
        named = ""
    import re
    import shutil

    held = set()
    try:
        for fd in os.listdir("/proc/self/fd"):
            try:
                held.add(os.path.realpath(os.readlink(f"/proc/self/fd/{fd}")))
            except OSError:
                continue
    except OSError:
        pass
    scratch = os.path.realpath(scratch_dir)
    removed, unattributed = [], 0
    for root, known in before.items():
        if known is None:
            continue
        try:
            entries = list(os.scandir(root))
        except OSError:
            continue
        for entry in entries:
            if (entry.name, entry.inode()) in known or entry.name.startswith(("n2a-call-", "n2a-private-tmp-probe-")):
                continue
            path = os.path.realpath(entry.path)
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if path == scratch or info.st_uid != os.getuid() or info.st_ctime < began - 1:
                continue
            # the path as a whole word of a command: not followed by more of a file name ("/tmp/a" never names "/tmp/ab")
            mentioned = re.search(re.escape(entry.path) + r"(?![\w.\-])", named) is not None
            if not mentioned or path in held or any(h.startswith(path + os.sep) for h in held):
                if exclusive and not mentioned:
                    unattributed += 1
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.path, ignore_errors=True)
                else:
                    os.unlink(entry.path)
                removed.append(entry.path)
            except OSError:
                continue
    if unattributed:
        _UNATTRIBUTED_TEMP_ENTRIES[0] += unattributed
        _log_safely("info", "%d new temp entr%s appeared during an isolated call without being named by it; left in place. "
                  "A private /tmp (NOTEBOOK_API_ISOLATE_PRIVATE_TMP) removes everything a call leaves.",
                  unattributed, "y" if unattributed == 1 else "ies")
    return removed


def _remove_created_temp_paths(scratch_dir: "str | None", journal: str = _CREATED_JOURNAL) -> list[str]:
    """In the parent, after the call's process group is gone: remove what the call's journal says it created."""
    if not scratch_dir:
        return []
    try:
        with open(os.path.join(scratch_dir, journal), encoding="utf-8", errors="surrogateescape") as handle:
            paths = sorted({line.rstrip("\n") for line in handle if line.strip()})
    except OSError:
        return []
    import shutil

    roots = [os.path.realpath(r) + os.sep for r in _CALL_TEMP_ROOTS]
    removed = []
    for path in paths:
        if not os.path.isabs(path) or not any(path.startswith(r) for r in roots) or not os.path.lexists(path):
            continue
        try:
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                os.unlink(path)
            removed.append(path)
        except OSError:
            continue
    return removed


def _child(
    conn: Any,
    func: Callable[..., Any],
    args: Sequence[Any],
    kwargs: Mapping[str, Any],
    memory_limit_mb: float | None = None,
    cpu_limit_seconds: float | None = None,
    max_file_mb: float | None = None,
    max_open_files: float | None = None,
    max_child_processes: float | None = None,
    result_limit: int = _IPC_MAX_FRAME_BYTES,
    scratch_dir: str | None = None,
) -> None:
    if scratch_dir:  # this call's own temporary directory: the parent deletes it however the call ends
        import tempfile

        for _name in ("TMPDIR", "TEMP", "TMP"):
            os.environ[_name] = scratch_dir
        tempfile.tempdir = scratch_dir
        mode = _private_temp_roots(scratch_dir)
        try:  # for the parent: whether the temp roots were private, or it must clean up after the call itself
            with open(os.path.join(scratch_dir, _TEMP_MODE_FILE), "w", encoding="utf-8") as handle:
                handle.write(mode)
        except OSError:
            pass
        if mode == "journal":  # no private /tmp here: at least the Python-level writes go
            _record_created_temp_paths(scratch_dir)
    # Daemonic for the parent's sake; the function itself may use a process pool (its process group is reaped, and
    # the process limit below bounds it), which multiprocessing refuses to a daemonic process.
    mp.current_process()._config["daemon"] = False  # type: ignore[attr-defined]
    try:
        try:
            group_id = os.getpid()
            if hasattr(os, "setsid"):
                try:
                    os.setsid()  # own process group so the parent can reap grandchildren
                except OSError:
                    pass
            _ipc_harden_child_process([conn.fileno()], max_file_mb, max_open_files, group_id=group_id)
            if memory_limit_mb:
                _apply_memory_limit(memory_limit_mb)
            else:
                headroom = _limit_value("NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB")
                if headroom > 0:
                    _apply_memory_headroom(headroom)
            if cpu_limit_seconds:
                _apply_cpu_limit(cpu_limit_seconds)
            _apply_process_limit(max_child_processes, long_lived=func is _warm_serve)
            if func is not _warm_serve:  # the warm worker forks each call and puts it in its own group first
                _deny_new_sessions()
            _ipc_send_frame(conn, {"type": "started", "rss": _group_rss_mb(group_id)})  # the memory the call starts from, measured before it runs
            _CHILD_PROGRESS["conn"] = conn
            try:
                value = func(*args, **kwargs)
            finally:
                _CHILD_PROGRESS["conn"] = None
                _last = _CHILD_PROGRESS.get("pending")
                if _last is not None:
                    _CHILD_PROGRESS["pending"] = None
                    try:
                        _ipc_send_frame(conn, {"type": "progress", "fraction": _last[0], "message": _last[1]})
                    except BaseException:  # noqa: BLE001 - progress is advisory; the call's own outcome follows
                        pass
            _ipc_send_frame(conn, {"type": "ok", "value": value}, result_limit)
        except _IpcSerializationError as exc:
            _ipc_send_frame(conn, {"type": "error", "message": f"result could not be serialized: {exc} (limit {result_limit} bytes)"})
        except MemoryError:
            _ipc_send_frame(conn, {"type": "error", "message": "memory limit exceeded" + _MEMORY_HINT})
        except BaseException as exc:  # noqa: BLE001 - report everything to parent
            _failure = {"type": "error", "message": f"{type(exc).__name__}: {_explain_cpu_kill(str(exc))}"[:4096], "error_type": type(exc).__name__}
            _where = _notebook_failure_location(exc)
            if _where:
                _failure["location"] = _where
            _ipc_send_frame(conn, _failure)
    except BaseException:  # result not picklable / pipe closed
        try:
            _ipc_send_frame(conn, {"type": "error", "message": "result could not be serialized"})
        except BaseException:
            pass
    finally:
        conn.close()


_SIBLING_GATE = threading.Lock()  # one isolated call at a time while sibling calls could signal each other
_GATE_STATE = threading.local()  # .skip: this thread is inside a readiness probe, which must not wait on (or probe for) the gate


def _reinit_locks_after_fork() -> None:
    """fork() copies only the calling thread: a lock another server thread held at that instant would stay locked
    forever in the child, which could then hang on its first use of it. Every lock of this module gets a fresh, unlocked
    copy in every forked child (isolated calls, workers, the namespace init, plugin sandboxes)."""
    global _METRICS_LOCK, _ACTIVE_LOCK, _FORK_LOCK, _SIBLING_GATE
    _METRICS_LOCK = threading.Lock()
    _ACTIVE_LOCK = threading.Lock()
    _FORK_LOCK = threading.Lock()
    _SIBLING_GATE = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reinit_locks_after_fork)


def sibling_signal_protection(environ: Any = None) -> str:
    """How concurrent calls are kept from signalling each other: "namespace" (own PID namespace), "per_call_user" (the
    server is root, each call is its own uid), "serialized" (neither exists, so calls run strictly one at a time), "accepted"
    (NOTEBOOK_API_ISOLATE_ALLOW_SIBLING_SIGNALS=1: concurrent, knowingly) or "none" (signal isolation was opted out of)."""
    env = os.environ if environ is None else environ
    if _signal_isolation_disabled(env):
        return "none"
    if _network_flag(env, "NOTEBOOK_API_ISOLATE_ALLOW_SIBLING_SIGNALS"):
        return "accepted"
    if signal_isolation_status(env).get("protects_sibling_calls"):
        return "namespace"
    if can_drop_privileges(env):
        return "per_call_user"
    return "serialized"


def _acquire_sibling_gate(cancel_event: Any, environ: Any = None, deadline: float | None = None) -> bool:
    """Take the gate when calls could signal each other (see sibling_signal_protection); True if it was taken.
    `deadline` (a time.monotonic() value) bounds the wait: past it IsolatedExecutionBusy is raised and nothing is held."""
    if getattr(_GATE_STATE, "skip", False) or sibling_signal_protection(environ) != "serialized":
        return False
    while not _SIBLING_GATE.acquire(timeout=0.05):
        if cancel_event is not None and cancel_event.is_set():
            raise IsolatedExecutionCancelled("cancelled while waiting for the isolated-call slot")
        if deadline is not None and time.monotonic() >= deadline:
            raise IsolatedExecutionBusy("timed out waiting for the isolated-call slot; no notebook code was started")
    return True


def run_isolated(func: Callable[..., Any], args: Sequence[Any] = (), kwargs: Mapping[str, Any] | None = None, **options: Any) -> Any:
    """Run ``func`` in an isolated child (see _run_isolated). Where the signal boundary cannot keep concurrent calls from
    signalling each other (the seccomp fallback of a non-root server: every child shares one uid and real pids), calls
    run one at a time instead of leaving a sibling call killable."""
    timeout = options.get("timeout", 30.0)
    began = time.monotonic()
    try:
        held = _acquire_sibling_gate(options.get("cancel_event"), deadline=None if timeout is None else began + timeout)
    except IsolatedExecutionBusy:
        _record_queue_wait(time.monotonic() - began, rejected=True)
        raise
    if held:
        _record_queue_wait(time.monotonic() - began)
    if held and timeout is not None:  # the budget covers the queue wait too, so the run gets only what is left of it
        options["timeout"] = max(0.001, timeout - (time.monotonic() - began))
    try:
        return _run_isolated(func, args, kwargs, **options)
    finally:
        if held:
            _SIBLING_GATE.release()


def _run_isolated(
    func: Callable[..., Any],
    args: Sequence[Any] = (),
    kwargs: Mapping[str, Any] | None = None,
    *,
    timeout: float = 30.0,
    memory_limit_mb: float | None = None,
    cpu_limit_seconds: float | None = None,
    max_file_mb: float | None = None,
    max_open_files: float | None = None,
    max_child_processes: float | None = None,
    cancel_event: Any = None,
    on_start: Callable[[int], None] | None = None,
    rss_headroom_mb: float | None = None,
    on_progress: Callable[[float, "str | None"], None] | None = None,
) -> Any:
    """Run ``func(*args, **kwargs)`` in a child process and return its result.

    ``cancel_event`` (a ``threading.Event``) aborts the call when set: the child's
    process group is killed and reaped here and IsolatedExecutionCancelled is
    raised. ``on_start(pid)`` is called once the child is running.

    Raises IsolatedExecutionTimeout (child terminated and reaped) on timeout and
    IsolatedExecutionError for exceptions, crashes, or unserializable results.
    ``memory_limit_mb`` (default None = unlimited) caps the child's address space;
    ``cpu_limit_seconds`` (default None) caps its CPU time via RLIMIT_CPU.
    ``rss_headroom_mb`` (default: NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB) is how much resident memory the child's whole
    process group may add after it starts; past it the group is killed and the call fails with "memory limit exceeded"
    while the server stays up. This covers what RLIMIT_AS cannot (mapped files, many threads, grandchildren).
    The callable must be picklable when only the ``spawn`` start method exists.
    """
    if _network_flag(os.environ, "NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK"):
        proof = verify_network_isolation()
        if proof["state"] == "failed":  # a probe showed the filter does not hold: run nothing
            raise IsolatedExecutionError("network blocking is required but the probe showed it does not hold "
                                         f"({proof.get('detail', 'failed')}); refusing to run isolated code")
    for name, value in (("timeout", timeout), ("memory_limit_mb", memory_limit_mb),
                        ("cpu_limit_seconds", cpu_limit_seconds)):
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError(f"{name} must be a finite number >= 0 (or None), got {value!r}")
    if memory_limit_mb or cpu_limit_seconds:
        try:
            import resource  # noqa: F401
        except ImportError:
            raise IsolatedExecutionError("memory/CPU limits are not supported on this platform") from None
    if "fork" not in mp.get_all_start_methods():
        raise IsolatedExecutionError(
            'isolated execution is not supported on this platform (no "fork" process start method)'
        )
    hide_service_secrets_in_proc_environ()
    execution_id = uuid.uuid4().hex[:12]
    started = time.monotonic()
    outcome = "error"
    exitcode = None
    ctx = _context()
    result_limit = _ipc_max_result_bytes()
    parent_conn, child_conn = ctx.Pipe(duplex=False)
    scratch_dir = _make_call_scratch_dir()
    temp_before = _temp_root_snapshot()  # before the fork: anything new after it may be this call's
    began_wall = time.time()
    with _ACTIVE_LOCK:
        alone_at_start = not _ACTIVE
        _CALL_STARTS[0] += 1
        starts_at_begin = _CALL_STARTS[0]
    proc = ctx.Process(target=_child, args=(child_conn, func, tuple(args), dict(kwargs or {}), memory_limit_mb, cpu_limit_seconds, max_file_mb, max_open_files, max_child_processes, result_limit, scratch_dir), daemon=True)
    try:
        with _FORK_LOCK:
            restrict_process_inspection()
            proc.start()
        with _ACTIVE_LOCK:
            _ACTIVE[proc.pid] = proc
        child_conn.close()
        _emit_event("started", execution_id, started, pid=proc.pid)
        if on_start is not None:
            on_start(proc.pid)
        deadline = None if timeout is None else started + timeout
        start_deadline = time.monotonic() + _START_TIMEOUT_SECONDS
        acked = False
        early = None

        def _frame_deadline() -> float | None:
            ends = [d for d in (deadline, None if acked else start_deadline) if d is not None]
            return min(ends) if ends else None

        def _deadline_failure(exc: "_IpcDeadlineError") -> Exception:
            nonlocal outcome
            if exc.cancelled:
                outcome = "cancelled"
                return IsolatedExecutionCancelled("execution cancelled")
            if deadline is not None and time.monotonic() >= deadline:
                outcome = "timeout"
                return IsolatedExecutionTimeout(f"execution exceeded {timeout}s timeout")
            outcome = "start_failed"
            return IsolatedExecutionError(f"isolated child sent an incomplete frame and was killed ({exc})")
        headroom = _limit_value("NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB") if rss_headroom_mb is None else float(rss_headroom_mb)
        rss_ceiling = None
        while True:
            if acked and headroom > 0:
                used = _group_rss_mb(proc.pid)
                if used is not None:
                    if rss_ceiling is None:
                        rss_ceiling = used + headroom
                    elif used > rss_ceiling and not parent_conn.poll(0):
                        outcome = "memory_limit_exceeded"
                        _kill_process_group(proc.pid, wait_seconds=5.0)
                        raise IsolatedExecutionError("memory limit exceeded" + _MEMORY_HINT + f" (this call grew by more than {headroom:g} MB)")
            if cancel_event is not None and cancel_event.is_set():
                outcome = "cancelled"
                raise IsolatedExecutionCancelled("execution cancelled")
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                if acked and parent_conn.poll(0):
                    break
                outcome = "timeout"
                raise IsolatedExecutionTimeout(f"execution exceeded {timeout}s timeout")
            wait = 0.05 if cancel_event is not None else None
            if acked and headroom > 0:
                wait = _RSS_POLL_SECONDS if wait is None else min(wait, _RSS_POLL_SECONDS)
            if not acked:
                until_start = start_deadline - time.monotonic()
                if until_start <= 0:
                    outcome = "start_failed"
                    raise IsolatedExecutionError(
                        f"isolated child did not start within {_START_TIMEOUT_SECONDS:g}s "
                        "(it was killed; the server may have forked while holding a lock)"
                    )
                wait = until_start if wait is None else min(wait, until_start)
            if remaining is not None:
                wait = remaining if wait is None else min(wait, remaining)
            if parent_conn.poll(wait):
                if acked:
                    try:
                        early = _ipc_parse_child_message(_ipc_recv_frame(parent_conn, result_limit, _frame_deadline(), cancel_event))
                    except EOFError:
                        early = None
                        break
                    except _IpcProtocolError:
                        raise IsolatedExecutionError("child sent an invalid message") from None
                    except _IpcDeadlineError as exc:
                        raise _deadline_failure(exc) from None
                    if early[0] == "progress":
                        _deliver_progress(on_progress, early[1])
                        early = None
                        continue
                    break
                try:
                    early = _ipc_parse_child_message(_ipc_recv_frame(parent_conn, result_limit, _frame_deadline(), cancel_event))
                except EOFError:
                    break  # died before the handshake: handled as "exited without result" below
                except _IpcProtocolError:
                    raise IsolatedExecutionError("child sent an invalid message") from None
                except _IpcDeadlineError as exc:
                    raise _deadline_failure(exc) from None
                if early[0] == "started":
                    acked = True
                    if isinstance(early[1], (int, float)) and headroom > 0:
                        rss_ceiling = early[1] + headroom
                    early = None
                    continue
                break  # an error reported before the handshake (e.g. limits could not be applied)
        try:
            status, payload = early if early is not None else _ipc_parse_child_message(_ipc_recv_frame(parent_conn, result_limit, _frame_deadline(), cancel_event))
            while status == "progress":  # progress sent just before the result
                _deliver_progress(on_progress, payload)
                status, payload = _ipc_parse_child_message(_ipc_recv_frame(parent_conn, result_limit, _frame_deadline(), cancel_event))
            if status not in ("ok", "error"):
                raise _IpcProtocolError("unexpected message")
        except _IpcProtocolError:
            outcome = "error"
            raise IsolatedExecutionError("child sent an invalid message") from None
        except _IpcDeadlineError as exc:
            raise _deadline_failure(exc) from None
        except EOFError:
            used_cpu = _exited_child_cpu_seconds(proc.pid)  # read while the child is a zombie: join() reaps it
            with _FORK_LOCK:
                proc.join(1)
                exitcode = proc.exitcode
            outcome = "terminated"
            # SIGXCPU is the soft limit; SIGKILL is its hard backstop, but also what anything else sends (the kernel's
            # out-of-memory killer, an operator), so a kill counts as a CPU overrun only when the child used that CPU.
            # SIGXCPU (-24; 152 when the namespace's intermediate process passes it on as 128 + 24) is the soft limit.
            # SIGKILL (-9, or 137) is its hard backstop but also what anything else sends (the kernel's out-of-memory
            # killer, an operator), so a kill counts as a CPU overrun only when the child is known to have used the CPU.
            if cpu_limit_seconds and proc.exitcode in (-24, 152):
                outcome = "cpu_limit_exceeded"
                raise IsolatedExecutionError("CPU limit exceeded" + _CPU_HINT) from None
            if cpu_limit_seconds and proc.exitcode in (-9, 137):
                if used_cpu is not None and used_cpu >= 0.9 * cpu_limit_seconds:
                    outcome = "cpu_limit_exceeded"
                    raise IsolatedExecutionError("CPU limit exceeded" + _CPU_HINT) from None
                outcome = "killed_from_outside"
                measured = f"after {used_cpu:.2f}s of CPU, below the {cpu_limit_seconds:g}s limit" if used_cpu is not None else "(its CPU use could not be measured)"
                raise IsolatedExecutionError(
                    f"child was killed (SIGKILL) {measured}: it did not stop on the CPU limit's signal, so the cause is unknown "
                    "(something outside the call, possibly the system running out of memory)") from None
            raise IsolatedExecutionError(f"child exited without result (exitcode={proc.exitcode}); if it ran out of memory, "
                                         "raise NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB (default 1024) or "
                                         "NOTEBOOK_API_ISOLATE_MEMORY_LIMIT_MB") from None
        if status == "ok":
            outcome = "completed"
            return payload
        outcome = "memory_limit_exceeded" if str(payload).startswith("memory limit exceeded") else "error"
        failure = IsolatedExecutionError(payload)
        failure.location = getattr(payload, "location", None)  # type: ignore[attr-defined]
        failure.error_type = getattr(payload, "error_type", None)  # type: ignore[attr-defined]
        raise failure
    finally:
        pid = proc.pid
        if outcome != "completed":
            # A call that ends while its child is still starting finds no group to kill: the child has not reached
            # setsid(). It could still create the group and start descendants after that, so stop the child itself
            # first; whatever it started by then is in its group, which is killed next. (Reaping shares the fork lock.)
            _kill_process_group(pid)
            with _FORK_LOCK:
                if proc.is_alive():
                    proc.kill()
                    proc.join(5)
        _kill_process_group(pid, wait_seconds=5.0)  # the whole group is dead before its scratch directory goes
        _remove_created_temp_paths(scratch_dir)  # read the journal before the scratch directory holding it goes
        with _ACTIVE_LOCK:
            exclusive = alone_at_start and _CALL_STARTS[0] == starts_at_begin and set(_ACTIVE) <= {pid}
        _remove_unjournaled_temp_entries(scratch_dir, temp_before, began_wall, exclusive)
        _remove_call_scratch_dir(scratch_dir)
        if pid is not None:
            _remove_call_user_files(_CALL_UID_BASE + pid)

        try:
            # multiprocessing's Process.start() reaps *every* finished child
            # (_cleanup); doing that while another thread join()s/close()s its
            # own child makes waitpid fail with ECHILD ("Cannot close a process
            # while it is still running"). Reaping shares the fork lock.
            with _FORK_LOCK:
                if proc.is_alive():
                    proc.terminate()
                    proc.join(2)
                    if proc.is_alive():
                        proc.kill()
                if proc.pid is not None:
                    proc.join()
                    proc.close()
        finally:
            with _ACTIVE_LOCK:
                _ACTIVE.pop(pid, None)
        child_conn.close()
        parent_conn.close()
        _record_outcome(outcome)
        _emit_event("finished", execution_id, started, outcome=outcome, exitcode=exitcode)


def _save_coverage() -> bool:
    """Write coverage.py's data for this process before it leaves through os._exit, which skips atexit
    and multiprocessing's own save. Does nothing (False) unless coverage is measuring this process."""
    if "coverage" not in sys.modules:
        return False
    try:
        current = sys.modules["coverage"].Coverage.current()
        if current is None:
            return False
        current.stop()
        current.save()
        return True
    except Exception:  # noqa: BLE001 - measurement must never change how a worker stops
        return False


def _worker_main(conn: Any, handler: Callable[[Any], Any], memory_limit_mb: float | None,
                 cpu_limit_seconds: float | None) -> None:
    global _ACTIVE_LOCK, _FORK_LOCK
    # Daemonic (so the app's exit reaps us) yet allowed its own children.
    mp.current_process()._config["daemon"] = False
    if hasattr(os, "setsid"):
        try:
            os.setsid()
        except OSError:
            pass
    hide_protected_paths()  # before scrubbing: the paths come from credential-named variables
    scrub_service_secrets()
    _close_inherited_descriptors([conn.fileno()])
    # Forked from the app: forget its children and any lock held at fork time.
    _ACTIVE_LOCK = threading.Lock()
    _FORK_LOCK = threading.Lock()
    _ACTIVE.clear()
    _WORKERS.clear()

    def _stop(*_: Any) -> None:
        terminate_active_processes(0.5)
        _save_coverage()
        os._exit(0)

    signal.signal(signal.SIGTERM, _stop)
    while True:
        try:
            message = _ipc_recv_frame(conn)
        except (EOFError, _IpcProtocolError, _IpcDeadlineError, OSError):
            return  # parent gone, or it sent something that is not a frame: stop serving
        if message.get("type") == "close":
            return
        timeout = message.get("timeout")
        if message.get("type") != "request" or set(message) != {"v", "type", "payload", "timeout"} \
                or (timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float)))):
            return
        payload = message["payload"]
        try:
            # Every request runs in a fresh child forked from this idle worker,
            # so nothing a request does to its state survives it.
            reply = {"type": "reply", "status": "ok",
                     "value": run_isolated(handler, args=(payload,), timeout=timeout,
                                           memory_limit_mb=memory_limit_mb, cpu_limit_seconds=cpu_limit_seconds)}
        except IsolatedExecutionTimeout as exc:
            reply = {"type": "reply", "status": "timeout", "value": str(exc)}
        except IsolatedExecutionError as exc:
            reply = {"type": "reply", "status": "error", "value": str(exc)}
        try:
            _ipc_send_frame(conn, reply, _ipc_max_result_bytes())
        except Exception:  # noqa: BLE001 - result outside the wire protocol, or too large
            _ipc_send_frame(conn, {"type": "reply", "status": "error", "value": "result could not be serialized"})


class WarmWorkerBusy(IsolatedExecutionError):
    """The warm worker is serving another call; the caller runs this one the ordinary way."""


_WARM_SETUP_SUFFIX = "-setup"  # the journals of the shared temp entries the worker's own setup made, kept apart from a call's
_WARM_SNAPSHOT_BYTES = 32 * 1024 * 1024  # file contents the worker keeps in memory to put its scratch folder back after a call


def _warm_entry(path: str, room: int) -> tuple:
    """(kind, mode, content or link target, identity) of one entry, never following a link. The identity includes the
    change time, which unlike the modification time a program cannot set back."""
    info = os.lstat(path)
    mode = stat.S_IMODE(info.st_mode)
    if stat.S_ISLNK(info.st_mode):
        return ("l", mode, os.readlink(path), None)
    if stat.S_ISDIR(info.st_mode):
        return ("d", mode, None, None)
    content = None
    if stat.S_ISREG(info.st_mode) and info.st_size <= room:
        with open(path, "rb") as handle:
            content = handle.read()
    return ("f" if stat.S_ISREG(info.st_mode) else "o", mode, content, (info.st_ino, info.st_size, info.st_ctime_ns))


def _warm_scan(root: str | None) -> "dict[str, tuple]":
    """Every entry under `root`, folders before what they hold, as {relative path: _warm_entry(...)}."""
    found: dict[str, tuple] = {}
    if not root:
        return found
    room = _WARM_SNAPSHOT_BYTES
    for folder, folders, files in os.walk(root):
        for name in folders + files:
            path = os.path.join(folder, name)
            try:
                entry = _warm_entry(path, room)
            except OSError:
                continue
            if entry[0] == "f" and entry[2] is not None:
                room -= len(entry[2])
            found[os.path.relpath(path, root)] = entry
    return found


def _warm_chmod(path: str, mode: int) -> None:
    """chmod only when the mode differs: a folder the worker does not own (the call's scratch folder belongs to the
    server's user) cannot be changed, and does not need to be when it is already as it was."""
    if stat.S_IMODE(os.lstat(path).st_mode) != mode:
        os.chmod(path, mode)


def _warm_delete(path: str) -> None:
    """Remove a file, a link (not its target) or a whole folder, including folders a call made unreadable."""
    if os.path.isdir(path) and not os.path.islink(path):
        _warm_chmod(path, 0o700)
        for name in os.listdir(path):
            _warm_delete(os.path.join(path, name))
        os.rmdir(path)
    else:
        os.unlink(path)


def _warm_put_back(path: str, entry: tuple) -> bool:
    """Make `path` what `entry` says it was. False when its content was too big to keep and it is no longer the same file."""
    kind, mode, content, identity = entry
    info = os.lstat(path) if os.path.lexists(path) else None
    if kind == "l":
        if info is None or not stat.S_ISLNK(info.st_mode) or os.readlink(path) != content:
            if info is not None:
                _warm_delete(path)
            os.symlink(content, path)
        return True
    if kind == "d":
        if info is None or not stat.S_ISDIR(info.st_mode):
            if info is not None:
                _warm_delete(path)
            os.mkdir(path)
        _warm_chmod(path, mode)
        return True
    same = info is not None and (info.st_ino, info.st_size, info.st_ctime_ns) == identity
    if content is None:
        return same
    if info is not None and (not stat.S_ISREG(info.st_mode) or info.st_ino != identity[0] or info.st_nlink != 1):
        _warm_delete(path)
        info = None
    if info is not None:
        _warm_chmod(path, mode | 0o600)
        with open(path, "rb") as handle:
            if handle.read(len(content) + 1) == content:
                _warm_chmod(path, mode)
                return True
    with open(path, "wb") as handle:  # in place when it is still the setup's own file, which the notebook may hold open
        handle.write(content)
    _warm_chmod(path, mode)
    return True


def _warm_restore(root: str | None, pristine: "dict[str, tuple]") -> bool:
    """Put the scratch folder back as the worker's own setup left it: what a call added is removed, what it changed is
    rewritten. Only safe once nothing the call started is running. False when something could not be put back (the
    worker is then dropped, and the next call starts a new one)."""
    if not root:
        return True
    ok = True
    folders = [""] + [relative for relative, entry in pristine.items() if entry[0] == "d"]
    for relative in folders:  # parents first, so each folder is a real, readable one before what it holds is looked at
        path = os.path.join(root, relative) if relative else root
        try:
            if relative:
                ok = _warm_put_back(path, pristine[relative]) and ok
            mode = stat.S_IMODE(os.lstat(path).st_mode)
            if mode & 0o700 != 0o700:
                _warm_chmod(path, mode | 0o700)
            names = os.listdir(path)
        except OSError:
            try:
                foreign = os.lstat(path).st_uid != os.getuid()  # the server's own bookkeeping folder: the call cannot have changed it
            except OSError:
                foreign = False
            ok = ok and foreign
            continue
        for name in names:
            if os.path.join(relative, name) not in pristine:
                try:
                    _warm_delete(os.path.join(path, name))
                except OSError:
                    ok = False
    for relative, entry in pristine.items():
        if entry[0] != "d":
            try:
                ok = _warm_put_back(os.path.join(root, relative), entry) and ok
            except OSError:
                ok = False
    for relative in reversed(folders[1:]):
        try:
            _warm_chmod(os.path.join(root, relative), pristine[relative][1])
        except OSError:
            ok = False
    return ok


def _warm_temp_names() -> "dict[str, set]":
    names: dict[str, set] = {}
    for root in {*_CALL_TEMP_ROOTS, _warm_scratch_root()}:
        try:
            names[root] = set(os.listdir(root))
        except OSError:
            pass
    return names


def _warm_scratch_root() -> str:
    import tempfile

    return tempfile.gettempdir()  # the worker's TMPDIR: its own scratch folder


def _warm_remove_new_temp_entries(before: "dict[str, set]", server_uid: "int | None" = None) -> None:
    """What a call left in the temporary folders is gone before the next one starts. The worker's own scratch folder is its
    to clean. A shared root (/tmp and the like) is also written to by other processes, so an entry that appeared there is
    removed only when nothing else can have made it: the root is this worker's private overlay, or the entry belongs to the uid
    the worker runs as while the server runs as another (`server_uid`). Anything else is left, never guessed at."""
    import shutil

    own = os.path.realpath(_warm_scratch_root())
    private = _PRIVATE_TEMP_MODE == "overlay"
    dedicated = os.getuid() if server_uid is not None and os.getuid() != server_uid else None
    for root, names in _warm_temp_names().items():
        shared = os.path.realpath(root) != own
        for name in names - before.get(root, set()):
            path = os.path.join(root, name)
            try:
                if shared and not private and (dedicated is None or os.lstat(path).st_uid != dedicated):
                    continue
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    os.unlink(path)
            except OSError:
                pass


def _proc_table() -> "dict[int, tuple]":
    """{pid: (ppid, session, resident MB)} for every live, non-zombie process /proc lists."""
    table: dict[int, tuple] = {}
    page = os.sysconf("SC_PAGE_SIZE") / (1024 * 1024)
    try:
        names = os.listdir("/proc")
    except OSError:
        return table
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat") as handle:
                fields = handle.read().rsplit(")", 1)[1].split()
            if fields[0] != "Z":  # state, ppid, pgrp, session; the resident pages are field 21 (index 21 after the name)
                table[int(name)] = (int(fields[1]), int(fields[3]), int(fields[21]) * page)
        except (OSError, IndexError, ValueError):
            continue
    return table


def _tree_rss_mb(root: int) -> float | None:
    """Resident memory of process `root` and every process descended from it, as /proc numbers them."""
    table = _proc_table()
    if root not in table:
        return None
    children: dict[int, list] = {}
    for pid, (ppid, _, _) in table.items():
        children.setdefault(ppid, []).append(pid)
    total, stack = 0.0, [root]
    while stack:
        pid = stack.pop()
        total += table[pid][2]
        stack.extend(children.get(pid, ()))
    return total


def _warm_guard_memory(writer: Any, headroom_mb: float, limit: int) -> None:
    """A thread of the call that stops it when the resident memory of the call and everything it started grows by more than
    `headroom_mb`; the worker's address-space cap is the hard limit, this one reports the call's
    memory in the same words as an ordinary call."""
    try:
        me = int(os.readlink("/proc/self"))  # this process as /proc numbers it (a PID namespace renumbers it)
        start = _tree_rss_mb(me)
    except (OSError, ValueError):
        return
    if start is None:
        return

    def watch() -> None:
        while True:
            time.sleep(0.05)
            used = _tree_rss_mb(me)
            if used is not None and used - start > headroom_mb:
                try:
                    _ipc_send_frame(writer, {"type": "error", "message": "memory limit exceeded" + _MEMORY_HINT
                                             + f" (this call grew by more than {headroom_mb:g} MB)"}, limit)
                finally:
                    _save_coverage()
                    os._exit(0)

    threading.Thread(target=watch, daemon=True).start()


def _warm_kill_call(pid: int) -> None:
    """End the call process itself. What it started is ended by the server, which can signal the worker's whole session
    (the worker's own confinement does not let it signal other groups)."""
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def _shut_down_joblib_pool() -> None:
    """Stop the workers joblib (`n_jobs`) keeps for reuse after the setup. The server ends every process left in the warm
    worker's session after a call, and joblib reported workers killed that way with tracebacks. It starts new ones on demand."""
    for name in ("joblib.externals.loky.reusable_executor", "loky.reusable_executor"):
        executor = getattr(sys.modules.get(name), "_executor", None)
        if executor is None:
            continue
        try:
            executor.shutdown(wait=True)
        except Exception as exc:  # noqa: BLE001 - tidying up must not stop the worker from serving
            print(f"could not shut down joblib's workers after the setup: {exc}", file=sys.stderr)


def _warm_serve(setup: Any, resolve: Any, cpu_limit_seconds: float | None, headroom_mb: float = 0.0, reseed_numpy: bool = True,
                server_uid: "int | None" = None) -> None:
    """The warm worker's body, run by `_child` after the usual confinement. It runs `setup` once (the notebook's own
    top-level code, which a call would otherwise repeat), then serves one call at a time, each in a fresh process
    forked from here: whatever a call changes in memory or on disk is gone with it."""
    import tempfile

    conn = _CHILD_PROGRESS["conn"]
    if setup is not None:
        setup()
        _shut_down_joblib_pool()
    temp = tempfile.gettempdir()
    scratch = temp if os.path.basename(temp).startswith("n2a-call-") else None  # the worker's own scratch folder
    if scratch:  # what the setup made in a shared temp root stays while the worker lives; each call starts its own journal
        for name in (_CREATED_JOURNAL, _COMMANDS_JOURNAL):
            try:
                os.rename(os.path.join(scratch, name), os.path.join(scratch, name + _WARM_SETUP_SUFFIX))
            except FileNotFoundError:
                pass
    pristine = _warm_scan(scratch)
    try:
        own = int(os.readlink("/proc/self"))  # as /proc numbers it: the server keeps this process when it ends a call's processes
    except (OSError, ValueError):
        own = 0
    _ipc_send_frame(conn, {"type": "ready", "pid": own})
    limit = _ipc_max_result_bytes()
    before = _warm_temp_names()
    calls = (conn, resolve, cpu_limit_seconds, headroom_mb, reseed_numpy, server_uid, scratch, pristine, limit, before)
    if not _gnu_openmp_loaded():
        _warm_serve_calls(*calls)
        return
    # GNU OpenMP (XGBoost, LightGBM, scikit-learn, PyTorch) keeps its pool of threads with the thread that used it, and a
    # process forked from that very thread waits for ever for threads it did not inherit: a model trained by the setup could
    # not predict. So fork the calls from another thread, in the setup's context (decimal precision, numpy.seterr); in the
    # call the forking thread is the main one. Only here, because an object tied to its thread (an SQLite connection the
    # setup opened) cannot be used from another.
    failure: list[BaseException] = []

    def serve() -> None:
        try:
            _warm_serve_calls(*calls)
        except BaseException as exc:  # noqa: BLE001 - raised again below, in the worker's main thread
            failure.append(exc)

    server = threading.Thread(target=contextvars.copy_context().run, args=(serve,), name="n2a-warm-serve")
    server.start()
    server.join()
    if failure:
        raise failure[0]


def _gnu_openmp_loaded() -> bool:
    """Whether this process has loaded libgomp, under any name a wheel gives its own copy; True when that cannot be read."""
    try:
        with open("/proc/self/maps", encoding="utf-8", errors="replace") as handle:
            return "libgomp" in handle.read()
    except OSError:
        return True


def _warm_serve_calls(conn: Any, resolve: Any, cpu_limit_seconds: float | None, headroom_mb: float, reseed_numpy: bool,
                      server_uid: "int | None", scratch: "str | None", pristine: Any, limit: int, before: Any) -> None:
    """The warm worker's loop: one call at a time, until the server closes the connection."""
    while True:
        try:
            message = _ipc_recv_frame(conn)
        except (EOFError, _IpcProtocolError, _IpcDeadlineError, OSError):
            return
        if message.get("type") == "restore":  # the server has ended everything the last call started, so nothing can write any more
            _warm_remove_new_temp_entries(before, server_uid)
            _ipc_send_frame(conn, {"type": "restored", "ok": _warm_restore(scratch, pristine)})
            continue
        if message.get("type") == "abort":  # for a call that has already answered
            continue
        if message.get("type") != "call":
            return
        timeout = message.get("timeout")
        reader, writer = mp.Pipe(duplex=False)
        pid = os.fork()
        if pid == 0:  # the call
            try:
                reader.close()
                conn.close()
                _CHILD_PROGRESS["conn"] = None
                try:
                    _deny_new_sessions()  # from here on the call and what it starts cannot leave the worker's session
                    if reseed_numpy and "numpy" in sys.modules:  # a forked call would otherwise draw the same numbers as the last
                        sys.modules["numpy"].random.seed(int.from_bytes(os.urandom(4), "big"))
                    if cpu_limit_seconds:
                        _apply_cpu_limit(cpu_limit_seconds)
                    if headroom_mb > 0:
                        _warm_guard_memory(writer, headroom_mb, limit)
                    result: dict = {"type": "ok", "value": resolve(message["spec"])()}
                    try:
                        _ipc_send_frame(writer, result, limit)
                    except _IpcSerializationError as exc:
                        _ipc_send_frame(writer, {"type": "error", "message": f"result could not be serialized: {exc}"})
                except MemoryError:
                    _ipc_send_frame(writer, {"type": "error", "message": "memory limit exceeded" + _MEMORY_HINT})
                except BaseException as exc:  # noqa: BLE001 - report everything to the server
                    failure = {"type": "error", "message": f"{type(exc).__name__}: {_explain_cpu_kill(str(exc))}"[:4096], "error_type": type(exc).__name__}
                    where = _notebook_failure_location(exc)
                    if where:
                        failure["location"] = where
                    _ipc_send_frame(writer, failure)
            finally:
                _save_coverage()
                os._exit(0)
        writer.close()
        reply: dict
        try:
            deadline = None if not timeout else time.monotonic() + float(timeout)
            try:
                while True:  # until the call answers; a "cancel" from the server ends it early
                    wait = 0.5 if deadline is None else max(0.0, min(0.5, deadline - time.monotonic()))
                    ready = mp.connection.wait([reader, conn], wait)
                    if conn in ready:
                        try:
                            aborted = _ipc_recv_frame(conn).get("reason")
                        except (EOFError, _IpcProtocolError):
                            return
                        if aborted in ("cancel", "timeout"):
                            raise _IpcDeadlineError(aborted, cancelled=aborted == "cancel")
                    if reader in ready:
                        break
                    if deadline is not None and time.monotonic() >= deadline:
                        raise _IpcDeadlineError("deadline")
                outcome = _ipc_recv_frame(reader, limit, deadline)
                kind = outcome.get("type")
                if kind == "ok":
                    reply = {"type": "reply", "status": "ok", "value": outcome.get("value")}
                elif kind == "error" and isinstance(outcome.get("message"), str):
                    reply = {"type": "reply", "status": "error", "value": outcome["message"]}
                    for key in ("location", "error_type"):
                        if isinstance(outcome.get(key), str):
                            reply[key] = outcome[key]
                else:
                    reply = {"type": "reply", "status": "error", "value": "call sent an invalid message"}
            except _IpcDeadlineError as exc:
                if exc.cancelled:
                    reply = {"type": "reply", "status": "cancelled", "value": "execution cancelled"}
                else:
                    reply = {"type": "reply", "status": "timeout", "value": f"execution exceeded {timeout}s timeout"}
            except (EOFError, _IpcProtocolError):
                text = "call exited without a result"
                try:
                    _, status = os.waitpid(pid, 0)
                    if os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGXCPU:
                        text = "CPU limit exceeded" + _CPU_HINT
                    elif os.WIFSIGNALED(status):
                        text = f"call was killed (signal {os.WTERMSIG(status)}); its CPU use, memory or an outside kill may be the cause"
                except OSError:
                    pass
                reply = {"type": "reply", "status": "error", "value": text}
        finally:
            _warm_kill_call(pid)  # the call and everything it started: none of it can leave the group
            try:
                os.waitpid(pid, 0)
            except OSError:
                pass
            reader.close()
        try:
            _ipc_send_frame(conn, reply, limit)
        except Exception:  # noqa: BLE001 - a result outside the wire protocol
            _ipc_send_frame(conn, {"type": "reply", "status": "error", "value": "result could not be serialized"})


class WarmWorker:
    """A confined process that has already run the notebook's top-level code (opt-in), and serves calls from it.

    It is started like any isolated call (same confinement, limits and scratch folders) and runs ``setup`` once;
    each call then runs in a fresh process forked from it, so changes a call makes to variables or files do not reach
    the next call. It serves one call at a time: while it is busy ``call`` raises WarmWorkerBusy and the caller runs
    the call the ordinary way, so concurrent calls never share a process. Any failure (timeout, cancel, crash, out of
    memory) discards the worker, and the next call starts a new one. ``spec`` (JSON) is turned into the function to
    run by ``resolve``, which runs inside the worker."""

    def __init__(self, setup: Any, resolve: Any, *, cpu_limit_seconds: float | None = None, max_file_mb: float | None = None,
                 max_open_files: float | None = None, max_child_processes: float | None = None,
                 startup_timeout: float = 600.0, rss_headroom_mb: float | None = None,
                 reseed_numpy: bool = True, queue_seconds: float = 30.0) -> None:
        self._setup, self._resolve = setup, resolve
        self._cpu, self._max_file_mb, self._max_open_files = cpu_limit_seconds, max_file_mb, max_open_files
        self._max_child_processes = max_child_processes
        self._startup_timeout = startup_timeout
        self._rss_headroom_mb = rss_headroom_mb
        self._reseed_numpy = reseed_numpy
        self._queue_seconds = queue_seconds
        self._lock = threading.Lock()
        self._proc: Any = None
        self._conn: Any = None
        self._scratch: str | None = None
        self._base_rss: float | None = None
        self._worker_pid = 0
        self._grace = 2.0
        self.starts = 0

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.is_alive()

    def _headroom(self) -> float:
        return _limit_value("NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB") if self._rss_headroom_mb is None else float(self._rss_headroom_mb)

    def _start(self, cancel_event: Any) -> None:
        if "fork" not in mp.get_all_start_methods():
            raise IsolatedExecutionError("warm workers are not supported on this platform (no \"fork\" start method)")
        hide_service_secrets_in_proc_environ()
        ctx = _context()
        parent_conn, child_conn = ctx.Pipe(duplex=True)
        scratch = _make_call_scratch_dir()
        limit = _ipc_max_result_bytes()
        proc = ctx.Process(  # type: ignore[attr-defined]
                           target=_child, args=(child_conn, _warm_serve, (self._setup, self._resolve, self._cpu, self._headroom(), self._reseed_numpy, os.getuid()), {}, None, None,
                                                self._max_file_mb, self._max_open_files, self._max_child_processes, limit, scratch),
                           daemon=True)
        with _FORK_LOCK:
            restrict_process_inspection()
            proc.start()
        child_conn.close()
        self._proc, self._conn, self._scratch, self._base_rss = proc, parent_conn, scratch, None
        self.starts += 1
        with _ACTIVE_LOCK:
            _WORKERS[proc.pid] = self
        deadline = time.monotonic() + self._startup_timeout
        try:
            while True:
                try:
                    message = _ipc_recv_frame(parent_conn, limit, deadline, cancel_event)
                except _IpcDeadlineError as exc:
                    if exc.cancelled:
                        raise IsolatedExecutionCancelled("execution cancelled") from None
                    raise IsolatedExecutionError(f"the warm worker did not become ready within {self._startup_timeout:g}s") from None
                except (EOFError, _IpcProtocolError):
                    raise IsolatedExecutionError("the warm worker exited while starting") from None
                if message.get("type") == "ready":
                    reported = message.get("pid")
                    self._worker_pid = reported if isinstance(reported, int) else 0
                    break
                kind, payload = _ipc_parse_child_message(message)
                if kind == "error":
                    raise IsolatedExecutionError(str(payload))
                if kind == "ok":
                    raise IsolatedExecutionError("the warm worker stopped while starting")
        except BaseException:
            self._discard()
            raise
        self._base_rss = _group_rss_mb(proc.pid)

    def _discard(self) -> None:
        proc, conn, scratch = self._proc, self._conn, self._scratch
        self._proc = self._conn = self._scratch = None
        if proc is None:
            return
        pid = proc.pid
        with _ACTIVE_LOCK:
            _WORKERS.pop(pid, None)
        try:
            _kill_process_group(pid)  # nothing to kill yet when the worker has not reached its own group
            with _FORK_LOCK:
                if proc.is_alive():
                    proc.kill()
                    proc.join(5)
            _kill_process_group(pid, wait_seconds=5.0)
            proc.join(1)
        except (OSError, ValueError):
            pass
        try:
            conn.close()
        except OSError:
            pass
        _remove_created_temp_paths(scratch)
        _remove_created_temp_paths(scratch, _CREATED_JOURNAL + _WARM_SETUP_SUFFIX)
        _remove_call_scratch_dir(scratch)

    def _sweep(self) -> bool:
        """End every process the calls started: all of the worker's session except the worker itself. They cannot have left
        the session (setsid and setpgid fail for them), so none survives to see the next call's data. False when some
        may still be running."""
        proc = self._proc
        if proc is None or not os.path.isdir("/proc"):
            return False
        keep = {proc.pid, self._worker_pid}
        deadline = time.monotonic() + 5.0
        while True:  # a process that was forking when the signal arrived shows up a moment later
            victims = [pid for pid, (_, session, _) in _proc_table().items() if session == proc.pid and pid not in keep]
            if not victims:
                return True
            if time.monotonic() >= deadline:
                return False
            for pid in victims:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            time.sleep(0.01)

    def _clean_up_after_call(self, temp_before: "dict[str, set] | None" = None, began: float = 0.0) -> None:
        """End what the call left running, and only then have the worker put its files back: a process still alive could
        write after the restore. A worker that cannot be made clean is dropped, never reused."""
        clean = False
        reason = "calls_left_running"
        try:
            if self._sweep():
                reason = "files_not_put_back"
                # Before the restore empties the call's journals: what they say it made in a shared temp root, as after an
                # ordinary call (nothing to do when those roots are private to the worker).
                _remove_created_temp_paths(self._scratch)
                _remove_unjournaled_temp_entries(self._scratch, temp_before, began, False)
                self._conn.send_bytes(_ipc_encode_frame({"type": "restore"}))
                answer = _ipc_recv_frame(self._conn, _ipc_max_result_bytes(), time.monotonic() + 30.0, None)
                clean = answer.get("type") == "restored" and answer.get("ok") is True
        except (EOFError, OSError, _IpcProtocolError, _IpcDeadlineError) as exc:
            reason = f"worker_gone_{type(exc).__name__}"
        if not clean:
            _log_safely("warning", "isolated_execution warm_worker_dropped reason=%s", reason)  # the next call starts (and trains) again
            self._discard()

    def start(self, cancel_event: Any = None) -> None:
        """Run the setup now, so that the first call does not wait for it. Nothing to do when the worker is running."""
        with self._lock:
            if not self.running:
                self._discard()
                self._start(cancel_event)

    def call(self, spec: Any, timeout: float | None = None, cancel_event: Any = None) -> Any:
        queue_until = time.monotonic() + (self._queue_seconds if not timeout else min(self._queue_seconds, timeout))
        while not self._lock.acquire(timeout=0.05):  # one call at a time: a second one waits its turn
            if cancel_event is not None and cancel_event.is_set():
                raise IsolatedExecutionCancelled("cancelled while waiting for the warm worker")
            if time.monotonic() >= queue_until:
                raise WarmWorkerBusy("the warm worker is serving another call")
        try:
            if not self.running:
                self._discard()
                self._start(cancel_event)
            limit = _ipc_max_result_bytes()
            temp_before, began = _temp_root_snapshot(), time.time()
            try:
                self._conn.send_bytes(_ipc_encode_frame({"type": "call", "spec": spec, "timeout": timeout}))
            except (OSError, _IpcProtocolError) as exc:
                _log_safely("warning", "isolated_execution warm_worker_dropped reason=send_%s", type(exc).__name__)
                self._discard()
                raise IsolatedExecutionError(f"the call could not be sent to the warm worker: {exc}") from None
            deadline = None if not timeout else time.monotonic() + timeout
            aborted = None  # "timeout" or "cancel": the call was told to stop and the worker is expected to say so
            abort_by = 0.0
            try:
                while not self._conn.poll(0.05):
                    now = time.monotonic()
                    if aborted is None:
                        if cancel_event is not None and cancel_event.is_set():
                            aborted = "cancel"
                        elif deadline is not None and now >= deadline:
                            aborted = "timeout"
                        if aborted:  # the worker ends the call and goes on serving; processes it started are ended here
                            self._conn.send_bytes(_ipc_encode_frame({"type": "abort", "reason": aborted}))
                            self._sweep()
                            abort_by = time.monotonic() + self._grace + 1.0
                    elif now > abort_by:
                        raise IsolatedExecutionError("warm worker did not stop the call")  # only a worker that does not answer is dropped
                    if not self.running:
                        break
                message = _ipc_recv_frame(self._conn, limit, time.monotonic() + 30.0, None)
            except (EOFError, _IpcProtocolError, _IpcDeadlineError, OSError) as exc:
                _log_safely("warning", "isolated_execution warm_worker_dropped reason=no_result_%s", type(exc).__name__)
                self._discard()
                raise IsolatedExecutionError("warm worker exited without a result") from None
            except IsolatedExecutionError:
                self._discard()
                raise
            self._clean_up_after_call(temp_before, began)
            status, value = message.get("status"), message.get("value")
            if message.get("type") != "reply" or status not in ("ok", "timeout", "error", "cancelled") or (status != "ok" and not isinstance(value, str)):
                self._discard()
                raise IsolatedExecutionError("warm worker sent an invalid message")
            if status == "ok":
                return value
            if status == "timeout":  # the worker ended that one call itself and is ready for the next
                raise IsolatedExecutionTimeout(value)
            if status == "cancelled":
                raise IsolatedExecutionCancelled(value)
            failure = IsolatedExecutionError(_ChildErrorText(value))
            place, name = message.get("location"), message.get("error_type")
            failure.location = place[:200] if isinstance(place, str) else None  # type: ignore[attr-defined]
            failure.error_type = name if isinstance(name, str) and len(name) <= 100 and name.isidentifier() and name.isascii() else None  # type: ignore[attr-defined]
            raise failure
        finally:
            self._lock.release()

    def close(self) -> None:
        with self._lock:
            self._discard()


class IsolatedWorker:
    """A warm helper process that serves many requests (opt-in; not used by default).

    ``handler`` is fixed when the worker starts (it is inherited by fork, never
    pickled); requests are JSON-compatible payloads (framed, never pickled). Each request runs through
    ``run_isolated`` in a fresh child forked from the idle worker, so state
    never carries over between requests and the memory/CPU/timeout semantics
    are identical to the per-call path. The worker keeps only the startup cost
    (a small single-threaded process instead of forking the whole app). Any
    worker failure (crash, timeout, protocol error) kills it, and the next
    request starts a fresh one. One request at a time per worker.
    """

    def __init__(self, handler: Callable[[Any], Any], *, memory_limit_mb: float | None = None,
                 cpu_limit_seconds: float | None = None, startup_grace_seconds: float = 2.0) -> None:
        self._handler = handler
        self._memory_limit_mb = memory_limit_mb
        self._cpu_limit_seconds = cpu_limit_seconds
        self._grace = startup_grace_seconds
        self._lock = threading.Lock()
        self._proc: Any = None
        self._conn: Any = None
        self.starts = 0

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.is_alive()

    def _start(self) -> None:
        if "fork" not in mp.get_all_start_methods():
            raise IsolatedExecutionError('isolated workers are not supported on this platform (no "fork" start method)')
        hide_service_secrets_in_proc_environ()
        restrict_process_inspection()
        ctx = _context()
        parent_conn, child_conn = ctx.Pipe(duplex=True)
        proc = ctx.Process(target=_worker_main, daemon=True,
                           args=(child_conn, self._handler, self._memory_limit_mb, self._cpu_limit_seconds))
        proc.start()
        child_conn.close()
        self._proc, self._conn = proc, parent_conn
        self.starts += 1
        with _ACTIVE_LOCK:
            _WORKERS[proc.pid] = self

    def _discard(self) -> None:
        proc, conn, self._proc, self._conn = self._proc, self._conn, None, None
        if proc is None:
            return
        with _ACTIVE_LOCK:
            _WORKERS.pop(proc.pid, None)
        try:
            if proc.is_alive():
                proc.terminate()
                proc.join(self._grace)
                if proc.is_alive():
                    proc.kill()
            _kill_process_group(proc.pid)
            proc.join()
            proc.close()
        except (OSError, ValueError):
            pass
        try:
            conn.close()
        except OSError:
            pass

    def request(self, payload: Any, timeout: float | None = None) -> Any:
        try:
            frame = _ipc_encode_frame({"type": "request", "payload": payload, "timeout": timeout})
        except _IpcProtocolError as exc:
            raise IsolatedExecutionError(f"request payload cannot be sent to the worker: {exc}") from None
        with self._lock:
            if not self.running:
                self._discard()
                self._start()
            try:
                self._conn.send_bytes(frame)
                deadline = None if not timeout else time.monotonic() + timeout + self._grace + 1.0
                try:
                    message = _ipc_recv_frame(self._conn, _ipc_max_result_bytes(), deadline)
                except _IpcDeadlineError:
                    raise IsolatedExecutionTimeout(f"worker did not answer within {timeout}s") from None
                except _IpcProtocolError:
                    raise IsolatedExecutionError("worker sent an invalid message") from None
                status, value = message.get("status"), message.get("value")
                if message.get("type") != "reply" or set(message) != {"v", "type", "status", "value"} \
                        or status not in ("ok", "timeout", "error") or (status != "ok" and not isinstance(value, str)):
                    raise IsolatedExecutionError("worker sent an invalid message")
            except IsolatedExecutionError:
                self._discard()
                raise
            except (EOFError, OSError):
                self._discard()
                raise IsolatedExecutionError("worker exited without a result") from None
            if status == "ok":
                return value
            if status == "timeout":
                raise IsolatedExecutionTimeout(value)
            raise IsolatedExecutionError(value)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None and self.running:
                try:
                    self._conn.send_bytes(_ipc_encode_frame({"type": "close"}))
                    self._proc.join(self._grace)
                except (OSError, ValueError):
                    pass
            self._discard()
