import ast
import builtins
import datetime
import email.utils
import functools
import inspect
import re
import threading
import typing
from pathlib import Path

from backend.exporters.non_finite import _nb_non_finite_results, _nb_result_number, _nb_schema_refs

# Top-level names the generated app itself defines. A notebook function
# sharing one of these names would be emitted as `def <name>(...)`,
# rebinding the real one at module-load time -- most dangerously
# "verify_api_key": every endpoint defined *after* such a collision gets
# `Depends(verify_api_key)` resolved (at def-statement time) against the
# notebook's own function instead of the real auth guard, silently
# disabling API-key authentication for the rest of the app with no error
# anywhere. Rejecting these outright avoids ever emitting that endpoint
# ordering trap.
_WARM_WORKER_SOURCE = """
_WARM = None
_WARM_LOCK = threading.Lock()


def _warm_spec(call):
    # NOTEBOOK_API_ISOLATE_WARM: a plain call of one of the notebook's synchronous functions with arguments that can be
    # pickled is served by the warm worker; anything else runs the ordinary way.
    if not (ISOLATE_WARM and ISOLATE_EXECUTION):
        return None
    call = getattr(call, '__wrapped__', call)  # _shield_exit's wrapper: the partial of the notebook function inside it
    if not isinstance(call, functools.partial):
        return None
    function = call.func
    name = getattr(function, '__name__', None)
    if not name or getattr(notebook_module, name, None) is not function:
        return None
    if inspect.iscoroutinefunction(function) or inspect.isgeneratorfunction(function) or inspect.isasyncgenfunction(function):
        return None
    try:
        import base64 as _b64
        import pickle as _pickle
        data = _b64.b64encode(_pickle.dumps((call.args, call.keywords), protocol=4)).decode('ascii')
    except Exception:
        return None
    return {'fn': name, 'args': data} if len(data) <= 4_000_000 else None


def _warm_resolve(spec):
    import base64 as _b64
    import pickle as _pickle
    function = getattr(notebook_module, spec['fn'])
    args, kwargs = _pickle.loads(_b64.b64decode(spec['args']))
    return functools.partial(_isolated_result, _shield_exit(functools.partial(function, *args, **kwargs)))


def _warm_setup():
    state = getattr(notebook_module, '_nb_confined_state', None)
    if state is not None:
        state.initialize()


_WARM_WAITING = [0]
_WARM_WAIT_LOCK = threading.Lock()


def _warm_acquire_slot(limit, cancel_event=None):
    # A process slot for a call the warm worker will serve. When all are taken the call waits for one, for at most
    # NOTEBOOK_API_ISOLATE_WARM_QUEUE_SECONDS (and never past its own time limit), with at most
    # NOTEBOOK_API_ISOLATE_WARM_QUEUE_MAX calls waiting; False (a 503) when the queue is full or the wait runs out.
    if _ISOLATE_SLOTS.acquire(blocking=False):
        return True
    with _WARM_WAIT_LOCK:
        if _WARM_WAITING[0] >= ISOLATE_WARM_QUEUE_MAX:
            return False
        _WARM_WAITING[0] += 1
    try:
        wait = ISOLATE_WARM_QUEUE_SECONDS if not limit else min(ISOLATE_WARM_QUEUE_SECONDS, limit)
        until = time.monotonic() + wait
        while time.monotonic() < until and not (cancel_event is not None and cancel_event.is_set()):
            if _ISOLATE_SLOTS.acquire(timeout=min(0.1, max(0.0, until - time.monotonic()))):
                return True
        return False
    finally:
        with _WARM_WAIT_LOCK:
            _WARM_WAITING[0] -= 1


def _warm_worker():
    global _WARM
    with _WARM_LOCK:
        if _WARM is None:
            import re as _re
            keep_numpy_state = False
            try:
                with open(notebook_module.__file__, encoding='utf-8') as _handle:
                    keep_numpy_state = _re.search(r'\\bseed\\s*\\(', _handle.read()) is not None
            except OSError:
                pass
            _WARM = WarmWorker(_warm_setup, _warm_resolve, cpu_limit_seconds=ISOLATE_CPU_LIMIT_SECONDS or None,
                               max_file_mb=ISOLATE_MAX_FILE_MB, max_open_files=ISOLATE_MAX_OPEN_FILES,
                               max_child_processes=ISOLATE_MAX_CHILD_PROCESSES, reseed_numpy=not keep_numpy_state)
        return _WARM


"""

RESERVED_INFRASTRUCTURE_NAMES = frozenset({
    "_IPC_FRAME_STALL_SECONDS", "_beyond_reach", "_IPC_MAX_DEPTH", "_IpcDeadlineError", "_ipc_read_exact", "_IPC_MAX_FRAME_BYTES", "_IPC_MESSAGE_TYPES", "_IPC_PROTOCOL_VERSION", "_IpcProtocolError", "_IpcSerializationError", "_ipc_check", "_ipc_decode_frame", "_ipc_encode_frame", "_ipc_harden_child_process", "_ipc_max_result_bytes", "_ipc_parse_child_message", "_ipc_recv_frame", "_ipc_reject_constant", "_ipc_send_frame",
    "app", "TASKS", "API_KEYS", "API_KEY_HEADER_NAME", "STRICT_REQUEST_FIELDS", "MAX_CONCURRENT_CALLS", "_CALL_LIMITER", "_THREAD_LIMITER", "_thread_slot", "_run_in_thread", "_modelable_typeddict", "_WebhookRedirectGuard", "_NoLimit", "_NO_LIMIT", "_call_slot", "DEFAULT_API_KEY", "USING_DEFAULT_API_KEY", "REQUIRE_CUSTOM_API_KEY", "START_TIME",
    "GENERATED_AT", "PYTHON_VERSION", "NOTEBOOK_TO_API_VERSION", "ALLOWED_ORIGINS", "REQUIRE_EXPLICIT_ORIGINS",
    "PUBLIC_URL", "DISABLE_DOCS",
    "MAX_REQUEST_BODY_BYTES", "MaxRequestBodySizeMiddleware", "DisconnectCancelMiddleware", "_run_isolated_cancellably",
    "VALIDATE_RESULTS", "ResultContractError", "_RESULT_ADAPTERS", "_nb_check_result",
    "_confined_method_stub", "notebook_progress", "_progress_values", "_deliver_progress", "_CHILD_PROGRESS", "_PROGRESS_MESSAGE_CHARS",
    "_PROGRESS_MIN_INTERVAL_SECONDS", "_NB_PROGRESS_SINK", "_PROGRESS_SAVED", "_PROGRESS_PENDING", "_record_task_progress",
    "MAX_PENDING_TASKS", "MAX_TASK_RESULT_BYTES", "MAX_RESULT_ITEMS", "MAX_RESPONSE_BYTES", "DECIMAL_AS_STRING", "ResultLimitExceeded", "_ResultBudget", "_collect_limited", "_json_size_exceeds", "WEBHOOK_TIMEOUT_SECONDS", "WEBHOOK_SECRET",
    "WEBHOOK_MAX_RETRIES", "WEBHOOK_RETRY_BACKOFF_SECONDS",
    "TASK_EXECUTION_TIMEOUT_SECONDS",
    "REQUEST_TIMEOUT_SECONDS", "_call_notebook_function", "_log_notebook_error", "_request_id_var",
    "_NotebookTimeoutError", "_REQUEST_TIMEOUTS", "_ENDPOINT_METRICS",
    "_ENDPOINT_TIMEOUTS", "_TASK_TIMEOUTS", "_TASK_TIMEOUT_FAILURES",
    "_ENDPOINT_RATE_LIMIT_WINDOWS", "_enforce_endpoint_rate_limit",
    "_ENDPOINT_RATE_LIMITED", "_RESPONSE_CACHE", "_RESPONSE_CACHE_LOCK",
    "_RESPONSE_CACHE_MAX_ENTRIES", "_cache_lookup", "_cache_store",
    "_RESPONSE_CACHE_HITS", "_RESPONSE_CACHE_MISSES", "clear_response_cache",
    "_ENDPOINT_RATE_LIMITS", "_ENDPOINT_CACHE_TTLS", "_with_quota_headers",
    # Read by name from inside _evict_expired_tasks' own body -- the
    # identical "referenced by name inside a helper every background
    # endpoint's own submission calls first" exposure already documented
    # below for _evict_expired_tasks/_run_background_task themselves,
    # just for a constant this one reads rather than the helper itself.
    # A notebook function named "TASK_TTL_SECONDS" would silently disable
    # every background task's own eviction from TASKS entirely (the
    # shadowing function is never called by anything, so the comparison
    # against it -- now a function object, not a number -- raises inside
    # _evict_expired_tasks on its very next invocation).
    "TASK_TTL_SECONDS",
    # Read by name from inside _log_request_json's own body (below) --
    # the identical "boolean constant read by name inside a helper that
    # runs on every request" exposure TASK_TTL_SECONDS' own entry above
    # already documents, just for the JSON access-log middleware instead
    # of task eviction. A notebook function named "JSON_REQUEST_LOGS"
    # wouldn't crash anything (unlike TASK_TTL_SECONDS' own comparison-
    # against-a-function-object failure) -- `if JSON_REQUEST_LOGS:` would
    # simply evaluate a function object's truthiness, which Python always
    # treats as True, silently turning JSON request logging permanently
    # on regardless of what NOTEBOOK_API_JSON_LOGS is actually set to, on
    # every request this app ever serves.
    "JSON_REQUEST_LOGS",
    # Read AND written by name from inside _track_http_metrics' own body
    # (below), which runs on literally every request this app serves,
    # then read again by name from inside metrics()/metrics_prometheus'
    # own bodies -- the identical "module-level dict maintained by a
    # request-scoped middleware, then reported by GET /metrics/GET
    # /metrics/prometheus" exposure TASKS' own entry above already
    # carries for background-task bookkeeping, just for this app's own
    # plain HTTP request counters instead. A notebook function named
    # "_HTTP_METRICS" would rebind this to a function object at
    # module-execution time; _track_http_metrics'
    # `_HTTP_METRICS['total'] += 1` then raises "'function' object is
    # not subscriptable" on the very next request this app serves --
    # taking down *every* endpoint, not just one with any relation to
    # the colliding name, the same "one bad name breaks a subsystem
    # every request depends on" exposure _enforce_rate_limit's own entry
    # above already documents for the rate limiter.
    "_HTTP_METRICS", "_LATENCY_BUCKETS_MS", "_observe_latency",
    # Read AND written by name from inside _run_background_task's own
    # three webhook-delivery call sites and redeliver_task_webhook's own
    # body (both below), then read again by name from inside metrics()/
    # metrics_prometheus' own bodies -- the identical "module-level dict
    # maintained by request-handling code, then reported by GET /metrics/
    # GET /metrics/prometheus" exposure _HTTP_METRICS' own entry above
    # already carries, just for webhook delivery/redelivery outcomes
    # instead of plain HTTP request counts. A notebook function named
    # "_WEBHOOK_METRICS" would rebind this to a function object at
    # module-execution time; the very next automatic webhook delivery
    # (completed, failed, or timed-out task alike) or manual redelivery
    # then raises "'function' object is not subscriptable" the moment it
    # tries to record its own outcome -- silently breaking webhook
    # bookkeeping app-wide, not just for one endpoint related to the
    # colliding name.
    "_WEBHOOK_METRICS",
    # Read by name from inside _add_deprecation_headers on every request
    # (and _DEPRECATED_ENDPOINT_CALLS incremented there, then read back by
    # metrics()/metrics_prometheus) -- a notebook function with either
    # name would rebind it to a function object and break every request.
    "_DEPRECATED_ENDPOINTS",
    "_DEPRECATED_ENDPOINT_CALLS",
    "_DEPRECATED_ENDPOINT_REJECTIONS",
    "_DEPRECATED_ENDPOINT_CALLERS",
    "_DEPRECATED_CALLERS_LIMIT",
    "_DEPRECATION_COUNTERS_SINCE",
    "_RETIRED_ENDPOINTS",
    "_record_deprecated_caller",
    # Read by name from inside _add_deprecation_headers on every request,
    # the same exposure JSON_REQUEST_LOGS has for _log_request_json.
    "REJECT_DEPRECATED_ENDPOINTS",
    "ENFORCE_DEPRECATION_SUNSET",
    "_sunset_has_passed",
    "_deprecated_endpoint_is_rejected",
    # Read by name from inside _add_deprecation_headers and deprecations().
    "_DEPRECATION_SUNSETS",
    # Assigned this compile's own real content hash once, at module load
    # (see write_generated_api's own caller), then read back verbatim by
    # GET /info below -- a notebook function of this exact name would
    # silently replace that string with a function object instead,
    # confirmed to make GET /info's own "source_notebook_sha256" field
    # come back as "{}" (jsonable_encoder's fallback for an otherwise-
    # unserializable object) rather than the notebook's real hash, with
    # no error anywhere to indicate the field is now meaningless.
    "SOURCE_NOTEBOOK_SHA256", "PROVENANCE",
    "_deliver_task_webhook",
    # Confirmed exploitable, the identical class of bug
    # _evict_expired_tasks/_run_background_task below already guard
    # against, just never itself caught for the rate-limiting subsystem:
    # every one of these is referenced by name *inside* verify_api_key's
    # own body (verify_api_key calls _enforce_rate_limit(x_api_key,
    # response), which in turn reads RATE_LIMIT_PER_MINUTE/
    # RATE_LIMIT_WINDOW_SECONDS/_RATE_LIMIT_WINDOWS), resolved at *call*
    # time, not def time -- and verify_api_key runs via
    # Depends(verify_api_key) on literally every endpoint this app
    # exposes. Reproduced: a notebook exposing `_enforce_rate_limit(x:
    # int) -> int` alongside an unrelated `add` compiled fine and
    # silently overwrote the real rate limiter at module-execution time;
    # with NOTEBOOK_API_RATE_LIMIT_PER_MINUTE set, every single request
    # to `/add` -- an endpoint with nothing to do with the colliding
    # name's own logic -- then failed with a bare 500, since
    # verify_api_key's own call site still passes the real helper's
    # (api_key, response) signature into what is now the notebook's own,
    # incompatible one. The other three names in this same group
    # (RATE_LIMIT_PER_MINUTE/RATE_LIMIT_WINDOW_SECONDS/
    # _RATE_LIMIT_WINDOWS) are each read the identical way from inside
    # that same now-shadowable helper -- the same "one bad name breaks a
    # subsystem every endpoint depends on" exposure, just one level
    # removed from _enforce_rate_limit's own name instead of the call
    # site.
    "_enforce_rate_limit", "_notebook_result_schema", "_json_key", "_json_object", "_nb_result_number", "_nb_schema_refs", "_nb_non_finite_results", "_INFERRED_RETURN_TYPES", "_REQUEST_FIELDS", "_report_ignored_request_fields", "_typing", "AUTH_FAILURE_LIMIT_PER_MINUTE", "AUTH_FAILURE_WINDOW_SECONDS", "_AUTH_FAILURE_MAX_CLIENTS", "_AUTH_FAILURES", "_AUTH_FAILURES_LOCK", "_auth_client_id", "_auth_logging", "_AUTH_METRICS", "_AUTH_FAILURES_BY_ENDPOINT", "_auth_endpoint", "_auth_log", "TRUSTED_PROXIES", "_parse_trusted_proxies", "_TRUSTED_NETWORKS", "_is_trusted_proxy", "_auth_throttle_check", "_auth_throttle_record_failure", "_Request", "RATE_LIMIT_PER_MINUTE", "RATE_LIMIT_WINDOW_SECONDS",
    "_RATE_LIMIT_WINDOWS", "_RATE_LIMIT_LOCK", "_TASKS_ADMISSION_LOCK",
    "verify_api_key", "custom_openapi",
    "root", "health_check", "readiness_check", "auth_status", "auth_info",
    "validate_auth", "service_info", "service_config", "metrics", "uptime",
    "metrics_prometheus", "_task_status_counts", "_cancelled_task_count", "deprecations",
    "reset_deprecation_counters",
    "get_task", "list_tasks", "delete_task", "cleanup_tasks",
    "delete_completed_tasks", "delete_failed_tasks", "reset_tasks",
    "redeliver_task_webhook", "retry_task",
    "notebook_module",
    "ast", "builtins", "types", "load_confined_notebook", "_ConfinedState", "_confined_wrap", "_confined_keep", "_confined_expr_ok",
    "_confined_def_ok", "_confined_class_stmt_ok", "_confined_root", "_confined_trusted_names", "_CONFINED_TRUSTED_MODULES",
    "_CONFINED_PLAIN_CALLS", "_CONFINED_PURE_CALLS", "_ConfinedTaint", "_confined_star_names", "_confined_packages", "importlib", "_confined_binds", "_confined_nodes", "_confined_reachable",
    "_confined_reads", "_ConfinedDefault", "_CONFINED_DEFAULT", "_confined_stub", "_plain_default", "describe_top_level", "restrict_filesystem", "readable_roots", "_RESTRICTED", "_READ_DIR_RIGHTS", "_READ_FILE_RIGHTS",
    "_SYSTEM_READ_PATHS", "_SYSTEM_WRITE_FILES",
    # Module-level names the generated app defines or imports beyond the routes above:
    # the embedded isolation runtime, the webhook destination guard, the task store and
    # cancellation, and request plumbing. Each is read by name at call time, so a notebook
    # function of the same name would silently replace it (a `cancel_task` notebook function
    # replaced the cancel route; `ISOLATE_EXECUTION` or `_isolated_call` would switch isolation
    # off; `_webhook_connect` would disable the SSRF guard). tests/test_reserved_names_cover_generated_app.py
    # derives this inventory from a real generated app.py, so a new generated name fails there.
    "HIDE_ERROR_DETAILS", "IDEMPOTENCY_FINGERPRINTS", "IDEMPOTENCY_KEYS",
    "_HIDDEN", "_LANDLOCK_DIR_RIGHTS", "_LANDLOCK_FILE_RIGHTS", "_SIDECARS", "_landlock_rules", "_ListedRules", "hide_protected_paths", "_service_paths", "reserve_service_paths", "_coverage_descriptors",
    "protected_paths", "restrict_process_inspection", "_truthy", "landlock_available", "isolation_status", "check_isolation_for_startup",
    "ISOLATE_ALLOW_ENV", "ISOLATE_ENV_MODE", "_SAFE_ENV_NAMES", "_SAFE_ENV_PREFIXES", "_DECLARED_ENV", "_env_allowlist_enabled", "_is_hidden_env", "scrub_service_secrets", "_blank_secrets_in_loaded_modules", "hide_service_secrets_in_proc_environ", "_is_service_secret", "_allowed_names", "ISOLATE_CPU_LIMIT_SECONDS", "ISOLATE_EXECUTION", "ISOLATE_MAX_PROCESSES",
    "ISOLATE_MAX_FILE_MB", "ISOLATE_MAX_OPEN_FILES", "ISOLATE_MAX_CHILD_PROCESSES", "process_limit_enforceable", "process_limit_will_bind", "can_drop_privileges", "drop_privileges", "_privilege_drop_enabled", "_effective_caps", "_CAP_SETGID", "_CAP_SETUID", "_UNPRIVILEGED_ID", "process_limit_supported", "_apply_process_limit", "_can_start_a_thread", "_tasks_counted_by_the_kernel", "_uid_task_count", "_MAX_CHILDREN", "MIN_OPEN_FILES", "_MAX_FILE", "_MAX_OPEN", "_apply_file_limits", "_close_inherited_descriptors",
    "ISOLATE_MEMORY_LIMIT_MB", "IsolatedExecutionBusy", "_METRICS_LOCK", "OUTCOMES", "QUEUE_WAIT_BUCKETS_S", "_OUTCOME_COUNTS", "_QUEUE_STATS", "_record_outcome", "_record_queue_wait", "execution_metrics", "IsolatedExecutionCancelled", "IsolatedExecutionError",
    "IsolatedExecutionTimeout", "IsolatedWorker", "MAX_ERROR_DETAIL_CHARS",
    "MIN_MEMORY_LIMIT_MB", "_ACTIVE", "_ACTIVE_LOCK", "_CACHE_FLIGHTS", "_CONST_IN_FLIGHT",
    "_CONST_LOCK", "_CONST_SNAPSHOT", "_CPU", "_CacheFlight", "_ENCODER_HANDLED_TYPES",
    "_FORK_LOCK", "_log_safely", "_MEMORY_HINT", "_CPU_HINT", "_explain_cpu_kill", "_IMPORT_PROBE", "_IMPORT_PROBE_LOCK", "_notebook_import_status", "_ISOLATE", "_ISOLATE_SLOTS", "_IsolatedSlot", "_LIFECYCLE", "_LOG",
    "_MAX_PROCS", "_MEMORY", "_START_TIMEOUT_SECONDS", "_TASK_NOT_PERSISTED",
    "_TASK_STORE_LOCK", "_TIMEOUT", "_UNMODELED_TYPES", "_WEBHOOK_BLOCKED_IPS",
    "_WEBHOOK_BLOCKED_PORTS", "_WORKERS", "_WebhookHTTPConnection", "_WebhookHTTPHandler",
    "_WebhookHTTPSConnection", "_WebhookHTTPSHandler", "_add_deprecation_headers",
    "_add_process_time_header", "_add_request_id_header", "_add_security_headers",
    "_REQUEST_SCHEMA_CACHE", "_nb_request_schema", "_nb_unknown_paths",
    "_apply_cpu_limit", "_apply_memory_limit", "_child", "_coerce_array_like_items",
    "_coerce_binary", "_decode_nested_binary", "_decode_binary_field", "_decode_b64_bytes", "_constants_enter", "_constants_exit", "_context", "_drain_async_gen",
    "_emit_event", "_env_flag", "_env_number", "_error_text", "_example_from_schema",
    "_find_unserializable", "_frame_records", "_http_exception_handler",
    "_invoke_notebook_function", "_is_unsafe_webhook_host", "_isolated_call", "_async_in_child", "_response_envelope", "_restore_response", "_RESPONSE_MARKER",
    "_kill_process_group", "_exited_child_cpu_seconds", "WarmWorker", "WarmWorkerBusy", "multiprocessing", "ISOLATE_WARM", "_isolated_result", "_WARM", "_WARM_LOCK", "_warm_spec", "_warm_resolve", "_warm_setup", "_warm_worker", "_proc_table", "_tree_rss_mb", "_warm_scan", "_warm_restore", "_warm_entry", "_warm_chmod", "_warm_delete", "_warm_put_back", "_warm_kill_call", "_WARM_SNAPSHOT_BYTES", "_WARM_SETUP_SUFFIX", "_deny_new_sessions", "_SESSION_SYSCALLS", "_warm_guard_memory", "_warm_remove_new_temp_entries", "ISOLATE_WARM_QUEUE_SECONDS", "_READY_LIMITER", "_readiness_body", "ISOLATE_WARM_QUEUE_MAX", "_WARM_WAITING", "_WARM_WAIT_LOCK", "_warm_acquire_slot", "_warm_serve", "_warm_serve_calls", "_shut_down_joblib_pool", "_gnu_openmp_loaded", "_warm_scratch_root", "_warm_temp_names", "_live_group_members", "_log_request_json", "_nb_atexit", "_nb_atexit_handlers",
    "_nb_builtins", "MAX_QUEUED_CALLS", "_QUEUED_CALLS", "_non_finite", "_NonFiniteResult", "EXPIRED_TASK_IDS", "_EXPIRED_TASK_IDS_MAX", "_public_task", "_failure_info_var", "_ChildErrorText", "_make_call_scratch_dir", "_remove_call_scratch_dir", "_CALL_TEMP_ROOTS", "_remove_call_user_files", "_CREATED_JOURNAL", "_record_created_temp_paths", "_CLONE_NEWNS", "_PRIVATE_TEMP_ROOTS", "_PRIVATE_TEMP_MODE", "_PRIVATE_TEMP_USERNS", "_private_temp_roots", "_mount_private_temp_roots", "_PRIVATE_TEMP_PROBE", "private_temp_available", "_MAX_SHARED_TEMP_DIRS", "_PRIVATE_SHM_ROOT", "_TEMP_MODE_FILE", "_COMMANDS_JOURNAL", "_COMMAND_EVENTS", "_CALL_STARTS", "_UNATTRIBUTED_TEMP_ENTRIES", "_temp_root_snapshot", "_remove_unjournaled_temp_entries", "_listdir", "_remove_created_temp_paths", "_notebook_failure_location", "_caller_timeout_var", "_caller_timeout_note", "_status_error_category", "_exception_error_category", "_notebook_location", "_exception_name", "_RUN_CELL_MARK", "_run_notebook_location", "_NOTEBOOK_LINE_MAPS", "_notebook_cell_line", "_note_failure", "NON_FINITE_MODE", "_nb_install_shutdown_deadline", "_nb_lifespan", "_nb_no_input", "_nb_real_argv", "_nb_real_cwd",
    "_nb_real_atexit_register", "_nb_recording_register", "_rebuild_unmodeled",
    "_request_validation_error_handler", "_track_http_metrics", "_unserializable_reason",
    "_utf8_safe", "_webhook_connect", "_webhook_ip_unsafe", "_worker_main", "_save_coverage", "default_compile_slot_dir", "block_network", "network_status", "_seccomp_program", "_NETWORK_BLOCKED", "_SECCOMP_ARCH", "_IO_URING_SETUP", "_AF_UNIX", "_SECCOMP_RET_ALLOW", "_SECCOMP_RET_ERRNO_EPERM", "cancel_task",
    "_LIMIT_DEFAULTS", "memory_enforcement_status", "_group_rss_mb", "_RSS_POLL_SECONDS", "_limit_value", "_current_address_space_mb", "_apply_memory_headroom", "_limit_malloc_arenas", "_MALLOC_ARENAS", "_THREAD_STACK_MB", "ISOLATE_MEMORY_HEADROOM_MB",
    "filesystem_restriction_status", "_filesystem_probe", "_FS_CACHE", "isolate_signals", "_SIBLING_GATE", "_GATE_STATE", "sibling_signal_protection", "_acquire_sibling_gate", "_reinit_locks_after_fork", "_run_isolated", "_NOTEBOOK_API_PUBLIC", "_carries_embedded_credentials", "drop_to_call_user", "child_identity_status", "_identity_probe", "_IDENTITY_CACHE", "_CALL_UID_BASE", "_IN_USER_NAMESPACE", "_USERNS_USABLE", "_userns_usable", "signal_isolation_status", "_signal_filter_program", "_assemble_bpf", "_install_seccomp", "_write_proc", "_drop_all_capabilities", "_enter_pid_namespace", "_parent_of", "_signal_isolation_disabled", "_signal_probe", "_SIGNAL_MODE", "_SIGNAL_CACHE", "_SIGNAL_ARCH", "_CLONE_NEWUSER", "_CLONE_NEWPID", "_PIDFD_SEND_SIGNAL",
    "verify_network_isolation", "verified_network_status", "_network_readiness", "_NETWORK_DEFAULTS", "_network_flag", "_probe_main", "_PROBE_CACHE", "_PROBE_FAMILIES",
    "isolation_platform_problem", "run_isolated", "select", "struct", "sys", "terminate_active_processes",
    "validate_execution_limits",
    # Names the generated app imports (the embedded runtime calls signal.*, socket.*, os.*
    # at run time, so e.g. a notebook function called `signal` would break process cleanup).
    "Any", "CORSMiddleware", "Callable", "FastAPI", "Field", "GZipMiddleware", "Header",
    "Mapping", "PydanticInvalidForJsonSchema", "PydanticSchemaGenerationError",
    "PydanticUndefinedAnnotation", "PydanticUserError", "Query", "RequestValidationError",
    "Sequence", "TypeAdapter", "_AnyType", "_StarletteHTTPException",
    "_asyncio_for_lifespan", "_contextvars", "contextvars", "_copy", "_default_http_exception_handler",
    "_encoders_by_class_tuples", "_nb_contextlib", "_task_logging", "datetime", "http",
    "ipaddress", "logging", "math", "model_validator", "mp", "os", "signal", "stat", "socket",
    "threading", "urllib",
    # Confirmed exploitable: these two private helpers (both defined at
    # module scope, like every other name above) were missing here, so a
    # notebook function literally named "_evict_expired_tasks" or
    # "_run_background_task" compiled fine and silently overwrote the
    # real one at module-execution time -- Python has no protection
    # against redefining a name, the later `def` always wins. Every
    # *other* background endpoint's own submission still calls the exact
    # same shadowed name (`_evict_expired_tasks()` before enqueuing a new
    # task, `background_tasks.add_task(_run_background_task, ...)` to run
    # one), so this didn't just break the notebook's own colliding
    # endpoint -- it broke background task submission or execution
    # *entirely*, app-wide. Reproduced: a notebook exposing both
    # `_evict_expired_tasks(x: int) -> int` and an unrelated `train_model`
    # crashed `POST /train_model` itself with "TypeError:
    # _evict_expired_tasks() missing 1 required positional argument:
    # 'req'", nothing to do with train_model's own logic at all.
    "_evict_expired_tasks", "_run_background_task", "_json_safe",
    "_evict_expired_tasks_throttled", "_evict_loop", "_TASK_TERMINAL", "_LAST_EVICT",
    "_run_background_task_inner", "_TASK_CANCEL",
    "_TaskRegistry", "_persist_tasks", "_Task", "_TASK_DIRTY", "_TASK_REMOVED", "_TASK_DIRTY_LOCK", "_TASK_JOURNAL", "_TASK_JOURNAL_PATH", "_task_record", "_write_task_snapshot", "_quarantine", "_TASK_TRANSITIONS", "_transition_task", "_cancel_finished_task", "_deliver_task_webhook_safely", "_load_persisted_tasks", "TASK_STORE_PATH",
    "_coerce_array_like", "_safe_annotation", "_shield_exit",
    "_png_data_uri", "_bytes_json", "_openapi_json_safe", "_default_kwargs", "_function_default",
    # Every name below is one of this file's own top-level `import`s --
    # never previously reserved at all, on the (never actually verified)
    # assumption that only names *this file itself defines* (a constant,
    # a helper, an endpoint) were at risk. They aren't special: `import
    # hmac` binds the name "hmac" in this exact module's own namespace
    # the same way `TASKS = {}` binds "TASKS" -- a notebook function
    # later defined with that same name rebinds it exactly the same way,
    # and every *later* reference to it by name (inside a function body,
    # resolved at call time) resolves to whatever it was rebound to.
    # Confirmed exploitable, one at a time, against a real generated app
    # -- not merely reasoned about -- since whether a given import is
    # actually reachable this way depends entirely on where in the file
    # it's used relative to where a notebook's own colliding function
    # gets defined, which varies name to name:
    #   - "hmac": verify_api_key's own hmac.compare_digest(...) call,
    #     reached via Depends(verify_api_key) on literally every
    #     endpoint -- a collision crashed a *different*, unrelated
    #     endpoint with "'function' object has no attribute
    #     'compare_digest'", the same class of "one bad name takes down
    #     every endpoint" exposure _enforce_rate_limit's own entry above
    #     already documents.
    #   - "uuid"/"time": both read by name inside middleware that runs
    #     on literally every response (_add_request_id_header's own
    #     uuid.uuid4(), a process-time header's own time.perf_counter())
    #     -- a collision broke even GET /health, an endpoint with no
    #     relationship to the colliding name at all.
    #   - "json": read by name inside _log_request_json (below), also
    #     middleware run on literally every response once
    #     NOTEBOOK_API_JSON_LOGS is enabled -- json.dumps({...}) against a
    #     collision raises "'function' object has no attribute 'dumps'",
    #     the identical "one bad name takes down every endpoint" exposure
    #     "hmac"'s own entry above already documents. Also closes an
    #     identical, narrower-blast-radius exposure that predates this
    #     middleware entirely: _deliver_task_webhook's own json.dumps(
    #     payload) (background-task webhook delivery) reads this exact
    #     same module-global "json" by name too, at call time -- confirmed
    #     never itself caught when this file's other imports were first
    #     audited (the commit that added _deliver_task_webhook predates
    #     the one that audited imports), the same "never itself audited
    #     for what else in this file has grown the same shape since" gap
    #     this project's own git history already names for the six
    #     reserved infrastructure names and RESERVED_INFRASTRUCTURE_NAMES'
    #     own top-level-import audit before it.
    #   - "jsonable_encoder": called on *every* synchronous endpoint's
    #     own return value before it's ever sent back -- a collision
    #     turned an entirely successful `add(1, 2) -> 3` into a 500
    #     ("'add' returned a value that is not JSON-serializable").
    #   - "Depends": used as every notebook endpoint's own
    #     `Depends(verify_api_key)` parameter default, evaluated at
    #     *def* time -- a notebook function literally named "Depends",
    #     compiled ahead of another in the same notebook, silently
    #     replaced the real FastAPI dependency marker for every endpoint
    #     defined afterward, breaking request handling with no relation
    #     to either colliding function's own logic.
    #   - "BackgroundTasks": the type annotation every background
    #     endpoint's own `background_tasks: BackgroundTasks` parameter
    #     declares -- a collision made FastAPI treat it as a plain query
    #     parameter instead of its own request-scoped injection,
    #     rejecting every call to that endpoint with a 422 demanding a
    #     "background_tasks" query value no real caller would ever send.
    #   - "HTTPException": raised throughout this file's own generated
    #     validation code (a background endpoint's own callback_url
    #     scheme check among others) -- a collision turned a caller's
    #     own invalid input into an unhandled "HTTPException() got an
    #     unexpected keyword argument 'status_code'" instead of the
    #     clean 400 that input should have produced.
    #   - "Optional": used in a background endpoint's own `callback_url:
    #     Optional[str] = None` parameter annotation -- a collision here
    #     was the most severe of all: it crashed *loading the generated
    #     module itself* ("'function' object is not subscriptable"),
    #     taking down the entire app before it could serve a single
    #     request, not merely one endpoint.
    #   - "get_openapi": called by custom_openapi() (itself cached and
    #     invoked the first time anything requests the schema -- /docs,
    #     /openapi.json, or a client introspecting it) -- a collision
    #     broke the schema entirely with "get_openapi() got an
    #     unexpected keyword argument 'title'".
    #   - "urlparse": used to validate a background endpoint's own
    #     callback_url scheme -- a collision turned that same validation
    #     path into an unhandled 500 instead of a clean 400.
    #   - "BaseModel", "Response", "JSONResponse", "functools",
    #     "inspect", "anyio": re-tested and confirmed reachable after all
    #     (an earlier audit judged them module-load-only). "BaseModel" is
    #     read by name inside custom_openapi(), so /openapi.json and
    #     /docs answered 500; "Response" is a route's response_class, so
    #     the module failed to import; "JSONResponse", "functools",
    #     "inspect" and "anyio" are read by name while serving requests,
    #     so every endpoint answered 500.
    # Every other top-level import (os, sys, FastAPI, CORSMiddleware,
    # GZipMiddleware, Field, Header, Query, datetime, urllib) was
    # individually tested the identical way and confirmed *not* reachable
    # this way in practice -- each is only
    # ever used at module-load time (a one-shot constructor call, a
    # default argument value on an endpoint already defined earlier than
    # any notebook function could be) rather than read back by name
    # later, so a notebook function reusing one of those names is
    # confirmed harmless today. "json" is no longer among them -- see
    # its own bullet above.
    "hmac", "uuid", "time", "json", "jsonable_encoder", "Depends", "BackgroundTasks",
    "HTTPException", "Optional", "get_openapi", "urlparse", "_Body", "_Annotated",
    "BaseModel", "Response", "JSONResponse", "functools", "inspect", "anyio",
})


class ReservedFunctionNameError(ValueError):
    """A notebook function's name collides with an identifier the
    generated app itself defines."""


# Every public (non-underscore-prefixed) attribute/method
# `pydantic.BaseModel` itself defines (Pydantic 2.13.4, this project's own
# pinned version) -- distinct from RESERVED_INFRASTRUCTURE_NAMES above,
# which guards a notebook *function's* own name against app.py's top-level
# identifiers; this guards a notebook function *parameter's* own name
# against the one auto-generated Pydantic request model (below) that
# parameter's name becomes a field of.
#
# Confirmed exploitable at three distinct severities, not theoretical --
# each verified against a real compile's own generated request model,
# not just read from Pydantic's own source:
#   - "model_config": the worst case, silent data corruption with no
#     error anywhere. This file's own model-generation code (below)
#     already reuses the identical name for its own unrelated purpose --
#     setting the request model's own `json_schema_extra` example --
#     emitting `model_config: str = Field(...)` (the notebook's own
#     field) immediately followed by `model_config = {...}` (this file's
#     own config assignment) in the same class body. The second
#     assignment wins: Pydantic parses "model_config" as its own special
#     ClassVar, not a declared field at all -- confirmed via a real
#     compile, `ProcessRequest.model_fields` came back completely empty
#     (the field vanished) and `ProcessRequest(model_config="real
#     value").model_config` returned the *config dict*, not "real
#     value" -- an existing caller's actual submitted request value is
#     silently discarded and replaced with unrelated internal
#     bookkeeping, and the notebook function itself receives that same
#     config dict instead of its own real argument, with nothing
#     anywhere raising an error.
#   - "model_dump"/"model_dump_json"/"model_validate"/
#     "model_validate_json"/"model_validate_strings": Pydantic itself
#     refuses to define the class at all -- confirmed via a real
#     compile, the generated app.py raised "ValueError: Field
#     'model_dump' conflicts with member <function BaseModel.model_dump
#     ...> of protected namespace 'model_dump'" the moment Python tried
#     to import it, taking down the *entire* generated app before it
#     could serve a single request, not merely the one endpoint that
#     parameter belongs to.
#   - Every other name below: Pydantic still builds the field
#     successfully, but a real BaseModel attribute/method of the same
#     name is now permanently shadowed by it -- confirmed via a real
#     compile, Python itself warns "Field name ... shadows an attribute
#     in parent 'BaseModel'" at class-definition time (on every single
#     startup of the generated app), and calling that shadowed method on
#     a real request instance (e.g. the Pydantic v1-era `.dict()`/
#     `.json()`/`.copy()`/`.schema()` a caller migrating an older
#     integration might still reach for out of habit) silently resolves
#     to the field's own value instead, raising a confusing "'str'
#     object is not callable" nowhere close to this file's own code.
#   - "Config": Pydantic v2 still treats a `Config` class attribute as the
#     v1-style config and raises "\"Config\" and \"model_config\" cannot be
#     used together" at import, again taking down the whole generated app.
RESERVED_PYDANTIC_FIELD_NAMES = frozenset({
    "Config", "construct", "copy", "dict", "from_orm", "json",
    "model_computed_fields", "model_config", "model_construct",
    "model_copy", "model_dump", "model_dump_json", "model_extra",
    "model_fields", "model_fields_set", "model_json_schema",
    "model_parametrized_name", "model_post_init", "model_rebuild",
    "model_validate", "model_validate_json", "model_validate_strings",
    "parse_file", "parse_obj", "parse_raw", "schema", "schema_json",
    "update_forward_refs", "validate",
})


# Names a request model's class body looks up while evaluating annotations
# (`list: list = None`, `float: float = 1.5`, `Optional: Optional[int]`). A
# field of the same name binds in the class namespace first, so Pydantic
# fails at import with "Error when building FieldInfo from annotated
# attribute" -- crashing the whole generated app for a notebook function
# whose parameter is merely called `list` or `str`. Such fields are stored
# under a `p_` attribute with the real name kept as the alias.
_ANNOTATION_SHADOWING_NAMES = frozenset(
    {name for name, value in vars(builtins).items() if isinstance(value, type)}
    | {"Annotated", "Any", "Dict", "Field", "List", "Literal", "Optional",
       "Set", "Tuple", "Union"}
)


class ReservedParameterNameError(ValueError):
    """A notebook function parameter's name collides with an attribute
    or method `pydantic.BaseModel` itself defines -- see
    RESERVED_PYDANTIC_FIELD_NAMES above for why this can't simply be
    left for Pydantic's own validation (or worse, silent field
    corruption) to catch at request time instead."""


# Keywords indicating a function should be run as a background task
LONG_RUNNING_KEYWORDS = [
    "train",
    "process",
    "generate",
    "embed",
    "scrape",
]

# Whole name tokens (and their common inflections) that mark a function as
# long running. Matching is per token, never per substring: "preprocess_text"
# and "is_trained" contain "process"/"train" but are not long-running.
_LONG_RUNNING_TOKENS = frozenset(
    kw + suffix
    for kw in LONG_RUNNING_KEYWORDS
    for suffix in ("", "s")
) | {"embedding", "embeddings", "training", "processing", "generating", "scraping", "scraper"}

# A "generate_id" / "generate_uuid" call is instant: when the name's other
# tokens say it produces a small value, the keyword does not make it slow.
_CHEAP_OBJECT_TOKENS = frozenset({
    "id", "ids", "uuid", "guid", "key", "token", "slug", "hash", "name",
    "password", "timestamp", "seed", "nonce", "salt",
})


def _name_tokens(func_name):
    """Lower-case word tokens of a snake_case or camelCase function name."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", func_name)
    return [t for t in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if t]


def infer_background_by_name(func_name):
    """Whether the name alone suggests a long-running function: one of its
    whole word tokens is a long-running keyword and no other token marks
    the result as a cheap value."""
    tokens = _name_tokens(func_name)
    if not any(t in _LONG_RUNNING_TOKENS for t in tokens):
        return False
    return not any(t in _CHEAP_OBJECT_TOKENS for t in tokens)


def resolve_endpoint_tag(func_name, tag_overrides=None):
    """The OpenAPI tag (and x-notebook-to-api-category) a compiled
    endpoint gets: its "# notebook-to-api: tag <Name>" directive when
    present, else a guess from its name. The single source of truth both
    generate_fastapi_code and the inspector use, so an inspect/validate
    preview always shows the tag the compiled app will publish.
    """
    if func_name in (tag_overrides or {}):
        return tag_overrides[func_name]
    lowered = func_name.lower()
    if "train" in lowered:
        return "Training"
    if "predict" in lowered:
        return "Inference"
    if any(kw in lowered for kw in ("scrape", "extract", "process")):
        return "Data Processing"
    if any(kw in lowered for kw in ("embed", "vector")):
        return "Embeddings"
    return "General"


def resolve_is_background(func_name, background_overrides=None):
    """Whether `func_name` should compile into a background/task_id
    endpoint rather than a synchronous one -- the single place every
    caller in this codebase decides that, so none of them can drift from
    each other or disagree about the same function.

    `background_overrides` (optional) is _extract_background_overrides's
    own {name: True/False} result (backend/compiler.py) -- a notebook
    author's explicit "# notebook-to-api: background"/"# notebook-to-api:
    sync" directive always wins when `func_name` has one, the same
    "explicit directive beats an inferred guess" precedent this project's
    other compile-time inferences (requires/apt-requires/exclude/private)
    already establish. Falls back to LONG_RUNNING_KEYWORDS' own substring-
    of-the-name heuristic otherwise, exactly as before this override
    existed.
    """
    if background_overrides and func_name in background_overrides:
        return background_overrides[func_name]

    return infer_background_by_name(func_name)


def operation_policy_extensions(func_name, *, background=False, timeout_overrides=None, cache_overrides=None,
                                rate_limit_overrides=None, tag_overrides=None, deprecated_overrides=None):
    """The x-notebook-to-api-* policy keys the generated app publishes on this endpoint's operation (its directives:
    timeout, cache, rate limit, sunset, category), so the compile-time contract can carry exactly the same."""
    extensions = {}
    is_deprecated, reason = resolve_deprecation(func_name, deprecated_overrides)
    sunset = _deprecation_sunset_date(reason) if is_deprecated else None
    if sunset:
        extensions["x-notebook-to-api-sunset"] = sunset
    timeout = (timeout_overrides or {}).get(func_name)
    if timeout is not None:
        extensions["x-notebook-to-api-timeout-seconds"] = timeout
    rate_limit = (rate_limit_overrides or {}).get(func_name)
    if rate_limit:
        extensions["x-notebook-to-api-rate-limit-per-minute"] = int(rate_limit)
    cache_ttl = (cache_overrides or {}).get(func_name)
    if cache_ttl and not background:
        extensions["x-notebook-to-api-cache-ttl-seconds"] = int(cache_ttl)
    extensions["x-notebook-to-api-category"] = resolve_endpoint_tag(func_name, tag_overrides)
    return extensions


def resolve_deprecation(func_name, deprecated_overrides=None):
    """(is_deprecated, reason) for `func_name`, from a notebook's own
    "# notebook-to-api: deprecated" directive (_extract_deprecated_
    functions, backend/compiler.py) -- the single place every caller in
    this codebase decides this, mirroring resolve_is_background above so
    generate_fastapi_code's actual behavior, _endpoint_metadata's own
    preview (backend/inspector.py), and print_compile_summary's own
    report can never drift out of sync with each other.

    `deprecated_overrides` (optional) is _extract_deprecated_functions's
    own {name: reason_or_None} result -- `func_name` not appearing in it
    at all (the default for every function a notebook doesn't mark)
    means "not deprecated", returned here as (False, None); no
    heuristic-based fallback exists for this the way LONG_RUNNING_KEYWORDS
    is one for background/sync, since nothing about a function's own
    name, signature, or behavior can imply "this is deprecated" the way
    a name merely containing "train" can plausibly imply "this is slow".
    """
    if deprecated_overrides and func_name in deprecated_overrides:
        return True, deprecated_overrides[func_name]

    return False, None

# Every environment variable the generated app itself reads to configure a
# runtime limit or credential -- one single source of truth codegen below
# builds its own os.getenv(name, default) calls from (see
# _generated_app_env_var_default), so GET /api/env-vars-preview
# (routes/upload.py) can never drift from what a real compile's own
# app.py would actually read, the same "can't drift from the real thing"
# guarantee dockerfile_content/dockerignore_content (backend/generator/
# docker_generator.py) already provide for their own artifact.
GENERATED_APP_ENV_VARS = [
    {
        "name": "NOTEBOOK_API_KEY",
        "default": "notebook-to-api-dev-key",
        "description": (
            "Comma-separated list of API keys accepted on the X-API-Key "
            "header every generated endpoint requires (see "
            "verify_api_key) -- a list, not a single value, so a key can "
            "be rotated with zero downtime: add the new key alongside "
            "the old one, restart, let clients switch over, then remove "
            "the old key and restart again. Run directly the app falls back "
            "to the published default key (and warns); docker-compose.yml "
            "has no fallback and will not start until this is set."
        ),
    },
    {
        "name": "NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS",
        "default": "false",
        "description": (
            "Set to \"true\" to refuse to start unless NOTEBOOK_API_ALLOWED_ORIGINS lists explicit "
            "origins: unset, empty or containing \"*\" stops the app with a message saying so, "
            "instead of silently allowing every origin. The secure profile turns it on in the "
            "generated Dockerfile, docker-compose.yml, kubernetes.yaml and .env.example; a direct "
            "`uvicorn` run keeps it off."
        ),
    },
    {
        "name": "NOTEBOOK_API_ALLOWED_ORIGINS",
        "default": "*",
        "description": (
            "Comma-separated list of origins allowed to call this API "
            "from a browser (CORSMiddleware's own allow_origins). "
            "Unset, every origin is allowed -- safe here since every "
            "request is authenticated via X-API-Key, never a cookie."
        ),
    },
    {
        "name": "NOTEBOOK_API_MAX_REQUEST_BYTES",
        "default": str(10 * 1024 * 1024),
        "description": (
            "Maximum accepted request body size in bytes -- a request "
            "declaring a larger Content-Length is rejected with 413 "
            "before its body is even read."
        ),
    },
    {
        "name": "NOTEBOOK_API_TASK_TTL_SECONDS",
        "default": "3600",
        "description": (
            "How long a background task's own result stays in TASKS "
            "after completing/failing before it's evicted."
        ),
    },
    {
        "name": "NOTEBOOK_API_MAX_TASK_RESULT_BYTES",
        "default": str(10 * 1024 * 1024),
        "description": (
            "Maximum size, in bytes of its JSON form, of a background "
            "task's result. A larger result is never stored: the task is "
            "marked failed with an error naming this limit. 0 disables "
            "the limit."
        ),
    },
    {
        "name": "NOTEBOOK_API_VALIDATE_RESULTS",
        "default": "true",
        "description": (
            "Check every result against the function's return annotation "
            "(leniently, as the published result schema describes it) "
            "before sending it. A result that breaks it is answered with a "
            "500 whose error type is ResultContractError and whose detail "
            "names the failing path; a background task fails the same way. "
            "Any, DataFrames and arrays are never checked. false sends "
            "results unchecked."
        ),
    },
    {
        "name": "NOTEBOOK_API_DECIMAL_AS_STRING",
        "default": "false",
        "description": (
            "Send every decimal.Decimal in a result as a JSON string. By "
            "default a Decimal a float holds exactly (19.99, 3) is sent as "
            "a number and any other as a string, so a client cannot rely on "
            "one type; true makes it always a string, which is also what "
            "the published OpenAPI schema then declares."
        ),
    },
    {
        "name": "NOTEBOOK_API_NON_FINITE",
        "default": "null",
        "description": (
            "What a NaN or infinite number in a result becomes (JSON has no "
            "such value). null (the default, the long-standing behaviour) "
            "sends null, which cannot be told apart from a missing value; "
            "string sends \"NaN\", \"Infinity\" or \"-Infinity\"; strict "
            "answers 500 naming the value instead of sending wrong data. "
            "Applies to Python floats, NumPy scalars and Decimals, at any depth."
        ),
    },
    {
        "name": "NOTEBOOK_API_MAX_RESULT_ITEMS",
        "default": "1000000",
        "description": (
            "Maximum number of items a generator (sync or async) notebook "
            "function may yield into one result. Items are counted as they "
            "are produced, so an endless generator is stopped at the limit "
            "instead of growing memory; the call then fails with a 500 "
            "naming this limit. 0 disables the limit."
        ),
    },
    {
        "name": "NOTEBOOK_API_MAX_RESPONSE_BYTES",
        "default": str(10 * 1024 * 1024),
        "description": (
            "Maximum size, in bytes of its JSON form, of a synchronous "
            "endpoint's result. A generator's output is measured as it is "
            "produced and stopped at the limit; any other result larger "
            "than this is not returned and the call fails with a 500 "
            "naming this limit. 0 disables the limit."
        ),
    },
    {
        "name": "NOTEBOOK_API_TASK_STORE_PATH",
        "default": "",
        "description": (
            "File path where background task metadata and results are "
            "saved (JSON, replaced atomically) so they survive a restart. "
            "On startup, tasks that were still queued/processing are marked "
            "failed with error 'interrupted_by_restart' (execution is never "
            "resumed). Empty (the default) keeps tasks in memory only. A "
            "malformed file is renamed to <path>.corrupt-<time> and the app "
            "starts empty. Retry data (a task's request arguments) is never "
            "written, so only tasks from this process can be retried."
        ),
    },
    {
        "name": "NOTEBOOK_API_MAX_TASKS",
        "default": "10000",
        "description": (
            "Maximum number of background tasks pending at once -- a "
            "new one submitted while at this limit is rejected with 503 "
            "until some already-tracked tasks are evicted."
        ),
    },
    {
        "name": "NOTEBOOK_API_SHUTDOWN_GRACE_SECONDS",
        "default": "30",
        "description": (
            "How long, after SIGTERM, running requests and background tasks "
            "may keep going before the app stops them: isolated children are "
            "killed and each unfinished task is recorded as failed with error "
            "'interrupted_by_shutdown' (saved to NOTEBOOK_API_TASK_STORE_PATH). "
            "Keep it below the platform's own termination grace (Kubernetes "
            "45 s as generated). 0 waits indefinitely for running work."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_EXECUTION",
        "default": "1",
        "description": (
            "Runs each synchronous endpoint's notebook function "
            "in a child process, so a call that exceeds "
            "NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS is answered 504 and its "
            "process is terminated and reaped instead of left running. "
            "Only JSON-serializable results cross the process boundary; a "
            "crashed child is answered 500 with a short message and no "
            "traceback. Async functions run in the child too. Synchronous "
            "background tasks run in a child too, which is what lets "
            "POST /tasks/{task_id}/cancel terminate a running one. "
            "1 (the default) isolates; set 0 only to keep the older in-process execution."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK",
        "default": "1",
        "description": (
            "With isolated execution on, 1 (the default) refuses to run notebook code unless the "
            "kernel network filter is installed in the isolated child, so notebook code never runs with "
            "network access it was not allowed. 0 only in an app compiled with --allow-network."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION",
        "default": "1",
        "description": (
            "With isolated execution on, 1 (the default) puts each notebook call in its own PID namespace (or, where the "
            "container refuses namespaces, behind a seccomp filter) so it cannot signal the server. 'filter' uses only the "
            "seccomp filter (no PID namespace: calls see real pids but can still reach sibling calls). 0 opts out."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_REQUIRE_SIGNAL_ISOLATION",
        "default": "1",
        "description": (
            "With isolated execution on, 1 (the default) refuses to start, and /ready reports not_ready, unless a probe "
            "proves a notebook call cannot signal the server. /ready's signal_isolation.protects_sibling_calls says whether "
            "concurrent calls are also unreachable (PID namespace) or only the server is (seccomp filter)."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_REQUIRE_UNPRIVILEGED_CHILD",
        "default": "0",
        "description": (
            "With isolated execution on, 1 refuses to start, and /ready reports not_ready, unless a probe proves a notebook call "
            "runs as a non-root user holding no capabilities (the server being root, each call drops to its own uid). The "
            "deployment artifacts (Dockerfile, compose, Kubernetes) set it to 1; 0 only for a development host that cannot drop root."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_ALLOW_SIBLING_SIGNALS",
        "default": "0",
        "description": (
            "Where the signal boundary cannot separate concurrent calls (the seccomp filter of a non-root server: every call "
            "shares one uid and real pids), calls run one at a time so none can signal another. 1 accepts that risk and runs "
            "them concurrently; for a development host or a notebook you fully trust."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_WARM",
        "default": "0",
        "description": (
            "With isolated execution on, 1 keeps a warm worker: the notebook's top-level code (loading data, training a model) "
            "runs once, in a confined process, and each call then runs in a fresh process forked from it, so a call neither sees "
            "nor changes what another call did. A call waits up to 30 s for the worker, then runs the ordinary way. Calls that "
            "are async, generators or take arguments that cannot be pickled always run the ordinary way. NumPy's global random "
            "state is reseeded for each call unless the notebook seeds it. Off by default."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_WARM_QUEUE_SECONDS",
        "default": "10",
        "description": (
            "With NOTEBOOK_API_ISOLATE_WARM=1, how long a call the warm worker will serve waits for a free process slot "
            "(NOTEBOOK_API_ISOLATE_MAX_PROCESSES) before it is refused with 503 (Retry-After: 1); it never waits past the call's own "
            "time limit. 0 refuses at once, as calls without the warm worker always are."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_WARM_QUEUE_MAX",
        "default": "64",
        "description": (
            "With NOTEBOOK_API_ISOLATE_WARM=1, the most calls allowed to wait for a free process slot at once; one more is "
            "refused at once with 503 (Retry-After: 1)."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_ALLOW_DETACHED_PROCESSES",
        "default": "0",
        "description": (
            "A call cannot start a process in a new session or process group (setsid and setpgid fail), so the kill that ends the "
            "call reaches everything it started and nothing keeps running for the next call. 1 lifts that for a notebook that "
            "needs a detached background process, at the price that such a process can outlive the call."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_REQUIRE_RESTRICTED_READS",
        "default": "0",
        "description": (
            "With isolated execution on, 1 refuses to start, and /ready reports not_ready, unless a probe proves a notebook call "
            "cannot read files outside its allow-list (Landlock; NOTEBOOK_API_ISOLATE_RESTRICT_READS must be on), and no call runs "
            "unconfined. Without it a host lacking Landlock only logs a warning. The deployment artifacts set it to 1; 0 only for a "
            "development host without Landlock. /ready reports the proven state under isolation.filesystem."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_ALLOW_NETWORK",
        "default": "0",
        "description": (
            "0 (the default) denies isolated notebook code every network socket. 1 is the explicit opt-out of "
            "an app compiled with --allow-network (recorded in .compile_metadata.json); it conflicts with "
            "requiring the network block."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_ALLOW_ENV",
        "default": "",
        "description": (
            "With NOTEBOOK_API_ISOLATE_EXECUTION=1, isolated notebook code "
            "cannot read credentials: every NOTEBOOK_API_* variable whose name "
            "contains KEY, SECRET, TOKEN, PASSWORD or CREDENTIAL, and every "
            "other variable naming a credential as a whole word "
            "(OPENAI_API_KEY, GITHUB_TOKEN, DB_PASSWORD, ...), is removed "
            "from the child's environment. List variable names here, comma "
            "separated, that the notebook legitimately needs to keep. Other "
            "variables are kept. On "
            "Linux the credentials are also blanked in /proc/<pid>/environ "
            "of the app and its children; isolation refuses to run if that "
            "fails. Limit: a child still shares a copy of the app's memory, "
            "so this hides the environment, not values held by the app itself."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_RESTRICT_READS",
        "default": "1",
        "description": (
            "With NOTEBOOK_API_ISOLATE_EXECUTION=1, each isolated call may "
            "read only an allow-list (Landlock): the Python installation and "
            "its import paths, system libraries, the working directory, the "
            "temporary directories and NOTEBOOK_API_ISOLATE_READ_ALLOW; it "
            "may write only to the temporary directories and "
            "NOTEBOOK_API_ISOLATE_WRITE_ALLOW. /etc/passwd, host credentials "
            "and other files are unreachable. 0 turns the restriction off. "
            "Linux only: where the kernel lacks Landlock it logs a warning "
            "and runs unrestricted."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_READ_ALLOW",
        "default": "",
        "description": (
            "Extra directories or files, separated by the platform path "
            "separator, that isolated notebook code may read when "
            "NOTEBOOK_API_ISOLATE_RESTRICT_READS=1, such as a mounted data directory."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_WRITE_ALLOW",
        "default": "",
        "description": (
            "Extra directories, separated by the platform path separator, "
            "that isolated notebook code may read and write when "
            "NOTEBOOK_API_ISOLATE_RESTRICT_READS=1."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_ENV_MODE",
        "default": "allowlist",
        "description": (
            "With isolated execution on, the host variables a notebook call can see: 'allowlist' (the default) keeps "
            "only interpreter, locale, temp-directory and thread settings, the variables the notebook reads by name, "
            "the app's own non-secret NOTEBOOK_API_* settings and those in NOTEBOOK_API_ISOLATE_ALLOW_ENV; anything "
            "else is removed. 'denylist' removes only credential-named variables."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_MEMORY_LIMIT_MB",
        "default": "0",
        "description": (
            "With NOTEBOOK_API_ISOLATE_EXECUTION=1, caps each child "
            "process's address space (RLIMIT_AS) in megabytes; a call that "
            "exceeds it is answered 500 'memory limit exceeded'. The cap "
            "includes the interpreter and libraries the child inherits, so "
            "set it well above the app's baseline. POSIX only (not "
            "enforced on every platform, e.g. macOS); 0 (the default) means "
            "unlimited."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB",
        "default": "1024",
        "description": (
            "With isolated execution on, each call may allocate this many MB beyond what the application "
            "already occupies when the call starts (the child's address space is capped at that baseline plus this "
            "headroom, so the cap stays valid for applications that load large libraries; a fixed allowance for four malloc "
            "arenas and a thread stack per CPU is added, so libraries that start a thread per core still fit). 0 disables it. "
            "NOTEBOOK_API_ISOLATE_MEMORY_LIMIT_MB, when set, is an absolute cap and takes precedence."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_CPU_LIMIT_SECONDS",
        "default": "120",
        "description": (
            "With NOTEBOOK_API_ISOLATE_EXECUTION=1, caps each child "
            "process's CPU time in seconds (RLIMIT_CPU, rounded up); a call "
            "that exceeds it is answered 500 'CPU limit exceeded'. This "
            "counts CPU time actually used, not wall-clock time (use "
            "NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS for that). POSIX only; "
            "0 (the default) means unlimited."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_MAX_FILE_MB",
        "default": "512",
        "description": (
            "With NOTEBOOK_API_ISOLATE_EXECUTION=1, the largest file in MB "
            "a child process may write (RLIMIT_FSIZE); a write past it fails "
            "with an OSError instead of filling the disk. Core dumps are "
            "always disabled in children. POSIX only; 0 (the default) means "
            "unlimited."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_MAX_CHILD_PROCESSES",
        "default": "256",
        "description": (
            "With NOTEBOOK_API_ISOLATE_EXECUTION=1, how many more processes "
            "and threads than it already runs the app's user may have while "
            "a notebook call runs (RLIMIT_NPROC): a fork bomb fails with "
            "EAGAIN instead of exhausting the host. The kernel counts every "
            "process of the user, so concurrent calls share the allowance. "
            "Not enforced for root or a process with CAP_SYS_RESOURCE (GET "
            "/ready then reports enforced: false); Linux only. 0 disables it."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_MAX_OPEN_FILES",
        "default": "256",
        "description": (
            "With NOTEBOOK_API_ISOLATE_EXECUTION=1, the most file descriptors "
            "a child process may hold open (RLIMIT_NOFILE, at least 16). "
            "POSIX only; 0 (the default) means unlimited."
        ),
    },
    {
        "name": "NOTEBOOK_API_ISOLATE_MAX_PROCESSES",
        "default": "8",
        "description": (
            "With NOTEBOOK_API_ISOLATE_EXECUTION=1, the maximum number of "
            "isolated child processes running at once in THIS app process; "
            "a further synchronous call is rejected at once with 503 "
            "(Retry-After: 1) instead of queueing. A slot is held until the "
            "child is terminated and reaped, so a timed-out call frees it "
            "within moments. The limit is per worker process: with several "
            "workers or containers the total is this value times their "
            "number. 0 (the default) means unlimited."
        ),
    },
    {
        "name": "NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS",
        "default": "300",
        "description": (
            "Maximum seconds a synchronous endpoint's notebook function "
            "may run before the request is answered 504 Gateway Timeout "
            "-- the same bound NOTEBOOK_API_TASK_EXECUTION_TIMEOUT_SECONDS "
            "puts on background tasks. Without it, a hung notebook "
            "function holds its request (and a worker thread) open "
            "forever. An isolated call is killed with its subprocesses when "
            "this passes or when the client disconnects. Defaults to 300 "
            "with isolated execution on (otherwise 0); 0 disables it."
        ),
    },
    {
        "name": "NOTEBOOK_API_TASK_EXECUTION_TIMEOUT_SECONDS",
        "default": "0",
        "description": (
            "Maximum seconds a single background task's own execution "
            "may run before it's cancelled and marked 'failed' with a "
            "timeout error. Without this, a hung or runaway notebook "
            "function (an infinite loop, a network call with no timeout "
            "of its own) ties up one of this process' limited worker "
            "threads forever -- the same threadpool every *synchronous* "
            "endpoint (including GET /health) also runs on, so enough "
            "hung tasks eventually starve the entire app, not just "
            "background ones. 0 (the default) disables this entirely, "
            "preserving the previous unbounded-execution-time behavior."
        ),
    },
    {
        "name": "NOTEBOOK_API_TRUSTED_PROXIES",
        "default": "",
        "description": (
            "Comma-separated IP addresses or CIDR ranges of the reverse "
            "proxies / ingress controllers in front of this app. Only a "
            "request arriving from one of them may name the real client "
            "through X-Forwarded-For (the first address from the right that "
            "is not itself a trusted proxy); everyone else is identified by "
            "their own address. Used to keep the failed-authentication "
            "throttle per client instead of one shared bucket for the whole "
            "proxy. Empty (the default) trusts no proxy, so a forged header "
            "can never choose the bucket."
        ),
    },
    {
        "name": "NOTEBOOK_API_AUTH_FAILURE_LIMIT_PER_MINUTE",
        "default": "30",
        "description": (
            "Failed-authentication attempts one client (its peer address) "
            "may make per minute. Beyond that, requests from that client "
            "are answered 429 with Retry-After until the minute ends -- "
            "before the key is even checked, so a correct key from the "
            "same address is also refused meanwhile. Behind a reverse "
            "proxy all callers share the proxy's address, so size this for "
            "your traffic. 0 disables the throttle."
        ),
    },
    {
        "name": "NOTEBOOK_API_RATE_LIMIT_PER_MINUTE",
        "default": "0",
        "description": (
            "Maximum requests a single API key may make per rolling "
            "60-second window before being rejected with 429 (and a "
            "Retry-After header). Every request against this key, "
            "successful or not, also gets X-RateLimit-Limit/"
            "-Remaining/-Reset response headers so a well-behaved "
            "caller can back off before actually being throttled, not "
            "just after. Tracked independently per configured key, so "
            "one key being throttled never affects another. 0 (the "
            "default) disables rate limiting entirely, preserving the "
            "previous unbounded behavior."
        ),
    },
    {
        "name": "NOTEBOOK_API_WEBHOOK_TIMEOUT_SECONDS",
        "default": "5",
        "description": (
            "How long a background task's own optional ?callback_url= "
            "webhook delivery may take before giving up. Purely "
            "best-effort: the task's own status/result recorded in "
            "TASKS is never affected by webhook delivery failing, "
            "timing out, or being misconfigured -- this only bounds "
            "how long that one delivery attempt can block the worker "
            "thread running it."
        ),
    },
    {
        "name": "NOTEBOOK_API_WEBHOOK_SECRET",
        "default": "",
        "description": (
            "Shared secret used to sign a background task's own optional "
            "?callback_url= webhook delivery with HMAC-SHA256, sent as "
            "X-Webhook-Signature: sha256=<hex>, so the receiving endpoint "
            "can verify a request actually came from this app and wasn't "
            "tampered with in transit -- the same X-Hub-Signature-256 "
            "contract GitHub/Stripe webhooks already use. Empty (the "
            "default) sends the webhook unsigned, exactly as before this "
            "existed."
        ),
    },
    {
        "name": "NOTEBOOK_API_WEBHOOK_MAX_RETRIES",
        "default": "0",
        "description": (
            "How many additional attempts a background task's own "
            "optional ?callback_url= webhook delivery gets after an "
            "initial attempt that fails with a network-level error "
            "(connection refused, DNS failure, WEBHOOK_TIMEOUT_SECONDS "
            "itself elapsing) or a 429/5xx response -- the exact same "
            "class of failure a real receiving endpoint's own transient "
            "restart/deploy/overload would produce. A 4xx response other "
            "than 429 is never retried (the receiver deliberately "
            "rejected this exact request; retrying an unchanged body "
            "against it again would only ever fail the same way). Each "
            "retry waits NOTEBOOK_API_WEBHOOK_RETRY_BACKOFF_SECONDS, "
            "doubling per attempt and capped at 30s, honoring a 429 "
            "response's own Retry-After header when present instead of "
            "guessing. 0 (the default) disables this entirely -- a "
            "single best-effort attempt, exactly as before this existed. "
            "Every attempt still only ever runs inside the worker thread "
            "already backing this one delivery (see _run_background_task), "
            "never the event loop, so retrying here can't block any other "
            "request; a task's own recorded result in TASKS is still "
            "never affected by webhook delivery failing after every "
            "retry is exhausted."
        ),
    },
    {
        "name": "NOTEBOOK_API_WEBHOOK_RETRY_BACKOFF_SECONDS",
        "default": "0.5",
        "description": (
            "Base delay, in seconds, between a background task's own "
            "webhook delivery retries (see "
            "NOTEBOOK_API_WEBHOOK_MAX_RETRIES) -- doubles each attempt "
            "(0.5s, 1s, 2s, ... by default) up to a fixed 30s cap, unless "
            "a 429 response's own Retry-After header names a longer wait. "
            "Unused when NOTEBOOK_API_WEBHOOK_MAX_RETRIES is 0."
        ),
    },
    {
        "name": "NOTEBOOK_API_PUBLIC_URL",
        "default": "http://localhost:8000",
        "description": (
            "The base URL this deployment is actually reachable at, "
            "reported as this app's own OpenAPI \"servers\" entry -- what "
            "/docs' own Swagger UI \"Try it out\" defaults its request "
            "URL to. Left at the default outside local development, "
            "Swagger UI keeps sending \"Try it out\" requests to "
            "http://localhost:8000 no matter where the app is actually "
            "deployed, failing every one of them from a browser that "
            "isn't itself on the same machine."
        ),
    },
    {
        "name": "NOTEBOOK_API_REQUIRE_CUSTOM_KEY",
        "default": "false",
        "description": (
            "Set to \"true\" to refuse to start while NOTEBOOK_API_KEY is "
            "unset (or still lists the built-in default key). Without it an "
            "app deployed with no key configured silently accepts the "
            "default key, which is published in this project's own source "
            "-- so anyone who knows the project can call the deployment. "
            "The app logs a warning and reports \"using_default_api_key\" "
            "from GET /auth/status either way; this makes it a hard stop "
            "for production deployments."
        ),
    },
    {
        "name": "NOTEBOOK_API_HOST",
        "default": "",
        "description": (
            "The address this app's server listens on, as the generated Dockerfile's CMD passes it to "
            "uvicorn (the image sets it to 0.0.0.0). The app reads it only to decide whether the public "
            "default API key may be used: with the default key and a non-loopback address, startup is "
            "refused unless NOTEBOOK_API_ALLOW_DEFAULT_KEY=true. Leave it unset for local development."
        ),
    },
    {
        "name": "NOTEBOOK_API_ALLOW_DEFAULT_KEY",
        "default": "false",
        "description": (
            "Set to \"true\" to let the app start on a non-loopback address (NOTEBOOK_API_HOST) while it "
            "still uses the built-in default API key, which is published in this project's source. Off "
            "by default so a generated image can never silently serve that public key on all interfaces."
        ),
    },
    {
        "name": "NOTEBOOK_API_STRICT_FIELDS",
        "default": "false",
        "description": (
            "Set to \"true\" to reject request bodies containing fields the "
            "endpoint doesn't declare (422 \"Extra inputs are not "
            "permitted\"). Off by default, requests carrying unknown fields "
            "are accepted and the extras silently dropped -- so a misspelled "
            "parameter (\"treshold\" for \"threshold\") quietly runs the "
            "function with that parameter's default and returns a "
            "plausible-looking wrong answer."
        ),
    },
    {
        "name": "NOTEBOOK_API_MAX_CONCURRENT_CALLS",
        "default": "0",
        "description": (
            "Maximum number of notebook functions allowed to run at the same "
            "time across every endpoint and background task; further calls "
            "wait for a free slot. 0 (the default) means unlimited. Notebook "
            "code is rarely written for concurrency -- a model held on one "
            "GPU, a shared dataframe, module-level counters -- so an app "
            "serving real traffic often needs this set (1 serializes every "
            "call). A synchronous request that waits for a slot counts that "
            "wait against NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS, so an "
            "overloaded app answers 504 rather than queueing forever."
        ),
    },
    {
        "name": "NOTEBOOK_API_MAX_QUEUED_CALLS",
        "default": "0",
        "description": (
            "With NOTEBOOK_API_MAX_CONCURRENT_CALLS set, the most synchronous "
            "requests allowed to wait for a free slot at once. A request "
            "arriving when that many are already waiting is refused at once "
            "with 503 and a Retry-After header, instead of holding a "
            "connection until it times out with 504. 0 (the default) allows "
            "any number to wait. Background tasks are bounded by "
            "NOTEBOOK_API_MAX_TASKS instead and are not counted."
        ),
    },
    {
        "name": "NOTEBOOK_API_DISABLE_DOCS",
        "default": "false",
        "description": (
            "Set to \"true\" to disable this app's own interactive /docs "
            "(Swagger UI), /redoc, and /openapi.json entirely (each "
            "returns a plain 404) -- every request this app accepts is "
            "already authenticated via X-API-Key, but the schema and "
            "docs UI themselves were always served with no such "
            "requirement, exposing every endpoint's name, parameters, "
            "and example payloads to anyone who can merely reach the "
            "deployment, not just anyone who could actually call it. "
            "This dashboard's own POST /api/export-openapi/export-sdk "
            "are unaffected either way: they call this app's own "
            "openapi() method directly (in-process, at compile/export "
            "time), never through the HTTP routes this setting disables."
        ),
    },
    {
        "name": "NOTEBOOK_API_REJECT_DEPRECATED",
        "default": "false",
        "description": (
            "Set to \"true\" to make every endpoint marked \"# "
            "notebook-to-api: deprecated\" answer 410 Gone (still with "
            "its Deprecation/X-Deprecation-Reason headers) instead of "
            "running the notebook function -- a reversible \"brownout\" "
            "that shows which callers break before the endpoint is "
            "actually removed from the notebook, without a recompile. "
            "Rejected calls still count toward GET /metrics' own "
            "\"deprecated_endpoint_calls\", so an operator can watch who "
            "is still calling during the brownout. Endpoints that are not "
            "deprecated are never affected."
        ),
    },
    {
        "name": "NOTEBOOK_API_ENFORCE_SUNSET",
        "default": "false",
        "description": (
            "Set to \"true\" to make each deprecated endpoint whose "
            "directive names a sunset date (\"sunset: YYYY-MM-DD\") "
            "answer 410 Gone automatically from that date on (UTC), "
            "exactly as NOTEBOOK_API_REJECT_DEPRECATED would -- so the "
            "removal date a caller was promised via the Sunset header "
            "actually takes effect without anyone having to flip a switch "
            "or recompile on the day. Deprecated endpoints without a "
            "sunset date, and every non-deprecated endpoint, are never "
            "affected."
        ),
    },
    {
        "name": "NOTEBOOK_API_HIDE_ERROR_DETAILS",
        "default": "false",
        "description": (
            "Set to \"true\" in production to keep notebook exception "
            "messages out of 500 responses: clients get \"'fn' raised "
            "ValueError\" with no message text, which can hold file "
            "paths, query fragments or tokens. The full message and "
            "traceback are still written to the server log."
        ),
    },
    {
        "name": "NOTEBOOK_API_JSON_LOGS",
        "default": "false",
        "description": (
            "Set to \"true\" to additionally emit one JSON-formatted "
            "access-log line per request to stdout -- {\"timestamp\", "
            "\"request_id\", \"method\", \"path\", \"status_code\", "
            "\"duration_ms\"} -- alongside uvicorn's own default "
            "plain-text access log, which this setting never disables or "
            "replaces. \"request_id\"/\"duration_ms\" are read straight "
            "back off the exact same X-Request-ID/X-Process-Time-Ms "
            "response headers this app's own request-id/process-time "
            "middleware already set on every response, so a value logged "
            "here can never drift from what a caller correlating its own "
            "logs against those headers already sees. Off by default -- "
            "uvicorn's own access log already covers every existing "
            "deployment's needs unchanged; a log-aggregation pipeline "
            "(Datadog, CloudWatch Logs Insights, an ELK stack, ...) that "
            "wants structured, machine-parseable per-request records "
            "instead of grepping uvicorn's own free-text line opts in "
            "here."
        ),
    },
]


def _deprecation_header_value(reason, max_length=200):
    """`reason` (a deprecation directive's own free-text argument, or
    None) reduced to something safe to send as an HTTP header value:
    printable ASCII only (no CR/LF, which would otherwise split the
    header), whitespace runs collapsed, truncated to `max_length`. None or
    a reason with nothing printable left returns None -- no header.
    """
    if not reason:
        return None
    cleaned = "".join(ch if 32 <= ord(ch) < 127 else " " for ch in reason)
    cleaned = " ".join(cleaned.split())[:max_length].rstrip()
    return cleaned or None


_SUNSET_DATE_PATTERN = re.compile(
    r"\bsunset\s*[:=]\s*(\d{4}-\d{2}-\d{2})\b", re.IGNORECASE
)


def _deprecation_sunset_date(reason):
    """The ISO date (YYYY-MM-DD) a deprecation `reason` names with a
    "sunset: YYYY-MM-DD" (or "sunset=...") marker anywhere in its text,
    or None -- also None for a malformed date like 2025-13-40, rather than
    emitting a Sunset header no client could parse.
    """
    if not reason:
        return None
    match = _SUNSET_DATE_PATTERN.search(reason)
    if not match:
        return None
    try:
        return datetime.date.fromisoformat(match.group(1)).isoformat()
    except ValueError:
        return None


def _sunset_http_date(iso_date):
    """`iso_date` (YYYY-MM-DD) as the IMF-fixdate RFC 8594's own Sunset
    header requires, e.g. "Wed, 31 Dec 2025 00:00:00 GMT"."""
    day = datetime.date.fromisoformat(iso_date)
    return email.utils.format_datetime(
        datetime.datetime(day.year, day.month, day.day, tzinfo=datetime.timezone.utc),
        usegmt=True,
    )


_TASK_STORE_SOURCE = '''\
import logging as _task_logging

TASK_STORE_PATH = os.getenv("NOTEBOOK_API_TASK_STORE_PATH", "").strip()
_TASK_JOURNAL_PATH = TASK_STORE_PATH + ".journal" if TASK_STORE_PATH else ""
_TASK_STORE_LOCK = threading.Lock()
_TASK_DIRTY_LOCK = threading.Lock()
_TASK_NOT_PERSISTED = ("_replay",)
_TASK_DIRTY = set()
_TASK_REMOVED = set()
# epoch: bumped by every compaction; a journal line is only valid for the snapshot of its epoch,
# so a crash between "write the new snapshot" and "empty the journal" can never replay old
# states over newer ones. records: lines appended since the last compaction.
_TASK_JOURNAL = {"epoch": 0, "records": 0}


class _Task(dict):
    """One task record. Every change marks it dirty, so saving writes only what changed."""

    def _touch(self):
        task_id = getattr(self, "_task_id", None)
        if task_id is not None:
            with _TASK_DIRTY_LOCK:
                _TASK_DIRTY.add(task_id)

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self._touch()

    def __delitem__(self, key):
        super().__delitem__(key)
        self._touch()

    def pop(self, key, *default):
        result = super().pop(key, *default)
        self._touch()
        return result

    def popitem(self):
        result = super().popitem()
        self._touch()
        return result

    def setdefault(self, key, default=None):
        result = super().setdefault(key, default)
        self._touch()
        return result

    def update(self, *args, **kwargs):
        super().update(*args, **kwargs)
        self._touch()

    def clear(self):
        super().clear()
        self._touch()


def _task_record(task):
    return {k: v for k, v in dict(task).items() if k not in _TASK_NOT_PERSISTED}


def _write_task_snapshot():
    """Atomically replace the snapshot with every task and start a new journal epoch.
    Called with _TASK_STORE_LOCK held."""
    snapshot = {tid: _task_record(task) for tid, task in list(TASKS.items())}
    epoch = _TASK_JOURNAL["epoch"] + 1
    tmp = f"{TASK_STORE_PATH}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "epoch": epoch, "tasks": snapshot}, fh, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, TASK_STORE_PATH)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _TASK_JOURNAL["epoch"] = epoch
    with open(_TASK_JOURNAL_PATH, "w", encoding="utf-8") as fh:  # emptied only after the snapshot is safe
        fh.flush()
        os.fsync(fh.fileno())
    _TASK_JOURNAL["records"] = 0


def _persist_tasks():
    """Append what changed since the last save to the journal (one line per changed or
    removed task, fsynced); fold the journal into a fresh snapshot once it outgrows the
    live tasks. The cost of a save no longer depends on how many tasks exist."""
    if not TASK_STORE_PATH:
        return
    with _TASK_STORE_LOCK:
        with _TASK_DIRTY_LOCK:
            dirty, removed = set(_TASK_DIRTY), set(_TASK_REMOVED)
            _TASK_DIRTY.clear()
            _TASK_REMOVED.clear()
        if not dirty and not removed:
            return
        try:
            if not os.path.exists(TASK_STORE_PATH):
                _write_task_snapshot()  # the first save creates the store, containing everything
                return
            epoch = _TASK_JOURNAL["epoch"]
            lines = [json.dumps({"e": epoch, "op": "del", "id": tid}) for tid in sorted(removed - dirty)]
            for tid in sorted(dirty):
                task = TASKS.get(tid)
                if task is None:
                    lines.append(json.dumps({"e": epoch, "op": "del", "id": tid}))
                else:
                    lines.append(json.dumps({"e": epoch, "op": "put", "id": tid, "task": _task_record(task)}, default=str))
            with open(_TASK_JOURNAL_PATH, "a", encoding="utf-8") as fh:
                fh.write("\\n".join(lines) + "\\n")
                fh.flush()
                os.fsync(fh.fileno())
            _TASK_JOURNAL["records"] += len(lines)
            if _TASK_JOURNAL["records"] > max(1000, 4 * len(TASKS)):
                _write_task_snapshot()
        except (OSError, TypeError, ValueError, RuntimeError) as exc:
            with _TASK_DIRTY_LOCK:  # keep them for the next save
                _TASK_DIRTY.update(dirty)
                _TASK_REMOVED.update(removed)
            _task_logging.getLogger("uvicorn.error").error(
                "could not save tasks to NOTEBOOK_API_TASK_STORE_PATH=%s: %s", TASK_STORE_PATH, exc
            )


class _TaskRegistry(dict):
    """dict of task_id -> task that saves itself whenever tasks come or go."""

    def __setitem__(self, key, value):
        task = value if isinstance(value, _Task) else _Task(value)
        task._task_id = key
        super().__setitem__(key, task)
        with _TASK_DIRTY_LOCK:
            _TASK_DIRTY.add(key)
            _TASK_REMOVED.discard(key)
        _persist_tasks()

    def __delitem__(self, key):
        super().__delitem__(key)
        with _TASK_DIRTY_LOCK:
            _TASK_DIRTY.discard(key)
            _TASK_REMOVED.add(key)
        _persist_tasks()

    def pop(self, key, *default):
        present = key in self
        result = super().pop(key, *default)
        if present:
            with _TASK_DIRTY_LOCK:
                _TASK_DIRTY.discard(key)
                _TASK_REMOVED.add(key)
            _persist_tasks()
        return result

    def clear(self):
        with _TASK_DIRTY_LOCK:
            _TASK_REMOVED.update(self.keys())
            _TASK_DIRTY.clear()
        super().clear()
        _persist_tasks()


TASKS = _TaskRegistry()


def _quarantine(path, log, reason):
    quarantine = f"{path}.corrupt-{int(time.time())}"
    os.replace(path, quarantine)
    log.error("%s is not valid task data (%s); moved to %s and starting empty", path, reason, quarantine)


def _load_persisted_tasks():
    if not TASK_STORE_PATH or not (os.path.exists(TASK_STORE_PATH) or os.path.exists(_TASK_JOURNAL_PATH)):
        return
    log = _task_logging.getLogger("uvicorn.error")
    stored, epoch = {}, 0
    if os.path.exists(TASK_STORE_PATH):
        try:
            with open(TASK_STORE_PATH, encoding="utf-8") as fh:
                raw = fh.read()
        except OSError as exc:
            raise RuntimeError(
                f"cannot read NOTEBOOK_API_TASK_STORE_PATH={TASK_STORE_PATH}: {exc}; "
                "fix its permissions or point the variable at a writable file"
            ) from exc
        try:
            document = json.loads(raw)
            stored = document["tasks"]
            if not isinstance(stored, dict):
                raise ValueError("'tasks' is not an object")
            epoch = int(document.get("epoch", 0))  # a pre-journal store has no epoch
        except (ValueError, KeyError, TypeError) as exc:
            _quarantine(TASK_STORE_PATH, log, exc)
            if os.path.exists(_TASK_JOURNAL_PATH):
                _quarantine(_TASK_JOURNAL_PATH, log, "its snapshot was corrupt")
            return
    if os.path.exists(_TASK_JOURNAL_PATH):
        replayed = 0
        with open(_TASK_JOURNAL_PATH, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    entry = json.loads(line)
                    if entry.get("e") != epoch:
                        continue  # written for an older snapshot, already folded into this one
                    if entry["op"] == "put" and isinstance(entry["task"], dict):
                        stored[entry["id"]] = entry["task"]
                    elif entry["op"] == "del":
                        stored.pop(entry["id"], None)
                    replayed += 1
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue  # a torn last line from a crash, or damage: skip just that line
        if replayed:
            log.info("replayed %d task journal record(s) from %s", replayed, _TASK_JOURNAL_PATH)
    _TASK_JOURNAL["epoch"] = epoch
    now = time.time()
    skipped = 0
    for task_id, task in stored.items():
        if not isinstance(task, dict) or not isinstance(task.get("status"), str):
            skipped += 1
            continue
        if task["status"] in ("queued", "processing"):
            task.update(
                status="failed", finished_at=now, interrupted_by_restart=True,
                error="interrupted_by_restart: the app restarted while this task was running; "
                      "its execution was not resumed",
            )
        restored = _Task(task)
        restored._task_id = task_id
        dict.__setitem__(TASKS, task_id, restored)
    if skipped:
        log.warning("ignored %d malformed task record(s) in %s", skipped, TASK_STORE_PATH)
    with _TASK_STORE_LOCK:
        try:
            _write_task_snapshot()  # one clean snapshot, empty journal
        except (OSError, TypeError, ValueError) as exc:
            log.error("could not save tasks to NOTEBOOK_API_TASK_STORE_PATH=%s: %s", TASK_STORE_PATH, exc)


_load_persisted_tasks()

# A task leaves "processing" exactly once; completed, failed and cancelled are final.
_TASK_TRANSITIONS = {"processing": ("completed", "failed", "cancelled")}


def _transition_task(task_id, status, **fields):
    """Move a task to a final status together with its result/error fields and finish time in
    one update, then save it. Refused (False) when the task is gone or already final, so a
    late completion, failure or cancellation can never overwrite what was recorded first."""
    task = TASKS.get(task_id)
    if task is None or status not in _TASK_TRANSITIONS.get(task.get("status"), ()):
        return False
    # The last progress a notebook reported is never lost to the save throttle: a task that ended keeps it (a failed or
    # cancelled one where it stopped), and a successful one is complete, with the message it ended on.
    pending = _PROGRESS_PENDING.pop(task_id, None)
    if status == "completed":
        last = pending or task.get("progress") or {}
        fields.setdefault("progress", {"fraction": 1.0, "message": last.get("message"), "updated_at": time.time()})
    elif pending is not None:
        fields.setdefault("progress", pending)
    task.update(status=status, finished_at=time.time(), **fields)
    _persist_tasks()
    return True


def _cancel_finished_task(task_id):
    """A cancel that lands just after the task's outcome was recorded: the record becomes `cancelled`, loses its result and
    gets its finish time in ONE registry write (a replacement record), so no reader or retention sweep ever sees a final
    status without its finish time or a cancelled task that still carries a result. False when the task is gone."""
    task = TASKS.get(task_id)
    if task is None:
        return False
    fresh = {key: value for key, value in task.items() if key != "result"}
    fresh.update(status="cancelled", finished_at=time.time())
    if TASKS.get(task_id) is not task:
        return False
    TASKS[task_id] = fresh
    return True
'''


_WEBHOOK_GUARD_SOURCE = '''\
import http.client

# Ports of internal services that are never legitimate webhook receivers.
_WEBHOOK_BLOCKED_PORTS = frozenset({
    22, 23, 25, 110, 111, 135, 139, 143, 445, 465, 587, 993, 995, 1433, 1521,
    2049, 2375, 2376, 3306, 3389, 5432, 5900, 6379, 9200, 11211, 27017,
})
# Cloud metadata endpoints that look globally routable.
_WEBHOOK_BLOCKED_IPS = frozenset({
    ipaddress.ip_address("168.63.129.16"),
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("100.100.100.200"),
    ipaddress.ip_address("fd00:ec2::254"),
})


def _webhook_ip_unsafe(address):
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    return (
        ip in _WEBHOOK_BLOCKED_IPS or not ip.is_global
        or ip.is_private or ip.is_loopback or ip.is_link_local
        or ip.is_reserved or ip.is_multicast or ip.is_unspecified
    )


def _is_unsafe_webhook_host(url):
    """Submission/redirect-time screen of a callback URL. The connection itself
    re-resolves and re-validates at connect time (_webhook_connect)."""
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
        if not hostname or parsed.username or parsed.password:
            return True
        port = parsed.port
        if port is not None and (port < 1 or port in _WEBHOOK_BLOCKED_PORTS):
            return True
        for info in socket.getaddrinfo(hostname, port or 443):
            if _webhook_ip_unsafe(info[4][0]):
                return True
    except (socket.gaierror, ValueError, OSError):
        return True
    return False


def _webhook_connect(host, port, timeout):
    """Resolve, validate and connect in one step: the socket goes to an address
    that was just validated, so DNS cannot change between check and connect."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos or any(_webhook_ip_unsafe(info[4][0]) for info in infos):
        raise OSError("callback_url resolves to a non-public address; refusing to connect")
    last = None
    for family, kind, proto, _canon, sockaddr in infos:
        sock = socket.socket(family, kind, proto)
        sock.settimeout(timeout)
        try:
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            sock.close()
            last = exc
    raise last


class _WebhookHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = _webhook_connect(self.host, self.port, self.timeout)


class _WebhookHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        sock = _webhook_connect(self.host, self.port, self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _WebhookHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        if getattr(req, "_notebook_webhook", False):
            return self.do_open(_WebhookHTTPConnection, req)
        return super().http_open(req)


class _WebhookHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        if getattr(req, "_notebook_webhook", False):
            return self.do_open(_WebhookHTTPSConnection, req, context=self._context)
        return super().https_open(req)
'''


def _isolated_execution_source(module="isolated_execution"):
    """Source of backend/runtime/<module>.py minus its module
    docstring and __future__ import, for inlining into a generated app."""
    src = (Path(__file__).resolve().parent.parent / "runtime" / f"{module}.py").read_text(encoding="utf-8")
    body = src.split("from __future__ import annotations\n", 1)[1]
    return body.strip("\n")


def _generated_app_env_var_default(name):
    """The default value GENERATED_APP_ENV_VARS declares for `name`,
    embedded into the matching os.getenv(name, default) call generated
    below -- see GENERATED_APP_ENV_VARS' own docstring for why codegen
    reads it from there instead of repeating the literal a second time.
    """
    from backend.generator import security_profile

    if name in security_profile.DEPLOYMENT_ONLY_DEFAULTS:
        # Switched on by the deployment artifacts (Dockerfile, compose, Kubernetes), not compiled into the app, so
        # importing or running the generated app directly (smoke tests, previews, `uvicorn`) is unchanged.
        return next(entry["default"] for entry in GENERATED_APP_ENV_VARS if entry["name"] == name)
    return next(
        entry["default"] for entry in security_profile.apply(GENERATED_APP_ENV_VARS)
        if entry["name"] == name
    )


def _auth_and_rate_limit_error_responses():
    """The {401, 429} OpenAPI response entries every generated notebook-
    function endpoint can actually produce, regardless of what the
    notebook function itself does -- verify_api_key/_enforce_rate_limit
    (both above) run via Depends(verify_api_key) before the endpoint's
    own body ever executes, for every one of them, sync or background.

    Before this, a generated endpoint's own OpenAPI schema documented
    only its 200 response and FastAPI's own automatically-added 422
    (Pydantic validation error) -- FastAPI has no way to infer a plain
    dependency function's own `raise HTTPException(...)` calls the way
    it already does for 422, so 401 (an invalid/missing X-API-Key) and
    429 (NOTEBOOK_API_RATE_LIMIT_PER_MINUTE exceeded) were completely
    undocumented in the served schema, /docs, and any third-party tool
    generating a client from it -- even though every single endpoint
    already requires passing both checks before its own body ever runs.
    The exact numeric limit/window for 429 is a runtime NOTEBOOK_API_*
    env var this function has no way to know at compile time (see
    GENERATED_APP_ENV_VARS), so its own description points at the
    variable name instead of a number that could be wrong the moment an
    operator overrides the default.
    """
    return {
        401: {
            "description": "Missing or invalid X-API-Key header.",
            "content": {
                "application/json": {
                    "example": {"detail": "Invalid API key"}
                }
            },
        },
        # MaxRequestBodySizeMiddleware answers 413 for any oversized POST body
        # before the endpoint runs; the limit is a runtime env var, so the
        # description names it rather than a number.
        413: {
            "description": (
                "Request body larger than NOTEBOOK_API_MAX_REQUEST_BYTES."
            ),
            "content": {
                "application/json": {
                    "example": {
                        "detail": (
                            "Request body exceeds the maximum allowed size "
                            "of 10485760 bytes"
                        )
                    }
                }
            },
        },
        429: {
            "description": (
                "Rate limit exceeded (see "
                "NOTEBOOK_API_RATE_LIMIT_PER_MINUTE)."
            ),
            "content": {
                "application/json": {
                    "example": {
                        "detail": (
                            "Rate limit exceeded: 60 requests per 60s "
                            "per API key"
                        )
                    }
                }
            },
        },
    }


def _field_name(arg):
    """The Pydantic request-model attribute for one notebook parameter.

    Pydantic rejects field names with a leading underscore ("Fields must not
    use names with leading underscores"), which raised at import -- crashing
    the *whole* generated app, compile having succeeded -- for any notebook
    function with a parameter like `_df` or `__x`. Such a parameter is stored
    under a `p`-prefixed attribute and keeps its real name as the field's
    alias, so the JSON request body, OpenAPI schema and SDKs still use the
    parameter's actual name.
    """
    name = arg["name"]
    if name in RESERVED_PYDANTIC_FIELD_NAMES or name in _ANNOTATION_SHADOWING_NAMES:
        return f"p_{name}"
    if name.startswith("_"):
        return f"p{name}"
    # A real parameter already named like one of the renamed attributes
    # (`p_x` next to `_x`, `p_json` next to `json`) would share its field and
    # silently receive the other one's value, so it moves out of that range.
    if re.match(r"p+_", name):
        return f"p{name}"
    return name


def _arg_value_expr(arg):
    """The expression for one request field's value (see _coerced_arg_expr); a default only the
    isolated child can compute is passed on as it is."""
    expression, field = _coerced_arg_expr(arg), f"req.{_field_name(arg)}"
    if expression == field or not arg.get("has_default") or arg.get("default_is_literal", True):
        return expression
    return f"({field} if {field} is _CONFINED_DEFAULT else {expression})"


def _coerced_arg_expr(arg):
    """Plain `req.name`, or wrapped in _coerce_array_like for a numpy/pandas-annotated parameter."""
    kind = _array_like_kind(arg.get("type"))
    if kind:
        return f"_coerce_array_like(req.{_field_name(arg)}, {kind!r})"
    binary = _binary_kind(arg.get("type"))
    if binary:
        return f"_coerce_binary(req.{_field_name(arg)}, {binary!r})"
    if arg.get("type") and arg.get("kind") not in ("var_positional", "var_keyword"):
        annotation, _ = _arg_annotation_source(arg)
        if _needs_safe_annotation(annotation):
            return f"_decode_nested_binary(_rebuild_unmodeled(req.{_field_name(arg)}, {annotation}))"
    container = _array_like_container(arg.get("type"))
    if container:
        return (
            f"_coerce_array_like_items(req.{_field_name(arg)}, "
            f"{container[0]!r}, {container[1]!r})"
        )
    if arg.get("type") and str(arg.get("type")).strip() not in _PLAIN_ARG_TYPES:
        return f"_decode_nested_binary(req.{_field_name(arg)})"  # bytes inside a model it holds (see _decode_b64_bytes)
    return f"req.{_field_name(arg)}"


# Annotations that can hold no model, so no bytes field: their request value is passed on as it is.
_PLAIN_ARG_TYPES = frozenset({"int", "float", "str", "bool", "complex", "None", "Any", "typing.Any", "object",
                              "list[int]", "list[str]", "list[float]", "dict", "list"})


def _call_arg_expr(arg):
    """Render a single argument for the notebook_module.<fn>(...) call.

    Keyword-only parameters (those after a bare `*`, e.g.
    `def train(data, *, epochs=10)`) cannot be passed positionally, so
    they must be forwarded as `name=req.name` rather than plain `req.name`.

    A `**kwargs` catch-all (kind "var_keyword", see extract_functions_
    from_code, backend/parser/ast_parser.py) is rendered as `**req.name`
    instead -- its own request field is a single Dict[str, Any], and the
    notebook function's own `**kwargs` parameter expects each of that
    dict's keys spread in as its own keyword, not the whole dict nested
    under a literal "name" keyword (which the notebook function would
    never see: its own **kwargs only catches keywords it didn't already
    declare by name, and "name" isn't one of them).
    """
    if arg.get("kind") == "var_keyword":
        return f"**req.{_field_name(arg)}"
    # `*args` (kind "var_positional"): its List field is spread back in as
    # separate positional values, the counterpart of **kwargs above.
    if arg.get("kind") == "var_positional":
        return f"*{_arg_value_expr(arg)}"
    if arg.get("kind") == "keyword_only":
        return f"{arg['name']}={_arg_value_expr(arg)}"
    return _arg_value_expr(arg)


# typing.__all__, not dir(typing): dir() also lists the deprecated `io` and
# `re` pseudo-submodules, so `io.BytesIO` / `re.Pattern` annotations were
# "qualified" as typing names and imported from typing -- breaking the app.
_TYPING_EXPORTS = frozenset(typing.__all__)
_BUILTIN_NAMES = frozenset(dir(builtins))


# Names the annotation rewriter pointed at notebook_module during the current
# generate_fastapi_code call (see the fallback emitted after the notebook import).
_ANNOTATION_NOTEBOOK_NAMES: set[str] = set()
_ANNOTATION_DOTTED_ROOTS: set[str] = set()


class _AnnotationNameQualifier(ast.NodeTransformer):
    """Rewrites bare names in a type-annotation AST so every name the
    generated Pydantic model references is actually resolvable.

    A name that belongs to `typing` (List, Dict, Optional, Union, ...) is
    left alone but recorded so the caller can emit the matching
    `from typing import ...` line. Any other name that isn't a Python
    builtin is assumed to come from the notebook itself -- a class/Enum it
    defines, or something it imported at module level -- since the
    function using it as an annotation lives in that same module, the bare
    name must already resolve there. It's rewritten to
    `notebook_module.<name>` (the alias the generated app already imports
    the notebook's runtime module under) instead of failing with a
    NameError/PydanticUserError when the model class is built.
    """

    def __init__(self, forward_refs=True):
        self.typing_names = set()
        # Quoted strings are forward references only in an annotation, never in
        # a default-value expression (`float('inf')`).
        self._forward_refs = forward_refs
        # Names a lambda's parameters / a comprehension's targets bind: they
        # belong to that inner scope, not the notebook module. A default like
        # `cb=lambda v: v` or `[i for i in range(3)]` used to have its own `v`
        # / `i` rewritten to notebook_module.v / .i, which don't exist.
        self._bound = []

    def visit_Lambda(self, node):
        args = node.args
        names = {a.arg for a in args.posonlyargs + args.args + args.kwonlyargs}
        names |= {a.arg for a in (args.vararg, args.kwarg) if a}
        self._bound.append(names)
        try:
            return self.generic_visit(node)
        finally:
            self._bound.pop()

    def _visit_comprehension(self, node):
        names = {
            target.id
            for generator in node.generators
            for target in ast.walk(generator.target)
            if isinstance(target, ast.Name)
        }
        self._bound.append(names)
        try:
            return self.generic_visit(node)
        finally:
            self._bound.pop()

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = _visit_comprehension

    @staticmethod
    def _subscript_base_name(node):
        base = node.value
        return base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", None)

    def visit_Subscript(self, node):
        # Literal["a", "b"] holds values, and Annotated[T, Field(...)] holds
        # metadata -- strings there are not forward references.
        base_name = self._subscript_base_name(node)
        if base_name == "Literal":
            node.value = self.visit(node.value)
            return node
        if base_name == "Annotated" and isinstance(node.slice, ast.Tuple) and node.slice.elts:
            node.value = self.visit(node.value)
            node.slice.elts[0] = self.visit(node.slice.elts[0])
            # `Field(ge=LIMIT)`: LIMIT is the notebook's own name; Field is the app's own import.
            forward_refs, self._forward_refs = self._forward_refs, False
            self._bound.append({"Field"})
            try:
                node.slice.elts[1:] = [self.visit(meta) for meta in node.slice.elts[1:]]
            finally:
                self._bound.pop()
                self._forward_refs = forward_refs
            return node
        return self.generic_visit(node)

    def visit_Constant(self, node):
        # A quoted annotation -- `x: "Later"`, `List["Node"]` -- is a forward
        # reference, which Pydantic can't resolve against the generated app's
        # own namespace (the class lives in notebook_module): the schema, and
        # so /openapi.json and every call, failed with a 500. Rewritten as
        # the expression it names, qualified like any other annotation name.
        if self._forward_refs and isinstance(node.value, str):
            try:
                inner = ast.parse(node.value, mode="eval").body
            except SyntaxError:
                return node
            return self.visit(inner)
        return node

    def visit_Attribute(self, node):
        if isinstance(node.value, ast.Name):
            _ANNOTATION_DOTTED_ROOTS.add(node.value.id)
        return self.generic_visit(node)

    def visit_Name(self, node):
        if any(node.id in names for names in self._bound):
            return node

        if node.id in _TYPING_EXPORTS:
            self.typing_names.add(node.id)
            return node

        if node.id in _BUILTIN_NAMES:
            return node

        _ANNOTATION_NOTEBOOK_NAMES.add(node.id)
        return ast.copy_location(
            ast.Attribute(
                value=ast.Name(id="notebook_module", ctx=ast.Load()),
                attr=node.id,
                ctx=node.ctx,
            ),
            node,
        )


_SAFE_ANNOTATION_MODULES = (
    "datetime.", "pathlib.", "decimal.", "uuid.", "typing.", "enum.",
    "ipaddress.", "fractions.",
)
_RISKY_TYPING_NAMES = frozenset({
    "Iterator", "AsyncIterator", "AsyncIterable", "Awaitable", "Coroutine",
    "AsyncGenerator", "TypedDict",
    # typing names Pydantic can't model or can't draw a JSON schema for:
    # `cb: Callable[[int], int]` broke /openapi.json, the rest the import.
    "Callable", "IO", "TextIO", "Match", "Sized", "ContextManager",
    "AsyncContextManager", "ByteString", "SupportsInt", "SupportsFloat",
    "SupportsAbs", "SupportsBytes", "SupportsComplex", "SupportsIndex",
    "SupportsRound", "NoReturn", "Never", "ParamSpec", "Protocol",
    # Builtin classes Pydantic has no schema for (`r: range`, `s: slice`).
    "range", "slice", "memoryview", "bytearray", "type", "BaseException",
    "Exception",
    # Builtin *functions* written as annotations (`x: any`, `cb: callable`).
    "any", "callable",
})


def _is_undecodable_bytes(value):
    if not isinstance(value, (bytes, bytearray)):
        return False
    try:
        bytes(value).decode("utf-8")
        return False
    except UnicodeDecodeError:
        return True


def _is_call_expression(source):
    try:
        return isinstance(ast.parse(source, mode="eval").body, ast.Call)
    except (SyntaxError, TypeError, ValueError):
        return False


def _needs_safe_annotation(annotation_source):
    """Whether a resolved annotation could be a type Pydantic can't model --
    anything from the notebook's own namespace, a dotted attribute of a
    module other than a few well-supported stdlib ones (`re.Pattern`,
    `np.float64`, ...), or a typing generic Pydantic has no schema for
    (`Iterator[int]`, `typing.TypedDict` on Python < 3.12). Such a field is
    wrapped in _safe_annotation; every other annotation is emitted exactly as
    written."""
    if "notebook_module." in annotation_source:
        return True
    try:
        tree = ast.parse(annotation_source, mode="eval")
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in _RISKY_TYPING_NAMES:
            return True
        if isinstance(node, ast.Attribute):
            dotted = ast.unparse(node)
            if dotted.split(".")[-1] in _RISKY_TYPING_NAMES:
                return True
            if not dotted.startswith(_SAFE_ANNOTATION_MODULES):
                return True
    return False


def _request_param(func, model_name):
    """The `req` parameter declaration. A function with no required parameter
    (`def status(): ...`, `def run(n: int = 1)`) accepts a POST with no body
    at all -- plain `curl -X POST /status` -- instead of answering 422
    "Field required" for the body itself."""
    if any(
        not arg.get("has_default")
        and arg.get("kind") not in ("var_positional", "var_keyword")
        for arg in func.get("args", [])
    ):
        return f"req: {model_name}"
    return f"req: _Annotated[{model_name}, _Body(default_factory={model_name})]"


def _endpoint_python_name(func_name):
    """The Python identifier an endpoint handler is defined under in the
    generated app.py. Normally the notebook function's own name -- but a
    function named like a Python builtin (`list`, `int`, `set`, `range`,
    `type`, `isinstance`, `getattr`, ...) would, defined at app.py's module
    level, shadow that builtin for the app's *own* code, which uses them: every
    endpoint (not just that one) then failed with a 500, and /openapi.json
    with them. The route path, operation id and summary all come from the
    real name, so only the internal identifier changes.
    """
    return f"_endpoint_{func_name}" if func_name in _BUILTIN_NAMES else func_name


def _build_model_names(functions):
    """Map each function's name to a Pydantic request-model class name,
    guaranteed unique even when two function names collide once reduced
    to a class name (e.g. "get_data" and "Get_data" -- only the first
    character was ever uppercased, so both produced the identical class
    name "Get_dataRequest", and the second definition silently shadowed
    the first's fields: whichever endpoint referenced that name ended up
    validating requests against the *other* function's parameters).

    A function's own name is taken too: `def TRequest()` next to `def t()`
    had `t`'s model class `TRequest` rebound to the endpoint function, so
    the app failed to import (`Body(PydanticUndefined)` is not a field).
    """
    used_names = {func["name"] for func in functions}
    model_names = {}

    for func in functions:
        func_name = func["name"]
        base_name = f"{func_name[0].upper()}{func_name[1:]}Request"
        candidate = base_name
        suffix = 2

        while candidate in used_names:
            candidate = f"{base_name}_{suffix}"
            suffix += 1

        used_names.add(candidate)
        model_names[func_name] = candidate

    return model_names


def _literal_source(value):
    """`repr(value)`, except a non-finite float (a default like `1e400`, which
    Python folds to inf) is written `float('inf')` / `float('nan')`: a bare
    `inf` is a NameError when the generated model class is built, taking the
    whole app down at import."""
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        return f"float({str(value)!r})"
    if isinstance(value, (list, tuple)):
        inner = ", ".join(_literal_source(item) for item in value)
        if isinstance(value, list):
            return f"[{inner}]"
        return f"({inner},)" if len(value) == 1 else f"({inner})"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_literal_source(k)}: {_literal_source(v)}" for k, v in value.items()) + "}"
    return repr(value)


def _json_safe_example(value):
    """`value` reduced to what JSON can carry, for the request model's
    schema example: a set becomes a (sorted when possible) list, a tuple a
    list, bytes a string, NaN/inf null. The example is built from parameter
    defaults, and a raw set in it made Pydantic fail building the schema
    ("unhashable type: 'set'") -- /openapi.json and /docs with it."""
    if isinstance(value, dict):
        return {str(k): _json_safe_example(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        try:
            items = sorted(value)
        except TypeError:
            items = list(value)
        return [_json_safe_example(v) for v in items]
    if isinstance(value, (list, tuple)):
        return [_json_safe_example(v) for v in value]
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        return None
    return value


_ARRAY_LIKE_ALIASES = {"np", "numpy", "pd", "pandas", "npt"}
_ARRAY_LIKE_KINDS = {
    "ndarray": "ndarray", "NDArray": "ndarray",
    "DataFrame": "dataframe", "Series": "series",
}


def _array_like_kind(type_str):
    """"ndarray" / "dataframe" / "series" when `type_str` (a raw
    `ast.unparse`d annotation) is a numpy array or pandas frame/series --
    bare, subscripted (`npt.NDArray[np.float64]`), or made optional
    (`Optional[...]`, `... | None`) -- else None.

    Pydantic can't build a schema for these, so a notebook function taking
    one used to crash the *entire* generated app at import
    (PydanticSchemaGenerationError), not just its own endpoint. The request
    field becomes plain JSON (a list, or records/columns for a frame) and
    _coerce_array_like rebuilds the real object before calling the function.
    """
    if not type_str:
        return None
    try:
        node = ast.parse(type_str, mode="eval").body
    except SyntaxError:
        return None
    while True:
        if isinstance(node, ast.Subscript):
            base = node.value
            base_name = base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", None)
            if base_name == "Optional":
                node = node.slice
                continue
            node = base
            continue
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            sides = [side for side in (node.left, node.right)
                     if not (isinstance(side, ast.Constant) and side.value is None)]
            if len(sides) == 1:
                node = sides[0]
                continue
            return None
        break
    if isinstance(node, ast.Attribute):
        root = node.value
        if isinstance(root, ast.Name) and root.id in _ARRAY_LIKE_ALIASES:
            return _ARRAY_LIKE_KINDS.get(node.attr)
        return None
    if isinstance(node, ast.Name) and node.id == "NDArray":
        return "ndarray"
    return None


_BINARY_KINDS = {
    "bytes": "bytes", "bytearray": "bytes",
    "BytesIO": "bytesio", "BinaryIO": "bytesio",
}


BYTES_RESULT_NOTE = ("Bytes, sent as UTF-8 text when they decode as UTF-8, otherwise as a data: URI "
                     "(data:<mime>;base64,<base64>); not plain base64.")


def _binary_kind(type_str):
    """"bytes" / "bytesio" when `type_str` is `bytes`/`bytearray` or a
    binary file object (`io.BytesIO`, `typing.BinaryIO`, `IO[bytes]`),
    optionally made Optional -- else None.

    JSON has no bytes, so these arrive as a string. Before, a `bytes`
    parameter got the UTF-8 bytes of whatever string was sent -- including
    the `data:...;base64,` URI this same app returns for binary results, so
    an image could not round-trip -- and a BytesIO parameter got the bare
    str (a 500 on `.read()`). _coerce_binary decodes a data URI and wraps
    the result in a BytesIO when the function asked for a file object.
    """
    if not type_str:
        return None
    try:
        node = ast.parse(type_str, mode="eval").body
    except SyntaxError:
        return None
    while True:
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            sides = [side for side in (node.left, node.right)
                     if not (isinstance(side, ast.Constant) and side.value is None)]
            if len(sides) != 1:
                return None
            node = sides[0]
            continue
        if isinstance(node, ast.Subscript):
            base = node.value
            base_name = base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", None)
            if base_name == "Optional":
                node = node.slice
                continue
            if base_name == "IO" and ast.unparse(node.slice) == "bytes":
                return "bytesio"
            return None
        break
    name = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", None)
    return _BINARY_KINDS.get(name) if isinstance(name, str) else None


_LIST_CONTAINER_NAMES = {"List", "list", "Sequence", "Iterable", "Collection"}
_DICT_CONTAINER_NAMES = {"Dict", "dict", "Mapping"}


def _array_like_container(type_str):
    """("list" | "dict", kind) when `type_str` is a list/sequence of numpy
    arrays or pandas frames/series (`List[np.ndarray]`, `*arrays:
    np.ndarray` -- which the parser stores as `List[np.ndarray]`) or a
    str-keyed dict of them (`Dict[str, pd.DataFrame]`), optionally made
    Optional -- else None.

    _array_like_kind only recognizes a bare array-like annotation, so these
    reached the function as plain nested lists/dicts and `arr.sum()` /
    `df.columns` raised AttributeError (a 500). Each item is now rebuilt
    with _coerce_array_like instead.
    """
    if not type_str:
        return None
    try:
        node = ast.parse(type_str, mode="eval").body
    except SyntaxError:
        return None
    while True:
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            sides = [side for side in (node.left, node.right)
                     if not (isinstance(side, ast.Constant) and side.value is None)]
            if len(sides) != 1:
                return None
            node = sides[0]
            continue
        if not isinstance(node, ast.Subscript):
            return None
        base = node.value
        base_name = base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", None)
        if base_name == "Optional":
            node = node.slice
            continue
        break
    if base_name in _LIST_CONTAINER_NAMES:
        kind = _array_like_kind(ast.unparse(node.slice))
        return ("list", kind) if kind else None
    if base_name in _DICT_CONTAINER_NAMES and isinstance(node.slice, ast.Tuple) \
            and len(node.slice.elts) == 2:
        kind = _array_like_kind(ast.unparse(node.slice.elts[1]))
        return ("dict", kind) if kind else None
    return None


def _resolve_annotation_source(type_str, forward_refs=True):
    """Turn a raw `ast.unparse`d annotation string (as stored in
    arg["type"] by the parser) into source the generated app can actually
    evaluate, plus the set of `typing` names it needs imported.

    Before this, arg["type"] was written into the generated Pydantic model
    verbatim: `List[float]`, `Optional[str]`, `Dict[str, Any]`, or a
    notebook-defined class/Enum name all produced a field annotation
    referencing a name nothing in the generated file ever imports, which
    breaks model construction (`PredictRequest.model_json_schema()` /
    `model_rebuild()`) the first time FastAPI actually needs the schema --
    i.e. on the very first request or /docs load, not at compile time.
    """
    if not type_str:
        return "str", set()

    if _array_like_kind(type_str):
        return "Any", {"Any"}

    if _binary_kind(type_str):
        if "Optional[" in type_str or "None" in type_str:
            return "Optional[str]", {"Optional"}
        return "str", set()

    container = _array_like_container(type_str)
    if container:
        source, names = (
            ("List[Any]", {"List", "Any"}) if container[0] == "list"
            else ("Dict[str, Any]", {"Dict", "Any"})
        )
        if "Optional[" in type_str or "None" in type_str:
            return f"Optional[{source}]", names | {"Optional"}
        return source, names

    try:
        tree = ast.parse(type_str, mode="eval")
    except SyntaxError:
        return type_str, set()

    qualifier = _AnnotationNameQualifier(forward_refs=forward_refs)
    rewritten = qualifier.visit(tree)
    ast.fix_missing_locations(rewritten)

    return ast.unparse(rewritten), qualifier.typing_names


def _arg_annotation_source(arg):
    """(annotation source, typing names) for one notebook parameter.

    A parameter with no annotation used to be forced to `str` -- even one
    with a numeric default -- so the most ordinary notebook function,
    `def add(a, b): return a + b`, answered `add(1, 2)` with a 422 "Input
    should be a valid string", and `def f(n=10)` advertised `n` as a string
    with an int default. With no annotation, the type now comes from the
    default's own literal type (bool/int/float/str/list/dict), and is `Any`
    when there's no usable default either, so any JSON value is accepted.
    """
    if arg.get("type"):
        return _resolve_annotation_source(arg["type"])
    if arg.get("has_default") and arg.get("default_is_literal", True):
        default = arg.get("default")
        # `def f(rate=0)` / `def f(width=1)`: a whole-number default is how
        # notebooks write a value that is just as often fractional, and a bare
        # `int` field rejected 0.25 with a 422 although the function takes it.
        # An int stays an int (`range(n)` still works); a fraction becomes a float.
        if isinstance(default, int) and not isinstance(default, bool):
            return "Union[int, float]", {"Union"}
        for python_type, name in (
            (bool, "bool"), (int, "int"), (float, "float"),
            (str, "str"), (list, "list"), (dict, "dict"),
        ):
            if isinstance(default, python_type):
                return name, set()
    return "Any", {"Any"}


def _annotation_has_own_field_description(type_str):
    """Whether `type_str` (a raw `ast.unparse`d annotation, as stored in
    arg["type"] by the parser -- the *original*, pre-
    _resolve_annotation_source string, not its notebook_module-qualified
    rewrite) is an `Annotated[T, ..., Field(..., description=...), ...]`
    whose own metadata already carries a description.

    generate_fastapi_code below always used to append its own
    `description=repr(field_description)` to every field's `Field(...)`
    call, unconditionally -- including a field whose annotation is
    itself `Annotated[int, Field(gt=0, description="must be positive")]`,
    a increasingly common way for a notebook author to document (and
    constrain) a parameter directly on modern Pydantic v2. Confirmed
    exploitable before this: Pydantic merges the `Annotated[...]`
    metadata's own FieldInfo with the one assigned as the field's default
    value, and the *assigned* one's "description" wins on conflict --
    so the notebook author's own carefully-written "must be positive"
    was silently replaced by the generic, auto-generated "Parameter 'x'
    of type Annotated[int, Field(gt=0, description=...)]" in the actual
    served OpenAPI schema and both generated SDK clients, with nothing
    to indicate the author's own description had been discarded.
    Skipping the generated description entirely whenever the annotation
    already supplies its own leaves every other `Field(...)` argument
    (gt, le, a default, ...) working exactly as before -- this only ever
    suppresses the one field this codebase has no business overriding.
    """
    if not type_str:
        return False

    try:
        tree = ast.parse(type_str, mode="eval").body
    except SyntaxError:
        return False

    if not isinstance(tree, ast.Subscript):
        return False

    base = tree.value
    base_name = (
        base.id if isinstance(base, ast.Name)
        else getattr(base, "attr", None)
    )

    if base_name != "Annotated":
        return False

    metadata_slice = tree.slice
    metadata = (
        metadata_slice.elts if isinstance(metadata_slice, ast.Tuple)
        else [metadata_slice]
    )

    for item in metadata[1:]:

        if not isinstance(item, ast.Call):
            continue

        func = item.func
        func_name = (
            func.id if isinstance(func, ast.Name)
            else getattr(func, "attr", None)
        )

        if func_name != "Field":
            continue

        if any(kw.arg == "description" for kw in item.keywords):
            return True

    return False


# Template for generating the FastAPI application source code
# generate_fastapi_code collects the names its annotations reference in the
# module-level _ANNOTATION_* sets above, clearing them on entry. Two
# generations running at once (the dashboard's preview routes and compile
# endpoints run in a thread pool) cleared and filled each other's sets, so
# one app's missing-name fallbacks leaked into another's generated code.
_GENERATE_LOCK = threading.RLock()


def _serialized(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with _GENERATE_LOCK:
            return func(*args, **kwargs)

    return wrapper


@_serialized
def generate_fastapi_code(
    functions, package_name="generated", source_notebook_sha256=None,
    notebook_to_api_version="1.0.0", background_overrides=None,
    deprecated_overrides=None, retired_endpoints=None, timeout_overrides=None,
    rate_limit_overrides=None, cache_overrides=None, tag_overrides=None,
    declared_env_names=(),
):
    """Generate FastAPI app code for the given functions.

    Each function is examined via resolve_is_background above: if its
    name contains any of the LONG_RUNNING_KEYWORDS (or `background_overrides`
    explicitly says so), an endpoint is created that enqueues the
    function as a BackgroundTask and returns a task_id. Otherwise a
    regular synchronous endpoint is generated.

    `background_overrides` (optional) is _extract_background_overrides's
    own result (backend/compiler.py) -- see resolve_is_background's own
    docstring above for what it overrides and why.

    `deprecated_overrides` (optional) is _extract_deprecated_functions's
    own {name: reason_or_None} result (backend/compiler.py) -- see
    resolve_deprecation's own docstring above for what it means. A
    deprecated function's own route is generated with FastAPI's standard
    `deprecated=True` (rendered by Swagger UI/Redoc as a strikethrough
    with a warning, and honored by most third-party OpenAPI-driven
    tooling with no further change needed on this project's own side),
    and its own reason, when given, is prepended to the endpoint's
    OpenAPI "description" as a "**Deprecated.**" notice -- the identical
    "author's own words over nothing at all" precedent response_description
    above already establishes for "Returns:"/"Raises:" docstring sections,
    applied here to a directive's own free-text argument instead of a
    docstring section.

    package_name is the top-level package the generated app imports its
    runtime module from (`<package_name>.runtime.notebook_module`). It
    must match the basename of wherever this generated code actually gets
    written -- see compiler.package_name_for_output_dir.

    source_notebook_sha256 (optional) is baked into the generated app
    itself as a fixed constant, returned by its own GET /info -- see that
    endpoint's own "source_notebook_sha256" field below for why this
    exists: a running deployed container had no way to self-report which
    exact notebook content actually produced it, short of cross-
    referencing this dashboard's own deploy/compile history externally
    (assuming that history is even still available, and the caller
    already knows which dashboard/tag to look under). None (the default,
    used by any caller not passing it) means "unknown" -- GET /info
    reports it as null, exactly as if this parameter didn't exist.

    notebook_to_api_version (optional) is baked into the generated app
    the identical way, as its own "generator_version" (GET /), "version"
    (GET /info), and -- unlike those first two, this one was missed the
    first time this parameter was added, and only caught afterward --
    the FastAPI(...) app object's own `version=` kwarg itself, which
    `custom_openapi` (below) passes straight through to
    get_openapi(..., version=app.version, ...) as this app's own
    OpenAPI "info.version". All three previously carried the identical
    hardcoded "1.0.0" literal, completely unrelated to which actual
    version of this tool compiled the app, the same "two independent,
    inevitably-drifting hardcoded version literals" bug NOTEBOOK_TO_API_
    VERSION (backend/compiler.py) was already introduced to deduplicate
    for this dashboard's own GET /api/health and GET / -- just never
    threaded through to the *generated* app's own three literals. Unlike
    "generator_version"/"version" (informational JSON fields only), a
    stale "info.version" is user-visible in every compiled app's own
    /docs (Swagger UI) and gets baked directly into whatever POST
    /api/export-openapi writes out (export_openapi_schema serializes
    app.openapi() unchanged) -- the exact schema any external tooling
    (an API catalog, a codegen tool other than this project's own
    generate_python_sdk/generate_typescript_sdk, which never read
    "info.version" themselves) would read "info.version" from.
    compile_notebook_to_api (backend/compiler.py) always passes its own
    NOTEBOOK_TO_API_VERSION here; the "1.0.0" default is only ever seen
    by a caller of this function that doesn't (a direct unit test, most
    commonly), preserving this function's previous literal exactly for
    it rather than silently changing behavior no caller asked for.
    """
    _ANNOTATION_NOTEBOOK_NAMES.clear()
    _ANNOTATION_DOTTED_ROOTS.clear()
    colliding_names = sorted(
        {func["name"] for func in functions} & RESERVED_INFRASTRUCTURE_NAMES
    )
    if colliding_names:
        raise ReservedFunctionNameError(
            "Notebook function name(s) "
            f"{', '.join(colliding_names)} collide with identifiers the "
            "generated app itself defines (auth, task management, or "
            "infrastructure routes). Rename the function(s) in the "
            "notebook and recompile."
        )

    # A parameter named like a pydantic.BaseModel attribute (`json`, `schema`,
    # `copy`, `dict`, `validate`, `model_config`, ...) used to be refused with a
    # ReservedParameterNameError, because it can't be a model field -- but such
    # names are ordinary for notebook parameters (`def convert(json)`).
    # _field_name stores them under a `p_`-prefixed attribute with the real name
    # as the field's alias, so the request body, schema and SDKs keep using it.

    # GET /tasks below always needs Optional[str] for its own `status`
    # query param, regardless of whether any notebook function's own
    # annotations need typing imports.
    needed_typing_names = {"Optional"}
    for func in functions:
        for arg in func.get("args", []):
            _, typing_names = _arg_annotation_source(arg)
            needed_typing_names |= typing_names

            if arg.get("has_default") and not arg.get(
                "default_is_literal", True
            ):
                _, default_typing_names = _resolve_annotation_source(
                    arg.get("default"), forward_refs=False
                )
                needed_typing_names |= default_typing_names

    model_names = _build_model_names(functions)

    lines = []
    # Imports for the generated FastAPI app
    lines.append(
        "from fastapi import FastAPI, BackgroundTasks, Header, HTTPException, "
        "Depends, Query, Response"
    )
    lines.append("from fastapi import Body as _Body")
    lines.append("from fastapi import Request as _Request")
    lines.append("from typing import Annotated as _Annotated")
    lines.append("from fastapi.middleware.cors import CORSMiddleware")
    lines.append("from fastapi.middleware.gzip import GZipMiddleware")
    lines.append("from fastapi.responses import JSONResponse")
    lines.append("from fastapi.encoders import jsonable_encoder")
    lines.append("import anyio.to_thread")
    lines.append("import functools")
    lines.append("import uuid")
    lines.append("import os")
    lines.append("import sys")
    lines.append("import inspect")
    lines.append("import hmac")
    lines.append("import json")
    lines.append("import urllib.request")
    lines.append("import urllib.error")
    lines.append("import socket")
    lines.append("import ipaddress")
    lines.append("import threading")
    lines.append("from urllib.parse import urlparse")
    lines.append("from datetime import datetime")
    lines.append("import time")
    lines.append("from pydantic import BaseModel, Field, TypeAdapter, model_validator")
    lines.append(
        "from pydantic.errors import PydanticInvalidForJsonSchema, "
        "PydanticSchemaGenerationError, PydanticUndefinedAnnotation, "
        "PydanticUserError"
    )
    lines.append("from typing import Any as _AnyType")
    if needed_typing_names:
        lines.append(f"from typing import {', '.join(sorted(needed_typing_names))}")
    # Remember what the notebook registers with atexit while it imports: uvicorn
    # re-raises SIGTERM (what `docker stop` / Kubernetes send) after its graceful
    # shutdown, which skips atexit, so the notebook's own cleanup never ran.
    # _nb_lifespan below runs those handlers itself.
    lines.append("import atexit as _nb_atexit")
    lines.append("import contextlib as _nb_contextlib")
    lines.append("_nb_atexit_handlers = []")
    lines.append("_nb_real_atexit_register = _nb_atexit.register")
    lines.append("def _nb_recording_register(func, *args, **kwargs):")
    lines.append("    _nb_atexit_handlers.append((func, args, kwargs))")
    lines.append("    return _nb_real_atexit_register(func, *args, **kwargs)")
    lines.append("_nb_atexit.register = _nb_recording_register")
    # input() in a notebook cell waits on the server's stdin: with a terminal
    # attached (`serve`, a local uvicorn) it blocked the request forever, and
    # with none it failed with an opaque "EOF when reading a line".
    lines.append("import builtins as _nb_builtins")
    lines.append("def _nb_no_input(prompt=''):")
    lines.append(
        "    raise EOFError('input() is not available in an API endpoint; "
        "pass the value as a request parameter instead')"
    )
    lines.append("_nb_builtins.input = _nb_no_input")
    # A notebook written as a script often calls argparse's parse_args() at the
    # top level. Under `uvicorn app:app --port 8000` sys.argv holds the server's
    # own flags, so the parser exited with "unrecognized arguments" and the app
    # never started. Show the notebook a bare program name while it imports.
    lines.extend(_isolated_execution_source("confined_notebook").splitlines())
    lines.append("_nb_real_argv = sys.argv")
    lines.append("try:")
    lines.append("    _nb_real_cwd = os.getcwd()")
    lines.append("except OSError:")
    lines.append("    _nb_real_cwd = None")
    lines.append("sys.argv = sys.argv[:1]")
    lines.append("try:")
    # The package name is the directory name the app was compiled into, so a
    # renamed or moved output directory made `import <name>...` fail with
    # ModuleNotFoundError. Only that exact failure (the package itself is
    # missing, not one of the notebook's own dependencies) falls back to
    # loading runtime/notebook_module.py next to this file.
    # Another app compiled into a same-named directory (every default
    # `generated/`) and already imported in this process owns that
    # sys.modules entry: `import` then silently handed back *its* functions.
    # A module that isn't this app's own runtime file takes the same
    # load-from-file fallback as a missing package.
    lines.append("    _nb_runtime_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'runtime', 'notebook_module.py') if '__file__' in globals() else None")
    lines.append("    try:")
    lines.append("        _nb_isolated = float(os.environ.get('NOTEBOOK_API_ISOLATE_EXECUTION', '1')) > 0")
    lines.append("    except ValueError:")
    lines.append("        _nb_isolated = True")
    lines.append("    if _nb_isolated and _nb_runtime_file:")
    lines.append("        # Top-level notebook code must not run in this process (service credentials, network access):")
    lines.append("        # only its declarations load here; the rest runs in the isolated child on every call.")
    lines.append(f"        notebook_module = load_confined_notebook(_nb_runtime_file, {package_name + '.runtime.notebook_module'!r})")
    lines.append("    else:")
    lines.append("        try:")
    lines.append(f"            import {package_name}.runtime.notebook_module as notebook_module")
    lines.append("            if _nb_runtime_file and os.path.realpath(getattr(notebook_module, '__file__', None) or '') != os.path.realpath(_nb_runtime_file):")
    lines.append(f"                raise ModuleNotFoundError('another app owns the {package_name} package', name={package_name!r})")
    lines.append("        except ImportError as _nb_missing:")
    lines.append(f"            if _nb_missing.name != {package_name!r}:")
    lines.append("                raise")
    lines.append("            import importlib.util as _nb_ilu")
    lines.append("            _nb_spec = _nb_ilu.spec_from_file_location(")
    lines.append(f"                {package_name + '.runtime.notebook_module'!r},")
    lines.append("                _nb_runtime_file,")
    lines.append("            )")
    lines.append("            notebook_module = _nb_ilu.module_from_spec(_nb_spec)")
    lines.append("            sys.modules[_nb_spec.name] = notebook_module")
    lines.append("            _nb_spec.loader.exec_module(notebook_module)")
    # A required `os.environ["X"]` that is not set raised a bare KeyError from
    # inside the notebook's own code, so the app died at startup with
    # "KeyError: 'X'" and nothing saying it is a missing setting. Only a
    # KeyError that really came from os.environ's lookup is rewritten.
    # A top-level sys.exit()/exit()/quit() (routine in code written as a
    # script) raised SystemExit while the app was being imported, so the
    # server process simply ended with exit status 0 and no message. Report
    # it as a startup error that says what to change.
    lines.append("except SystemExit as _nb_exit:")
    lines.append("    raise RuntimeError(")
    lines.append(
        "        f'The notebook called exit()/sys.exit() ({_nb_exit.code!r}) at the top level while loading, '"
    )
    lines.append(
        "        'which would end the server. Remove it or wrap it in if __name__ == \"__main__\":.'"
    )
    lines.append("    ) from None")
    lines.append("except KeyError as _nb_exc:")
    lines.append("    _nb_key = _nb_exc.args[0] if _nb_exc.args else None")
    lines.append("    _nb_from_environ = False")
    lines.append("    _nb_tb = _nb_exc.__traceback__")
    lines.append("    while _nb_tb is not None:")
    lines.append("        _nb_code = _nb_tb.tb_frame.f_code")
    lines.append("        if _nb_code.co_name == '__getitem__' and _nb_code.co_filename in ('<frozen os>', getattr(os, '__file__', None)):")
    lines.append("            _nb_from_environ = True")
    lines.append("        _nb_tb = _nb_tb.tb_next")
    lines.append("    if _nb_from_environ and isinstance(_nb_key, str) and _nb_key not in os.environ:")
    lines.append("        raise RuntimeError(")
    lines.append("            f'The notebook requires the environment variable {_nb_key}, which is not set. '")
    lines.append("            'Set it before starting the app (see .env.example).'")
    lines.append("        ) from None")
    lines.append("    raise")
    lines.append("finally:")
    lines.append("    _nb_atexit.register = _nb_real_atexit_register")
    lines.append("    sys.argv = _nb_real_argv")
    lines.append("    if _nb_real_cwd is not None:  # a notebook that failed part-way through its import leaves its scratch folder as cwd")
    lines.append("        try:")
    lines.append("            os.chdir(_nb_real_cwd)")
    lines.append("        except OSError:")
    lines.append("            pass")
    lines.append("")
    lines.append("import asyncio as _asyncio_for_lifespan")
    lines.append("_LIFECYCLE = {'state': 'ready'}")
    lines.append("")
    lines.append("def _network_readiness():")
    lines.append("    # What a probe child PROVED about the network block (cached per kernel and configuration), never what the")
    lines.append("    # configuration merely says.")
    lines.append("    _required = _network_flag(os.environ, 'NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK')")
    lines.append("    if not ISOLATE_EXECUTION:")
    lines.append("        return {'state': 'not_isolated', 'verified': False, 'required': False}")
    lines.append("    try:")
    lines.append("        _status = verified_network_status()")
    lines.append("    except Exception as _exc:")
    lines.append("        return {'state': 'failed', 'verified': False, 'required': _required, 'detail': type(_exc).__name__}")
    lines.append("    _out = {key: _status.get(key) for key in ('state', 'verified', 'required', 'checks')}")
    lines.append("    if _status.get('detail'):")
    lines.append("        _out['detail'] = _status['detail']")
    lines.append("    return _out")
    lines.append("")
    lines.append("")
    lines.append("def _nb_install_shutdown_deadline(grace, loop):")
    lines.append("    # uvicorn waits for running requests/background tasks after SIGTERM with no limit; bound that wait.")
    lines.append("    import signal")
    lines.append("    if grace <= 0 or threading.current_thread() is not threading.main_thread() or not hasattr(signal, 'SIGTERM'):")
    lines.append("        return None")
    lines.append("    previous = signal.getsignal(signal.SIGTERM)")
    lines.append("    if not callable(previous):")
    lines.append("        return None")
    lines.append("    timers = []")
    lines.append("    def _expire():")
    lines.append("        running = [tid for tid, t in list(TASKS.items()) if t.get('status') == 'processing']")
    lines.append("        for tid in running:")
    lines.append("            _transition_task(tid, 'failed', interrupted_by_shutdown=True, error=(")
    lines.append("                f'interrupted_by_shutdown: still running {grace:g}s after SIGTERM '")
    lines.append("                '(NOTEBOOK_API_SHUTDOWN_GRACE_SECONDS); its execution was stopped'))")
    lines.append("        terminate_active_processes()")
    lines.append("        for tid in running:")
    lines.append("            entry = _TASK_CANCEL.get(tid)")
    lines.append("            if entry is not None:")
    lines.append("                entry['shutdown'] = True")
    lines.append("                entry['event'].set()")
    lines.append("                try:")
    lines.append("                    loop.call_soon_threadsafe(entry['scope'].cancel)")
    lines.append("                except RuntimeError:")
    lines.append("                    pass")
    lines.append("        # Work that cannot be stopped (synchronous code with isolation off) must not hold the process: force exit.")
    lines.append("        forced = threading.Timer(5.0, previous, (signal.SIGINT, None))")
    lines.append("        forced.daemon = True")
    lines.append("        timers.append(forced)")
    lines.append("        forced.start()")
    lines.append("    def _on_sigterm(signum, frame):")
    lines.append("        _LIFECYCLE['state'] = 'shutting_down'")
    lines.append("        if not timers:")
    lines.append("            first = threading.Timer(grace, _expire)")
    lines.append("            first.daemon = True")
    lines.append("            timers.append(first)")
    lines.append("            first.start()")
    lines.append("        previous(signum, frame)")
    lines.append("    signal.signal(signal.SIGTERM, _on_sigterm)")
    lines.append("    return timers")
    lines.append("")
    lines.append("")
    lines.append("@_nb_contextlib.asynccontextmanager")
    lines.append("async def _nb_lifespan(_app):")
    lines.append("    if ISOLATE_EXECUTION:")
    lines.append("        # Refuse to start when required isolation cannot be established; otherwise run (and cache) the probe")
    lines.append("        # now so no notebook request is served before the boundary is known.")
    lines.append("        check_isolation_for_startup()")
    lines.append("        _network_readiness()")
    lines.append("        signal_isolation_status()")
    lines.append("        child_identity_status()")
    lines.append("        filesystem_restriction_status()")
    lines.append("    if ISOLATE_WARM and ISOLATE_EXECUTION:")
    lines.append("        threading.Thread(target=_notebook_import_status, daemon=True).start()  # /ready says when it is done")
    lines.append("    _evict_task = _asyncio_for_lifespan.create_task(_evict_loop())")
    lines.append("    _nb_deadline_timers = _nb_install_shutdown_deadline(")
    lines.append('        _env_number("NOTEBOOK_API_SHUTDOWN_GRACE_SECONDS", '
                 f'"{_generated_app_env_var_default("NOTEBOOK_API_SHUTDOWN_GRACE_SECONDS")}", float), '
                 "_asyncio_for_lifespan.get_running_loop())")
    lines.append("    yield")
    lines.append("    _evict_task.cancel()")
    lines.append("    for _t in _nb_deadline_timers or ():")
    lines.append("        _t.cancel()")
    # Importing this module loaded the notebook, so the app is ready from the
    # first request; /ready reports 503 once shutdown begins so load
    # balancers drain traffic before the notebook's own handlers run.
    lines.append("    _LIFECYCLE['state'] = 'shutting_down'")
    # Isolated children (and their subprocesses) must not outlive the app.
    lines.append("    terminate_active_processes()")
    lines.append("    while _nb_atexit_handlers:")
    lines.append("        func, args, kwargs = _nb_atexit_handlers.pop()")
    lines.append("        _nb_atexit.unregister(func)")
    lines.append("        try:")
    lines.append("            func(*args, **kwargs)")
    # SystemExit too (a handler calling sys.exit() is ordinary under atexit,
    # which ignores it): it is not an Exception, so it escaped here, aborted
    # the lifespan and skipped every handler registered before it.
    lines.append("        except (Exception, SystemExit) as e:")
    lines.append("            print(f'notebook shutdown handler {func!r} failed: {e!r}', file=sys.stderr)")
    lines.append("")
    # Read before app = FastAPI(...) below (the servers= kwarg needs it
    # at construction time) -- see GET /api/env-vars-preview's own
    # NOTEBOOK_API_PUBLIC_URL entry for what this actually drives, and
    # why leaving it at the default outside local development silently
    # breaks Swagger UI's own "Try it out" for anyone not on the same
    # machine as the deployment.
    # A number from the environment ("NOTEBOOK_API_MAX_REQUEST_BYTES=10MB",
    # or a blank value from a compose file's "${VAR:-}") crashed the import
    # with a bare "invalid literal for int()" that never named the variable.
    lines.append("def _env_number(name, default, cast=int):")
    lines.append("    raw = os.getenv(name)")
    lines.append("    if raw is None or not raw.strip():")
    lines.append("        raw = default")
    lines.append("    try:")
    lines.append("        value = cast(raw)")
    lines.append("    except ValueError:")
    lines.append("        kind = 'a whole number' if cast is int else 'a number'")
    lines.append("        raise RuntimeError(f'{name} must be {kind}, got {raw!r}') from None")
    # Every setting read here is a size, count or duration, so -1 (or nan/inf)
    # is never meaningful -- yet "-1" was accepted and then made every POST
    # fail with 413 (MAX_REQUEST_BYTES) or 504 (REQUEST_TIMEOUT_SECONDS).
    lines.append("    if not 0 <= value < float('inf'):")
    lines.append("        raise RuntimeError(f'{name} must not be negative, got {raw!r}')")
    lines.append("    return value")
    lines.append("")
    # Flags took only "true/1/yes/on" as on and treated everything else --
    # "y", "enabled", a typo like "ture" -- as off, silently: setting
    # NOTEBOOK_API_REQUIRE_CUSTOM_KEY=enabled left the public default key
    # accepted. Unrecognized values now fail at startup, like numbers do.
    lines.append("def _env_flag(name, default):")
    lines.append("    raw = os.getenv(name)")
    lines.append("    if raw is None or not raw.strip():")
    lines.append("        raw = default")
    lines.append("    value = raw.strip().lower()")
    lines.append("    if value in ('true', '1', 'yes', 'on', 'y', 't'):")
    lines.append("        return True")
    lines.append("    if value in ('false', '0', 'no', 'off', 'n', 'f'):")
    lines.append("        return False")
    lines.append("    raise RuntimeError(f'{name} must be true or false, got {raw!r}')")
    lines.append("")
    # A blank value ("${NOTEBOOK_API_PUBLIC_URL:-}" in a compose file, an empty
    # Helm value) used to become the OpenAPI server URL "", which breaks
    # Swagger's "Try it out"; a trailing slash produced "https://host//add".
    # Blank now falls back to the default and the slash is dropped.
    _public_url_default = _generated_app_env_var_default("NOTEBOOK_API_PUBLIC_URL")
    lines.append(
        'PUBLIC_URL = os.getenv('
        '"NOTEBOOK_API_PUBLIC_URL", '
        f'"{_public_url_default}"'
        ').strip().rstrip("/") or '
        f'"{_public_url_default}"'
    )
    # Also read before app = FastAPI(...) below -- docs_url/redoc_url/
    # openapi_url are only ever honored at construction time; FastAPI has
    # no supported way to toggle them afterward. Membership in a truthy
    # set (not a bare bool(...) of the string, which -- confirmed --
    # would treat NOTEBOOK_API_DISABLE_DOCS=false as truthy, since a
    # non-empty string is always truthy in Python regardless of its own
    # text) mirrors dashboard_reload()'s own identical "tolerate
    # true/1/yes/on, case-insensitively" convention (backend/dashboard.py)
    # for a hand-typed env var, just inverted: that one's falsy set turns
    # a default-on behavior off, this truthy set turns a default-off
    # behavior on.
    lines.append(
        'DISABLE_DOCS = _env_flag('
        '"NOTEBOOK_API_DISABLE_DOCS", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_DISABLE_DOCS")}"'
        ')'
    )
    lines.append(
        'STRICT_REQUEST_FIELDS = _env_flag('
        '"NOTEBOOK_API_STRICT_FIELDS", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_STRICT_FIELDS")}"'
        ')'
    )
    lines.append("")
    lines.append(
        'app = FastAPI('
        'title="Notebook-to-API Generated Service", '
        'description="Automatically generated from notebook analysis.", '
        f'version={notebook_to_api_version!r}, '
        'contact={"name": "Notebook-to-API"}, '
        'license_info={"name": "MIT"}, '
        'servers=[{"url": PUBLIC_URL, '
        '"description": "This deployment"}], '
        'docs_url=None if DISABLE_DOCS else "/docs", '
        'redoc_url=None if DISABLE_DOCS else "/redoc", '
        'openapi_url=None if DISABLE_DOCS else "/openapi.json", '
        'lifespan=_nb_lifespan'
        ')'
    )
    lines.append("")
    lines.append("app.openapi_schema = None")
    lines.append("")
    # Every request this app accepts is authenticated via the X-API-Key
    # header (see verify_api_key below), never a cookie, so -- unlike the
    # dashboard API's own CORS setup in backend/dashboard.py, which has to
    # restrict allow_origins to an explicit list precisely because it
    # accepts credentialed (cookie-based) cross-origin requests --
    # reflecting an arbitrary Origin here carries no cross-site credential
    # risk. allow_credentials is explicitly False, which is also what
    # makes a "*" default safe (browsers refuse "*" together with
    # allow_credentials=True). Without this, the single most common way to
    # actually consume a deployed generated API -- a browser-based
    # frontend calling it directly -- was blocked by CORS with no way to
    # fix it short of hand-editing this generated file. Configurable via
    # NOTEBOOK_API_ALLOWED_ORIGINS (comma-separated) to lock this down for
    # a real deployment instead.
    lines.append(
        'ALLOWED_ORIGINS = ['
        'o.strip() for o in os.getenv('
        '"NOTEBOOK_API_ALLOWED_ORIGINS", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_ALLOWED_ORIGINS")}"'
        ').split(",") if o.strip()'
        '] or ["*"]'
    )
    lines.append(
        'REQUIRE_EXPLICIT_ORIGINS = _env_flag('
        '"NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS")}"'
        ')'
    )
    lines.append("if REQUIRE_EXPLICIT_ORIGINS and '*' in ALLOWED_ORIGINS:")
    lines.append("    raise RuntimeError(")
    lines.append("        'NOTEBOOK_API_ALLOWED_ORIGINS must list the browser origins allowed to call this API '")
    lines.append("        '(for example https://app.example.com); it is unset or contains \"*\". Set it, or set '")
    lines.append("        'NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS=0 to knowingly allow every origin.'")
    lines.append("    )")
    # Browsers only ever expose a small built-in safelist of *response*
    # headers to cross-origin JS (Cache-Control, Content-Language,
    # Content-Length, Content-Type, Expires, Last-Modified, Pragma) --
    # everything else, X-RateLimit-Limit/-Remaining/-Reset and
    # Retry-After (see _enforce_rate_limit above) included, is invisible
    # to `fetch(...).headers.get(...)` cross-origin no matter what
    # allow_origins/allow_headers above are set to, unless explicitly
    # listed in expose_headers. Confirmed: response.headers.get(...) for
    # any of these four returned null from cross-origin JS before this,
    # even though the server sent them every time -- a browser-based
    # frontend wanting to show "you're about to be rate limited" (the
    # whole point of Commit #3 adding these) had no way to read them at
    # all short of a same-origin request.
    lines.append(
        "app.add_middleware("
        "CORSMiddleware, "
        "allow_origins=ALLOWED_ORIGINS, "
        "allow_credentials=False, "
        "allow_methods=['*'], "
        "allow_headers=['*'], "
        "expose_headers=["
        "'X-RateLimit-Limit', 'X-RateLimit-Remaining', "
        "'X-RateLimit-Reset', 'Retry-After', "
        "'Deprecation', 'X-Deprecation-Reason', 'Sunset', "
        "'X-Notebook-API-Timeout', "
        "'X-Endpoint-RateLimit-Limit', 'X-Endpoint-RateLimit-Remaining', "
        "'X-Endpoint-RateLimit-Reset', 'X-Cache', 'Age', 'X-Notebook-API-Ignored-Fields', "
        # The failure diagnostics the generated TypeScript client reads: a browser hides any header not listed here.
        "'X-Error-Type', 'X-Error-Location', 'X-Error-Category', 'X-Request-ID'"
        "]"
        ")"
    )
    lines.append("")
    # Every endpoint below accepts an arbitrary JSON request body with no
    # limit on its size -- unlike this very tool's own dashboard
    # /api/upload, which has always capped uploads at MAX_UPLOAD_BYTES
    # (see routes/upload.py) for exactly this reason. A deployed generated
    # app has no equivalent: one oversized request can consume unbounded
    # memory building the body before FastAPI/Pydantic ever gets a chance
    # to validate or reject it. Rejecting outright on a declared
    # Content-Length over the limit, before the body is read at all, is
    # the same "reject before reading" approach MAX_UPLOAD_BYTES already
    # uses. Matches the NOTEBOOK_API_* env-var convention this generated
    # app's other limits (API_KEYS, TASK_TTL_SECONDS, ALLOWED_ORIGINS)
    # already follow, defaulting to the same 10MB MAX_UPLOAD_BYTES already
    # defaults to.
    lines.append(
        'MAX_REQUEST_BODY_BYTES = _env_number('
        '"NOTEBOOK_API_MAX_REQUEST_BYTES", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_MAX_REQUEST_BYTES")}"'
        ')'
    )
    lines.append("")
    lines.append("class MaxRequestBodySizeMiddleware:")
    lines.append("    def __init__(self, app):")
    lines.append("        self.app = app")
    lines.append("")
    lines.append("    async def __call__(self, scope, receive, send):")
    lines.append("        if scope['type'] == 'http':")
    lines.append("            for name, value in scope.get('headers') or []:")
    lines.append("                if name != b'content-length':")
    lines.append("                    continue")
    lines.append("                try:")
    lines.append("                    too_large = int(value) > MAX_REQUEST_BODY_BYTES")
    lines.append("                except ValueError:")
    lines.append("                    break")
    lines.append("                if too_large:")
    lines.append("                    response = JSONResponse(")
    lines.append("                        {")
    lines.append("                            'detail': (")
    lines.append("                                'Request body exceeds the maximum allowed '")
    lines.append("                                f'size of {MAX_REQUEST_BODY_BYTES} bytes'")
    lines.append("                            )")
    lines.append("                        },")
    lines.append("                        status_code=413,")
    lines.append("                    )")
    lines.append("                    await response(scope, receive, send)")
    lines.append("                    return")
    lines.append("                break")
    # A chunked (Transfer-Encoding) request declares no Content-Length, so
    # the check above never sees its size: count the bytes actually received
    # and, once over the limit, answer 413 in place of whatever the app would
    # have sent (FastAPI itself turns a failed body read into a 400).
    lines.append("        state = {'received': 0, 'exceeded': False, 'answered': False}")
    lines.append("")
    lines.append("        async def counting_receive():")
    lines.append("            message = await receive()")
    lines.append("            if message['type'] == 'http.request':")
    lines.append("                state['received'] += len(message.get('body') or b'')")
    lines.append("                if state['received'] > MAX_REQUEST_BODY_BYTES:")
    lines.append("                    state['exceeded'] = True")
    lines.append("                    raise ValueError('request body too large')")
    lines.append("            return message")
    lines.append("")
    lines.append("        async def guarded_send(message):")
    lines.append("            if not state['exceeded']:")
    lines.append("                await send(message)")
    lines.append("                return")
    lines.append("            if state['answered']:")
    lines.append("                return")
    lines.append("            state['answered'] = True")
    lines.append("            response = JSONResponse(")
    lines.append("                {")
    lines.append("                    'detail': (")
    lines.append("                        'Request body exceeds the maximum allowed '")
    lines.append("                        f'size of {MAX_REQUEST_BODY_BYTES} bytes'")
    lines.append("                    )")
    lines.append("                },")
    lines.append("                status_code=413,")
    lines.append("            )")
    lines.append("            await response(scope, receive, send)")
    lines.append("")
    lines.append("        await self.app(scope, counting_receive, guarded_send)")
    lines.append("")
    lines.append("app.add_middleware(MaxRequestBodySizeMiddleware)")
    lines.append("")
    lines.append("")
    # Uvicorn does not cancel a handler when its client goes away, so a call nobody waits for kept its isolated
    # child (and slot) until it finished by itself. Once the request body is read, a watcher waits for the
    # disconnect and cancels the request; _run_isolated_cancellably turns that into killing the child.
    lines.append("class DisconnectCancelMiddleware:")
    lines.append("    def __init__(self, app):")
    lines.append("        self.app = app")
    lines.append("")
    lines.append("    async def __call__(self, scope, receive, send):")
    lines.append("        if scope['type'] != 'http' or not ISOLATE_EXECUTION:")
    lines.append("            await self.app(scope, receive, send)")
    lines.append("            return")
    lines.append("        state = {'body_done': False, 'responded': False}")
    lines.append("        disconnected = anyio.Event()")
    lines.append("        async with anyio.create_task_group() as group:")
    lines.append("            async def watch():")
    lines.append("                while True:")
    lines.append("                    message = await receive()")
    lines.append("                    if message['type'] == 'http.disconnect':")
    lines.append("                        disconnected.set()")
    lines.append("                        if not state['responded']:  # after the response started, background work must finish")
    lines.append("                            group.cancel_scope.cancel()")
    lines.append("                        return")
    lines.append("")
    lines.append("            async def watched_receive():")
    lines.append("                if not state['body_done']:")
    lines.append("                    message = await receive()")
    lines.append("                    if message['type'] == 'http.request' and not message.get('more_body'):")
    lines.append("                        state['body_done'] = True")
    lines.append("                        group.start_soon(watch)")
    lines.append("                    return message")
    lines.append("                await disconnected.wait()")
    lines.append("                return {'type': 'http.disconnect'}")
    lines.append("")
    lines.append("            async def watched_send(message):")
    lines.append("                if message['type'] == 'http.response.start':")
    lines.append("                    state['responded'] = True")
    lines.append("                await send(message)")
    lines.append("")
    lines.append("            await self.app(scope, watched_receive, watched_send)")
    lines.append("            group.cancel_scope.cancel()")
    lines.append("")
    lines.append("")
    lines.append("app.add_middleware(DisconnectCancelMiddleware)")
    # FastAPI's default 422 handler echoes each error's `input` through
    # jsonable_encoder, which recurses once per nesting level: a deeply nested
    # JSON body that failed validation raised RecursionError inside the
    # handler itself and reached the client as a plain-text 500.
    lines.append("from fastapi.exceptions import RequestValidationError")
    lines.append("")
    lines.append("@app.exception_handler(RequestValidationError)")
    lines.append("async def _request_validation_error_handler(request, exc):")
    lines.append("    try:")
    # The error's "input" echoes the request value: a body like {"x": NaN}
    # (Python's json accepts NaN/Infinity) put a non-finite float in the 422
    # payload, which JSONResponse refuses -- a bare 500 instead of the 422.
    lines.append("        detail = _json_safe(jsonable_encoder(exc.errors()))")
    lines.append("    except RecursionError:")
    lines.append("        detail = [{'type': 'value_error', 'loc': ['body'], 'msg': 'Request body is nested too deeply'}]")
    # A JSON body sent without "Content-Type: application/json" (curl -d, a
    # hand-written fetch) is never parsed: FastAPI reports "Input should be a
    # valid dictionary or object" for a body that is, in fact, a valid object,
    # which sends the caller hunting through their payload. Say what is wrong.
    lines.append("    _ctype = request.headers.get('content-type', '') if request is not None else 'json'")
    lines.append("    if 'json' not in _ctype.lower() and isinstance(detail, list):")
    lines.append("        for _err in detail:")
    lines.append("            if isinstance(_err, dict) and _err.get('type') == 'model_attributes_type' and _err.get('loc') == ['body']:")
    lines.append("                _err['msg'] = (")
    lines.append("                    \"Request body was not read as JSON: send it with the header \"")
    lines.append("                    f\"'Content-Type: application/json' (received {_ctype or 'no Content-Type'!r})\"")
    lines.append("                )")
    lines.append("    return JSONResponse(status_code=422, content={'detail': detail})")
    lines.append("")
    # A body that is not UTF-8 text, or holds an integer past Python's digit
    # limit, made FastAPI answer 400 "There was an error parsing the body":
    # no field, no cause, and a different status and shape from every other
    # malformed-JSON case here (422 with a "detail" list). Same shape now;
    # every other HTTPException goes to FastAPI's own handler untouched.
    lines.append("from fastapi.exception_handlers import http_exception_handler as _default_http_exception_handler")
    lines.append("from starlette.exceptions import HTTPException as _StarletteHTTPException")
    lines.append("")
    lines.append("@app.exception_handler(_StarletteHTTPException)")
    lines.append("async def _http_exception_handler(request, exc):")
    lines.append("    if exc.status_code == 400 and exc.detail == 'There was an error parsing the body':")
    lines.append("        return JSONResponse(status_code=422, content={'detail': [{")
    lines.append("            'type': 'body_unreadable', 'loc': ['body'],")
    lines.append("            'msg': 'Request body could not be read as JSON: it must be valid UTF-8 text, with integers under 4300 digits',")
    lines.append("        }]})")
    lines.append("    return await _default_http_exception_handler(request, exc)")
    lines.append("")
    lines.append("")
    # Registered last (see MaxRequestBodySizeMiddleware/CORSMiddleware
    # above -- the same "middleware added last ends up outermost, since
    # Starlette's own add_middleware inserts each new one at the *front*
    # of its internal list and then wraps outward-in over that list in
    # reverse" rule those already rely on) so these headers land on
    # *every* response this app ever sends, including a 413 from
    # MaxRequestBodySizeMiddleware or a 429/401 HTTPException -- not just
    # the successful ones a handler-level fix would only ever reach.
    # Baseline OWASP-recommended hardening with no functional downside
    # (unlike CORS/rate limiting, nothing here can reject a legitimate
    # request), so -- unlike NOTEBOOK_API_DISABLE_DOCS/ALLOWED_ORIGINS/
    # RATE_LIMIT_PER_MINUTE above -- these are unconditional, not gated
    # behind an env var an operator has to remember to set. Every
    # response from this app is JSON (or, unless NOTEBOOK_API_DISABLE_DOCS
    # is set, the /docs Swagger UI's own HTML), never content meant to be
    # framed or MIME-sniffed by a browser: X-Content-Type-Options blocks a
    # browser from ever guessing a response is something other than what
    # Content-Type already says it is (relevant here since notebook-
    # author-controlled strings -- docstrings, example payloads -- flow
    # straight into response bodies), X-Frame-Options blocks embedding any
    # response (including /docs itself) in a third-party <iframe>, and
    # Referrer-Policy stops this deployment's own URL (which can itself
    # carry sensitive path segments, e.g. a task_id) from leaking into the
    # Referer header of a request /docs' own "Try it out" -- or any link a
    # response body might contain -- makes to a different origin.
    # A "# notebook-to-api: deprecated" directive (resolve_deprecation
    # above) only ever reached openapi.json/"/docs" -- a client calling
    # the endpoint directly (an SDK, a curl script, a cron job) never sees
    # /docs, so nothing told it at call time that it was relying on an
    # endpoint its author has marked for removal. Every response from a
    # deprecated endpoint now carries the standard `Deprecation: true`
    # header (RFC 9745) -- the signal API gateways, HTTP client libraries
    # and monitoring already look for -- plus `X-Deprecation-Reason` when
    # the directive gave one. The reason is notebook-author-controlled
    # text, so it is reduced to printable ASCII (header values must be
    # latin-1 encodable and can never contain CR/LF) and repr()'d into the
    # generated source for the same quote-safety reason `description` is.
    deprecated_paths = {}
    for func in functions:
        is_deprecated, reason = resolve_deprecation(
            func["name"], deprecated_overrides
        )
        if is_deprecated:
            deprecated_paths[f"/{func['name']}"] = _deprecation_header_value(
                reason
            )
    # `retired_endpoints` (their 410 tombstone routes, emitted at the end
    # of this function) are tracked like any other deprecated path --
    # headers, call/rejection/caller counters, GET /deprecations -- so an
    # operator can still see who keeps calling an endpoint after it was
    # removed, not just before. _RETIRED_ENDPOINTS marks them.
    retired_paths = sorted(f"/{name}" for name in (retired_endpoints or {}))
    for retired_name, retired_reason in (retired_endpoints or {}).items():
        deprecated_paths[f"/{retired_name}"] = _deprecation_header_value(
            retired_reason
        )
    lines.append(f"_DEPRECATED_ENDPOINTS = {repr(deprecated_paths)}")
    lines.append(f"_RETIRED_ENDPOINTS = frozenset({repr(retired_paths)})")
    # RFC 8594 Sunset: when the directive's reason names a removal date
    # ("sunset: 2025-12-31"), every response from that endpoint says so
    # in the standard header clients and gateways already understand, and
    # GET /deprecations reports it, instead of the date being prose only
    # a human reading X-Deprecation-Reason could find. {path: (iso date,
    # HTTP-date)}, both precomputed here so the app does no date parsing.
    sunsets = {}
    for func in functions:
        is_deprecated, reason = resolve_deprecation(
            func["name"], deprecated_overrides
        )
        sunset = _deprecation_sunset_date(reason) if is_deprecated else None
        if sunset:
            sunsets[f"/{func['name']}"] = (sunset, _sunset_http_date(sunset))
    for retired_name, retired_reason in (retired_endpoints or {}).items():
        sunset = _deprecation_sunset_date(retired_reason)
        if sunset:
            sunsets[f"/{retired_name}"] = (sunset, _sunset_http_date(sunset))
    lines.append(f"_DEPRECATION_SUNSETS = {repr(sunsets)}")
    # Per-deprecated-path call counter, reported by GET /metrics and GET
    # /metrics/prometheus: the Deprecation header tells a caller, but only
    # this tells the operator whether anyone still calls the endpoint --
    # the one number that decides when it's actually safe to remove.
    lines.append(
        "_DEPRECATED_ENDPOINT_CALLS = "
        "{path: 0 for path in _DEPRECATED_ENDPOINTS}"
    )
    # The subset of those calls answered 410 (brownout or enforced
    # sunset) rather than served -- during a brownout, the callers that
    # would actually break on removal, as distinct from ones still being
    # served normally.
    lines.append(
        "_DEPRECATED_ENDPOINT_REJECTIONS = "
        "{path: 0 for path in _DEPRECATED_ENDPOINTS}"
    )
    # Per-deprecated-path call counts broken down by User-Agent -- *who*
    # is still calling, for a deployment with no log pipeline to mine the
    # NOTEBOOK_API_JSON_LOGS "user_agent" field from. Bounded: at most
    # _DEPRECATED_CALLERS_LIMIT distinct agents per path (each truncated
    # to 200 chars), with any further ones folded into "(other)", so a
    # caller rotating its User-Agent can't grow this without limit.
    # When the deprecation counters started counting (app start, or the
    # last POST /deprecations/reset), as an ISO-8601 UTC timestamp --
    # "3 calls" means nothing without "since when"; GET /deprecations
    # reports it so a reader can tell 3 calls in an hour from 3 in a month.
    lines.append(
        "_DEPRECATION_COUNTERS_SINCE = "
        "[time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())]"
    )
    lines.append("_DEPRECATED_CALLERS_LIMIT = 50")
    lines.append(
        "_DEPRECATED_ENDPOINT_CALLERS = "
        "{path: {} for path in _DEPRECATED_ENDPOINTS}"
    )
    lines.append("def _record_deprecated_caller(path, user_agent):")
    lines.append("    callers = _DEPRECATED_ENDPOINT_CALLERS[path]")
    lines.append("    agent = (user_agent or '(none)')[:200]")
    lines.append(
        "    if agent not in callers and len(callers) >= _DEPRECATED_CALLERS_LIMIT:"
    )
    lines.append("        agent = '(other)'")
    lines.append("    callers[agent] = callers.get(agent, 0) + 1")
    lines.append("")
    lines.append("")
    # NOTEBOOK_API_REJECT_DEPRECATED (see GENERATED_APP_ENV_VARS): a
    # brownout switch answering 410 Gone for deprecated paths before
    # call_next ever reaches the endpoint -- the notebook function never
    # runs, and auth is deliberately not checked first, since the answer
    # ("this endpoint is gone") is the same for every caller.
    lines.append(
        'REJECT_DEPRECATED_ENDPOINTS = _env_flag('
        '"NOTEBOOK_API_REJECT_DEPRECATED", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_REJECT_DEPRECATED")}"'
        ')'
    )
    # NOTEBOOK_API_ENFORCE_SUNSET (see GENERATED_APP_ENV_VARS): the
    # date-driven counterpart of the brownout switch above. Compared as
    # ISO date strings against today's UTC date on every request, so a
    # long-running process starts rejecting at midnight UTC on the day
    # itself, with no restart needed.
    lines.append(
        'ENFORCE_DEPRECATION_SUNSET = _env_flag('
        '"NOTEBOOK_API_ENFORCE_SUNSET", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_ENFORCE_SUNSET")}"'
        ')'
    )
    lines.append("def _sunset_has_passed(path):")
    lines.append("    sunset = _DEPRECATION_SUNSETS.get(path)")
    lines.append("    return bool(sunset) and (")
    lines.append(
        "        time.strftime('%Y-%m-%d', time.gmtime()) >= sunset[0]"
    )
    lines.append("    )")
    lines.append("")
    # The one place "is this deprecated path answering 410 right now"
    # is decided -- shared by the middleware below and GET /deprecations'
    # own per-endpoint "rejected", so the two can never disagree.
    lines.append("def _deprecated_endpoint_is_rejected(path):")
    lines.append("    if path in _RETIRED_ENDPOINTS:")
    lines.append("        return True")
    lines.append("    return path in _DEPRECATED_ENDPOINTS and (")
    lines.append("        REJECT_DEPRECATED_ENDPOINTS")
    lines.append("        or (ENFORCE_DEPRECATION_SUNSET and _sunset_has_passed(path))")
    lines.append("    )")
    lines.append("")
    # Unknown JSON fields are dropped silently unless NOTEBOOK_API_STRICT_FIELDS is on, which hides typos
    # such as {"agee": 3}. Name them in a response header so a caller can notice without a behaviour change.
    lines.append(
        "_REQUEST_FIELDS = {"
        + ", ".join(
            f"{'/' + f['name']!r}: {sorted({a['name'] for a in f.get('args', [])})!r}" for f in functions
        )
        + "}"
    )
    lines.append("")
    helper = """\
_REQUEST_SCHEMA_CACHE = {}


def _nb_unknown_paths(value, schema, resolve, path="", depth=0):
    \"\"\"Dotted paths of object keys in `value` that the JSON schema does not declare (nested models,
    lists, dicts of models). A key valid under any anyOf/oneOf branch is known.\"\"\"
    if depth > 8 or not isinstance(schema, dict):
        return []
    ref = schema.get("$ref")
    if ref:
        return _nb_unknown_paths(value, resolve(ref), resolve, path, depth + 1)
    branches = schema.get("anyOf") or schema.get("oneOf") or schema.get("allOf")
    if branches:
        found = [_nb_unknown_paths(value, branch, resolve, path, depth + 1) for branch in branches
                 if isinstance(branch, dict) and (isinstance(value, dict) == bool(
                     branch.get("properties") or branch.get("$ref") or branch.get("additionalProperties")))
                 or isinstance(value, list) and branch.get("items")]
        if not found:
            return []
        return sorted(set.intersection(*[set(f) for f in found])) if schema.get("anyOf") or schema.get("oneOf") else sorted(set().union(*found))
    if isinstance(value, dict):
        properties = schema.get("properties")
        extra = schema.get("additionalProperties")
        out = []
        for key, item in value.items():
            label = f"{path}.{key}" if path else str(key)
            if properties is not None and key in properties:
                out += _nb_unknown_paths(item, properties[key], resolve, label, depth + 1)
            elif properties is not None and not extra:
                out.append(label)
            elif isinstance(extra, dict):
                out += _nb_unknown_paths(item, extra, resolve, label, depth + 1)
        return out
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        out = []
        for index, item in enumerate(value[:100]):
            out += _nb_unknown_paths(item, schema["items"], resolve, f"{path}[{index}]", depth + 1)
        return out
    return []


def _nb_request_schema(request_path):
    if request_path not in _REQUEST_SCHEMA_CACHE:
        spec = app.openapi()
        try:
            body = spec["paths"][request_path]["post"]["requestBody"]["content"]["application/json"]["schema"]
        except KeyError:
            body = None
        _REQUEST_SCHEMA_CACHE[request_path] = (body, spec.get("components", {}).get("schemas", {}))
    return _REQUEST_SCHEMA_CACHE[request_path]
"""
    lines.extend(helper.splitlines())
    lines.append("")
    lines.append("@app.middleware('http')")
    lines.append("async def _report_ignored_request_fields(request, call_next):")
    lines.append("    known = _REQUEST_FIELDS.get(request.url.path)")
    lines.append("    ignored = []")
    lines.append("    if known is not None and request.method == 'POST' and not STRICT_REQUEST_FIELDS:")
    lines.append("        try:")
    lines.append("            body = json.loads(await request.body() or b'null')")
    lines.append("        except Exception:")
    lines.append("            body = None")
    lines.append("        if isinstance(body, dict):")
    lines.append("            ignored = sorted(str(key) for key in body if key not in known)")
    lines.append("            try:")
    lines.append("                schema, defs = _nb_request_schema(request.url.path)")
    lines.append("                resolve = lambda ref: defs.get(ref.rsplit('/', 1)[-1], {})")
    lines.append("                nested = [p for p in _nb_unknown_paths(body, schema, resolve) if p not in known and p not in ignored]")
    lines.append("                ignored = sorted(set(ignored) | {p for p in nested if '.' in p or '[' in p})")
    lines.append("            except Exception:  # reporting must never fail a request")
    lines.append("                pass")
    lines.append("    response = await call_next(request)")
    lines.append("    if ignored and response.status_code < 300:")
    lines.append("        response.headers['X-Notebook-API-Ignored-Fields'] = ', '.join(ignored)[:500]")
    lines.append("    return response")
    lines.append("")
    lines.append("@app.middleware('http')")
    lines.append("async def _add_deprecation_headers(request, call_next):")
    # A retired path is always rejected, but by its own tombstone route
    # (with its more specific "has been removed" detail) -- so it's only
    # counted here, then passed through to that route via call_next.
    lines.append(
        "    if _deprecated_endpoint_is_rejected(request.url.path):"
    )
    lines.append("        _DEPRECATED_ENDPOINT_REJECTIONS[request.url.path] += 1")
    lines.append("    if (_deprecated_endpoint_is_rejected(request.url.path)")
    lines.append("            and request.url.path not in _RETIRED_ENDPOINTS):")
    lines.append("        response = JSONResponse(")
    lines.append("            status_code=410,")
    lines.append(
        "            content={'detail': f\"'{request.url.path}' is "
        "deprecated and currently disabled on this deployment.\"},"
    )
    lines.append("        )")
    lines.append("    else:")
    lines.append("        response = await call_next(request)")
    lines.append("    if request.url.path in _DEPRECATED_ENDPOINTS:")
    lines.append("        _DEPRECATED_ENDPOINT_CALLS[request.url.path] += 1")
    lines.append(
        "        _record_deprecated_caller("
        "request.url.path, request.headers.get('User-Agent'))"
    )
    lines.append("        response.headers['Deprecation'] = 'true'")
    lines.append("        reason = _DEPRECATED_ENDPOINTS[request.url.path]")
    lines.append("        if reason:")
    lines.append("            response.headers['X-Deprecation-Reason'] = reason")
    lines.append("        if request.url.path in _DEPRECATION_SUNSETS:")
    lines.append(
        "            response.headers['Sunset'] = "
        "_DEPRECATION_SUNSETS[request.url.path][1]"
    )
    lines.append("    return response")
    lines.append("")
    lines.append("@app.middleware('http')")
    lines.append("async def _add_security_headers(request, call_next):")
    lines.append("    response = await call_next(request)")
    lines.append("    response.headers['X-Content-Type-Options'] = 'nosniff'")
    lines.append("    response.headers['X-Frame-Options'] = 'DENY'")
    lines.append("    response.headers['Referrer-Policy'] = 'no-referrer'")
    lines.append("    return response")
    lines.append("")
    # Registered last -- see _add_security_headers' own comment above for
    # why that makes this the outermost middleware -- so it compresses
    # the truly final response body (headers/status already finalized by
    # every layer above), rather than something an inner layer might
    # still rewrite. GZipMiddleware only compresses when the client's own
    # Accept-Encoding actually says it can decode gzip, so this changes
    # nothing for a caller that doesn't ask for it; for one that does, a
    # large JSON response (GET /tasks -- still up to 100 entries per page
    # even after pagination, GET /openapi.json, a notebook function
    # returning a large result) previously always went out uncompressed,
    # a real bandwidth/latency cost on any deployment reached over a slow
    # or metered link that this app had no way to avoid short of a
    # reverse proxy in front of it doing the compression itself.
    # Starlette's own default minimum_size (500 bytes) is left as-is --
    # below that, gzip's own framing overhead can make a compressed
    # response larger than the original.
    lines.append("app.add_middleware(GZipMiddleware)")
    lines.append("")
    # Registered last -- see _add_security_headers' own comment above for
    # why that makes this the outermost middleware -- so the timer spans
    # every other layer too (rate limiting, gzip compression, the
    # endpoint itself), reporting what a real client actually
    # experienced, not just handler time. Before this, this app gave an
    # operator no way to see per-request latency short of instrumenting
    # it externally (a reverse proxy's own access log, an APM agent) --
    # every other operational signal this app exposes (uptime, task
    # counts, rate-limit state) was already free via GET /metrics or
    # response headers, but response latency itself had no equivalent.
    lines.append("@app.middleware('http')")
    lines.append("async def _add_process_time_header(request, call_next):")
    lines.append("    start_time = time.perf_counter()")
    lines.append("    response = await call_next(request)")
    lines.append(
        "    response.headers['X-Process-Time-Ms'] = "
        "f'{(time.perf_counter() - start_time) * 1000:.2f}'"
    )
    lines.append("    return response")
    lines.append("")
    # Registered last -- outermost, wrapping X-Process-Time-Ms above --
    # so this request's own id is stamped even on a response one of the
    # earlier layers short-circuits (a 429 from rate limiting, a 413 from
    # MaxRequestBodySizeMiddleware). Honors a caller-supplied X-Request-ID
    # (e.g. from an upstream gateway that already assigns one to
    # correlate a single logical request across several downstream
    # services) instead of always minting a fresh one, so a trace started
    # upstream doesn't fork into two disconnected ids the moment it
    # reaches this app; only generates a new uuid4 when the caller didn't
    # send one at all. Before this, correlating "which request logged
    # this error" between a caller's own logs and this app's -- e.g. to
    # investigate a specific failed call reported after the fact, with no
    # other identifying information -- had no shared id to search by at
    # all.
    lines.append("@app.middleware('http')")
    lines.append("async def _add_request_id_header(request, call_next):")
    lines.append(
        "    request_id = request.headers.get('X-Request-ID') or "
        "str(uuid.uuid4())"
    )
    # Visible to the endpoint (and _log_notebook_error) running under
    # call_next, so a traceback in the server log carries the same id the
    # client received in X-Request-ID and can quote when reporting a failure.
    lines.append("    _request_id_var.set(request_id)")
    lines.append("    _asked = request.headers.get('X-Request-Timeout-Seconds')")
    lines.append("    _caller_timeout_var.set(None)")
    lines.append("    if _asked is not None:")
    lines.append("        try:")
    lines.append("            _asked_seconds = float(_asked)")
    lines.append("            if not (0 < _asked_seconds < float('inf')):")
    lines.append("                raise ValueError(_asked)")
    lines.append("        except ValueError:")
    lines.append("            from fastapi.responses import JSONResponse as _JSONResponse")
    lines.append("            return _JSONResponse({'detail': 'X-Request-Timeout-Seconds must be a positive number of seconds'}, status_code=422, headers={'X-Request-ID': request_id})")
    lines.append("        _caller_timeout_var.set(_asked_seconds)")
    lines.append("    _failure = {}")
    lines.append("    _failure_info_var.set(_failure)")
    lines.append("    request.scope['notebook_failure'] = _failure")
    lines.append("    response = await call_next(request)")
    lines.append("    response.headers['X-Request-ID'] = request_id")
    lines.append("    if response.status_code >= 400:")
    lines.append("        _failure.setdefault('category', _status_error_category(response.status_code))")
    lines.append("        response.headers['X-Error-Category'] = _failure['category']")
    # The caller gets the same type and notebook line the server log records (never the message), so it can quote
    # them with X-Request-ID; the line is withheld, like the message, when error details are hidden.
    lines.append("        if _failure.get('error_type'):")
    lines.append("            response.headers['X-Error-Type'] = str(_failure['error_type'])[:100]")
    lines.append("        if _failure.get('location') and not HIDE_ERROR_DETAILS:")
    lines.append("            response.headers['X-Error-Location'] = str(_failure['location'])[:200]")
    lines.append("    return response")
    lines.append("")
    # Registered last -- outermost, wrapping every other middleware above
    # (see _add_request_id_header's own comment above for why "registered
    # last" means outermost) -- so this reads back the *final*
    # X-Request-ID/X-Process-Time-Ms headers _add_request_id_header/
    # _add_process_time_header already set on every response, guaranteeing
    # "request_id"/"duration_ms" below can never drift from what a caller
    # correlating its own logs against those exact same headers already
    # sees, rather than this middleware re-deriving either one itself.
    #
    # Before this, the only per-request record this app ever produced was
    # uvicorn's own default access log line -- free-text ("INFO:
    # 127.0.0.1:54321 - \"POST /add HTTP/1.1\" 200 OK"), with no
    # request_id of its own and no duration -- the opposite of what a real
    # log-aggregation pipeline needs to index and query on. Worse,
    # grepping `docker logs` for one specific X-Request-ID a caller
    # already got back in a response header -- the exact scenario
    # _add_request_id_header's own docstring above names as the reason
    # that header exists at all -- found nothing: this app never itself
    # logged that id anywhere, only ever handed it back in a header the
    # caller's own tooling would have to already be capturing on its own
    # side to use.
    #
    # Off by default (NOTEBOOK_API_JSON_LOGS unset/"false") -- purely
    # additive alongside uvicorn's own access log, never a disable or
    # replacement of it, so an existing deployment that hasn't opted in
    # sees byte-for-byte the same stdout output as before this existed.
    # print(..., flush=True) rather than the stdlib logging module: this
    # app configures no logging of its own anywhere else (uvicorn
    # configures its own independently), and PYTHONUNBUFFERED=1 (see the
    # generated Dockerfile) already exists specifically so a print() here
    # reaches `docker logs`/a log-aggregation pipeline in real time, not
    # sitting in a buffer.
    lines.append(
        'JSON_REQUEST_LOGS = _env_flag('
        '"NOTEBOOK_API_JSON_LOGS", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_JSON_LOGS")}"'
        ')'
    )
    lines.append("@app.middleware('http')")
    lines.append("async def _log_request_json(request, call_next):")
    lines.append("    response = await call_next(request)")
    lines.append("    if JSON_REQUEST_LOGS:")
    # "deprecated" on every line lets a log pipeline filter to calls
    # against endpoints marked "# notebook-to-api: deprecated"; for those
    # (only), "client_ip"/"user_agent" say *who* is still calling -- the
    # /metrics and GET /deprecations counters only say *how many*, which
    # isn't enough to go tell a caller to migrate before removing it.
    # Kept off every other line so ordinary access logs don't start
    # recording caller IPs they never did before.
    lines.append("        entry = {")
    lines.append("            'timestamp': time.time(),")
    lines.append(
        "            'request_id': response.headers.get('X-Request-ID'),"
    )
    lines.append("            'method': request.method,")
    lines.append("            'path': request.url.path,")
    lines.append("            'status_code': response.status_code,")
    lines.append(
        "            'duration_ms': float("
        "response.headers.get('X-Process-Time-Ms', '0')),"
    )
    lines.append(
        "            'deprecated': request.url.path in _DEPRECATED_ENDPOINTS,"
    )
    lines.append("        }")
    lines.append("        if response.status_code >= 400:")
    lines.append("            entry['error_category'] = response.headers.get('X-Error-Category')")
    lines.append("            for _key in ('function', 'error_type', 'location'):")
    lines.append("                _value = (request.scope.get('notebook_failure') or {}).get(_key)")
    lines.append("                if _value:")
    lines.append("                    entry[_key if _key == 'error_type' else 'error_' + _key] = _value")
    lines.append("        if entry['deprecated']:")
    lines.append(
        "            entry['client_ip'] = "
        "request.client.host if request.client else None"
    )
    lines.append(
        "            entry['user_agent'] = request.headers.get('User-Agent')"
    )
    lines.append("        print(json.dumps(entry), flush=True)")
    lines.append("    return response")
    lines.append("")
    # GET /metrics/GET /metrics/prometheus below already report this
    # app's own *background-task* throughput (via _task_status_counts,
    # reading TASKS) -- but neither one has ever said anything about the
    # app's own plain HTTP traffic: how many requests it's actually
    # served, or how many of them ended in a client (4xx) or server
    # (5xx) error. A Prometheus instance scraping GET /metrics/prometheus
    # (or a human reading GET /metrics) could learn "3 tasks are
    # currently processing" but never "this app has served 40,000
    # requests today, 200 of them 5xx" -- the single most basic question
    # a real Prometheus/Grafana setup asks of *any* HTTP service, with no
    # earlier commit ever adding anywhere this app actually counted a
    # request at all, background task or not.
    #
    # A plain module-level dict, like TASKS/_RATE_LIMIT_WINDOWS above --
    # updated unconditionally on every request (not gated behind an env
    # var the way NOTEBOOK_API_JSON_LOGS is) since incrementing a handful
    # of int/float counters is the same negligible per-request cost
    # _task_status_counts already treats TASKS bookkeeping as, not the
    # real work (a subprocess, a disk write, a line printed to stdout)
    # NOTEBOOK_API_JSON_LOGS' own docstring reasons an operator might
    # actually want an opt-out for.
    lines.append("# Upper bounds (ms) of the request-latency histogram; the last bucket is +Inf. Counts are stored per bucket and made cumulative on export.")
    lines.append("_LATENCY_BUCKETS_MS = (5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000)")
    lines.append("def _observe_latency(counts, milliseconds):")
    lines.append("    for _index, _bound in enumerate(_LATENCY_BUCKETS_MS):")
    lines.append("        if milliseconds <= _bound:")
    lines.append("            counts[_index] += 1")
    lines.append("            return")
    lines.append("    counts[-1] += 1")
    lines.append("")
    lines.append(
        "_HTTP_METRICS = {"
        "'total': 0, "
        "'status_1xx': 0, 'status_2xx': 0, 'status_3xx': 0, "
        "'status_4xx': 0, 'status_5xx': 0, "
        "'duration_ms_sum': 0.0, 'latency': [0] * (len(_LATENCY_BUCKETS_MS) + 1)"
        "}"
    )
    lines.append("")
    # Registered last -- outermost, wrapping every other middleware above
    # (see _add_request_id_header's own comment for why "registered last"
    # means outermost) -- so this reads back the *final* status_code and
    # X-Process-Time-Ms an earlier layer already set, including one that
    # short-circuits the request entirely before it ever reaches a real
    # endpoint (a 429 from rate limiting, a 413 from
    # MaxRequestBodySizeMiddleware): those still count as a real request
    # this app spent real time handling, the identical "still fires on a
    # short-circuited response" guarantee _log_request_json's own
    # docstring above already documents for JSON access logging, just
    # applied to this counter instead. response.status_code // 100 turns
    # 200/201/404/500/... into the exact same "status_class" bucket a
    # human skimming a dashboard actually reasons in, rather than one
    # label per distinct status code, which would fragment a single
    # meaningful signal (2xx vs 4xx vs 5xx) across dozens of near-
    # identical series for no operational benefit.
    lines.append("@app.middleware('http')")
    lines.append("async def _track_http_metrics(request, call_next):")
    lines.append("    response = await call_next(request)")
    lines.append("    _HTTP_METRICS['total'] += 1")
    lines.append("    _elapsed_ms = float(response.headers.get('X-Process-Time-Ms', '0'))")
    lines.append("    _observe_latency(_HTTP_METRICS['latency'], _elapsed_ms)")
    lines.append(
        "    _HTTP_METRICS[f'status_{response.status_code // 100}xx'] += 1"
    )
    lines.append(
        "    _HTTP_METRICS['duration_ms_sum'] += float("
        "response.headers.get('X-Process-Time-Ms', '0'))"
    )
    # Per-route breakdown (route template, so /tasks/{task_id} is one series and a
    # 404 for an unknown path is the single "(unmatched)" series): the totals above
    # cannot say which endpoint is slow or failing.
    lines.append("    _route = getattr(request.scope.get('route'), 'path', None) or '(unmatched)'")
    lines.append(
        "    _entry = _ENDPOINT_METRICS.setdefault("
        "_route, {'requests': 0, 'errors_5xx': 0, 'duration_ms_sum': 0.0, 'latency': [0] * (len(_LATENCY_BUCKETS_MS) + 1)})"
    )
    lines.append("    _observe_latency(_entry['latency'], _elapsed_ms)")
    lines.append("    _entry['requests'] += 1")
    lines.append("    _entry['errors_5xx'] += 1 if response.status_code >= 500 else 0")
    lines.append(
        "    _entry['duration_ms_sum'] += float("
        "response.headers.get('X-Process-Time-Ms', '0'))"
    )
    lines.append("    return response")
    lines.append("")
    # GET /metrics/GET /metrics/prometheus above already report this
    # app's own background-task counts and, since _HTTP_METRICS was
    # added, its plain HTTP request throughput -- but neither one has
    # ever said anything about webhook delivery health. A caller relying
    # on ?callback_url= specifically to avoid polling get_task/
    # wait_for_task has no aggregate signal to alert on at all: the only
    # place a delivery failure is ever recorded is that one task's own
    # TASKS[task_id]['webhook'] field (see _run_background_task below),
    # which nothing short of polling every single task individually would
    # ever surface a pattern in -- "webhook delivery failure rate just
    # spiked" is exactly the kind of question a real Prometheus/Grafana
    # alert is built to answer, and until now this app gave it nothing to
    # scrape for that.
    #
    # A plain module-level dict, like _HTTP_METRICS above -- updated
    # unconditionally (not gated behind an env var) at every point a
    # webhook outcome is already being recorded onto TASKS anyway, since
    # incrementing one more int counter alongside a write this app is
    # already doing is negligible extra cost. "delivered"/"failed" track
    # the three automatic delivery call sites inside _run_background_task
    # (task completed, task timed out, task raised); "redelivered"/
    # "redelivery_failed" track redeliver_task_webhook's own manual
    # retrigger below -- kept as a separate pair, not folded into the
    # first two, since a caller reading GET /metrics almost certainly
    # wants to tell "my receiver has been flaky enough that I've had to
    # manually redeliver N times" apart from "N automatic deliveries have
    # failed outright" -- two very different operational signals folded
    # into one counter would obscure both.
    lines.append(
        "_WEBHOOK_METRICS = {"
        "'delivered': 0, 'failed': 0, "
        "'redelivered': 0, 'redelivery_failed': 0"
        "}"
    )
    lines.append("")
    # Simple in‑memory task registry used by background endpoints
    lines.extend(_TASK_STORE_SOURCE.splitlines())
    # Maps a caller-supplied Idempotency-Key header to the task_id it
    # already created. Without this, a background endpoint retried after
    # an ambiguous connection failure (the caller's request reached this
    # server and a task was already created and queued, but the response
    # carrying that task_id never made it back -- the exact failure mode
    # both generated SDK clients' own _request/requestWithRetry already
    # retry on) submits the *same* notebook function call a second time,
    # running whatever side effect it has (writing to a database, sending
    # an email, charging a card) twice with no error or warning anywhere.
    # Populated/read under the same _TASKS_ADMISSION_LOCK as TASKS itself
    # below, and pruned in lockstep with it in _evict_expired_tasks, so it
    # never outlives (or leaks memory past) the TASKS entries it points
    # to.
    lines.append("IDEMPOTENCY_KEYS = {}")
    # Idempotency-Key -> "<endpoint>:<request body>" of the call that
    # created its task, so a key reused for a *different* call is refused
    # (422) instead of silently answering with the first call's task_id and
    # never running the new one.
    lines.append("IDEMPOTENCY_FINGERPRINTS = {}")
    # A background-task submission endpoint (below) is a plain
    # synchronous `def`, not `async def` -- FastAPI runs a synchronous
    # endpoint in Starlette's own threadpool, not the single asyncio
    # event loop, exactly like verify_api_key/_enforce_rate_limit already
    # are (see _RATE_LIMIT_LOCK's own comment above for the identical
    # reasoning). Its own admission-control sequence -- evict expired
    # tasks, check len(TASKS) against MAX_PENDING_TASKS, then insert a
    # new entry -- is a classic non-atomic check-then-act with no lock at
    # all before this: two concurrent submissions can both read the same
    # not-yet-at-capacity count on two different worker threads, both
    # pass the check, and both insert, overshooting MAX_PENDING_TASKS by
    # as many requests as raced through. Confirmed exploitable via a real
    # generated app: 20 concurrent submissions (with an artificially
    # widened race window) against MAX_PENDING_TASKS=5 all succeeded,
    # leaving 20 entries in TASKS instead of being capped at 5 -- the
    # exact unbounded-memory-growth failure mode this cap exists to
    # prevent, under precisely the concurrent-burst scenario (legitimate
    # traffic, or a caller deliberately flooding submissions) it exists
    # to withstand. retry_task below shares this identical admission-
    # control sequence (and so this identical lock) for the same reason.
    lines.append("_TASKS_ADMISSION_LOCK = threading.Lock()")
    lines.append(
        'MAX_TASK_RESULT_BYTES = _env_number('
        '"NOTEBOOK_API_MAX_TASK_RESULT_BYTES", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_MAX_TASK_RESULT_BYTES")}"'
        ')'
    )
    lines.append(
        'MAX_RESULT_ITEMS = _env_number('
        '"NOTEBOOK_API_MAX_RESULT_ITEMS", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_MAX_RESULT_ITEMS")}"'
        ')'
    )
    lines.append(
        'MAX_RESPONSE_BYTES = _env_number('
        '"NOTEBOOK_API_MAX_RESPONSE_BYTES", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_MAX_RESPONSE_BYTES")}"'
        ')'
    )
    lines.append('NON_FINITE_MODE = os.getenv("NOTEBOOK_API_NON_FINITE", "' + _generated_app_env_var_default("NOTEBOOK_API_NON_FINITE") + '").strip().lower()')
    lines.append("if NON_FINITE_MODE not in ('null', 'string', 'strict'):")
    lines.append("    raise RuntimeError(f'NOTEBOOK_API_NON_FINITE must be null, string or strict, got {NON_FINITE_MODE!r}')")
    lines.append("")
    lines.append('DECIMAL_AS_STRING = _env_flag("NOTEBOOK_API_DECIMAL_AS_STRING", "' + _generated_app_env_var_default("NOTEBOOK_API_DECIMAL_AS_STRING") + '")')
    lines.append("class ResultLimitExceeded(RuntimeError):")
    lines.append("    pass")
    lines.append("class _ResultBudget:")
    lines.append("    # Counts a generator's items and their approximate JSON size as they are produced.")
    lines.append("    def __init__(self):")
    lines.append("        self.items = 0")
    lines.append("        self.size = 0")
    lines.append("    def take(self, item):")
    lines.append("        if MAX_RESULT_ITEMS > 0 and self.items >= MAX_RESULT_ITEMS:")
    lines.append("            raise ResultLimitExceeded(f'produced more than NOTEBOOK_API_MAX_RESULT_ITEMS={MAX_RESULT_ITEMS:g} items and was stopped')")
    lines.append("        self.items += 1")
    lines.append("        if MAX_RESPONSE_BYTES > 0:")
    lines.append("            try:")
    lines.append("                self.size += len(json.dumps(item, default=str, ensure_ascii=False).encode('utf-8', 'replace')) + 1")
    lines.append("            except Exception:")
    lines.append("                self.size += 64")
    lines.append("            if self.size > MAX_RESPONSE_BYTES:")
    lines.append("                raise ResultLimitExceeded(f'produced more than NOTEBOOK_API_MAX_RESPONSE_BYTES={MAX_RESPONSE_BYTES:g} bytes and was stopped')")
    lines.append("def _collect_limited(iterable):")
    lines.append("    budget = _ResultBudget()")
    lines.append("    items = []")
    lines.append("    try:")
    lines.append("        for item in iterable:")
    lines.append("            budget.take(item)")
    lines.append("            items.append(item)")
    lines.append("    finally:")
    lines.append("        close = getattr(iterable, 'close', None)")
    lines.append("        if close is not None:")
    lines.append("            close()")
    lines.append("    return items")
    lines.append("def _json_size_exceeds(value, limit):")
    lines.append("    # Streams the encoding (the form the API returns) and stops as soon as")
    lines.append("    # it passes the limit, so an oversized result is never copied whole.")
    lines.append("    size = 0")
    lines.append("    for chunk in json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(',', ':')).iterencode(value):")
    lines.append("        size += len(chunk.encode('utf-8'))")
    lines.append("        if size > limit:")
    lines.append("            return True")
    lines.append("    return False")
    lines.append(
        'TASK_TTL_SECONDS = _env_number('
        '"NOTEBOOK_API_TASK_TTL_SECONDS", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_TASK_TTL_SECONDS")}"'
        ')'
    )
    # _evict_expired_tasks bounds TASKS' *long-term* growth (nothing
    # older than TASK_TTL_SECONDS survives), but a burst of background
    # requests arriving faster than that TTL still grows TASKS without
    # limit in the meantime -- eviction alone doesn't stop a client
    # (malicious, or just a retry loop against a stuck deploy) from
    # submitting far more tasks than this process could ever actually
    # get to, exhausting memory well before any of them would expire.
    # Matches the same NOTEBOOK_API_* convention this generated app's
    # other limits (API_KEYS, TASK_TTL_SECONDS, MAX_REQUEST_BODY_BYTES)
    # already follow.
    lines.append(
        'MAX_PENDING_TASKS = _env_number('
        '"NOTEBOOK_API_MAX_TASKS", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_MAX_TASKS")}"'
        ')'
    )
    # Bounds _run_background_task's own single execution below (see its
    # own docstring) -- 0 (the default) disables this entirely, the
    # identical "0 means off, preserving the previous unbounded behavior"
    # convention RATE_LIMIT_PER_MINUTE/MAX_PENDING_TASKS's own defaults
    # already follow.
    lines.append(
        'TASK_EXECUTION_TIMEOUT_SECONDS = _env_number('
        '"NOTEBOOK_API_TASK_EXECUTION_TIMEOUT_SECONDS", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_TASK_EXECUTION_TIMEOUT_SECONDS")}"'
        ')'
    )
    # The synchronous-endpoint counterpart of TASK_EXECUTION_TIMEOUT_SECONDS
    # (see GENERATED_APP_ENV_VARS): a hung notebook function behind a
    # plain endpoint used to hold its request -- and a worker thread --
    # open forever. Same "0 means off" convention, and the same
    # abandon_on_cancel caveat: the caller gets a prompt 504, while the
    # orphaned thread itself still runs to completion in the background.
    lines.append(
        'REQUEST_TIMEOUT_SECONDS = _env_number('
        '"NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS")}" if _env_number("NOTEBOOK_API_ISOLATE_EXECUTION", "1") > 0 else "0"'
        ')'
    )
    # Per-endpoint count of requests answered 504 by the timeout above,
    # reported by GET /metrics and /metrics/prometheus -- the generic
    # 5xx status-class counter can't say *which* endpoint keeps hitting
    # the limit (the one to optimize, or to move to a background task).
    lines.append(
        'ISOLATE_MEMORY_LIMIT_MB = _env_number('
        '"NOTEBOOK_API_ISOLATE_MEMORY_LIMIT_MB", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_ISOLATE_MEMORY_LIMIT_MB")}" if _env_number("NOTEBOOK_API_ISOLATE_EXECUTION", "1") > 0 else "0"'
        ', float)'
    )
    lines.append(
        'ISOLATE_MEMORY_HEADROOM_MB = _env_number('
        '"NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB")}" if _env_number("NOTEBOOK_API_ISOLATE_EXECUTION", "1") > 0 else "0"'
        ', float)'
    )
    lines.append(
        'ISOLATE_CPU_LIMIT_SECONDS = _env_number('
        '"NOTEBOOK_API_ISOLATE_CPU_LIMIT_SECONDS", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_ISOLATE_CPU_LIMIT_SECONDS")}" if _env_number("NOTEBOOK_API_ISOLATE_EXECUTION", "1") > 0 else "0"'
        ', float)'
    )
    lines.append(
        'ISOLATE_MAX_FILE_MB = _env_number('
        '"NOTEBOOK_API_ISOLATE_MAX_FILE_MB", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_ISOLATE_MAX_FILE_MB")}" if _env_number("NOTEBOOK_API_ISOLATE_EXECUTION", "1") > 0 else "0"'
        ', float)'
    )
    lines.append(
        'ISOLATE_MAX_OPEN_FILES = _env_number('
        '"NOTEBOOK_API_ISOLATE_MAX_OPEN_FILES", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_ISOLATE_MAX_OPEN_FILES")}" if _env_number("NOTEBOOK_API_ISOLATE_EXECUTION", "1") > 0 else "0"'
        ', float)'
    )
    lines.append(
        'ISOLATE_MAX_CHILD_PROCESSES = _env_number('
        '"NOTEBOOK_API_ISOLATE_MAX_CHILD_PROCESSES", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_ISOLATE_MAX_CHILD_PROCESSES")}" if _env_number("NOTEBOOK_API_ISOLATE_EXECUTION", "1") > 0 else "0"'
        ', float)'
    )
    lines.append(
        'ISOLATE_MAX_PROCESSES = _env_number('
        '"NOTEBOOK_API_ISOLATE_MAX_PROCESSES", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_ISOLATE_MAX_PROCESSES")}" if _env_number("NOTEBOOK_API_ISOLATE_EXECUTION", "1") > 0 else "0"'
        ')'
    )
    # Read by isolated_execution.scrub_service_secrets in each child; named here
    # so the app visibly owns the setting.
    lines.append(
        'ISOLATE_ALLOW_ENV = os.getenv("NOTEBOOK_API_ISOLATE_ALLOW_ENV", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_ISOLATE_ALLOW_ENV")}")'
    )
    lines.append(
        'ISOLATE_ENV_MODE = os.getenv("NOTEBOOK_API_ISOLATE_ENV_MODE", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_ISOLATE_ENV_MODE")}")'
    )
    lines.append("_ISOLATE_SLOTS = threading.BoundedSemaphore(ISOLATE_MAX_PROCESSES) if ISOLATE_MAX_PROCESSES > 0 else None")
    lines.append(
        'ISOLATE_EXECUTION = _env_number('
        '"NOTEBOOK_API_ISOLATE_EXECUTION", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_ISOLATE_EXECUTION")}"'
        ') > 0'
    )
    lines.append(
        'ISOLATE_WARM = _env_number('
        '"NOTEBOOK_API_ISOLATE_WARM", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_ISOLATE_WARM")}"'
        ') > 0'
    )
    lines.append(
        'ISOLATE_WARM_QUEUE_SECONDS = _env_number('
        '"NOTEBOOK_API_ISOLATE_WARM_QUEUE_SECONDS", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_ISOLATE_WARM_QUEUE_SECONDS")}"'
        ')'
    )
    lines.append(
        'ISOLATE_WARM_QUEUE_MAX = _env_number('
        '"NOTEBOOK_API_ISOLATE_WARM_QUEUE_MAX", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_ISOLATE_WARM_QUEUE_MAX")}"'
        ')'
    )
    lines.append("if not ISOLATE_EXECUTION:")
    lines.append("    # The deployment files carry the isolation defaults even where isolation is switched off. Those values are")
    lines.append("    # inert then, so they must not stop the app from starting; any other value set without isolation still does.")
    for _limit_var, _limit_name in (
        ("ISOLATE_MEMORY_HEADROOM_MB", "NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB"),
        ("ISOLATE_CPU_LIMIT_SECONDS", "NOTEBOOK_API_ISOLATE_CPU_LIMIT_SECONDS"),
        ("ISOLATE_MAX_FILE_MB", "NOTEBOOK_API_ISOLATE_MAX_FILE_MB"),
        ("ISOLATE_MAX_OPEN_FILES", "NOTEBOOK_API_ISOLATE_MAX_OPEN_FILES"),
        ("ISOLATE_MAX_PROCESSES", "NOTEBOOK_API_ISOLATE_MAX_PROCESSES"),
        ("ISOLATE_MAX_CHILD_PROCESSES", "NOTEBOOK_API_ISOLATE_MAX_CHILD_PROCESSES"),
        ("REQUEST_TIMEOUT_SECONDS", "NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS"),
    ):
        lines.append(f"    if {_limit_var} == float({_generated_app_env_var_default(_limit_name)!r}):")
        lines.append(f"        {_limit_var} = type({_limit_var})(0)")
    # Startup validation of the limit settings above (kept separate from
    # enforcement); a bad combination refuses to start with an actionable error.
    lines.extend(_isolated_execution_source("execution_limits").splitlines())
    lines.append("")
    lines.append("if ISOLATE_MAX_CHILD_PROCESSES == float(%r) and not process_limit_supported():" % _generated_app_env_var_default("NOTEBOOK_API_ISOLATE_MAX_CHILD_PROCESSES"))
    lines.append("    ISOLATE_MAX_CHILD_PROCESSES = type(ISOLATE_MAX_CHILD_PROCESSES)(0)  # the default is inert where it cannot bind")
    lines.append("try:")
    lines.append("    import resource as _resource_probe  # noqa: F401")
    lines.append("    _RLIMITS_SUPPORTED = True")
    lines.append("except ImportError:")
    lines.append("    _RLIMITS_SUPPORTED = False")
    lines.append("try:")
    lines.append("    validate_execution_limits(")
    lines.append("        timeout_seconds=REQUEST_TIMEOUT_SECONDS, memory_limit_mb=ISOLATE_MEMORY_LIMIT_MB,")
    lines.append("        cpu_limit_seconds=ISOLATE_CPU_LIMIT_SECONDS, isolate=ISOLATE_EXECUTION,")
    lines.append("        rlimits_supported=_RLIMITS_SUPPORTED, max_processes=ISOLATE_MAX_PROCESSES,")
    lines.append("        isolation_problem=isolation_platform_problem(),")
    lines.append("        max_file_mb=ISOLATE_MAX_FILE_MB, max_open_files=ISOLATE_MAX_OPEN_FILES,")
    lines.append("        max_child_processes=ISOLATE_MAX_CHILD_PROCESSES, process_limit_supported=process_limit_supported(),")
    lines.append("    )")
    lines.append("except ValueError as _limits_error:")
    lines.append("    raise RuntimeError(str(_limits_error)) from None")
    lines.append("")
    lines.append("_REQUEST_TIMEOUTS = {}")
    lines.append("_ENDPOINT_METRICS = {}")
    # {path: seconds} for every synchronous endpoint with its own
    # "# notebook-to-api: timeout N" directive (timeout_overrides) --
    # reported by GET /config beside the global REQUEST_TIMEOUT_SECONDS,
    # so a deployment's effective per-endpoint limits are discoverable
    # without the notebook source. Background endpoints are left out:
    # the directive doesn't apply to them.
    endpoint_timeouts = {
        f"/{func['name']}": (timeout_overrides or {})[func["name"]]
        for func in functions
        if func["name"] in (timeout_overrides or {})
    }
    lines.append(f"_ENDPOINT_TIMEOUTS = {repr(dict(sorted(endpoint_timeouts.items())))}")
    # {path: N} from "rate-limit N" / "cache N" directives, reported by
    # GET /config the same way -- so an operator can see which quota or
    # cache TTL is in force without the notebook source. The cache
    # directive only applies to synchronous endpoints, so background
    # ones are left out of _ENDPOINT_CACHE_TTLS.
    endpoint_rate_limits = {
        f"/{name}": int(limit)
        for name, limit in (rate_limit_overrides or {}).items()
        if any(func["name"] == name for func in functions)
    }
    endpoint_cache_ttls = {
        f"/{name}": int(ttl)
        for name, ttl in (cache_overrides or {}).items()
        if any(func["name"] == name for func in functions)
        and not resolve_is_background(name, background_overrides)
    }
    lines.append(f"_ENDPOINT_RATE_LIMITS = {repr(dict(sorted(endpoint_rate_limits.items())))}")
    lines.append(f"_ENDPOINT_CACHE_TTLS = {repr(dict(sorted(endpoint_cache_ttls.items())))}")
    # _shield_exit: a notebook function that calls sys.exit()/exit()/quit() or
    # raises SystemExit/KeyboardInterrupt -- routine in code written as a
    # script -- raised a BaseException that the `except Exception` handlers
    # around every call never caught; in the worker thread it was never
    # delivered back either, so the request (or background task) just hung
    # until killed. Converted into an ordinary RuntimeError in the same
    # thread/coroutine, so it becomes the usual 500 / failed-task with a
    # message naming what happened.
    lines.append(
        'MAX_CONCURRENT_CALLS = _env_number('
        '"NOTEBOOK_API_MAX_CONCURRENT_CALLS", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_MAX_CONCURRENT_CALLS")}"'
        ')'
    )
    lines.append(
        'MAX_QUEUED_CALLS = _env_number('
        '"NOTEBOOK_API_MAX_QUEUED_CALLS", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_MAX_QUEUED_CALLS")}"'
        ')'
    )
    lines.append("_QUEUED_CALLS = [0]")
    lines.append("_CALL_LIMITER = None")
    lines.append("_THREAD_LIMITER = None")
    lines.append("")
    lines.append("class _NoLimit:")
    lines.append("    async def __aenter__(self):")
    lines.append("        return None")
    lines.append("    async def __aexit__(self, *exc_info):")
    lines.append("        return None")
    lines.append("")
    lines.append("_NO_LIMIT = _NoLimit()")
    lines.append("")
    # Created lazily, inside the running event loop. A synchronous call that is
    # cancelled by its timeout frees its slot even though the abandoned thread
    # may still be running -- the same unavoidable limit as the timeout itself.
    # A notebook function that mutates an ALL_CAPS module constant (a
    # DEFAULTS dict it updates in place, a list it appends to) leaked that
    # change into every later request: Jupyter restarts a kernel, a server
    # never does. By convention an ALL_CAPS name is a constant, not state, so
    # once no call is in flight each such dict/list/set that a call changed is
    # replaced by a fresh copy of its import-time value. The replaced object is
    # left untouched, so a response still holding it serializes unchanged.
    # Lower-case module globals (counters, caches, loaded models) are
    # deliberately never touched.
    lines.append("import copy as _copy")
    lines.append("_CONST_LOCK = threading.Lock()")
    lines.append("_CONST_IN_FLIGHT = 0")
    lines.append("_CONST_SNAPSHOT = None")
    lines.append("")
    lines.append("def _constants_enter():")
    lines.append("    global _CONST_IN_FLIGHT, _CONST_SNAPSHOT")
    lines.append("    with _CONST_LOCK:")
    lines.append("        if _CONST_SNAPSHOT is None:")
    lines.append("            _CONST_SNAPSHOT = {}")
    lines.append("            for _name, _value in list(vars(notebook_module).items()):")
    lines.append("                if _name.isupper() and type(_value) in (dict, list, set):")
    lines.append("                    try:")
    lines.append("                        _CONST_SNAPSHOT[_name] = _copy.deepcopy(_value)")
    lines.append("                    except Exception:")
    lines.append("                        pass")
    lines.append("        _CONST_IN_FLIGHT += 1")
    lines.append("")
    lines.append("def _constants_exit():")
    lines.append("    global _CONST_IN_FLIGHT")
    lines.append("    with _CONST_LOCK:")
    lines.append("        _CONST_IN_FLIGHT -= 1")
    lines.append("        if _CONST_IN_FLIGHT:")
    lines.append("            return")
    lines.append("        for _name, _saved in _CONST_SNAPSHOT.items():")
    lines.append("            try:")
    lines.append("                _now = getattr(notebook_module, _name, None)")
    lines.append("                if type(_now) is type(_saved) and _now != _saved:")
    lines.append("                    setattr(notebook_module, _name, _copy.deepcopy(_saved))")
    lines.append("            except Exception:")
    lines.append("                pass")
    lines.append("")
    lines.append("class _IsolatedSlot:")
    lines.append("    def __init__(self, inner, bounded=False):")
    lines.append("        self._inner = inner")
    lines.append("        self._bounded = bounded")
    lines.append("    async def __aenter__(self):")
    lines.append("        if self._bounded and MAX_QUEUED_CALLS > 0 and getattr(self._inner, 'available_tokens', 1) < 1:")
    lines.append("            if _QUEUED_CALLS[0] >= MAX_QUEUED_CALLS:")
    lines.append("                raise HTTPException(status_code=503, headers={'Retry-After': '1'}, detail=(")
    lines.append("                    f'{_QUEUED_CALLS[0]} requests are already waiting for a free execution slot '")
    lines.append("                    '(NOTEBOOK_API_MAX_QUEUED_CALLS); retry shortly'))")
    lines.append("            _QUEUED_CALLS[0] += 1")
    lines.append("            try:")
    lines.append("                await self._inner.__aenter__()")
    lines.append("            finally:")
    lines.append("                _QUEUED_CALLS[0] -= 1")
    lines.append("        else:")
    lines.append("            await self._inner.__aenter__()")
    lines.append("        _constants_enter()")
    lines.append("    async def __aexit__(self, *exc_info):")
    lines.append("        _constants_exit()")
    lines.append("        return await self._inner.__aexit__(*exc_info)")
    lines.append("")
    lines.append("def _call_slot(bounded=False):")
    lines.append("    global _CALL_LIMITER")
    lines.append("    if MAX_CONCURRENT_CALLS <= 0:")
    lines.append("        return _IsolatedSlot(_NO_LIMIT)")
    lines.append("    if _CALL_LIMITER is None:")
    lines.append("        _CALL_LIMITER = anyio.CapacityLimiter(MAX_CONCURRENT_CALLS)")
    lines.append("    return _IsolatedSlot(_CALL_LIMITER, bounded)")
    lines.append("")
    # A second limiter whose token is held by the worker thread itself until it
    # really finishes. _call_slot is released as soon as a timed-out call is
    # abandoned, so without this the abandoned-but-still-running threads piled
    # up past MAX_CONCURRENT_CALLS (anyio also frees its own limiter token on
    # cancellation, so the token is taken and released by hand).
    lines.append("def _thread_slot():")
    lines.append("    global _THREAD_LIMITER")
    lines.append("    if MAX_CONCURRENT_CALLS <= 0:")
    lines.append("        return None")
    lines.append("    if _THREAD_LIMITER is None:")
    lines.append("        _THREAD_LIMITER = anyio.CapacityLimiter(MAX_CONCURRENT_CALLS)")
    lines.append("    return _THREAD_LIMITER")
    lines.append("")
    # Process-isolated execution (NOTEBOOK_API_ISOLATE_EXECUTION): the
    # tested helper from backend/runtime/isolated_execution.py is inlined so
    # the generated app stays a single self-contained file.
    lines.extend(_isolated_execution_source().splitlines())
    lines.append('_LIMIT_DEFAULTS["NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB"] = str(ISOLATE_MEMORY_HEADROOM_MB)')
    # The environment variables the notebook reads by name are the only extra host variables its children keep.
    lines.append(f"_DECLARED_ENV.update({sorted(set(declared_env_names))!r})")
    # The documented settings that hold no credential (by the same name rule the child applies) stay visible to notebook code.
    from backend.runtime.isolated_execution import _is_service_secret

    lines.append(f"_NOTEBOOK_API_PUBLIC.update({sorted(e['name'] for e in GENERATED_APP_ENV_VARS if not _is_service_secret(e['name']))!r})")
    for _network_name in ("NOTEBOOK_API_ISOLATE_ALLOW_SIBLING_SIGNALS", "NOTEBOOK_API_ISOLATE_ALLOW_DETACHED_PROCESSES", "NOTEBOOK_API_ISOLATE_REQUIRE_RESTRICTED_READS", "NOTEBOOK_API_ISOLATE_REQUIRE_UNPRIVILEGED_CHILD", "NOTEBOOK_API_ISOLATE_REQUIRE_SIGNAL_ISOLATION", "NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION", "NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK", "NOTEBOOK_API_ISOLATE_ALLOW_NETWORK", "NOTEBOOK_API_ISOLATE_RESTRICT_READS",
                          "NOTEBOOK_API_ISOLATE_READ_ALLOW", "NOTEBOOK_API_ISOLATE_WRITE_ALLOW"):
        lines.append(f'_NETWORK_DEFAULTS["{_network_name}"] = os.getenv("{_network_name}", "{_generated_app_env_var_default(_network_name)}")')
    lines.append("")
    lines.append("")
    lines.append("def _async_in_child(call):")
    lines.append("    # Runs in the isolated child (after the filesystem, secret and network setup): the coroutine is created")
    lines.append("    # and driven on a fresh event loop there, so an `async def` gets the same boundary as a sync function.")
    lines.append("    import asyncio as _asyncio_child")
    lines.append("    result = call()")
    lines.append("    if inspect.isasyncgen(result):")
    lines.append("        async def _drain_in_child():")
    lines.append("            return [item async for item in result]")
    lines.append("        return _asyncio_child.run(_drain_in_child())")
    lines.append("    return _asyncio_child.run(result)")
    lines.append("")
    lines.append("")
    lines.append("_RESPONSE_MARKER = '__notebook_to_api_response_' + __import__('secrets').token_hex(8)")
    lines.append("")
    lines.append("")
    lines.append("def _response_envelope(response):")
    lines.append("    # Runs in the isolated child: a Response cannot cross the process boundary as an object, so its status,")
    lines.append("    # headers and body bytes travel as plain typed data. Streaming and file responses hold open resources")
    lines.append("    # in the child and are refused instead of being guessed at.")
    lines.append("    if hasattr(response, 'body_iterator') or hasattr(response, 'path'):")
    lines.append("        raise TypeError('streaming and file responses cannot be returned from an isolated notebook function')")
    lines.append("    import base64 as _b64")
    lines.append("    return {_RESPONSE_MARKER: True, 'status_code': int(response.status_code),")
    lines.append("            'headers': [[k.decode('latin-1'), v.decode('latin-1')] for k, v in response.raw_headers],")
    lines.append("            'body': _b64.b64encode(bytes(response.body)).decode('ascii')}")
    lines.append("")
    lines.append("")
    lines.append("def _restore_response(value):")
    lines.append("    # In the parent: rebuild the Response from the typed envelope, validating every field.")
    lines.append("    if not (isinstance(value, dict) and value.get(_RESPONSE_MARKER) is True):")
    lines.append("        return value")
    lines.append("    import base64 as _b64")
    lines.append("    status = value.get('status_code')")
    lines.append("    if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:")
    lines.append("        raise RuntimeError('isolated notebook function returned an invalid response status')")
    lines.append("    body = _b64.b64decode(value.get('body') or '', validate=True)")
    lines.append("    raw = []")
    lines.append("    for pair in value.get('headers') or []:")
    lines.append("        if not (isinstance(pair, (list, tuple)) and len(pair) == 2 and all(isinstance(x, str) for x in pair)):")
    lines.append("            raise RuntimeError('isolated notebook function returned an invalid response header')")
    lines.append("        name, header_value = pair")
    lines.append("        if not name or any(c in name + header_value for c in '\\r\\n\\x00') or ':' in name or not (name + header_value).isascii():")
    lines.append("            raise RuntimeError('isolated notebook function returned an unsafe response header')")
    lines.append("        if name.lower() != 'content-length':")
    lines.append("            raw.append((name.lower().encode('latin-1'), header_value.encode('latin-1')))")
    lines.append("    response = Response(content=body, status_code=status)")
    lines.append("    response.raw_headers = raw + [(b'content-length', str(len(body)).encode('ascii'))]")
    lines.append("    return response")
    lines.append("")
    lines.append("")
    lines.extend(_WARM_WORKER_SOURCE.splitlines())
    lines.append("def _isolated_result(call):")
    lines.append("    _value = call()")
    lines.append("    if isinstance(_value, Response):")
    lines.append("        return _response_envelope(_value)")
    # In the child, an encoder failure was reported as the encoder's raw ValueError([TypeError(...), ...]); name the
    # offending value instead, the way a non-isolated call already does.
    lines.append("    try:")
    lines.append("        return jsonable_encoder(_json_safe(_value))")
    lines.append("    except (TypeError, ValueError) as _encode_error:")
    lines.append("        raise ValueError('the returned value is not JSON-serializable: ' + _unserializable_reason(_value, _encode_error)) from None")
    lines.append("")
    lines.append("")
    lines.append("def _isolated_call(call, limit, cancel_event=None, on_start=None):")
    lines.append("    def _json_result():")
    lines.append("        return _isolated_result(call)")
    # Non-blocking: excess requests are rejected, never queued. Acquired in the
    # worker thread so a request cancelled before it starts cannot leak a slot;
    # released only after run_isolated has terminated and reaped the child.
    lines.append("    _warm_request = _warm_spec(call)")
    lines.append("    if _ISOLATE_SLOTS is not None and not (_warm_acquire_slot(limit, cancel_event) if _warm_request is not None and ISOLATE_WARM_QUEUE_SECONDS > 0 else _ISOLATE_SLOTS.acquire(blocking=False)):")
    lines.append("        raise HTTPException(status_code=503, detail='Too many concurrent notebook executions; retry shortly', headers={'Retry-After': '1'})")
    lines.append("    try:")
    lines.append("        if _warm_request is not None:")
    lines.append("            try:")
    lines.append("                return _warm_worker().call(_warm_request, (limit + 0.5) if limit else None, cancel_event)")
    lines.append("            except WarmWorkerBusy:")
    lines.append("                pass  # the warm worker is occupied past the queue time: run this call the ordinary way")
    # The anyio scope owns the 504; this grace only guarantees the child is
    # reaped shortly after the scope fires.
    lines.append("        return run_isolated(_json_result, timeout=(limit + 0.5) if limit else None, memory_limit_mb=ISOLATE_MEMORY_LIMIT_MB or None, cpu_limit_seconds=ISOLATE_CPU_LIMIT_SECONDS or None, max_file_mb=ISOLATE_MAX_FILE_MB, max_open_files=ISOLATE_MAX_OPEN_FILES, max_child_processes=ISOLATE_MAX_CHILD_PROCESSES, cancel_event=cancel_event, on_start=on_start, on_progress=_NB_PROGRESS_SINK.get())")
    lines.append("    except IsolatedExecutionBusy as exc:")
    lines.append("        raise HTTPException(status_code=503, detail='Too many concurrent notebook executions; retry shortly', headers={'Retry-After': str(exc.retry_after)}) from None")
    lines.append("    except IsolatedExecutionTimeout as exc:")
    lines.append("        raise RuntimeError('execution timed out') from None")
    lines.append("    finally:")
    lines.append("        if _ISOLATE_SLOTS is not None:")
    lines.append("            _ISOLATE_SLOTS.release()")
    lines.append("")
    lines.append("")
    lines.append("async def _run_in_thread(call):")
    lines.append("    limiter = _thread_slot()")
    lines.append("    if limiter is None:")
    lines.append("        return await anyio.to_thread.run_sync(call, abandon_on_cancel=True)")
    lines.append("    token = object()")
    lines.append("    await limiter.acquire_on_behalf_of(token)")
    lines.append("    gate = threading.Lock()")
    lines.append("    state = {'released': False}")
    lines.append("    def _release():")
    lines.append("        with gate:")
    lines.append("            if state['released']:")
    lines.append("                return False")
    lines.append("            state['released'] = True")
    lines.append("        return True")
    lines.append("    def _held():")
    lines.append("        state['started'] = True")
    lines.append("        try:")
    lines.append("            return call()")
    lines.append("        finally:")
    lines.append("            if _release():")
    lines.append("                try:")
    lines.append("                    anyio.from_thread.run_sync(limiter.release_on_behalf_of, token)")
    lines.append("                except Exception:")
    lines.append("                    pass")
    lines.append("    try:")
    lines.append("        return await anyio.to_thread.run_sync(_held, abandon_on_cancel=True)")
    lines.append("    except BaseException:")
    lines.append("        # Never reached a thread (cancelled while waiting for one): nothing")
    lines.append("        # will release the token for it.")
    lines.append("        if not state.get('started') and _release():")
    lines.append("            limiter.release_on_behalf_of(token)")
    lines.append("        raise")
    lines.append("")
    lines.append("def _shield_exit(func):")
    lines.append("    import asyncio as _asyncio")
    lines.append("    def _exit_error(e):")
    lines.append("        if isinstance(e, SystemExit):")
    lines.append("            return RuntimeError(f'notebook function called sys.exit({e.code!r})')")
    lines.append("        return RuntimeError(f'notebook function raised {type(e).__name__}')")
    # Async generator functions are returned as-is: _drain_async_gen applies
    # the same shielding while iterating, and callers must still be able to
    # recognize them with inspect.isasyncgenfunction.
    lines.append("    if inspect.isasyncgenfunction(func):")
    lines.append("        return func")
    lines.append("    if inspect.iscoroutinefunction(func):")
    lines.append("        @functools.wraps(func)")
    lines.append("        async def _shielded(*args, **kwargs):")
    lines.append("            try:")
    lines.append("                return await func(*args, **kwargs)")
    lines.append("            except (SystemExit, KeyboardInterrupt, GeneratorExit) as e:")
    lines.append("                raise _exit_error(e) from None")
    lines.append("    else:")
    # A sync function runs in a pooled worker thread, which has no asyncio event
    # loop: notebook code calling asyncio.get_event_loop() (it works in Jupyter)
    # raised "There is no current event loop". Give the thread one on demand.
    lines.append("        def _ensure_thread_event_loop():")
    lines.append("            import warnings as _warnings")
    lines.append("            try:")
    lines.append("                with _warnings.catch_warnings():")
    lines.append("                    _warnings.simplefilter('ignore')")
    lines.append("                    _asyncio.get_event_loop()")
    lines.append("            except RuntimeError:")
    lines.append("                _asyncio.set_event_loop(_asyncio.new_event_loop())")
    lines.append("        @functools.wraps(func)")
    lines.append("        def _shielded(*args, **kwargs):")
    lines.append("            try:")
    lines.append("                _ensure_thread_event_loop()")
    lines.append("                result = func(*args, **kwargs)")
    # A generator's body only runs when it is consumed. That used to happen
    # back on the event loop, after the worker thread had already returned
    # and outside the request timeout: a slow generator ignored
    # NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS and an endless one froze the whole
    # server. Draining it here keeps the work in the worker thread, under the
    # timeout, with its exceptions reported like any other notebook failure.
    lines.append("                return _collect_limited(result) if inspect.isgenerator(result) else result")
    # A sync function runs in a worker thread, where a real cancellation never
    # surfaces as CancelledError -- one raised here is the notebook's own
    # (e.g. task.result() on a cancelled asyncio task) and would otherwise
    # escape as a bare 500 with no detail.
    lines.append("            except (SystemExit, KeyboardInterrupt, GeneratorExit, _asyncio.CancelledError) as e:")
    lines.append("                raise _exit_error(e) from None")
    lines.append("    return _shielded")
    lines.append("")
    lines.append("async def _drain_async_gen(agen):")
    lines.append("    try:")
    lines.append("        budget = _ResultBudget()")
    lines.append("        items = []")
    lines.append("        async for item in agen:")
    lines.append("            budget.take(item)")
    lines.append("            items.append(item)")
    lines.append("        return items")
    lines.append("    except (SystemExit, KeyboardInterrupt) as e:")
    lines.append("        raise RuntimeError(f'notebook function raised {type(e).__name__}') from None")
    lines.append("")
    # A TimeoutError the notebook function itself raises (a socket or HTTP
    # call timing out) is the function's own failure, not this app's request
    # timeout; it is re-raised wrapped so the 504 "did not finish within
    # ..." handlers, which catch TimeoutError, don't mislabel it.
    lines.append("class _NotebookTimeoutError(Exception):")
    lines.append("    def __init__(self, original):")
    lines.append("        super().__init__(str(original))")
    lines.append("        self.original = original")
    lines.append("")
    lines.append("")
    # The client only gets "'f' raised X: msg"; without this the operator's
    # own logs (`docker logs`) showed nothing but the access-log's 500, with
    # no traceback to debug the notebook function from.
    # The text of a notebook exception goes into the 500 body. Bound it, and
    # survive an exception whose own __str__ raises (previously a bare
    # "Internal Server Error" with no detail).
    lines.append('HIDE_ERROR_DETAILS = _env_flag("NOTEBOOK_API_HIDE_ERROR_DETAILS", "false")')
    lines.append("MAX_ERROR_DETAIL_CHARS = 1000")
    lines.append("")
    lines.append("")
    lines.append("def _error_text(exc, name_type=False):")
    lines.append("    if HIDE_ERROR_DETAILS:")
    # A failed task has no other place to say what failed, so keep the
    # exception class (the sync 500 detail already names it) and drop only
    # the message text.
    lines.append("        if name_type:")
    lines.append("            return f'{_exception_name(exc)}: [details hidden by NOTEBOOK_API_HIDE_ERROR_DETAILS]'")
    lines.append("        return '[details hidden by NOTEBOOK_API_HIDE_ERROR_DETAILS]'")
    lines.append("    try:")
    lines.append("        text = str(exc)")
    lines.append("    except Exception:")
    lines.append("        return '<message unavailable>'")
    # A lone surrogate (what decoding a non-UTF-8 filename with
    # surrogateescape produces) cannot be encoded as UTF-8, so the JSON error
    # body failed to render and the client got a plain-text "Internal Server
    # Error" instead of the structured detail.
    lines.append("    text = text.encode('utf-8', 'replace').decode('utf-8')")
    # An isolated child reports "ValueError: msg"; the type is named separately (_exception_name), so keep only
    # the message, exactly as the same failure reads when the notebook runs in this process.
    lines.append("    _child_type = getattr(exc, 'error_type', None)")
    lines.append("    if isinstance(_child_type, str) and text.startswith(_child_type + ':'):")
    lines.append("        text = text[len(_child_type) + 1:].strip()")
    lines.append("        if not text:")
    lines.append("            return f'{_child_type} (no message)'")
    # `raise ValueError()` / a bare assert / anyio's TimeoutError have no
    # message, so a failed task recorded "error": "" -- name the type instead.
    lines.append("    if not text.strip():")
    lines.append("        return f'{type(exc).__name__} (no message)'")
    lines.append("    if len(text) > MAX_ERROR_DETAIL_CHARS:")
    lines.append("        return f'{text[:MAX_ERROR_DETAIL_CHARS]}... [truncated, {len(text)} characters]'")
    lines.append("    return text")
    lines.append("")
    lines.append("")
    # jsonable_encoder's failure on an unserializable return value is a
    # ValueError wrapping its internal attempts, e.g. "[TypeError(\"'builtin_
    # function_or_method' object is not iterable\"), TypeError('vars() argument
    # must have __dict__ attribute')]" -- which never says which returned
    # value is the problem. Walk the result to name the first offending
    # leaf and its type instead.
    lines.append("def _find_unserializable(value, path, _depth=0):")
    lines.append("    if _depth > 20:")
    lines.append("        return None")
    lines.append("    if isinstance(value, dict):")
    lines.append("        items = [(f'{path}[{k!r}]', v) for k, v in value.items()]")
    lines.append("    elif isinstance(value, (list, tuple, set, frozenset)):")
    lines.append("        items = [(f'{path}[{i}]', v) for i, v in enumerate(value)]")
    lines.append("    else:")
    lines.append("        try:")
    lines.append("            jsonable_encoder(_json_safe(value))")
    lines.append("        except Exception:")
    lines.append("            return path, type(value).__name__")
    lines.append("        return None")
    lines.append("    for item_path, item in items:")
    lines.append("        found = _find_unserializable(item, item_path, _depth + 1)")
    lines.append("        if found:")
    lines.append("            return found")
    lines.append("    return None")
    lines.append("")
    lines.append("")
    lines.append("def _unserializable_reason(value, exc):")
    lines.append("    if isinstance(exc, _NonFiniteResult):")
    lines.append("        return str(exc)")
    lines.append("    if isinstance(exc, RecursionError):")
    lines.append("        return 'it contains a circular reference or is nested too deeply'")
    lines.append("    try:")
    lines.append("        found = _find_unserializable(value, 'result')")
    lines.append("    except Exception:")
    lines.append("        found = None")
    lines.append("    if found:")
    lines.append("        return f'{found[0]} is a {found[1]!r} object, which cannot be converted to JSON'")
    lines.append("    return _error_text(exc)")
    lines.append("")
    lines.append("")
    lines.append("import contextvars as _contextvars")
    lines.append("_request_id_var = _contextvars.ContextVar('request_id', default='-')")
    # Who records notebook_progress() for the call running in this context: set per background task.
    lines.append("_NB_PROGRESS_SINK = _contextvars.ContextVar('nb_progress_sink', default=None)")
    lines.append("_PROGRESS_SAVED = {}")
    lines.append("_PROGRESS_PENDING = {}  # the latest report a throttled save skipped, kept for the task's final state")
    lines.append("")
    lines.append("def _record_task_progress(task_id, fraction, message=None):")
    lines.append("    # The task's own progress {fraction, message, updated_at}, while it runs; saved at most every")
    lines.append("    # _PROGRESS_MIN_INTERVAL_SECONDS (and always at 1.0), so a chatty notebook cannot flood the task store.")
    lines.append("    fraction, message = _progress_values(fraction, message)")
    lines.append("    task = TASKS.get(task_id)")
    lines.append("    if task is None or task.get('status') not in ('pending', 'processing'):")
    lines.append("        return")
    lines.append("    now = time.monotonic()")
    lines.append("    if fraction < 1.0 and now - _PROGRESS_SAVED.get(task_id, 0.0) < _PROGRESS_MIN_INTERVAL_SECONDS:")
    lines.append("        _PROGRESS_PENDING[task_id] = {'fraction': fraction, 'message': message, 'updated_at': time.time()}")
    lines.append("        return")
    lines.append("    _PROGRESS_PENDING.pop(task_id, None)")
    lines.append("    if len(_PROGRESS_SAVED) > 10000:")
    lines.append("        _PROGRESS_SAVED.clear()")
    lines.append("    _PROGRESS_SAVED[task_id] = now")
    lines.append("    task['progress'] = {'fraction': fraction, 'message': message, 'updated_at': time.time()}")
    lines.append("    _persist_tasks()")
    lines.append("")
    lines.append("")
    # Structured failure diagnostics. A mutable dict per request (set by _add_request_id_header, so it is shared
    # with the threadpool copy of the context) records what failed -- category, function, exception *type* and the
    # notebook line -- never the exception message or the request body, which can hold secrets. It feeds the
    # X-Error-Category response header and the JSON request log's error_* fields.
    lines.append("_failure_info_var = _contextvars.ContextVar('failure_info', default=None)")
    # A caller may shorten (never lengthen) the time a call may take with X-Request-Timeout-Seconds, so a client with
    # its own deadline does not leave notebook code running for the server's whole limit after it has given up.
    lines.append("_caller_timeout_var = _contextvars.ContextVar('caller_timeout', default=None)")
    lines.append("")
    lines.append("def _caller_timeout_note():")
    lines.append("    _seconds = _caller_timeout_var.get()")
    lines.append("    return '' if _seconds is None else f\" (shortened by the caller's X-Request-Timeout-Seconds: {_seconds:g}s)\"")
    lines.append("")
    lines.append("")
    lines.append("def _status_error_category(status):")
    lines.append("    return {400: 'validation', 401: 'authentication', 403: 'authorization', 404: 'not_found', 405: 'not_found',")
    lines.append("            413: 'request_too_large', 422: 'validation', 429: 'rate_limited', 503: 'unavailable',")
    lines.append("            504: 'timeout'}.get(status, 'server_error' if status >= 500 else 'client_error')")
    lines.append("")
    lines.append("def _exception_name(exc):")
    # An isolated call fails in a child process: the notebook's own exception type comes back on the error, so headers,
    # tasks and metrics name ZeroDivisionError, not the sandbox's IsolatedExecutionError (which stays for sandbox failures).
    lines.append("    name = getattr(exc, 'error_type', None)")
    lines.append("    return name if isinstance(name, str) and name else type(exc).__name__")
    lines.append("")
    lines.append("def _exception_error_category(exc):")
    lines.append("    name = _exception_name(exc)")
    lines.append("    if isinstance(exc, TimeoutError) or 'Timeout' in name:")
    lines.append("        return 'timeout'")
    lines.append("    try:")
    lines.append("        text = str(exc)[:2000].lower()")
    lines.append("    except Exception:")
    lines.append("        text = ''")
    lines.append("    if name == 'IsolatedExecutionError' and any(w in text for w in ('memory', 'cpu time', 'too many processes', 'file size', 'open files', 'limit')):")
    lines.append("        return 'resource_limit'")
    lines.append("    if isinstance(exc, MemoryError):")
    lines.append("        return 'resource_limit'")
    lines.append("    return 'execution'")
    lines.append("")
    lines.append("_NOTEBOOK_LINE_MAPS = {}")
    lines.append("")
    lines.append("def _notebook_cell_line(module_file, lineno):")
    # runtime/notebook_line_map.json, written at compile time: the notebook cell and line each module line came from.
    lines.append("    path = os.path.join(os.path.dirname(module_file), 'notebook_line_map.json')")
    lines.append("    if path not in _NOTEBOOK_LINE_MAPS:")
    lines.append("        try:")
    lines.append("            with open(path, encoding='utf-8') as _handle:")
    lines.append("                _NOTEBOOK_LINE_MAPS[path] = json.load(_handle)")
    lines.append("        except (OSError, ValueError):")
    lines.append("            _NOTEBOOK_LINE_MAPS[path] = None")
    lines.append("    mapping = _NOTEBOOK_LINE_MAPS[path]")
    lines.append("    if isinstance(mapping, list) and 1 <= lineno <= len(mapping) and isinstance(mapping[lineno - 1], list):")
    lines.append("        return mapping[lineno - 1]")
    lines.append("    return None")
    lines.append("")
    lines.append("def _notebook_location(exc):")
    lines.append("    found = None")
    lines.append("    tb = getattr(exc, '__traceback__', None)")
    lines.append("    while tb is not None:")
    lines.append("        if os.path.basename(tb.tb_frame.f_code.co_filename) == 'notebook_module.py':")
    lines.append("            found = f'notebook_module.py:{tb.tb_lineno} in {tb.tb_frame.f_code.co_name}'")
    lines.append("            cell_line = _notebook_cell_line(tb.tb_frame.f_code.co_filename, tb.tb_lineno)")
    lines.append("            if cell_line:")
    lines.append("                found = f'{found} (notebook cell {cell_line[0]}, line {cell_line[1]})'")
    lines.append("        else:")
    lines.append("            found = _run_notebook_location(tb.tb_frame.f_code.co_filename, tb.tb_lineno, tb.tb_frame.f_code.co_name) or found")
    lines.append("        tb = tb.tb_next")
    # An isolated call fails in a child process: its traceback stays there, and the child reports the notebook line.
    lines.append("    found = found or getattr(exc, 'location', None)")
    # The isolated child may not be allowed to read the app's folder: the server adds the notebook cell and line itself.
    lines.append("    if isinstance(found, str) and '(notebook cell ' not in found and found.startswith('notebook_module.py:'):")
    lines.append("        try:")
    lines.append("            _lineno = int(found.split(':', 1)[1].split()[0])")
    lines.append("        except (IndexError, ValueError):")
    lines.append("            return found")
    lines.append("        _module_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'runtime', 'notebook_module.py') if '__file__' in globals() else ''")
    lines.append("        cell_line = _notebook_cell_line(_module_file, _lineno) if _module_file else None")
    lines.append("        if cell_line:")
    lines.append("            found = f'{found} (notebook cell {cell_line[0]}, line {cell_line[1]})'")
    lines.append("    return found")
    lines.append("")
    lines.append("def _note_failure(category, func_name, exc=None):")
    lines.append("    info = _failure_info_var.get()")
    lines.append("    if info is not None:")
    lines.append("        info.update(category=category, function=func_name)")
    lines.append("        if exc is not None:")
    lines.append("            info['error_type'] = _exception_name(exc)")
    lines.append("            info['location'] = _notebook_location(exc)")
    lines.append("")
    lines.append("def _log_notebook_error(func_name, exc):")
    lines.append("    _note_failure(_exception_error_category(exc), func_name, exc)")
    lines.append("    import logging as _logging")
    # %r: the id can be client-supplied, so a newline in it must not forge log lines.
    lines.append("    _logging.getLogger('uvicorn.error').error(")
    lines.append("        \"'%s' raised %s: %s (request_id=%r)\", func_name, _exception_name(exc), exc,")
    lines.append("        _request_id_var.get()[:128],")
    lines.append("        exc_info=exc,")
    lines.append("    )")
    lines.append("")
    lines.append("")
    lines.append("async def _call_notebook_function(call, is_async=False, timeout=None):")
    lines.append("    call = _shield_exit(call)")
    lines.append("    limit = REQUEST_TIMEOUT_SECONDS if timeout is None else timeout")
    lines.append("    _asked = _caller_timeout_var.get()")
    lines.append("    if _asked is not None:")
    lines.append("        limit = _asked if not limit else min(limit, _asked)")
    lines.append("    try:")
    lines.append("        with anyio.fail_after(limit or None) as scope:")
    lines.append("            return await _invoke_notebook_function(call, is_async, limit)")
    lines.append("    except TimeoutError as exc:")
    lines.append("        if scope.cancelled_caught:")
    lines.append("            raise")
    lines.append("        raise _NotebookTimeoutError(exc) from exc")
    lines.append("")
    lines.append("")
    # An abandoned request (client gone, timeout fired) sets the event, so the isolated child and everything it
    # started are killed and its execution slot freed, instead of the call running on unobserved.
    lines.append("async def _run_isolated_cancellably(call, limit):")
    lines.append("    cancel_event = threading.Event()")
    lines.append("    try:")
    lines.append("        return _restore_response(await _run_in_thread(functools.partial(_isolated_call, call, limit, cancel_event)))")
    lines.append("    except BaseException:")
    lines.append("        cancel_event.set()")
    lines.append("        raise")
    lines.append("")
    lines.append("")
    lines.append("async def _invoke_notebook_function(call, is_async, limit=0):")
    lines.append("    async with _call_slot(bounded=True):")
    lines.append("        if is_async and ISOLATE_EXECUTION:")
    lines.append("            return await _run_isolated_cancellably(functools.partial(_async_in_child, call), limit)")
    lines.append("        if is_async:")
    # An `async def` that yields is an async *generator* function: calling
    # it returns an async generator, which can't be awaited ("object
    # async_generator can't be used in 'await' expression" -- a 500). It is
    # drained into a list instead, the async twin of a sync generator.
    lines.append("            result = call()")
    lines.append("            if inspect.isasyncgen(result):")
    lines.append("                return await _drain_async_gen(result)")
    lines.append("            return await result")
    lines.append("        if ISOLATE_EXECUTION:")
    lines.append("            return await _run_isolated_cancellably(call, limit)")
    lines.append("        return await _run_in_thread(call)")
    lines.append("")
    # Bounds _deliver_task_webhook's own single delivery attempt below --
    # a caller-supplied ?callback_url= pointing at a slow or unresponsive
    # endpoint must never be allowed to tie up a worker thread (and, by
    # extension, this process' limited thread pool) indefinitely.
    lines.append(
        'WEBHOOK_TIMEOUT_SECONDS = _env_number('
        '"NOTEBOOK_API_WEBHOOK_TIMEOUT_SECONDS", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_WEBHOOK_TIMEOUT_SECONDS")}"'
        ')'
    )
    # Read by _deliver_task_webhook below to sign the webhook body with
    # HMAC-SHA256 (the same X-Hub-Signature-256 contract GitHub/Stripe
    # webhooks already use) -- empty (the default) sends the webhook
    # unsigned, exactly as before this existed. A caller-supplied
    # ?callback_url= is, by definition, a URL the caller themselves
    # chose to receive this app's own task results at, but it's still
    # commonly a public endpoint reachable by anyone who learns it (a
    # webhook.site-style debugging URL, or a real endpoint whose path
    # alone isn't a secret) -- without a signature, that endpoint's own
    # handler has no way to tell a request that actually came from this
    # app apart from one an attacker crafted by hand with a guessed or
    # leaked task_id/result.
    lines.append(
        'WEBHOOK_SECRET = os.getenv('
        '"NOTEBOOK_API_WEBHOOK_SECRET", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_WEBHOOK_SECRET")}"'
        ')'
    )
    # Read by _deliver_task_webhook below to decide how many additional
    # attempts a failed delivery gets -- 0 (the default) preserves the
    # previous single-best-effort-attempt behavior exactly, the same
    # "0 means off" convention TASK_EXECUTION_TIMEOUT_SECONDS/
    # RATE_LIMIT_PER_MINUTE's own defaults already follow.
    lines.append(
        'WEBHOOK_MAX_RETRIES = _env_number('
        '"NOTEBOOK_API_WEBHOOK_MAX_RETRIES", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_WEBHOOK_MAX_RETRIES")}"'
        ')'
    )
    # Read by _deliver_task_webhook below as the base delay between
    # retries -- float, not int, so a sub-second base delay (the default,
    # 0.5s) stays exact instead of truncating to 0.
    lines.append(
        'WEBHOOK_RETRY_BACKOFF_SECONDS = _env_number('
        '"NOTEBOOK_API_WEBHOOK_RETRY_BACKOFF_SECONDS", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_WEBHOOK_RETRY_BACKOFF_SECONDS")}"'
        ', float)'
    )
    lines.append(
        '# A comma-separated list, not a single value, so a key can be'
    )
    lines.append(
        '# rotated with zero downtime: add the new key alongside the old'
    )
    lines.append(
        '# one, restart, let clients switch over, then remove the old key'
    )
    lines.append(
        '# and restart again -- requests are never rejected mid-rotation.'
    )
    lines.append(
        'API_KEYS = tuple('
        'k.strip() for k in os.getenv('
        '"NOTEBOOK_API_KEY", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_KEY")}"'
        ').split(",") if k.strip()'
        ')'
    )
    # An empty/blank value (a blank line in .env, an unset CI secret that
    # expanded to "") is not "unset": os.getenv returns "" instead of the
    # default, so no key was accepted and every request answered 401 with no
    # hint why. Fail at startup, like the other misconfigured env vars.
    lines.append("if not API_KEYS:")
    lines.append("    raise RuntimeError(")
    lines.append("        'NOTEBOOK_API_KEY is set but contains no key (empty or only commas/spaces), '")
    lines.append("        'so every request would be rejected with 401; set a secret key or unset the variable.'")
    lines.append("    )")
    lines.append("API_KEY_HEADER_NAME = 'X-API-Key'")
    lines.append(f"DEFAULT_API_KEY = {_generated_app_env_var_default('NOTEBOOK_API_KEY')!r}")
    lines.append("USING_DEFAULT_API_KEY = DEFAULT_API_KEY in API_KEYS")
    lines.append(
        'REQUIRE_CUSTOM_API_KEY = _env_flag('
        '"NOTEBOOK_API_REQUIRE_CUSTOM_KEY", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_REQUIRE_CUSTOM_KEY")}"'
        ')'
    )
    lines.append("if USING_DEFAULT_API_KEY:")
    lines.append("    if REQUIRE_CUSTOM_API_KEY:")
    lines.append("        raise RuntimeError(")
    lines.append("            'NOTEBOOK_API_REQUIRE_CUSTOM_KEY is set but NOTEBOOK_API_KEY is '")
    lines.append("            'unset or still includes the built-in default key; set a secret key.'")
    lines.append("        )")
    lines.append("    _bind_host = os.getenv(\"NOTEBOOK_API_HOST\", \"\").strip().lower()")
    lines.append("    if _bind_host and _bind_host not in ('localhost', '::1', '[::1]') and not _bind_host.startswith('127.') and not _env_flag(\"NOTEBOOK_API_ALLOW_DEFAULT_KEY\", \"false\"):")
    lines.append("        raise RuntimeError(")
    lines.append("            'Refusing to listen on ' + _bind_host + ' with the public default API key. Set a secret '")
    lines.append("            'NOTEBOOK_API_KEY (for example `openssl rand -hex 32`), or set '")
    lines.append("            'NOTEBOOK_API_ALLOW_DEFAULT_KEY=true to knowingly accept the risk.'")
    lines.append("        )")
    lines.append("    import logging as _logging")
    lines.append("    _logging.getLogger('uvicorn.error').warning(")
    lines.append("        'Using the built-in default API key, which is public; set '")
    lines.append("        'NOTEBOOK_API_KEY before exposing this app (or set '")
    lines.append("        'NOTEBOOK_API_REQUIRE_CUSTOM_KEY=true to refuse to start without one).'")
    lines.append("    )")
    lines.append("")
    # Tracked per API key (not globally, and not per-IP): a shared global
    # counter would let one heavy, legitimate key starve every other
    # key's own quota, and this app has no reliable notion of client
    # identity below the API key layer anyway (a proxy/load balancer in
    # front of it can make every request appear to come from the same
    # IP). API_KEYS is a small, fixed set fully known at startup, so
    # _RATE_LIMIT_WINDOWS below never grows past len(API_KEYS) entries --
    # unlike TASKS (which needs its own TTL-based eviction above), a
    # matching eviction scheme isn't needed here.
    lines.append(
        'RATE_LIMIT_PER_MINUTE = _env_number('
        '"NOTEBOOK_API_RATE_LIMIT_PER_MINUTE", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_RATE_LIMIT_PER_MINUTE")}"'
        ')'
    )
    lines.append("RATE_LIMIT_WINDOW_SECONDS = 60")
    lines.append("_RATE_LIMIT_WINDOWS = {}")
    # verify_api_key (below) is a plain synchronous `def`, not `async
    # def` -- FastAPI runs a synchronous dependency in Starlette's own
    # threadpool (run_in_threadpool), not on the single asyncio event
    # loop, so two concurrent requests carrying the *same* API key can
    # genuinely run _enforce_rate_limit on two different worker threads
    # at once. Without a lock, the read-modify-write below
    # (get-then-increment-then-store) is a classic non-atomic
    # check-then-act race: both threads can read the same starting
    # `count`, each increment their own local copy, and whichever writes
    # last simply overwrites the other's update -- a lost update.
    # Confirmed exploitable before this: 20 concurrent requests against a
    # real generated app with RATE_LIMIT_PER_MINUTE=5 all went through
    # (none ever saw the true, already-incremented count), and
    # _RATE_LIMIT_WINDOWS' own final stored count was 1, not 20 -- the
    # exact silent failure of the one control whose entire purpose is
    # enforcing a hard cap, and precisely the scenario (a concurrent
    # burst, whether legitimate traffic or an actual abuse attempt) a
    # rate limiter exists to withstand. A plain threading.Lock (not an
    # asyncio.Lock, which only ever protects against other *coroutines*
    # on the same event loop, not concurrent OS threads) makes the whole
    # read-modify-write atomic across threads.
    lines.append("_RATE_LIMIT_LOCK = threading.Lock()")
    lines.append("")
    lines.append("def _enforce_rate_limit(api_key, response):")
    lines.append("    # RATE_LIMIT_PER_MINUTE <= 0 (the default) means rate")
    lines.append("    # limiting is disabled entirely -- no window is even")
    lines.append("    # tracked, so this is a no-op on the hot path for every")
    lines.append("    # deployment that never opts into it.")
    lines.append("    if RATE_LIMIT_PER_MINUTE <= 0:")
    lines.append("        return")
    lines.append("    now = time.time()")
    lines.append("    with _RATE_LIMIT_LOCK:")
    lines.append(
        "        window_start, count = "
        "_RATE_LIMIT_WINDOWS.get(api_key, (now, 0))"
    )
    lines.append("        # Fixed window, not sliding: once RATE_LIMIT_WINDOW_SECONDS")
    lines.append("        # has elapsed since this key's window opened, it resets to a")
    lines.append("        # fresh window rather than decaying the count gradually --")
    lines.append("        # the same lazy, no-background-thread eviction style")
    lines.append("        # _evict_expired_tasks above already uses for TASKS.")
    lines.append("        if now - window_start >= RATE_LIMIT_WINDOW_SECONDS:")
    lines.append("            window_start, count = now, 0")
    lines.append("        count += 1")
    lines.append("        _RATE_LIMIT_WINDOWS[api_key] = (window_start, count)")
    lines.append("    reset_at = int(window_start + RATE_LIMIT_WINDOW_SECONDS)")
    lines.append("    remaining = max(0, RATE_LIMIT_PER_MINUTE - count)")
    lines.append("    # Set on every rate-limited request, not just a 429 -- the")
    lines.append("    # standard client contract (GitHub/Stripe/...) these three")
    lines.append("    # headers follow lets a well-behaved caller see it's about to")
    lines.append("    # be throttled (a low/zero Remaining) and back off on its own,")
    lines.append("    # rather than the only previous signal being a 429 it's")
    lines.append("    # already received. `response` is the actual Response FastAPI")
    lines.append("    # is about to send back -- injecting it into this dependency")
    lines.append("    # (see verify_api_key below) rather than building a separate")
    lines.append("    # Response of its own is the documented way to mutate headers")
    lines.append("    # on a request that succeeds; it plays no part when this")
    lines.append("    # raises below; instead, the 429 branch attaches the same")
    lines.append("    # three headers directly to the HTTPException itself.")
    lines.append("    response.headers['X-RateLimit-Limit'] = str(RATE_LIMIT_PER_MINUTE)")
    lines.append("    response.headers['X-RateLimit-Remaining'] = str(remaining)")
    lines.append("    response.headers['X-RateLimit-Reset'] = str(reset_at)")
    lines.append("    if count > RATE_LIMIT_PER_MINUTE:")
    lines.append("        retry_after = max(")
    lines.append("            1, int(RATE_LIMIT_WINDOW_SECONDS - (now - window_start))")
    lines.append("        )")
    lines.append("        raise HTTPException(")
    lines.append("            status_code=429,")
    lines.append("            detail=(")
    lines.append("                f'Rate limit exceeded: {RATE_LIMIT_PER_MINUTE} '")
    lines.append("                f'requests per {RATE_LIMIT_WINDOW_SECONDS}s per API key'")
    lines.append("            ),")
    lines.append("            headers={")
    lines.append("                'Retry-After': str(retry_after),")
    lines.append("                'X-RateLimit-Limit': str(RATE_LIMIT_PER_MINUTE),")
    lines.append("                'X-RateLimit-Remaining': '0',")
    lines.append("                'X-RateLimit-Reset': str(reset_at),")
    lines.append("            },")
    lines.append("        )")
    lines.append("")
    lines.append("_TASK_TERMINAL = ('completed', 'failed', 'cancelled')")
    lines.append("_LAST_EVICT = [0.0]")
    # Task retention made visible. A finished task is kept TASK_TTL_SECONDS and then dropped, after which
    # polling it answered 404 -- the same as an id that never existed -- and nothing told the caller when
    # the result would go. Finished tasks now carry `expires_at`, and a task dropped by that sweep answers
    # 410 Gone (the ids of the last 10000 are remembered; an explicit DELETE or a restart is a plain 404).
    lines.append("EXPIRED_TASK_IDS = {}")
    lines.append("_EXPIRED_TASK_IDS_MAX = 10000")
    lines.append("")
    lines.append("def _public_task(task):")
    lines.append("    view = {k: v for k, v in task.items() if k != '_replay'}")
    lines.append("    if view.get('status') in _TASK_TERMINAL and 'finished_at' in view:")
    lines.append("        view['expires_at'] = view['finished_at'] + TASK_TTL_SECONDS")
    lines.append("    return view")
    lines.append("")
    lines.append("def _evict_expired_tasks():")
    lines.append("    # TASKS is an in-memory dict with no automatic eviction anywhere")
    lines.append("    # else in this app -- without this, a long-running deployment")
    lines.append("    # handling steady background-task traffic accumulates one entry")
    lines.append("    # per call forever, growing memory usage without bound. Called")
    lines.append("    # opportunistically on every new task's creation (lazy expiry)")
    lines.append("    # rather than a periodic background loop, so it needs no extra")
    lines.append("    # scheduler/thread and behaves the same whether or not anything")
    lines.append("    # ever polls /tasks.")
    lines.append("    #")
    lines.append("    # A task still 'processing' is never evicted here, no matter how")
    lines.append("    # old its created_at is. TASK_TTL_SECONDS bounds how long a")
    lines.append("    # *finished* task's own result lingers in memory -- it was never")
    lines.append("    # meant to be a deadline on how long the underlying notebook")
    lines.append("    # function itself is allowed to run. Confirmed exploitable before")
    lines.append("    # this: a background task (train/process/generate/embed/scrape --")
    lines.append("    # routinely slow, long-running work by design) that took longer")
    lines.append("    # than TASK_TTL_SECONDS to finish had its own TASKS entry evicted")
    lines.append("    # by this exact sweep while still running, out from under it --")
    lines.append("    # so _run_background_task's own eventual")
    lines.append("    # TASKS[task_id][\"status\"] = ... write (see below) raised a bare")
    lines.append("    # KeyError, an unhandled exception in a fire-and-forget asyncio")
    lines.append("    # task that's silently swallowed (logged, at best, as an opaque")
    lines.append("    # 'Task exception was never retrieved'). The task's real result")
    lines.append("    # (or error) was lost forever, and a caller polling GET")
    lines.append("    # /tasks/{task_id} for it saw a plain 404 instead -- indistinguishable")
    lines.append("    # from a task_id that never existed at all.")
    lines.append("    now = time.time()")
    # list(...) snapshot -- not a live iteration. Both call sites below
    # run under _TASKS_ADMISSION_LOCK, but that lock only ever serializes
    # against *each other* -- it does nothing to stop a completely
    # unrelated concurrent mutation elsewhere (DELETE /tasks/{task_id},
    # /tasks/cleanup, /tasks/reset, or _run_background_task's own
    # completion write, none of which take this lock) from changing
    # TASKS' own size while this list comprehension is mid-iteration. See
    # list_tasks' own "tasks_snapshot" comment above for the identical
    # "RuntimeError: dictionary changed size during iteration" this
    # guards against.
    lines.append("    expired_ids = [")
    lines.append("        task_id")
    lines.append("        for task_id, task in list(TASKS.items())")
    lines.append("        if task.get('status') in _TASK_TERMINAL")
    # The TTL runs from when the task finished, not from when it was
    # submitted: a task that ran longer than the TTL was otherwise evictable
    # the instant it completed, before its caller could poll the result.
    lines.append(
        "        and now - task.get('finished_at', task.get('created_at', now))"
        " > TASK_TTL_SECONDS"
    )
    lines.append("    ]")
    lines.append("    for task_id in expired_ids:")
    lines.append("        if TASKS.pop(task_id, None) is not None:")
    lines.append("            EXPIRED_TASK_IDS[task_id] = now")
    lines.append("    while len(EXPIRED_TASK_IDS) > _EXPIRED_TASK_IDS_MAX:")
    lines.append("        EXPIRED_TASK_IDS.pop(next(iter(EXPIRED_TASK_IDS)), None)")
    # Every IDEMPOTENCY_KEYS entry exists solely to point back at a live
    # TASKS entry (see submit_task's own idempotency_key handling below)
    # -- once that entry is gone, whether just evicted above or removed
    # some other way entirely (DELETE /tasks/{task_id}, /tasks/cleanup,
    # /tasks/reset), the mapping is dead weight that would otherwise
    # accumulate in memory for as long as this process runs, since
    # nothing else here ever prunes it.
    lines.append("    stale_idempotency_keys = [")
    lines.append("        key for key, task_id in IDEMPOTENCY_KEYS.items()")
    lines.append("        if task_id not in TASKS")
    lines.append("    ]")
    lines.append("    for key in stale_idempotency_keys:")
    lines.append("        IDEMPOTENCY_KEYS.pop(key, None)")
    lines.append("        IDEMPOTENCY_FINGERPRINTS.pop(key, None)")
    lines.append("")
    lines.append("def _evict_expired_tasks_throttled():")
    lines.append("    # Read endpoints must never serve an expired result, but polling should not")
    lines.append("    # rescan the registry on every call: at most once a second.")
    lines.append("    now = time.monotonic()")
    lines.append("    if now - _LAST_EVICT[0] >= 1.0:")
    lines.append("        _LAST_EVICT[0] = now")
    lines.append("        _evict_expired_tasks()")
    lines.append("")
    lines.append("async def _evict_loop():")
    lines.append("    # Runs on the app's event loop for the life of the app (started and cancelled")
    lines.append("    # by the lifespan), so expired results are dropped even with no traffic.")
    lines.append("    interval = max(1.0, min(60.0, TASK_TTL_SECONDS / 4))")
    lines.append("    while True:")
    lines.append("        await anyio.sleep(interval)")
    lines.append("        try:")
    lines.append("            _evict_expired_tasks()")
    lines.append("        except Exception as _evict_error:")
    lines.append("            _LOG.error('task eviction failed: %s', _evict_error)")
    lines.append("")
    # Per-endpoint quota from a "# notebook-to-api: rate-limit N"
    # directive: N calls per 60s per API key, on top of (never instead
    # of) the global RATE_LIMIT_PER_MINUTE above -- so one expensive
    # endpoint can be throttled without starving every cheap one.
    lines.append("_ENDPOINT_RATE_LIMIT_WINDOWS = {}")
    # 429s from those directives, by endpoint -- reported by GET /metrics
    # and /metrics/prometheus so an operator can see which quota bites.
    lines.append("_ENDPOINT_RATE_LIMITED = {}")
    lines.append("")
    lines.append("def _enforce_endpoint_rate_limit(path, api_key, limit, response=None):")
    lines.append("    now = time.time()")
    lines.append("    with _RATE_LIMIT_LOCK:")
    lines.append("        window_start, count = _ENDPOINT_RATE_LIMIT_WINDOWS.get((path, api_key), (now, 0))")
    lines.append("        if now - window_start >= 60:")
    lines.append("            window_start, count = now, 0")
    lines.append("        count += 1")
    lines.append("        _ENDPOINT_RATE_LIMIT_WINDOWS[(path, api_key)] = (window_start, count)")
    lines.append("        if count > limit:")
    lines.append("            _ENDPOINT_RATE_LIMITED[path] = _ENDPOINT_RATE_LIMITED.get(path, 0) + 1")
    lines.append("    reset_at = int(window_start + 60)")
    # X-Endpoint-RateLimit-* on every allowed call: X-RateLimit-* already
    # carries the *global* quota, so this endpoint's own tighter one needs
    # distinct names -- otherwise a client only learns it at the 429.
    lines.append("    if response is not None and count <= limit:")
    lines.append("        response.headers['X-Endpoint-RateLimit-Limit'] = str(limit)")
    lines.append("        response.headers['X-Endpoint-RateLimit-Remaining'] = str(limit - count)")
    lines.append("        response.headers['X-Endpoint-RateLimit-Reset'] = str(reset_at)")
    lines.append("    if count > limit:")
    lines.append("        raise HTTPException(")
    lines.append("            status_code=429,")
    lines.append("            detail=f'Rate limit exceeded for {path}: {limit} requests per 60s per API key',")
    lines.append("            headers={")
    lines.append("                'Retry-After': str(max(1, reset_at - int(now))),")
    lines.append("                'X-RateLimit-Limit': str(limit),")
    lines.append("                'X-RateLimit-Remaining': '0',")
    lines.append("                'X-RateLimit-Reset': str(reset_at),")
    lines.append("            },")
    lines.append("        )")
    lines.append("")
    # Response cache for "# notebook-to-api: cache N" endpoints: keyed by
    # (path, canonical JSON of the validated request body), each entry
    # expiring N seconds after it was stored. Bounded per process by
    # _RESPONSE_CACHE_MAX_ENTRIES (oldest insertion evicted first) so a
    # caller cycling through unique inputs can't grow it without limit.
    # _json_safe: plain-data normalization applied to every notebook
    # function's return value *before* jsonable_encoder. jsonable_encoder
    # alone doesn't handle what a data notebook returns all the time: a
    # numpy scalar/array or a DataFrame holding numpy ints raises
    # "TypeError: 'numpy.int64' object is not iterable", and a float NaN/inf
    # (a mean over an empty column, a failed division) passes it and then
    # crashes response serialization with an opaque "Internal Server Error".
    # Duck-typed (no numpy/pandas import), so a notebook without either pays
    # nothing. NaN/inf become null, the usual JSON convention.
    # _coerce_array_like: rebuilds the numpy array / DataFrame / Series a
    # notebook function annotated as one, from the plain JSON the request
    # model accepts (see _array_like_kind). A value that can't be turned
    # into one is a caller error, reported as 422 instead of a 500.
    lines.append("def _coerce_binary(value, kind):")
    lines.append("    if value is None:")
    lines.append("        return None")
    # A non-string value is the parameter's own default (b'...', a buffer).
    lines.append("    if not isinstance(value, str):")
    lines.append("        if kind == 'bytesio' and isinstance(value, (bytes, bytearray)):")
    lines.append("            import io as _io")
    lines.append("            return _io.BytesIO(bytes(value))")
    lines.append("        return value")
    lines.append("    if value.startswith('data:') and ';base64,' in value[:200]:")
    lines.append("        import base64 as _base64")
    lines.append("        import binascii as _binascii")
    lines.append("        try:")
    lines.append("            raw = _base64.b64decode(value.split(';base64,', 1)[1], validate=True)")
    lines.append("        except (_binascii.Error, ValueError) as e:")
    lines.append("            raise HTTPException(status_code=422, detail=f'Invalid base64 data URI: {e}')")
    lines.append("    else:")
    lines.append("        # The contract is base64: text is never silently reinterpreted as binary.")
    lines.append("        import base64 as _base64")
    lines.append("        import binascii as _binascii")
    lines.append("        try:")
    lines.append("            raw = _base64.b64decode(value, validate=True)")
    lines.append("        except (_binascii.Error, ValueError):")
    lines.append("            raise HTTPException(status_code=422, detail='Binary parameters must be base64-encoded strings (or data: URIs)')")
    lines.append("    if kind == 'bytesio':")
    lines.append("        import io as _io")
    lines.append("        return _io.BytesIO(raw)")
    lines.append("    return raw")
    lines.append("")
    # Bytes inside a request model (a pydantic model, a dataclass, a list of them): pydantic takes the JSON string
    # as the UTF-8 of its text, so a base64 or data: URI value arrived still encoded while the same value as a
    # top-level parameter was decoded. Each bytes field is decoded here the way _coerce_binary decodes a parameter;
    # text that is neither stays as it was sent (older clients sent raw text), and a model that already reads
    # base64 itself (val_json_bytes='base64') is left alone, so nothing is decoded twice.
    lines.append("def _decode_b64_bytes(raw):")
    lines.append("    import base64 as _base64, binascii as _binascii")
    lines.append("    try:")
    lines.append("        text = bytes(raw).decode('ascii')")
    lines.append("    except UnicodeDecodeError:")
    lines.append("        return raw")
    lines.append("    if text.startswith('data:') and ';base64,' in text[:200]:")
    lines.append("        text = text.split(';base64,', 1)[1]")
    lines.append("    elif not text or len(text) % 4:")
    lines.append("        return raw")
    lines.append("    try:")
    lines.append("        decoded = _base64.b64decode(text, validate=True)")
    lines.append("    except (_binascii.Error, ValueError):")
    lines.append("        return raw")
    lines.append("    return bytearray(decoded) if isinstance(raw, bytearray) else decoded")
    lines.append("")
    lines.append("def _decode_binary_field(value, hint, _depth=0):")
    lines.append("    import typing as _t")
    lines.append("    if _depth > 32 or value is None:")
    lines.append("        return value")
    lines.append("    origin, args = _t.get_origin(hint), _t.get_args(hint)")
    lines.append("    if origin is _t.Annotated:")
    lines.append("        return _decode_binary_field(value, args[0], _depth + 1)")
    lines.append("    if hint in (bytes, bytearray) or (args and isinstance(value, (bytes, bytearray)) and any(a in (bytes, bytearray) for a in args)):")
    lines.append("        return _decode_b64_bytes(value) if isinstance(value, (bytes, bytearray)) else value")
    lines.append("    if origin in (list, set, frozenset, tuple) and isinstance(value, (list, set, frozenset, tuple)) and args:")
    lines.append("        if origin is tuple and not (len(args) == 2 and args[1] is Ellipsis):")
    lines.append("            items = [_decode_binary_field(v, a, _depth + 1) for v, a in zip(value, args)] + list(value)[len(args):]")
    lines.append("        else:")
    lines.append("            items = [_decode_binary_field(v, args[0], _depth + 1) for v in value]")
    lines.append("        return value if all(a is b for a, b in zip(items, value)) else type(value)(items)")
    lines.append("    if origin is dict and isinstance(value, dict) and len(args) == 2:")
    lines.append("        items = {k: _decode_binary_field(v, args[1], _depth + 1) for k, v in value.items()}")
    lines.append("        return value if all(items[k] is value[k] for k in value) else items")
    lines.append("    return _decode_nested_binary(value, _depth + 1)")
    lines.append("")
    lines.append("def _decode_nested_binary(value, _depth=0):")
    lines.append("    import dataclasses as _dc, typing as _t")
    lines.append("    if _depth > 32 or value is None or isinstance(value, (str, bytes, bytearray, int, float, bool)):")
    lines.append("        return value")
    lines.append("    if isinstance(value, (list, tuple, set, frozenset)):")
    lines.append("        items = [_decode_nested_binary(v, _depth + 1) for v in value]")
    lines.append("        return value if all(a is b for a, b in zip(items, value)) else type(value)(items)")
    lines.append("    if isinstance(value, dict):")
    lines.append("        for key, item in list(value.items()):")
    lines.append("            value[key] = _decode_nested_binary(item, _depth + 1)")
    lines.append("        return value")
    lines.append("    cls = type(value)")
    lines.append("    is_model = isinstance(getattr(cls, 'model_fields', None), dict) and hasattr(value, 'model_dump')")
    lines.append("    if not (is_model or (_dc.is_dataclass(value) and not isinstance(value, type))):")
    lines.append("        return value")
    lines.append("    if is_model and (getattr(cls, 'model_config', None) or {}).get('val_json_bytes') == 'base64':")
    lines.append("        return value")
    lines.append("    try:")
    lines.append("        hints = _t.get_type_hints(cls, include_extras=True)")
    lines.append("    except Exception:")
    lines.append("        return value")
    lines.append("    names = list(cls.model_fields) if is_model else [f.name for f in _dc.fields(value)]")
    lines.append("    for name in names:")
    lines.append("        if name in hints and hasattr(value, name):")
    lines.append("            old = getattr(value, name)")
    lines.append("            new = _decode_binary_field(old, hints[name], _depth + 1)")
    lines.append("            if new is not old:")
    lines.append("                object.__setattr__(value, name, new)  # the request's own fresh object, frozen or not")
    lines.append("    return value")
    lines.append("")
    lines.append("def _coerce_array_like_items(value, container, kind):")
    lines.append("    if value is None:")
    lines.append("        return None")
    lines.append("    if container == 'dict':")
    lines.append("        return {k: _coerce_array_like(v, kind) for k, v in value.items()}")
    lines.append("    return [_coerce_array_like(v, kind) for v in value]")
    lines.append("")
    lines.append("def _coerce_array_like(value, kind):")
    lines.append("    if value is None:")
    lines.append("        return None")
    lines.append("    try:")
    lines.append("        if kind == 'ndarray':")
    lines.append("            import numpy")
    lines.append("            return numpy.asarray(value)")
    lines.append("        import pandas")
    lines.append("        if kind == 'dataframe':")
    lines.append("            return pandas.DataFrame(value)")
    lines.append("        return pandas.Series(value)")
    lines.append("    except Exception as e:")
    lines.append("        raise HTTPException(")
    lines.append("            status_code=422,")
    lines.append("            detail=f'Could not build a {kind} from the request value: {e}',")
    lines.append("        )")
    lines.append("")
    # _bytes_json: a function returning bytes -- an image from a BytesIO
    # buffer, a PDF, a pickled model -- was a 500 unless the bytes happened to
    # be valid UTF-8, and a BytesIO *object* came back as a silent `{}`. Text
    # bytes stay text (as before); binary becomes a base64 data URI whose
    # MIME type is sniffed from the common magic numbers.
    lines.append("def _bytes_json(value):")
    lines.append("    raw = bytes(value)")
    lines.append("    try:")
    lines.append("        return raw.decode('utf-8')")
    lines.append("    except UnicodeDecodeError:")
    lines.append("        pass")
    lines.append("    import base64 as _base64")
    lines.append("    mime = 'application/octet-stream'")
    lines.append("    for magic, name in (")
    lines.append("        (b'\\x89PNG\\r\\n\\x1a\\n', 'image/png'), (b'\\xff\\xd8\\xff', 'image/jpeg'),")
    lines.append("        (b'GIF8', 'image/gif'), (b'%PDF-', 'application/pdf'), (b'PK\\x03\\x04', 'application/zip'),")
    lines.append("    ):")
    lines.append("        if raw.startswith(magic):")
    lines.append("            mime = name")
    lines.append("            break")
    lines.append("    return 'data:' + mime + ';base64,' + _base64.b64encode(raw).decode('ascii')")
    lines.append("")
    lines.append("def _png_data_uri(write, close=None):")
    lines.append("    import base64 as _base64")
    lines.append("    import io as _io")
    lines.append("    buffer = _io.BytesIO()")
    lines.append("    try:")
    lines.append("        write(buffer, format='png', bbox_inches='tight')")
    lines.append("    finally:")
    lines.append("        if close is not None:")
    lines.append("            try:")
    lines.append("                import matplotlib.pyplot as _plt")
    lines.append("                _plt.close(close)")
    lines.append("            except Exception:")
    lines.append("                pass")
    lines.append("    return 'data:image/png;base64,' + _base64.b64encode(buffer.getvalue()).decode('ascii')")
    lines.append("")
    # Types jsonable_encoder already has a dedicated encoder for (datetime,
    # Decimal, UUID, Path, ...). Some carry a __dict__ -- pandas' Timestamp
    # is a datetime subclass that does -- and must not be flattened into
    # their attributes by the plain-object branch of _json_safe below.
    lines.append("from fastapi.encoders import encoders_by_class_tuples as _encoders_by_class_tuples")
    lines.append(
        "_ENCODER_HANDLED_TYPES = tuple(c for classes in "
        "_encoders_by_class_tuples.values() for c in classes)"
    )
    lines.append("")
    # _frame_records: to_dict(orient='records') drops the index, so a
    # groupby/agg, pivot_table, value_counts().to_frame() or set_index result
    # -- whose index *is* the answer (the group keys, the dates) -- came back
    # as rows with the keys silently missing. A named index, a MultiIndex,
    # or non-integer labels become ordinary leading columns; a plain
    # unnamed integer index (a fresh or filtered frame) is still dropped, as
    # before. An index name clashing with a column keeps the old output.
    # Duplicate column names (a concat/merge result) collapsed to one key per
    # row, keeping only the last column's values: a second "a" column is
    # renamed "a.1" (pandas' own read_csv convention) so no data is lost.
    lines.append("def _frame_records(frame):")
    lines.append("    if not frame.columns.is_unique:")
    lines.append("        seen = {}")
    lines.append("        names = []")
    lines.append("        for name in frame.columns:")
    lines.append("            count = seen.get(name, 0)")
    lines.append("            seen[name] = count + 1")
    lines.append("            names.append(name if count == 0 else f'{name}.{count}')")
    lines.append("        frame = frame.copy()")
    lines.append("        frame.columns = names")
    lines.append("    index = frame.index")
    lines.append("    named = any(name is not None for name in getattr(index, 'names', [index.name]))")
    lines.append("    if named or getattr(index, 'nlevels', 1) > 1 or getattr(index, 'inferred_type', 'integer') != 'integer':")
    lines.append("        try:")
    lines.append("            frame = frame.reset_index()")
    lines.append("        except ValueError:")
    lines.append("            pass")
    lines.append("    return frame.to_dict(orient='records')")
    lines.append("")
    # A str holding a lone surrogate (os.listdir of a non-UTF-8 filename,
    # bytes decoded with errors='surrogateescape') passes json.dumps(), but
    # the response body's UTF-8 encoding then fails *after* the endpoint's own
    # error handling -- a bare plain-text "Internal Server Error". Each lone
    # surrogate becomes U+FFFD instead.
    lines.append("def _utf8_safe(text):")
    lines.append("    try:")
    lines.append("        text.encode('utf-8')")
    lines.append("        return text")
    lines.append("    except UnicodeEncodeError:")
    lines.append("        return ''.join('\\ufffd' if '\\ud800' <= c <= '\\udfff' else c for c in text)")
    lines.append("")
    # _default_kwargs: a non-literal default built by a call (`cfg: Settings =
    # Settings()`, `Plain()`) is created once at import, and Pydantic only
    # copies *unhashable* defaults per request -- so a plain class instance
    # was shared, and mutated, across requests (one caller's appended item
    # showed up in the next caller's result). Mutable, copyable instances
    # get a per-request deep copy; scalars, dates, enums and anything that
    # can't be copied keep the plain default (and its OpenAPI default).
    # _function_default: the default the notebook's own `def` bound for a
    # parameter, read off the function; `fallback` re-evaluates the source
    # expression only when the signature can't be read.
    # A function whose `def` only runs in the isolated child has a default the
    # server must not compute: the field is optional and the child fills it in.
    lines.append("def _function_default(func, name, fallback):")
    lines.append("    if getattr(func, '_nb_confined_stub', False):")
    lines.append("        return _CONFINED_DEFAULT")
    lines.append("    try:")
    lines.append("        default = inspect.signature(func).parameters[name].default")
    lines.append("    except (TypeError, ValueError, KeyError):")
    lines.append("        return fallback()")
    lines.append("    if default is inspect.Parameter.empty:")
    lines.append("        return fallback()")
    lines.append("    unwrap = getattr(default, 'get_default', None)  # `n = Field(LIMIT, ge=1)`")
    lines.append("    return unwrap(call_default_factory=True) if type(default).__name__ == 'FieldInfo' and unwrap else default")
    lines.append("")
    lines.append("def _plain_default(value):")
    lines.append("    return {'default_factory': lambda: value} if value is _CONFINED_DEFAULT else {'default': value}")
    lines.append("")
    lines.append("def _default_kwargs(value):")
    lines.append("    if value is _CONFINED_DEFAULT:")
    lines.append("        return _plain_default(value)")
    lines.append("    import copy as _copy, enum as _enum")
    lines.append("    try:")
    lines.append("        hash(value)")
    lines.append("    except TypeError:")
    lines.append("        return {'default': value}")
    lines.append("    cls = type(value)")
    lines.append(
        "    if value is None or cls.__module__ in ('builtins', 'datetime', 'decimal', "
        "'uuid', 'pathlib', 'enum', 'fractions') or isinstance(value, _enum.Enum) "
        "or any(c.__module__ == 'numpy' and c.__name__ == 'generic' for c in cls.__mro__):"
    )
    lines.append("        return {'default': value}")
    lines.append("    try:")
    lines.append("        _copy.deepcopy(value)")
    lines.append("    except Exception:")
    lines.append("        return {'default': value}")
    lines.append("    return {'default_factory': lambda: _copy.deepcopy(value)}")
    lines.append("")
    # NOTEBOOK_API_NON_FINITE: JSON cannot hold NaN/Infinity, so a result containing one was
    # always sent as null (silent data loss). null stays the default; string and strict are opt-in.
    lines.append("class _NonFiniteResult(ValueError):")
    lines.append("    pass")
    lines.append("")
    lines.append("def _non_finite(label):")
    lines.append("    if NON_FINITE_MODE == 'string':")
    lines.append("        return label")
    lines.append("    if NON_FINITE_MODE == 'strict':")
    lines.append("        raise _NonFiniteResult(")
    lines.append("            f'the result contains a non-finite number ({label}), which JSON cannot represent; '")
    lines.append("            'NOTEBOOK_API_NON_FINITE=strict refuses to send it as null. Return a finite value, or set '")
    lines.append("            'NOTEBOOK_API_NON_FINITE=null (default) or string.')")
    lines.append("    return None")
    lines.append("")
    # JSON object keys are strings. int, float, bool and None are spelled the way json.dumps spells them ({True: 1} is
    # {"true": 1}), here rather than at the final encoding, so an isolated call (whose result crosses a process
    # boundary as strict JSON) and an in-process one answer alike.
    lines.append("def _json_key(key):")
    lines.append("    import enum as _enum")
    lines.append("    if isinstance(key, str):")
    lines.append("        return _utf8_safe(key)")
    lines.append("    if key is None or key is True or key is False:")
    lines.append("        return {None: 'null', True: 'true', False: 'false'}[key]")
    lines.append("    if isinstance(key, int):")
    lines.append("        return int.__repr__(key)")
    lines.append("    if isinstance(key, float):")
    lines.append("        return {'nan': 'NaN', 'inf': 'Infinity', '-inf': '-Infinity'}.get(float.__repr__(key), float.__repr__(key))")
    lines.append("    if hasattr(key, 'isoformat') and not hasattr(key, 'freqstr'):")
    lines.append("        return key.isoformat()")
    lines.append("    if isinstance(key, _enum.Enum) and isinstance(key.value, (str, int, float)):")
    lines.append("        return str(key.value)")
    lines.append("    return str(key)")
    lines.append("")
    lines.append("def _json_object(entries):")
    lines.append("    result, origin = {}, {}")
    lines.append("    for name, key, value in entries:")
    lines.append("        if name in result:")
    lines.append("            raise ValueError(f'the result has two dictionary keys, {origin[name]!r} and {key!r}, that are both '")
    lines.append("                             f'{name!r} in JSON; one value would replace the other. Make the keys distinct as text.')")
    lines.append("        result[name], origin[name] = value, key")
    lines.append("    return result")
    lines.append("")
    lines.append("def _json_safe(value, _depth=0):")
    lines.append("    if _depth > 50:")
    lines.append("        return value")
    lines.append("    if isinstance(value, str):")
    lines.append("        return _utf8_safe(value)")
    # Plain None/bool/int need no conversion. Without this early return each
    # element of a large list walked every isinstance/dtype check below: a
    # 1,000,000-int result spent ~3s in this function alone.
    lines.append("    if value is None or type(value) in (bool, int):")
    lines.append("        return value")
    # datetime64 finer than microseconds (ns is numpy's default for a pandas
    # `.values`) converts through tolist() into bare integer nanoseconds,
    # while coarser units came back as ISO dates: a time column silently turned
    # into 1577836800000000000. Convert to microseconds when that is exact, else
    # spell the full-precision ISO string.
    lines.append("    if getattr(getattr(value, 'dtype', None), 'kind', None) == 'M' and hasattr(value, 'tolist'):")
    lines.append("        import numpy as _np")
    # A tz-aware pandas Series/Index has a DatetimeTZDtype (kind 'M' too),
    # which datetime_data() rejects: it falls through to to_dict()/tolist().
    lines.append(
        "        if isinstance(value.dtype, _np.dtype) "
        "and _np.datetime_data(value.dtype)[0] in ('ns', 'ps', 'fs', 'as'):"
    )
    lines.append("            _us = value.astype('datetime64[us]')")
    lines.append("            if bool((_np.isnat(value) | (_us.astype(value.dtype) == value)).all()):")
    lines.append("                value = _us")
    lines.append("            else:")
    lines.append("                def _iso(item):")
    lines.append("                    if isinstance(item, list):")
    lines.append("                        return [_iso(sub) for sub in item]")
    lines.append("                    return None if item == 'NaT' else str(item)")
    lines.append("                _text = _np.datetime_as_string(value)")
    lines.append("                return _iso(_text.tolist() if hasattr(_text, 'tolist') else _text)")
    # A numpy structured array (or one of its records) converts through
    # tolist() into bare tuples, silently dropping every field name; keep them.
    lines.append("    _field_names = getattr(getattr(value, 'dtype', None), 'names', None)")
    lines.append("    if _field_names and hasattr(value, 'tolist'):")
    lines.append("        def _named(item):")
    lines.append("            if isinstance(item, tuple):")
    lines.append("                return dict(zip(_field_names, item))")
    lines.append("            if isinstance(item, list):")
    lines.append("                return [_named(sub) for sub in item]")
    lines.append("            return item")
    lines.append("        return _json_safe(_named(value.tolist()), _depth + 1)")
    # pandas' missing-value singletons (pd.NA, pd.NaT): jsonable_encoder
    # turned pd.NA into a junk {"__module__": "pandas"} object and pd.NaT
    # into the string "NaT". Matched by type name, so no pandas import.
    lines.append("    if type(value).__name__ in ('NAType', 'NaTType'):")
    lines.append("        return None")
    # A plot or image is what a visual notebook function naturally returns --
    # a matplotlib Figure/Axes (`fig`, `ax`, `df.plot()`) or a PIL image --
    # and none of them is JSON: each was a 500 "not JSON-serializable".
    # Rendered to a PNG data URI instead. A matplotlib figure is also closed
    # afterwards: pyplot keeps every figure alive until told otherwise, so a
    # server answering plot requests would otherwise leak one per call.
    lines.append("    if hasattr(value, 'savefig') and hasattr(value, 'axes'):")
    lines.append("        return _png_data_uri(value.savefig, close=value)")
    lines.append("    if hasattr(value, 'get_figure') and hasattr(value, 'plot'):")
    lines.append("        figure = value.get_figure()")
    lines.append("        return _png_data_uri(figure.savefig, close=figure)")
    lines.append(
        "    if hasattr(value, 'save') and hasattr(value, 'mode') "
        "and hasattr(value, 'size'):"
    )
    lines.append("        return _png_data_uri(lambda buf, **kw: value.save(buf, format='PNG'))")
    # pandas Period (`pd.Period('2024-01')`, a PeriodIndex's items) came back
    # as a silent `{}`, and Interval -- what every `pd.cut` bin is -- was a
    # 500 "not iterable". A Period becomes its string form ('2024-01'); an
    # Interval becomes {left, right, closed}.
    lines.append("    if type(value).__name__ == 'Period' and hasattr(value, 'freqstr') and hasattr(value, 'start_time'):")
    lines.append("        return str(value)")
    lines.append(
        "    if type(value).__name__ == 'Interval' and hasattr(value, 'left') "
        "and hasattr(value, 'right') and hasattr(value, 'closed'):"
    )
    lines.append(
        "        return {'left': _json_safe(value.left, _depth + 1), "
        "'right': _json_safe(value.right, _depth + 1), 'closed': value.closed}"
    )
    # A timezone object (datetime.timezone.utc, zoneinfo.ZoneInfo("Europe/Paris"))
    # was a 500 "not JSON-serializable"; it becomes its name ("UTC", "Europe/Paris").
    lines.append("    import datetime as _dt")
    lines.append("    if isinstance(value, _dt.tzinfo):")
    lines.append("        return str(value)")
    lines.append("    if isinstance(value, (bytes, bytearray, memoryview)):")
    lines.append("        return _bytes_json(value)")
    lines.append("    if hasattr(value, 'getvalue') and hasattr(value, 'seek') and hasattr(value, 'read'):")
    lines.append("        try:")
    lines.append("            return _bytes_json(value.getvalue()) if isinstance(value.getvalue(), (bytes, bytearray)) else value.getvalue()")
    lines.append("        except Exception:")
    lines.append("            return value")
    # An open file (open('out.csv'), a TemporaryFile) is not JSON-serializable
    # and fell through to a silent `{}` -- the caller got neither the content
    # nor an error, while the server-side path stayed unusable to it. Its
    # content is returned instead (text as a string, binary as a data URI),
    # read from the start and closed; a file that is closed or not readable
    # is left to the generic handling below.
    lines.append("    import io as _io")
    lines.append("    if isinstance(value, _io.IOBase) and not value.closed and value.readable():")
    lines.append("        try:")
    lines.append("            if value.seekable():")
    lines.append("                value.seek(0)")
    lines.append("            content = value.read()")
    lines.append("            value.close()")
    lines.append("            return _bytes_json(content) if isinstance(content, (bytes, bytearray)) else content")
    lines.append("        except Exception:")
    lines.append("            return value")
    lines.append("    if isinstance(value, range):")
    lines.append("        return [_json_safe(v, _depth + 1) for v in value]")
    # complex (an FFT bin, a polynomial root; numpy's complex128 subclasses
    # it, and a complex array's tolist() yields it) and fractions.Fraction
    # were a 500 "not JSON-serializable". A complex becomes {real, imag} --
    # each part NaN/inf-cleaned below -- and a Fraction its float value.
    lines.append("    if isinstance(value, complex):")
    lines.append(
        "        return {'real': _json_safe(value.real, _depth + 1), "
        "'imag': _json_safe(value.imag, _depth + 1)}"
    )
    lines.append("    if type(value).__name__ == 'Fraction' and hasattr(value, 'limit_denominator'):")
    lines.append("        return float(value)")
    lines.append("    if isinstance(value, float):")
    lines.append(
        "        if value == value and value not in (float('inf'), float('-inf')):"
    )
    lines.append("            return value")
    lines.append("        return _non_finite('NaN' if value != value else 'Infinity' if value > 0 else '-Infinity')")
    # Decimal('NaN') / Decimal('Infinity'): jsonable_encoder turns them into
    # float nan/inf *after* this function ran, which then breaks serialization.
    lines.append(
        "    if hasattr(value, 'is_nan') and hasattr(value, 'is_infinite') "
        "and (value.is_nan() or value.is_infinite()):"
    )
    lines.append("        return _non_finite('NaN' if value.is_nan() else 'Infinity' if value > 0 else '-Infinity')")
    # A Decimal that a float cannot hold exactly (money with many digits, a
    # 30-digit scientific value) was silently rounded by jsonable_encoder's
    # float(): Decimal('12345678901234567890.123456789') came back as
    # 1.2345678901234567e+19. Such values are sent as strings, the same
    # lossless form pydantic uses; Decimals that round-trip through a float
    # (19.99, 3, 0.1) keep their numeric form, so existing clients are
    # unaffected.
    lines.append("    if type(value).__name__ == 'Decimal' and hasattr(value, 'as_tuple'):")
    lines.append("        try:")
    lines.append("            if DECIMAL_AS_STRING or type(value)(repr(float(value))) != value:")
    lines.append("                return str(value)")
    lines.append("        except Exception:")
    lines.append("            return str(value)")
    lines.append("    if isinstance(value, dict):")
    # JSON object keys must be strings: a tuple/other key (a groupby on two
    # columns, a Counter of pairs) made json.dumps fail -- or, before that,
    # "unhashable type" in the encoder. Scalars JSON already accepts stay as
    # they are; anything else is stringified.
    # A datetime/Timestamp key (a time-indexed Series' to_dict()) is written
    # in ISO format, matching how the same value is encoded as a *value*,
    # instead of str()'s '2024-01-01 00:00:00'; a Period key as its string.
    # An Enum key is written as its value ({Color.RED: 1} -> {"red": 1}),
    # matching how the same member is encoded as a *value*, instead of the
    # 'Color.RED' that str() gives.
    lines.append("        import enum as _enum")
    lines.append("        return _json_object(((_json_key(k), k, _json_safe(v, _depth + 1)) for k, v in value.items()))")
    # A namedtuple / typing.NamedTuple (a notebook's `Stats(mean, std)`,
    # scipy's TtestResult, sklearn's Bunch-like tuples) is a tuple, so it
    # came back as a bare list with every field name lost. It becomes an
    # object keyed by its fields instead.
    lines.append("    if isinstance(value, tuple) and isinstance(getattr(type(value), '_fields', None), tuple):")
    lines.append("        return {name: _json_safe(v, _depth + 1) for name, v in zip(type(value)._fields, value)}")
    lines.append("    if isinstance(value, (list, tuple, set, frozenset)):")
    lines.append("        return [_json_safe(v, _depth + 1) for v in value]")
    # Lazy iterables: map/filter/zip/enumerate, dict views, itertools objects
    # and generators (a function using `yield`). The first ones were a 500
    # "vars() argument must have __dict__"; a generator got past the encoder
    # but skipped this normalization, so NaN/bytes inside it still crashed.
    # Materialized as a list. File-like objects (which also iterate) are left
    # alone so a returned handle isn't silently read.
    lines.append("    if isinstance(value, (type({}.keys()), type({}.values()), type({}.items()))) or (")
    lines.append("        hasattr(value, '__next__') and hasattr(value, '__iter__') and not hasattr(value, 'read')")
    lines.append("    ):")
    lines.append("        return [_json_safe(v, _depth + 1) for v in value]")
    lines.append("    if hasattr(value, 'to_dict') and hasattr(value, 'columns'):")
    lines.append("        return _json_safe(_frame_records(value), _depth + 1)")
    lines.append("    if hasattr(value, 'to_dict') and hasattr(value, 'index'):")
    lines.append("        return _json_safe(value.to_dict(), _depth + 1)")
    lines.append("    if hasattr(value, 'tolist'):")
    lines.append("        return _json_safe(value.tolist(), _depth + 1)")
    # Dataclass and plain-object instances: jsonable_encoder serializes them
    # field by field (asdict / vars()) but *after* this function ran, so a
    # field holding bytes, a complex, a numpy value or a generator still made
    # the whole response a 500. Their fields are normalized here the same
    # way, producing the same {field: value} object the encoder would have.
    # Pydantic models and Enum members (which also carry a __dict__) are left
    # to the encoder, which already handles them.
    # Standard-library values the encoder mangled: a non-dict Mapping
    # (ChainMap, UserDict, MappingProxyType) came back as its internals
    # ({"maps": ...} / {"data": ...}) and a UserList as {"data": [...]}; a
    # returned exception (a notebook's "report the failure" value) as a
    # silent `{}`; and re.Match / slice were a 500. Each now has the plain
    # JSON shape a caller would expect.
    lines.append("    import collections.abc as _abc")
    lines.append("    if isinstance(value, _abc.Mapping):")
    lines.append("        return _json_safe(dict(value.items()), _depth + 1)")
    lines.append("    if isinstance(value, _abc.Sequence) and not isinstance(value, (str, bytes, bytearray)):")
    lines.append("        return [_json_safe(v, _depth + 1) for v in value]")
    lines.append("    if isinstance(value, BaseException):")
    lines.append("        return {'error': type(value).__name__, 'message': str(value)}")
    lines.append("    if type(value).__name__ == 'Match' and hasattr(value, 'groups') and hasattr(value, 'span'):")
    lines.append(
        "        return {'match': value.group(0), 'groups': list(value.groups()), "
        "'named': value.groupdict(), 'span': list(value.span())}"
    )
    lines.append("    if isinstance(value, slice):")
    lines.append(
        "        return {'start': _json_safe(value.start, _depth + 1), "
        "'stop': _json_safe(value.stop, _depth + 1), 'step': _json_safe(value.step, _depth + 1)}"
    )
    # A pydantic model is sent as pydantic serializes it, except where pydantic cannot: bytes that are not UTF-8
    # (an image) were a 500 "not JSON-serializable". Then its python dump is sent field by field, bytes as the
    # data: URI a dataclass or a plain result gets (see _bytes_json), Decimals as the strings pydantic sends.
    lines.append("    if isinstance(getattr(type(value), 'model_fields', None), dict) and hasattr(value, 'model_dump') and not isinstance(value, type):")
    lines.append("        try:")
    lines.append("            return value.model_dump(mode='json', by_alias=True)")
    lines.append("        except Exception:")
    lines.append("            pass")
    lines.append("        def _sent(item):")
    lines.append("            if isinstance(item, dict):")
    lines.append("                return {k: _sent(v) for k, v in item.items()}")
    lines.append("            if isinstance(item, (list, tuple, set, frozenset)):")
    lines.append("                return [_sent(v) for v in item]")
    lines.append("            if type(item).__name__ == 'Decimal' and item.is_finite():")
    lines.append("                return str(item)")
    lines.append("            return _json_safe(item, _depth + 1)")
    lines.append("        return _sent(value.model_dump(mode='python', by_alias=True))")
    lines.append("    import dataclasses as _dataclasses")
    lines.append("    if _dataclasses.is_dataclass(value) and not isinstance(value, type):")
    lines.append(
        "        return {f.name: _json_safe(getattr(value, f.name), _depth + 1) "
        "for f in _dataclasses.fields(value)}"
    )
    # A notebook class that defines __iter__ (a custom collection, a paginator)
    # came back as the `{}` of its empty __dict__, silently dropping every
    # item it holds; it is now listed like any other iterable. Pydantic
    # models, Enums, file-like objects and callables keep their own handling.
    lines.append(
        "    if '__iter__' in dir(type(value)) and not isinstance(value, type) "
        "and type(value).__module__ != 'builtins' and not callable(value) "
        "and not hasattr(value, 'read') and not hasattr(value, 'model_dump') "
        "and not hasattr(value, '__fields__') and not hasattr(type(value), '__members__') "
        "and not isinstance(value, _ENCODER_HANDLED_TYPES):"
    )
    lines.append("        return [_json_safe(v, _depth + 1) for v in value]")
    # A plain class declaring __slots__ has no __dict__, so it matched neither
    # branch and was a 500 "not JSON-serializable". Its slot attributes (all
    # base classes' too; unset ones skipped) become the same {name: value}
    # object a __dict__ instance gives.
    lines.append(
        "    if not hasattr(value, '__dict__') and not isinstance(value, type) "
        "and type(value).__module__ != 'builtins' and not callable(value) "
        "and not isinstance(value, _ENCODER_HANDLED_TYPES):"
    )
    lines.append("        _slot_names = []")
    lines.append("        for _cls in type(value).__mro__:")
    lines.append("            _declared = _cls.__dict__.get('__slots__', ())")
    lines.append("            for _slot in ((_declared,) if isinstance(_declared, str) else _declared):")
    lines.append("                if _slot not in ('__dict__', '__weakref__') and _slot not in _slot_names:")
    lines.append("                    _slot_names.append(_slot)")
    lines.append("        _slot_names = [_slot for _slot in _slot_names if not _slot.startswith('_')]")
    lines.append("        if _slot_names:")
    lines.append("            _slot_values = {}")
    lines.append("            for _slot in _slot_names:")
    lines.append("                _attr = ('_' + type(value).__name__.lstrip('_') + _slot) if _slot.startswith('__') and not _slot.endswith('__') else _slot")
    lines.append("                try:")
    lines.append("                    _slot_values[_slot] = _json_safe(getattr(value, _attr), _depth + 1)")
    lines.append("                except AttributeError:")
    lines.append("                    pass")
    lines.append("            return _slot_values")
    lines.append(
        "    if hasattr(value, '__dict__') and not isinstance(value, type) "
        "and type(value).__module__ != 'builtins' "
        "and not hasattr(value, 'model_dump') and not hasattr(value, '__fields__') "
        "and not hasattr(type(value), '__members__') and not callable(value) "
        "and not isinstance(value, _ENCODER_HANDLED_TYPES):"
    )
    # An instance with no attributes at all has nothing to serialize: answering 200 with `{}` told the caller the
    # call succeeded while discarding the result. It is refused with the type's name instead.
    # Attributes named with a leading underscore are the object's private state (tokens, handles, caches): they
    # are never returned. An object with nothing public left is refused with its type's name, not answered as {}.
    lines.append("        _all_state = vars(value)")
    lines.append("        _state = {k: v for k, v in _all_state.items() if not str(k).startswith('_')}")
    lines.append("        if not _state and not hasattr(value, '__iter__'):")
    lines.append("            if _all_state:")
    lines.append("                raise TypeError(f'{type(value).__name__} instance has only private attributes, which are never returned')")
    lines.append("            raise TypeError(f'{type(value).__name__} instance has no attributes to serialize')")
    lines.append("        return {k: _json_safe(v, _depth + 1) for k, v in _state.items()}")
    lines.append("    return value")
    lines.append("")
    lines.append("_RESPONSE_CACHE = {}")
    lines.append("_RESPONSE_CACHE_LOCK = threading.Lock()")
    lines.append("_RESPONSE_CACHE_MAX_ENTRIES = 1024")
    # Per-endpoint hit/miss counters, reported by GET /metrics and
    # /metrics/prometheus so an operator can tell whether a TTL is paying off.
    lines.append("_RESPONSE_CACHE_HITS = {}")
    lines.append("_RESPONSE_CACHE_MISSES = {}")
    lines.append("")
    lines.append("def _cache_lookup(key):")
    lines.append("    with _RESPONSE_CACHE_LOCK:")
    lines.append("        entry = _RESPONSE_CACHE.get(key)")
    lines.append("        if entry is None:")
    lines.append("            return None")
    lines.append("        if entry[0] <= time.time():")
    lines.append("            _RESPONSE_CACHE.pop(key, None)")
    lines.append("            return None")
    lines.append("        return entry")
    lines.append("")
    lines.append("def _with_quota_headers(response, source):")
    lines.append("    if source is not None:")
    lines.append("        for name, value in source.headers.items():")
    lines.append("            if 'ratelimit' in name.lower():")
    lines.append("                response.headers[name] = value")
    lines.append("    return response")
    lines.append("")
    lines.append("def _cache_store(key, result, ttl):")
    lines.append("    with _RESPONSE_CACHE_LOCK:")
    lines.append("        _RESPONSE_CACHE.pop(key, None)")
    lines.append("        while len(_RESPONSE_CACHE) >= _RESPONSE_CACHE_MAX_ENTRIES:")
    lines.append("            _RESPONSE_CACHE.pop(next(iter(_RESPONSE_CACHE)))")
    lines.append("        _RESPONSE_CACHE[key] = (time.time() + ttl, result)")
    lines.append("")
    # One in-flight call per cache key: N identical requests arriving while
    # the first is still running used to all miss and all run the (slow,
    # cache-worthy) notebook function. Followers wait on the leader's lock and
    # then find its result in the cache. Event-loop only, so no thread lock.
    lines.append("_CACHE_FLIGHTS = {}")
    lines.append("")
    lines.append("class _CacheFlight:")
    lines.append("    def __init__(self, key):")
    lines.append("        self.key = key")
    lines.append("")
    lines.append("    async def __aenter__(self):")
    lines.append("        self.entry = _CACHE_FLIGHTS.setdefault(self.key, [anyio.Lock(), 0])")
    lines.append("        self.entry[1] += 1")
    lines.append("        await self.entry[0].acquire()")
    lines.append("")
    lines.append("    async def __aexit__(self, *exc_info):")
    lines.append("        self.entry[0].release()")
    lines.append("        self.entry[1] -= 1")
    lines.append("        if self.entry[1] == 0:")
    lines.append("            _CACHE_FLIGHTS.pop(self.key, None)")
    lines.append("")
    # Failed-authentication throttle. The per-key limit above only counts
    # requests that already authenticated, so nothing slowed down guessing
    # keys. A client (its peer address -- never a forwarded header, which a
    # caller could simply invent) that sends AUTH_FAILURE_LIMIT_PER_MINUTE bad
    # keys within a window is answered 429 *before* its key is even checked
    # until the window ends; behind a reverse proxy every caller shares the
    # proxy's address, so size the limit for that or set it to 0 to disable.
    lines.append(
        'AUTH_FAILURE_LIMIT_PER_MINUTE = _env_number('
        '"NOTEBOOK_API_AUTH_FAILURE_LIMIT_PER_MINUTE", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_AUTH_FAILURE_LIMIT_PER_MINUTE")}"'
        ')'
    )
    lines.append("AUTH_FAILURE_WINDOW_SECONDS = 60")
    lines.append("_AUTH_FAILURE_MAX_CLIENTS = 10000")
    lines.append("_AUTH_FAILURES = {}")
    lines.append("_AUTH_FAILURES_LOCK = threading.Lock()")
    lines.append("")
    # Who is "the client" behind a reverse proxy? Only a request whose *peer* is
    # one of NOTEBOOK_API_TRUSTED_PROXIES may name someone else through
    # X-Forwarded-For, and then only the first hop from the right that is not
    # itself a trusted proxy counts -- entries further left are whatever the
    # caller typed. With nothing configured (the default) the peer address is
    # always used, so a forged header can never pick the throttle bucket.
    lines.append(
        'TRUSTED_PROXIES = os.getenv("NOTEBOOK_API_TRUSTED_PROXIES", '
        f'"{_generated_app_env_var_default("NOTEBOOK_API_TRUSTED_PROXIES")}")'
    )
    lines.append("def _parse_trusted_proxies(raw):")
    lines.append("    import ipaddress")
    lines.append("    networks = []")
    lines.append("    for part in raw.split(','):")
    lines.append("        part = part.strip()")
    lines.append("        if not part:")
    lines.append("            continue")
    lines.append("        try:")
    lines.append("            networks.append(ipaddress.ip_network(part, strict=False))")
    lines.append("        except ValueError:")
    lines.append("            raise RuntimeError(f'NOTEBOOK_API_TRUSTED_PROXIES must list IP addresses or CIDR ranges, got {part!r}') from None")
    lines.append("    return tuple(networks)")
    lines.append("")
    lines.append("_TRUSTED_NETWORKS = _parse_trusted_proxies(TRUSTED_PROXIES)")
    lines.append("")
    lines.append("def _is_trusted_proxy(address):")
    lines.append("    import ipaddress")
    lines.append("    try:")
    lines.append("        ip = ipaddress.ip_address(address)")
    lines.append("    except ValueError:")
    lines.append("        return False")
    lines.append("    return any(ip in network for network in _TRUSTED_NETWORKS if ip.version == network.version)")
    lines.append("")
    lines.append("def _auth_client_id(request):")
    lines.append("    peer = request.client.host if request.client else 'unknown'")
    lines.append("    if not _TRUSTED_NETWORKS or not _is_trusted_proxy(peer):")
    lines.append("        return peer")
    lines.append("    import ipaddress")
    lines.append("    hops = [h.strip() for h in request.headers.get('x-forwarded-for', '').split(',') if h.strip()]")
    lines.append("    for hop in reversed(hops):")
    lines.append("        try:")
    lines.append("            ipaddress.ip_address(hop)")
    lines.append("        except ValueError:")
    lines.append("            return peer")
    lines.append("        if not _is_trusted_proxy(hop):")
    lines.append("            return hop")
    lines.append("    return peer")
    lines.append("")
    # What an operator can see of an attack: counters (JSON /metrics and Prometheus) and one
    # structured warning for the first failure of a client's window and one when it is locked
    # out. Never the key that was tried, and the only labels are the route template, so
    # cardinality is bounded by the number of routes.
    lines.append("import logging as _auth_logging")
    lines.append("_AUTH_METRICS = {'failures': 0, 'throttled': 0, 'lockouts': 0}")
    lines.append("_AUTH_FAILURES_BY_ENDPOINT = {}")
    lines.append("")
    lines.append("def _auth_endpoint(request):")
    lines.append("    route = request.scope.get('route')")
    lines.append("    return getattr(route, 'path', None) or 'unmatched'")
    lines.append("")
    lines.append("def _auth_log(event, client, endpoint, **fields):")
    lines.append("    _auth_logging.getLogger('uvicorn.error').warning(")
    lines.append("        'security_event %s',")
    lines.append("        json.dumps({'event': event, 'client': client, 'endpoint': endpoint, **fields}, sort_keys=True),")
    lines.append("    )")
    lines.append("")
    lines.append("def _auth_throttle_check(client, endpoint='unmatched'):")
    lines.append("    if AUTH_FAILURE_LIMIT_PER_MINUTE <= 0:")
    lines.append("        return")
    lines.append("    now = time.time()")
    lines.append("    with _AUTH_FAILURES_LOCK:")
    lines.append("        window_start, count = _AUTH_FAILURES.get(client, (now, 0))")
    lines.append("        if now - window_start >= AUTH_FAILURE_WINDOW_SECONDS:")
    lines.append("            _AUTH_FAILURES.pop(client, None)")
    lines.append("            return")
    lines.append("        blocked = count >= AUTH_FAILURE_LIMIT_PER_MINUTE")
    lines.append("        if blocked:")
    lines.append("            _AUTH_METRICS['throttled'] += 1")
    lines.append("    if blocked:")
    lines.append("        retry_after = max(1, int(AUTH_FAILURE_WINDOW_SECONDS - (now - window_start)))")
    lines.append("        raise HTTPException(")
    lines.append("            status_code=429,")
    lines.append("            detail='Too many failed authentication attempts; try again later',")
    lines.append("            headers={'Retry-After': str(retry_after)},")
    lines.append("        )")
    lines.append("")
    lines.append("def _auth_throttle_record_failure(client, endpoint='unmatched', reason='invalid_key'):")
    lines.append("    now = time.time()")
    lines.append("    count = 0")
    lines.append("    with _AUTH_FAILURES_LOCK:")
    lines.append("        _AUTH_METRICS['failures'] += 1")
    lines.append("        if endpoint in _AUTH_FAILURES_BY_ENDPOINT or len(_AUTH_FAILURES_BY_ENDPOINT) < 1000:")
    lines.append("            _AUTH_FAILURES_BY_ENDPOINT[endpoint] = _AUTH_FAILURES_BY_ENDPOINT.get(endpoint, 0) + 1")
    lines.append("        if AUTH_FAILURE_LIMIT_PER_MINUTE > 0:")
    lines.append("            window_start, count = _AUTH_FAILURES.get(client, (now, 0))")
    lines.append("            if now - window_start >= AUTH_FAILURE_WINDOW_SECONDS:")
    lines.append("                window_start, count = now, 0")
    lines.append("            if client not in _AUTH_FAILURES and len(_AUTH_FAILURES) >= _AUTH_FAILURE_MAX_CLIENTS:")
    lines.append("                for key in [k for k, (started, _) in _AUTH_FAILURES.items() if now - started >= AUTH_FAILURE_WINDOW_SECONDS]:")
    lines.append("                    del _AUTH_FAILURES[key]")
    lines.append("                while len(_AUTH_FAILURES) >= _AUTH_FAILURE_MAX_CLIENTS:")
    lines.append("                    _AUTH_FAILURES.pop(next(iter(_AUTH_FAILURES)))")
    lines.append("            count += 1")
    lines.append("            _AUTH_FAILURES[client] = (window_start, count)")
    lines.append("            if count == AUTH_FAILURE_LIMIT_PER_MINUTE:")
    lines.append("                _AUTH_METRICS['lockouts'] += 1")
    lines.append("    if count == 1 or count == 0:")
    lines.append("        _auth_log('auth_failure', client, endpoint, reason=reason)")
    lines.append("    if AUTH_FAILURE_LIMIT_PER_MINUTE > 0 and count == AUTH_FAILURE_LIMIT_PER_MINUTE:")
    lines.append("        _auth_log('auth_lockout', client, endpoint, limit_per_minute=AUTH_FAILURE_LIMIT_PER_MINUTE)")
    lines.append("")
    lines.append("def verify_api_key(request: _Request, response: Response, x_api_key: str = Header(None)):")
    lines.append("    # hmac.compare_digest instead of != : a plain string")
    lines.append("    # comparison short-circuits on the first differing byte, which")
    lines.append("    # makes response time leak how many leading characters of a")
    lines.append("    # guess were correct -- a classic timing side-channel for")
    lines.append("    # guessing the key byte by byte. Checked against every")
    lines.append("    # configured key (not just the first) so rotation doesn't")
    lines.append("    # reintroduce that leak by short-circuiting once a candidate")
    lines.append("    # key's own length/prefix happens to fail fast.")
    lines.append("    # Compared as bytes: compare_digest raises TypeError on a str")
    lines.append("    # with non-ASCII characters, which turned a wrong key such as")
    lines.append("    # 'clé' into a 500 instead of a 401.")
    lines.append("    client = _auth_client_id(request)")
    lines.append("    endpoint = _auth_endpoint(request)")
    lines.append("    _auth_throttle_check(client, endpoint)")
    lines.append("    if x_api_key is None or not any(")
    lines.append("        hmac.compare_digest(x_api_key.encode(), key.encode()) for key in API_KEYS")
    lines.append("    ):")
    lines.append("        _auth_throttle_record_failure(client, endpoint, 'missing_key' if x_api_key is None else 'invalid_key')")
    lines.append("        raise HTTPException(")
    lines.append("            status_code=401,")
    lines.append("            detail='Invalid API key'")
    lines.append("        )")
    lines.append("    # Rate limiting only ever applies once a request has already")
    lines.append("    # authenticated as a specific key -- an invalid/missing key")
    lines.append("    # already gets rejected with 401 above, before it could consume")
    lines.append("    # any key's own quota. x_api_key itself (not a separately")
    lines.append("    # re-matched entry from API_KEYS) is the right identity to key")
    lines.append("    # on: the any(...) check above already proved it's exactly")
    lines.append("    # equal to one of them.")
    lines.append("    _enforce_rate_limit(x_api_key, response)")
    lines.append("")
    lines.append("from fastapi.openapi.utils import get_openapi")
    lines.append("")
    # _openapi_json_safe: a notebook parameter whose default isn't valid JSON
    # (float('nan')/np.nan/inf, bytes, an arbitrary object) made
    # /openapi.json -- and so /docs, export-openapi and every generated SDK --
    # answer 500, though calling the endpoint itself worked fine. Such a
    # default is dropped from the *schema* only; the function still uses it.
    lines.append("def _openapi_json_safe(node):")
    lines.append("    if isinstance(node, dict):")
    lines.append("        cleaned = {}")
    lines.append("        for key, value in node.items():")
    lines.append("            if key in ('default', 'example'):")
    lines.append("                try:")
    lines.append("                    json.dumps(value, allow_nan=False)")
    lines.append("                except (TypeError, ValueError):")
    lines.append("                    continue")
    lines.append("            cleaned[key] = _openapi_json_safe(value)")
    lines.append("        return cleaned")
    lines.append("    if isinstance(node, list):")
    lines.append("        return [_openapi_json_safe(value) for value in node]")
    lines.append("    return node")
    lines.append("")
    # A required parameter whose type is a model/dataclass/TypedDict has no
    # literal example, so the request example held `null` for it -- which is
    # invalid, so Swagger's pre-filled "Try it out" body answered 422. Build a
    # valid placeholder from the parameter's own JSON schema instead.
    lines.append("def _example_from_schema(schema, schemas, depth=0):")
    lines.append("    if depth > 5 or not isinstance(schema, dict):")
    lines.append("        return None")
    lines.append("    if '$ref' in schema:")
    lines.append("        return _example_from_schema(schemas.get(schema['$ref'].split('/')[-1], {}), schemas, depth + 1)")
    lines.append("    if 'example' in schema:")
    lines.append("        return schema['example']")
    lines.append("    if schema.get('default') is not None:")
    lines.append("        return schema['default']")
    lines.append("    if 'const' in schema:")
    lines.append("        return schema['const']")
    lines.append("    if schema.get('enum'):")
    lines.append("        return schema['enum'][0]")
    lines.append("    for key in ('anyOf', 'oneOf', 'allOf'):")
    lines.append("        for option in schema.get(key, []):")
    lines.append("            if option.get('type') != 'null':")
    lines.append("                return _example_from_schema(option, schemas, depth + 1)")
    lines.append("    kind = schema.get('type')")
    lines.append("    if kind == 'object' or 'properties' in schema:")
    lines.append("        return {name: _example_from_schema(sub, schemas, depth + 1) for name, sub in schema.get('properties', {}).items()}")
    lines.append("    if kind == 'array' and schema.get('prefixItems'):")
    lines.append("        return [_example_from_schema(item, schemas, depth + 1) for item in schema['prefixItems']]")
    lines.append("    if kind == 'array':")
    lines.append("        item = _example_from_schema(schema.get('items', {}), schemas, depth + 1)")
    lines.append("        return [] if item is None else [item]")
    lines.append("    if kind == 'string':")
    lines.append("        return {'date-time': '2024-01-01T00:00:00', 'date': '2024-01-01', 'time': '00:00:00'}.get(schema.get('format'), 'string')")
    lines.append("    if kind in ('integer', 'number'):")
    lines.append("        return 0")
    lines.append("    if kind == 'boolean':")
    lines.append("        return False")
    lines.append("    return None")
    lines.append("")
    lines.append("")
    _inferred_literals = {
        "Dict[str, Any]": "dict", "List[Any]": "list", "str": "str", "int": "int", "float": "float",
        "bool": "bool", "Optional[str]": "_typing.Optional[str]", "Optional[int]": "_typing.Optional[int]",
        "Optional[float]": "_typing.Optional[float]", "Optional[bool]": "_typing.Optional[bool]",
        "Optional[Dict[str, Any]]": "_typing.Optional[dict]", "Optional[List[Any]]": "_typing.Optional[list]",
        # Inferred from the yields of an unannotated sync generator (collected into one array).
        "List[int]": "list[int]", "List[float]": "list[float]", "List[str]": "list[str]",
        "List[bool]": "list[bool]", "List[List[Any]]": "list[list]",
    }
    _inferred_map = {
        f["name"]: _inferred_literals[f["return_type"]]
        for f in functions
        if f.get("return_type") in _inferred_literals and f.get("returns_value") and not f.get("return_annotated", True)
    }
    lines.append("import typing as _typing")
    lines.append("_INFERRED_RETURN_TYPES = {" + ", ".join(f"{n!r}: {t}" for n, t in _inferred_map.items()) + "}")
    lines.append("")
    lines.append("")
    for _helper in (_nb_result_number, _nb_schema_refs, _nb_non_finite_results):
        lines.extend(inspect.getsource(_helper).rstrip("\n").split("\n"))
        lines.append("")
    # notebook_progress(fraction, message=None) is there for the notebook to call, unless it defines its own.
    lines.append("if not hasattr(notebook_module, 'notebook_progress'):")
    lines.append("    notebook_module.notebook_progress = notebook_progress")
    lines.append("")
    lines.append("def _notebook_result_schema(func, want_annotation=False):")
    lines.append("    # (schema, definitions) for a notebook function's return annotation when it")
    lines.append("    # names a dataclass / pydantic model / TypedDict, else None (primitives,")
    lines.append("    # DataFrames, arrays... keep their open schema, since they are coerced).")
    lines.append("    if func is None:")
    lines.append("        return None")
    # `name = functools.partial(f, ...)`: what it returns is what f returns.
    lines.append("    while isinstance(func, functools.partial):")
    lines.append("        func = func.func")
    lines.append("    import dataclasses as _dc, sys as _sys, typing as _typing, typing_extensions as _te")
    lines.append("    try:")
    # include_extras: an `Annotated[int, Field(ge=0)]` result keeps its limits, as the compile-time contract has them.
    lines.append("        annotation = _typing.get_type_hints(func, include_extras=True).get('return')")
    lines.append("    except Exception:")
    lines.append("        return None")
    lines.append("    if annotation is None:")
    lines.append("        annotation = _INFERRED_RETURN_TYPES.get(getattr(func, '__name__', None))")
    lines.append("    def _structured(tp):")
    lines.append("        if isinstance(tp, type) and (_dc.is_dataclass(tp) or issubclass(tp, BaseModel) or _typing.is_typeddict(tp) or _te.is_typeddict(tp)):")
    lines.append("            return True")
    lines.append("        return any(_structured(arg) for arg in _typing.get_args(tp) if arg is not type(None))")
    # Plain return types (int, str, list[int], Optional[Decimal], dict[str, float], ...) get their
    # schema too. DataFrames, arrays and other coerced types stay open, since what a client receives
    # for them is the coerced JSON, not the annotation.
    lines.append("    def _plain(tp):")
    lines.append("        if _typing.get_origin(tp) is _typing.Annotated:")
    lines.append("            return _plain(_typing.get_args(tp)[0])")
    # Literal["a", "b"] is sent as its value: an enum of those values, not an open schema.
    lines.append("        if _typing.get_origin(tp) is _typing.Literal:")
    lines.append("            return all(isinstance(v, (str, int, float, bool)) or v is None for v in _typing.get_args(tp))")
    lines.append("        if tp in (int, float, str, bool, type(None), _decimal.Decimal, list, dict, tuple, set, frozenset, bytes, _datetime.date, _datetime.datetime, _datetime.time, _uuid.UUID):")
    lines.append("            return True")
    lines.append("        if isinstance(tp, type) and issubclass(tp, _enum.Enum):")
    lines.append("            return True")
    lines.append("        args = [arg for arg in _typing.get_args(tp) if arg is not Ellipsis]")
    lines.append("        return bool(args) and _typing.get_origin(tp) in (list, dict, tuple, set, frozenset, _typing.Union) and all(_plain(arg) for arg in args)")
    lines.append("    def _swap_decimal(tp, replacement):")
    lines.append("        if tp is _decimal.Decimal:")
    lines.append("            return replacement")
    lines.append("        args = _typing.get_args(tp)")
    lines.append("        if not args:")
    lines.append("            return tp")
    lines.append("        new_args = tuple(arg if arg is Ellipsis else _swap_decimal(arg, replacement) for arg in args)")
    lines.append("        if _typing.get_origin(tp) is _typing.Union:")
    lines.append("            return _typing.Union[new_args]")
    lines.append("        if new_args == args:")
    lines.append("            return tp")
    lines.append("        return tp.copy_with(new_args) if hasattr(tp, 'copy_with') else _typing.get_origin(tp)[new_args]")
    lines.append('    import collections.abc as _abc, datetime as _datetime, enum as _enum, uuid as _uuid')
    lines.append('    def _runtime(tp):')
    lines.append("        # What a client really receives: a generator's items are collected into a list, bytes are")
    lines.append('        # sent as text. What stands in for a NaN/infinity float: see _nb_non_finite_results.')
    lines.append('        if tp is bytes:')
    lines.append("            from pydantic import Field as _byte_field")
    # Not format: byte (base64): _bytes_json sends UTF-8 text as it is and other bytes as a data: URI.
    lines.append("            return _typing.Annotated[str, _byte_field(description=" + repr(BYTES_RESULT_NOTE) + ")]")
    # FastAPI's encoder sends a timedelta as its total seconds, a JSON number (pydantic would describe a duration string).
    lines.append('        if tp is _datetime.timedelta:')
    lines.append("            from pydantic import Field as _seconds_field")
    lines.append("            return _typing.Annotated[float, _seconds_field(description='Duration in seconds.')]")
    lines.append('        origin = _typing.get_origin(tp)')
    lines.append('        args = _typing.get_args(tp)')
    lines.append('        if origin in (_abc.Iterator, _abc.Generator, _abc.AsyncIterator, _abc.AsyncGenerator) and args:')
    lines.append('            return list[_runtime(args[0])]')
    lines.append('        if not args or any(isinstance(arg, list) for arg in args):')
    lines.append('            return tp')
    lines.append('        new_args = tuple(arg if arg is Ellipsis else _runtime(arg) for arg in args)')
    lines.append('        if origin is _typing.Union:')
    lines.append('            return _typing.Union[new_args]')
    lines.append('        if new_args == args:')
    lines.append('            return tp')
    lines.append("        return tp.copy_with(new_args) if hasattr(tp, 'copy_with') else origin[new_args]")
    lines.append("    import decimal as _decimal")
    # A NamedTuple is sent as an object keyed by its fields (see _json_safe), also inside a dataclass or TypedDict; the
    # served schema describes that, as the compile-time openapi.json does, instead of an array or nothing at all.
    # pydantic accepts only typing_extensions' TypedDict before Python 3.12: build the sent shapes with it there, so a
    # NamedTuple inside a dataclass result is typed on every supported Python (not only the top-level TypedDict).
    lines.append("    _SentDict = _typing.TypedDict if _sys.version_info >= (3, 12) else _te.TypedDict")
    lines.append("    def _is_typeddict(tp):")
    lines.append("        return _typing.is_typeddict(tp) or _te.is_typeddict(tp)")
    lines.append("    def _is_namedtuple(tp):")
    lines.append("        return isinstance(tp, type) and issubclass(tp, tuple) and isinstance(getattr(tp, '_fields', None), tuple)")
    # A Decimal in a dataclass or TypedDict is sent by _json_safe too (a number when a float holds it exactly, otherwise
    # a string), not by pydantic, which would describe only the string.
    lines.append("    _DECIMAL_SENT = ((_typing.Optional[str] if NON_FINITE_MODE == 'null' else str) if DECIMAL_AS_STRING else _typing.Union[float, str])")
    lines.append("    def _holds_namedtuple(tp, seen=()):")
    lines.append("        if _is_namedtuple(tp) or (seen and tp is _decimal.Decimal):")
    lines.append("            return True")
    lines.append("        if isinstance(tp, type) and tp not in seen and (_dc.is_dataclass(tp) or _is_typeddict(tp)):")
    lines.append("            try:")
    lines.append("                return any(_holds_namedtuple(hint, seen + (tp,)) for hint in _typing.get_type_hints(tp).values())")
    lines.append("            except Exception:")
    lines.append("                return False")
    lines.append("        return any(_holds_namedtuple(arg, seen) for arg in _typing.get_args(tp) if arg is not Ellipsis and not isinstance(arg, list))")
    # The sent variant of a model gets a component of its own (<Name>Result, as the compile-time openapi.json names it),
    # never the request component of the same name, which keeps its NamedTuples as arrays.
    lines.append("    def _result_name(name):")
    lines.append("        candidate = name + 'Result'")
    lines.append("        while candidate in globals():")
    lines.append("            candidate += '_'")
    lines.append("        return candidate")
    # PEP 695 `type X = ...` aliases and PEP 604 `int | str` unions, written out as the types they stand for.
    lines.append("    import types as _types")
    lines.append("    def _unalias(tp, depth=0):")
    lines.append("        if depth > 20:")
    lines.append("            return tp")
    lines.append("        if type(tp).__name__ == 'TypeAliasType' and hasattr(tp, '__value__'):")
    lines.append("            return _unalias(tp.__value__, depth + 1)")
    lines.append("        args = _typing.get_args(tp)")
    lines.append("        if isinstance(tp, _types.UnionType):")
    lines.append("            return _typing.Union[tuple(_unalias(arg, depth + 1) for arg in args)]")
    lines.append("        if not args or any(isinstance(arg, list) for arg in args) or _typing.get_origin(tp) in (_typing.Literal, _typing.Annotated):")
    lines.append("            return tp")
    lines.append("        new_args = tuple(arg if arg is Ellipsis else _unalias(arg, depth + 1) for arg in args)")
    lines.append("        if new_args == args:")
    lines.append("            return tp")
    lines.append("        if _typing.get_origin(tp) is _typing.Union:")
    lines.append("            return _typing.Union[new_args]")
    lines.append("        try:")
    lines.append("            return tp.copy_with(new_args) if hasattr(tp, 'copy_with') else _typing.get_origin(tp)[new_args]")
    lines.append("        except Exception:")
    lines.append("            return tp")
    lines.append("    def _as_field(tp):")
    lines.append("        return _swap_decimal(_as_sent(tp), _DECIMAL_SENT)")
    lines.append("    def _as_sent(tp):")
    lines.append("        if tp is _decimal.Decimal:")
    lines.append("            return _DECIMAL_SENT")
    lines.append("        if not _holds_namedtuple(tp):")
    lines.append("            return tp")
    lines.append("        if _is_namedtuple(tp):")
    lines.append("            hints = _typing.get_type_hints(tp)")
    lines.append("            sent = _SentDict(_result_name(tp.__name__), {name: _as_field(hints.get(name, _typing.Any)) for name in tp._fields})")
    lines.append("            sent.__pydantic_config__ = {'extra': 'forbid'}")
    lines.append("            return sent")
    lines.append("        if isinstance(tp, type) and _is_typeddict(tp):")
    lines.append("            hints = _typing.get_type_hints(tp)")
    lines.append("            return _SentDict(_result_name(tp.__name__), {name: _as_field(hint) for name, hint in hints.items()}, total=tp.__total__)")
    lines.append("        if isinstance(tp, type) and _dc.is_dataclass(tp):")
    lines.append("            hints = _typing.get_type_hints(tp)")
    lines.append("            fields = []")
    lines.append("            for field in _dc.fields(tp):")
    lines.append("                extra = {} if field.default is _dc.MISSING else {'default': field.default}")
    lines.append("                if field.default_factory is not _dc.MISSING:")
    lines.append("                    extra = {'default_factory': field.default_factory}")
    lines.append("                fields.append((field.name, _as_field(hints.get(field.name, _typing.Any)), _dc.field(**extra)))")
    lines.append("            return _dc.make_dataclass(_result_name(tp.__name__), fields)")
    lines.append("        args = _typing.get_args(tp)")
    lines.append("        new_args = tuple(arg if arg is Ellipsis else _as_sent(arg) for arg in args)")
    lines.append("        if _typing.get_origin(tp) is _typing.Union:")
    lines.append("            return _typing.Union[new_args]")
    lines.append("        return tp.copy_with(new_args) if hasattr(tp, 'copy_with') else _typing.get_origin(tp)[new_args]")
    # A generator's items are collected into one array (sync or async): describe the list, also around a model.
    lines.append("    def _collected(tp):")
    lines.append("        args = _typing.get_args(tp)")
    lines.append("        if _typing.get_origin(tp) in (_abc.Iterator, _abc.Generator, _abc.AsyncIterator, _abc.AsyncGenerator) and args:")
    lines.append("            return list[_collected(args[0])]")
    lines.append("        if not args or any(isinstance(arg, list) for arg in args):")
    lines.append("            return tp")
    lines.append("        new_args = tuple(arg if arg is Ellipsis else _collected(arg) for arg in args)")
    lines.append("        if new_args == args:")
    lines.append("            return tp")
    lines.append("        if _typing.get_origin(tp) is _typing.Union:")
    lines.append("            return _typing.Union[new_args]")
    lines.append("        return tp.copy_with(new_args) if hasattr(tp, 'copy_with') else _typing.get_origin(tp)[new_args]")
    lines.append("    if annotation is not None:")
    lines.append("        try:")
    lines.append("            annotation = _collected(annotation)")
    lines.append("        except Exception:")
    lines.append("            pass")
    lines.append("    if annotation is not None:")
    lines.append("        try:")
    lines.append("            annotation = _as_sent(_unalias(annotation))")
    lines.append("        except Exception:")
    lines.append("            pass")
    lines.append("    if annotation is not None and not _structured(annotation):")
    lines.append("        annotation = _runtime(annotation)")
    lines.append("    plain = annotation is not None and not _structured(annotation) and _plain(annotation)")
    lines.append("    if plain:")
    # A Decimal a float holds exactly is sent as a JSON number, any other as a string (see _json_safe);
    # NOTEBOOK_API_DECIMAL_AS_STRING sends every Decimal as a string so clients see one type.
    lines.append("        annotation = _swap_decimal(annotation, (_typing.Optional[str] if NON_FINITE_MODE == 'null' else str) if DECIMAL_AS_STRING else _typing.Union[float, str])")
    lines.append("    if annotation is None or not (plain or _structured(annotation)):")
    lines.append("        return None")
    # pydantic refuses typing.TypedDict before Python 3.12 (it needs typing_extensions'
    # own); rebuild any TypedDict in the annotation so Python 3.11 apps get typed results too.
    lines.append("    import sys as _sys")
    lines.append("    def _modern(tp):")
    lines.append("        if _sys.version_info >= (3, 12):")
    lines.append("            return tp")
    lines.append("        import typing_extensions as _te")
    lines.append("        if isinstance(tp, type) and _typing.is_typeddict(tp):")
    lines.append("            hints = {key: _modern(value) for key, value in _typing.get_type_hints(tp).items()}")
    lines.append("            rebuilt = _te.TypedDict(tp.__name__, hints, total=tp.__total__)")
    lines.append("            rebuilt.__pydantic_config__ = getattr(tp, '__pydantic_config__', None) or {}")
    lines.append("            return rebuilt")
    lines.append("        args = _typing.get_args(tp)")
    lines.append("        if not args or any(isinstance(arg, list) for arg in args):")
    lines.append("            return tp")
    lines.append("        new_args = tuple(_modern(arg) for arg in args)")
    lines.append("        if _typing.get_origin(tp) is _typing.Union:")
    lines.append("            return _typing.Union[new_args]")
    lines.append("        try:")
    lines.append("            return tp.copy_with(new_args)")
    lines.append("        except Exception:")
    lines.append("            return tp")
    lines.append("    try:")
    lines.append("        from pydantic import TypeAdapter as _TypeAdapter")
    lines.append("        annotation = _modern(annotation)")
    lines.append("        if want_annotation:")
    lines.append("            return annotation")
    lines.append("        schema = _TypeAdapter(annotation).json_schema(ref_template='#/components/schemas/{model}', mode='serialization')")
    lines.append("    except Exception:")
    lines.append("        return None")
    lines.append("    defs = schema.pop('$defs', {})")
    lines.append("    if schema.get('type') == 'object' and 'properties' in schema and isinstance(schema.get('title'), str):")
    lines.append("        defs.setdefault(schema['title'], schema)")
    lines.append("        schema = {'$ref': '#/components/schemas/' + schema['title']}")
    lines.append("    return schema, defs")
    lines.append("")
    # The published result schema, enforced: a function whose result breaks its own return annotation is reported
    # as failing (ResultContractError, with the failing path) instead of sending clients what the contract rules out.
    lines.append('VALIDATE_RESULTS = _env_flag("NOTEBOOK_API_VALIDATE_RESULTS", "' + _generated_app_env_var_default("NOTEBOOK_API_VALIDATE_RESULTS") + '")')
    lines.append("_RESULT_ADAPTERS = {}")
    lines.append("")
    lines.append("class ResultContractError(Exception):")
    lines.append("    pass")
    lines.append("")
    lines.append("def _nb_check_result(func, value):")
    lines.append("    # `value` is the JSON-safe result as it will be sent; checked in lax mode against the shape the")
    lines.append("    # served schema publishes (see _notebook_result_schema). Unmodelled results (Any, DataFrame) are skipped.")
    lines.append("    if not VALIDATE_RESULTS or func is None:")
    lines.append("        return")
    lines.append("    key = getattr(func, '__qualname__', None) or id(func)")
    lines.append("    if key not in _RESULT_ADAPTERS:")
    lines.append("        try:")
    lines.append("            from pydantic import TypeAdapter as _TypeAdapter")
    lines.append("            annotation = _notebook_result_schema(func, want_annotation=True)")
    lines.append("            _RESULT_ADAPTERS[key] = None if annotation is None else _TypeAdapter(annotation)")
    lines.append("        except Exception:")
    lines.append("            _RESULT_ADAPTERS[key] = None")
    lines.append("    adapter = _RESULT_ADAPTERS[key]")
    lines.append("    if adapter is None:")
    lines.append("        return")
    lines.append("    from pydantic import ValidationError as _ValidationError")
    lines.append("    try:")
    lines.append("        adapter.validate_python(value, strict=False)")
    lines.append("    except _ValidationError as error:")
    # A NaN/infinity float is sent as null or "NaN"/"Infinity" (NOTEBOOK_API_NON_FINITE), as the schema allows.
    lines.append("        errors = error.errors()")
    lines.append("        def _stand_in(item):")
    lines.append("            return item.get('input') is None or item.get('input') in ('NaN', 'Infinity', '-Infinity')")
    lines.append("        floats = {tuple(item.get('loc', ())) for item in errors if _stand_in(item) and str(item.get('type', '')).startswith('float')}")
    lines.append("        floats |= {loc[:-1] for loc in floats}")
    lines.append("        problems = [item for item in errors if not (_stand_in(item) and (tuple(item.get('loc', ())) in floats")
    lines.append("                    or tuple(item.get('loc', ()))[:-1] in floats))]")
    lines.append("        if problems:")
    lines.append("            first = problems[0]")
    lines.append("            path = '$' + ''.join(f'[{part}]' if isinstance(part, int) else f'.{part}' for part in first.get('loc', ()))")
    lines.append("            raise ResultContractError(")
    lines.append("                f\"result breaks the declared return type at {path}: {first.get('msg', 'invalid value')}\"")
    lines.append("            ) from None")
    lines.append("")
    lines.append("def custom_openapi():")
    lines.append("    if app.openapi_schema:")
    lines.append("        return app.openapi_schema")
    lines.append("")
    # servers=app.servers -- confirmed missing before this fix: FastAPI's
    # own app.openapi() would include the servers=[...] this app's own
    # constructor call above passes it automatically, but app.openapi is
    # overridden with this function entirely (see app.openapi =
    # custom_openapi below), and get_openapi() only ever returns what a
    # caller explicitly asks it to build. Without this line, the
    # PUBLIC_URL constructor kwarg above was silently discarded --
    # confirmed live: app.openapi()["servers"] was never even a key in
    # the resulting schema, let alone reflecting PUBLIC_URL -- so every
    # compiled app's own /docs (Swagger UI) had no configured servers
    # entry at all, no matter what NOTEBOOK_API_PUBLIC_URL was set to.
    lines.append("    openapi_schema = get_openapi(")
    lines.append("        title=app.title,")
    lines.append("        version=app.version,")
    lines.append("        description=app.description,")
    lines.append("        routes=app.routes,")
    lines.append("        servers=app.servers,")
    lines.append("    )")
    lines.append("")
    lines.append("    openapi_schema.setdefault('components', {})")
    lines.append("    openapi_schema['components'].setdefault('securitySchemes', {})")
    lines.append("")
    lines.append("    openapi_schema['components']['securitySchemes']['ApiKeyAuth'] = {")
    lines.append("        'type': 'apiKey',")
    lines.append("        'in': 'header',")
    lines.append("        'name': API_KEY_HEADER_NAME")
    lines.append("    }")
    lines.append("")
    # The endpoint decorators declare security/401 themselves, but the
    # built-in management routes (/tasks, /cache, /auth/validate, ...) also
    # run verify_api_key and answer 401 -- and 404 for an unknown task_id --
    # while the schema showed neither, so Swagger's Authorize button and
    # generated clients treated them as open and error-free.
    lines.append("    def _requires_api_key(dependant):")
    lines.append("        return any(")
    lines.append("            sub.call is verify_api_key or _requires_api_key(sub)")
    lines.append("            for sub in dependant.dependencies")
    lines.append("        )")
    lines.append("")
    lines.append("    for route in app.routes:")
    lines.append("        dependant = getattr(route, 'dependant', None)")
    lines.append("        if dependant is None or not _requires_api_key(dependant):")
    lines.append("            continue")
    lines.append("        for method in route.methods or ():")
    lines.append("            operation = openapi_schema['paths'].get(route.path, {}).get(method.lower())")
    lines.append("            if operation is None:")
    lines.append("                continue")
    lines.append("            operation.setdefault('security', [{'ApiKeyAuth': []}])")
    lines.append("            responses = operation.setdefault('responses', {})")
    lines.append("            responses.setdefault('401', {")
    lines.append("                'description': 'Missing or invalid X-API-Key header.',")
    lines.append("                'content': {'application/json': {'example': {'detail': 'Invalid API key'}}},")
    lines.append("            })")
    lines.append("            if '{task_id}' in route.path:")
    lines.append("                responses.setdefault('404', {")
    lines.append("                    'description': 'No task with this task_id (unknown, evicted or deleted).',")
    lines.append("                    'content': {'application/json': {'example': {'detail': 'Task not found'}}},")
    lines.append("                })")
    lines.append("")
    # get_openapi() above silently drops any None-valued key from a
    # model's own "example" (set via model_config['json_schema_extra']
    # below, on every generated {Pascal}Request class) while rebuilding
    # this served schema -- confirmed exploitable: BaseModel.
    # model_json_schema() on the exact same model correctly keeps
    # {"name": None, "age": 5}, but this schema's own components/
    # schemas/{Pascal}Request/example, reached only through get_openapi()
    # (a FastAPI utility, not this project's own code), silently comes
    # back as {"age": 5} -- the "name" key is gone entirely. This
    # defeats generate_example_payload's own "Optional[X] = None keeps
    # its real declared default, not a generic placeholder" fix
    # (backend/parser/ast_parser.py): the example is computed correctly
    # and embedded correctly in this very model's own json_schema_extra,
    # but the schema anyone actually reads -- /docs (Swagger UI),
    # /openapi.json, or any third-party tool generating a client from
    # it -- never sees the field this example most needed to show a
    # real value for. Restored here by re-copying each request model's
    # own already-correct example back over whatever get_openapi() built
    # for it, the same "the framework silently drops/reshapes something
    # this project's own code already got right, so compensate for it
    # right where the schema is finalized" pattern the "servers=" fix
    # just above already established for a different FastAPI gap.
    lines.append("    for _model_name, _model_schema in (")
    lines.append("        openapi_schema.get('components', {})")
    lines.append("        .get('schemas', {}).items()")
    lines.append("    ):")
    # The notebook's own pydantic models too (a Blob a request holds): get_openapi() drops their `= None`
    # defaults just the same, so a request model's contract differed from the compile-time one.
    lines.append("        _model_cls = globals().get(_model_name) or getattr(globals().get('notebook_module'), _model_name, None)")
    lines.append(
        "        if not (isinstance(_model_cls, type) "
        "and issubclass(_model_cls, BaseModel)):"
    )
    lines.append("            continue")
    lines.append("")
    lines.append("        _example = (")
    lines.append("            getattr(_model_cls, 'model_config', {})")
    lines.append("            .get('json_schema_extra', {})")
    lines.append("            .get('example')")
    lines.append("        )")
    lines.append("        if _example is not None:")
    lines.append("            _example = dict(_example)")
    lines.append("            for _field, _value in list(_example.items()):")
    lines.append("                _prop = _model_schema.get('properties', {}).get(_field)")
    lines.append("                if _value is None and _prop is not None and '\"null\"' not in json.dumps(_prop):")
    lines.append("                    _example[_field] = _example_from_schema(_prop, openapi_schema['components']['schemas'])")
    lines.append("            _model_schema['example'] = _example")
    lines.append("")
    # The identical get_openapi() stripping above, one level down: not
    # just a model's own top-level "example", but every individual
    # field's own "default" whose real, declared value is None.
    # Confirmed exploitable via the exact same model: GreetRequest.
    # model_json_schema() (pure Pydantic) correctly gives "name" a
    # "default": null entry (Optional[str] = None is very much a real,
    # optional field with a real default, the same as any other) -- but
    # this schema's own properties/name never got a "default" key at
    # all, having gone through get_openapi() instead. A schema reader
    # can still tell the field is optional from this model's own
    # "required" list either way, but loses the field's own actual
    # fallback value entirely -- the identical "the example/default this
    # project's own generated model already gets right is silently
    # discarded the moment anyone reads the served schema instead of the
    # model class directly" gap the "example" restoration just above
    # closes, just for a field's own "default" instead of the model's
    # own "example". model_fields (not model_json_schema() a second
    # time) is used here since it's a direct, real Python object -- the
    # exact FieldInfo this model class was actually built from -- rather
    # than re-deriving the same value through Pydantic's own schema
    # builder a second time only to risk the identical loss again.
    lines.append("        for _field_name, _field_info in (")
    lines.append("            _model_cls.model_fields.items()")
    lines.append("        ):")
    lines.append("            if _field_info.is_required():")
    lines.append("                continue")
    lines.append(
        "            _prop_schema = ("
        "_model_schema.get('properties', {}).get(_field_name)"
        ")"
    )
    lines.append(
        "            if _prop_schema is not None "
        "and 'default' not in _prop_schema:"
    )
    lines.append(
        "                _prop_schema['default'] = _field_info.default"
    )
    lines.append("")
    # The identical get_openapi() stripping above, for the *other* place
    # every generated endpoint's own example ever lives -- a synchronous
    # endpoint's own responses={200: {'content': {'application/json':
    # {'example': ...}}}, ...} kwarg (see sync_responses/task_responses
    # below), passed straight to @app.{method}(...) rather than through
    # a Pydantic model's own json_schema_extra at all. Confirmed
    # exploitable the identical way: `def maybe_get(x: int): return None`
    # (any function with no return annotation, or one that can genuinely
    # return None, an extremely common real-world shape) has its own
    # generated source correctly carrying {'result': None} as this
    # response's example -- but the served schema's own paths/
    # '/maybe_get'/post/responses/'200'/content/'application/json'/
    # example came back as {}, the single key's own None value stripped
    # until nothing was left at all. Every route FastAPI itself
    # constructs already keeps the exact, unmodified `responses=` dict
    # this project's own code passed it, unaffected by get_openapi()'s
    # own rebuild -- accessible here as route.responses -- so each
    # status code's own real example is restored from there instead of
    # trusting whatever get_openapi() reconstructed, the identical
    # "the framework already has this right on the route object itself,
    # so read it back from there rather than recomputing or trusting the
    # schema builder's own rebuild" approach the model-schema restoration
    # just above takes.
    lines.append("    for _route in app.routes:")
    lines.append("        _route_responses = getattr(_route, 'responses', None)")
    lines.append("        if not _route_responses:")
    lines.append("            continue")
    lines.append(
        "        _path_item = openapi_schema.get('paths', {}).get(_route.path, {})"
    )
    lines.append("        for _method in getattr(_route, 'methods', None) or ():")
    lines.append("            _operation = _path_item.get(_method.lower())")
    lines.append("            if not _operation:")
    lines.append("                continue")
    lines.append(
        "            for _status_code, _response_spec in _route_responses.items():"
    )
    lines.append(
        "                _original_content = ("
    )
    lines.append(
        "                    (_response_spec.get('content') or {})"
    )
    lines.append(
        "                    .get('application/json', {})"
    )
    lines.append("                )")
    lines.append("                if 'example' not in _original_content:")
    lines.append("                    continue")
    lines.append(
        "                _served_response = ("
    )
    lines.append(
        "                    _operation.get('responses', {}).get(str(_status_code))"
    )
    lines.append("                )")
    lines.append("                if _served_response is None:")
    lines.append("                    continue")
    lines.append(
        "                _served_response.setdefault("
        "'content', {}).setdefault('application/json', {})["
        "'example'] = _original_content['example']"
    )
    lines.append("")
    # Typed result schemas: a synchronous endpoint whose notebook function
    # returns a dataclass, pydantic model or TypedDict (alone, or inside
    # List/Dict/Optional/Union) publishes that model as its "result" schema
    # instead of an open {}, so clients and SDKs get a real type.
    lines.append("    for _op in list(openapi_schema.get('paths', {}).values()):")
    lines.append("        _post = _op.get('post') or {}")
    lines.append("        _name = _post.get('operationId')")
    lines.append("        if not _name:")
    lines.append("            continue")
    lines.append("        _result = _notebook_result_schema(getattr(notebook_module, _name, None))")
    lines.append("        if _result is None:")
    lines.append("            continue")
    lines.append("        _schema, _defs = _result")
    lines.append("        _components = openapi_schema['components'].setdefault('schemas', {})")
    lines.append("        if _post.get('x-notebook-to-api-async'):")
    # A background endpoint answers with {task_id, status}; the function's own result arrives
    # later in GET /tasks/{task_id}, which is one route for every endpoint -- so the result's
    # schema is published on the submitting operation as a vendor extension.
    lines.append("            _post['x-notebook-to-api-result-schema'] = _schema")
    lines.append("            for _def_name, _def in _defs.items():")
    lines.append("                _components.setdefault(_def_name, _def)")
    lines.append("            continue")
    lines.append("        try:")
    lines.append("            _holder = _post['responses']['200']['content']['application/json']['schema']['properties']")
    lines.append("        except (KeyError, TypeError):")
    lines.append("            continue")
    lines.append("        _holder['result'] = _schema")
    lines.append("        for _def_name, _def in _defs.items():")
    lines.append("            _components.setdefault(_def_name, _def)")
    lines.append("")
    # The same restoration for the notebook's dataclasses: a field defaulting to None keeps its "default": null.
    lines.append("    import dataclasses as _nb_dcs")
    lines.append("    for _model_name, _model_schema in openapi_schema.get('components', {}).get('schemas', {}).items():")
    lines.append("        _model_cls = getattr(globals().get('notebook_module'), _model_name, None)")
    lines.append("        if isinstance(_model_cls, type) and _nb_dcs.is_dataclass(_model_cls) and isinstance(_model_schema, dict):")
    lines.append("            for _dc_field in _nb_dcs.fields(_model_cls):")
    lines.append("                _prop = (_model_schema.get('properties') or {}).get(_dc_field.name)")
    lines.append("                if isinstance(_prop, dict) and _dc_field.default is None and 'default' not in _prop:")
    lines.append("                    _prop['default'] = None")
    lines.append("    openapi_schema = _nb_non_finite_results(_openapi_json_safe(openapi_schema), NON_FINITE_MODE)")
    lines.append("    app.openapi_schema = openapi_schema")
    lines.append("    return app.openapi_schema")
    lines.append("")
    lines.append("app.openapi = custom_openapi")
    lines.append("")
    lines.append("START_TIME = time.time()")
    # Not datetime.utcnow(): deprecated since Python 3.12, so a notebook that
    # turns warnings into errors (warnings.simplefilter('error')) made the
    # generated app fail to import.
    lines.append(
        "GENERATED_AT = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(START_TIME)) "
        "+ '.%06dZ' % int((START_TIME % 1) * 1000000)"
    )
    lines.append(
        "PYTHON_VERSION = sys.version.split()[0]"
    )
    lines.append(
        f"SOURCE_NOTEBOOK_SHA256 = {source_notebook_sha256!r}"
    )
    # provenance.json is written next to app.py by compile (compiler.write_compile_metadata): the artifact
    # identity (source notebook, generated files, dependency lock and generator version hashes), no timestamps
    # or local paths. GET /info reports it so a running service can be traced to the inputs that built it.
    lines.append("PROVENANCE = None")
    lines.append("try:")
    lines.append("    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'provenance.json'), encoding='utf-8') as _prov:")
    lines.append("        PROVENANCE = json.load(_prov)")
    lines.append("except (OSError, ValueError, NameError):")
    lines.append("    PROVENANCE = None")
    lines.append(
        f"NOTEBOOK_TO_API_VERSION = {notebook_to_api_version!r}"
    )
    lines.append("")
    protected_endpoint_count = len(functions)
    endpoint_list = [
        f"/{func['name']}"
        for func in functions
    ]
    total_generated_endpoint_count = len(endpoint_list)
    # {tag: [paths]} -- the same grouping openapi.json's tags, the README
    # and --group-by-tag Postman folders use, so a client of GET /info can
    # discover endpoints by area without parsing the OpenAPI document.
    endpoints_by_tag: dict[str, typing.Any] = {}
    for func in sorted(functions, key=lambda f: f["name"]):
        endpoints_by_tag.setdefault(resolve_endpoint_tag(func["name"], tag_overrides), []).append(
            f"/{func['name']}"
        )
    endpoints_by_tag = dict(sorted(endpoints_by_tag.items()))
    background_endpoint_count = sum(
        1
        for func in functions
        if resolve_is_background(func["name"], background_overrides)
    )
    lines.append("# Public infrastructure endpoints")
    lines.append("@app.get('/')")
    lines.append("def root():")
    lines.append("    return {")
    lines.append("        'service': 'Notebook-to-API Generated Service',")
    lines.append("        'generator': 'notebook-to-api',")
    lines.append("        'generator_version': NOTEBOOK_TO_API_VERSION,")
    lines.append(
        "        'generated_at': GENERATED_AT,"
    )
    lines.append(
        "        'python_version': PYTHON_VERSION,"
    )

    lines.append(
        "        'framework': 'FastAPI',"
    )
    lines.append(
        "        'background_task_support': True,"
    )

    lines.append(
        f"        'background_endpoint_count': {background_endpoint_count},"
    )
    lines.append(
        "        'available_features': ["
    )

    lines.append(
        "            'authentication',"
    )

    lines.append(
        "            'background_tasks',"
    )

    lines.append(
        "            'openapi_docs',"
    )

    lines.append(
        "            'metrics',"
    )

    lines.append(
        "            'task_monitoring',"
    )

    lines.append(
        "            'health_checks'"
    )

    lines.append(
        "        ],"
    )
    lines.append("        'documentation': {")
    lines.append("            'swagger': '/docs',")
    lines.append("            'openapi': '/openapi.json',")
    lines.append("            'redoc': '/redoc'")
    lines.append("        },")
    lines.append("        'operations': {")
    lines.append("            'health': '/health',")
    lines.append("            'ready': '/ready',")
    lines.append("            'info': '/info',")
    lines.append("            'config': '/config',")
    lines.append("            'metrics': '/metrics',")
    lines.append("            'uptime': '/uptime'")
    lines.append("        },")
    lines.append("        'task_management': {")
    lines.append("            'list': '/tasks',")
    lines.append("            'metrics': '/metrics',")
    lines.append("            'cleanup': '/tasks/cleanup',")
    lines.append("            'reset': '/tasks/reset'")
    lines.append("        },")
    lines.append("        'authentication': {")
    lines.append("            'status': '/auth/status',")
    lines.append("            'info': '/auth/info',")
    lines.append("            'validate': '/auth/validate'")
    lines.append("        },")
    lines.append(
        f"        'endpoint_count': {total_generated_endpoint_count},"
    )
    lines.append(
        f"        'protected_endpoints': {protected_endpoint_count},"
    )

    lines.append(
        f"        'sample_endpoints': {repr(endpoint_list[:10])}"
    )
    lines.append("    }")
    lines.append("")
    # Uptime monitors and load balancers commonly probe with HEAD, which
    # otherwise got a 405 and read as the service being down. Kept out of
    # the OpenAPI schema so exported specs and SDKs are unchanged.
    lines.append("@app.head('/health', include_in_schema=False)")
    lines.append("@app.get('/health')")
    # async, so it runs on the event loop: a plain `def` route runs in the
    # same limited thread pool as every sync notebook call, and with the pool
    # busy (long-running requests) GET /health queued behind them, failed the
    # liveness probe, and got a healthy-but-busy pod restarted.
    lines.append("async def health_check():")
    lines.append("    return {'status': 'healthy'}")
    lines.append("")
    # The notebook's top-level code runs in the isolated child on every call, so an import-time failure
    # (ZeroDivisionError, missing file or dependency) left /ready green while every endpoint returned 500. Run
    # that code once in the same isolated child and report the verdict; failures are re-probed after 30s.
    lines.append("_IMPORT_PROBE = {'result': None, 'at': 0.0}")
    lines.append("_IMPORT_PROBE_LOCK = threading.Lock()")
    lines.append("")
    lines.append("def _notebook_import_status():")
    lines.append("    _state = getattr(notebook_module, '_nb_confined_state', None)")
    lines.append("    if not ISOLATE_EXECUTION or _state is None:")
    lines.append("        return {'ok': True, 'checked': False}")
    lines.append("    if not _IMPORT_PROBE_LOCK.acquire(blocking=not ISOLATE_WARM):")
    lines.append("        return {'ok': False, 'checked': False, 'category': 'starting', 'message': 'the notebook is still running its start-up code'}")
    lines.append("    try:")
    lines.append("        _cached = _IMPORT_PROBE['result']")
    lines.append("        if _cached is not None and (_cached['ok'] or time.monotonic() - _IMPORT_PROBE['at'] < 30):")
    lines.append("            return _cached")
    lines.append("        if ISOLATE_WARM:")
    lines.append("            try:")
    lines.append("                _warm_worker().start()  # the same check, and the worker that ran it goes on to serve the calls")
    lines.append("                _IMPORT_PROBE['result'] = {'ok': True, 'checked': True}")
    lines.append("                _IMPORT_PROBE['at'] = time.monotonic()")
    lines.append("                return _IMPORT_PROBE['result']")
    lines.append("            except Exception:")
    lines.append("                pass  # the ordinary check below says exactly what went wrong")
    lines.append("        def _probe():")
    lines.append("            try:")
    lines.append("                _state.initialize()")
    lines.append("            except BaseException as _exc:")
    lines.append("                return {'ok': False, 'category': 'missing_dependency' if isinstance(_exc, ImportError) else 'notebook_error', 'error_type': type(_exc).__name__, 'message': _explain_cpu_kill(str(_exc))[:500], 'location': _notebook_location(_exc)}")
    lines.append("            return {'ok': True}")
    lines.append("        _limit = REQUEST_TIMEOUT_SECONDS or 30.0")
    lines.append("        try:")
    lines.append("            _res = dict(run_isolated(_probe, timeout=_limit + 0.5, memory_limit_mb=ISOLATE_MEMORY_LIMIT_MB or None, cpu_limit_seconds=ISOLATE_CPU_LIMIT_SECONDS or None, max_file_mb=ISOLATE_MAX_FILE_MB, max_open_files=ISOLATE_MAX_OPEN_FILES, max_child_processes=ISOLATE_MAX_CHILD_PROCESSES))")
    lines.append("            _res['checked'] = True")
    lines.append("        except IsolatedExecutionBusy:")
    lines.append("            return {'ok': True, 'checked': False}")
    lines.append("        except IsolatedExecutionTimeout:")
    lines.append("            _res = {'ok': False, 'checked': True, 'category': 'timeout', 'error_type': 'TimeoutError', 'message': f'importing the notebook did not finish within {_limit:g}s'}")
    lines.append("        except Exception as _exc:")
    lines.append("            _res = {'ok': False, 'checked': True, 'category': 'child_failed', 'error_type': type(_exc).__name__, 'message': str(_exc)[:500]}")
    lines.append("        _IMPORT_PROBE['result'] = _res")
    lines.append("        _IMPORT_PROBE['at'] = time.monotonic()")
    lines.append("        return _res")
    lines.append("    finally:")
    lines.append("        _IMPORT_PROBE_LOCK.release()")
    lines.append("")
    # /ready runs on its own small set of threads: calls waiting for a process slot each hold one of the shared request
    # threads, and a readiness probe that waited behind them (Kubernetes gives it 1 s by default) would take the pod out of service.
    lines.append("_READY_LIMITER = None")
    lines.append("")
    lines.append("@app.head('/ready', include_in_schema=False)")
    lines.append("@app.get('/ready')")
    lines.append("async def readiness_check():")
    lines.append("    global _READY_LIMITER")
    lines.append("    if _READY_LIMITER is None:")
    lines.append("        _READY_LIMITER = anyio.CapacityLimiter(4)")
    lines.append("    return await anyio.to_thread.run_sync(_readiness_body, limiter=_READY_LIMITER)")
    lines.append("")
    lines.append("")
    lines.append("def _readiness_body():")
    lines.append("    if _LIFECYCLE['state'] != 'ready':")
    lines.append("        from fastapi.responses import JSONResponse")
    lines.append("        return JSONResponse({'status': 'not_ready', 'reason': _LIFECYCLE['state']}, status_code=503)")
    lines.append("    _imp = _notebook_import_status()")
    lines.append("    if not _imp['ok']:")
    lines.append("        from fastapi.responses import JSONResponse")
    lines.append("        if _imp.get('category') == 'starting':")
    lines.append("            return JSONResponse({'status': 'not_ready', 'reason': 'notebook_starting'}, status_code=503)")
    lines.append("        return JSONResponse({'status': 'not_ready', 'reason': 'notebook_import_failed', 'import_error': _imp}, status_code=503)")
    lines.append("    _net = _network_readiness()")
    lines.append("    if ISOLATE_EXECUTION and _net['required'] and not _net['verified']:")
    lines.append("        from fastapi.responses import JSONResponse")
    lines.append("        return JSONResponse({'status': 'not_ready', 'reason': 'network_block_not_verified', 'network': _net}, status_code=503)")
    lines.append("    _sig = signal_isolation_status() if ISOLATE_EXECUTION else {'state': 'not_isolated', 'verified': False, 'required': False}")
    lines.append("    if ISOLATE_EXECUTION and _sig.get('required') and not _sig.get('verified'):")
    lines.append("        from fastapi.responses import JSONResponse")
    lines.append("        return JSONResponse({'status': 'not_ready', 'reason': 'signal_isolation_not_verified', 'signal_isolation': _sig}, status_code=503)")
    lines.append("    _identity = child_identity_status() if ISOLATE_EXECUTION else None")
    lines.append("    if _identity and _identity.get('required') and not _identity.get('verified'):")
    lines.append("        from fastapi.responses import JSONResponse")
    lines.append("        return JSONResponse({'status': 'not_ready', 'reason': 'child_identity_not_verified', 'child_identity': _identity}, status_code=503)")
    lines.append("    _fs = filesystem_restriction_status() if ISOLATE_EXECUTION else None")
    lines.append("    if _fs and _fs.get('required') and not _fs.get('verified'):")
    lines.append("        from fastapi.responses import JSONResponse")
    lines.append("        return JSONResponse({'status': 'not_ready', 'reason': 'filesystem_not_restricted', 'filesystem': _fs}, status_code=503)")
    lines.append("    _problem = isolation_platform_problem()")
    lines.append("    _rlimit_enforced = ISOLATE_EXECUTION and _RLIMITS_SUPPORTED and _problem is None")
    lines.append("    with _ACTIVE_LOCK:")
    lines.append("        _active = len(_ACTIVE)")
    lines.append("    return {")
    lines.append("        'status': 'ready',")
    lines.append("        'tasks_registered': len(TASKS),")
    lines.append("        'network': _net,")
    lines.append("        'signal_isolation': _sig,")
    lines.append("        'isolation': {")
    lines.append("            'state': 'enabled' if ISOLATE_EXECUTION else 'disabled',")
    lines.append("            'child_identity': _identity,")
    lines.append("            'filesystem': _fs,")
    lines.append("            'platform_supported': _problem is None,")
    lines.append("            'platform_problem': _problem,")
    lines.append("            'request_timeout_seconds': REQUEST_TIMEOUT_SECONDS or None,")
    lines.append("            'task_timeout_seconds': TASK_EXECUTION_TIMEOUT_SECONDS or None,")
    lines.append("            # Limits apply only to isolated children; macOS ignores RLIMIT_AS.")
    lines.append("            'memory_limit_mb': (lambda _m: {**_m, 'enforced': bool(_m['enforced'] and _rlimit_enforced)})(memory_enforcement_status()),")
    lines.append("            'cpu_limit_seconds': {'configured': ISOLATE_CPU_LIMIT_SECONDS or None,")
    lines.append("                                  'enforced': bool(ISOLATE_CPU_LIMIT_SECONDS and _rlimit_enforced)},")
    lines.append("            'max_child_processes': {'configured': ISOLATE_MAX_CHILD_PROCESSES or None,")
    lines.append("                                    'enforced': bool(ISOLATE_MAX_CHILD_PROCESSES and _rlimit_enforced and process_limit_will_bind())},")
    lines.append("            'active_executions': _active,")
    lines.append("            'max_concurrent_executions': ISOLATE_MAX_PROCESSES or None,")
    lines.append("            'max_concurrent_calls': MAX_CONCURRENT_CALLS or None,")
    lines.append("        },")
    lines.append("    }")

    lines.append("")
    lines.append("@app.get('/auth/status')")
    lines.append("def auth_status():")

    lines.append("    return {")
    lines.append("        'authentication': 'enabled',")
    lines.append("        'api_key_configured': bool(API_KEYS),")
    lines.append("        'using_default_api_key': USING_DEFAULT_API_KEY")
    lines.append("    }")

    lines.append("")
    lines.append("@app.get('/auth/info')")
    lines.append("def auth_info():")

    lines.append("    return {")
    lines.append("        'authentication': 'api_key',")
    lines.append("        'header': API_KEY_HEADER_NAME,")
    lines.append("        'environment_variable': 'NOTEBOOK_API_KEY',")
    lines.append("        'rate_limiting': RATE_LIMIT_PER_MINUTE > 0,")
    lines.append("        'rate_limit_per_minute': RATE_LIMIT_PER_MINUTE or None,")
    lines.append("        'key_rotation': True,")
    lines.append("        'configured_keys': len(API_KEYS),")
    lines.append(
        f"        'protected_endpoints': {protected_endpoint_count}"
    )
    lines.append("    }")

    lines.append("")
    lines.append("@app.get('/auth/validate')")
    lines.append("def validate_auth(_: None = Depends(verify_api_key)):")

    lines.append("    return {")
    lines.append("        'authenticated': True")
    lines.append("    }")

    lines.append("")
    lines.append("@app.get('/info')")
    lines.append("def service_info():")
    # NOTEBOOK_API_DISABLE_DOCS exists so an unauthenticated caller cannot
    # learn this deployment's endpoint names; /info is unauthenticated too and
    # used to list every one of them regardless, defeating it. With docs
    # disabled the names are withheld here (the counts stay).
    lines.append(f"    _all_endpoints = {repr(endpoint_list)}")
    lines.append(f"    _by_tag = {repr(endpoints_by_tag)}")
    lines.append("    return {")
    lines.append('        "service": "Notebook-to-API Generated Service",')
    lines.append('        "version": NOTEBOOK_TO_API_VERSION,')
    lines.append('        "status": "running",')
    lines.append('        "endpoints": [] if DISABLE_DOCS else _all_endpoints,')
    lines.append(f'        "endpoint_count": {len(endpoint_list)},')
    lines.append('        "endpoints_by_tag": {} if DISABLE_DOCS else _by_tag,')
    lines.append(f'        "background_endpoint_count": {background_endpoint_count},')
    lines.append('        "source_notebook_sha256": SOURCE_NOTEBOOK_SHA256,')
    lines.append('        "provenance": PROVENANCE,')
    lines.append('        "authentication": {')
    lines.append('            "enabled": True,')
    lines.append('            "type": "api_key"')
    lines.append('        }')
    lines.append("    }")
    lines.append("")
    # Every NOTEBOOK_API_* limit this app enforces (MAX_REQUEST_BODY_BYTES,
    # TASK_TTL_SECONDS, MAX_PENDING_TASKS, RATE_LIMIT_PER_MINUTE,
    # ALLOWED_ORIGINS, DISABLE_DOCS, PUBLIC_URL) was previously only
    # discoverable by reading the deployment's own environment directly --
    # shell access to the container, or knowledge of what was passed to
    # `docker run -e ...` -- with /auth/info's own "rate_limiting"/
    # "rate_limit_per_minute" the sole exception. An operator (or a
    # caller building a client that wants to size its own retries/backoff
    # against MAX_REQUEST_BODY_BYTES/RATE_LIMIT_PER_MINUTE without a
    # separate 413/429 round trip first) had no way to just ask the
    # running app what it's actually configured with -- the same gap GET
    # /api/config already closes for this dashboard's own configuration
    # (see routes/upload.py), just never given an equivalent here. No
    # secrets here (API_KEYS' own values are deliberately never
    # returned), so -- like /info/auth/status/auth/info above -- this
    # needs no authentication of its own.
    lines.append("@app.get('/config')")
    lines.append("def service_config():")
    lines.append("    return {")
    lines.append("        'max_request_body_bytes': MAX_REQUEST_BODY_BYTES,")
    lines.append("        'task_ttl_seconds': TASK_TTL_SECONDS,")
    lines.append("        'max_pending_tasks': MAX_PENDING_TASKS,")
    lines.append(
        "        'task_execution_timeout_seconds': "
        "TASK_EXECUTION_TIMEOUT_SECONDS or None,"
    )
    # NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS -- the synchronous-endpoint
    # bound, reported the same "None when disabled" way as the
    # background-task one just above, so a caller can tell which limit
    # governs the call it's about to make without reading env vars.
    lines.append(
        "        'request_timeout_seconds': REQUEST_TIMEOUT_SECONDS or None,"
    )
    lines.append("        'endpoint_timeouts': dict(_ENDPOINT_TIMEOUTS),")
    lines.append("        'endpoint_rate_limits': dict(_ENDPOINT_RATE_LIMITS),")
    lines.append("        'endpoint_cache_ttls': dict(_ENDPOINT_CACHE_TTLS),")
    lines.append("        'webhook_timeout_seconds': WEBHOOK_TIMEOUT_SECONDS,")
    lines.append("        'webhook_signing_enabled': bool(WEBHOOK_SECRET),")
    lines.append("        'webhook_max_retries': WEBHOOK_MAX_RETRIES,")
    lines.append(
        "        'webhook_retry_backoff_seconds': WEBHOOK_RETRY_BACKOFF_SECONDS,"
    )
    lines.append("        'rate_limit_per_minute': RATE_LIMIT_PER_MINUTE or None,")
    lines.append("        'allowed_origins': ALLOWED_ORIGINS,")
    lines.append("        'require_explicit_origins': REQUIRE_EXPLICIT_ORIGINS,")
    lines.append("        'disable_docs': DISABLE_DOCS,")
    lines.append("        'public_url': PUBLIC_URL,")
    lines.append("        'json_logs_enabled': JSON_REQUEST_LOGS,")
    lines.append("    }")
    lines.append("")
    lines.append("@app.get('/tasks', dependencies=[Depends(_evict_expired_tasks_throttled)])")
    lines.append("def list_tasks(")
    lines.append("    status: Optional[str] = None,")
    lines.append("    webhook_delivery_failed: Optional[bool] = None,")
    lines.append("    timed_out: Optional[bool] = None,")
    lines.append("    endpoint: Optional[str] = None,")
    lines.append("    limit: int = Query(default=100, ge=1, le=1000),")
    lines.append("    offset: int = Query(default=0, ge=0),")
    lines.append("    _: None = Depends(verify_api_key),")
    lines.append("):")

    lines.append("    if endpoint is not None and not endpoint.startswith('/'):")
    lines.append("        endpoint = '/' + endpoint")
    lines.append("    valid_statuses = ('processing', 'completed', 'failed', 'cancelled')")
    lines.append("    if status is not None and status not in valid_statuses:")
    lines.append("        raise HTTPException(")
    lines.append("            status_code=400,")
    lines.append(
        "            detail=f\"Invalid status '{status}'; must be one of: "
        "{', '.join(valid_statuses)}\""
    )
    lines.append("        )")
    lines.append("")

    # A single snapshot -- not five separate live iterations of TASKS
    # below -- for two reasons. First, thread safety: this endpoint is a
    # plain synchronous `def`, run in Starlette's own threadpool, while a
    # background task's own eventual completion (_run_background_task) or
    # a concurrent submission's own admission-controlled insert
    # (_TASKS_ADMISSION_LOCK above) can mutate TASKS -- add or remove a
    # key -- from a different thread/the event loop at the same moment.
    # Iterating a dict directly while another thread changes its *size*
    # raises "RuntimeError: dictionary changed size during iteration" in
    # CPython; confirmed exploitable before this fix, with a real
    # concurrent TASKS mutation racing a live `for ... in TASKS.items()`.
    # list(TASKS.items()) itself never releases the GIL mid-conversion,
    # so this one line is atomic with respect to any other thread.
    # Second, consistency: five separate live passes over a *changing*
    # TASKS could each see a different, still-changing state -- a task
    # completing between the "completed_tasks" sum and "matching_items"
    # below could make the two disagree about that exact task, even
    # though this is one nominally-single response. A single snapshot up
    # front means every count and every returned task below describes
    # the identical instant.
    lines.append("    tasks_snapshot = list(TASKS.items())")
    lines.append("")

    lines.append("    completed_tasks = sum(")
    lines.append("        1")
    lines.append("        for _, task in tasks_snapshot")
    lines.append("        if task.get('status') == 'completed'")
    lines.append("    )")

    lines.append("    failed_tasks = sum(")
    lines.append("        1")
    lines.append("        for _, task in tasks_snapshot")
    lines.append("        if task.get('status') == 'failed'")
    lines.append("    )")
    lines.append("    cancelled_tasks = sum(")
    lines.append("        1")
    lines.append("        for _, task in tasks_snapshot")
    lines.append("        if task.get('status') == 'cancelled'")
    lines.append("    )")

    lines.append("    processing_tasks = sum(")
    lines.append("        1")
    lines.append("        for _, task in tasks_snapshot")
    lines.append("        if task.get('status') == 'processing'")
    lines.append("    )")

    # Unconditional -- like completed_tasks/failed_tasks/processing_tasks
    # above -- so a caller can see "how many tasks currently have a failed
    # webhook" without first knowing to pass webhook_delivery_failed=true
    # just to get a count. Distinct from _WEBHOOK_METRICS' own aggregate
    # delivered/failed counters (GET /metrics): those tally every delivery
    # *attempt* ever made, including ones long since redelivered
    # successfully and no longer reflect any task's own *current* state;
    # this instead reflects exactly how many tasks, right now, still have
    # an undelivered webhook worth investigating or redelivering.
    lines.append("    webhook_delivery_failed_tasks = sum(")
    lines.append("        1")
    lines.append("        for _, task in tasks_snapshot")
    lines.append("        if task.get('webhook', {}).get('delivered') is False")
    lines.append("    )")
    # Tasks that failed by exceeding their execution timeout ("timed_out")
    # -- counted across every task, like the counts above, so a caller
    # sees at a glance how many there are before filtering with ?timed_out=.
    lines.append("    timed_out_tasks = sum(")
    lines.append("        1 for _, task in tasks_snapshot if task.get('timed_out')")
    lines.append("    )")

    # Before this, a caller who'd just learned from GET /metrics that N
    # automatic webhook deliveries have failed (see _WEBHOOK_METRICS) had
    # no way to find out *which* tasks those were short of fetching every
    # task via GET /tasks and inspecting each one's own 'webhook' field by
    # hand -- there was no way to ask this endpoint for just the ones
    # still needing a POST /tasks/{task_id}/redeliver-webhook. True
    # narrows to a task whose most recent delivery attempt (automatic or a
    # prior manual redelivery alike) did not succeed; False narrows to one
    # that did. A task with no 'webhook' field at all (no callback_url was
    # ever given) matches neither -- webhook_delivery_failed is a question
    # about delivery outcome, not something either value can meaningfully
    # answer for a task that never attempted one. Composes with status
    # exactly like every other filter here already does.
    lines.append("    matching_items = [")
    lines.append("        (task_id, task)")
    lines.append("        for task_id, task in tasks_snapshot")
    lines.append("        if (status is None or task.get('status') == status)")
    lines.append("        and (")
    lines.append("            webhook_delivery_failed is None")
    lines.append("            or task.get('webhook', {}).get('delivered')")
    lines.append("            == (not webhook_delivery_failed)")
    lines.append("        )")
    # ?timed_out=: a task's own "timed_out" marker (set only when it failed
    # by exceeding its execution timeout) -- true narrows to exactly those,
    # false to every other task. Before this, finding which tasks keep
    # hitting their limit meant fetching every task and filtering by hand.
    lines.append("        and (")
    lines.append("            timed_out is None")
    lines.append("            or bool(task.get('timed_out')) == timed_out")
    lines.append("        )")
    # Which background endpoint submitted each task -- before this, a
    # notebook with several background functions had no way to list just
    # one endpoint's tasks (e.g. "/train_model") short of fetching every
    # task and filtering client-side. A task recorded without an
    # 'endpoint' (none, before this field existed) matches no filter.
    lines.append("        and (endpoint is None or task.get('endpoint') == endpoint)")
    lines.append("    ]")
    lines.append(
        "    matching_items.sort("
        "key=lambda item: item[1].get('created_at', 0), reverse=True)"
    )
    lines.append("    page_items = matching_items[offset:offset + limit]")

    lines.append("    return {")
    lines.append("        'active_tasks': len(TASKS),")
    lines.append("        'processing_tasks': processing_tasks,")
    lines.append("        'completed_tasks': completed_tasks,")
    lines.append("        'failed_tasks': failed_tasks,")
    lines.append("        'cancelled_tasks': cancelled_tasks,")
    lines.append(
        "        'webhook_delivery_failed_tasks': webhook_delivery_failed_tasks,"
    )
    lines.append(
        "        'timed_out_tasks': timed_out_tasks,"
    )
    lines.append("        'matching_tasks': len(matching_items),")
    lines.append("        'limit': limit,")
    lines.append("        'offset': offset,")
    # '_replay' (a failed background task's own recorded function
    # name/args/kwargs, written below so POST /tasks/{task_id}/retry can
    # later re-execute it) is internal bookkeeping, not part of this
    # endpoint's own public task shape -- it can hold an arbitrary
    # notebook-supplied value (whatever a request model field's real type
    # is, not necessarily JSON-safe on its own), and was never meant to be
    # inspected by a caller polling GET /tasks the way 'status'/'result'/
    # 'webhook' already are. Stripped the same way from GET
    # /tasks/{task_id} below, so a task's shape is identical whether seen
    # through this endpoint or that one.
    lines.append("        'tasks': {")
    lines.append("            task_id: {")
    lines.append("                k: v for k, v in _public_task(task).items()")
    lines.append("            }")
    lines.append("            for task_id, task in page_items")
    lines.append("        }")
    lines.append("    }")
    lines.append("")
    from backend.exporters.task_status_schema import TASK_STATUS_SCHEMA

    lines.append("@app.get('/tasks/{task_id}', dependencies=[Depends(_evict_expired_tasks_throttled)], responses={200: {'description': 'Successful Response', 'content': {'application/json': {'schema': " + repr(TASK_STATUS_SCHEMA) + "}}}})")
    lines.append("def get_task(task_id: str, _: None = Depends(verify_api_key)):")
    lines.append("    task = TASKS.get(task_id)")
    lines.append("")
    lines.append("    if not task:")
    lines.append("        if task_id in EXPIRED_TASK_IDS:")
    lines.append("            raise HTTPException(")
    lines.append("                status_code=410,")
    lines.append("                detail=(f'Task {task_id} expired: finished tasks are kept for NOTEBOOK_API_TASK_TTL_SECONDS='")
    lines.append("                        f'{TASK_TTL_SECONDS:g}s and then deleted; submit the request again'))")
    lines.append("        raise HTTPException(")
    lines.append("            status_code=404,")
    lines.append("            detail=f'Task {task_id} not found'")
    lines.append("        )")
    lines.append("")
    # See the identical '_replay' filtering comment on GET /tasks' own
    # 'tasks' field above -- this is that same internal field, stripped
    # here too so a caller sees the same task shape either way.
    lines.append("    return _public_task(task)")
    lines.append("")
    lines.append("@app.delete('/tasks/completed')")
    lines.append(
        "def delete_completed_tasks(endpoint: Optional[str] = None, "
        "_: None = Depends(verify_api_key)):"
    )
    # ?endpoint= (a route like "/train_model", or the bare function name)
    # purges only that background endpoint's tasks -- the same filter GET
    # /tasks takes; omitted, every completed task is purged as before.
    lines.append("    if endpoint is not None and not endpoint.startswith('/'):")
    lines.append("        endpoint = '/' + endpoint")

    # list(...) snapshot -- see list_tasks' own "tasks_snapshot" comment
    # above for why a live TASKS.items() iteration here can raise
    # "RuntimeError: dictionary changed size during iteration" the
    # moment a concurrent submission/completion/eviction changes TASKS'
    # own size mid-iteration.
    lines.append("    completed_task_ids = [")
    lines.append("        task_id")
    lines.append("        for task_id, task in list(TASKS.items())")
    lines.append("        if task.get('status') == 'completed'")
    lines.append("        and (endpoint is None or task.get('endpoint') == endpoint)")
    lines.append("    ]")

    lines.append("    for task_id in completed_task_ids:")
    lines.append("        TASKS.pop(task_id, None)")

    lines.append("    return {")
    lines.append("        'deleted': len(completed_task_ids),")
    lines.append("        'remaining_tasks': len(TASKS)")
    lines.append("    }")

    lines.append("")
    lines.append("@app.delete('/tasks/failed')")
    lines.append(
        "def delete_failed_tasks(timed_out: Optional[bool] = None, "
        "endpoint: Optional[str] = None, "
        "_: None = Depends(verify_api_key)):"
    )
    lines.append("    if endpoint is not None and not endpoint.startswith('/'):")
    lines.append("        endpoint = '/' + endpoint")

    # list(...) snapshot -- same "RuntimeError: dictionary changed size
    # during iteration" reasoning as delete_completed_tasks just above.
    lines.append("    failed_task_ids = [")
    lines.append("        task_id")
    lines.append("        for task_id, task in list(TASKS.items())")
    lines.append("        if task.get('status') == 'failed'")
    # ?timed_out=: narrow the purge to failed tasks that did (true) or
    # didn't (false) time out -- e.g. clear out timed-out tasks once their
    # limit has been raised, while keeping genuine errors around to debug.
    lines.append(
        "        and (timed_out is None or bool(task.get('timed_out')) == timed_out)"
    )
    lines.append("        and (endpoint is None or task.get('endpoint') == endpoint)")
    lines.append("    ]")

    lines.append("    for task_id in failed_task_ids:")
    lines.append("        TASKS.pop(task_id, None)")

    lines.append("    return {")
    lines.append("        'deleted': len(failed_task_ids),")
    lines.append("        'remaining_tasks': len(TASKS)")
    lines.append("    }")

    lines.append("")
    # Until now a cached result could only be dropped by waiting out its
    # TTL or restarting the process -- no way to purge stale answers
    # after, say, a notebook's underlying data file was updated.
    lines.append("@app.delete('/cache')")
    lines.append(
        "def clear_response_cache(endpoint: Optional[str] = None, "
        "_: None = Depends(verify_api_key)):"
    )
    lines.append("    if endpoint is not None and not endpoint.startswith('/'):")
    lines.append("        endpoint = '/' + endpoint")
    lines.append("    with _RESPONSE_CACHE_LOCK:")
    lines.append("        keys = [")
    lines.append("            key for key in _RESPONSE_CACHE")
    lines.append("            if endpoint is None or key[0] == endpoint")
    lines.append("        ]")
    lines.append("        for key in keys:")
    lines.append("            _RESPONSE_CACHE.pop(key, None)")
    lines.append("        remaining = len(_RESPONSE_CACHE)")
    lines.append("    return {'cleared': len(keys), 'remaining_entries': remaining}")
    lines.append("")
    lines.append("@app.post('/tasks/cleanup')")
    lines.append("def cleanup_tasks(_: None = Depends(verify_api_key)):")

    lines.append("    completed_deleted = 0")
    lines.append("    failed_deleted = 0")
    lines.append("    cancelled_deleted = 0")

    lines.append("    task_ids = list(TASKS.keys())")

    lines.append("    for task_id in task_ids:")
    lines.append("        status = TASKS[task_id].get('status')")

    lines.append("        if status == 'completed':")
    lines.append("            TASKS.pop(task_id, None)")
    lines.append("            completed_deleted += 1")

    lines.append("        elif status == 'failed':")
    lines.append("            TASKS.pop(task_id, None)")
    lines.append("            failed_deleted += 1")
    lines.append("        elif status == 'cancelled':")
    lines.append("            TASKS.pop(task_id, None)")
    lines.append("            cancelled_deleted += 1")

    lines.append("    return {")
    lines.append("        'completed_deleted': completed_deleted,")
    lines.append("        'failed_deleted': failed_deleted,")
    lines.append("        'cancelled_deleted': cancelled_deleted,")
    lines.append("        'remaining_tasks': len(TASKS)")
    lines.append("    }")

    lines.append("")
    # Shared by GET /metrics and GET /metrics/prometheus below, so the two
    # can never report different counts for the exact same underlying
    # TASKS state -- before this existed, /metrics computed this inline,
    # and a second endpoint reporting the identical breakdown in a
    # different format would otherwise have had to duplicate (and could
    # drift from) the exact same three sum()s.
    lines.append("def _task_status_counts():")
    # A single snapshot, not three separate live iterations -- the same
    # "RuntimeError: dictionary changed size during iteration" this
    # function is otherwise exposed to (see list_tasks' own
    # "tasks_snapshot" comment above), plus the identical "three
    # separate passes over a *changing* TASKS could disagree with each
    # other" consistency concern.
    lines.append("    tasks_snapshot = list(TASKS.values())")
    lines.append("    processing = sum(")
    lines.append("        1")
    lines.append("        for task in tasks_snapshot")
    lines.append("        if task.get('status') == 'processing'")
    lines.append("    )")

    lines.append("    completed = sum(")
    lines.append("        1")
    lines.append("        for task in tasks_snapshot")
    lines.append("        if task.get('status') == 'completed'")
    lines.append("    )")

    lines.append("    failed = sum(")
    lines.append("        1")
    lines.append("        for task in tasks_snapshot")
    lines.append("        if task.get('status') == 'failed'")
    lines.append("    )")

    lines.append("    return processing, completed, failed")
    lines.append("")
    # Kept apart from _task_status_counts' 3-tuple so its callers keep working.
    lines.append("def _cancelled_task_count():")
    lines.append("    return sum(1 for task in list(TASKS.values()) if task.get('status') == 'cancelled')")

    lines.append("")
    # A machine-readable list of what this deployment has deprecated --
    # the data behind the Deprecation header, the call counters and the
    # NOTEBOOK_API_REJECT_DEPRECATED brownout, in one place. Before this,
    # a caller or operator could only reconstruct it by scanning every
    # operation in openapi.json for "deprecated": true (and /docs can be
    # disabled entirely via NOTEBOOK_API_DISABLE_DOCS), with no way at all
    # to learn whether this deployment is currently rejecting them. No
    # Depends(verify_api_key), matching GET /metrics: it exposes nothing
    # beyond endpoint names and the author's own deprecation reasons.
    lines.append("@app.get('/deprecations')")
    lines.append("def deprecations():")
    lines.append("    return {")
    lines.append("        'rejecting': REJECT_DEPRECATED_ENDPOINTS,")
    lines.append("        'enforcing_sunset': ENFORCE_DEPRECATION_SUNSET,")
    lines.append("        'counting_since': _DEPRECATION_COUNTERS_SINCE[0],")
    lines.append("        'endpoints': [")
    lines.append("            {")
    lines.append("                'path': path,")
    lines.append("                'reason': reason,")
    lines.append("                'calls': _DEPRECATED_ENDPOINT_CALLS[path],")
    # How many of those calls were answered 410 instead of served -- the
    # same per-path count /metrics reports as
    # "deprecated_endpoint_rejections", here beside the "rejected" state
    # it explains, so a caller of this endpoint alone can tell "still
    # called, and those callers are now breaking" from "still served".
    lines.append(
        "                'rejections': _DEPRECATED_ENDPOINT_REJECTIONS[path],"
    )
    lines.append(
        "                'callers': dict(sorted("
        "_DEPRECATED_ENDPOINT_CALLERS[path].items(), "
        "key=lambda item: (-item[1], item[0]))),"
    )
    lines.append(
        "                'sunset': _DEPRECATION_SUNSETS.get(path, (None,))[0],"
    )
    lines.append(
        "                'rejected': _deprecated_endpoint_is_rejected(path),"
    )
    lines.append("                'retired': path in _RETIRED_ENDPOINTS,")
    lines.append("            }")
    lines.append("            for path, reason in sorted(_DEPRECATED_ENDPOINTS.items())")
    lines.append("        ],")
    lines.append("    }")
    lines.append("")
    # The deprecation counters (calls, rejections, callers) accumulate for
    # the process's whole lifetime -- after contacting the callers GET
    # /deprecations named, an operator had no way to start a fresh
    # measurement ("is anyone *still* calling since I emailed them?")
    # short of restarting the app. Unlike GET /deprecations, this changes
    # state, so it requires X-API-Key like POST /tasks/reset does.
    lines.append("@app.post('/deprecations/reset')")
    lines.append(
        "def reset_deprecation_counters(_: None = Depends(verify_api_key)):"
    )
    lines.append("    for path in _DEPRECATED_ENDPOINTS:")
    lines.append("        _DEPRECATED_ENDPOINT_CALLS[path] = 0")
    lines.append("        _DEPRECATED_ENDPOINT_REJECTIONS[path] = 0")
    lines.append("        _DEPRECATED_ENDPOINT_CALLERS[path] = {}")
    lines.append(
        "    _DEPRECATION_COUNTERS_SINCE[0] = "
        "time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())"
    )
    lines.append(
        "    return {'reset': sorted(_DEPRECATED_ENDPOINTS), "
        "'counting_since': _DEPRECATION_COUNTERS_SINCE[0]}"
    )
    lines.append("")
    lines.append("@app.get('/metrics')")
    lines.append("def metrics():")

    lines.append("    processing, completed, failed = _task_status_counts()")

    lines.append("    return {")
    lines.append("        'total_tasks': len(TASKS),")
    lines.append("        'processing': processing,")
    lines.append("        'completed': completed,")
    lines.append("        'failed': failed,")
    lines.append("        'cancelled': _cancelled_task_count(),")
    # Purely additive alongside the four task fields above -- an existing
    # consumer reading only "total_tasks"/"processing"/"completed"/
    # "failed" (this endpoint's own shape since before this feature)
    # keeps working unchanged; a new one gets this app's own HTTP
    # request throughput (see _HTTP_METRICS' own comment above) without
    # a second, separate call.
    lines.append("        'http_requests_total': _HTTP_METRICS['total'],")
    lines.append("        'http_requests_by_status_class': {")
    lines.append("            '1xx': _HTTP_METRICS['status_1xx'],")
    lines.append("            '2xx': _HTTP_METRICS['status_2xx'],")
    lines.append("            '3xx': _HTTP_METRICS['status_3xx'],")
    lines.append("            '4xx': _HTTP_METRICS['status_4xx'],")
    lines.append("            '5xx': _HTTP_METRICS['status_5xx'],")
    lines.append("        },")
    lines.append(
        "        'http_request_duration_ms_sum': "
        "_HTTP_METRICS['duration_ms_sum'],"
    )
    # Purely additive alongside every field above, mirroring the same
    # "existing consumer keeps working unchanged" guarantee
    # http_requests_total's own addition already gives -- webhook
    # delivery/redelivery health (see _WEBHOOK_METRICS' own definition
    # above for why "delivered"/"failed" and "redelivered"/
    # "redelivery_failed" are reported as two separate pairs rather than
    # one shared counter).
    lines.append("        'webhook_deliveries_by_outcome': {")
    lines.append("            'delivered': _WEBHOOK_METRICS['delivered'],")
    lines.append("            'failed': _WEBHOOK_METRICS['failed'],")
    lines.append("        },")
    lines.append("        'webhook_redeliveries_by_outcome': {")
    lines.append("            'delivered': _WEBHOOK_METRICS['redelivered'],")
    lines.append("            'failed': _WEBHOOK_METRICS['redelivery_failed'],")
    lines.append("        },")
    # Purely additive, like every field above; {} when nothing in this
    # notebook is deprecated.
    lines.append(
        "        'deprecated_endpoint_calls': dict(_DEPRECATED_ENDPOINT_CALLS),"
    )
    lines.append(
        "        'deprecated_endpoint_rejections': "
        "dict(_DEPRECATED_ENDPOINT_REJECTIONS),"
    )
    lines.append(
        "        'request_timeouts_by_endpoint': dict(sorted(_REQUEST_TIMEOUTS.items())),"
    )
    lines.append(
        "        'http_requests_by_endpoint': {p: dict(v) for p, v in sorted(_ENDPOINT_METRICS.items())},"
    )
    lines.append(
        "        'rate_limited_by_endpoint': dict(sorted(_ENDPOINT_RATE_LIMITED.items())),"
    )
    lines.append("        'auth_failures_total': _AUTH_METRICS['failures'],")
    lines.append("        'auth_throttled_total': _AUTH_METRICS['throttled'],")
    lines.append("        'auth_lockouts_total': _AUTH_METRICS['lockouts'],")
    lines.append("        'auth_failures_by_endpoint': dict(sorted(_AUTH_FAILURES_BY_ENDPOINT.items())),")
    lines.append(
        "        'cache_hits_by_endpoint': dict(sorted(_RESPONSE_CACHE_HITS.items())),"
    )
    lines.append(
        "        'cache_misses_by_endpoint': dict(sorted(_RESPONSE_CACHE_MISSES.items())),"
    )
    lines.append(
        "        'task_timeouts_by_endpoint': "
        "dict(sorted(_TASK_TIMEOUT_FAILURES.items())),"
    )
    lines.append("    }")

    # GET /metrics above has served this dashboard-shaped JSON summary
    # since before this endpoint existed -- changing its own response
    # shape now would break any existing consumer already parsing it.
    # But it's exactly the wrong shape for the far more common real
    # consumer of a "/metrics" path by convention: Prometheus (and
    # anything speaking its own text exposition format -- Grafana Agent,
    # VictoriaMetrics, ...) expects "# HELP"/"# TYPE" comments followed by
    # "metric_name value" lines, not a JSON object, and has no way to
    # scrape this app's own task counts without a separate translation
    # sidecar in between. A new, purely additive path -- not a query
    # param or Accept-header branch on GET /metrics itself, which would
    # risk a real scraper's request somehow landing on the JSON branch
    # instead -- lets a real Prometheus config point "metrics_path" here
    # with a one-line scrape-config change, no sidecar required, while
    # leaving GET /metrics itself completely unchanged for whatever
    # already depends on its JSON shape today.
    #
    # No Depends(verify_api_key), matching GET /metrics/GET /health
    # above: a Prometheus scrape target is configured with a fixed URL a
    # scraper hits unattended on a timer, and Prometheus's own scrape
    # config supports only a handful of fixed auth schemes (basic auth, a
    # bearer token) -- not this app's own X-API-Key header -- so requiring
    # it here would make this endpoint unreachable from a real Prometheus
    # instance's default configuration.
    lines.append("")
    lines.append("@app.get('/metrics/prometheus')")
    lines.append("def metrics_prometheus():")
    lines.append("    processing, completed, failed = _task_status_counts()")
    lines.append("    uptime_seconds = time.time() - START_TIME")
    lines.append("    body = (")
    lines.append(
        "        '# HELP notebook_api_tasks_total Total number of "
        "background tasks currently tracked, across every status.\\n'"
    )
    lines.append("        '# TYPE notebook_api_tasks_total gauge\\n'")
    lines.append("        f'notebook_api_tasks_total {len(TASKS)}\\n'")
    lines.append(
        "        '# HELP notebook_api_tasks_processing Number of "
        "background tasks currently processing.\\n'"
    )
    lines.append("        '# TYPE notebook_api_tasks_processing gauge\\n'")
    lines.append("        f'notebook_api_tasks_processing {processing}\\n'")
    lines.append(
        "        '# HELP notebook_api_tasks_completed Number of "
        "background tasks that completed successfully.\\n'"
    )
    lines.append("        '# TYPE notebook_api_tasks_completed gauge\\n'")
    lines.append("        f'notebook_api_tasks_completed {completed}\\n'")
    lines.append(
        "        '# HELP notebook_api_tasks_failed Number of background "
        "tasks that failed.\\n'"
    )
    lines.append("        '# TYPE notebook_api_tasks_failed gauge\\n'")
    lines.append("        f'notebook_api_tasks_failed {failed}\\n'")
    lines.append(
        "        '# HELP notebook_api_tasks_cancelled Number of background "
        "tasks that were cancelled.\\n'"
    )
    lines.append("        '# TYPE notebook_api_tasks_cancelled gauge\\n'")
    lines.append("        f'notebook_api_tasks_cancelled {_cancelled_task_count()}\\n'")
    lines.append(
        "        '# HELP notebook_api_uptime_seconds Seconds since this "
        "process started.\\n'"
    )
    lines.append("        '# TYPE notebook_api_uptime_seconds counter\\n'")
    lines.append("        f'notebook_api_uptime_seconds {uptime_seconds}\\n'")
    # A "status_class" label rather than one metric per distinct status
    # code -- 200/201/404/500/... collapse into the same "2xx"/"4xx"/
    # "5xx" bucket a human skimming a dashboard already reasons in (see
    # _track_http_metrics' own comment above), the same choice
    # deliberately made there. Always emits all five buckets, even ones
    # still at 0 -- like notebook_api_tasks_processing/_completed/_failed
    # above, a series that only appears once its count first goes
    # non-zero would leave a gap at the start of any graph plotting it
    # from this app's own startup, rather than a flat, honest 0.
    lines.append(
        "        '# HELP notebook_api_http_requests_total Total number "
        "of HTTP requests this app has handled, by response status "
        "class.\\n'"
    )
    lines.append(
        "        '# TYPE notebook_api_http_requests_total counter\\n'"
    )
    lines.append("        f'notebook_api_http_requests_total"
                  "{{status_class=\"1xx\"}} "
                  "{_HTTP_METRICS[\"status_1xx\"]}\\n'")
    lines.append("        f'notebook_api_http_requests_total"
                  "{{status_class=\"2xx\"}} "
                  "{_HTTP_METRICS[\"status_2xx\"]}\\n'")
    lines.append("        f'notebook_api_http_requests_total"
                  "{{status_class=\"3xx\"}} "
                  "{_HTTP_METRICS[\"status_3xx\"]}\\n'")
    lines.append("        f'notebook_api_http_requests_total"
                  "{{status_class=\"4xx\"}} "
                  "{_HTTP_METRICS[\"status_4xx\"]}\\n'")
    lines.append("        f'notebook_api_http_requests_total"
                  "{{status_class=\"5xx\"}} "
                  "{_HTTP_METRICS[\"status_5xx\"]}\\n'")
    # A counter, not a Prometheus Summary/Histogram (which this hand-
    # rolled exposition writer -- no prometheus_client dependency
    # anywhere in this generated app -- has no machinery to emit
    # quantiles/buckets for): the "_sum"/"_count" naming convention real
    # Prometheus Summary types already use, so an operator graphing
    # average per-request latency over a window can still do so with
    # rate(notebook_api_http_request_duration_ms_sum[5m]) /
    # rate(notebook_api_http_requests_total{status_class=~".."}[5m]) (or
    # any other status_class-aggregated total), the identical query
    # shape a real Summary's own "_sum"/"_count" pair would support.
    lines.append(
        "        '# HELP notebook_api_http_request_duration_ms_sum "
        "Total accumulated wall-clock time, in milliseconds, spent "
        "handling every HTTP request this app has served.\\n'"
    )
    lines.append(
        "        '# TYPE notebook_api_http_request_duration_ms_sum "
        "counter\\n'"
    )
    lines.append(
        "        f'notebook_api_http_request_duration_ms_sum "
        "{_HTTP_METRICS[\"duration_ms_sum\"]}\\n'"
    )
    # An "outcome" label rather than two separately named metrics -- the
    # same status_class-bucketing choice notebook_api_http_requests_total
    # already makes above, applied to "delivered"/"failed" here instead.
    # Always emits both outcomes, even at 0, for the identical
    # no-gap-at-startup reason every other counter in this function
    # already does. See _WEBHOOK_METRICS' own definition (above, near
    # _HTTP_METRICS) for why automatic deliveries and manual redeliveries
    # are reported as two distinct metrics rather than folded together.
    lines.append(
        "        '# HELP notebook_api_webhook_deliveries_total Total "
        "number of automatic task webhook delivery attempts, by "
        "outcome.\\n'"
    )
    lines.append(
        "        '# TYPE notebook_api_webhook_deliveries_total "
        "counter\\n'"
    )
    lines.append("        f'notebook_api_webhook_deliveries_total"
                  "{{outcome=\"delivered\"}} "
                  "{_WEBHOOK_METRICS[\"delivered\"]}\\n'")
    lines.append("        f'notebook_api_webhook_deliveries_total"
                  "{{outcome=\"failed\"}} "
                  "{_WEBHOOK_METRICS[\"failed\"]}\\n'")
    lines.append(
        "        '# HELP notebook_api_webhook_redeliveries_total Total "
        "number of manual POST /tasks/{task_id}/redeliver-webhook "
        "attempts, by outcome.\\n'"
    )
    lines.append(
        "        '# TYPE notebook_api_webhook_redeliveries_total "
        "counter\\n'"
    )
    lines.append("        f'notebook_api_webhook_redeliveries_total"
                  "{{outcome=\"delivered\"}} "
                  "{_WEBHOOK_METRICS[\"redelivered\"]}\\n'")
    lines.append("        f'notebook_api_webhook_redeliveries_total"
                  "{{outcome=\"failed\"}} "
                  "{_WEBHOOK_METRICS[\"redelivery_failed\"]}\\n'")
    lines.append("    )")
    # One series per deprecated path (a "path" label, the same labelling
    # choice as the "outcome" label above); omitted entirely when nothing
    # is deprecated, rather than a HELP/TYPE header with no samples.
    # Paths are always "/<python identifier>", so need no label escaping.
    lines.append("    if _DEPRECATED_ENDPOINT_CALLS:")
    lines.append(
        "        body += ('# HELP notebook_api_deprecated_endpoint_calls_total "
        "Total number of requests to each endpoint marked deprecated.\\n'"
    )
    lines.append(
        "                 '# TYPE notebook_api_deprecated_endpoint_calls_total "
        "counter\\n')"
    )
    lines.append(
        "        for path, count in sorted(_DEPRECATED_ENDPOINT_CALLS.items()):"
    )
    lines.append(
        "            body += f'notebook_api_deprecated_endpoint_calls_total"
        "{{path=\"{path}\"}} {count}\\n'"
    )
    lines.append(
        "        body += ('# HELP notebook_api_deprecated_endpoint_rejections_total "
        "Total number of requests to each deprecated endpoint answered 410 "
        "Gone instead of being served.\\n'"
    )
    lines.append(
        "                 '# TYPE notebook_api_deprecated_endpoint_rejections_total "
        "counter\\n')"
    )
    lines.append(
        "        for path, count in sorted(_DEPRECATED_ENDPOINT_REJECTIONS.items()):"
    )
    lines.append(
        "            body += f'notebook_api_deprecated_endpoint_rejections_total"
        "{{path=\"{path}\"}} {count}\\n'"
    )
    # Only endpoints that have actually timed out appear (a counter
    # created on first timeout), with HELP/TYPE emitted once any has.
    lines.append("    for _name, _key, _help in (")
    lines.append("        ('notebook_api_endpoint_requests_total', 'requests', 'Total HTTP requests, by route.'),")
    lines.append("        ('notebook_api_endpoint_errors_total', 'errors_5xx', 'Total 5xx responses, by route.'),")
    lines.append("        ('notebook_api_endpoint_duration_ms_sum', 'duration_ms_sum', 'Accumulated handling time in milliseconds, by route.'),")
    lines.append("    ):")
    lines.append("        if _ENDPOINT_METRICS:")
    lines.append("            body += f'# HELP {_name} {_help}\\n# TYPE {_name} counter\\n'")
    lines.append("            for _path, _entry in sorted(_ENDPOINT_METRICS.items()):")
    lines.append("                body += f'{_name}{{route=\"{_path}\"}} {_entry[_key]}\\n'")
    lines.append("    def _histogram(_name, _help, _series):")
    lines.append("        _out = f'# HELP {_name} {_help}\\n# TYPE {_name} histogram\\n'")
    lines.append("        for _labels, _counts, _total in _series:")
    lines.append("            _running = 0")
    lines.append("            for _bound, _count in zip(list(_LATENCY_BUCKETS_MS) + ['+Inf'], _counts):")
    lines.append("                _running += _count")
    lines.append("                _out += f'{_name}_bucket{{{_labels}{\",\" if _labels else \"\"}le=\"{_bound}\"}} {_running}\\n'")
    lines.append("            _braces = f'{{{_labels}}}' if _labels else ''")
    lines.append("            _out += f'{_name}_count{_braces} {_running}\\n{_name}_sum{_braces} {_total}\\n'")
    lines.append("        return _out")
    lines.append("    body += _histogram('notebook_api_http_request_latency_ms', 'HTTP request latency in milliseconds (all routes).', [('', _HTTP_METRICS['latency'], _HTTP_METRICS['duration_ms_sum'])])")
    lines.append("    if _ENDPOINT_METRICS:")
    lines.append("        body += _histogram('notebook_api_endpoint_latency_ms', 'HTTP request latency in milliseconds, by route.', [(f'route=\"{_p}\"', _e['latency'], _e['duration_ms_sum']) for _p, _e in sorted(_ENDPOINT_METRICS.items())])")
    lines.append("    _exec = execution_metrics()")
    lines.append("    body += '# HELP notebook_api_isolated_executions_total Finished isolated notebook calls, by outcome.\\n# TYPE notebook_api_isolated_executions_total counter\\n'")
    lines.append("    for _outcome, _n in sorted(_exec['outcomes'].items()):")
    lines.append("        body += f'notebook_api_isolated_executions_total{{outcome=\"{_outcome}\"}} {_n}\\n'")
    lines.append("    _wait = _exec['queue_wait']")
    lines.append("    body += '# HELP notebook_api_isolated_queue_wait_seconds Time calls waited for the serialized isolated-call slot.\\n# TYPE notebook_api_isolated_queue_wait_seconds histogram\\n'")
    lines.append("    _running = 0")
    lines.append("    for _bound, _n in zip(list(_wait['bounds']) + ['+Inf'], _wait['buckets']):")
    lines.append("        _running += _n")
    lines.append("        body += f'notebook_api_isolated_queue_wait_seconds_bucket{{le=\"{_bound}\"}} {_running}\\n'")
    lines.append("    body += f'notebook_api_isolated_queue_wait_seconds_count {_running}\\nnotebook_api_isolated_queue_wait_seconds_sum {_wait[\"sum\"]}\\n'")
    lines.append("    body += f'# HELP notebook_api_isolated_queue_rejected_total Calls refused because their deadline passed while queued.\\n# TYPE notebook_api_isolated_queue_rejected_total counter\\nnotebook_api_isolated_queue_rejected_total {_wait[\"rejected\"]}\\n'")
    lines.append("    if _REQUEST_TIMEOUTS:")
    lines.append(
        "        body += ('# HELP notebook_api_request_timeouts_total Total "
        "number of requests answered 504 by NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS, "
        "by endpoint.\\n'"
    )
    lines.append(
        "                 '# TYPE notebook_api_request_timeouts_total counter\\n')"
    )
    lines.append("        for path, count in sorted(_REQUEST_TIMEOUTS.items()):")
    lines.append(
        "            body += f'notebook_api_request_timeouts_total"
        "{{path=\"{path}\"}} {count}\\n'"
    )
    for counter, metric, help_text in (
        ("_RESPONSE_CACHE_HITS", "notebook_api_cache_hits_total",
         "Total number of requests answered from a cache directive response cache, by endpoint."),
        ("_RESPONSE_CACHE_MISSES", "notebook_api_cache_misses_total",
         "Total number of cache-directive requests that ran the notebook function, by endpoint."),
    ):
        lines.append(f"    if {counter}:")
        lines.append(f"        body += '# HELP {metric} {help_text}\\n# TYPE {metric} counter\\n'")
        lines.append(f"        for path, count in sorted({counter}.items()):")
        lines.append(
            f"            body += f'{metric}"
            "{{path=\"{path}\"}} {count}\\n'"
        )
    for _metric, _help, _key in (
        ("notebook_api_auth_failures_total", "Requests rejected for a missing or invalid API key.", "failures"),
        ("notebook_api_auth_throttled_total", "Requests refused with 429 because their client had too many failed authentication attempts.", "throttled"),
        ("notebook_api_auth_lockouts_total", "Times a client reached the failed-authentication limit and was locked out for the rest of its window.", "lockouts"),
    ):
        lines.append(f"    body += '# HELP {_metric} {_help}\\n# TYPE {_metric} counter\\n'")
        lines.append(f"    body += f'{_metric} {{_AUTH_METRICS[\"{_key}\"]}}\\n'")
    lines.append("    if _AUTH_FAILURES_BY_ENDPOINT:")
    lines.append("        body += '# HELP notebook_api_auth_failures_by_endpoint_total Failed authentications by route.\\n# TYPE notebook_api_auth_failures_by_endpoint_total counter\\n'")
    lines.append("        for path, count in sorted(_AUTH_FAILURES_BY_ENDPOINT.items()):")
    lines.append("            body += f'notebook_api_auth_failures_by_endpoint_total{{path=\"{path}\"}} {count}\\n'")
    lines.append("    if _ENDPOINT_RATE_LIMITED:")
    lines.append(
        "        body += ('# HELP notebook_api_endpoint_rate_limited_total Total "
        "number of requests answered 429 by a per-endpoint rate-limit directive, "
        "by endpoint.\\n'"
    )
    lines.append(
        "                 '# TYPE notebook_api_endpoint_rate_limited_total counter\\n')"
    )
    lines.append("        for path, count in sorted(_ENDPOINT_RATE_LIMITED.items()):")
    lines.append(
        "            body += f'notebook_api_endpoint_rate_limited_total"
        "{{path=\"{path}\"}} {count}\\n'"
    )
    lines.append("    if _TASK_TIMEOUT_FAILURES:")
    lines.append(
        "        body += ('# HELP notebook_api_task_timeouts_total Total number "
        "of background tasks that failed by exceeding their execution "
        "timeout, by endpoint.\\n'"
    )
    lines.append(
        "                 '# TYPE notebook_api_task_timeouts_total counter\\n')"
    )
    lines.append(
        "        for path, count in sorted(_TASK_TIMEOUT_FAILURES.items()):"
    )
    lines.append(
        "            body += f'notebook_api_task_timeouts_total"
        "{{path=\"{path}\"}} {count}\\n'"
    )
    # The Prometheus text exposition format's own registered media type --
    # not "text/plain" alone, which a real Prometheus scraper (and
    # promtool's own format validator) does not recognize as this format
    # at all.
    lines.append(
        "    return Response("
        "content=body, media_type='text/plain; version=0.0.4; "
        "charset=utf-8')"
    )

    lines.append("")
    lines.append("@app.get('/uptime')")
    lines.append("def uptime():")

    lines.append("    return {")
    lines.append("        'uptime_seconds': int(time.time() - START_TIME)")
    lines.append("    }")

    lines.append("")
    lines.append("@app.post('/tasks/reset')")
    lines.append("def reset_tasks(_: None = Depends(verify_api_key)):")

    lines.append("    deleted_tasks = len(TASKS)")

    lines.append("    TASKS.clear()")

    lines.append("    return {")
    lines.append("        'deleted_tasks': deleted_tasks")
    lines.append("    }")

    lines.append("")
    lines.append("@app.delete('/tasks/{task_id}')")
    lines.append("def delete_task(task_id: str, _: None = Depends(verify_api_key)):")

    lines.append("    task = TASKS.get(task_id)")
    lines.append("")
    lines.append("    if task is None:")
    lines.append("        raise HTTPException(")
    lines.append("            status_code=404,")
    lines.append("            detail=f'Task {task_id} not found'")
    lines.append("        )")
    lines.append("")
    # Confirmed exploitable before this: deleting a still-processing task
    # popped its TASKS entry immediately, but the background task itself
    # kept running -- there is no way to actually cancel work already
    # handed to anyio.to_thread.run_sync/asyncio. When it eventually
    # finished, _run_background_task's own TASKS[task_id][...] write (see
    # below) raised a bare KeyError against the now-missing entry, an
    # unhandled exception in a fire-and-forget asyncio task that's
    # silently swallowed rather than surfaced anywhere -- permanently
    # losing that task's real result or error with nothing to show for
    # it. Rejecting the delete outright while a task is still processing
    # (mirroring the 503 MAX_PENDING_TASKS already returns for "try again
    # once some have completed") gives a caller an actionable answer
    # instead of a delete that "succeeds" while quietly corrupting the
    # task it just claimed to remove.
    lines.append("    if task.get('status') == 'processing':")
    lines.append("        raise HTTPException(")
    lines.append("            status_code=409,")
    lines.append("            detail=(")
    lines.append(
        "                f'Task {task_id} is still processing and cannot be '"
    )
    lines.append(
        "                'deleted -- wait for it to complete or fail first'"
    )
    lines.append("            ),")
    lines.append("        )")
    lines.append("")
    lines.append("    deleted_task = TASKS.pop(task_id)")

    lines.append("    return {")
    lines.append("        'message': 'Task deleted',")
    lines.append("        'task_id': task_id,")
    lines.append("        'status': deleted_task.get('status')")
    lines.append("    }")

    lines.append("")
    # A task's own automatic webhook delivery (see _deliver_task_webhook
    # below) already retries WEBHOOK_MAX_RETRIES times with backoff -- but
    # that's still bounded, and finite, by design (an unbounded retry loop
    # would hold this app's own limited worker-thread pool hostage to
    # however long a caller's receiver stays down). Before this endpoint,
    # a caller whose receiver was unreachable (a deploy, an outage) for
    # longer than every automatic retry combined had no way to ever get
    # that webhook short of resubmitting the entire background task from
    # scratch -- discarding a real, already-computed result or error
    # (still sitting right there in TASKS[task_id]) purely to get it
    # delivered a second time. This instead redelivers the task's own
    # already-recorded outcome, verbatim, to the exact callback_url it was
    # originally submitted with -- no re-execution of the notebook
    # function itself, so it works identically whether that function was
    # idempotent or not.
    lines.append("@app.post('/tasks/{task_id}/redeliver-webhook')")
    lines.append(
        "async def redeliver_task_webhook(task_id: str, "
        "_: None = Depends(verify_api_key)):"
    )

    lines.append("    task = TASKS.get(task_id)")
    lines.append("")
    lines.append("    if task is None:")
    lines.append("        raise HTTPException(")
    lines.append("            status_code=404,")
    lines.append("            detail=f'Task {task_id} not found'")
    lines.append("        )")
    lines.append("")
    # A task's own eventual "result"/"error" only exists once it's left
    # 'processing' -- the same reason DELETE /tasks/{task_id} above
    # already refuses to act on one that hasn't. There is nothing to
    # redeliver yet, not merely a delivery that hasn't been attempted.
    lines.append("    if task.get('status') == 'processing':")
    lines.append("        raise HTTPException(")
    lines.append("            status_code=409,")
    lines.append("            detail=(")
    lines.append(
        "                f'Task {task_id} is still processing -- there is '"
    )
    lines.append(
        "                'no recorded result or error to redeliver yet'"
    )
    lines.append("            ),")
    lines.append("        )")
    lines.append("")
    # 'callback_url' is None for a task that was never submitted with one
    # in the first place (a plain, polling-only caller) -- redelivering a
    # webhook it never asked for isn't a delivery failure to retry, it's a
    # different request entirely, so this is rejected the same 400 way
    # POST /{func_name}'s own callback_url validation already rejects a
    # malformed one at submission time, rather than silently doing
    # nothing.
    lines.append("    callback_url = task.get('callback_url')")
    lines.append("    if not callback_url:")
    lines.append("        raise HTTPException(")
    lines.append("            status_code=400,")
    lines.append("            detail=(")
    lines.append(
        "                f'Task {task_id} was not submitted with a '"
    )
    lines.append(
        "                'callback_url -- there is no webhook to redeliver'"
    )
    lines.append("            ),")
    lines.append("        )")
    lines.append("")
    # Rebuilt from the task's own already-recorded outcome, not replayed
    # from anywhere else -- the identical {'task_id', 'status', 'result'}/
    # {'task_id', 'status', 'error'} shape _run_background_task's own two
    # completion branches already build for the automatic delivery this
    # mirrors, so a receiver can't tell a redelivered webhook apart from
    # the original one except by it arriving a second time.
    lines.append("    if task.get('status') == 'completed':")
    lines.append("        payload = {")
    lines.append("            'task_id': task_id,")
    lines.append("            'status': 'completed',")
    lines.append("            'result': task.get('result'),")
    lines.append("        }")
    lines.append("    else:")
    lines.append("        payload = {")
    lines.append("            'task_id': task_id,")
    lines.append("            'status': task.get('status'),")
    lines.append("            'error': task.get('error'),")
    lines.append("        }")
    lines.append("")
    # Off this coroutine's own event loop for the identical reason every
    # other call site of _deliver_task_webhook already is (see its own
    # docstring below) -- an operator triggering a manual redelivery is no
    # less able to stall every other concurrent request on a slow/hung
    # receiver than the automatic path already was.
    lines.append("    webhook_result = await anyio.to_thread.run_sync(")
    lines.append("        _deliver_task_webhook, callback_url, payload")
    lines.append("    )")
    # Tracked separately from _WEBHOOK_METRICS' own 'delivered'/'failed'
    # pair (the three automatic call sites inside _run_background_task
    # above) -- a manual redelivery is a distinct operational signal
    # ("my receiver has been flaky enough that I've had to redeliver N
    # times") from "N automatic deliveries have failed outright", so
    # folding the two together would obscure both. See _WEBHOOK_METRICS'
    # own definition above for the full rationale.
    lines.append(
        "    _WEBHOOK_METRICS["
        "'redelivered' if webhook_result['delivered'] else 'redelivery_failed'"
        "] += 1"
    )
    # Guarded by 'task_id in TASKS' for the identical race
    # _run_background_task's own post-delivery writes already guard
    # against: DELETE /tasks/{task_id} refuses a still-processing task,
    # but this task is already completed/failed by the time we get here,
    # so a concurrent delete can legitimately remove it while this
    # redelivery's own (possibly slow, possibly retried) HTTP call is
    # still in flight.
    lines.append("    if task_id in TASKS:")
    lines.append("        TASKS[task_id]['webhook'] = webhook_result")
    lines.append(
        "        TASKS[task_id]['webhook_redelivery_count'] = ("
        "TASKS[task_id].get('webhook_redelivery_count', 0) + 1"
        ")"
    )
    lines.append("        _persist_tasks()")
    lines.append("")
    lines.append("    return {")
    lines.append("        'task_id': task_id,")
    lines.append("        'webhook': webhook_result,")
    lines.append(
        "        'webhook_redelivery_count': "
        "TASKS.get(task_id, {}).get('webhook_redelivery_count', 0),"
    )
    lines.append("    }")

    lines.append("")
    # redeliver_task_webhook above resends a finished task's own
    # already-recorded result/error, verbatim -- deliberately never
    # re-running the notebook function itself (see its own comment
    # above). That leaves a real gap for a task that actually *failed*:
    # there was no way, short of re-submitting POST /{func_name} from
    # scratch with the exact original body, to make this app try the
    # underlying computation again -- and a caller doing that by hand had
    # to have kept the original request body around themselves, since
    # nothing here ever gave it back to them. This instead re-executes the
    # notebook function using '_replay' (recorded at submission time, see
    # its own comment above), under a brand-new task_id -- the failed
    # task itself is left exactly as it was, so its own error stays
    # available for inspection, and a caller can tell a retry's own result
    # apart from the original failure it retried.
    lines.append("@app.post('/tasks/{task_id}/retry')")
    lines.append(
        "async def retry_task(task_id: str, background_tasks: "
        "BackgroundTasks, force: bool = False, "
        "_: None = Depends(verify_api_key)):"
    )

    lines.append("    task = TASKS.get(task_id)")
    lines.append("")
    lines.append("    if task is None:")
    lines.append("        raise HTTPException(")
    lines.append("            status_code=404,")
    lines.append("            detail=f'Task {task_id} not found'")
    lines.append("        )")
    lines.append("")
    # Only a *failed* task may be retried -- a still-'processing' task has
    # nothing to retry yet (mirroring DELETE/redeliver-webhook's own
    # "still processing" 409 above), and a 'completed' one already
    # succeeded, so retrying it would silently re-run a notebook function
    # that already did its job once, which is very likely not idempotent
    # (the exact class of function LONG_RUNNING_KEYWORDS routes here in
    # the first place: train/process/generate/embed/scrape).
    lines.append("    if task.get('status') != 'failed':")
    lines.append("        raise HTTPException(")
    lines.append("            status_code=409,")
    lines.append("            detail=(")
    lines.append(
        "                f\"Task {task_id} has status "
        "{task.get('status')!r} -- only a failed task can be retried\""
    )
    lines.append("            ),")
    lines.append("        )")
    lines.append("")
    # A task submitted before this endpoint existed (or one that is
    # itself the *result* of an earlier retry -- see 'retried_from' below,
    # never itself given its own '_replay') has no recorded inputs to
    # replay. Distinct from the 404/409 cases above: the task is real and
    # really did fail, there is simply nothing here to re-execute it with.
    # A task that failed by exceeding its own execution timeout ("timed_out")
    # will almost certainly time out again -- a retry just re-runs the same
    # slow notebook function (and whatever side effects it has) for the
    # full limit a second time. Refused with 409 unless the caller opts in
    # with ?force=true (e.g. after raising the timeout, or knowing the
    # slowness was transient); any other failure retries exactly as before.
    lines.append("    if task.get('timed_out') and not force:")
    lines.append("        raise HTTPException(")
    lines.append("            status_code=409,")
    lines.append("            detail=(")
    lines.append(
        "                f'Task {task_id} failed by exceeding its execution "
        "timeout; retrying would most likely time out again. Pass "
        "?force=true to retry anyway.'"
    )
    lines.append("            ),")
    lines.append("        )")
    lines.append("")
    lines.append("    replay = task.get('_replay')")
    lines.append("    if replay is None:")
    lines.append("        raise HTTPException(")
    lines.append("            status_code=409,")
    lines.append("            detail=(")
    lines.append(
        "                f'Task {task_id} has no recorded inputs to '"
    )
    lines.append(
        "                'retry -- it may predate this endpoint'"
    )
    lines.append("            ),")
    lines.append("        )")
    lines.append("")
    # A retry is a brand-new submission in every way that matters -- same
    # MAX_PENDING_TASKS admission check POST /{func_name} itself already
    # enforces (a retry storm must not be able to bypass it), same lazy
    # eviction sweep first -- and the identical _TASKS_ADMISSION_LOCK
    # that endpoint's own admission check/insert are held under (see that
    # lock's own definition above for the race this closes): retry_task
    # is `async def`, so it never races against *itself* the way a
    # synchronous, threadpool-run endpoint could, but it mutates this
    # same TASKS dict the synchronous submission endpoint does, so both
    # must still serialize against each other.
    lines.append("    with _TASKS_ADMISSION_LOCK:")
    lines.append("        _evict_expired_tasks()")
    lines.append("        if len(TASKS) >= MAX_PENDING_TASKS:")
    lines.append("            raise HTTPException(")
    lines.append("                status_code=503,")
    lines.append("                detail=(")
    lines.append(
        "                    f'Too many pending background tasks (limit '"
    )
    lines.append(
        "                    f'{MAX_PENDING_TASKS}); try again once some have '"
    )
    lines.append("                    'finished.'")
    lines.append("                ),")
    lines.append("            )")
    lines.append("")
    # Looked up by name on notebook_module again, rather than trusting
    # anything cached from the original submission -- the same
    # "resolve fresh, don't assume it's unchanged" reasoning
    # notebook_module's own docstring already carries elsewhere in this
    # file. Still inside the same lock -- a plain getattr, no I/O, so
    # holding the lock across it is not a meaningful cost.
    lines.append("        func = getattr(notebook_module, replay['func_name'], None)")
    lines.append("        if func is None:")
    lines.append("            raise HTTPException(")
    lines.append("                status_code=500,")
    lines.append("                detail=(")
    lines.append(
        "                    f\"Task {task_id}'s own function "
        "{replay['func_name']!r} no longer exists in this deployment\""
    )
    lines.append("                ),")
    lines.append("            )")
    lines.append("")
    lines.append("        new_task_id = uuid.uuid4().hex")
    lines.append("        callback_url = task.get('callback_url')")
    lines.append("        TASKS[new_task_id] = {")
    lines.append("            'status': 'processing',")
    lines.append("            'created_at': time.time(),")
    lines.append("            'callback_url': callback_url,")
    lines.append("            'request_id': _request_id_var.get()[:128],")
    # 'retried_from' is left in the caller-facing shape on purpose (unlike
    # '_replay') -- it is exactly the kind of lineage a caller polling
    # GET /tasks/{new_task_id} benefits from seeing: which original,
    # now-failed task this one is a re-run of.
    lines.append("            'retried_from': task_id,")
    lines.append("            '_replay': replay,")
    lines.append("        }")
    lines.append(
        "    background_tasks.add_task(_run_background_task, func, "
        "new_task_id, *replay['args'], callback_url=callback_url, "
        "**replay['kwargs'])"
    )
    lines.append("    return {")
    lines.append("        'task_id': new_task_id,")
    lines.append("        'status': 'processing',")
    lines.append("        'retried_from': task_id,")
    lines.append("    }")

    lines.append("")
    # Whether `url`'s own hostname resolves to a non-public address (or
    # doesn't resolve at all) -- the identical private/loopback/link-
    # local/reserved/multicast/unspecified check POST /api/notebooks/
    # import-url's own _reject_unsafe_import_url_host (backend/routes/
    # upload.py) already applies to a caller-supplied URL *that dashboard*
    # fetches, reused here for the identical shape of risk: a caller-
    # supplied URL *this compiled app* fetches. The scheme check just
    # above this function (rejecting "file://", "gopher://", ...) already
    # stops one request-forgery vector; it does nothing to stop a
    # perfectly valid http(s) URL whose host is
    # "http://169.254.169.254/" (a cloud metadata endpoint reachable from
    # inside this app's own deployment, not the caller's) or
    # "http://localhost:<internal-port>/" -- confirmed exploitable before
    # this: a caller-supplied ?callback_url= pointing at either turned
    # this app's own background-task delivery into an open proxy into
    # infrastructure only its own network can reach, since nothing here
    # ever inspected where the hostname actually resolved to.
    #
    # A resolution failure (an unroutable, typo'd, or since-deleted host)
    # is also treated as unsafe rather than merely "will fail to
    # deliver": the alternative -- letting socket.gaierror propagate --
    # would need its own handling at every call site below, for no
    # benefit over just reporting it the same way a private address is.
    lines.extend(_WEBHOOK_GUARD_SOURCE.splitlines())
    lines.append("")
    # Delivers a single best-effort (well, WEBHOOK_MAX_RETRIES-effort) POST
    # of `payload` (the finished task's own TASKS record: status/result, or
    # status/error) to `callback_url`, so a caller can opt out of polling
    # get_task/wait_for_task for a background task's completion.
    # Deliberately synchronous (urllib, not an async HTTP client) -- called
    # only from inside anyio.to_thread.run_sync below, the same
    # worker-thread pattern a plain (non-async) notebook function itself
    # already runs under, for the identical reason: it must never block
    # this app's single event loop for up to WEBHOOK_TIMEOUT_SECONDS
    # waiting on a caller-controlled endpoint that might be slow or
    # unresponsive. Any failure (a DNS failure, connection refused, a
    # non-2xx response, a timeout) never raises out of here -- delivery is
    # never allowed to affect the task's own real result, which is already
    # durably recorded in TASKS by the time this is ever called -- but,
    # unlike before, it's no longer silently swallowed either: this now
    # returns a plain dict ({'delivered', 'attempts', 'status_code',
    # 'error'}) describing exactly what happened, which _run_background_task
    # below records onto the task's own TASKS entry as its 'webhook' field.
    # Before this, a caller who chose ?callback_url= over polling
    # get_task/wait_for_task had no way to ever discover that delivery
    # itself had failed (a typo'd host, a receiver that's down, one that
    # keeps rejecting the signed body with 401) short of noticing the
    # webhook they were expecting simply never arrived and guessing why --
    # GET /tasks/{task_id} (which returns this exact record unmodified)
    # now answers that directly, without requiring the caller to also stand
    # up their own delivery logging just to debug it.
    #
    # When WEBHOOK_SECRET is configured, the request also carries an
    # X-Webhook-Signature: sha256=<hex hmac> header -- computed over the
    # exact same `body` bytes being sent, using hmac.compare_digest's own
    # module (already imported above for API-key comparison) rather than
    # a second, separate crypto dependency. digestmod is passed as the
    # plain string "sha256" specifically so this needs no `import
    # hashlib` of its own: hmac.new resolves a string digestmod via
    # hashlib.new internally. A receiving endpoint recomputes the same
    # HMAC over the raw body it received (using the identical shared
    # secret) and compares it against this header -- via
    # hmac.compare_digest, never `==`, for the same timing-attack reason
    # verify_api_key below already uses it -- to confirm both that the
    # request actually came from this app and that the body wasn't
    # altered in transit, the same X-Hub-Signature-256 contract GitHub/
    # Stripe webhooks already use. Omitted entirely when WEBHOOK_SECRET
    # is empty (the default), so an existing receiver that predates this
    # feature keeps working unmodified.
    # urlopen follows redirects on its own, and only the original callback_url
    # was checked above: a public URL answering 302 to an internal address
    # (cloud metadata, localhost) made the app request it. Webhook requests
    # are marked, and this installed handler re-checks every redirect target
    # for them; any other urllib use in the process behaves as before.
    lines.append("class _WebhookRedirectGuard(urllib.request.HTTPRedirectHandler):")
    lines.append("    def redirect_request(self, req, fp, code, msg, headers, newurl):")
    lines.append("        if getattr(req, '_notebook_webhook', False) and (")
    lines.append("            urlparse(newurl).scheme not in ('http', 'https')")
    lines.append("            or _is_unsafe_webhook_host(newurl)")
    lines.append("        ):")
    lines.append("            raise urllib.error.HTTPError(")
    lines.append("                req.full_url, code,")
    lines.append("                'redirect to a non-public address refused',")
    lines.append("                headers, fp,")
    lines.append("            )")
    lines.append("        return super().redirect_request(req, fp, code, msg, headers, newurl)")
    lines.append("")
    lines.append("urllib.request.install_opener(urllib.request.build_opener(")
    lines.append("    _WebhookRedirectGuard(), _WebhookHTTPHandler(), _WebhookHTTPSHandler()))")
    lines.append("")
    lines.append("def _deliver_task_webhook(callback_url, payload):")
    lines.append("    attempt = 0")
    # Re-checked here, not just once at task-submission time (see the
    # scheme validation above this function's own call site) -- delivery
    # can happen an arbitrary amount of time after submission (a slow
    # notebook function, a retried task, a manual POST
    # /tasks/{task_id}/redeliver-webhook long after the original request),
    # during which the same hostname could have started resolving
    # somewhere unsafe (DNS rebinding, or simply a record changing) even
    # though it looked fine when first validated. Every delivery path
    # (the original completion, a retried task's own eventual completion,
    # and a manual redeliver) all funnel through this one function, so
    # checking it here protects all three without needing its own copy of
    # this check in each of them.
    lines.append("    if _is_unsafe_webhook_host(callback_url):")
    lines.append("        return {")
    lines.append("            'delivered': False,")
    lines.append("            'attempts': 0,")
    lines.append("            'status_code': None,")
    lines.append(
        "            'error': 'callback_url resolves to a non-public "
        "address; refusing to deliver',"
    )
    lines.append("        }")
    lines.append("    try:")
    lines.append("        body = json.dumps(payload).encode('utf-8')")
    lines.append("        headers = {'Content-Type': 'application/json'}")
    lines.append("        if WEBHOOK_SECRET:")
    lines.append("            signature = hmac.new(")
    lines.append(
        "                WEBHOOK_SECRET.encode('utf-8'), body, 'sha256'"
    )
    lines.append("            ).hexdigest()")
    lines.append(
        "            headers['X-Webhook-Signature'] = f'sha256={signature}'"
    )
    # attempt/while loop below: WEBHOOK_MAX_RETRIES (0 by default,
    # preserving the previous single-best-effort-attempt behavior
    # exactly) additional tries after a retryable failure -- a
    # network-level error (connection refused, DNS failure,
    # WEBHOOK_TIMEOUT_SECONDS itself elapsing, caught by the
    # (URLError, OSError) branch below) or a 429/5xx HTTPError, the same
    # class of transient failure a real receiving endpoint's own
    # restart/deploy/overload would produce. A 4xx HTTPError other than
    # 429 returns immediately without retrying at all: the receiver
    # deliberately rejected this exact, unchanged request, so retrying it
    # again can only ever fail the same way. Still runs entirely inside
    # the worker thread already backing this one delivery (see
    # _run_background_task's own anyio.to_thread.run_sync call site) --
    # every retry (and the time.sleep between them) stays off this app's
    # single event loop, the identical reason a single attempt already
    # never blocked it.
    #
    # `attempt > 0` re-checks _is_unsafe_webhook_host on every retry, not
    # just the one check already made above before this loop starts.
    # Confirmed exploitable before this: that single check only ever
    # protected the *first* connection attempt -- WEBHOOK_MAX_RETRIES
    # additional ones can each follow an exponential-backoff/Retry-After
    # time.sleep of up to 30 seconds (capped below), a real window for a
    # DNS record a caller fully controls (their own callback_url's own
    # domain) to start resolving somewhere unsafe between one retry and
    # the next -- the exact "DNS rebinding" scenario this function's own
    # comment already names as the reason redelivery/retry re-checks at
    # all, just not yet applied *within* one already-in-progress retry
    # loop, only across separate top-level calls to this function
    # (the original completion, a later manual redeliver, a retried
    # task's own eventual completion). Skipped on the very first
    # iteration (`attempt == 0`) since that one is already covered by the
    # check immediately above, with no sleep in between to matter.
    lines.append("        while True:")
    lines.append("            if attempt > 0 and _is_unsafe_webhook_host(callback_url):")
    lines.append("                return {")
    lines.append("                    'delivered': False,")
    lines.append("                    'attempts': attempt + 1,")
    lines.append("                    'status_code': None,")
    lines.append(
        "                    'error': 'callback_url resolves to a "
        "non-public address; refusing to deliver',"
    )
    lines.append("                }")
    lines.append("            try:")
    lines.append("                request = urllib.request.Request(")
    lines.append("                    callback_url,")
    lines.append("                    data=body,")
    lines.append("                    headers=headers,")
    lines.append("                    method='POST',")
    lines.append("                )")
    lines.append("                request._notebook_webhook = True")
    lines.append("                response = urllib.request.urlopen(")
    lines.append("                    request, timeout=WEBHOOK_TIMEOUT_SECONDS")
    lines.append("                )")
    lines.append("                status_code = response.status")
    lines.append("                response.close()")
    lines.append("                return {")
    lines.append("                    'delivered': True,")
    lines.append("                    'attempts': attempt + 1,")
    lines.append("                    'status_code': status_code,")
    lines.append("                    'error': None,")
    lines.append("                }")
    lines.append("            except urllib.error.HTTPError as e:")
    lines.append("                retryable = e.code == 429 or e.code >= 500")
    lines.append(
        "                if not retryable or attempt >= WEBHOOK_MAX_RETRIES:"
    )
    lines.append("                    return {")
    lines.append("                        'delivered': False,")
    lines.append("                        'attempts': attempt + 1,")
    lines.append("                        'status_code': e.code,")
    lines.append("                        'error': str(e),")
    lines.append("                    }")
    # A 429's own Retry-After header (RFC 9110 -- seconds, or an HTTP
    # date; only the seconds form is honored here, the same bounded
    # subset _enforce_rate_limit's own 429 responses always send rather
    # than a date) takes priority over the computed exponential backoff
    # below when present and parseable -- the receiving endpoint told
    # this app exactly how long to wait, the identical "honor Retry-After
    # instead of guessing" behavior the generated SDK clients' own
    # wait_for_task/waitForTask retry loop already gives a 429 response.
    lines.append(
        "                retry_after = "
        "e.headers.get('Retry-After') if e.headers else None"
    )
    lines.append("                try:")
    lines.append(
        "                    delay = "
        "float(retry_after) if retry_after is not None else None"
    )
    lines.append("                except ValueError:")
    lines.append("                    delay = None")
    lines.append("            except (urllib.error.URLError, OSError) as e:")
    lines.append("                if attempt >= WEBHOOK_MAX_RETRIES:")
    lines.append("                    return {")
    lines.append("                        'delivered': False,")
    lines.append("                        'attempts': attempt + 1,")
    lines.append("                        'status_code': None,")
    lines.append("                        'error': str(e),")
    lines.append("                    }")
    lines.append("                delay = None")
    lines.append("            if delay is None:")
    lines.append(
        "                delay = "
        "WEBHOOK_RETRY_BACKOFF_SECONDS * (2 ** attempt)"
    )
    # Capped at 30s regardless of source (a computed backoff that's
    # already grown large after several retries, or a Retry-After value
    # the receiving endpoint itself sent) -- this worker thread is one of
    # this process' limited pool (the same one every synchronous
    # notebook-function endpoint also runs on), so an unbounded wait here
    # is the identical starvation risk TASK_EXECUTION_TIMEOUT_SECONDS
    # already exists to bound elsewhere in this file.
    lines.append("            time.sleep(min(delay, 30))")
    lines.append("            attempt += 1")
    lines.append("    except (urllib.error.URLError, ValueError, OSError) as e:")
    lines.append("        return {")
    lines.append("            'delivered': False,")
    lines.append("            'attempts': attempt + 1,")
    lines.append("            'status_code': None,")
    lines.append("            'error': str(e),")
    lines.append("        }")
    lines.append("")
    # {function_name: seconds} for every *background* function with its own
    # "# notebook-to-api: timeout N" directive -- overriding
    # TASK_EXECUTION_TIMEOUT_SECONDS for that function's tasks, the way the
    # same directive already overrides REQUEST_TIMEOUT_SECONDS on a
    # synchronous endpoint. Looked up by the notebook function's own
    # __name__, so a task re-run via POST /tasks/{task_id}/retry gets the
    # same limit without threading it through every call site.
    task_timeouts = {
        func["name"]: (timeout_overrides or {})[func["name"]]
        for func in functions
        if func["name"] in (timeout_overrides or {})
        and resolve_is_background(func["name"], background_overrides)
    }
    lines.append(f"_TASK_TIMEOUTS = {repr(dict(sorted(task_timeouts.items())))}")
    # Per-endpoint count of background tasks that failed by exceeding their
    # execution timeout -- the background-task counterpart of
    # _REQUEST_TIMEOUTS, reported by GET /metrics and /metrics/prometheus.
    lines.append("_TASK_TIMEOUT_FAILURES = {}")
    lines.append(
        "async def _run_background_task_inner(func, task_id, *args, "
        "callback_url=None, **kwargs):"
    )
    lines.append(
        "    task_limit = _TASK_TIMEOUTS.get("
        "getattr(func, '__name__', None), TASK_EXECUTION_TIMEOUT_SECONDS)"
    )
    lines.append("    func = _shield_exit(func)")
    lines.append("    try:")
    lines.append("        # Calling a plain (non-async) notebook function directly")
    lines.append("        # here would run its entire body synchronously, inline, on")
    lines.append("        # this coroutine -- which is this app's single asyncio")
    lines.append("        # event loop, shared by every other request the process is")
    lines.append("        # handling right now, including completely unrelated ones")
    lines.append("        # like GET /health. Confirmed against a real (non-")
    lines.append("        # TestClient) uvicorn server: a background task doing")
    lines.append("        # nothing but time.sleep(2) froze a concurrent GET /health")
    lines.append("        # for the full 2 seconds -- the exact opposite of what a")
    lines.append("        # 'background' task is supposed to mean, and especially")
    lines.append("        # damaging here since the 'train'/'process'/'generate'/")
    lines.append("        # 'embed'/'scrape' keywords that route a function to a")
    lines.append("        # background task in the first place are routinely slow,")
    lines.append("        # CPU-bound work. anyio.to_thread.run_sync (anyio is")
    lines.append("        # already a transitive dependency of fastapi/starlette --")
    lines.append("        # BackgroundTasks itself is built on it -- not a new one)")
    lines.append("        # runs a synchronous function in a worker thread instead,")
    lines.append("        # so it no longer blocks every other request this server")
    lines.append("        # is handling for its entire duration. An `async def`")
    lines.append("        # notebook function is awaited directly instead, exactly")
    lines.append("        # as before -- it already cooperates with the event loop")
    lines.append("        # on its own and has no need for a worker thread.")
    lines.append("        # anyio.fail_after(None) (TASK_EXECUTION_TIMEOUT_SECONDS'")
    lines.append("        # own default, 0, is falsy -- `0 or None` is None) never")
    lines.append("        # times out at all, preserving the previous unbounded-")
    lines.append("        # execution-time behavior exactly. Given a real timeout,")
    lines.append("        # it raises a plain TimeoutError (caught below) the moment")
    lines.append("        # it elapses. abandon_on_cancel=True on the sync branch is")
    lines.append("        # what actually makes that timeout meaningful there: a real")
    lines.append("        # OS thread already running arbitrary notebook code can't be")
    lines.append("        # forcibly killed, but without this, anyio's own default")
    lines.append("        # (abandon_on_cancel=False) still *blocks this coroutine*")
    lines.append("        # until that thread finishes on its own -- silently")
    lines.append("        # defeating the timeout for the one case (a hung sync call)")
    lines.append("        # it exists to catch. Abandoning it instead frees this")
    lines.append("        # coroutine (and the capacity-limiter slot backing every")
    lines.append("        # other endpoint's own threadpool use) immediately; the")
    lines.append("        # orphaned thread itself still runs to completion")
    lines.append("        # afterward, an unavoidable limit of cooperatively")
    lines.append("        # cancelling arbitrary synchronous code at all.")
    # The slot is taken *outside* the execution timeout: time spent queued
    # behind other calls doesn't count against the task's own limit.
    lines.append("        async with _call_slot():")
    # Recorded once the slot is held: a 'processing' task without started_at
    # is still waiting for capacity, one with it is actually executing.
    lines.append("          if task_id in TASKS:")
    lines.append("              TASKS[task_id]['started_at'] = time.time()")
    lines.append("          _NB_PROGRESS_SINK.set(functools.partial(_record_task_progress, task_id))")
    lines.append("          with anyio.fail_after(task_limit or None):")
    # The scope's own timeout only surfaces as TimeoutError once this block
    # has exited, so a TimeoutError caught inside it was raised by the
    # notebook function itself (a socket or client library timing out). It
    # used to be recorded as "Task exceeded its Ns execution timeout" with
    # timed_out=True, hiding the real error and, with no limit set, naming a
    # limit that does not exist.
    lines.append("            try:")
    lines.append("                _entry = _TASK_CANCEL.get(task_id)")
    lines.append("                _is_async_func = inspect.isasyncgenfunction(func) or inspect.iscoroutinefunction(func)")
    lines.append("                if inspect.isasyncgenfunction(func) and not (ISOLATE_EXECUTION and _entry is not None):")
    lines.append("                    result = await _drain_async_gen(func(*args, **kwargs))")
    lines.append("                elif inspect.iscoroutinefunction(func) and not (ISOLATE_EXECUTION and _entry is not None):")
    lines.append("                    result = await func(*args, **kwargs)")
    lines.append("                else:")
    lines.append("                    if ISOLATE_EXECUTION and _entry is not None:")
    lines.append("                        def _note_pid(pid, _entry=_entry):")
    lines.append("                            _entry['pid'] = pid")
    lines.append("                        _task_call = functools.partial(func, *args, **kwargs)")
    lines.append("                        if _is_async_func:")
    lines.append("                            _task_call = functools.partial(_async_in_child, _task_call)")
    lines.append("                        def _run_isolated_task(_entry=_entry, _call=_task_call):")
    lines.append("                            try:")
    lines.append("                                return _isolated_call(_call, task_limit, _entry['event'], _note_pid)")
    lines.append("                            finally:")
    lines.append("                                _entry['reaped'].set()")
    lines.append("                        result = await _run_in_thread(_run_isolated_task)")
    lines.append("                    else:")
    lines.append("                        result = await _run_in_thread(")
    lines.append("                            functools.partial(func, *args, **kwargs)")
    lines.append("                        )")
    lines.append("            except TimeoutError as _own_timeout:")
    lines.append("                raise RuntimeError(_error_text(_own_timeout) or 'TimeoutError') from _own_timeout")
    lines.append("        # jsonable_encoder both validates that `result` is")
    lines.append("        # actually something GET /tasks/{task_id} -- and GET")
    lines.append("        # /tasks, which returns *every* task in one response --")
    lines.append("        # can serialize, and converts common library-native")
    lines.append("        # return types (numpy arrays, pandas DataFrames, ...)")
    lines.append("        # into plain JSON-safe data first. Without this, a")
    lines.append("        # background function returning one of those -- an")
    lines.append("        # entirely ordinary thing for the 'train'/'process'/")
    lines.append("        # 'generate'/'embed'/'scrape' keywords that route a")
    lines.append("        # function here in the first place -- marked the task")
    lines.append("        # 'completed' with an unserializable result, which then")
    lines.append("        # crashed every subsequent GET /tasks/{task_id} for it,")
    lines.append("        # and GET /tasks entirely (for every task, not just this")
    lines.append("        # one), the moment FastAPI's own response serialization")
    lines.append("        # ran into it.")
    lines.append("        try:")
    lines.append("            result = _json_safe(jsonable_encoder(_json_safe(result)))")
    lines.append("        except Exception as _encode_error:")
    lines.append("            raise ValueError(")
    lines.append("                f\"'{getattr(func, '__name__', 'task')}' returned a value that \"")
    lines.append("                f\"is not JSON-serializable: {_unserializable_reason(result, _encode_error)}\"")
    lines.append("            ) from _encode_error")
    lines.append("        if MAX_TASK_RESULT_BYTES > 0:")
    lines.append("            try:")
    lines.append("                _too_big = _json_size_exceeds(result, MAX_TASK_RESULT_BYTES)")
    lines.append("            except (TypeError, ValueError) as _size_error:")
    lines.append("                raise ValueError(")
    lines.append("                    f\"'{getattr(func, '__name__', 'task')}' returned a value that \"")
    lines.append("                    f\"is not JSON-serializable: {_size_error}\"")
    lines.append("                ) from _size_error")
    lines.append("            if _too_big:")
    lines.append("                raise ValueError(")
    lines.append("                    f\"'{getattr(func, '__name__', 'task')}' result is larger than \"")
    lines.append("                    f\"NOTEBOOK_API_MAX_TASK_RESULT_BYTES={MAX_TASK_RESULT_BYTES} bytes and was not stored\"")
    lines.append("                )")
    lines.append("        _nb_check_result(func, result)")
    # `task_id in TASKS` rather than an unconditional TASKS[task_id][...]
    # write: _evict_expired_tasks above never removes a 'processing' task,
    # but POST /tasks/reset still unconditionally clears every entry,
    # in-flight or not (an admin nuke, by design). Without this guard, a
    # task still running when /tasks/reset fires raised a bare KeyError
    # here -- an unhandled exception in a fire-and-forget asyncio task,
    # silently logged (at best) as an opaque "Task exception was never
    # retrieved" rather than surfaced anywhere. This task's own result is
    # honestly gone either way (the caller asked to forget it); the fix
    # is just to let that happen quietly instead of crashing on it.
    lines.append("        _transition_task(task_id, \"completed\", result=result)")
    # Built from the local outcome directly, not read back from TASKS --
    # this must still deliver the real result even when the entry is
    # already gone by the time we get here (POST /tasks/reset firing
    # mid-run; see the "if task_id in TASKS" guard above), rather than
    # silently sending a webhook with nothing in it. The delivery outcome
    # itself is recorded back onto the (still-guarded, for the identical
    # /tasks/reset reason) TASKS entry as "webhook", so a caller polling
    # GET /tasks/{task_id} instead of relying on the webhook arriving can
    # actually see whether it did.
    lines.append("        if callback_url:")
    lines.append("            webhook_result = await anyio.to_thread.run_sync(")
    lines.append(
        "                _deliver_task_webhook_safely, callback_url, "
        "{\"task_id\": task_id, \"status\": \"completed\", \"result\": result}"
    )
    lines.append("            )")
    lines.append(
        "            _WEBHOOK_METRICS["
        "'delivered' if webhook_result['delivered'] else 'failed'"
        "] += 1"
    )
    lines.append("            if task_id in TASKS:")
    lines.append("                TASKS[task_id][\"webhook\"] = webhook_result")
    lines.append("                _persist_tasks()")
    # A separate except clause from the generic Exception one below,
    # rather than letting it fall through to that one's own str(e) --
    # anyio.fail_after's own TimeoutError carries no message at all
    # (str(e) is just ""), which would otherwise record a completely
    # uninformative empty "error", indistinguishable from any other
    # unlabeled failure.
    lines.append("    except TimeoutError:")
    lines.append("        timed_out_path = '/' + getattr(func, '__name__', 'unknown')")
    lines.append(
        "        _TASK_TIMEOUT_FAILURES[timed_out_path] = "
        "_TASK_TIMEOUT_FAILURES.get(timed_out_path, 0) + 1"
    )
    lines.append(
        "        timeout_error = ("
        "f'Task exceeded its {task_limit}s '"
        "'execution timeout')"
    )
    lines.append("        _transition_task(task_id, \"failed\", error=timeout_error, timed_out=True)")
    # "timed_out": the machine-readable twin of a synchronous endpoint's
    # X-Notebook-API-Timeout header -- a task failed by its own execution
    # limit (deterministic: retrying re-runs the same slow call) vs one
    # whose notebook function raised, without parsing the "error" text.
    # Set only on a timeout; any other failure simply lacks it.
    lines.append("        if callback_url:")
    lines.append("            webhook_result = await anyio.to_thread.run_sync(")
    lines.append(
        "                _deliver_task_webhook_safely, callback_url, "
        "{\"task_id\": task_id, \"status\": \"failed\", \"error\": timeout_error, "
        "\"timed_out\": True}"
    )
    lines.append("            )")
    lines.append(
        "            _WEBHOOK_METRICS["
        "'delivered' if webhook_result['delivered'] else 'failed'"
        "] += 1"
    )
    lines.append("            if task_id in TASKS:")
    lines.append("                TASKS[task_id][\"webhook\"] = webhook_result")
    lines.append("                _persist_tasks()")
    lines.append("    except Exception as e:")
    lines.append("        _log_notebook_error(getattr(func, '__name__', 'unknown'), e)")
    lines.append("        _failed_with = {'error_type': _exception_name(e)}")
    lines.append("        if _notebook_location(e) and not HIDE_ERROR_DETAILS:")
    lines.append("            _failed_with['error_location'] = _notebook_location(e)[:200]")
    lines.append("        _transition_task(task_id, \"failed\", error=_error_text(e, True), **_failed_with)")
    lines.append("        if callback_url:")
    lines.append("            webhook_result = await anyio.to_thread.run_sync(")
    lines.append(
        "                _deliver_task_webhook_safely, callback_url, "
        "{\"task_id\": task_id, \"status\": \"failed\", \"error\": _error_text(e, True)}"
    )
    lines.append("            )")
    lines.append(
        "            _WEBHOOK_METRICS["
        "'delivered' if webhook_result['delivered'] else 'failed'"
        "] += 1"
    )
    lines.append("            if task_id in TASKS:")
    lines.append("                TASKS[task_id][\"webhook\"] = webhook_result")
    lines.append("                _persist_tasks()")
    lines.append("")
    # POST /tasks/{id}/cancel support: a registry entry per task that has begun
    # running, holding the cancel Event the isolated child's owner thread
    # watches (it then kills + reaps the child's process group), the anyio
    # CancelScope around the whole run (frees a task still waiting for a call
    # slot, and stops awaiting an async function), and the child's pid.
    # Each terminal transition and each webhook outcome is saved as it happens
    # (_persist_tasks snapshots under its lock, so a later write never restores
    # older state): a restart during slow webhook delivery must not turn a
    # finished task into "interrupted_by_restart", and redelivery state must survive.
    lines.append("def _deliver_task_webhook_safely(callback_url, payload):")
    lines.append("    # A delivery problem is recorded as the webhook outcome; it never changes the task's status.")
    lines.append("    try:")
    lines.append("        return _deliver_task_webhook(callback_url, payload)")
    lines.append("    except Exception as exc:")
    lines.append("        _log_notebook_error('webhook delivery', exc)")
    lines.append("        return {'delivered': False, 'error': 'webhook delivery failed unexpectedly'}")
    lines.append("")
    lines.append("_TASK_CANCEL = {}")
    lines.append("")
    lines.append("async def _run_background_task(func, task_id, *args, callback_url=None, **kwargs):")
    lines.append("    task = TASKS.get(task_id)")
    lines.append("    if task is not None and task.get('status') == 'cancelled':")
    lines.append("        return")
    lines.append("    entry = {")
    lines.append("        'event': threading.Event(), 'reaped': threading.Event(), 'scope': anyio.CancelScope(), 'pid': None,")
    lines.append("        'killable': bool(ISOLATE_EXECUTION or inspect.iscoroutinefunction(func) or inspect.isasyncgenfunction(func)),")
    lines.append("    }")
    lines.append("    _TASK_CANCEL[task_id] = entry")
    lines.append("    try:")
    lines.append("        with entry['scope']:")
    lines.append("            await _run_background_task_inner(func, task_id, *args, callback_url=callback_url, **kwargs)")
    lines.append("        if entry['scope'].cancelled_caught and task_id in TASKS and not entry.get('shutdown'):")
    lines.append("            # A cancel can land just after the inner coroutine wrote a result.")
    lines.append("            _cancel_finished_task(task_id)")
    lines.append("    finally:")
    lines.append("        entry['event'].set()")
    lines.append("        _TASK_CANCEL.pop(task_id, None)")
    lines.append("        _persist_tasks()")
    lines.append("")
    lines.append("@app.post('/tasks/{task_id}/cancel')")
    lines.append("async def cancel_task(task_id: str, _: None = Depends(verify_api_key)):")
    lines.append("    task = TASKS.get(task_id)")
    lines.append("    if task is None:")
    lines.append("        raise HTTPException(status_code=404, detail=f'Task {task_id} not found')")
    lines.append("    status = task.get('status')")
    lines.append("    if status == 'cancelled':")
    # A repeat (or concurrent) cancel starts nothing new, but answers under the same guarantee as
    # the first: not before the child is killed and reaped.
    lines.append("        entry = _TASK_CANCEL.get(task_id)")
    lines.append("        if entry is not None and entry.get('pid') is not None:")
    lines.append("            await anyio.to_thread.run_sync(entry['reaped'].wait, 10)")
    lines.append("        return {'task_id': task_id, 'status': 'cancelled'}")
    lines.append("    if status != 'processing':")
    lines.append("        raise HTTPException(status_code=409, detail=f'Task {task_id} is already {status} and cannot be cancelled')")
    lines.append("    entry = _TASK_CANCEL.get(task_id)")
    lines.append("    if entry is not None and not entry['killable'] and task.get('started_at'):")
    lines.append("        raise HTTPException(status_code=409, detail=(")
    lines.append("            f'Task {task_id} is running synchronous notebook code in this process and cannot be stopped; '")
    lines.append("            'set NOTEBOOK_API_ISOLATE_EXECUTION=1 to make running tasks cancellable'))")
    lines.append("    _transition_task(task_id, 'cancelled')")
    lines.append("    if entry is not None:")
    lines.append("        entry['event'].set()")
    lines.append("        entry['scope'].cancel()")
    lines.append("        if entry.get('pid') is not None:")
    lines.append("            # Answer only once the child's process group is killed, it is reaped and its slot freed.")
    lines.append("            await anyio.to_thread.run_sync(entry['reaped'].wait, 10)")
    lines.append("    return {'task_id': task_id, 'status': 'cancelled'}")
    lines.append("")
    # _safe_annotation: a request-field type Pydantic can't build a schema
    # (or JSON schema) for -- numpy scalars, pandas Timestamps, a plain
    # notebook class -- degrades to Any instead of raising at import, which
    # would take every endpoint down, not just the one using the type. The
    # value then arrives as plain JSON. Only those two schema errors are
    # swallowed; anything else (e.g. an undefined forward reference)
    # propagates exactly as before.
    # Pydantic cannot model a `typing.TypedDict` on Python < 3.12 (it demands
    # typing_extensions.TypedDict), so such a parameter fell back to Any: no
    # schema properties, and a request example of `null`. Rebuild it as the
    # typing_extensions equivalent, keeping which keys are required.
    lines.append("def _modelable_typeddict(tp):")
    lines.append("    import typing as _typing")
    lines.append("    import typing_extensions as _te")
    lines.append("    if not _typing.is_typeddict(tp):")
    lines.append("        return None")
    lines.append("    try:")
    lines.append("        hints = _typing.get_type_hints(tp)")
    lines.append("        required = getattr(tp, '__required_keys__', frozenset(hints))")
    lines.append("        fields = {k: (v if k in required else _te.NotRequired[v]) for k, v in hints.items()}")
    lines.append("        return _te.TypedDict(tp.__name__, fields)")
    lines.append("    except Exception:")
    lines.append("        return None")
    lines.append("")
    lines.append("def _safe_annotation(tp):")
    lines.append("    try:")
    lines.append("        TypeAdapter(tp).json_schema()")
    lines.append("    except PydanticUserError:")
    lines.append("        rebuilt = _modelable_typeddict(tp)")
    lines.append("        if rebuilt is not None:")
    lines.append("            try:")
    lines.append("                TypeAdapter(rebuilt).json_schema()")
    lines.append("                return rebuilt")
    lines.append("            except Exception:")
    lines.append("                pass")
    lines.append("        return _AnyType")
    lines.append(
        "    except (PydanticSchemaGenerationError, PydanticInvalidForJsonSchema, "
        "PydanticUndefinedAnnotation):"
    )
    lines.append("        return _AnyType")
    lines.append("    return tp")
    lines.append("")
    # _rebuild_unmodeled: a parameter whose type _safe_annotation had to
    # degrade to Any (a plain notebook class, np.float64, pd.Timestamp)
    # arrived as raw JSON, so `cfg.lr` / `ts.year` was a 500 AttributeError.
    # The JSON is turned back into the annotated type the way a caller would
    # build one by hand: an object as keyword arguments, an array as
    # positional ones, a scalar as the single argument. Optional[T] unwraps
    # to T; anything else (generics, unions) is passed through unchanged.
    lines.append("_UNMODELED_TYPES = {}")
    lines.append("")
    lines.append("def _rebuild_unmodeled(value, tp):")
    lines.append("    import types as _types")
    lines.append("    import typing as _typing")
    lines.append("    if _typing.get_origin(tp) in (_typing.Union, getattr(_types, 'UnionType', None)):")
    lines.append("        members = [a for a in _typing.get_args(tp) if a is not type(None)]")
    lines.append("        if len(members) != 1:")
    lines.append("            return value")
    lines.append("        tp = members[0]")
    # Containers of such types (List[Settings], Dict[str, pd.Timestamp],
    # Optional[List[...]], nested ones) degrade to Any as a whole too: each
    # item is rebuilt against the container's own item/value type.
    lines.append("    origin = _typing.get_origin(tp)")
    lines.append("    item_types = _typing.get_args(tp)")
    lines.append("    if origin is not None and item_types:")
    lines.append("        import collections.abc as _abc")
    lines.append("        if isinstance(value, list) and isinstance(origin, type) and issubclass(origin, _abc.Iterable) \\")
    lines.append("                and not issubclass(origin, (_abc.Mapping, str, bytes)):")
    lines.append("            if origin is tuple and not (len(item_types) == 2 and item_types[1] is Ellipsis):")
    lines.append("                items = [_rebuild_unmodeled(v, t) for v, t in zip(value, item_types)] + value[len(item_types):]")
    lines.append("            else:")
    lines.append("                items = [_rebuild_unmodeled(v, item_types[0]) for v in value]")
    lines.append("            return origin(items) if origin in (tuple, set, frozenset) else items")
    lines.append("        if isinstance(value, dict) and isinstance(origin, type) and issubclass(origin, _abc.Mapping) \\")
    lines.append("                and len(item_types) == 2:")
    lines.append("            return {k: _rebuild_unmodeled(v, item_types[1]) for k, v in value.items()}")
    lines.append("        return value")
    lines.append("    if value is None or tp is _typing.Any or not isinstance(tp, type) or _typing.is_typeddict(tp):")
    lines.append("        return value")
    lines.append("    if isinstance(value, tp):")
    lines.append("        return value")
    lines.append("    if tp not in _UNMODELED_TYPES:")
    lines.append("        _UNMODELED_TYPES[tp] = _safe_annotation(tp) is _AnyType")
    lines.append("    if not _UNMODELED_TYPES[tp]:")
    lines.append("        return value")
    lines.append("    try:")
    # A class without its own __init__ can't take keyword arguments; its
    # instance gets the object's keys as attributes instead.
    lines.append("        if isinstance(value, dict) and tp.__init__ is object.__init__:")
    lines.append("            instance = tp()")
    lines.append("            instance.__dict__.update(value)")
    lines.append("            return instance")
    lines.append("        if isinstance(value, dict):")
    lines.append("            return tp(**value)")
    lines.append("        if isinstance(value, list):")
    lines.append("            return tp(*value)")
    lines.append("        return tp(value)")
    lines.append("    except Exception as e:")
    lines.append("        raise HTTPException(")
    lines.append("            status_code=422,")
    lines.append("            detail=f'Could not build a {tp.__name__} from the request value: {e}',")
    lines.append("        )")
    lines.append("")
    # Generate Pydantic models for request bodies
    for func in functions:
        func_name = func["name"]
        model_name = model_names[func_name]
        example_payload = func.get(
            "example_payload",
            {}
        )
        _numeric_input_keys = []
        lines.append(f"class {model_name}(BaseModel):")
        if not func.get("args"):
            # A zero-parameter notebook function (e.g. `def health(): ...`)
            # produces a class body with no fields and, since
            # example_payload is empty too, no model_config block either --
            # an empty class body is a SyntaxError, which would fail to
            # compile the *entire* generated app, not just this endpoint.
            lines.append("    pass")
        for arg in func.get("args", []):
            arg_name = arg.get("name", "param")
            field_name = _field_name({"name": arg_name})
            # The real parameter name stays the JSON key via an alias.
            alias_part = f", alias={arg_name!r}" if field_name != arg_name else ""
            if _binary_kind(arg.get("type")):
                # JSON has no bytes: the contract is a base64 string (or a data: URI), published as such.
                alias_part += ", json_schema_extra={'contentEncoding': 'base64', 'format': 'byte'}"
            raw_arg_type = arg.get("type")
            arg_type, _ = _arg_annotation_source(arg)
            # `def f(a: int = None)` is valid Python that accepts f(a=None),
            # but a bare `a: int` field answered an explicit {"a": null}
            # (what SDKs and many clients send for "unset") with a 422.
            # A literal None default makes the parameter nullable.
            if (
                arg.get("has_default")
                and arg.get("default_is_literal", True)
                and arg.get("default") is None
                and arg.get("kind") not in ("var_positional", "var_keyword")
                and not re.search(r"\bNone\b|\bOptional\b|^Any$", arg_type)
            ):
                arg_type = f"Optional[{arg_type}]"
            # Pydantic's lax mode turns a JSON true/false into 1/0 for an
            # int/float parameter, so {"n": true} ran the function with n=1.
            if re.fullmatch(
                r"Optional\[(?:int|float)\]|(?:int|float)(?: \| None)?",
                arg_type.strip(),
            ):
                _numeric_input_keys.append(arg_name)
            # A type from the notebook's own namespace (a numpy/pandas
            # scalar, a notebook-defined class, ...) may be one Pydantic has
            # no schema for, which would otherwise crash the *whole* app at
            # import. _safe_annotation falls back to Any for those.
            if _needs_safe_annotation(arg_type):
                arg_type = f"_safe_annotation({arg_type})"

            # repr()'d below (see description=repr(field_description)),
            # not embedded as a raw f-string inside a hand-written
            # description="..." literal -- raw_arg_type is arbitrary,
            # notebook-author-controlled text (ast.unparse of the
            # parameter's own annotation), and can itself legitimately
            # contain a double quote (e.g. a real, valid Python
            # `Literal["a\"b"]` parameter unparses to `Literal['a"b']`).
            # Confirmed exploitable before this fix: that embedded `"`
            # closed the description="..." string literal early,
            # corrupting the rest of the line into a SyntaxError that
            # failed to compile the *entire* generated app.py, not just
            # this one field.
            #
            # None (added to a `Field(...)` call below only when not
            # None) whenever the annotation already supplies its own
            # description via Annotated[T, Field(..., description=...)]
            # -- see _annotation_has_own_field_description's own
            # docstring for the silent-override bug this avoids.
            # Otherwise prefers the notebook author's own per-parameter
            # docstring description (extract_functions_from_code's
            # "description", from a Google-style "Args:" section -- see
            # _parse_docstring_arg_descriptions, backend/parser/
            # ast_parser.py) over the generic fallback every field used
            # to get regardless of how the function was actually
            # documented.
            if _annotation_has_own_field_description(raw_arg_type):
                field_description = None
            else:
                field_description = arg.get("description") or (
                    f"Parameter '{arg_name}' "
                    f"of type {raw_arg_type or arg_type}"
                )
                if _binary_kind(arg.get("type")):
                    field_description += " (send base64-encoded data; a data:...;base64, URI is also accepted)"

            default_value = arg.get("default")

            if arg.get("has_default"):
                if arg.get("default_is_literal", True):
                    default_expr = _literal_source(default_value)
                else:
                    # A non-literal default (e.g. a notebook-defined Enum
                    # member like `Priority.HIGH` -- see
                    # extract_functions_from_code's default_is_literal in
                    # ast_parser.py). `default_value` here is raw notebook
                    # source, not a Python value, so repr()-ing it like a
                    # literal default would embed it as the *string*
                    # "Priority.HIGH" instead of the actual enum member --
                    # confirmed broken before this fix: a caller omitting
                    # this field to take its default raised an
                    # AttributeError inside the notebook's own function the
                    # moment it tried to use the (wrongly stringified)
                    # value. Reusing _resolve_annotation_source qualifies
                    # any bare notebook-defined name it references (e.g.
                    # "Priority") to notebook_module.Priority, exactly as
                    # it already does for type annotations, then the
                    # qualified source is embedded directly as a code
                    # expression rather than a string literal.
                    default_expr, _ = _resolve_annotation_source(default_value, forward_refs=False)
                    # The value Python bound when the notebook's `def` ran, not
                    # the name looked up again now: `def f(n=DEFAULT)` followed
                    # by `DEFAULT = 9` still defaults to the old value.
                    default_expr = (
                        f"_function_default(notebook_module.{func['name']}, "
                        f"{arg_name!r}, lambda: {default_expr})"
                    )
                # Pydantic can't build a JSON schema for a set default
                # ("unhashable type: 'set'"), which broke /openapi.json -- and
                # with it /docs and SDK generation -- for the whole app. A
                # default_factory is evaluated per request and left out of the
                # schema, so the function still gets its set.
                # A bytes default that isn't valid UTF-8 (b'\xff\x00') makes
                # Pydantic raise UnicodeDecodeError while building the JSON
                # schema, so /openapi.json (and /docs, SDK generation) was a
                # 500 for the whole app; the same factory treatment applies.
                if (
                    arg.get("default_is_literal", True)
                    and (
                        isinstance(default_value, (set, frozenset))
                        or _is_undecodable_bytes(default_value)
                    )
                ):
                    default_kw = f"default_factory=lambda: {default_expr}"
                elif (
                    not arg.get("default_is_literal", True)
                    and _is_call_expression(default_value)
                ):
                    default_kw = f"**_default_kwargs({default_expr})"
                elif not arg.get("default_is_literal", True):
                    default_kw = f"**_plain_default({default_expr})"
                else:
                    default_kw = f"default={default_expr}"
                if field_description is not None:
                    lines.append(
                        f'    {field_name}: {arg_type} = Field('
                        f'{default_kw}, '
                        f'description={repr(field_description)}{alias_part}'
                        f')'
                    )
                else:
                    lines.append(
                        f'    {field_name}: {arg_type} = Field('
                        f'{default_kw}{alias_part}'
                        f')'
                    )
            elif field_description is not None:
                lines.append(
                    f'    {field_name}: {arg_type} = Field('
                    f'description={repr(field_description)}{alias_part}'
                    f')'
                )
            else:
                # No default to assign, and the annotation already
                # carries its own description (see
                # _annotation_has_own_field_description above) -- a bare
                # annotated field, with no assignment at all, is already
                # a valid required Pydantic field declaration, exactly
                # like a hand-written `Annotated[...]`-only field would
                # be; an empty `= Field()` here would add nothing.
                if alias_part:
                    lines.append(
                        f'    {field_name}: {arg_type} = Field(alias={arg_name!r})'
                    )
                else:
                    lines.append(f'    {field_name}: {arg_type}')
        # Every request model, with or without an example, carries the
        # strict-fields switch (see NOTEBOOK_API_STRICT_FIELDS).
        lines.append("")
        lines.append("    model_config = {")
        lines.append("        'extra': 'forbid' if STRICT_REQUEST_FIELDS else 'ignore',")
        if example_payload:
            lines.append(
                f"        'json_schema_extra': {{'example': {repr(_json_safe_example(example_payload))}}}"
            )
        lines.append("    }")
        lines.append("")
        lines.append("    @model_validator(mode='before')")
        lines.append("    @classmethod")
        lines.append("    def _nb_reject_nested_unknown_fields(cls, data):")
        lines.append("        if STRICT_REQUEST_FIELDS and isinstance(data, dict):")
        lines.append("            _schema = cls.model_json_schema()")
        lines.append("            _defs = _schema.get('$defs', {})")
        lines.append("            _bad = [p for p in _nb_unknown_paths(data, _schema, lambda ref: _defs.get(ref.rsplit('/', 1)[-1], {}))")
        lines.append("                    if '.' in p or '[' in p]")
        lines.append("            if _bad:")
        lines.append("                raise ValueError('unknown field(s) not permitted: ' + ', '.join(_bad[:20]))")
        lines.append("        return data")
        if _numeric_input_keys:
            lines.append("")
            lines.append("    @model_validator(mode='before')")
            lines.append("    @classmethod")
            lines.append("    def _nb_reject_bool_for_numbers(cls, data):")
            lines.append("        if isinstance(data, dict):")
            lines.append(f"            for _key in {tuple(_numeric_input_keys)!r}:")
            lines.append("                if isinstance(data.get(_key), bool):")
            lines.append("                    raise ValueError(")
            lines.append("                        f\"'{_key}' must be a number, not a boolean\"")
            lines.append("                    )")
            lines.append("        return data")
        lines.append("")
        lines.append("    # callback_url belongs in the query string.") if False else None
        # callback_url belongs in the query string. Sent in the JSON body it was
        # dropped as an unknown field, the task ran, and no webhook was ever
        # delivered -- with nothing telling the caller why.
        if resolve_is_background(func_name, background_overrides) and not any(
            a.get("name") == "callback_url" for a in func.get("args", [])
        ):
            lines.append("")
            lines.append("    @model_validator(mode='before')")
            lines.append("    @classmethod")
            lines.append("    def _nb_reject_body_callback_url(cls, data):")
            lines.append("        if isinstance(data, dict) and 'callback_url' in data:")
            lines.append("            raise ValueError(")
            lines.append(f"                \"callback_url is a query parameter (POST /{func_name}?callback_url=...), \"")
            lines.append("                \"not a JSON body field\"")
            lines.append("            )")
            lines.append("        return data")
        lines.append("")
    # Generate endpoints
    for func in functions:
        func_name = func["name"]
        operation_id = func_name
        endpoint_rate_limit = (rate_limit_overrides or {}).get(func_name)
        rate_limit_param = (
            '_rl_api_key: Optional[str] = Header(None, alias="X-API-Key"), '
            "_rl_response: Response = None, "
            if endpoint_rate_limit else ""
        )
        # Runs after Depends(verify_api_key), so only an authenticated
        # key ever consumes this endpoint's own quota.
        rate_limit_lines = (
            [f"    _enforce_endpoint_rate_limit('/{func_name}', _rl_api_key, {int(endpoint_rate_limit)}, _rl_response)"]
            if endpoint_rate_limit else []
        )
        # Published in openapi.json so a client/SDK can pace itself
        # instead of discovering the quota by hitting 429s.
        rate_limit_extra = (
            f'"x-notebook-to-api-rate-limit-per-minute": {int(endpoint_rate_limit)}, '
            if endpoint_rate_limit else ""
        )
        tag = resolve_endpoint_tag(func_name, tag_overrides)
        category = tag
        args = func.get("args", [])
        example_response = func.get(
            "example_response",
            {"result": None}
        )
        return_type = func.get(
            "return_type",
            "unknown"
        )
        # Prefers the notebook author's own "Returns:"-section docstring
        # description (extract_functions_from_code's "return_description",
        # from _parse_docstring_return_description, backend/parser/
        # ast_parser.py) over the generic, type-only fallback every
        # endpoint's own OpenAPI response description used to get
        # regardless of how thoroughly the function was actually
        # documented -- the identical "prefer the author's own words"
        # precedent field_description already establishes below for each
        # parameter's own "Args:"-section description.
        if return_type is None and func.get("returns_value"):
            # Unannotated and not inferable from literal returns: say Any, never a false "None".
            return_type = "Any"

        response_description = func.get("return_description") or (
            f"Returns {return_type}"
        )
        model_name = model_names[func_name]
        call_args = ", ".join(_call_arg_expr(arg) for arg in args)
        is_background = resolve_is_background(func_name, background_overrides)
        summary = (
            func_name
            .replace("_", " ")
            .title()
        )
        # A notebook function's own docstring is exactly the description
        # its author already wrote, on purpose, for this exact function --
        # strictly more useful than a generic templated sentence that
        # doesn't even manage to say what the endpoint *does*. Before this,
        # extract_functions_from_code (parser/ast_parser.py) didn't even
        # extract it, so it was always discarded no matter what a notebook
        # author wrote; only ever falls back to the auto-generated summary
        # below for a function with no docstring at all (or one that's
        # empty/all-whitespace, which ast.get_docstring(clean=True) already
        # normalizes down to a falsy value).
        docstring = func.get("docstring")
        description = (
            docstring
            if docstring
            else (
                f"Auto-generated endpoint for {func_name}. "
                f"Operation ID: {operation_id}. "
                f"Parameters: {', '.join(arg['name'] for arg in args) if args else 'None'}."
            )
        )
        # A "# notebook-to-api: deprecated" directive (resolve_deprecation
        # above) prepends a "**Deprecated.**" notice -- Markdown FastAPI's
        # own /docs already renders, the same way it renders the rest of
        # `description` -- ahead of whatever `description` already holds
        # (the author's own docstring, or the generic auto-generated
        # fallback above), rather than replacing it: a deprecated endpoint
        # is still fully documented otherwise, just with an added warning
        # a caller reading /docs (or openapi.json's own "description")
        # can't miss at the top. `deprecated=True` below is what actually
        # drives Swagger UI/Redoc's own strikethrough rendering; this
        # notice is the human-readable explanation of *why*/*what to use
        # instead*, for a reason string this project's other Google-style
        # docstring extraction (Args:/Returns:/Raises:) has no section to
        # carry, since a directive's own argument -- not the docstring
        # itself -- is where a notebook author writes it.
        is_deprecated, deprecation_reason = resolve_deprecation(
            func_name, deprecated_overrides
        )
        # The directive's own "sunset: YYYY-MM-DD" (see
        # _deprecation_sunset_date), surfaced in openapi.json as an
        # "x-notebook-to-api-sunset" operation extension -- the Sunset
        # response header only reaches a caller that actually calls the
        # endpoint, never a tool reading the schema (an SDK generator, an
        # API linter, a gateway importing the spec).
        sunset_date = (
            _deprecation_sunset_date(deprecation_reason) if is_deprecated else None
        )
        sunset_extra = (
            f'"x-notebook-to-api-sunset": "{sunset_date}", ' if sunset_date else ""
        )
        if is_deprecated:
            notice = "**Deprecated.**" + (
                f" {deprecation_reason}" if deprecation_reason else ""
            )
            description = f"{notice}\n\n{description}"
        if is_background:
            # A background endpoint doesn't return `example_response`/
            # `response_description` (the notebook function's own return
            # value) at all -- it returns {"task_id": ..., "status":
            # "processing"} (see the `return` statement below) and the
            # real result only becomes available later via GET
            # /tasks/{task_id}. Documenting the function's own return
            # shape here instead was actively misleading: /docs, and any
            # third-party tool generating a client from openapi.json,
            # would expect a response this endpoint never actually sends.
            # repr()'d below for the same reason field_description is:
            # return_type is arbitrary, notebook-author-controlled text
            # (ast.unparse of the function's own return annotation) that
            # can itself legitimately contain a double quote -- embedding
            # it as a raw f-string inside a hand-written
            # "description": "..." literal let that quote close the
            # string early, corrupting the whole responses={...} dict
            # literal into a SyntaxError that failed to compile the
            # entire generated app.py.
            task_response_description = (
                f"Task enqueued. Poll GET /tasks/{{task_id}} for the "
                f"completed {return_type} result."
            )
            task_example_response = {"task_id": "<uuid>", "status": "processing"}
            # A background endpoint's own two extra failure modes, on top
            # of the {401, 429} every endpoint can already produce (see
            # _auth_and_rate_limit_error_responses): 503 when
            # NOTEBOOK_API_MAX_TASKS is already at capacity, and 400 for
            # a caller-supplied ?callback_url= that isn't http(s) (see
            # this same function's own body below) -- neither was
            # documented anywhere in the served schema before this,
            # despite both being real, reachable responses. The whole
            # dict is repr()'d as one native Python object below, not
            # hand-assembled via string concatenation the way this used
            # to be -- repr() can never produce invalid Python source no
            # matter what a notebook author's own docstring/return-type
            # text contains, closing the exact class of quote-escaping
            # bug e91b1fa already had to fix here once by hand.
            task_responses = {
                200: {
                    "description": task_response_description,
                    "content": {
                        "application/json": {"example": task_example_response}
                    },
                },
                400: {
                    "description": (
                        "callback_url was given but isn't an http:// or "
                        "https:// URL, or resolves to a non-public "
                        "address."
                    ),
                    "content": {
                        "application/json": {
                            "example": {
                                "detail": (
                                    "callback_url must be an http:// or "
                                    "https:// URL"
                                )
                            }
                        }
                    },
                },
                503: {
                    "description": (
                        "Too many pending background tasks (see "
                        "NOTEBOOK_API_MAX_TASKS)."
                    ),
                    "content": {
                        "application/json": {
                            "example": {
                                "detail": (
                                    "Too many pending background tasks "
                                    "(limit 10000); try again once some "
                                    "have finished."
                                )
                            }
                        }
                    },
                },
                **_auth_and_rate_limit_error_responses(),
            }
            # A background function's own "# notebook-to-api: timeout N"
            # (its task execution timeout, see _TASK_TIMEOUTS) published the
            # same way a synchronous endpoint's request timeout already is --
            # so a client can size how long to wait for the task's result.
            task_timeout = (timeout_overrides or {}).get(func_name)
            task_timeout_extra = (
                f'"x-notebook-to-api-timeout-seconds": {task_timeout}, '
                if task_timeout is not None else ""
            )
            lines.append(
                f'@app.post("/{func_name}", '
                f'summary="{summary}", '
                # repr()'d, not embedded as a raw f-string like the fixed,
                # server-generated boilerplate this replaces when there's
                # no docstring: description can now be a notebook author's
                # own docstring, arbitrary content that can legitimately
                # contain a double quote, a newline, or a backslash --
                # embedding it as a raw "description="..."" literal would
                # let any of those close the string early, corrupting the
                # whole @app.post(...) call into a SyntaxError and failing
                # the entire compile, not just this one endpoint's docs
                # (the exact bug class e91b1fa already fixed for the
                # Pydantic Field description and the responses={} dict's
                # own "description" entry).
                f'description={repr(description)}, '
                f'deprecated={is_deprecated}, '
                f'tags=["{tag}"], '
                f'operation_id="{operation_id}", '
                # "x-notebook-to-api-return-type" (the notebook function's
                # own raw return annotation, exactly as extracted by
                # extract_functions_from_code -- not resolved/qualified
                # the way _resolve_annotation_source does for the actual
                # Python model, since a downstream consumer of this
                # schema has no notebook_module of its own to qualify
                # against) is read by generate_typescript_sdk
                # (backend/exporters/sdk_generator.py) the same way it
                # already reads "x-notebook-to-api-async"/
                # "x-notebook-to-api-category" -- an out-of-band channel
                # for information the OpenAPI spec itself has no field
                # for, since this endpoint's own declared 200 response
                # schema is deliberately {} (see task_responses above):
                # nothing about the *eventual* result a real
                # GET /tasks/{{task_id}} will carry is otherwise
                # discoverable from this schema at all.
                f'openapi_extra={{{sunset_extra}{task_timeout_extra}{rate_limit_extra}"x-notebook-to-api-category": "{category}", "x-notebook-to-api-async": True, "x-notebook-to-api-return-type": {repr(return_type)}, "security": [{{"ApiKeyAuth": []}}]}}, '
                f'responses={repr(task_responses)})'
            )
            lines.append(
                f"def {_endpoint_python_name(func_name)}({_request_param(func, model_name)}, background_tasks: "
                "BackgroundTasks, callback_url: Optional[str] = None, "
                "idempotency_key: Optional[str] = "
                'Header(None, alias="Idempotency-Key"), '
                f"{rate_limit_param}"
                "_: None = Depends(verify_api_key)):"
            )
            lines.extend(rate_limit_lines)
            # A caller opting into webhook delivery (rather than polling
            # get_task/wait_for_task) supplies this per-request, not via a
            # server-side operator setting -- so, unlike every other limit
            # this app enforces, this is the one input here that's fully
            # attacker/caller-controlled. Restricted to http(s) so a typo'd
            # or malicious "file:///etc/passwd"-style scheme can't reach
            # urllib.request.urlopen inside _deliver_task_webhook at all --
            # validated here, before a task is even created, so the error
            # is immediate and actionable rather than a silent delivery
            # failure discovered only much later. Checked before the
            # MAX_PENDING_TASKS admission check just below (previously
            # after it) specifically so _is_unsafe_webhook_host's own real
            # DNS lookup -- genuinely slow, unbounded I/O -- never happens
            # while _TASKS_ADMISSION_LOCK is held; the only user-visible
            # effect is which of the two error codes a request carrying
            # *both* a full queue and an invalid callback_url gets back
            # (400 now, 503 before), an edge case with no other observable
            # difference either way.
            lines.append("    if callback_url is not None:")
            lines.append("        if urlparse(callback_url).scheme not in ('http', 'https'):")
            lines.append("            raise HTTPException(")
            lines.append("                status_code=400,")
            lines.append("                detail=(")
            lines.append(
                "                    'callback_url must be an http:// or '"
            )
            lines.append(
                "                    'https:// URL'"
            )
            lines.append("                ),")
            lines.append("            )")
            # The scheme check above stops "file://"/"gopher://"/etc, but
            # a perfectly valid http(s) URL can still name a host only
            # this app's own network can reach ("http://169.254.169.254/",
            # a cloud metadata endpoint; "http://localhost:<internal-
            # port>/"; ...) -- see _is_unsafe_webhook_host's own docstring
            # above for the full "why". Checked here too (not just inside
            # _deliver_task_webhook, which re-checks at actual delivery
            # time) so a caller supplying an obviously-unsafe host gets an
            # immediate, actionable 400 instead of a task that's created
            # successfully and only reported as failed-to-deliver later.
            lines.append("        if _is_unsafe_webhook_host(callback_url):")
            lines.append("            raise HTTPException(")
            lines.append("                status_code=400,")
            lines.append("                detail=(")
            lines.append(
                "                    'callback_url resolves to a "
                "non-public address; only publicly-routable URLs may be '"
            )
            lines.append(
                "                    'used for webhook delivery'"
            )
            lines.append("                ),")
            lines.append("            )")
            # _evict_expired_tasks/the len(TASKS) admission check/the
            # actual TASKS[task_id] insert below are held under one lock
            # (see _TASKS_ADMISSION_LOCK's own definition for the
            # "confirmed exploitable" race this closes) -- this endpoint
            # is a plain synchronous `def`, run in Starlette's own
            # threadpool exactly like verify_api_key/_enforce_rate_limit
            # already are, so two concurrent submissions can genuinely
            # interleave their own check-then-insert here on different
            # worker threads without it.
            lines.append("    with _TASKS_ADMISSION_LOCK:")
            lines.append("        _evict_expired_tasks()")
            # Checked -- and, on a hit, returned from -- before the
            # MAX_PENDING_TASKS admission check just below, not after: a
            # caller's own retry of a call it already submitted (the
            # generated SDK clients' own _request/requestWithRetry send
            # the identical Idempotency-Key on every retry attempt of one
            # logical call, see sdk_generator.py) must never be turned
            # away with a 503 just because unrelated traffic has since
            # filled the queue, and must never re-run the underlying
            # notebook function a second time even when it hasn't. Only a
            # key this exact process has seen before is ever in
            # IDEMPOTENCY_KEYS -- a caller that never sent one (or sends a
            # fresh one per call, as any non-retry submission does)
            # always falls through to the normal admission/creation path
            # below unaffected.
            # isinstance(..., str), not merely "is not None": FastAPI's
            # own dependency injection always resolves a missing
            # "Idempotency-Key" header to a real None (or an actual
            # string when present) before this function body ever runs,
            # but idempotency_key's own default value here is the
            # fastapi.Header(...) sentinel object itself, not None -- a
            # caller that reaches this function directly, bypassing
            # FastAPI's own request handling entirely (as this app's own
            # test suite does to exercise MAX_PENDING_TASKS' concurrency
            # under real threads, with no ASGI server involved), gets
            # that literal sentinel back, unresolved. Confirmed
            # exploitable with the weaker "is not None" check: since a
            # bare `def`'s default argument is one single object shared
            # by every call that omits it, every such direct call
            # collided on that identical sentinel as if it were the same
            # real caller-supplied key, so the *second* concurrent
            # request already found the *first*'s task_id sitting in
            # IDEMPOTENCY_KEYS and returned it immediately -- completely
            # bypassing the MAX_PENDING_TASKS admission check below for
            # every request after the first.
            lines.append(
                "        _idempotency_fingerprint = json.dumps(["
                f"'/{func_name}', jsonable_encoder(req)], sort_keys=True, default=str)"
            )
            lines.append(
                "        if isinstance(idempotency_key, str) and "
                "idempotency_key in IDEMPOTENCY_KEYS:"
            )
            lines.append(
                "            existing_task_id = IDEMPOTENCY_KEYS[idempotency_key]"
            )
            lines.append(
                "            existing_task = TASKS.get(existing_task_id)"
            )
            lines.append("            if existing_task is not None:")
            lines.append(
                "                if IDEMPOTENCY_FINGERPRINTS.get(idempotency_key) "
                "!= _idempotency_fingerprint:"
            )
            lines.append("                    raise HTTPException(")
            lines.append("                        status_code=422,")
            lines.append("                        detail=(")
            lines.append(
                "                            'Idempotency-Key was already used for a "
                "different request (another endpoint or body); '"
            )
            lines.append(
                "                            'send a new key for a new request.'"
            )
            lines.append("                        ),")
            lines.append("                    )")
            lines.append(
                "                return {\"task_id\": existing_task_id, "
                "\"status\": existing_task[\"status\"]}"
            )
            lines.append("        if len(TASKS) >= MAX_PENDING_TASKS:")
            lines.append("            raise HTTPException(")
            lines.append("                status_code=503,")
            lines.append("                detail=(")
            lines.append("                    f'Too many pending background tasks (limit '")
            lines.append(
                "                    f'{MAX_PENDING_TASKS}); try again once some have '"
            )
            lines.append("                    'finished.'")
            lines.append("                ),")
            lines.append("            )")
            lines.append("        task_id = uuid.uuid4().hex")
            # 'callback_url' recorded on the task itself (not just passed
            # through to _run_background_task below and then discarded) so
            # POST /tasks/{task_id}/redeliver-webhook can later redeliver
            # to the exact same URL without a caller needing to resupply
            # it -- before this, the URL only ever existed as a local
            # variable inside this one request/the fire-and-forget
            # background task it kicks off, gone the moment both
            # completed. Still inside the same lock as the admission
            # check above: the insert itself is what the check exists to
            # gate, so it must happen before the lock is ever released,
            # not after -- releasing in between would let two threads
            # each pass the check against the same pre-insert count and
            # both proceed to insert, the exact race this lock exists to
            # close.
            lines.append(
                "        TASKS[task_id] = {\"status\": \"processing\", "
                "\"created_at\": time.time(), \"callback_url\": callback_url, "
                "\"request_id\": _request_id_var.get()[:128], "
                f"\"endpoint\": {'/' + func_name!r}}}"
            )
            # Recorded only now, after TASKS[task_id] above already exists
            # -- so a concurrent lookup of this same key (see the
            # short-circuit above; both run under this same lock, so
            # there's no race between the two, but ordering still matters
            # for a crash mid-request) can never observe a key mapped to a
            # task_id that isn't in TASKS yet.
            lines.append("        if isinstance(idempotency_key, str):")
            lines.append("            IDEMPOTENCY_KEYS[idempotency_key] = task_id")
            lines.append(
                "            IDEMPOTENCY_FINGERPRINTS[idempotency_key] = "
                "_idempotency_fingerprint"
            )
            # '_replay' records exactly what would be needed to run this
            # exact call a second time: the notebook function's own name
            # (looked up on notebook_module again at retry time, rather
            # than closing over the function object itself, so a retry
            # still resolves to whatever notebook_module.{func_name}
            # currently is) plus its positional/keyword arguments, taken
            # from this same `req` this endpoint was already given -- the
            # identical values _call_arg_expr already renders into the
            # call below, just captured instead of only ever being used
            # once. Before this, POST /tasks/{task_id}/retry had no source
            # of truth for a failed task's own original inputs to
            # re-execute against; nothing else in TASKS records them.
            # Filtered back out of every caller-facing response (see GET
            # /tasks and GET /tasks/{task_id} above) -- this exists purely
            # for retry_task below to consume.
            replay_pos_args = "".join(
                f"{'*' if arg.get('kind') == 'var_positional' else ''}{_arg_value_expr(arg)}, "
                for arg in args
                if arg.get("kind") not in ("keyword_only", "var_keyword")
            )
            replay_kwargs = "".join(
                f"{arg['name']!r}: {_arg_value_expr(arg)}, "
                for arg in args
                if arg.get("kind") == "keyword_only"
            )
            # A `**kwargs` field (kind "var_keyword") is a single dict,
            # not one more named entry -- spread with the same `**req.name`
            # this dict literal already supports for exactly this purpose,
            # so retry_task's own `**replay['kwargs']` (below) forwards
            # each of its keys as its own keyword, matching what the
            # original call actually did (see _call_arg_expr's own
            # docstring above for why it can't be nested under a literal
            # "name" key instead).
            replay_kwargs += "".join(
                f"**req.{_field_name(arg)}, "
                for arg in args
                if arg.get("kind") == "var_keyword"
            )
            lines.append(
                f"    TASKS[task_id]['_replay'] = {{'func_name': {func_name!r}, "
                f"'args': ({replay_pos_args}), 'kwargs': {{{replay_kwargs}}}}}"
            )
            # Pass positional arguments to the background function
            call_parts = (
                [f"notebook_module.{func_name}", "task_id"]
                + [_call_arg_expr(arg) for arg in args]
                + ["callback_url=callback_url"]
            )
            lines.append(
                "    background_tasks.add_task(_run_background_task, "
                f"{', '.join(call_parts)})"
            )
            lines.append("    return {\"task_id\": task_id, \"status\": \"processing\"}")
        else:
            # A synchronous endpoint's own extra failure mode, on top of
            # the {401, 429} every endpoint can already produce (see
            # _auth_and_rate_limit_error_responses): 500, wrapping either
            # the notebook function's own exception or a non-JSON-
            # serializable return value (see this same function's own
            # body below) -- undocumented anywhere in the served schema
            # before this. repr()'d as one native Python object, not
            # hand-assembled via string concatenation, the same
            # quote-escaping-proof technique the background branch above
            # now uses too.
            #
            # Folds in the notebook author's own Google-style "Raises:"
            # section (extract_functions_from_code's own
            # "raises_descriptions", from _parse_docstring_raises_
            # descriptions, backend/parser/ast_parser.py) whenever
            # present, the identical "prefer the author's own words"
            # precedent response_description above already establishes
            # for "Returns:" -- before this, a docstring's own "Raises:
            # ValueError: If x is negative." was completely discarded,
            # and every endpoint's own 500 description stayed this exact
            # generic sentence no matter how thoroughly the author had
            # documented which exceptions are actually expected and why.
            raises_descriptions = func.get("raises_descriptions") or {}
            error_500_description = (
                f"'{func_name}' raised an exception, or returned "
                "a value that isn't JSON-serializable."
            )
            if raises_descriptions:
                error_500_description += " Documented failure modes: " + "; ".join(
                    f"{exc_name}: {exc_description}"
                    for exc_name, exc_description in raises_descriptions.items()
                )
            sync_responses = {
                200: {
                    "description": response_description,
                    "content": {
                        "application/json": {
                            # Every success body is {"result": ...}; the
                            # value's own schema stays open because it is
                            # coerced on the way out (NaN -> null, bytes ->
                            # a data URI), so the declared return type
                            # would sometimes be wrong.
                            "schema": {
                                "type": "object",
                                "properties": {"result": {}},
                                "required": ["result"],
                            },
                            "example": example_response,
                        }
                    },
                },
                500: {
                    "description": error_500_description,
                    "content": {
                        "application/json": {
                            "example": {
                                "detail": (
                                    f"'{func_name}' raised ValueError: "
                                    "<message>"
                                )
                            }
                        }
                    },
                },
                **_auth_and_rate_limit_error_responses(),
            }
            # This endpoint's own "# notebook-to-api: timeout N" directive
            # (timeout_overrides), published in openapi.json: as an
            # "x-notebook-to-api-timeout-seconds" extension a client or SDK
            # generator can size its own HTTP timeout from, and -- when
            # nonzero -- as a documented 504, the response it can now get.
            # The global NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS is a runtime
            # env var, unknown here, so only a directive's value appears.
            endpoint_timeout = (timeout_overrides or {}).get(func_name)
            endpoint_cache_ttl = (cache_overrides or {}).get(func_name)
            cache_extra = (
                f'"x-notebook-to-api-cache-ttl-seconds": {int(endpoint_cache_ttl)}, '
                if endpoint_cache_ttl else ""
            )
            timeout_extra = (
                f'"x-notebook-to-api-timeout-seconds": {endpoint_timeout}, '
                if endpoint_timeout is not None else ""
            )
            if endpoint_timeout:
                sync_responses[504] = {
                    "description": (
                        f"'{func_name}' did not finish within its own "
                        f"{endpoint_timeout}s timeout."
                    ),
                    "content": {"application/json": {"example": {
                        "detail": (
                            f"'{func_name}' did not finish within its own "
                            f"timeout directive ({endpoint_timeout}s)."
                        )
                    }}},
                }
            lines.append(
                f'@app.post("/{func_name}", '
                f'summary="{summary}", '
                # repr()'d, not embedded as a raw f-string like the fixed,
                # server-generated boilerplate this replaces when there's
                # no docstring: description can now be a notebook author's
                # own docstring, arbitrary content that can legitimately
                # contain a double quote, a newline, or a backslash --
                # embedding it as a raw "description="..."" literal would
                # let any of those close the string early, corrupting the
                # whole @app.post(...) call into a SyntaxError and failing
                # the entire compile, not just this one endpoint's docs
                # (the exact bug class e91b1fa already fixed for the
                # Pydantic Field description and the responses={} dict's
                # own "description" entry).
                f'description={repr(description)}, '
                f'deprecated={is_deprecated}, '
                f'tags=["{tag}"], '
                f'operation_id="{operation_id}", '
                # See the background branch's own identical
                # "x-notebook-to-api-return-type" comment above --
                # this endpoint's own declared 200 response schema is
                # deliberately {} too (see sync_responses above), so
                # generate_typescript_sdk has no other way to learn what
                # "result" actually contains.
                f'openapi_extra={{{sunset_extra}{timeout_extra}{rate_limit_extra}{cache_extra}"x-notebook-to-api-category": "{category}", "x-notebook-to-api-return-type": {repr(return_type)}, "security": [{{"ApiKeyAuth": []}}]}}, '
                f'responses={repr(sync_responses)})'
            )
            is_async = func.get("is_async", False)
            # Always `async def` now: the notebook function itself is run
            # through _call_notebook_function (below), which applies
            # NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS and -- for a plain
            # `def` -- runs it on the same worker threadpool FastAPI would
            # have used for a `def` endpoint anyway.
            cache_param = (
                '_cache_control: Optional[str] = Header(None, alias="Cache-Control"), '
                # One Response param only: FastAPI injects the per-request
                # Response (where verify_api_key and the rate limiters write
                # X-RateLimit-*) into a single name, and drops it when the
                # endpoint returns its own JSONResponse -- _with_quota_headers
                # copies those headers across.
                + ("" if endpoint_rate_limit else "_rl_response: Response = None, ")
                if endpoint_cache_ttl else
                # Without a cache, only an endpoint that can return its own
                # Response (dropping the X-RateLimit-* the dependencies
                # wrote) needs the handle -- take it unless the endpoint
                # rate limit already added it.
                ("" if endpoint_rate_limit else "_rl_response: Response = None, ")
            )
            lines.append(f"async def {_endpoint_python_name(func_name)}({_request_param(func, model_name)}, {rate_limit_param}{cache_param}_: None = Depends(verify_api_key)):")
            lines.extend(rate_limit_lines)
            if endpoint_cache_ttl:
                # Checked after auth and the rate limit, so a cache hit is
                # still an authenticated, counted call. "Cache-Control:
                # no-cache" skips the lookup (the fresh result still
                # refreshes the entry), the standard way to force a re-run.
                # No sort_keys: a dict argument's key order is part of its value
                # (a function may iterate it), so {"a":1,"b":2} and
                # {"b":2,"a":1} must not share one cached answer.
                lines.append(
                    f"    _cache_key = ('/{func_name}', json.dumps("
                    "jsonable_encoder(req), default=str))"
                )
                lines.append(
                    "    _cached = None if 'no-cache' in (_cache_control or '').lower() "
                    "else _cache_lookup(_cache_key)"
                )
                lines.append("    if _cached is not None:")
                lines.append(
                    f"        _RESPONSE_CACHE_HITS['/{func_name}'] = "
                    f"_RESPONSE_CACHE_HITS.get('/{func_name}', 0) + 1"
                )
                lines.append("        return _with_quota_headers(JSONResponse(")
                lines.append("            content={'result': _cached[1]},")
                lines.append(
                    "            headers={'X-Cache': 'HIT', 'Age': "
                    f"str(max(0, int({int(endpoint_cache_ttl)} - (_cached[0] - time.time()))))}},"
                )
                lines.append("        ), _rl_response)")
                # Everything from here on (the call, its error handling and
                # the cache store) runs under the key's single-flight lock;
                # it is indented after the fact below.
                cache_flight_start = len(lines)
            # _run_background_task already wraps a background function's own
            # call the same way (reporting the task "failed" with str(e)
            # instead of leaving it stuck "processing" forever), but a
            # synchronous endpoint had no equivalent at all: the notebook
            # function's own exception -- a ZeroDivisionError, a KeyError, a
            # bad file path, anything -- propagated straight out unhandled,
            # crashing with the exact same bare, detail-free "Internal
            # Server Error" the jsonable_encoder gap below already had.
            # HTTPException is re-raised as-is (not wrapped into a generic
            # 500) since a notebook function that imports fastapi itself and
            # deliberately raises one (e.g. HTTPException(404, ...)) is
            # already choosing its own status code and message on purpose.
            lines.append("    try:")
            # `timeout_overrides` (optional) is _extract_timeout_overrides'
            # {function_name: seconds} -- this endpoint's own "# notebook-
            # to-api: timeout N" directive, overriding the global
            # REQUEST_TIMEOUT_SECONDS (0 = no timeout for this one).
            lines.append(
                f"        result = await _call_notebook_function("
                f"functools.partial(notebook_module.{func_name}, {call_args}), "
                f"is_async={is_async}"
                + (f", timeout={endpoint_timeout}" if endpoint_timeout is not None else "")
                + ")"
            )
            lines.append("    except HTTPException:")
            lines.append("        raise")
            lines.append("    except TimeoutError:")
            lines.append(
                f"        _REQUEST_TIMEOUTS['/{func_name}'] = "
                f"_REQUEST_TIMEOUTS.get('/{func_name}', 0) + 1"
            )
            lines.append("        raise HTTPException(")
            lines.append("            status_code=504,")
            timeout_label = (
                f"its own timeout directive ({endpoint_timeout}s)"
                if endpoint_timeout is not None
                else "NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS ({REQUEST_TIMEOUT_SECONDS}s)"
            ) + "{_caller_timeout_note()}"
            lines.append(
                f"            detail=f\"'{func_name}' did not finish within "
                f"{timeout_label}.\","
            )
            # Marks this 504 as the app's own request timeout -- a
            # deterministic "this call takes too long", not the transient
            # gateway hiccup a 504 usually is -- so a client's retry logic
            # (both generated SDKs retry 504) knows retrying would just
            # re-run the same slow notebook function, side effects and all.
            lines.append("            headers={'X-Notebook-API-Timeout': 'true'},")
            lines.append("        )")
            lines.append("    except _NotebookTimeoutError as e:")
            lines.append(f"        _log_notebook_error('{func_name}', e.original)")
            lines.append("        raise HTTPException(")
            lines.append("            status_code=500,")
            lines.append(
                f"            detail=f\"'{func_name}' raised TimeoutError: {{_error_text(e)}}\","
            )
            lines.append("        )")
            lines.append("    except Exception as e:")
            lines.append(f"        _log_notebook_error('{func_name}', e)")
            lines.append("        raise HTTPException(")
            lines.append("            status_code=500,")
            lines.append(
                f"            detail=f\"'{func_name}' raised "
                "{_exception_name(e)}: {_error_text(e)}\","
            )
            lines.append("        )")
            # Same reasoning as _run_background_task's own jsonable_encoder
            # call: without pre-encoding here, a result FastAPI's response
            # serialization can't handle on its own (a raw numpy array, a
            # pandas DataFrame, ...) doesn't fail with anything resembling
            # this app's other error responses -- it crashes deep inside
            # FastAPI's routing internals as an unhandled ValueError, which
            # a real (non-test-client) deployment surfaces to the caller as
            # a bare "Internal Server Error" with no detail at all, unlike
            # every other failure mode this generated app already reports
            # clearly (auth, reserved names, oversized bodies, ...).
            # A function that builds its own Response (HTMLResponse,
            # StreamingResponse, FileResponse, a custom status code) gets it
            # served as-is; encoding it as data wrapped it in {"result":
            # {"status_code", "body", "raw_headers", ...}} (or a 500 for a
            # streaming body) instead of the content the notebook meant.
            lines.append("    if isinstance(result, Response):")
            lines.append("        return _with_quota_headers(result, _rl_response)")
            # A generator's body only runs when it is consumed, which used to
            # happen inside the encoding step below: an exception the
            # notebook's own code raised mid-iteration was reported as "returned
            # a value that is not JSON-serializable: <message>", hiding that
            # the function failed. Consume it here so it fails like any other
            # notebook exception.
            lines.append("    if inspect.isgenerator(result):")
            lines.append("        try:")
            lines.append("            result = _collect_limited(result)")
            lines.append("        except Exception as e:")
            lines.append(f"            _log_notebook_error('{func_name}', e)")
            lines.append("            raise HTTPException(")
            lines.append("                status_code=500,")
            lines.append(
                f"                detail=f\"'{func_name}' raised "
                "{_exception_name(e)}: {_error_text(e)}\","
            )
            lines.append("            )")
            lines.append("    try:")
            lines.append("        result = _json_safe(jsonable_encoder(_json_safe(result)))")
            lines.append("    except Exception as e:")
            lines.append(f"        _note_failure('serialization', '{func_name}', e)")
            lines.append("        raise HTTPException(")
            lines.append("            status_code=500,")
            lines.append(
                f"            detail=f\"'{func_name}' returned a value that "
                "is not JSON-serializable: "
                "{_unserializable_reason(result, e)}\","
            )
            lines.append("        )")
            lines.append("    try:")
            lines.append(f"        _nb_check_result(getattr(notebook_module, '{func_name}', None), result)")
            lines.append("    except ResultContractError as e:")
            lines.append(f"        _note_failure('result_contract', '{func_name}', e)")
            lines.append("        import logging as _logging")
            lines.append(f"        _logging.getLogger('uvicorn.error').error(\"'%s' %s\", '{func_name}', e)")
            lines.append("        raise HTTPException(")
            lines.append("            status_code=500,")
            lines.append(f"            detail=f\"'{func_name}' raised ResultContractError: {{e}}\",")
            lines.append("        )")
            lines.append("    if MAX_RESPONSE_BYTES > 0 and _json_size_exceeds(result, MAX_RESPONSE_BYTES):")
            lines.append("        raise HTTPException(")
            lines.append("            status_code=500,")
            lines.append(
                f"            detail=\"'{func_name}' returned a response larger than "
                "NOTEBOOK_API_MAX_RESPONSE_BYTES=\" + f\"{MAX_RESPONSE_BYTES:g} bytes and it was not sent\","
            )
            lines.append("        )")
            if endpoint_cache_ttl:
                lines.append(f"    _cache_store(_cache_key, result, {int(endpoint_cache_ttl)})")
                lines.append(
                    f"    _RESPONSE_CACHE_MISSES['/{func_name}'] = "
                    f"_RESPONSE_CACHE_MISSES.get('/{func_name}', 0) + 1"
                )
                lines.append(
                    "    return _with_quota_headers(JSONResponse(content={'result': result}, "
                    "headers={'X-Cache': 'MISS'}), _rl_response)"
                )
            else:
                lines.append("    return {\"result\": result}")
            if endpoint_cache_ttl:
                body = lines[cache_flight_start:]
                del lines[cache_flight_start:]
                lines.append("    async with _CacheFlight(_cache_key):")
                lines.append(
                    "        _cached = None if 'no-cache' in (_cache_control or '').lower() "
                    "else _cache_lookup(_cache_key)"
                )
                lines.append("        if _cached is not None:")
                lines.append(
                    f"            _RESPONSE_CACHE_HITS['/{func_name}'] = "
                    f"_RESPONSE_CACHE_HITS.get('/{func_name}', 0) + 1"
                )
                lines.append("            return _with_quota_headers(JSONResponse(")
                lines.append("                content={'result': _cached[1]},")
                lines.append(
                    "                headers={'X-Cache': 'HIT', 'Age': "
                    f"str(max(0, int({int(endpoint_cache_ttl)} - (_cached[0] - time.time()))))}},"
                )
                lines.append("            ), _rl_response)")
                lines.extend(("    " + line) if line.strip() else line for line in body)
        lines.append("")
    # `retired_endpoints` (optional) is {function_name: deprecation reason}
    # for deprecated functions this compile left out *because* their own
    # "sunset: YYYY-MM-DD" has arrived (see compile_notebook_to_api). A
    # plain omission would answer a caller still using one with a bare
    # 404 -- indistinguishable from a typo'd URL. Each instead gets a
    # hidden route answering 410 Gone with the same Deprecation /
    # X-Deprecation-Reason / Sunset headers it carried while still
    # served, the status RFC 9110 reserves for "intentionally removed".
    # No X-API-Key check: the answer is the same for every caller.
    for retired_name, retired_reason in sorted((retired_endpoints or {}).items()):
        headers = {"Deprecation": "true"}
        reason_header = _deprecation_header_value(retired_reason)
        if reason_header:
            headers["X-Deprecation-Reason"] = reason_header
        retired_sunset = _deprecation_sunset_date(retired_reason)
        if retired_sunset:
            headers["Sunset"] = _sunset_http_date(retired_sunset)
        detail = (
            f"'/{retired_name}' has been removed"
            + (f" (sunset {retired_sunset})" if retired_sunset else "")
            + "."
        )
        lines.append(f'@app.post("/{retired_name}", include_in_schema=False)')
        lines.append(f"def _retired_endpoint_{retired_name}():")
        lines.append(
            f"    return JSONResponse(status_code=410, "
            f"content={{'detail': {repr(detail)}}}, headers={repr(headers)})"
        )
        lines.append("")
    # A quoted annotation naming something the notebook never defines
    # (`x: 'Undefined'`) runs fine in the notebook -- Python never evaluates it
    # -- but the model's `notebook_module.Undefined` reference crashed the
    # app's import with an AttributeError. Missing names fall back to `object`
    # (accepts any value; typing.Any can't be used with isinstance()).
    if _ANNOTATION_NOTEBOOK_NAMES:
        anchor = "    _nb_atexit.register = _nb_real_atexit_register"
        names = ", ".join(repr(n) for n in sorted(_ANNOTATION_NOTEBOOK_NAMES))
        dotted = tuple(sorted(_ANNOTATION_DOTTED_ROOTS & _ANNOTATION_NOTEBOOK_NAMES))
        # A dotted annotation (`"pd.DataFrame"` where pandas is only imported
        # under `if TYPE_CHECKING:`) reads an attribute of the missing name, so
        # the stand-in answers every attribute with `object` as well.
        fallback = [
            "class _NbMissingMeta(type):",
            "    def __getattr__(cls, _attr):",
            "        if _attr.startswith('__'):",
            "            raise AttributeError(_attr)",
            "        return object",
            "class _NbMissing(object, metaclass=_NbMissingMeta):",
            "    pass",
            f"for _nb_type_name in ({names},):",
            "    if not hasattr(notebook_module, _nb_type_name):",
            f"        setattr(notebook_module, _nb_type_name, _NbMissing if _nb_type_name in {dotted!r} else object)",
        ]
        lines[lines.index(anchor) + 1:lines.index(anchor) + 1] = fallback
    return "\n".join(lines)

# Helper to write the generated FastAPI source file
def write_generated_api(code, output_path="generated/app.py"):
    output_file = Path(output_path)
    output_file.parent.mkdir(parents=True, exist_ok=True)
    with open(output_file, "w", encoding="utf-8") as f:
        f.write(code)
    print(f"Generated API written to: {output_path}")


def endpoint_openapi_metadata(
    schema_generator,
    endpoint
):

    description = (
        schema_generator
        .generate_openapi_description(
            endpoint
        )
    )

    return {

        "summary":
            description.summary,

        "description":
            description.description,

        "tags":
            description.tags
    }


def endpoint_examples(
    schema_generator,
    endpoint
):

    example = (
        schema_generator
        .generate_api_examples(
            endpoint
        )
    )

    return {

        "request":
            example.request_example,

        "response":
            example.response_example
    }


def endpoint_errors(
    schema_generator
):

    return (
        schema_generator
        .generate_api_error_docs()
    )

# Simple demo when run directly
if __name__ == "__main__":
    sample_functions = [
        {
            "name": "add",
            "args": [
                {"name": "a", "type": "int"},
                {"name": "b", "type": "int"}
            ],
            "return_type": "int"
        },
        {
            "name": "train_model",
            "args": [
                {"name": "epochs", "type": "int"}
            ],
            "return_type": "str"
        }
    ]
    generated_code = generate_fastapi_code(sample_functions)
    write_generated_api(generated_code)