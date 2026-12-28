"""Suite-wide guards against state leaking between tests."""
import os
import tempfile

# The suite runs single-process dashboards; tests of the production default unset this themselves.
os.environ.setdefault("NOTEBOOK_API_DASHBOARD_LOCAL_DEV", "1")
# Generated apps isolate notebook calls by default; most tests exercise them in process (tests of isolation set it).
os.environ.setdefault("NOTEBOOK_API_ISOLATE_EXECUTION", "0")
# Compiles hash-lock by default, which needs the network; tests of the default say so explicitly.
os.environ.setdefault("NOTEBOOK_API_HASH_LOCK", "0")
# Deploy refuses an image that is not hash-locked; the suite compiles without the network, so it opts in once here
# (tests/test_deploy_hash_lock_gate.py turns the gate back on).
os.environ.setdefault("NOTEBOOK_API_ALLOW_UNLOCKED_DEPLOY", "1")
# Many tests read a child's pids from outside (grandchild cleanup, cancellation, /proc peeks), which a PID namespace
# renames; they run with the seccomp signal filter only. tests/test_signal_isolation.py exercises the namespace.
os.environ.setdefault("NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION", "filter")
# The filter does not separate concurrent calls, so by default they run one at a time; many tests start several at once.
# tests/test_sibling_signal_gate.py removes this to exercise the default.
os.environ.setdefault("NOTEBOOK_API_ISOLATE_ALLOW_SIBLING_SIGNALS", "1")

# Under pytest-xdist every worker runs in its own working directory. The dashboard modules default to
# ./uploads, ./generated and ./data (relative to the working directory), so without this tests on
# different workers would list and delete each other's files. The worker directory holds real
# uploads/ (seeded with the tracked sample) and generated/ directories and symlinks to everything
# else in the repository, so relative paths such as notebooks/sample.ipynb keep working.
# (A plain single-process run stays in the checkout: pytest resolves relative --junitxml/coverage paths against the
# working directory, and moving it breaks them. The autouse fixture below empties generated/ before each test instead.)
if os.environ.get("PYTEST_XDIST_WORKER"):
    import shutil

    _repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _work = os.path.join(tempfile.gettempdir(), f"n2a-tests-{os.getpid()}-{os.environ.get('PYTEST_XDIST_WORKER', 'main')}")
    os.makedirs(_work, exist_ok=True)
    for _entry in os.listdir(_repo):
        if _entry in {".git", "uploads", "generated", "data"} or os.path.lexists(os.path.join(_work, _entry)):
            continue
        os.symlink(os.path.join(_repo, _entry), os.path.join(_work, _entry))
    os.makedirs(os.path.join(_work, "uploads"), exist_ok=True)
    os.makedirs(os.path.join(_work, "generated"), exist_ok=True)
    if os.path.isfile(os.path.join(_repo, "uploads", "sample.ipynb")):
        shutil.copy(os.path.join(_repo, "uploads", "sample.ipynb"), os.path.join(_work, "uploads"))
    os.chdir(_work)
import signal
import sys
import time

import pytest

# A suite started from a background job (`nohup pytest &`, some CI wrappers) inherits SIGINT as
# ignored, and every Python subprocess it spawns would then ignore Ctrl+C too: the CLI `--watch`
# tests, which interrupt a child with SIGINT, hung and failed only in that setup. Restore Python's
# normal handler so children start with the default.
if signal.getsignal(signal.SIGINT) == signal.SIG_IGN:
    signal.signal(signal.SIGINT, signal.default_int_handler)

_REAL_SLEEP = time.sleep


@pytest.fixture(autouse=True)
def _time_sleep_is_not_leaked():
    """A test that replaces time.sleep without restoring it makes every later
    time.sleep in the process a no-op, which silently broke the isolated-execution and
    task-cancellation tests that need a function to genuinely block."""
    yield
    if time.sleep is not _REAL_SLEEP:
        time.sleep = _REAL_SLEEP
        pytest.fail("test left time.sleep replaced; use monkeypatch.setattr")


