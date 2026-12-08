"""The security profile compiled into a generated application.

A new application runs notebook functions in isolated child processes (NOTEBOOK_API_ISOLATE_EXECUTION=1) and
requires the kernel network filter (NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK=1), so it refuses to run notebook code
rather than run it with network access it was not allowed. A notebook that really needs the network must say so
when it is compiled (`compile --allow-network`, the dashboard's "allow_network" option, or
NOTEBOOK_API_COMPILE_ALLOW_NETWORK=1); the generated files then carry the documented opt-out
(NOTEBOOK_API_ISOLATE_ALLOW_NETWORK=1) and .compile_metadata.json records it. Nothing is inferred from the
notebook's imports: an undeclared notebook is never treated as trusted. Applications compiled before this profile
keep the settings they were generated with. Its deployment artifacts also require explicit
CORS origins (NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS=1): the app refuses to start while NOTEBOOK_API_ALLOWED_ORIGINS is unset or "*"."""
import contextlib
import contextvars
import os

_DECLARED: contextvars.ContextVar = contextvars.ContextVar("declared_network_access", default=None)


def network_access_declared() -> bool:
    """Whether the compile in progress declared that the notebook needs network access."""
    declared = _DECLARED.get()
    if declared is not None:
        return declared
    return os.environ.get("NOTEBOOK_API_COMPILE_ALLOW_NETWORK", "").strip().lower() in {"1", "true", "yes", "on"}


@contextlib.contextmanager
def declaring_network_access(declared=True):
    """`with declaring_network_access(flag):` -- the compiles in this block (and its threads) carry that declaration."""
    token = _DECLARED.set(None if declared is None else bool(declared))
    try:
        yield
    finally:
        _DECLARED.reset(token)


def profile() -> dict:
    """What the generated application is configured to do, for .compile_metadata.json."""
    allowed = network_access_declared()
    return {"isolated_execution": True, "network": "allowed" if allowed else "denied",
            "network_declared": allowed, "require_network_block": not allowed,
            "resource_limits": resource_limits()}


RESOURCE_LIMIT_VARS = {
    "memory_mb": "NOTEBOOK_API_ISOLATE_MEMORY_LIMIT_MB",
    "memory_headroom_mb": "NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB",
    "cpu_seconds": "NOTEBOOK_API_ISOLATE_CPU_LIMIT_SECONDS",
    "max_concurrent_calls": "NOTEBOOK_API_ISOLATE_MAX_PROCESSES",
    "max_open_files": "NOTEBOOK_API_ISOLATE_MAX_OPEN_FILES",
    "max_child_processes": "NOTEBOOK_API_ISOLATE_MAX_CHILD_PROCESSES",
    "max_file_mb": "NOTEBOOK_API_ISOLATE_MAX_FILE_MB",
}


def resource_limits() -> dict:
    """The per-call limits a generated app applies by default (0 would mean unlimited; setting a variable to 0 in a
    deployment is the visible opt-out)."""
    from backend.generator.api_generator import GENERATED_APP_ENV_VARS

    defaults = {e["name"]: e["default"] for e in GENERATED_APP_ENV_VARS}
    return {key: float(defaults[var]) if "." in str(defaults[var]) else int(defaults[var]) for key, var in RESOURCE_LIMIT_VARS.items()}


# Settings the deployment artifacts switch on but the app's own compiled-in default leaves off.
DEPLOYMENT_ONLY_DEFAULTS = frozenset({"NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS", "NOTEBOOK_API_ISOLATE_REQUIRE_UNPRIVILEGED_CHILD", "NOTEBOOK_API_ISOLATE_REQUIRE_RESTRICTED_READS"})


def defaults() -> dict:
    allowed = network_access_declared()
    limits = resource_limits()
    return {
        "NOTEBOOK_API_ISOLATE_EXECUTION": "1",
        "NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK": "0" if allowed else "1",
        "NOTEBOOK_API_ISOLATE_ALLOW_NETWORK": "1" if allowed else "0",
        # Baked into the image too, so a plain `docker run` applies them like compose and Kubernetes do.
        "NOTEBOOK_API_ISOLATE_MAX_FILE_MB": f"{limits['max_file_mb']:g}",
        "NOTEBOOK_API_ISOLATE_MAX_OPEN_FILES": f"{limits['max_open_files']:g}",
        "NOTEBOOK_API_ISOLATE_MAX_CHILD_PROCESSES": f"{limits['max_child_processes']:g}",
        "NOTEBOOK_API_ISOLATE_RESTRICT_READS": "1",
        # A deployment refuses to start unless notebook reads are provably confined (Landlock) and calls run unprivileged.
        "NOTEBOOK_API_ISOLATE_REQUIRE_RESTRICTED_READS": "1",
        "NOTEBOOK_API_ISOLATE_REQUIRE_UNPRIVILEGED_CHILD": "1",
        # CORS: a deployment (image, compose, Kubernetes) refuses to start with every origin allowed.
        "NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS": "1",
    }




def apply(env_vars):
    """GENERATED_APP_ENV_VARS with this compile's security defaults; entries are copied, never mutated."""
    wanted = defaults()
    result = []
    for entry in env_vars or []:
        if entry["name"] in wanted:
            entry = {**entry, "default": wanted[entry["name"]]}
        result.append(entry)
    return result
