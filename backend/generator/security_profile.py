"""The security profile compiled into a generated application.

A new application runs notebook functions in isolated child processes (NOTEBOOK_API_ISOLATE_EXECUTION=1) and
requires the kernel network filter (NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK=1), so it refuses to run notebook code
rather than run it with network access it was not allowed. A notebook that really needs the network must say so
when it is compiled (`compile --allow-network`, the dashboard's "allow_network" option, or
NOTEBOOK_API_COMPILE_ALLOW_NETWORK=1); the generated files then carry the documented opt-out
(NOTEBOOK_API_ISOLATE_ALLOW_NETWORK=1) and .compile_metadata.json records it. Nothing is inferred from the
notebook's imports: an undeclared notebook is never treated as trusted. Applications compiled before this profile
keep the settings they were generated with."""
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
            "network_declared": allowed, "require_network_block": not allowed}


def defaults() -> dict:
    allowed = network_access_declared()
    return {
        "NOTEBOOK_API_ISOLATE_EXECUTION": "1",
        "NOTEBOOK_API_ISOLATE_REQUIRE_NO_NETWORK": "0" if allowed else "1",
        "NOTEBOOK_API_ISOLATE_ALLOW_NETWORK": "1" if allowed else "0",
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