@pytest.fixture(autouse=True, scope="module")
def _uploaded_notebooks_do_not_reach_the_next_module():
    """Listings and searches cover every uploaded notebook, so one module's uploads changed what another module, run
    after it in a random order, counted. Only files that appeared in uploads/ meanwhile are removed."""
    folder = os.path.join(os.getcwd(), "uploads")
    before = set(os.listdir(folder)) if os.path.isdir(folder) else set()
    yield
    for name in set(os.listdir(folder)) - before if os.path.isdir(folder) else ():
        path = os.path.join(folder, name)
        if os.path.isfile(path) or os.path.islink(path):
            os.unlink(path)


@pytest.fixture(autouse=True)
def _dashboard_auth_failures_do_not_carry_over():
    """The dashboard counts failed API-key attempts per client address; every
    TestClient shares one address, so one test's wrong keys must not throttle
    the next test."""
    module = sys.modules.get("backend.dashboard")
    if module is not None:
        module._AUTH_FAILURES.clear()
    metrics = sys.modules.get("backend.auth_metrics")
    if metrics is not None:
        metrics.reset()
    health = sys.modules.get("backend.observability.deployment_governance_audit_health")
    if health is not None:
        health.audit_health.reset()
    yield
    module = sys.modules.get("backend.dashboard")
    if module is not None:
        module._AUTH_FAILURES.clear()


@pytest.fixture(autouse=True)
def _compile_context_is_not_leaked():
    """An in-process `compile` command sets process-wide compile state (it compiles once per process); a test must
    not leak it into the next one."""
    yield
    import sys

    compiler = sys.modules.get("backend.compiler")  # only if the test imported it (a nested pytest run may not)
    if compiler is not None:
        compiler._DETERMINISTIC.set(None)
        compiler._RESOLUTION.set(None)


@pytest.fixture(autouse=True)
def _environment_is_not_leaked():
    """Fail a test that changes os.environ without restoring it, and restore it.

    A test that set NOTEBOOK_API_KEY directly once made 15 later tests answer 401;
    use monkeypatch.setenv/delenv (or a patch undone in a fixture) instead. Autouse
    fixtures are set up first and torn down last, so monkeypatch has already
    restored its own changes when this runs."""
    ignored = {"PYTEST_CURRENT_TEST"}  # pytest itself updates this around every test phase
    before = {k: v for k, v in os.environ.items() if k not in ignored}
    yield
    after = {k: v for k, v in os.environ.items() if k not in ignored}
    if after != before:
        changed = sorted(name for name in set(before) | set(after) if before.get(name) != after.get(name))
        current = os.environ.get("PYTEST_CURRENT_TEST")
        os.environ.clear()
        os.environ.update(before)
        if current is not None:
            os.environ["PYTEST_CURRENT_TEST"] = current
        pytest.fail("test left os.environ modified (use monkeypatch): " + ", ".join(changed))


@pytest.fixture(autouse=True)
def _package_attributes_follow_sys_modules():
    """Tests that swap a `backend.*` module in sys.modules and put the original back left the parent package's
    attribute pointing at the replacement, so `from backend import dashboard` bound a different module than
    `import backend.dashboard` -- a later test then patched one and exercised the other. Done before a test too: a
    module-scoped fixture puts the original back after the last test's own fixtures have finished."""
    _match_package_attributes()
    yield
    _match_package_attributes()


def _match_package_attributes():
    for name, module in list(sys.modules.items()):
        parent, _, child = name.rpartition(".")
        if parent == "backend" and module is not None:
            package = sys.modules.get(parent)
            if package is not None and getattr(package, child, module) is not module:
                setattr(package, child, module)


# Files whose tests bind fixed ports, start servers or containers, or change the process-wide
# working directory. Under `pytest -n auto --dist loadgroup` (the CI invocation) they all run
# one after another on a single worker; every other test file is distributed freely.
SERIAL_TEST_FILES = frozenset({
    "test_cli.py", "test_cli_remote_audit.py", "test_compose_runtime_smoke.py", "test_serve.py",
    "test_dashboard_container.py", "test_upload_routes.py", "test_load_balancer.py",
})


def pytest_addoption(parser):
    parser.addoption("--shuffle", action="store", default=None, metavar="SEED|random",
                     help="run the test modules in a random order; the seed is printed so a failure can be repeated with --shuffle=SEED")
    parser.addoption("--shuffle-scope", action="store", default="module", choices=("module", "function"),
                     help="shuffle whole modules (default) or the tests inside each module as well")


def pytest_configure(config):
    value = config.getoption("--shuffle", default=None)
    if value == "random" and not os.environ.get("PYTEST_XDIST_WORKER"):
        config.option.shuffle = str(int.from_bytes(os.urandom(4), "big"))  # fixed once, before xdist copies options


def pytest_report_header(config):
    value = config.getoption("--shuffle", default=None)
    if value:
        return f"test order shuffled ({config.getoption('--shuffle-scope')} scope) with seed {value}: repeat with --shuffle={value}"
    return None


def pytest_collection_modifyitems(config, items):
    import pytest

    for item in items:
        if item.path.name in SERIAL_TEST_FILES:
            item.add_marker(pytest.mark.xdist_group("serial"))
    seed = config.getoption("--shuffle", default=None)
    if seed:
        import random

        rng = random.Random(int(seed))
        modules: dict = {}
        for item in items:
            modules.setdefault(str(item.path), []).append(item)
        groups = list(modules.values())
        rng.shuffle(groups)
        if config.getoption("--shuffle-scope") == "function":
            for group in groups:
                if group[0].path.name not in NON_PARALLEL_TEST_FILES:
                    rng.shuffle(group)
        items[:] = [item for group in groups for item in group]


@pytest.fixture(autouse=True)
def _private_generated_directory():
    """Every test starts and ends with an empty generated/ in its private working directory, so no test can depend on
    what an earlier one compiled (the compile smoke test used to pass or fail on whether generated/ existed)."""
    import shutil

    def clean():
        if not os.path.islink("generated"):
            shutil.rmtree("generated", ignore_errors=True)
            os.makedirs("generated", exist_ok=True)

    clean()
    yield
    clean()


# Files whose tests depend on running in order in one process (a module-scoped dashboard they share and
# tamper with). They are left out of a parallel run -- whatever options reach the xdist workers -- and
# CI runs them afterwards with a plain `pytest tests/test_cli_remote_audit.py`.
NON_PARALLEL_TEST_FILES = frozenset({"test_cli_remote_audit.py"})


def pytest_ignore_collect(collection_path, config):
    parallel = bool(os.environ.get("PYTEST_XDIST_WORKER")) or bool(getattr(config.option, "numprocesses", None))
    if parallel and collection_path.name in NON_PARALLEL_TEST_FILES:
        return True
    return None


@pytest.fixture(autouse=True)
def _keep_root_test_children_root(request):
    """Isolated children that start as root drop to `nobody` (so RLIMIT_NPROC binds), and `nobody` cannot read the
    root-owned 0700 directories pytest creates. Only a root run of the suite is affected (CI is not root); the tests
    for the drop itself (test_root_process_limit.py) turn it back on."""
    name = "NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES"
    before = os.environ.get(name)
    if request.module.__name__.split(".")[-1] not in ("test_root_process_limit", "test_child_identity"):
        os.environ[name] = "0"
    yield
    if before is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = before


# Modules whose children apply the real Landlock "hide the service's stores" ruleset and then write into the shared temporary
# directory: with a store that exists, the ancestors of that store (the temporary directory too) stop accepting new files.
_NEEDS_UNPINNED_SERVICE_STATE = frozenset({"test_isolated_filesystem_restriction"})


@pytest.fixture(scope="session")
def _service_state_dir(tmp_path_factory):
    return tmp_path_factory.mktemp("service-state")  # one per xdist worker


@pytest.fixture(autouse=True)
def _isolated_service_state(request, _service_state_dir):
    """Point the service stores at this worker's own temporary directory. Their defaults are relative to the working
    directory (data/dashboard_keys.db, data/compile-slots, ...), which is the repository: tests and the isolation helpers
    used to create and modify files there, and one run committed a key store. Every other default (the key store, the
    compile slots) is derived from the governance database's directory, so one variable moves them all."""
    name = "NOTEBOOK2API_GOVERNANCE_DATABASE_PATH"
    before = os.environ.get(name)
    if request.module.__name__.split(".")[-1] not in _NEEDS_UNPINNED_SERVICE_STATE:
        os.environ[name] = str(_service_state_dir / "notebook2api.db")
    yield
    if before is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = before
