import ast
import json
import os
import shutil
import socket
import subprocess
import sys
import types
from pathlib import Path

import pytest

from backend.exporters.sdk_generator import (
    generate_python_sdk,
    generate_typescript_sdk,
    _pascal_case,
    _python_type_to_typescript,
    _json_schema_type_to_typescript,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _write_schema(tmp_path, paths):
    schema_path = tmp_path / "openapi.json"
    schema_path.write_text(
        json.dumps({"paths": paths}), encoding="utf-8"
    )
    return schema_path


def test_generate_python_sdk_produces_syntactically_valid_python(tmp_path):

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    ast.parse(source)
    assert "class NotebookAPIClient:" in source
    assert (
        "def train_model(self, payload: TrainModelRequest) -> TrainModelResponse:"
        in source
    )


def _exec_generated_client(output_path, monkeypatch):
    """Load a generated Python client module in isolation, stubbing
    `requests` (a dependency of the *generated* client, not of this repo)
    under sys.modules the same way test_generate_python_sdk_client_sends_
    correct_request does, so importing the generated source itself (not
    just parsing/compiling it) doesn't require requests to actually be
    installed in this test environment.
    """
    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.get = lambda *a, **k: None
    fake_requests.post = lambda *a, **k: None
    fake_requests.delete = lambda *a, **k: None
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(
        compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"),
        namespace,
    )
    return namespace["NotebookAPIClient"]


def test_generate_python_sdk_method_docstring_includes_the_operations_description(
    tmp_path, monkeypatch
):
    """Before this, a generated client method's docstring was pure
    hardcoded boilerplate ("Call the `/path` endpoint with JSON
    payload.") with zero connection to what the endpoint actually does --
    even though the OpenAPI schema being read right here already carries
    real documentation for it (a notebook function's own docstring, or
    this tool's own auto-generated fallback -- see api_generator.py).
    """

    schema_path = _write_schema(
        tmp_path,
        {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "description": "Train the classifier and return its accuracy.",
                }
            }
        },
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")
    ast.parse(source)

    assert "Train the classifier and return its accuracy." in source

    client_cls = _exec_generated_client(output_path, monkeypatch)
    assert "Train the classifier and return its accuracy." in client_cls.train_model.__doc__


def test_generate_python_sdk_method_docstring_falls_back_without_a_description(
    tmp_path, monkeypatch
):

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")
    ast.parse(source)

    client_cls = _exec_generated_client(output_path, monkeypatch)
    assert client_cls.train_model.__doc__ == (
        "Call the `/train_model` endpoint with JSON payload."
    )


def test_generate_python_sdk_method_docstring_survives_a_description_with_quotes_and_newlines(
    tmp_path, monkeypatch
):
    """Confirmed exploitable before description was repr()'d into the
    docstring statement rather than embedded in a hand-written triple-
    quoted literal: a description containing a triple-quote sequence, a
    lone double quote, or a backslash -- all legitimate content for a
    notebook author's own docstring, or FastAPI's own escaping of an
    unrelated field -- would close the docstring literal early and
    corrupt the rest of the generated client into a SyntaxError, the
    exact hazard e91b1fa already fixed for the compiled app itself.
    """

    tricky_description = 'Say "hi", use a \\backslash\\, and go\nmultiline. Even a triple quote: """ survives.'

    schema_path = _write_schema(
        tmp_path,
        {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "description": tricky_description,
                }
            }
        },
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")
    ast.parse(source)
    compile(source, str(output_path), "exec")

    client_cls = _exec_generated_client(output_path, monkeypatch)
    assert tricky_description in client_cls.train_model.__doc__


def test_generate_python_sdk_and_wait_docstring_includes_the_operations_description(
    tmp_path, monkeypatch
):

    schema_path = _write_schema(
        tmp_path,
        {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "description": "Train the classifier and return its accuracy.",
                    "x-notebook-to-api-async": True,
                }
            }
        },
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    client_cls = _exec_generated_client(output_path, monkeypatch)
    assert (
        "Train the classifier and return its accuracy."
        in client_cls.train_model_and_wait.__doc__
    )


def test_generate_python_sdk_reports_a_clean_error_for_invalid_json(tmp_path):
    """Before _load_openapi_schema existed, a bare json.load(f) crashed
    with json.JSONDecodeError's raw, low-level message ("Expecting
    value: line 1 column 1 (char 0)") for any --openapi file that isn't
    valid JSON, with no indication of why.
    """

    schema_path = tmp_path / "openapi.json"
    schema_path.write_text("not json at all", encoding="utf-8")
    output_path = tmp_path / "client.py"

    with pytest.raises(ValueError, match="not a valid OpenAPI JSON schema"):
        generate_python_sdk(str(schema_path), str(output_path))


def test_generate_python_sdk_hints_at_a_yaml_export_for_a_yaml_extension(tmp_path):
    """The most likely real-world cause of a JSON decode failure here is
    one this tool itself creates: POST /api/export-openapi and `export-
    openapi --format yaml` write a YAML file this function was never
    able to read -- a caller pointing export-sdk at that exact file (both
    commands read/write the same output directory by default) deserves a
    hint about what actually went wrong, not just a bare parse error.
    """

    schema_path = tmp_path / "openapi.yaml"
    schema_path.write_text("paths:\n  /add:\n    post: {}\n", encoding="utf-8")
    output_path = tmp_path / "client.py"

    with pytest.raises(ValueError, match="export-openapi --format yaml"):
        generate_python_sdk(str(schema_path), str(output_path))


def test_generate_typescript_sdk_reports_a_clean_error_for_invalid_json(tmp_path):

    schema_path = tmp_path / "openapi.json"
    schema_path.write_text("not json at all", encoding="utf-8")
    output_path = tmp_path / "client.ts"

    with pytest.raises(ValueError, match="not a valid OpenAPI JSON schema"):
        generate_typescript_sdk(str(schema_path), str(output_path))


def test_generate_python_sdk_skips_non_post_endpoints(tmp_path):

    schema_path = _write_schema(
        tmp_path,
        {
            "/train_model": {"post": {"operationId": "train_model"}},
            "/health": {"get": {"operationId": "health_check"}},
        },
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert "def train_model(" in source
    assert "def health_check(" not in source


def test_generate_python_sdk_sends_api_key_header(tmp_path):
    """The generated app rejects every request without an X-API-Key header
    (see verify_api_key in api_generator.py). The generated client must
    send one by default instead of silently 401ing on every call.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert '"X-API-Key": self.api_key' in source
    assert "notebook-to-api-dev-key" in source


def test_generate_python_sdk_client_reads_the_notebook_api_key_env_var(
    tmp_path, monkeypatch
):
    """The generated constructor's own `api_key or os.getenv('NOTEBOOK_API_KEY',
    ...)` falls back to this env var when no `api_key` is passed
    explicitly -- letting a caller run the generated client against a
    dashboard whose NOTEBOOK_API_KEY was changed from its default without
    hardcoding the new key in source. An explicit `api_key` still takes
    precedence over the env var, exactly like passing an explicit value
    to any other `x or os.getenv(...)` fallback would.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"), namespace)

    monkeypatch.setenv("NOTEBOOK_API_KEY", "env-configured-key")

    env_client = namespace["NotebookAPIClient"]("http://localhost:8000")
    assert env_client.api_key == "env-configured-key"

    explicit_client = namespace["NotebookAPIClient"](
        "http://localhost:8000", api_key="explicit-key"
    )
    assert explicit_client.api_key == "explicit-key"


def test_generate_python_sdk_constructor_accepts_a_configurable_timeout(tmp_path):
    """`requests` has no default socket timeout of its own -- a call with
    none set can hang indefinitely on a server that accepts the
    connection but never responds. Before this, the generated client
    never passed `timeout=` to any of its requests.* calls at all, and
    its constructor had no way to configure one either.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert "timeout: float = 30.0" in source
    assert "self.timeout = timeout" in source
    # Every requests.* call this client makes must actually use it: the 10
    # hardcoded task methods (get_task, list_tasks, delete_task,
    # delete_completed_tasks, delete_failed_tasks, redeliver_task_webhook,
    # cancel_task, retry_task, cleanup_tasks, reset_tasks, plus the single
    # "/train_model" path this test's own schema declares -- wait_for_task
    # makes no request of its own, it only calls self.get_task), plus the
    # 10 hardcoded health/ready/info/config/metrics/metrics_prometheus/
    # uptime/auth_status/auth_info/auth_validate methods.
    assert source.count("timeout=self.timeout") == 24


def test_generate_python_sdk_uses_the_configured_timeout_for_a_request(
    tmp_path, monkeypatch
):

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    calls = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"result": 42}

    def fake_post(url, json=None, headers=None, timeout=None, params=None):
        calls.append(timeout)
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.post = fake_post
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000", timeout=5.0)
    client.train_model({"a": 1})

    assert calls == [5.0]


def test_generate_typescript_sdk_constructor_accepts_a_configurable_timeout(
    tmp_path,
):
    """Mirrors
    test_generate_python_sdk_constructor_accepts_a_configurable_timeout
    for the TypeScript client -- fetch() has no default timeout of its
    own either, and none of the generated methods passed an AbortSignal
    at all before this.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert "timeoutMs?: number;" in source
    assert "this.timeoutMs = options.timeoutMs ?? 30000;" in source
    # Every fetch() call this client makes must actually use it: the 10
    # hardcoded task methods (getTask, listTasks, deleteTask,
    # deleteCompletedTasks, deleteFailedTasks, redeliverTaskWebhook,
    # retryTask, cleanupTasks, resetTasks, plus the single shared private
    # `request()` helper every POST-path method -- "/train_model" in this
    # test's own schema -- funnels through, regardless of how many such
    # paths exist), plus the 10 hardcoded health/ready/info/config/
    # metrics/metricsPrometheus/uptime/authStatus/authInfo/authValidate
    # methods.
    # getTask now combines the timeout with a caller-supplied signal on one line, so 22 plain ones remain.
    assert source.count("signal: AbortSignal.timeout(this.timeoutMs),") == 22
    assert "combineAbortSignals(AbortSignal.timeout(this.timeoutMs), callerSignal)" in source


def test_generate_python_sdk_method_name_handles_multi_segment_paths(tmp_path):
    """Real compiled apps expose built-in multi-segment POST paths like
    /tasks/cleanup and /tasks/reset alongside notebook-derived endpoints.
    A naive path-to-identifier conversion that only strips the leading
    slash leaves the rest of the slashes in place, producing an invalid
    `def tasks/cleanup(...)`.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/tasks/cleanup": {"post": {"operationId": "cleanup_tasks"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    ast.parse(source)
    assert (
        "def tasks_cleanup(self, payload: TasksCleanupRequest) "
        "-> TasksCleanupResponse:" in source
    )


def test_generate_python_sdk_disambiguates_paths_that_collide_on_method_name(tmp_path):
    """Confirmed exploitable before this fix: a notebook function literally
    named "tasks_cleanup" (path "/tasks_cleanup") collides with the
    always-present built-in "/tasks/cleanup" route -- both sanitize to
    the same identifier "tasks_cleanup". The second `def` silently
    shadowed the first at class-body evaluation time, permanently hiding
    one endpoint from the generated SDK with no error anywhere.
    """

    schema_path = _write_schema(
        tmp_path,
        {
            "/tasks/cleanup": {"post": {"operationId": "cleanup_tasks"}},
            "/tasks_cleanup": {"post": {"operationId": "tasks_cleanup"}},
        },
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    ast.parse(source)
    assert source.count(
        "def tasks_cleanup(self, payload: TasksCleanupRequest) "
        "-> TasksCleanupResponse:"
    ) == 1
    assert source.count(
        "def tasks_cleanup_2(self, payload: TasksCleanup2Request) "
        "-> TasksCleanup2Response:"
    ) == 1


@pytest.mark.parametrize(
    "colliding_name",
    [
        "get_task",
        "wait_for_task",
        "list_tasks",
        "delete_task",
        "delete_completed_tasks",
        "delete_failed_tasks",
    ],
)
def test_generate_python_sdk_disambiguates_a_path_colliding_with_a_hardcoded_client_method(
    tmp_path, colliding_name
):
    """Confirmed exploitable before this fix: get_task/wait_for_task/
    list_tasks/delete_task/delete_completed_tasks/delete_failed_tasks are
    emitted unconditionally, outside _build_method_names' per-path loop
    entirely -- so a notebook function landing on one of those exact
    names (none of them are reserved server-side; only the compiled app's
    own route names are, via RESERVED_INFRASTRUCTURE_NAMES in
    api_generator.py) produced a second, identically-named `def` that
    silently shadowed the real hardcoded method at class-body evaluation
    time, breaking task polling/management for every *other* endpoint
    that relies on it too (e.g. every *_and_wait companion calls
    self.wait_for_task(...) internally).
    """

    schema_path = _write_schema(
        tmp_path,
        {f"/{colliding_name}": {"post": {"operationId": colliding_name}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    pascal = _pascal_case(f"{colliding_name}_2")

    ast.parse(source)
    assert source.count(f"def {colliding_name}(") == 1
    assert (
        f"def {colliding_name}_2(self, payload: {pascal}Request) "
        f"-> {pascal}Response:" in source
    )


@pytest.mark.parametrize(
    "colliding_name", ["base_url", "api_key", "timeout", "max_retries", "backoff_factor"]
)
def test_generate_python_sdk_disambiguates_a_path_colliding_with_an_instance_attribute(
    tmp_path, colliding_name
):
    """Confirmed exploitable before this fix: base_url/api_key/timeout
    are the client's own __init__-set *instance attributes* (every other
    method reads self.base_url/self.api_key/self.timeout for exactly
    that reason) -- not just names an unrelated method happened to
    share. A notebook path sanitizing to one of these compiled into a
    same-named client *method* fine, but an instance attribute set in
    __init__ shadows a class-level method of the same name on attribute
    lookup: `self.base_url` from then on resolves to the string, not the
    method, so calling client.base_url(...) fails with "'str' object is
    not callable", with nothing about the method definition itself
    signaling why.
    """

    schema_path = _write_schema(
        tmp_path,
        {f"/{colliding_name}": {"post": {"operationId": colliding_name}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    pascal = _pascal_case(f"{colliding_name}_2")

    ast.parse(source)
    assert (
        f"def {colliding_name}_2(self, payload: {pascal}Request) "
        f"-> {pascal}Response:" in source
    )


@pytest.mark.parametrize(
    "colliding_name", ["baseUrl", "apiKey", "timeoutMs", "maxRetries", "backoffFactor"]
)
def test_generate_typescript_sdk_disambiguates_a_path_colliding_with_an_instance_field(
    tmp_path, colliding_name
):
    """Mirrors
    test_generate_python_sdk_disambiguates_a_path_colliding_with_an_instance_attribute
    for the TypeScript client: baseUrl/apiKey/timeoutMs are its own
    private instance fields, and a class can't declare a field and a
    method under the same identifier at all -- "Duplicate identifier" at
    TypeScript compile time.
    """

    schema_path = _write_schema(
        tmp_path,
        {f"/{colliding_name}": {"post": {"operationId": colliding_name}}},
    )
    output_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert f"async {colliding_name}_2(" in source


def test_generate_python_sdk_wait_for_task_still_works_when_a_notebook_function_is_named_wait_for_task(
    tmp_path, monkeypatch
):
    """Behavioral, not just structural: the real hardcoded wait_for_task
    helper must still poll correctly -- not have been silently replaced
    by the notebook's own colliding /wait_for_task endpoint's method --
    even when such a collision exists in the same schema.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/wait_for_task": {"post": {"operationId": "wait_for_task"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    responses = [{"status": "processing"}, {"status": "completed", "result": 42}]
    calls = []

    class FakeResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    def fake_get(url, headers=None, timeout=None, params=None):
        calls.append(1)
        return FakeResponse(responses[len(calls) - 1])

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.get = fake_get
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    task = client.wait_for_task("abc123", poll_interval=0, timeout=5)

    assert task == {"status": "completed", "result": 42}


def test_generate_python_sdk_client_sends_correct_request(tmp_path, monkeypatch):
    """Load the generated client in isolation (mocking requests.post) to
    confirm the method actually builds the right URL/payload/header,
    rather than only checking the source text contains the right tokens.

    `requests` is a dependency of the *generated* client, not of this
    repo, so a fake module is registered under sys.modules rather than
    adding requests to this project's own requirements.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    calls = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"result": 42}

    def fake_post(url, json=None, headers=None, timeout=None, params=None):
        calls.append({"url": url, "json": json, "headers": headers})
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.post = fake_post
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    result = client.train_model({"a": 1})

    assert result == {"result": 42}
    assert calls[0]["url"] == "http://localhost:8000/train_model"
    assert calls[0]["json"] == {"a": 1}
    assert calls[0]["headers"] == {"X-API-Key": "notebook-to-api-dev-key"}


def test_generate_python_sdk_warns_on_call_to_a_deprecated_endpoint(
    tmp_path, monkeypatch
):
    """Confirmed missing before this feature: a "# notebook-to-api:
    deprecated" directive already marks the compiled operation's own
    OpenAPI "deprecated": true, but nothing in either generated SDK ever
    read that field -- a developer using the generated Python client got
    no signal at all that a method they're calling hits a deprecated
    endpoint, unlike a caller reading /docs directly (Swagger UI's own
    strikethrough) or the endpoint's own OpenAPI schema.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/old_add": {"post": {"operationId": "old_add", "deprecated": True}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")
    ast.parse(source)
    assert "import warnings" in source

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"result": 1}

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.post = lambda *a, **k: FakeResponse()
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(source, str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000")

    with pytest.warns(DeprecationWarning, match="old_add"):
        client.old_add({"a": 1, "b": 2})


def test_generate_python_sdk_does_not_warn_for_a_non_deprecated_endpoint(
    tmp_path, monkeypatch
):

    schema_path = _write_schema(
        tmp_path,
        {"/add": {"post": {"operationId": "add"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")
    assert "_KNOWN_DEPRECATED_PATHS = ()" in source

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"result": 3}

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.post = lambda *a, **k: FakeResponse()
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(source, str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000")

    import warnings as warnings_module
    with warnings_module.catch_warnings():
        warnings_module.simplefilter("error")
        client.add({"a": 1, "b": 2})


def test_generate_typescript_sdk_marks_a_deprecated_endpoint(tmp_path):

    schema_path = _write_schema(
        tmp_path,
        {"/old_add": {"post": {"operationId": "old_add", "deprecated": True}}},
    )
    output_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert "@deprecated" in source
    assert 'console.warn("old_add() is deprecated.");' in source


def test_generate_typescript_sdk_omits_deprecation_markers_when_not_deprecated(
    tmp_path,
):

    schema_path = _write_schema(
        tmp_path,
        {"/add": {"post": {"operationId": "add"}}},
    )
    output_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert "@deprecated" not in source
    assert '() is deprecated.");' not in source


def test_generate_python_sdk_metrics_prometheus_returns_raw_text_not_json(
    tmp_path, monkeypatch
):
    """GET /metrics/prometheus returns Prometheus text exposition format,
    not JSON like every other infra method (health/ready/info/config/
    metrics/uptime/auth_status/auth_info/auth_validate) -- confirmed
    missing before this fix: metrics_prometheus had no client method of
    its own here at all, even though the server-side route already
    existed. A FakeResponse whose .json() raises (the same way a real
    `requests.Response.json()` would on a non-JSON body) confirms this
    method genuinely reads .text, not .json().
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")
    assert "def metrics_prometheus(self) -> str:" in source

    calls = []

    class FakeResponse:
        text = "# HELP notebook_api_tasks_total Total tasks\nnotebook_api_tasks_total 3\n"

        def raise_for_status(self):
            pass

        def json(self):
            raise ValueError("not JSON")

    def fake_get(url, headers=None, timeout=None, params=None):
        calls.append(url)
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.get = fake_get
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(source, str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    result = client.metrics_prometheus()

    assert result == "# HELP notebook_api_tasks_total Total tasks\nnotebook_api_tasks_total 3\n"
    assert calls == ["http://localhost:8000/metrics/prometheus"]


def test_generate_python_sdk_metrics_prometheus_is_a_reserved_client_method_name(
    tmp_path,
):
    """A notebook function named "metrics_prometheus" must not be allowed
    to silently shadow the real client method above (the same
    RESERVED_CLIENT_METHOD_NAMES hazard every other hardcoded method here
    already guards against)."""

    schema_path = _write_schema(
        tmp_path,
        {"/metrics_prometheus": {"post": {"operationId": "metrics_prometheus"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert "def metrics_prometheus_2(" in source
    assert source.count("def metrics_prometheus(") == 1


def test_generate_python_sdk_includes_task_polling_helpers(tmp_path):
    """A long-running notebook function's endpoint doesn't return its
    result directly -- it enqueues a background task and returns
    {"task_id": ..., "status": "processing"} (see LONG_RUNNING_KEYWORDS in
    api_generator.py). Before get_task/wait_for_task existed, the
    generated client had no way to actually retrieve that result short of
    a caller hand-writing their own polling loop against GET
    /tasks/{task_id}.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    ast.parse(source)
    assert "def get_task(self, task_id: str) -> dict:" in source
    assert "def wait_for_task(self, task_id: str" in source


def test_generate_python_sdk_get_task_sends_correct_request(tmp_path, monkeypatch):

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    calls = []

    class FakeResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    def fake_get(url, headers=None, timeout=None, params=None):
        calls.append({"url": url, "headers": headers})
        return FakeResponse({"status": "completed", "result": 42})

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.get = fake_get
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    task = client.get_task("abc123")

    assert task == {"status": "completed", "result": 42}
    assert calls[0]["url"] == "http://localhost:8000/tasks/abc123"
    assert calls[0]["headers"] == {"X-API-Key": "notebook-to-api-dev-key"}


def test_generate_python_sdk_wait_for_task_polls_until_terminal_status(tmp_path, monkeypatch):

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    responses = [
        {"status": "processing"},
        {"status": "processing"},
        {"status": "completed", "result": 42},
    ]
    calls = []

    class FakeResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    def fake_get(url, headers=None, timeout=None, params=None):
        calls.append(1)
        return FakeResponse(responses[len(calls) - 1])

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.get = fake_get
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    task = client.wait_for_task("abc123", poll_interval=0, timeout=5)

    assert task == {"status": "completed", "result": 42}
    assert len(calls) == 3


def test_generate_python_sdk_wait_for_task_raises_timeout_error(tmp_path, monkeypatch):

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"status": "processing"}

    def fake_get(url, headers=None, timeout=None, params=None):
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.get = fake_get
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000")

    with pytest.raises(TimeoutError):
        client.wait_for_task("abc123", poll_interval=0, timeout=0)


def test_generate_python_sdk_wait_for_task_raises_for_a_not_found_task(tmp_path, monkeypatch):
    """Before the generated app's GET /tasks/{task_id} was fixed to return
    a real 404 for an unknown/evicted task_id (generator/api_generator.py)
    instead of a 200 with {"error": "Task not found"}, this exact
    get_task/wait_for_task contract -- relying on
    requests.Response.raise_for_status() to signal failure -- silently
    did nothing: raise_for_status() only raises for a non-2xx status, and
    wait_for_task's own `task.get('status') != 'processing'` check saw a
    missing 'status' key on the error body and treated it as a finished
    task, handing the error dict back to the caller as if it were the
    real result. Simulating the now-fixed 404 here confirms get_task and
    wait_for_task actually propagate that failure instead of masking it --
    and, now that wait_for_task retries a *transient* failure (429/502/
    503/504) instead of raising immediately (see
    test_generate_python_sdk_wait_for_task_retries_transient_errors_
    before_succeeding below), that a 404 specifically -- carried on
    FakeHTTPError's own `.response.status_code`, mirroring how a real
    requests.exceptions.HTTPError raised by raise_for_status() always
    carries the original response on `.response` -- is still treated as
    permanent and propagates on the very first attempt, not retried.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    class FakeHTTPError(Exception):
        def __init__(self, message, response=None):
            super().__init__(message)
            self.response = response

    class FakeResponse:
        status_code = 404

        def raise_for_status(self):
            raise FakeHTTPError("404 Client Error: Not Found", response=self)

        def json(self):
            return {"detail": "Task abc123 not found"}

    calls = []

    def fake_get(url, headers=None, timeout=None, params=None):
        calls.append(1)
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.get = fake_get
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000")

    with pytest.raises(FakeHTTPError):
        client.get_task("abc123")

    calls.clear()

    with pytest.raises(FakeHTTPError):
        client.wait_for_task("abc123", poll_interval=0, timeout=5)

    assert len(calls) == 1, "a 404 must propagate on the first attempt, not be retried"


def test_generate_python_sdk_wait_for_task_retries_transient_errors_before_succeeding(
    tmp_path, monkeypatch
):
    """Confirmed exploitable before this fix: wait_for_task's whole
    contract, per its own docstring, is "poll until finished or timeout
    elapses" -- but a single transient failure while polling (a 429 from
    the generated app's own rate limiter, a 503 from a server mid-
    restart, or a bare connection error) propagated straight out of the
    loop and aborted the wait immediately, instead of being retried like
    any other still-processing task. Exercises both shapes: an
    HTTPError-style failure carrying a transient `.response.status_code`,
    and a raw connection-level failure carrying no `.response` at all.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    class FakeHTTPError(Exception):
        def __init__(self, message, response=None):
            super().__init__(message)
            self.response = response

    class FakeConnectionError(Exception):
        pass

    class FakeResponse:
        def __init__(self, status_code, payload=None):
            self.status_code = status_code
            self._payload = payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise FakeHTTPError(
                    f"{self.status_code} error", response=self
                )

        def json(self):
            return self._payload

    # First call: a 503 (transient HTTP status). Second call: a bare
    # connection error (no `.response` at all -- the real
    # requests.exceptions.ConnectionError shape). Third call: succeeds.
    responses = [
        FakeResponse(503),
        FakeConnectionError("connection reset"),
        FakeResponse(200, {"status": "completed", "result": 42}),
    ]
    calls = []

    def fake_get(url, headers=None, timeout=None, params=None):
        calls.append(1)
        response = responses[len(calls) - 1]
        if isinstance(response, Exception):
            raise response
        return response

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.get = fake_get
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    task = client.wait_for_task("abc123", poll_interval=0, timeout=5)

    assert task == {"status": "completed", "result": 42}
    assert len(calls) == 3


def test_generate_python_sdk_wait_for_task_still_times_out_when_transient_errors_persist(
    tmp_path, monkeypatch
):
    """A transient failure must still respect `timeout` -- retrying
    forever would defeat wait_for_task's own timeout contract just as
    badly as never retrying at all.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    class FakeHTTPError(Exception):
        def __init__(self, message, response=None):
            super().__init__(message)
            self.response = response

    class FakeResponse:
        status_code = 503

        def raise_for_status(self):
            raise FakeHTTPError("503 error", response=self)

    def fake_get(url, headers=None, timeout=None, params=None):
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.get = fake_get
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000")

    with pytest.raises(TimeoutError):
        client.wait_for_task("abc123", poll_interval=0, timeout=0)


def test_generate_python_sdk_background_endpoint_gets_an_and_wait_companion(tmp_path):
    """Before this fix, a background endpoint's generated method looked
    identical to a synchronous one: it returned {"task_id": ...,
    "status": "processing"} immediately, with nothing in the generated
    client actually connecting that to get_task/wait_for_task -- a caller
    had no way to tell, from the client alone, that train_model(...)
    doesn't return the real result.
    """

    schema_path = _write_schema(
        tmp_path,
        {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "x-notebook-to-api-async": True,
                }
            },
        },
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    ast.parse(source)
    assert (
        "def train_model_and_wait(self, payload: TrainModelRequest, "
        "callback_url: Optional[str] = None, "
        "poll_interval: float = 1.0, timeout: float = 60.0) -> "
        "TrainModelTaskResult:"
        in source
    )
    assert "processing" in source.split("def train_model(")[1].split("def ")[0]


def test_generate_python_sdk_synchronous_endpoint_gets_no_and_wait_companion(
    tmp_path,
):

    schema_path = _write_schema(
        tmp_path,
        {"/add": {"post": {"operationId": "add"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert "add_and_wait" not in source


def test_generate_python_sdk_and_wait_disambiguates_against_a_colliding_real_endpoint(
    tmp_path,
):
    """A real notebook function could easily be named
    "train_model_and_wait" -- the synthesized companion for the
    background "/train_model" endpoint must not silently collide with
    (and shadow) that real, separate endpoint's own method.
    """

    schema_path = _write_schema(
        tmp_path,
        {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "x-notebook-to-api-async": True,
                }
            },
            "/train_model_and_wait": {
                "post": {
                    "operationId": "train_model_and_wait",
                    "x-notebook-to-api-async": True,
                }
            },
        },
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    ast.parse(source)
    # The real "/train_model_and_wait" endpoint's own method.
    assert source.count(
        "def train_model_and_wait(self, payload: TrainModelAndWaitRequest, "
        "callback_url: Optional[str] = None) -> TrainModelAndWaitResponse:"
    ) == 1
    # The synthesized companion for "/train_model" was pushed to a
    # disambiguated name instead of colliding with it.
    assert (
        "def train_model_and_wait_2(self, payload: TrainModelRequest, "
        "callback_url: Optional[str] = None, "
        "poll_interval: float = 1.0, timeout: float = 60.0) -> "
        "TrainModelTaskResult:"
        in source
    )


def test_generate_python_sdk_and_wait_submits_then_polls_to_completion(
    tmp_path, monkeypatch
):
    """Behavioral, not just structural: calling the companion method must
    actually submit the task and then poll it through to its finished
    result, in one call.
    """

    schema_path = _write_schema(
        tmp_path,
        {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "x-notebook-to-api-async": True,
                }
            },
        },
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    post_calls = []
    get_calls = []

    class FakePostResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"task_id": "abc123", "status": "processing"}

    class FakeGetResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    def fake_post(url, json=None, headers=None, timeout=None, params=None):
        post_calls.append({"url": url, "json": json, "params": params})
        return FakePostResponse()

    get_responses = [
        {"status": "processing"},
        {"status": "completed", "result": 42},
    ]

    def fake_get(url, headers=None, timeout=None, params=None):
        get_calls.append(url)
        return FakeGetResponse(get_responses[len(get_calls) - 1])

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.post = fake_post
    fake_requests.get = fake_get
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    result = client.train_model_and_wait({"epochs": 5}, poll_interval=0, timeout=5)

    assert result == {"status": "completed", "result": 42}
    assert post_calls == [
        {
            "url": "http://localhost:8000/train_model",
            "json": {"epochs": 5},
            "params": None,
        }
    ]
    assert get_calls == [
        "http://localhost:8000/tasks/abc123",
        "http://localhost:8000/tasks/abc123",
    ]


def test_generate_python_sdk_includes_task_management_helpers(tmp_path):
    """Every compiled app guarantees GET /tasks, DELETE /tasks/{task_id},
    DELETE /tasks/completed, and DELETE /tasks/failed (see
    RESERVED_INFRASTRUCTURE_NAMES in api_generator.py), but the per-path
    loop only emits a method for POST paths -- before this, the generated
    client had get_task/wait_for_task for polling a single already-known
    task, but no way to see what else is running or clear out finished
    tasks.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    ast.parse(source)
    assert (
        "def list_tasks(\n"
        "        self, status: Optional[str] = None, limit: Optional[int] = None, "
        "offset: Optional[int] = None,\n"
        "        webhook_delivery_failed: Optional[bool] = None,\n"
        "        timed_out: Optional[bool] = None,\n"
        "        endpoint: Optional[str] = None,\n"
        "    ) -> dict:"
    ) in source
    assert "def delete_task(self, task_id: str) -> dict:" in source
    assert "def delete_completed_tasks(self, endpoint: Optional[str] = None) -> dict:" in source
    assert "def delete_failed_tasks(self, timed_out: Optional[bool] = None, endpoint: Optional[str] = None) -> dict:" in source


def test_generate_python_sdk_list_tasks_sends_correct_request(tmp_path, monkeypatch):

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    calls = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"active_tasks": 0, "tasks": {}}

    def fake_get(url, headers=None, timeout=None, params=None):
        calls.append({"url": url, "headers": headers, "params": params})
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.get = fake_get
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    result = client.list_tasks()

    assert result == {"active_tasks": 0, "tasks": {}}
    assert calls == [
        {
            "url": "http://localhost:8000/tasks",
            "headers": {"X-API-Key": "notebook-to-api-dev-key"},
            "params": {},
        }
    ]


def test_generate_python_sdk_list_tasks_forwards_status_limit_offset(tmp_path, monkeypatch):
    """Confirmed exploitable before this fix: list_tasks() accepted no
    arguments at all and always sent a bare `/tasks` request, so the
    status/limit/offset filtering the generated server's own GET /tasks
    accepts (see api_generator.py) was entirely unreachable through this
    client -- a caller had to bypass it and issue the raw HTTP request
    themselves to use it.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    calls = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"tasks": {}}

    def fake_get(url, headers=None, timeout=None, params=None):
        calls.append(params)
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.get = fake_get
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000")

    client.list_tasks(status="failed")
    client.list_tasks(limit=10, offset=20)
    client.list_tasks(status="completed", limit=5, offset=0)

    assert calls == [
        {"status": "failed"},
        {"limit": 10, "offset": 20},
        {"status": "completed", "limit": 5, "offset": 0},
    ]


def test_generate_python_sdk_list_tasks_forwards_webhook_delivery_failed(
    tmp_path, monkeypatch
):
    """Mirrors test_generate_python_sdk_list_tasks_forwards_status_limit_offset
    for the newly added webhook_delivery_failed filter -- before this, a
    caller who'd already learned from metrics() that some automatic
    webhook deliveries had failed had no way to find out *which* tasks
    those were through this client at all.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    calls = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"tasks": {}}

    def fake_get(url, headers=None, timeout=None, params=None):
        calls.append(params)
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.get = fake_get
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000")

    client.list_tasks(webhook_delivery_failed=True)
    client.list_tasks(status="failed", webhook_delivery_failed=False, limit=5)
    client.list_tasks()

    assert calls == [
        {"webhook_delivery_failed": True},
        {"status": "failed", "webhook_delivery_failed": False, "limit": 5},
        {},
    ]


def test_generate_python_sdk_delete_task_sends_correct_request(tmp_path, monkeypatch):

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    calls = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"message": "Task deleted", "task_id": "abc123"}

    def fake_delete(url, headers=None, timeout=None, params=None):
        calls.append({"url": url, "headers": headers})
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.delete = fake_delete
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    result = client.delete_task("abc123")

    assert result == {"message": "Task deleted", "task_id": "abc123"}
    assert calls == [
        {
            "url": "http://localhost:8000/tasks/abc123",
            "headers": {"X-API-Key": "notebook-to-api-dev-key"},
        }
    ]


def test_generate_python_sdk_delete_completed_and_failed_tasks_send_correct_requests(
    tmp_path, monkeypatch
):

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    calls = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"deleted": 0}

    def fake_delete(url, headers=None, timeout=None, params=None):
        calls.append(url)
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.delete = fake_delete
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    client.delete_completed_tasks()
    client.delete_failed_tasks()

    assert calls == [
        "http://localhost:8000/tasks/completed",
        "http://localhost:8000/tasks/failed",
    ]


def test_generate_python_sdk_redeliver_task_webhook_sends_correct_request(
    tmp_path, monkeypatch
):
    """POST /tasks/{task_id}/redeliver-webhook already exists server-side
    (redeliver_task_webhook in api_generator.py), and this client already
    gained verify_webhook_signature to check a delivered webhook's
    signature -- but nothing let a caller actually trigger a redelivery
    through the generated client itself.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    calls = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "task_id": "abc123",
                "webhook": {"delivered": True, "attempts": 1, "status_code": 200},
                "webhook_redelivery_count": 1,
            }

    def fake_post(url, headers=None, timeout=None, params=None):
        calls.append({"url": url, "headers": headers})
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.post = fake_post
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    result = client.redeliver_task_webhook("abc123")

    assert result == {
        "task_id": "abc123",
        "webhook": {"delivered": True, "attempts": 1, "status_code": 200},
        "webhook_redelivery_count": 1,
    }
    assert calls == [
        {
            "url": "http://localhost:8000/tasks/abc123/redeliver-webhook",
            "headers": {"X-API-Key": "notebook-to-api-dev-key"},
        }
    ]


def test_generate_python_sdk_retry_task_sends_correct_request(tmp_path, monkeypatch):
    """POST /tasks/{task_id}/retry already exists server-side (retry_task
    in api_generator.py) and actually re-executes a failed task's own
    underlying function, unlike redeliver_task_webhook above -- but
    nothing let a caller trigger that through the generated client
    itself.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    calls = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "task_id": "def456", "status": "processing",
                "retried_from": "abc123",
            }

    def fake_post(url, headers=None, timeout=None, params=None):
        calls.append({"url": url, "headers": headers})
        return FakeResponse()

    namespace = _exec_python_client_with_fake_requests(
        output_path, monkeypatch, post=fake_post
    )

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    result = client.retry_task("abc123")

    assert result == {
        "task_id": "def456", "status": "processing", "retried_from": "abc123",
    }
    assert calls == [
        {
            "url": "http://localhost:8000/tasks/abc123/retry",
            "headers": {"X-API-Key": "notebook-to-api-dev-key"},
        }
    ]


def test_generate_python_sdk_cleanup_tasks_sends_correct_request(tmp_path, monkeypatch):
    """POST /tasks/cleanup already exists server-side (cleanup_tasks in
    api_generator.py) but had no client method of its own, the same gap
    delete_completed_tasks/delete_failed_tasks above already closed for
    the two single-status deletes it combines.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    calls = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"completed_deleted": 4, "failed_deleted": 2, "remaining_tasks": 1}

    def fake_post(url, headers=None, timeout=None, params=None):
        calls.append({"url": url, "headers": headers})
        return FakeResponse()

    namespace = _exec_python_client_with_fake_requests(
        output_path, monkeypatch, post=fake_post
    )

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    result = client.cleanup_tasks()

    assert result == {
        "completed_deleted": 4, "failed_deleted": 2, "remaining_tasks": 1,
    }
    assert calls == [
        {
            "url": "http://localhost:8000/tasks/cleanup",
            "headers": {"X-API-Key": "notebook-to-api-dev-key"},
        }
    ]


def test_generate_python_sdk_reset_tasks_sends_correct_request(tmp_path, monkeypatch):
    """POST /tasks/reset already exists server-side (reset_tasks in
    api_generator.py) but had no client method of its own.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    calls = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"deleted_tasks": 7}

    def fake_post(url, headers=None, timeout=None, params=None):
        calls.append({"url": url, "headers": headers})
        return FakeResponse()

    namespace = _exec_python_client_with_fake_requests(
        output_path, monkeypatch, post=fake_post
    )

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    result = client.reset_tasks()

    assert result == {"deleted_tasks": 7}
    assert calls == [
        {
            "url": "http://localhost:8000/tasks/reset",
            "headers": {"X-API-Key": "notebook-to-api-dev-key"},
        }
    ]


def test_generate_python_sdk_retry_task_name_takes_priority_over_a_colliding_path(
    tmp_path,
):
    """Same collision hazard as redeliver_task_webhook's own test above,
    for the newly hardcoded retry_task method.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/retry_task": {"post": {"operationId": "retry_task"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    ast.parse(source)
    assert "def retry_task(self, task_id: str, force: bool = False) -> dict:" in source
    assert (
        "def retry_task_2(self, payload: "
        "RetryTask2Request) -> RetryTask2Response:"
        in source
    )


def test_generate_python_sdk_includes_infrastructure_helpers(tmp_path):
    """Every compiled app guarantees GET /health, /ready, /info, /config,
    /metrics, /uptime, /auth/status, /auth/info, and /auth/validate (see
    RESERVED_INFRASTRUCTURE_NAMES in api_generator.py), but the per-path
    loop only emits a method for POST paths -- before this, a caller
    wanting a liveness/readiness probe, service info, its own runtime
    config, request metrics, or auth configuration through the generated
    client had no way to do it short of hand-writing the exact same
    requests.get call get_task already demonstrates this client knows how
    to make. "config" (GET /config, added in Commit #12) is confirmed to
    have been missed here even though the server-side route already
    existed -- the exact drift class this reserved-names mechanism
    guards the server side against, just never itself checked against
    the client side.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    ast.parse(source)
    assert "def health(self) -> dict:" in source
    assert "def ready(self) -> dict:" in source
    assert "def info(self) -> dict:" in source
    assert "def config(self) -> dict:" in source
    assert "def metrics(self) -> dict:" in source
    assert "def uptime(self) -> dict:" in source
    assert "def auth_status(self) -> dict:" in source
    assert "def auth_info(self) -> dict:" in source
    assert "def auth_validate(self) -> dict:" in source


def test_generate_python_sdk_infrastructure_helpers_send_correct_requests(
    tmp_path, monkeypatch
):

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    calls = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"status": "ok"}

    def fake_get(url, headers=None, timeout=None, params=None):
        calls.append({"url": url, "headers": headers})
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.get = fake_get
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000", api_key="secret-key")

    assert client.health() == {"status": "ok"}
    assert client.ready() == {"status": "ok"}
    assert client.info() == {"status": "ok"}
    assert client.config() == {"status": "ok"}
    assert client.metrics() == {"status": "ok"}
    assert client.uptime() == {"status": "ok"}
    assert client.auth_status() == {"status": "ok"}
    assert client.auth_info() == {"status": "ok"}
    assert client.auth_validate() == {"status": "ok"}

    assert calls == [
        {"url": "http://localhost:8000/health", "headers": {"X-API-Key": "secret-key"}},
        {"url": "http://localhost:8000/ready", "headers": {"X-API-Key": "secret-key"}},
        {"url": "http://localhost:8000/info", "headers": {"X-API-Key": "secret-key"}},
        {"url": "http://localhost:8000/config", "headers": {"X-API-Key": "secret-key"}},
        {"url": "http://localhost:8000/metrics", "headers": {"X-API-Key": "secret-key"}},
        {"url": "http://localhost:8000/uptime", "headers": {"X-API-Key": "secret-key"}},
        {"url": "http://localhost:8000/auth/status", "headers": {"X-API-Key": "secret-key"}},
        {"url": "http://localhost:8000/auth/info", "headers": {"X-API-Key": "secret-key"}},
        {"url": "http://localhost:8000/auth/validate", "headers": {"X-API-Key": "secret-key"}},
    ]


def test_generate_python_sdk_infrastructure_helper_names_take_priority_over_a_colliding_path(
    tmp_path,
):
    """Same collision hazard PYTHON_RESERVED_CLIENT_METHOD_NAMES' own
    docstring already documents for get_task/wait_for_task/etc. -- a
    notebook path sanitizing to "health" (e.g. "/health") would otherwise
    silently redefine (Python) the real infrastructure method. This can't
    actually happen server-side (RESERVED_INFRASTRUCTURE_NAMES already
    blocks a notebook function literally named "health_check" et al. from
    compiling at all), but "health" itself is not in that server-side
    set, so nothing before this stopped it at the SDK-generation layer.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/health": {"post": {"operationId": "health"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    ast.parse(source)
    assert "def health(self) -> dict:" in source
    assert (
        "def health_2(self, payload: Health2Request) -> Health2Response:"
        in source
    )


def test_generate_python_sdk_redeliver_task_webhook_name_takes_priority_over_a_colliding_path(
    tmp_path,
):
    """Same collision hazard as the "health" case above, for the newly
    hardcoded redeliver_task_webhook method: a notebook path sanitizing to
    "redeliver_task_webhook" would otherwise silently redefine it with a
    payload-taking signature that doesn't match the real hardcoded one.
    """

    schema_path = _write_schema(
        tmp_path,
        {
            "/redeliver_task_webhook": {
                "post": {"operationId": "redeliver_task_webhook"}
            }
        },
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    ast.parse(source)
    assert "def redeliver_task_webhook(self, task_id: str) -> dict:" in source
    assert (
        "def redeliver_task_webhook_2(self, payload: "
        "RedeliverTaskWebhook2Request) -> RedeliverTaskWebhook2Response:"
        in source
    )


def _exec_python_client_with_fake_requests(output_path, monkeypatch, **fake_fns):
    """Load a generated Python client with `fake_fns` (e.g. get=..., post=...)
    installed on a fake `requests` module, mirroring the pattern every other
    Python-client test in this file already uses.
    """
    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    for name, fn in fake_fns.items():
        setattr(fake_requests, name, fn)
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(
        compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"),
        namespace,
    )
    return namespace


def test_generate_python_sdk_retries_a_transient_failure_before_succeeding(
    tmp_path, monkeypatch
):
    """Confirmed missing before this feature: only wait_for_task's own
    polling loop ever retried a transient failure -- every other call
    this client makes (submitting a notebook function, list_tasks/
    delete_task/..., health/ready/info/config/metrics/uptime/auth_*)
    raised immediately on a single 429/502/503/504, even though the
    generated server side already reports exactly when a caller should
    retry (Retry-After/X-RateLimit-Reset).
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    class FakeHTTPError(Exception):
        def __init__(self, response):
            super().__init__(f"{response.status_code} error")
            self.response = response

    class FakeResponse:
        def __init__(self, status_code, payload=None):
            self.status_code = status_code
            self._payload = payload
            self.headers = {}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise FakeHTTPError(self)

        def json(self):
            return self._payload

    responses = [
        FakeResponse(503),
        FakeResponse(503),
        FakeResponse(200, {"result": 42}),
    ]
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None, params=None):
        calls.append(1)
        return responses[len(calls) - 1]

    namespace = _exec_python_client_with_fake_requests(
        output_path, monkeypatch, post=fake_post
    )

    client = namespace["NotebookAPIClient"](
        "http://localhost:8000", backoff_factor=0
    )
    result = client.train_model({"a": 1})

    assert result == {"result": 42}
    assert len(calls) == 3


def test_generate_python_sdk_does_not_retry_a_non_transient_failure(
    tmp_path, monkeypatch
):
    """A genuine 404/401/... must still raise on the very first attempt --
    retrying it would just waste time reproducing the identical failure.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    class FakeHTTPError(Exception):
        def __init__(self, response):
            super().__init__("404 error")
            self.response = response

    class FakeResponse:
        status_code = 404
        headers = {}

        def raise_for_status(self):
            raise FakeHTTPError(self)

    calls = []

    def fake_post(url, json=None, headers=None, timeout=None, params=None):
        calls.append(1)
        return FakeResponse()

    namespace = _exec_python_client_with_fake_requests(
        output_path, monkeypatch, post=fake_post
    )

    client = namespace["NotebookAPIClient"]("http://localhost:8000")

    with pytest.raises(FakeHTTPError):
        client.train_model({})

    assert len(calls) == 1


def test_generate_python_sdk_gives_up_after_max_retries(tmp_path, monkeypatch):
    """A transient failure that never clears up must still eventually
    surface to the caller, bounded by max_retries -- retrying forever
    would just hang the caller instead of ever reporting the failure.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    class FakeHTTPError(Exception):
        def __init__(self, response):
            super().__init__("503 error")
            self.response = response

    class FakeResponse:
        status_code = 503
        headers = {}

        def raise_for_status(self):
            raise FakeHTTPError(self)

    calls = []

    def fake_post(url, json=None, headers=None, timeout=None, params=None):
        calls.append(1)
        return FakeResponse()

    namespace = _exec_python_client_with_fake_requests(
        output_path, monkeypatch, post=fake_post
    )

    client = namespace["NotebookAPIClient"](
        "http://localhost:8000", max_retries=2, backoff_factor=0
    )

    with pytest.raises(FakeHTTPError):
        client.train_model({})

    assert len(calls) == 3, "1 initial attempt + 2 retries"


def test_generate_python_sdk_background_endpoint_sends_the_same_idempotency_key_on_retry(
    tmp_path, monkeypatch
):
    """Confirmed missing before this feature: a background endpoint's own
    generated method sent no "Idempotency-Key" header at all, so a retry
    after an ambiguous connection failure (the exact case _request's own
    docstring already calls out -- a raised exception carrying no
    response) resubmitted the identical call with nothing letting the
    server (see IDEMPOTENCY_KEYS in api_generator.py) recognize it as a
    repeat rather than a brand new one. Every retry of one logical call
    must carry the *same* key -- a fresh key per attempt would defeat the
    server-side dedup entirely.
    """

    schema = {
        "/train_model": {
            "post": {"operationId": "train_model", "x-notebook-to-api-async": True}
        }
    }
    schema_path = _write_schema(tmp_path, schema)
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    class FakeResponse:
        status_code = 503
        headers = {}

        def raise_for_status(self):
            raise RuntimeError("503 error")

    calls = []

    def fake_post(url, json=None, headers=None, timeout=None, params=None):
        calls.append(headers)
        if len(calls) < 3:
            return FakeResponse()
        return types.SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"task_id": "abc", "status": "processing"},
        )

    namespace = _exec_python_client_with_fake_requests(
        output_path, monkeypatch, post=fake_post
    )

    client = namespace["NotebookAPIClient"](
        "http://localhost:8000", backoff_factor=0
    )
    result = client.train_model({})

    assert result == {"task_id": "abc", "status": "processing"}
    assert len(calls) == 3
    keys = {headers["Idempotency-Key"] for headers in calls}
    assert len(keys) == 1, "every retry of one call must reuse the same key"


def test_generate_python_sdk_background_endpoint_uses_a_fresh_idempotency_key_per_call(
    tmp_path, monkeypatch
):
    """The opposite of the test above: two independent, non-retried
    submissions must each get their own distinct key -- reusing one
    across unrelated calls would make the second silently return the
    first's task instead of actually submitting.
    """

    schema = {
        "/train_model": {
            "post": {"operationId": "train_model", "x-notebook-to-api-async": True}
        }
    }
    schema_path = _write_schema(tmp_path, schema)
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    calls = []

    def fake_post(url, json=None, headers=None, timeout=None, params=None):
        calls.append(headers)
        return types.SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"task_id": "abc", "status": "processing"},
        )

    namespace = _exec_python_client_with_fake_requests(
        output_path, monkeypatch, post=fake_post
    )

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    client.train_model({})
    client.train_model({})

    assert len(calls) == 2
    assert calls[0]["Idempotency-Key"] != calls[1]["Idempotency-Key"]


def test_generate_python_sdk_max_retries_zero_disables_retry(tmp_path, monkeypatch):
    """max_retries=0 must reproduce the exact pre-feature behavior: raise
    on the very first transient failure, never retry at all.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    class FakeHTTPError(Exception):
        def __init__(self, response):
            super().__init__("503 error")
            self.response = response

    class FakeResponse:
        status_code = 503
        headers = {}

        def raise_for_status(self):
            raise FakeHTTPError(self)

    calls = []

    def fake_post(url, json=None, headers=None, timeout=None, params=None):
        calls.append(1)
        return FakeResponse()

    namespace = _exec_python_client_with_fake_requests(
        output_path, monkeypatch, post=fake_post
    )

    client = namespace["NotebookAPIClient"]("http://localhost:8000", max_retries=0)

    with pytest.raises(FakeHTTPError):
        client.train_model({})

    assert len(calls) == 1


def test_generate_python_sdk_retry_honors_retry_after_header(tmp_path, monkeypatch):
    """A 429's own Retry-After header (the generated server always sends
    one -- see _enforce_rate_limit in api_generator.py) must drive the
    actual wait, not just the generic exponential backoff.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    class FakeHTTPError(Exception):
        def __init__(self, response):
            super().__init__("429 error")
            self.response = response

    class FakeResponse:
        def __init__(self, status_code, headers=None, payload=None):
            self.status_code = status_code
            self.headers = headers or {}
            self._payload = payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise FakeHTTPError(self)

        def json(self):
            return self._payload

    responses = [
        FakeResponse(429, headers={"Retry-After": "7"}),
        FakeResponse(200, payload={"result": 1}),
    ]
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None, params=None):
        calls.append(1)
        return responses[len(calls) - 1]

    namespace = _exec_python_client_with_fake_requests(
        output_path, monkeypatch, post=fake_post
    )

    sleeps = []
    # monkeypatch, not a bare assignment: namespace["time"] is the real time module, and a
    # leaked no-op sleep made every later time.sleep(60) in the process return instantly.
    monkeypatch.setattr(namespace["time"], "sleep", lambda seconds: sleeps.append(seconds))

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    result = client.train_model({})

    assert result == {"result": 1}
    assert sleeps == [7.0]


def test_generate_python_sdk_list_tasks_and_infra_methods_also_retry(
    tmp_path, monkeypatch
):
    """The retry/backoff addition isn't limited to per-function POST
    endpoints -- list_tasks/delete_task/... and the hardcoded health/
    ready/info/... GET methods route through the identical helper.
    """

    schema_path = _write_schema(tmp_path, {})
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    class FakeHTTPError(Exception):
        def __init__(self, response):
            super().__init__("503 error")
            self.response = response

    class FakeResponse:
        def __init__(self, status_code, payload=None):
            self.status_code = status_code
            self.headers = {}
            self._payload = payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise FakeHTTPError(self)

        def json(self):
            return self._payload

    responses = [
        FakeResponse(503),
        FakeResponse(200, {"status": "ok"}),
    ]
    calls = []

    def fake_get(url, headers=None, timeout=None, params=None):
        calls.append(1)
        return responses[len(calls) - 1]

    namespace = _exec_python_client_with_fake_requests(
        output_path, monkeypatch, get=fake_get
    )

    client = namespace["NotebookAPIClient"]("http://localhost:8000", backoff_factor=0)

    assert client.health() == {"status": "ok"}
    assert len(calls) == 2


def test_generate_typescript_sdk_produces_expected_structure(tmp_path):

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert "export class NotebookAPIClient {" in source
    assert "async train_model(payload: TrainModelRequest, options: RequestOptions = {}): Promise<TrainModelResponse> {" in source
    assert "async getTask(taskId: string, callerSignal?: AbortSignal): Promise<any> {" in source
    assert "async waitForTask(taskId: string" in source
    # Braces must balance -- a mismatch is the most common way hand-built
    # string-concatenated codegen produces invalid syntax.
    assert source.count("{") == source.count("}")


def test_generate_typescript_sdk_method_jsdoc_includes_the_operations_description(
    tmp_path,
):
    """Mirrors
    test_generate_python_sdk_method_docstring_includes_the_operations_description
    for the TypeScript client -- before this, a synchronous method got no
    doc comment at all, and a background method's JSDoc was pure
    hardcoded boilerplate, either way with zero connection to what the
    endpoint actually does.
    """

    schema_path = _write_schema(
        tmp_path,
        {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "description": "Train the classifier and return its accuracy.",
                }
            }
        },
    )
    output_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert "/**" in source
    assert " * Train the classifier and return its accuracy." in source
    assert (
        "async train_model(payload: TrainModelRequest, options: RequestOptions = {}): Promise<TrainModelResponse> {"
        in source
    )
    assert source.count("{") == source.count("}")


def test_generate_typescript_sdk_method_jsdoc_falls_back_without_a_description(
    tmp_path,
):

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert " * Calls the `/train_model` endpoint with JSON payload." in source


def test_generate_typescript_sdk_jsdoc_neutralizes_a_terminator_sequence_in_the_description(
    tmp_path,
):
    """Confirmed exploitable before this: unlike Python's repr(), a JS/TS
    block comment has no escape mechanism at all -- a literal "*/" inside
    a description (a notebook author's own docstring can legitimately
    contain one, e.g. documenting a regex or a comment) would close the
    JSDoc comment early, corrupting whatever source follows it. The
    async method declaration this comment documents must survive intact,
    not get swallowed into the (now-terminated) comment body.
    """

    schema_path = _write_schema(
        tmp_path,
        {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "description": "Ends with a terminator */ right here.",
                }
            }
        },
    )
    output_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert "Ends with a terminator * / right here." in source
    assert (
        "async train_model(payload: TrainModelRequest, options: RequestOptions = {}): Promise<TrainModelResponse> {"
        in source
    )
    assert source.count("{") == source.count("}")


def test_generate_typescript_sdk_and_wait_jsdoc_includes_the_operations_description(
    tmp_path,
):

    schema_path = _write_schema(
        tmp_path,
        {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "description": "Train the classifier and return its accuracy.",
                    "x-notebook-to-api-async": True,
                }
            }
        },
    )
    output_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert source.count(" * Train the classifier and return its accuracy.") == 2
    assert "async train_model_and_wait(" in source


def test_generate_typescript_sdk_skips_non_post_endpoints(tmp_path):

    schema_path = _write_schema(
        tmp_path,
        {
            "/train_model": {"post": {"operationId": "train_model"}},
            "/health": {"get": {"operationId": "health_check"}},
        },
    )
    output_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert "async train_model(" in source
    assert "async health_check(" not in source


def test_generate_typescript_sdk_sends_api_key_header(tmp_path):
    """Mirrors test_generate_python_sdk_sends_api_key_header: the generated
    app rejects every request without an X-API-Key header, so the
    TypeScript client must default one too instead of silently 401ing.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert '"X-API-Key": this.apiKey' in source
    assert "notebook-to-api-dev-key" in source


def test_generate_typescript_sdk_falls_back_to_the_notebook_api_key_env_var(tmp_path):
    """Confirmed missing before this fix: generate_python_sdk's own
    constructor already reads `api_key or os.getenv('NOTEBOOK_API_KEY', ...)`
    -- letting a Python caller run the generated client against a
    dashboard whose NOTEBOOK_API_KEY was changed from its default without
    hardcoding the new key in source -- but the TypeScript constructor
    only ever fell back to the literal "notebook-to-api-dev-key",
    silently dropping process.env.NOTEBOOK_API_KEY even though this file
    already targets Node (see verifyWebhookSignature's own node:crypto
    import above), where process.env is exactly as available as
    os.getenv is in the Python client.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert (
        'this.apiKey = options.apiKey ?? (typeof process !== "undefined" ? process.env?.NOTEBOOK_API_KEY : undefined) '
        '?? "notebook-to-api-dev-key";'
        in source
    )


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_client_reads_the_notebook_api_key_env_var(tmp_path):
    """Runtime confirmation (not just a source-text check) that the
    generated client actually reads process.env.NOTEBOOK_API_KEY when no
    explicit `apiKey` option is given, and that an explicit `apiKey`
    still takes precedence over the env var -- matching
    test_generate_python_sdk_client_reads_the_notebook_api_key_env_var's
    own precedence contract, applied here to the TypeScript client's
    identical fallback.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        globalThis.fetch = async (url, opts) => {{
          globalThis.__calls.push(opts.headers["X-API-Key"]);
          return {{ ok: true, json: async () => ({{}}) }};
        }};
        globalThis.__calls = [];

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});

        // No explicit apiKey -- falls back to process.env.NOTEBOOK_API_KEY.
        const envClient = new NotebookAPIClient("http://localhost:8000");
        await envClient.train_model({{}});

        // Explicit apiKey still wins over the env var.
        const explicitClient = new NotebookAPIClient(
            "http://localhost:8000", {{ apiKey: "explicit-key" }}
        );
        await explicitClient.train_model({{}});

        console.log(JSON.stringify(globalThis.__calls));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "NOTEBOOK_API_KEY": "env-configured-key"},
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    calls = json.loads(proc.stdout.strip().splitlines()[-1])
    assert calls == ["env-configured-key", "explicit-key"]


def test_generate_typescript_sdk_background_submission_sends_an_idempotency_key(
    tmp_path,
):
    """Mirrors the Python client's own idempotency-key addition: the
    shared `request()` helper -- used only for background/async endpoint
    submissions (see is_background's own call site) -- must generate one
    id per call and send it as "Idempotency-Key", so a retry after an
    ambiguous connection failure (requestWithRetry's own catch block)
    lets the generated server (see IDEMPOTENCY_KEYS in api_generator.py)
    recognize the repeat instead of running the notebook function again.
    Confirmed missing before this feature: no header of this name was
    ever sent anywhere in the generated TypeScript client.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert "private async request(path: string, payload: unknown" in source
    assert "const idempotencyKey" in source
    assert '"Idempotency-Key": idempotencyKey' in source
    # Generated once per call, before requestWithRetry's own `fn` closure
    # -- not inside it -- so every retry of one call reuses the same id
    # rather than generating a fresh one per attempt.
    request_method = source.split("private async request(path: string, payload: unknown")[1]
    assert request_method.index("const idempotencyKey") < request_method.index(
        "requestWithRetry(url, () =>"
    )


def test_generate_typescript_sdk_method_name_handles_multi_segment_paths(tmp_path):

    schema_path = _write_schema(
        tmp_path,
        {"/tasks/cleanup": {"post": {"operationId": "cleanup_tasks"}}},
    )
    output_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert (
        "async tasks_cleanup(payload: TasksCleanupRequest, options: RequestOptions = {}): "
        "Promise<TasksCleanupResponse> {"
    ) in source


def test_generate_typescript_sdk_disambiguates_paths_that_collide_on_method_name(tmp_path):
    """Same collision as the Python SDK test, but for TypeScript: a
    duplicate `async tasks_cleanup(...)` class member is not just a
    silently-shadowed method (TS classes reject duplicate method names
    outright), it breaks `tsc` compilation of the generated client
    entirely.
    """

    schema_path = _write_schema(
        tmp_path,
        {
            "/tasks/cleanup": {"post": {"operationId": "cleanup_tasks"}},
            "/tasks_cleanup": {"post": {"operationId": "tasks_cleanup"}},
        },
    )
    output_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert source.count(
        "async tasks_cleanup(payload: TasksCleanupRequest, options: RequestOptions = {}): "
        "Promise<TasksCleanupResponse> {"
    ) == 1
    assert source.count(
        "async tasks_cleanup_2(payload: TasksCleanup2Request, options: RequestOptions = {}): "
        "Promise<TasksCleanup2Response> {"
    ) == 1


@pytest.mark.parametrize(
    "colliding_name",
    [
        "getTask",
        "waitForTask",
        "listTasks",
        "deleteTask",
        "deleteCompletedTasks",
        "deleteFailedTasks",
        "request",
    ],
)
def test_generate_typescript_sdk_disambiguates_a_path_colliding_with_a_hardcoded_client_method(
    tmp_path, colliding_name
):
    """Mirrors
    test_generate_python_sdk_disambiguates_a_path_colliding_with_a_hardcoded_client_method
    for the TypeScript client's own hardcoded getTask/waitForTask/
    listTasks/deleteTask/deleteCompletedTasks/deleteFailedTasks methods.
    """

    schema_path = _write_schema(
        tmp_path,
        {f"/{colliding_name}": {"post": {"operationId": colliding_name}}},
    )
    output_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    pascal = _pascal_case(f"{colliding_name}_2")

    assert source.count(f"async {colliding_name}(") == 1
    assert (
        f"async {colliding_name}_2(payload: {pascal}Request, options: RequestOptions = {{}}): "
        f"Promise<{pascal}Response> {{"
        in source
    )


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_client_sends_correct_request(tmp_path):
    """Load the generated client in a real Node.js process (mocking global
    fetch) to confirm the method actually builds the right URL/payload/
    header, rather than only checking the source text contains the right
    tokens -- same rigor as
    test_generate_python_sdk_client_sends_correct_request.

    Modern Node.js runs .ts files directly by stripping type annotations,
    so no separate `tsc`/bundler toolchain is required.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        globalThis.fetch = async (url, opts) => {{
          globalThis.__calls.push({{
            url,
            method: opts.method,
            apiKey: opts.headers["X-API-Key"],
            body: opts.body,
          }});
          return {{ ok: true, json: async () => ({{ result: 42 }}) }};
        }};
        globalThis.__calls = [];

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");
        const result = await client.train_model({{ a: 1 }});

        console.log(JSON.stringify({{ result, calls: globalThis.__calls }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["result"] == {"result": 42}
    assert len(output["calls"]) == 1
    call = output["calls"][0]
    assert call["url"] == "http://localhost:8000/train_model"
    assert call["method"] == "POST"
    assert call["apiKey"] == "notebook-to-api-dev-key"
    assert json.loads(call["body"]) == {"a": 1}


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_metrics_prometheus_returns_raw_text_not_json(
    tmp_path,
):
    """GET /metrics/prometheus returns Prometheus text exposition format,
    not JSON like every other infra method -- confirmed missing before
    this fix: metricsPrometheus had no client method of its own here at
    all. A fetch mock whose json() rejects (the same way a real fetch
    Response.json() would reject on a non-JSON body) confirms this
    method genuinely reads response.text(), not response.json().
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    source = client_path.read_text(encoding="utf-8")
    assert "async metricsPrometheus(): Promise<string> {" in source

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        globalThis.__calls = [];
        globalThis.fetch = async (url, opts) => {{
          globalThis.__calls.push(url);
          return {{
            ok: true,
            json: async () => {{ throw new Error("not JSON"); }},
            text: async () => "# HELP notebook_api_tasks_total Total tasks\\nnotebook_api_tasks_total 3\\n",
          }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");
        const result = await client.metricsPrometheus();

        console.log(JSON.stringify({{ result, calls: globalThis.__calls }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["result"] == (
        "# HELP notebook_api_tasks_total Total tasks\nnotebook_api_tasks_total 3\n"
    )
    assert output["calls"] == ["http://localhost:8000/metrics/prometheus"]


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_metrics_prometheus_is_a_reserved_client_method_name(
    tmp_path,
):
    """A notebook function named "metricsPrometheus" must not be allowed
    to silently produce a duplicate-identifier TypeScript compile error
    against the real client method above (the same
    TYPESCRIPT_RESERVED_CLIENT_METHOD_NAMES hazard every other hardcoded
    method here already guards against)."""

    schema_path = _write_schema(
        tmp_path,
        {"/metricsPrometheus": {"post": {"operationId": "metricsPrometheus"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    source = client_path.read_text(encoding="utf-8")

    assert "async metricsPrometheus_2(" in source
    assert source.count("async metricsPrometheus(") == 1


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_wait_for_task_polls_until_completion(tmp_path):

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        let callCount = 0;
        globalThis.fetch = async (url, opts) => {{
          callCount += 1;
          const status = callCount < 3 ? "processing" : "completed";
          return {{ ok: true, json: async () => ({{ status, result: 42 }}) }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");
        const task = await client.waitForTask("abc123", {{ pollIntervalMs: 0, timeoutMs: 5000 }});

        console.log(JSON.stringify({{ task, callCount }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["task"] == {"status": "completed", "result": 42}
    assert output["callCount"] == 3


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_wait_for_task_throws_on_timeout(tmp_path):

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        globalThis.fetch = async (url, opts) => {{
          return {{ ok: true, json: async () => ({{ status: "processing" }}) }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");

        try {{
          await client.waitForTask("abc123", {{ pollIntervalMs: 0, timeoutMs: 0 }});
          console.log(JSON.stringify({{ threw: false }}));
        }} catch (err) {{
          console.log(JSON.stringify({{ threw: true, message: err.message }}));
        }}
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["threw"] is True
    assert "did not complete" in output["message"]


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_wait_for_task_timeout_error_is_distinguishable(tmp_path):
    """Mirrors generate_python_sdk's own wait_for_task, which raises a
    distinct, separately-catchable TimeoutError rather than the same
    plain Exception every other failure there raises. Confirmed missing
    before this fix: waitForTask threw a plain `new Error(...)` on
    timeout here too -- the identical type/shape as every *other*
    failure this client can throw (a real 401/404/...), leaving a
    TypeScript caller wanting to retry-with-backoff specifically on a
    timeout with no field or type to branch on, only a fragile
    `err.message.includes(...)` string match.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        globalThis.fetch = async (url, opts) => {{
          return {{ ok: true, json: async () => ({{ status: "processing" }}) }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");

        try {{
          await client.waitForTask("abc123", {{ pollIntervalMs: 0, timeoutMs: 0 }});
          console.log(JSON.stringify({{ threw: false }}));
        }} catch (err) {{
          console.log(JSON.stringify({{ threw: true, isTimeout: err.isTimeout }}));
        }}
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["threw"] is True
    assert output["isTimeout"] is True


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_wait_for_task_non_timeout_error_is_not_marked_timeout(
    tmp_path,
):
    """The complement of the test above: a real 404 from getTask (the
    task_id doesn't exist at all) must NOT be marked isTimeout -- only
    the deadline-exceeded branch should ever set it.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        globalThis.fetch = async (url, opts) => {{
          return {{
            ok: false, status: 404,
            json: async () => ({{ detail: "not found" }}),
          }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");

        try {{
          await client.waitForTask("abc123", {{ pollIntervalMs: 0, timeoutMs: 5000 }});
          console.log(JSON.stringify({{ threw: false }}));
        }} catch (err) {{
          console.log(JSON.stringify({{
            threw: true, status: err.status, isTimeout: err.isTimeout,
          }}));
        }}
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["threw"] is True
    assert output["status"] == 404
    # JSON.stringify drops an "undefined" value's key entirely -- absence
    # here (not a JSON `null`) is exactly what err.isTimeout never being
    # set looks like.
    assert "isTimeout" not in output


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_wait_for_task_retries_transient_errors_before_succeeding(
    tmp_path,
):
    """Mirrors
    test_generate_python_sdk_wait_for_task_retries_transient_errors_before_succeeding
    for the TypeScript client: before this, waitForTask propagated *any*
    getTask() failure straight out of the polling loop, aborting the
    whole wait on a single transient 429/502/503/504 or network blip
    instead of retrying it like an ordinary still-processing task.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        let callCount = 0;
        globalThis.fetch = async (url, opts) => {{
          callCount += 1;
          if (callCount === 1) {{
            return {{ ok: false, status: 503 }};
          }}
          if (callCount === 2) {{
            throw new TypeError("fetch failed");
          }}
          return {{ ok: true, json: async () => ({{ status: "completed", result: 42 }}) }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");
        const task = await client.waitForTask("abc123", {{ pollIntervalMs: 0, timeoutMs: 5000 }});

        console.log(JSON.stringify({{ task, callCount }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["task"] == {"status": "completed", "result": 42}
    assert output["callCount"] == 3


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_wait_for_task_still_throws_immediately_on_a_404(
    tmp_path,
):
    """A non-transient status (404, same as
    test_generate_python_sdk_wait_for_task_raises_for_a_not_found_task's
    Python-side equivalent) must still propagate on the first attempt,
    not be retried.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        let callCount = 0;
        globalThis.fetch = async (url, opts) => {{
          callCount += 1;
          return {{ ok: false, status: 404 }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");

        try {{
          await client.waitForTask("abc123", {{ pollIntervalMs: 0, timeoutMs: 5000 }});
          console.log(JSON.stringify({{ threw: false, callCount }}));
        }} catch (err) {{
          console.log(JSON.stringify({{ threw: true, message: err.message, callCount }}));
        }}
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["threw"] is True
    assert "status 404" in output["message"]
    assert output["callCount"] == 1


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_every_method_attaches_status_to_a_thrown_error(
    tmp_path,
):
    """Confirmed exploitable before this fix: only getTask() (added so
    waitForTask could tell a transient failure from a real one) attached
    `.status` to the Error it throws for a non-ok response -- every other
    method (the shared `request()` helper every per-function endpoint and
    its own *_and_wait companion route through, listTasks, deleteTask,
    deleteCompletedTasks, deleteFailedTasks, and each of the hardcoded
    infra methods) still threw a bare Error with only a string message,
    so a caller of any of *those* had no way to programmatically
    distinguish e.g. a 401 from a 429 without regex-parsing the message.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        globalThis.fetch = async (url, opts) => ({{ ok: false, status: 429 }});

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000", {{ maxRetries: 0 }});

        const calls = [
          ["train_model", () => client.train_model({{}})],
          ["listTasks", () => client.listTasks()],
          ["deleteTask", () => client.deleteTask("x")],
          ["deleteCompletedTasks", () => client.deleteCompletedTasks()],
          ["deleteFailedTasks", () => client.deleteFailedTasks()],
          ["health", () => client.health()],
        ];

        const results = {{}};
        for (const [name, fn] of calls) {{
          try {{
            await fn();
            results[name] = "did not throw";
          }} catch (err) {{
            results[name] = err.status;
          }}
        }}

        console.log(JSON.stringify(results));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    results = json.loads(proc.stdout.strip().splitlines()[-1])
    assert results == {
        "train_model": 429,
        "listTasks": 429,
        "deleteTask": 429,
        "deleteCompletedTasks": 429,
        "deleteFailedTasks": 429,
        "health": 429,
    }


def test_generate_typescript_sdk_background_endpoint_gets_an_and_wait_companion(
    tmp_path,
):
    """Mirrors test_generate_python_sdk_background_endpoint_gets_an_and_wait_companion
    for the TypeScript client.
    """

    schema_path = _write_schema(
        tmp_path,
        {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "x-notebook-to-api-async": True,
                }
            },
        },
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    source = client_path.read_text(encoding="utf-8")

    assert (
        "async train_model_and_wait(payload: TrainModelRequest, "
        "callbackUrl?: string, "
        "options: { pollIntervalMs?: number; timeoutMs?: number; signal?: AbortSignal; onProgress?: (progress: TaskProgress) => void } = {}): "
        "Promise<TrainModelTaskResult> {" in source
    )


def test_generate_typescript_sdk_synchronous_endpoint_gets_no_and_wait_companion(
    tmp_path,
):

    schema_path = _write_schema(
        tmp_path,
        {"/add": {"post": {"operationId": "add"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    assert "add_and_wait" not in client_path.read_text(encoding="utf-8")


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_and_wait_submits_then_polls_to_completion(tmp_path):

    schema_path = _write_schema(
        tmp_path,
        {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "x-notebook-to-api-async": True,
                }
            },
        },
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const calls = [];
        let getCount = 0;
        globalThis.fetch = async (url, opts) => {{
          calls.push({{ url, method: opts && opts.method }});
          if (opts && opts.method === "POST") {{
            return {{ ok: true, json: async () => ({{ task_id: "abc123", status: "processing" }}) }};
          }}
          getCount += 1;
          const status = getCount < 2 ? "processing" : "completed";
          return {{ ok: true, json: async () => ({{ status, result: 42 }}) }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");
        const result = await client.train_model_and_wait(
          {{ epochs: 5 }}, undefined, {{ pollIntervalMs: 0, timeoutMs: 5000 }}
        );

        console.log(JSON.stringify({{ result, calls }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["result"] == {"status": "completed", "result": 42}
    assert output["calls"][0] == {
        "url": "http://localhost:8000/train_model",
        "method": "POST",
    }
    assert all(
        call["url"] == "http://localhost:8000/tasks/abc123"
        for call in output["calls"][1:]
    )


def test_generate_typescript_sdk_includes_task_management_helpers(tmp_path):
    """Mirrors test_generate_python_sdk_includes_task_management_helpers
    for the TypeScript client."""

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    source = client_path.read_text(encoding="utf-8")

    assert (
        "async listTasks(options: { status?: string; limit?: number; "
        "offset?: number; webhookDeliveryFailed?: boolean; "
        "timedOut?: boolean; endpoint?: string } = {}): "
        "Promise<any> {"
    ) in source
    assert "async deleteTask(taskId: string): Promise<any> {" in source
    assert "async deleteCompletedTasks(): Promise<any> {" in source
    assert "async deleteFailedTasks(timedOut?: boolean): Promise<any> {" in source


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_list_tasks_forwards_status_limit_offset(tmp_path):
    """Mirrors
    test_generate_python_sdk_list_tasks_forwards_status_limit_offset for
    the TypeScript client: before this, listTasks() accepted no
    arguments and always fetched a bare `/tasks`, with no way to reach
    the generated server's own status/limit/offset filtering short of
    bypassing the client entirely.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const calls = [];
        globalThis.fetch = async (url, opts) => {{
          calls.push(url);
          return {{ ok: true, json: async () => ({{}}) }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");

        await client.listTasks();
        await client.listTasks({{ status: "failed" }});
        await client.listTasks({{ limit: 10, offset: 20 }});
        await client.listTasks({{ status: "completed", limit: 5, offset: 0 }});

        console.log(JSON.stringify({{ calls }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["calls"] == [
        "http://localhost:8000/tasks",
        "http://localhost:8000/tasks?status=failed",
        "http://localhost:8000/tasks?limit=10&offset=20",
        "http://localhost:8000/tasks?status=completed&limit=5&offset=0",
    ]


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_list_tasks_forwards_webhook_delivery_failed(
    tmp_path,
):
    """Mirrors
    test_generate_python_sdk_list_tasks_forwards_webhook_delivery_failed
    for the TypeScript client.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const calls = [];
        globalThis.fetch = async (url, opts) => {{
          calls.push(url);
          return {{ ok: true, json: async () => ({{}}) }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");

        await client.listTasks({{ webhookDeliveryFailed: true }});
        await client.listTasks({{ status: "failed", webhookDeliveryFailed: false, limit: 5 }});

        console.log(JSON.stringify({{ calls }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["calls"] == [
        "http://localhost:8000/tasks?webhook_delivery_failed=true",
        "http://localhost:8000/tasks?status=failed&limit=5&webhook_delivery_failed=false",
    ]


def test_generate_typescript_sdk_task_management_methods_send_correct_requests(tmp_path):

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const calls = [];
        globalThis.fetch = async (url, opts) => {{
          calls.push({{ url, method: (opts && opts.method) || "GET" }});
          return {{ ok: true, json: async () => ({{}}) }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");

        await client.listTasks();
        await client.deleteTask("abc123");
        await client.deleteCompletedTasks();
        await client.deleteFailedTasks();

        console.log(JSON.stringify({{ calls }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["calls"] == [
        {"url": "http://localhost:8000/tasks", "method": "GET"},
        {"url": "http://localhost:8000/tasks/abc123", "method": "DELETE"},
        {"url": "http://localhost:8000/tasks/completed", "method": "DELETE"},
        {"url": "http://localhost:8000/tasks/failed", "method": "DELETE"},
    ]


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_redeliver_task_webhook_sends_correct_request(
    tmp_path,
):
    """Mirrors test_generate_python_sdk_redeliver_task_webhook_sends_correct_request
    for the TypeScript client: POST /tasks/{task_id}/redeliver-webhook
    already exists server-side, and this client already gained
    verifyWebhookSignature to check a delivered webhook's signature -- but
    nothing let a caller actually trigger a redelivery through the
    generated client itself.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const calls = [];
        globalThis.fetch = async (url, opts) => {{
          calls.push({{ url, method: (opts && opts.method) || "GET" }});
          return {{
            ok: true,
            json: async () => ({{
              task_id: "abc123",
              webhook: {{ delivered: true, attempts: 1, status_code: 200 }},
              webhook_redelivery_count: 1,
            }}),
          }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");

        const result = await client.redeliverTaskWebhook("abc123");

        console.log(JSON.stringify({{ calls, result }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["calls"] == [
        {
            "url": "http://localhost:8000/tasks/abc123/redeliver-webhook",
            "method": "POST",
        }
    ]
    assert output["result"] == {
        "task_id": "abc123",
        "webhook": {"delivered": True, "attempts": 1, "status_code": 200},
        "webhook_redelivery_count": 1,
    }


def test_generate_typescript_sdk_retry_task_sends_correct_request(tmp_path):
    """Mirrors test_generate_python_sdk_retry_task_sends_correct_request
    for the TypeScript client.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const calls = [];
        globalThis.fetch = async (url, opts) => {{
          calls.push({{ url, method: (opts && opts.method) || "GET" }});
          return {{
            ok: true,
            json: async () => ({{
              task_id: "def456",
              status: "processing",
              retried_from: "abc123",
            }}),
          }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");

        const result = await client.retryTask("abc123");

        console.log(JSON.stringify({{ calls, result }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["calls"] == [
        {"url": "http://localhost:8000/tasks/abc123/retry", "method": "POST"}
    ]
    assert output["result"] == {
        "task_id": "def456", "status": "processing", "retried_from": "abc123",
    }


def test_generate_typescript_sdk_cleanup_and_reset_tasks_send_correct_requests(
    tmp_path,
):
    """Mirrors test_generate_python_sdk_cleanup_tasks_sends_correct_request
    and test_generate_python_sdk_reset_tasks_sends_correct_request for the
    TypeScript client, in one run.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const calls = [];
        globalThis.fetch = async (url, opts) => {{
          calls.push({{ url, method: (opts && opts.method) || "GET" }});
          if (url.endsWith("/tasks/cleanup")) {{
            return {{
              ok: true,
              json: async () => ({{
                completed_deleted: 4, failed_deleted: 2, remaining_tasks: 1,
              }}),
            }};
          }}
          return {{ ok: true, json: async () => ({{ deleted_tasks: 7 }}) }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");

        const cleanupResult = await client.cleanupTasks();
        const resetResult = await client.resetTasks();

        console.log(JSON.stringify({{ calls, cleanupResult, resetResult }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["calls"] == [
        {"url": "http://localhost:8000/tasks/cleanup", "method": "POST"},
        {"url": "http://localhost:8000/tasks/reset", "method": "POST"},
    ]
    assert output["cleanupResult"] == {
        "completed_deleted": 4, "failed_deleted": 2, "remaining_tasks": 1,
    }
    assert output["resetResult"] == {"deleted_tasks": 7}


def test_generate_typescript_sdk_includes_infrastructure_helpers(tmp_path):
    """Mirrors test_generate_python_sdk_includes_infrastructure_helpers for
    the TypeScript client.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert "async health(): Promise<any> {" in source
    assert "async ready(): Promise<any> {" in source
    assert "async info(): Promise<any> {" in source
    assert "async config(): Promise<any> {" in source
    assert "async metrics(): Promise<any> {" in source
    assert "async uptime(): Promise<any> {" in source
    assert "async authStatus(): Promise<any> {" in source
    assert "async authInfo(): Promise<any> {" in source
    assert "async authValidate(): Promise<any> {" in source


def test_generate_typescript_sdk_infrastructure_helpers_send_correct_requests(tmp_path):

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const calls = [];
        globalThis.fetch = async (url, opts) => {{
          calls.push({{ url, method: (opts && opts.method) || "GET" }});
          return {{ ok: true, json: async () => ({{ status: "ok" }}) }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");

        const results = [];
        results.push(await client.health());
        results.push(await client.ready());
        results.push(await client.info());
        results.push(await client.config());
        results.push(await client.metrics());
        results.push(await client.uptime());
        results.push(await client.authStatus());
        results.push(await client.authInfo());
        results.push(await client.authValidate());

        console.log(JSON.stringify({{ calls, results }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["calls"] == [
        {"url": "http://localhost:8000/health", "method": "GET"},
        {"url": "http://localhost:8000/ready", "method": "GET"},
        {"url": "http://localhost:8000/info", "method": "GET"},
        {"url": "http://localhost:8000/config", "method": "GET"},
        {"url": "http://localhost:8000/metrics", "method": "GET"},
        {"url": "http://localhost:8000/uptime", "method": "GET"},
        {"url": "http://localhost:8000/auth/status", "method": "GET"},
        {"url": "http://localhost:8000/auth/info", "method": "GET"},
        {"url": "http://localhost:8000/auth/validate", "method": "GET"},
    ]
    assert output["results"] == [{"status": "ok"}] * 9


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_retries_a_transient_failure_before_succeeding(
    tmp_path,
):
    """Mirrors generate_python_sdk's identical retry addition: only
    waitForTask's own polling loop ever retried a transient failure --
    every other call this client makes (a per-function POST, listTasks/
    deleteTask/..., health/ready/info/...) threw immediately on a single
    429/502/503/504, even though the generated server side already
    reports exactly when a caller should retry.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        globalThis.setTimeout = (fn) => fn();

        let calls = 0;
        globalThis.fetch = async (url, opts) => {{
          calls++;
          if (calls < 3) {{
            return {{ ok: false, status: 503, headers: {{ get: () => null }} }};
          }}
          return {{ ok: true, json: async () => ({{ result: 42 }}) }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");

        const result = await client.train_model({{ a: 1 }});

        console.log(JSON.stringify({{ result, calls }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)], capture_output=True, text=True, timeout=30
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["result"] == {"result": 42}
    assert output["calls"] == 3


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_does_not_retry_a_non_transient_failure(tmp_path):
    """A genuine 404/401/... must still throw on the very first attempt."""

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        globalThis.setTimeout = (fn) => {{ throw new Error("should not retry"); }};

        let calls = 0;
        globalThis.fetch = async (url, opts) => {{
          calls++;
          return {{ ok: false, status: 404, headers: {{ get: () => null }} }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");

        let status = null;
        try {{
          await client.train_model({{}});
        }} catch (err) {{
          status = err.status;
        }}

        console.log(JSON.stringify({{ status, calls }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)], capture_output=True, text=True, timeout=30
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output == {"status": 404, "calls": 1}


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_gives_up_after_max_retries(tmp_path):
    """A transient failure that never clears up must still eventually
    surface to the caller, bounded by maxRetries.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        globalThis.setTimeout = (fn) => fn();

        let calls = 0;
        globalThis.fetch = async (url, opts) => {{
          calls++;
          return {{ ok: false, status: 503, headers: {{ get: () => null }} }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000", {{ maxRetries: 2 }});

        let status = null;
        try {{
          await client.train_model({{}});
        }} catch (err) {{
          status = err.status;
        }}

        console.log(JSON.stringify({{ status, calls }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)], capture_output=True, text=True, timeout=30
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output == {"status": 503, "calls": 3}, "1 initial attempt + 2 retries"


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_retry_honors_retry_after_header(tmp_path):
    """A 429's own Retry-After header must drive the actual wait, not
    just the generic exponential backoff.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const delays = [];
        globalThis.setTimeout = (fn, ms) => {{ delays.push(ms); fn(); }};

        let calls = 0;
        globalThis.fetch = async (url, opts) => {{
          calls++;
          if (calls === 1) {{
            return {{
              ok: false,
              status: 429,
              headers: {{ get: (name) => (name === "Retry-After" ? "7" : null) }},
            }};
          }}
          return {{ ok: true, json: async () => ({{ result: 1 }}) }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");

        const result = await client.train_model({{}});

        console.log(JSON.stringify({{ result, delays }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)], capture_output=True, text=True, timeout=30
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["result"] == {"result": 1}
    assert output["delays"] == [7000]


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_list_tasks_and_infra_methods_also_retry(tmp_path):
    """The retry/backoff addition isn't limited to the shared POST
    `request()` helper -- listTasks/deleteTask/... and the hardcoded
    health/ready/info/... methods route through the identical helper.
    """

    schema_path = _write_schema(tmp_path, {})
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        globalThis.setTimeout = (fn) => fn();

        let calls = 0;
        globalThis.fetch = async (url, opts) => {{
          calls++;
          if (calls === 1) {{
            return {{ ok: false, status: 503, headers: {{ get: () => null }} }};
          }}
          return {{ ok: true, json: async () => ({{ status: "ok" }}) }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");

        const result = await client.health();

        console.log(JSON.stringify({{ result, calls }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)], capture_output=True, text=True, timeout=30
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output == {"result": {"status": "ok"}, "calls": 2}


def test_sdk_pipeline_end_to_end_against_real_compiled_app(tmp_path):
    """Full real pipeline in a fresh subprocess (compile -> export-openapi
    -> export-sdk -> call the compiled app with the generated client),
    run out-of-process because openapi_exporter imports generated.app at
    module load time, which would otherwise get cached across tests in
    this same pytest process.
    """

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps(
            {
                "nbformat": 4,
                "nbformat_minor": 5,
                "metadata": {},
                "cells": [
                    {
                        "cell_type": "code",
                        "execution_count": None,
                        "metadata": {},
                        "outputs": [],
                        "source": (
                            "def add(a: int, b: int) -> int:\n"
                            "    return a + b\n"
                        ),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    script = f"""
import sys
sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook
from backend.exporters.sdk_generator import generate_python_sdk
from fastapi.testclient import TestClient

compile_notebook({str(notebook_path)!r}, "generated")

# openapi_exporter dynamically imports <package_name>.app inside
# export_openapi_schema (not at this module's own load time), so it must
# not be called until after compile_notebook has written a fresh
# generated/app.py -- otherwise it can resolve a stale generated/app.py
# from elsewhere on sys.path instead of the one just compiled here.
from backend.exporters.openapi_exporter import export_openapi_schema
export_openapi_schema("generated/openapi.json")
generate_python_sdk("generated/openapi.json", "generated/sdk/python_client.py")

from generated.app import app

test_client = TestClient(app)

# `requests` is a dependency of the *generated* client, not of this repo's
# own venv, so a fake module is registered in sys.modules (routing calls
# through FastAPI's TestClient against the just-compiled app) instead of
# requiring the real package to be installed here.
import types

def fake_post(url, json=None, headers=None, timeout=None, params=None):
    path = url.split("://", 1)[1].split("/", 1)[1]
    resp = test_client.post("/" + path, json=json, headers=headers)
    resp.raise_for_status = lambda: None
    return resp

def fake_get(url, headers=None, timeout=None, params=None):
    path = url.split("://", 1)[1].split("/", 1)[1]
    resp = test_client.get("/" + path, headers=headers)
    resp.raise_for_status = lambda: None
    return resp

fake_requests = types.ModuleType("requests")
if not hasattr(fake_requests, "HTTPError"):
    fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
fake_requests.post = fake_post
fake_requests.get = fake_get
sys.modules["requests"] = fake_requests

namespace = {{}}
exec(
    compile(open("generated/sdk/python_client.py").read(), "client.py", "exec"),
    namespace,
)

client = namespace["NotebookAPIClient"]("http://testserver")
result = client.add({{"a": 2, "b": 3}})
assert result == {{"result": 5}}, result

# GET /config (added in Commit #12) reached through the generated
# client's own config() method -- confirms this method isn't just
# generated source text, but actually hits the real compiled app's own
# new endpoint and gets its real runtime limits back.
config = client.config()
assert "max_request_body_bytes" in config, config
assert "rate_limit_per_minute" in config, config

print("SDK_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SDK_E2E_OK" in proc.stdout


def test_sdk_pipeline_and_wait_end_to_end_against_a_real_background_endpoint(tmp_path):
    """The same full real pipeline as
    test_sdk_pipeline_end_to_end_against_real_compiled_app, but for a
    background/task_id-based endpoint (see LONG_RUNNING_KEYWORDS in
    api_generator.py): confirms the generated *_and_wait companion
    method actually submits the task to the real compiled app and polls
    it through to its real, finished result in one call -- not just that
    the generated source text looks right.
    """

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps(
            {
                "nbformat": 4,
                "nbformat_minor": 5,
                "metadata": {},
                "cells": [
                    {
                        "cell_type": "code",
                        "execution_count": None,
                        "metadata": {},
                        "outputs": [],
                        "source": (
                            "def train_model(epochs: int) -> str:\n"
                            "    return f'trained for {epochs} epochs'\n"
                        ),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    script = f"""
import sys
sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook
from backend.exporters.sdk_generator import generate_python_sdk
from fastapi.testclient import TestClient

compile_notebook({str(notebook_path)!r}, "generated")

from backend.exporters.openapi_exporter import export_openapi_schema
export_openapi_schema("generated/openapi.json")
generate_python_sdk("generated/openapi.json", "generated/sdk/python_client.py")

from generated.app import app

test_client = TestClient(app)

import types

def fake_post(url, json=None, headers=None, timeout=None, params=None):
    path = url.split("://", 1)[1].split("/", 1)[1]
    resp = test_client.post("/" + path, json=json, headers=headers, params=params)
    resp.raise_for_status = lambda: None
    return resp

def fake_get(url, headers=None, timeout=None, params=None):
    path = url.split("://", 1)[1].split("/", 1)[1]
    resp = test_client.get("/" + path, headers=headers)
    resp.raise_for_status = lambda: None
    return resp

fake_requests = types.ModuleType("requests")
if not hasattr(fake_requests, "HTTPError"):
    fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
fake_requests.post = fake_post
fake_requests.get = fake_get
sys.modules["requests"] = fake_requests

namespace = {{}}
exec(
    compile(open("generated/sdk/python_client.py").read(), "client.py", "exec"),
    namespace,
)

client = namespace["NotebookAPIClient"]("http://testserver")

# The base method alone must still return the raw task descriptor, not
# the real result.
submitted = client.train_model({{"epochs": 3}})
assert submitted["status"] == "processing", submitted
assert "task_id" in submitted, submitted

# The companion method submits and polls through to the real result.
finished = client.train_model_and_wait(
    {{"epochs": 3}}, poll_interval=0.01, timeout=5
)
assert finished["status"] == "completed", finished
assert finished["result"] == "trained for 3 epochs", finished

# callback_url, when given, is really sent to the real compiled app as
# a query param on the submission request -- confirmed via the app's
# own rejection of a non-http(s) scheme (api_generator.py), proving it
# actually reached the endpoint's own validation, not just present in
# the generated client's own source text. (raise_for_status() is faked
# as a no-op above, so a non-2xx response still resolves to its own
# JSON body here rather than raising.)
rejected = client.train_model({{"epochs": 3}}, callback_url="not-a-url")
assert "callback_url" in rejected["detail"], rejected

print("SDK_AND_WAIT_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SDK_AND_WAIT_E2E_OK" in proc.stdout


def test_sdk_pipeline_task_management_end_to_end_against_a_real_compiled_app(tmp_path):
    """Same full real pipeline as
    test_sdk_pipeline_end_to_end_against_real_compiled_app, but exercising
    list_tasks/delete_task/delete_completed_tasks/delete_failed_tasks
    against the real compiled app's task registry -- confirms they
    actually see and remove tasks created by a real background endpoint,
    not just that the generated source text looks right.
    """

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps(
            {
                "nbformat": 4,
                "nbformat_minor": 5,
                "metadata": {},
                "cells": [
                    {
                        "cell_type": "code",
                        "execution_count": None,
                        "metadata": {},
                        "outputs": [],
                        "source": (
                            "def train_model(epochs: int) -> str:\n"
                            "    return f'trained for {epochs} epochs'\n"
                        ),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    script = f"""
import sys
sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook
from backend.exporters.sdk_generator import generate_python_sdk
from fastapi.testclient import TestClient

compile_notebook({str(notebook_path)!r}, "generated")

from backend.exporters.openapi_exporter import export_openapi_schema
export_openapi_schema("generated/openapi.json")
generate_python_sdk("generated/openapi.json", "generated/sdk/python_client.py")

from generated.app import app

test_client = TestClient(app)

import types

def fake_post(url, json=None, headers=None, timeout=None, params=None):
    path = url.split("://", 1)[1].split("/", 1)[1]
    resp = test_client.post("/" + path, json=json, headers=headers, params=params)
    resp.raise_for_status = lambda: None
    return resp

def fake_get(url, headers=None, timeout=None, params=None):
    path = url.split("://", 1)[1].split("/", 1)[1]
    resp = test_client.get("/" + path, headers=headers, params=params)
    resp.raise_for_status = lambda: None
    return resp

def fake_delete(url, headers=None, timeout=None, params=None):
    path = url.split("://", 1)[1].split("/", 1)[1]
    resp = test_client.delete("/" + path, headers=headers)
    resp.raise_for_status = lambda: None
    return resp

fake_requests = types.ModuleType("requests")
if not hasattr(fake_requests, "HTTPError"):
    fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
fake_requests.post = fake_post
fake_requests.get = fake_get
fake_requests.delete = fake_delete
sys.modules["requests"] = fake_requests

namespace = {{}}
exec(
    compile(open("generated/sdk/python_client.py").read(), "client.py", "exec"),
    namespace,
)

client = namespace["NotebookAPIClient"]("http://testserver")

submitted = client.train_model({{"epochs": 3}})
task_id = submitted["task_id"]

# list_tasks sees the just-submitted task.
listing = client.list_tasks()
assert task_id in listing["tasks"], listing

finished = client.wait_for_task(task_id, poll_interval=0.01, timeout=5)
assert finished["status"] == "completed", finished

# delete_completed_tasks clears it out.
deleted = client.delete_completed_tasks()
assert deleted["deleted"] == 1, deleted
assert task_id not in client.list_tasks()["tasks"]

# delete_task removes a specific task by id; delete_failed_tasks is a
# no-op with nothing failed.
second = client.train_model({{"epochs": 1}})
second_id = second["task_id"]
client.wait_for_task(second_id, poll_interval=0.01, timeout=5)

# list_tasks' own status/limit/offset reach the real server: filtering
# to "completed" finds the just-finished task and nothing else.
filtered = client.list_tasks(status="completed")
assert second_id in filtered["tasks"], filtered
assert filtered["matching_tasks"] == 1, filtered

empty_page = client.list_tasks(status="completed", limit=1, offset=1)
assert empty_page["tasks"] == {{}}, empty_page

client.delete_task(second_id)
assert second_id not in client.list_tasks()["tasks"]

no_op = client.delete_failed_tasks()
assert no_op["deleted"] == 0, no_op

print("SDK_TASK_MANAGEMENT_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SDK_TASK_MANAGEMENT_E2E_OK" in proc.stdout


def test_export_openapi_schema_uses_the_freshly_compiled_app_for_custom_output_dir(
    tmp_path
):
    """Confirmed exploitable before this fix: export_openapi_schema always
    imported the fixed name "generated.app" regardless of what --output
    directory compilation actually used, so with any custom --output it
    silently exported the schema for whatever stale, unrelated app
    happened to already be importable as "generated.app" elsewhere on
    sys.path -- reproduced by compiling a uniquely-named function into a
    custom directory and finding it *missing* from the exported schema,
    with an unrelated stale endpoint present instead.

    Uses a distinctive, never-reused function name so a false pass can't
    be explained by another test's leftover "generated/" state.
    """

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps(
            {
                "nbformat": 4,
                "nbformat_minor": 5,
                "metadata": {},
                "cells": [
                    {
                        "cell_type": "code",
                        "execution_count": None,
                        "metadata": {},
                        "outputs": [],
                        "source": (
                            "def distinctive_marker_endpoint_9f3a(q: int) -> int:\n"
                            "    return q\n"
                        ),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    script = f"""
import sys
sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook, package_name_for_output_dir
from backend.exporters.openapi_exporter import export_openapi_schema

compile_notebook({str(notebook_path)!r}, "my_custom_api_dir")
export_openapi_schema(
    "my_custom_api_dir/openapi.json",
    package_name_for_output_dir("my_custom_api_dir"),
)

import json
schema = json.load(open("my_custom_api_dir/openapi.json"))
paths = schema.get("paths", {{}})
assert "/distinctive_marker_endpoint_9f3a" in paths, paths
print("CUSTOM_DIR_OPENAPI_EXPORT_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "CUSTOM_DIR_OPENAPI_EXPORT_OK" in proc.stdout


def test_python_type_to_typescript_maps_common_scalars():

    assert _python_type_to_typescript("int") == "number"
    assert _python_type_to_typescript("float") == "number"
    assert _python_type_to_typescript("str") == "string"
    assert _python_type_to_typescript("bool") == "boolean"
    assert _python_type_to_typescript("dict") == "Record<string, unknown>"


def test_python_type_to_typescript_falls_back_to_unknown():
    """A notebook-defined class/Enum name, or any typing construct this
    bounded mapper doesn't recognize, must fall back to "unknown" -- a
    safe, always-valid TypeScript type -- rather than emitting a bare
    identifier TypeScript has no declaration for at all.
    """

    assert _python_type_to_typescript("Priority") == "unknown"
    assert _python_type_to_typescript(None) == "unknown"
    assert _python_type_to_typescript("") == "unknown"


def test_python_type_to_typescript_maps_list_and_nested_generics():

    assert _python_type_to_typescript("List[int]") == "number[]"
    assert _python_type_to_typescript("list[str]") == "string[]"
    assert _python_type_to_typescript("List[List[int]]") == "number[][]"
    assert _python_type_to_typescript("Dict[str, int]") == "Record<string, number>"
    assert (
        _python_type_to_typescript("List[Dict[str, int]]")
        == "Record<string, number>[]"
    )


def test_python_type_to_typescript_maps_optional_and_union():

    assert _python_type_to_typescript("Optional[int]") == "number | null"
    assert _python_type_to_typescript("Optional[str]") == "string | null"
    assert _python_type_to_typescript("Union[int, str]") == "number | string"
    assert _python_type_to_typescript("int | None") == "number | null"
    assert _python_type_to_typescript("int | str") == "number | string"


def test_python_type_to_typescript_keeps_a_top_level_union_whose_own_side_is_bracketed():
    """Confirmed exploitable before this fix: the "|" split ran *after*
    every List[.../Dict[.../Set[.../Tuple[.../Optional[.../Union[.../
    Annotated[... prefix check, so "List[int] | None" -- an entirely
    ordinary "optional list" annotation -- matched the List[ branch
    first and returned "number[]", silently discarding its own trailing
    "| None" half and claiming a required field the real notebook
    function accepts omitting/None for.
    """

    assert _python_type_to_typescript("List[int] | None") == "number[] | null"
    assert (
        _python_type_to_typescript("Dict[str, int] | None")
        == "Record<string, number> | null"
    )
    assert _python_type_to_typescript("Tuple[int, str] | None") == "unknown[] | null"
    assert _python_type_to_typescript("Set[int] | None") == "number[] | null"
    assert _python_type_to_typescript("Optional[int] | str") == (
        "number | null | string"
    )
    assert _python_type_to_typescript("Union[int, str] | None") == (
        "number | string | null"
    )
    assert _python_type_to_typescript('Annotated[int, "x"] | None') == (
        "number | null"
    )


def test_python_type_to_typescript_still_ignores_a_pipe_nested_inside_a_generic():
    """A "|" nested inside a generic's own type arguments (not a
    top-level union of the whole annotation) must still be recognized as
    such -- _split_top_level's own bracket-depth tracking already keeps
    it out of the top-level split, unaffected by moving that split
    earlier.
    """

    assert (
        _python_type_to_typescript("Dict[str, int | float]")
        == "Record<string, number>"
    )
    assert _python_type_to_typescript("List[int | str]") == "(number | string)[]"


def test_python_type_to_typescript_maps_literal_to_a_string_literal_union():
    """Before this, a `Literal[...]` parameter/return -- an extremely
    common categorical/enum-like shape for a real API (a status, a mode)
    -- fell all the way through to the generic "unknown", the exact loss
    of precision this function's own docstring says generating a *typed*
    client exists to avoid.
    """

    assert (
        _python_type_to_typescript('Literal["draft", "published"]')
        == '"draft" | "published"'
    )
    assert _python_type_to_typescript("Literal[1, 2, 3]") == "1 | 2 | 3"
    assert _python_type_to_typescript("Literal[True, False]") == "true | false"
    assert _python_type_to_typescript("Literal[None]") == "null"


def test_python_type_to_typescript_deduplicates_repeated_literal_values():

    assert _python_type_to_typescript('Literal["a", "a", "b"]') == '"a" | "b"'


def test_python_type_to_typescript_handles_a_literal_value_with_its_own_comma_and_bracket():
    """A Literal string value is free to contain a "," or "["/"]" as
    perfectly ordinary text (e.g. an interval-notation value) -- must be
    parsed via a real quote-aware bracket match, not this module's own
    simpler _bracket_inner/_split_top_level (which would incorrectly
    split or truncate on it), the identical bug class already fixed once
    for ast_parser.py's own generate_example_payload/
    generate_example_response.
    """

    assert (
        _python_type_to_typescript('Literal["a,b", "c]d"]')
        == '"a,b" | "c]d"'
    )


def test_python_type_to_typescript_composes_literal_with_optional_and_union():

    assert (
        _python_type_to_typescript('Optional[Literal["a", "b"]]')
        == '"a" | "b" | null'
    )
    assert (
        _python_type_to_typescript('Literal["a"] | None') == '"a" | null'
    )
    assert (
        _python_type_to_typescript('List[Literal["a", "b"]]')
        == '("a" | "b")[]'
    )


def test_python_type_to_typescript_falls_back_to_unknown_for_a_literal_enum_member():
    """`Literal[Color.RED]` is valid per PEP 586, but Color.RED isn't a
    literal expression ast.literal_eval can parse -- and the standalone
    generated SDK client has no import for the notebook's own Enum class
    to reference even if it could, so this must fall back to "unknown"
    exactly like any other unrecognized construct, not guess.
    """

    assert _python_type_to_typescript("Literal[Color.RED]") == "unknown"


def test_python_type_to_typescript_parenthesizes_a_union_array_element():
    """"number | null[]" parses in TypeScript as "number | (null[])", not
    the intended "(number | null)[]" -- a union used as an array element
    type must be parenthesized.
    """

    assert _python_type_to_typescript("List[Optional[int]]") == "(number | null)[]"


def test_python_type_to_typescript_unwraps_annotated():
    """Annotated[T, ...] carries extra (non-type) metadata as its own
    trailing arguments -- only the first one, T, is the actual type.
    """

    assert (
        _python_type_to_typescript('Annotated[int, Field(gt=0)]') == "number"
    )


def test_json_schema_type_to_typescript_maps_common_types():

    assert _json_schema_type_to_typescript({"type": "integer"}) == "number"
    assert _json_schema_type_to_typescript({"type": "number"}) == "number"
    assert _json_schema_type_to_typescript({"type": "string"}) == "string"
    assert _json_schema_type_to_typescript({"type": "boolean"}) == "boolean"
    assert _json_schema_type_to_typescript({"type": "object"}) == "Record<string, unknown>"
    assert _json_schema_type_to_typescript({}) == "unknown"
    assert _json_schema_type_to_typescript(None) == "unknown"


def test_json_schema_type_to_typescript_maps_arrays():

    assert (
        _json_schema_type_to_typescript(
            {"type": "array", "items": {"type": "string"}}
        )
        == "string[]"
    )
    assert (
        _json_schema_type_to_typescript({"type": "array", "items": {}}) == "unknown[]"
    )


def test_json_schema_type_to_typescript_maps_nullable_anyof():
    """Pydantic v2's own JSON schema represents Optional[str] as an
    "anyOf" of {"type": "string"} and {"type": "null"} -- not a "type"
    field directly.
    """

    assert (
        _json_schema_type_to_typescript(
            {"anyOf": [{"type": "string"}, {"type": "null"}]}
        )
        == "string | null"
    )


def test_json_schema_type_to_typescript_maps_enum_to_a_string_literal_union():
    """Confirmed exploitable before this fix: Pydantic itself generates
    exactly {"enum": [...], "type": "string"} for a `Literal[...]`
    request field, but this function only ever looked at "type" -- a
    request-body field backed by a Literal collapsed to the bare "string"
    every other plain str field already gets, discarding the exact value
    set a caller of the generated SDK most needs surfaced.
    """

    assert (
        _json_schema_type_to_typescript(
            {"enum": ["draft", "published", "archived"], "type": "string"}
        )
        == '"draft" | "published" | "archived"'
    )
    assert _json_schema_type_to_typescript({"enum": [1, 2, 3]}) == "1 | 2 | 3"
    assert (
        _json_schema_type_to_typescript({"enum": [True, False]}) == "true | false"
    )


def test_json_schema_type_to_typescript_maps_a_nullable_enum():
    """Pydantic's own JSON schema represents Optional[Literal[...]] as an
    "anyOf" of the enum schema and {"type": "null"} -- the identical
    "anyOf" shape test_json_schema_type_to_typescript_maps_nullable_anyof
    above already covers for a plain Optional[str].
    """

    assert (
        _json_schema_type_to_typescript(
            {"anyOf": [
                {"enum": ["a", "b"], "type": "string"}, {"type": "null"},
            ]}
        )
        == '"a" | "b" | null'
    )


def test_json_schema_type_to_typescript_maps_const_to_a_single_literal():
    """Confirmed via a real Pydantic schema, not assumed: a single-value
    `Literal["only"]` field generates {"const": "only", "type": "string"}
    -- a *different* JSON-schema keyword than "enum" (never a one-element
    "enum" list) -- so it needs its own check, missed by the "enum"
    handling above alone.
    """

    assert (
        _json_schema_type_to_typescript({"const": "only", "type": "string"})
        == '"only"'
    )
    assert _json_schema_type_to_typescript({"const": 1}) == "1"
    assert _json_schema_type_to_typescript({"const": True}) == "true"


def test_json_schema_type_to_typescript_maps_a_nullable_const():
    """Pydantic's own JSON schema represents Optional[Literal["only"]] as
    an "anyOf" of the const schema and {"type": "null"} -- the identical
    "anyOf" shape already covered above for "enum".
    """

    assert (
        _json_schema_type_to_typescript(
            {"anyOf": [{"const": "only", "type": "string"}, {"type": "null"}]}
        )
        == '"only" | null'
    )


def test_json_schema_type_to_typescript_maps_dict_value_types():
    """`Dict[str, int]` generates {"type": "object", "additionalProperties":
    {"type": "integer"}} -- the value type must survive into the
    TypeScript index signature, not collapse to `Record<string,
    unknown>` the way a plain object schema with no additionalProperties
    correctly still does.
    """

    assert (
        _json_schema_type_to_typescript(
            {"type": "object", "additionalProperties": {"type": "integer"}}
        )
        == "Record<string, number>"
    )
    assert (
        _json_schema_type_to_typescript(
            {
                "type": "object",
                "additionalProperties": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            }
        )
        == "Record<string, string[]>"
    )
    assert (
        _json_schema_type_to_typescript({"type": "object"}) == "Record<string, unknown>"
    )
    assert (
        _json_schema_type_to_typescript({"type": "object", "additionalProperties": True})
        == "Record<string, unknown>"
    )


def test_json_schema_type_to_typescript_maps_a_fixed_length_tuple():
    """`Tuple[int, str]` generates {"type": "array", "prefixItems":
    [{"type": "integer"}, {"type": "string"}]}, no "items" key at all --
    confirmed against a real Pydantic schema. Each position's own type
    must survive into a real TypeScript tuple type, not collapse to
    `unknown[]` the way a bare `prop_schema.get("items", {})` lookup
    would.
    """

    assert (
        _json_schema_type_to_typescript(
            {
                "type": "array",
                "prefixItems": [{"type": "integer"}, {"type": "string"}],
                "minItems": 2,
                "maxItems": 2,
            }
        )
        == "[number, string]"
    )
    # A homogeneous, open-ended Tuple[X, ...] carries no "prefixItems" at
    # all -- unaffected, still a plain array.
    assert (
        _json_schema_type_to_typescript(
            {"type": "array", "items": {"type": "number"}}
        )
        == "number[]"
    )


def test_pascal_case_converts_snake_case_method_names():

    assert _pascal_case("train_model") == "TrainModel"
    assert _pascal_case("tasks_cleanup_2") == "TasksCleanup2"
    assert _pascal_case("add") == "Add"


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_types_request_fields_from_the_real_json_schema(
    tmp_path,
):
    """Confirmed missing before this feature: every generated method's
    own payload parameter and return value were typed as a bare
    Record<string, unknown>/any regardless of what the notebook function
    actually expects or returns -- throwing away the single biggest
    practical reason to generate a *TypeScript* client over a plain JS
    one (compile-time type checking, IDE autocomplete).
    """

    schema_path = _write_schema(
        tmp_path,
        {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "x-notebook-to-api-return-type": "dict",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/TrainModelRequest"
                                }
                            }
                        }
                    },
                }
            }
        },
    )

    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    schema["components"] = {
        "schemas": {
            "TrainModelRequest": {
                "properties": {
                    "epochs": {"type": "integer"},
                    "lr": {"type": "number", "default": 0.01},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "note": {
                        "anyOf": [{"type": "string"}, {"type": "null"}]
                    },
                },
                "required": ["epochs", "tags"],
            }
        }
    }
    schema_path.write_text(json.dumps(schema), encoding="utf-8")

    client_path = tmp_path / "client.ts"
    generate_typescript_sdk(str(schema_path), str(client_path))

    source = client_path.read_text(encoding="utf-8")

    assert "export interface TrainModelRequest {" in source
    assert "epochs: number;" in source
    assert "lr?: number;" in source
    assert "tags: string[];" in source
    assert "note?: string | null;" in source
    assert "export interface TrainModelResponse {" in source
    assert "result: Record<string, unknown>;" in source
    assert (
        "async train_model(payload: TrainModelRequest, options: RequestOptions = {}): "
        "Promise<TrainModelResponse> {" in source
    )

    # Braces must balance -- confirms the interface block appended after
    # the class didn't break overall structure.
    assert source.count("{") == source.count("}")

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        globalThis.fetch = async (url, opts) => ({{
          ok: true,
          json: async () => ({{ result: {{ accuracy: 0.9 }} }}),
        }});

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");

        const result = await client.train_model({{
          epochs: 5,
          tags: ["a", "b"],
        }});

        console.log(JSON.stringify(result));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)], capture_output=True, text=True, timeout=30
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {
        "result": {"accuracy": 0.9}
    }


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_background_endpoint_gets_typed_submission_and_result_interfaces(
    tmp_path,
):
    """A background endpoint's own two distinct response shapes -- the
    immediate {task_id, status: "processing"} submission, and the
    eventually-finished task record its own *_and_wait companion
    resolves to -- must each get their own correctly-typed interface,
    not share one generic Promise<any> the way both used to.
    """

    schema_path = _write_schema(
        tmp_path,
        {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "x-notebook-to-api-async": True,
                    "x-notebook-to-api-return-type": "float",
                }
            }
        },
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    source = client_path.read_text(encoding="utf-8")

    assert "export interface TrainModelResponse {" in source
    assert '  status: "processing";' in source
    assert "export interface TrainModelTaskResult {" in source
    assert "result?: number;" in source
    for field in (
        "created_at?: number;", "finished_at?: number;", "endpoint?: string;",
        "callback_url?: string | null;", "timed_out?: boolean;",
        "webhook?: Record<string, any>;",
    ):
        assert field in source
    assert (
        "async train_model(payload: TrainModelRequest, callbackUrl?: string, options: RequestOptions = {}): "
        "Promise<TrainModelResponse> {" in source
    )
    assert (
        "async train_model_and_wait(payload: TrainModelRequest, "
        "callbackUrl?: string, "
        "options: { pollIntervalMs?: number; timeoutMs?: number; signal?: AbortSignal; onProgress?: (progress: TaskProgress) => void } = {}): "
        "Promise<TrainModelTaskResult> {" in source
    )

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        globalThis.fetch = async (url, opts) => ({{
          ok: true,
          json: async () => ({{ task_id: "abc123", status: "processing" }}),
        }});

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");

        const submitted = await client.train_model({{}});
        console.log(JSON.stringify(submitted));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)], capture_output=True, text=True, timeout=30
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {
        "task_id": "abc123",
        "status": "processing",
    }


def test_generate_typescript_sdk_request_interface_falls_back_for_no_request_body(
    tmp_path,
):
    """A hardcoded built-in POST route (e.g. /tasks/cleanup, /tasks/reset)
    has no request body schema at all -- its own {Pascal}Request
    interface must still be valid TypeScript (an index signature),
    not an empty, pointless `{}` body.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/tasks/cleanup": {"post": {"operationId": "cleanup_tasks"}}},
    )
    output_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert "export interface TasksCleanupRequest {" in source
    assert "[key: string]: unknown;" in source


def test_python_type_to_safe_python_annotation_maps_common_scalars():
    from backend.exporters.sdk_generator import _python_type_to_safe_python_annotation

    assert _python_type_to_safe_python_annotation("int") == "int"
    assert _python_type_to_safe_python_annotation("float") == "float"
    assert _python_type_to_safe_python_annotation("str") == "str"
    assert _python_type_to_safe_python_annotation("bool") == "bool"
    assert _python_type_to_safe_python_annotation("dict") == "Dict[str, Any]"


def test_sdk_response_types_follow_how_bytes_and_complex_results_are_serialized():
    """Confirmed before this: the Python client annotated a bytes result as
    `bytes` and a complex one as `complex`, but the server's JSON carries a
    str (text or base64 data URI) and {"real", "imag"}; the TypeScript client
    typed complex as a number."""
    from backend.exporters.sdk_generator import (
        _python_type_to_safe_python_annotation,
        _python_type_to_typescript,
    )

    assert _python_type_to_safe_python_annotation("bytes") == "str"
    assert _python_type_to_safe_python_annotation("complex") == "Dict[str, float]"
    assert _python_type_to_safe_python_annotation("Optional[bytes]") == "Optional[str]"
    assert _python_type_to_safe_python_annotation("List[complex]") == "List[Dict[str, float]]"
    assert _python_type_to_safe_python_annotation("int") == "int"

    assert _python_type_to_typescript("bytes") == "string"
    assert _python_type_to_typescript("complex") == "{ real: number; imag: number }"
    assert _python_type_to_typescript("List[complex]") == "{ real: number; imag: number }[]"
    assert _python_type_to_typescript("Optional[complex]") == "{ real: number; imag: number } | null"


def test_python_type_to_safe_python_annotation_falls_back_to_any():
    """Confirmed exploitable before this feature: a notebook-defined
    class/Enum return type (e.g. "Priority") is syntactically valid
    Python and would compile fine as a literal type annotation -- but
    the standalone SDK client file has no import for it at all, so
    writing it through unchanged would raise a bare NameError the moment
    the generated client module is loaded, not just a type-checker
    warning. Falling back to "Any" keeps the generated file importable
    regardless of what a notebook's own return type annotation names.
    """
    from backend.exporters.sdk_generator import _python_type_to_safe_python_annotation

    assert _python_type_to_safe_python_annotation("Priority") == "Any"
    assert _python_type_to_safe_python_annotation(None) == "Any"
    assert _python_type_to_safe_python_annotation("") == "Any"


def test_python_type_to_safe_python_annotation_maps_generics_and_optional():
    from backend.exporters.sdk_generator import _python_type_to_safe_python_annotation

    assert _python_type_to_safe_python_annotation("List[int]") == "List[int]"
    assert (
        _python_type_to_safe_python_annotation("Dict[str, int]")
        == "Dict[str, int]"
    )
    assert (
        _python_type_to_safe_python_annotation("Optional[str]") == "Optional[str]"
    )
    assert (
        _python_type_to_safe_python_annotation("Union[int, str]")
        == "Union[int, str]"
    )
    assert _python_type_to_safe_python_annotation("int | None") == "Optional[int]"


def test_python_type_to_safe_python_annotation_keeps_a_union_whose_own_side_is_bracketed():
    """Confirmed exploitable before this fix: the "|" split ran *after*
    every List[.../Dict[.../Set[.../Tuple[.../Optional[.../Union[.../
    Annotated[... prefix check, so "List[int] | None" -- an entirely
    ordinary "optional list" annotation -- matched the List[ branch
    first and returned "List[int]", silently discarding its own trailing
    "| None" half and generating a required field the real notebook
    function accepts omitting/None for.
    """
    from backend.exporters.sdk_generator import _python_type_to_safe_python_annotation

    assert (
        _python_type_to_safe_python_annotation("List[int] | None")
        == "Optional[List[int]]"
    )
    assert (
        _python_type_to_safe_python_annotation("Dict[str, int] | None")
        == "Optional[Dict[str, int]]"
    )
    assert (
        _python_type_to_safe_python_annotation("Tuple[int, str] | None")
        == "Optional[List[Any]]"
    )
    assert (
        _python_type_to_safe_python_annotation("Set[int] | None")
        == "Optional[List[int]]"
    )
    assert (
        _python_type_to_safe_python_annotation('Annotated[int, "x"] | None')
        == "Optional[int]"
    )


def test_python_type_to_safe_python_annotation_still_ignores_a_pipe_nested_inside_a_generic():
    """A "|" nested inside a generic's own type arguments (not a
    top-level union of the whole annotation) must still be recognized as
    such -- _split_top_level's own bracket-depth tracking already keeps
    it out of the top-level split, unaffected by moving that split
    earlier.
    """
    from backend.exporters.sdk_generator import _python_type_to_safe_python_annotation

    assert (
        _python_type_to_safe_python_annotation("Dict[str, int | float]")
        == "Dict[str, Union[int, float]]"
    )
    assert (
        _python_type_to_safe_python_annotation("List[int | str]")
        == "List[Union[int, str]]"
    )


def test_python_type_to_safe_python_annotation_passes_a_literal_through_unchanged():
    """A self-contained `Literal[...]` is already valid Python syntax
    exactly as given -- the module this is generated into always imports
    Literal from typing unconditionally (see generate_python_sdk), so it
    passes through byte for byte rather than being reconstructed value
    by value the way List[.../Dict[...]/etc are.
    """
    from backend.exporters.sdk_generator import _python_type_to_safe_python_annotation

    assert (
        _python_type_to_safe_python_annotation('Literal["draft", "published"]')
        == 'Literal["draft", "published"]'
    )
    assert (
        _python_type_to_safe_python_annotation("Literal[1, 2, 3]")
        == "Literal[1, 2, 3]"
    )


def test_python_type_to_safe_python_annotation_composes_literal_with_optional():
    from backend.exporters.sdk_generator import _python_type_to_safe_python_annotation

    assert (
        _python_type_to_safe_python_annotation('Optional[Literal["a", "b"]]')
        == 'Optional[Literal["a", "b"]]'
    )
    assert (
        _python_type_to_safe_python_annotation('Literal["a"] | None')
        == 'Optional[Literal["a"]]'
    )


def test_python_type_to_safe_python_annotation_falls_back_to_any_for_a_literal_enum_member():
    """`Literal[Color.RED]` is valid per PEP 586, but the generated SDK
    client has no import for the notebook's own Enum class -- passing it
    through unchanged would raise a real NameError the moment the
    generated client module is loaded, not just lose type precision.
    """
    from backend.exporters.sdk_generator import _python_type_to_safe_python_annotation

    assert _python_type_to_safe_python_annotation("Literal[Color.RED]") == "Any"


def test_python_type_to_safe_python_annotation_sanitizes_nested_unrecognized_names():
    """A notebook-defined class buried inside a generic (e.g.
    List[Priority]) must be sanitized at the level it appears, not just
    when it's the outermost type.
    """
    from backend.exporters.sdk_generator import _python_type_to_safe_python_annotation

    assert _python_type_to_safe_python_annotation("List[Priority]") == "List[Any]"
    assert (
        _python_type_to_safe_python_annotation("Optional[Priority]")
        == "Optional[Any]"
    )


def test_json_schema_type_to_python_maps_common_types():
    from backend.exporters.sdk_generator import _json_schema_type_to_python

    assert _json_schema_type_to_python({"type": "integer"}) == "int"
    assert _json_schema_type_to_python({"type": "number"}) == "float"
    assert _json_schema_type_to_python({"type": "string"}) == "str"
    assert _json_schema_type_to_python({"type": "boolean"}) == "bool"
    assert _json_schema_type_to_python({"type": "object"}) == "Dict[str, Any]"
    assert _json_schema_type_to_python({}) == "Any"
    assert _json_schema_type_to_python(None) == "Any"


def test_json_schema_type_to_python_maps_arrays_and_nullable_anyof():
    from backend.exporters.sdk_generator import _json_schema_type_to_python

    assert (
        _json_schema_type_to_python({"type": "array", "items": {"type": "string"}})
        == "List[str]"
    )
    assert (
        _json_schema_type_to_python(
            {"anyOf": [{"type": "string"}, {"type": "null"}]}
        )
        == "Optional[str]"
    )


def test_json_schema_type_to_python_maps_enum_to_a_literal_annotation():
    """Confirmed exploitable before this fix: Pydantic itself generates
    exactly {"enum": [...], "type": "string"} for a `Literal[...]`
    request field, but this function only ever looked at "type" -- a
    request-body field backed by a Literal collapsed to the bare "str"
    every other plain str field already gets, discarding the exact value
    set a caller of the generated SDK most needs surfaced.
    """
    from backend.exporters.sdk_generator import _json_schema_type_to_python

    assert (
        _json_schema_type_to_python(
            {"enum": ["draft", "published", "archived"], "type": "string"}
        )
        == "Literal['draft', 'published', 'archived']"
    )
    assert _json_schema_type_to_python({"enum": [1, 2, 3]}) == "Literal[1, 2, 3]"
    assert (
        _json_schema_type_to_python({"enum": [True, False]})
        == "Literal[True, False]"
    )


def test_json_schema_type_to_python_maps_a_nullable_enum():

    from backend.exporters.sdk_generator import _json_schema_type_to_python

    assert (
        _json_schema_type_to_python(
            {"anyOf": [
                {"enum": ["a", "b"], "type": "string"}, {"type": "null"},
            ]}
        )
        == "Optional[Literal['a', 'b']]"
    )


def test_json_schema_type_to_python_maps_const_to_a_single_literal():
    """Confirmed via a real Pydantic schema, not assumed: a single-value
    `Literal["only"]` field generates {"const": "only", "type": "string"}
    -- a *different* JSON-schema keyword than "enum" (never a one-element
    "enum" list) -- so it needs its own check, missed by the "enum"
    handling above alone.
    """
    from backend.exporters.sdk_generator import _json_schema_type_to_python

    assert (
        _json_schema_type_to_python({"const": "only", "type": "string"})
        == "Literal['only']"
    )
    assert _json_schema_type_to_python({"const": 1}) == "Literal[1]"


def test_json_schema_type_to_python_maps_a_nullable_const():
    from backend.exporters.sdk_generator import _json_schema_type_to_python

    assert (
        _json_schema_type_to_python(
            {"anyOf": [{"const": "only", "type": "string"}, {"type": "null"}]}
        )
        == "Optional[Literal['only']]"
    )


def test_json_schema_type_to_python_maps_dict_value_types():
    """`Dict[str, int]` generates {"type": "object", "additionalProperties":
    {"type": "integer"}} -- the value type must survive into the Python
    annotation, not collapse to `Dict[str, Any]` the way a plain object
    schema with no additionalProperties correctly still does.
    """
    from backend.exporters.sdk_generator import _json_schema_type_to_python

    assert (
        _json_schema_type_to_python(
            {"type": "object", "additionalProperties": {"type": "integer"}}
        )
        == "Dict[str, int]"
    )
    assert (
        _json_schema_type_to_python(
            {
                "type": "object",
                "additionalProperties": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            }
        )
        == "Dict[str, List[str]]"
    )
    assert _json_schema_type_to_python({"type": "object"}) == "Dict[str, Any]"
    assert (
        _json_schema_type_to_python({"type": "object", "additionalProperties": True})
        == "Dict[str, Any]"
    )


def test_json_schema_type_to_python_maps_a_fixed_length_tuple():
    """See the TypeScript-side test's own docstring for the exact
    Pydantic schema shape this covers -- the Python-client mirror of it.
    """
    from backend.exporters.sdk_generator import _json_schema_type_to_python

    assert (
        _json_schema_type_to_python(
            {
                "type": "array",
                "prefixItems": [{"type": "integer"}, {"type": "string"}],
                "minItems": 2,
                "maxItems": 2,
            }
        )
        == "Tuple[int, str]"
    )
    assert (
        _json_schema_type_to_python({"type": "array", "items": {"type": "number"}})
        == "List[float]"
    )


def test_generate_python_sdk_imports_tuple_for_a_fixed_length_tuple_field(tmp_path):
    """The generated client's own module-level `from typing import ...`
    line must actually import Tuple -- otherwise a schema containing a
    fixed-length tuple field renders a `Tuple[...]` annotation with
    nothing importing the name it uses, a NameError the moment the
    generated file is itself imported.
    """

    schema = {
        "paths": {
            "/pair": {
                "post": {
                    "operationId": "pair",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/PairRequest"}
                            }
                        }
                    },
                }
            }
        },
        "components": {
            "schemas": {
                "PairRequest": {
                    "properties": {
                        "pair": {
                            "type": "array",
                            "prefixItems": [
                                {"type": "integer"},
                                {"type": "string"},
                            ],
                        },
                    },
                    "required": ["pair"],
                }
            }
        },
    }

    schema_path = _write_schema(tmp_path, {})
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    output_path = schema_path.parent / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")
    ast.parse(source)

    import_line = next(
        line for line in source.splitlines() if line.startswith("from typing import")
    )
    assert "Tuple" in import_line
    assert "    pair: Tuple[int, str]" in source


def test_python_typeddict_lines_splits_required_and_optional_fields():
    from backend.exporters.sdk_generator import _python_typeddict_lines

    lines = _python_typeddict_lines(
        "Foo", {"a": "int"}, {"b": "str"}
    )
    source = "\n".join(lines)

    assert "class _FooBase(TypedDict):" in source
    assert "    a: int" in source
    assert "class Foo(_FooBase, total=False):" in source
    assert "    b: str" in source


def test_python_typeddict_lines_all_required_is_a_single_class():
    from backend.exporters.sdk_generator import _python_typeddict_lines

    lines = _python_typeddict_lines("Foo", {"a": "int"}, {})
    source = "\n".join(lines)

    assert source == "class Foo(TypedDict):\n    a: int\n"


def test_python_typeddict_lines_all_optional_is_a_single_total_false_class():
    from backend.exporters.sdk_generator import _python_typeddict_lines

    lines = _python_typeddict_lines("Foo", {}, {"a": "int"})
    source = "\n".join(lines)

    assert source == "class Foo(TypedDict, total=False):\n    a: int\n"


def test_python_typeddict_lines_empty_is_a_pass_only_class():
    from backend.exporters.sdk_generator import _python_typeddict_lines

    lines = _python_typeddict_lines("Foo", {}, {})
    source = "\n".join(lines)

    assert source == "class Foo(TypedDict, total=False):\n    pass\n"


def test_generate_python_sdk_types_request_fields_from_the_real_json_schema(
    tmp_path, monkeypatch,
):
    """Confirmed missing before this feature: every generated method's
    own payload parameter was typed as a bare dict, with no return
    annotation at all -- the exact same gap Commit #7 already closed for
    the TypeScript client, here for Python's own mypy/pyright/IDE users.
    """

    schema = {
        "paths": {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "x-notebook-to-api-return-type": "dict",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/TrainModelRequest"
                                }
                            }
                        }
                    },
                }
            }
        },
        "components": {
            "schemas": {
                "TrainModelRequest": {
                    "properties": {
                        "epochs": {"type": "integer"},
                        "lr": {"type": "number", "default": 0.01},
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "note": {
                            "anyOf": [{"type": "string"}, {"type": "null"}]
                        },
                    },
                    "required": ["epochs", "tags"],
                }
            }
        },
    }

    schema_path = _write_schema(tmp_path, {})
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    output_path = schema_path.parent / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")
    ast.parse(source)

    assert "class _TrainModelRequestBase(TypedDict):" in source
    assert "    epochs: int" in source
    assert "    tags: List[str]" in source
    assert "class TrainModelRequest(_TrainModelRequestBase, total=False):" in source
    assert "    lr: float" in source
    assert "    note: Optional[str]" in source
    assert "class TrainModelResponse(TypedDict):" in source
    assert "    result: Dict[str, Any]" in source
    assert (
        "def train_model(self, payload: TrainModelRequest) -> "
        "TrainModelResponse:" in source
    )

    namespace = _exec_python_client_with_fake_requests(
        output_path, monkeypatch,
        post=lambda url, json=None, headers=None, timeout=None: types.SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: {"result": {"acc": 0.9}}
        ),
    )

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    result = client.train_model({"epochs": 5, "tags": ["a"]})

    assert result == {"result": {"acc": 0.9}}
    assert namespace["TrainModelRequest"].__required_keys__ == frozenset(
        {"epochs", "tags"}
    )
    assert namespace["TrainModelRequest"].__optional_keys__ == frozenset(
        {"lr", "note"}
    )


def test_generate_python_sdk_background_endpoint_gets_typed_submission_and_result_typeddicts(
    tmp_path, monkeypatch,
):
    """A background endpoint's own two distinct response shapes -- the
    immediate {task_id, status: "processing"} submission, and the
    eventually-finished task record its own *_and_wait companion
    resolves to -- must each get their own correctly-typed TypedDict,
    not share one bare `dict` the way both used to.
    """

    schema = {
        "paths": {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "x-notebook-to-api-async": True,
                    "x-notebook-to-api-return-type": "float",
                }
            }
        },
    }

    schema_path = _write_schema(tmp_path, {})
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    output_path = schema_path.parent / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")
    ast.parse(source)

    assert "class TrainModelResponse(TypedDict):" in source
    assert '    status: Literal["processing"]' in source
    assert "class TrainModelTaskResult(TypedDict, total=False):" in source
    assert "    result: float" in source
    # the record GET /tasks/{id} really returns carries these too
    for field in (
        "    created_at: float", "    finished_at: float", "    endpoint: str",
        "    callback_url: Optional[str]", "    timed_out: bool",
        "    webhook: Dict[str, Any]",
    ):
        assert field in source
    assert (
        "def train_model(self, payload: TrainModelRequest, "
        "callback_url: Optional[str] = None) -> "
        "TrainModelResponse:" in source
    )
    assert (
        "def train_model_and_wait(self, payload: TrainModelRequest, "
        "callback_url: Optional[str] = None, "
        "poll_interval: float = 1.0, timeout: float = 60.0) -> "
        "TrainModelTaskResult:" in source
    )

    namespace = _exec_python_client_with_fake_requests(
        output_path, monkeypatch,
        post=lambda url, json=None, headers=None, timeout=None, params=None: types.SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"task_id": "abc123", "status": "processing"},
        ),
    )

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    submitted = client.train_model({})

    assert submitted == {"task_id": "abc123", "status": "processing"}


def test_generate_python_sdk_request_typeddict_falls_back_for_no_request_body(
    tmp_path,
):
    """A hardcoded built-in POST route (e.g. /tasks/cleanup, /tasks/reset)
    has no request body schema at all -- its own {Pascal}Request
    TypedDict must still be valid Python (a `total=False` class with
    `pass`), not raise while being built from a missing schema.
    """

    schema_path = _write_schema(
        tmp_path, {"/tasks/cleanup": {"post": {"operationId": "cleanup_tasks"}}}
    )
    output_path = schema_path.parent / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")
    ast.parse(source)

    assert "class TasksCleanupRequest(TypedDict, total=False):" in source
    assert "    pass" in source


def test_generate_python_sdk_return_type_sanitizes_a_notebook_defined_class(
    tmp_path, monkeypatch,
):
    """A notebook function returning a class/Enum it defines itself (e.g.
    "Priority") must not break the standalone generated client -- it has
    no import for that name at all, so writing it through unchanged
    would raise a bare NameError the moment the module loads.
    """

    schema = {
        "paths": {
            "/classify": {
                "post": {
                    "operationId": "classify",
                    "x-notebook-to-api-return-type": "Priority",
                }
            }
        },
    }

    schema_path = _write_schema(tmp_path, {})
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    output_path = schema_path.parent / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")
    ast.parse(source)

    assert "    result: Any" in source
    assert "Priority" not in source

    namespace = _exec_python_client_with_fake_requests(output_path, monkeypatch)
    assert "NotebookAPIClient" in namespace


def test_generate_python_sdk_background_method_forwards_callback_url_as_query_param(
    tmp_path, monkeypatch,
):
    """Confirmed missing before this feature: the generated server side
    has accepted an optional ?callback_url= on every background endpoint
    since it was added (POSTing the finished task's own result there
    instead of requiring the caller to poll get_task/wait_for_task), and
    the OpenAPI schema itself already documents it as a real query
    parameter on that operation -- but neither generated client ever
    gained any way to actually reach it.
    """

    schema = {
        "paths": {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "x-notebook-to-api-async": True,
                }
            }
        },
    }

    schema_path = _write_schema(tmp_path, {})
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    output_path = schema_path.parent / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    calls = []

    def fake_post(url, json=None, headers=None, timeout=None, params=None):
        calls.append(params)
        return types.SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"task_id": "abc", "status": "processing"},
        )

    namespace = _exec_python_client_with_fake_requests(
        output_path, monkeypatch, post=fake_post
    )

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    client.train_model({}, callback_url="https://example.test/hook")

    assert calls == [{"callback_url": "https://example.test/hook"}]


def test_generate_python_sdk_background_method_omits_params_without_callback_url(
    tmp_path, monkeypatch,
):

    schema = {
        "paths": {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "x-notebook-to-api-async": True,
                }
            }
        },
    }

    schema_path = _write_schema(tmp_path, {})
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    output_path = schema_path.parent / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    calls = []

    def fake_post(url, json=None, headers=None, timeout=None, params=None):
        calls.append(params)
        return types.SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"task_id": "abc", "status": "processing"},
        )

    namespace = _exec_python_client_with_fake_requests(
        output_path, monkeypatch, post=fake_post
    )

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    client.train_model({})

    assert calls == [None]


def test_generate_python_sdk_synchronous_endpoint_has_no_callback_url_parameter(
    tmp_path,
):
    """callback_url is a background-only capability the generated server
    itself never even reads for a synchronous endpoint -- its own
    generated method must not offer a parameter that would silently do
    nothing.
    """

    schema_path = _write_schema(
        tmp_path, {"/add": {"post": {"operationId": "add"}}}
    )
    output_path = schema_path.parent / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")

    assert "def add(self, payload: AddRequest) -> AddResponse:" in source
    assert "callback_url" not in source.split("def add(")[1].split("\n\n")[0]


def test_generate_python_sdk_and_wait_forwards_callback_url_to_the_submission_call(
    tmp_path, monkeypatch,
):

    schema = {
        "paths": {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "x-notebook-to-api-async": True,
                }
            }
        },
    }

    schema_path = _write_schema(tmp_path, {})
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    output_path = schema_path.parent / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    calls = []

    def fake_post(url, json=None, headers=None, timeout=None, params=None):
        calls.append(params)
        return types.SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"task_id": "abc", "status": "processing"},
        )

    def fake_get(url, headers=None, timeout=None, params=None):
        return types.SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"status": "completed", "result": 1},
        )

    namespace = _exec_python_client_with_fake_requests(
        output_path, monkeypatch, post=fake_post, get=fake_get
    )

    client = namespace["NotebookAPIClient"]("http://localhost:8000")
    client.train_model_and_wait(
        {}, callback_url="https://example.test/hook", poll_interval=0, timeout=5
    )

    assert calls == [{"callback_url": "https://example.test/hook"}]


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_background_method_appends_callback_url_query_param(
    tmp_path,
):
    """Mirrors
    test_generate_python_sdk_background_method_forwards_callback_url_as_query_param
    for the TypeScript client.
    """

    schema_path = _write_schema(
        tmp_path,
        {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "x-notebook-to-api-async": True,
                }
            }
        },
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    source = client_path.read_text(encoding="utf-8")
    assert (
        "async train_model(payload: TrainModelRequest, callbackUrl?: string, options: RequestOptions = {}): "
        "Promise<TrainModelResponse> {" in source
    )

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        let capturedUrl = null;
        globalThis.fetch = async (url, opts) => {{
          capturedUrl = url;
          return {{ ok: true, json: async () => ({{ task_id: "abc", status: "processing" }}) }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");

        await client.train_model({{}}, "https://example.test/hook");
        const withCallback = capturedUrl;

        capturedUrl = null;
        await client.train_model({{}});
        const withoutCallback = capturedUrl;

        console.log(JSON.stringify({{ withCallback, withoutCallback }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)], capture_output=True, text=True, timeout=30
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["withCallback"] == (
        "http://localhost:8000/train_model?callback_url="
        "https%3A%2F%2Fexample.test%2Fhook"
    )
    assert output["withoutCallback"] == "http://localhost:8000/train_model"


def test_generate_typescript_sdk_synchronous_endpoint_has_no_callback_url_parameter(
    tmp_path,
):

    schema_path = _write_schema(
        tmp_path, {"/add": {"post": {"operationId": "add"}}}
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    source = client_path.read_text(encoding="utf-8")

    assert "async add(payload: AddRequest, options: RequestOptions = {}): Promise<AddResponse> {" in source
    assert "callbackUrl" not in source.split("async add(")[1].split("\n  }")[0]


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_and_wait_forwards_callback_url_to_the_submission_call(
    tmp_path,
):

    schema_path = _write_schema(
        tmp_path,
        {
            "/train_model": {
                "post": {
                    "operationId": "train_model",
                    "x-notebook-to-api-async": True,
                }
            }
        },
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        let submissionUrl = null;
        globalThis.fetch = async (url, opts) => {{
          if ((opts && opts.method) === "POST") {{
            submissionUrl = url;
            return {{ ok: true, json: async () => ({{ task_id: "abc", status: "processing" }}) }};
          }}
          return {{ ok: true, json: async () => ({{ status: "completed", result: 1 }}) }};
        }};

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");

        await client.train_model_and_wait(
          {{}}, "https://example.test/hook", {{ pollIntervalMs: 0, timeoutMs: 5000 }}
        );

        console.log(JSON.stringify({{ capturedUrl: submissionUrl }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)], capture_output=True, text=True, timeout=30
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["capturedUrl"] == (
        "http://localhost:8000/train_model?callback_url="
        "https%3A%2F%2Fexample.test%2Fhook"
    )


# --- verify_webhook_signature / verifyWebhookSignature ---------------------
#
# _deliver_task_webhook (api_generator.py) has signed every delivered
# ?callback_url= body with an `X-Webhook-Signature: sha256=<hmac>` header
# since Commit #899324e, and Commits #1-#3 (retries, a recorded delivery
# status, curl/Postman demos) all built on top of that sending side -- but
# nothing in either generated SDK ever gave a *receiver* of that webhook a
# way to actually check the header, short of reimplementing the identical
# HMAC computation by hand. These tests confirm the new module-level
# verify_webhook_signature/verifyWebhookSignature helper implements that
# exact scheme correctly, including against a real signature this repo's
# own generated app would produce.


def test_generate_python_sdk_includes_verify_webhook_signature_function(tmp_path):

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    source = output_path.read_text(encoding="utf-8")
    ast.parse(source)

    assert "import hmac" in source
    assert (
        "def verify_webhook_signature(\n"
        "    payload_body: bytes, signature_header: str, "
        "secret: Union[str, Iterable[str]]\n"
        ") -> bool:" in source
    )
    # Module-level, not a NotebookAPIClient method -- must appear before
    # the class itself, not indented as part of its body.
    assert source.index("def verify_webhook_signature(") < source.index(
        "class NotebookAPIClient:"
    )


def _load_verify_webhook_signature(output_path, monkeypatch):
    # The generated client also `import requests` at module level (used by
    # NotebookAPIClient, untouched by verify_webhook_signature itself) --
    # stubbed the same way _exec_generated_client above does, so loading
    # this module doesn't require the real package to be installed here.
    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(
        compile(output_path.read_text(encoding="utf-8"), str(output_path), "exec"),
        namespace,
    )
    return namespace["verify_webhook_signature"]


def test_verify_webhook_signature_accepts_a_correctly_signed_payload(
    tmp_path, monkeypatch
):

    import hashlib
    import hmac

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"
    generate_python_sdk(str(schema_path), str(output_path))
    verify_webhook_signature = _load_verify_webhook_signature(output_path, monkeypatch)

    body = json.dumps({"task_id": "abc123", "status": "completed"}).encode("utf-8")
    secret = "s3cr3t"
    signature_header = "sha256=" + hmac.new(
        secret.encode("utf-8"), body, hashlib.sha256
    ).hexdigest()

    assert verify_webhook_signature(body, signature_header, secret) is True


def test_verify_webhook_signature_matches_a_real_generated_apps_own_signing(
    tmp_path, monkeypatch
):
    """End-to-end proof that this SDK's own verification isn't just an
    independent reimplementation that happens to agree with itself --
    it accepts a signature produced by generate_fastapi_code's own real
    _deliver_task_webhook, driven through a real compiled app and a real
    webhook delivery, the same way test_generator.py's own
    test_webhook_delivery_includes_hmac_signature_when_secret_configured
    confirms what that function sends.
    """

    import sys
    import types
    import urllib.request

    from backend.generator.api_generator import generate_fastapi_code

    monkeypatch.setenv("NOTEBOOK_API_WEBHOOK_SECRET", "s3cr3t")

    functions = [{"name": "process_data", "args": [], "return_type": "dict"}]
    code = generate_fastapi_code(functions)

    # Generated code always contains a real `import
    # generated.runtime.notebook_module as notebook_module` statement (see
    # api_generator.py) -- a plain namespace dict passed to exec() doesn't
    # satisfy that, so the module must actually be registered in
    # sys.modules first, the same way test_generator.py's own
    # _register_fake_notebook_module does.
    parent = types.ModuleType("generated")
    runtime_pkg = types.ModuleType("generated.runtime")
    notebook_module = types.ModuleType("generated.runtime.notebook_module")
    monkeypatch.setitem(sys.modules, "generated", parent)
    monkeypatch.setitem(sys.modules, "generated.runtime", runtime_pkg)
    monkeypatch.setitem(sys.modules, "generated.runtime.notebook_module", notebook_module)

    namespace = {}
    exec(compile(code, "<generated>", "exec"), namespace)
    namespace["notebook_module"].process_data = lambda: {"score": 0.9}

    captured = {}

    class _FakeResponse:
        status = 200

        def close(self):
            pass

    def fake_urlopen(request, timeout=None):
        captured["request"] = request
        return _FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    # "example.test" is deliberately unresolvable in real DNS (RFC 6761)
    # -- exactly why it's safe to use here without a real network request
    # -- but _is_unsafe_webhook_host (generator/api_generator.py) now
    # resolves callback_url's own hostname before allowing it, the same
    # guard POST /api/notebooks/import-url's own
    # _reject_unsafe_import_url_host (backend/routes/upload.py) already
    # applies. Faked here the same way test_generator.py's own
    # _fake_resolve_example_test_domain fixture already does, purely so
    # this test's own choice of fake domain doesn't get rejected as
    # unresolvable.
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, *args, **kwargs):
        if host == "example.test":
            return [(
                socket.AF_INET, socket.SOCK_STREAM, 6, "",
                ("93.184.216.34", 0),
            )]
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    from fastapi.testclient import TestClient

    client = TestClient(namespace["app"])
    response = client.post(
        "/process_data",
        json={},
        params={"callback_url": "https://example.test/hook"},
        headers={"X-API-Key": "notebook-to-api-dev-key"},
    )
    assert response.status_code == 200

    request = captured["request"]
    signature_header = request.get_header("X-webhook-signature")
    assert signature_header is not None

    schema_path = _write_schema(
        tmp_path,
        {"/process_data": {"post": {"operationId": "process_data"}}},
    )
    output_path = tmp_path / "client.py"
    generate_python_sdk(str(schema_path), str(output_path))
    verify_webhook_signature = _load_verify_webhook_signature(output_path, monkeypatch)

    assert verify_webhook_signature(
        request.data, signature_header, "s3cr3t"
    ) is True
    # A receiver checking against the wrong secret (or a tampered/replayed
    # body) must be rejected -- otherwise this "verification" would accept
    # anything.
    assert verify_webhook_signature(
        request.data, signature_header, "wrong-secret"
    ) is False
    assert verify_webhook_signature(
        b'{"tampered": true}', signature_header, "s3cr3t"
    ) is False


@pytest.mark.parametrize(
    "signature_header",
    [None, "", "no-equals-sign", "sha1=deadbeef", "sha256="],
)
def test_verify_webhook_signature_rejects_missing_or_malformed_headers(
    tmp_path, monkeypatch, signature_header
):

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"
    generate_python_sdk(str(schema_path), str(output_path))
    verify_webhook_signature = _load_verify_webhook_signature(output_path, monkeypatch)

    assert verify_webhook_signature(b"{}", signature_header, "s3cr3t") is False


def test_verify_webhook_signature_accepts_any_of_several_secrets(
    tmp_path, monkeypatch
):
    """Confirmed missing before this feature: the compiled app's own
    NOTEBOOK_API_WEBHOOK_SECRET (api_generator.py) is a single value, so
    rotating it -- a scheduled rotation, or a suspected leak -- was an
    all-or-nothing cutover for a receiver using this exact helper: any
    webhook delivered in the gap between updating the server's own env
    var and updating every receiver's own hardcoded secret failed to
    verify and was silently discarded, unlike this compiled app's own
    API_KEYS (a comma-separated tuple), which already lets a caller-
    facing credential rotate without ever rejecting a request mid-
    rotation. `secret` accepting an iterable closes the identical gap
    here, on the receiving side.
    """

    import hashlib
    import hmac

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"
    generate_python_sdk(str(schema_path), str(output_path))
    verify_webhook_signature = _load_verify_webhook_signature(output_path, monkeypatch)

    body = json.dumps({"task_id": "abc123", "status": "completed"}).encode("utf-8")
    old_secret = "old-secret"
    new_secret = "new-secret"
    signed_with_old = "sha256=" + hmac.new(
        old_secret.encode("utf-8"), body, hashlib.sha256
    ).hexdigest()
    signed_with_new = "sha256=" + hmac.new(
        new_secret.encode("utf-8"), body, hashlib.sha256
    ).hexdigest()

    # During rotation, a receiver trusts both -- regardless of which one
    # the server actually happened to sign with.
    assert verify_webhook_signature(
        body, signed_with_old, [old_secret, new_secret]
    ) is True
    assert verify_webhook_signature(
        body, signed_with_new, [old_secret, new_secret]
    ) is True
    # A signature matching neither configured secret is still rejected.
    assert verify_webhook_signature(
        body, signed_with_old, [new_secret]
    ) is False
    # A single plain string secret (the pre-existing call shape) keeps
    # working exactly as before -- not a breaking change for an existing
    # receiver that hasn't opted into rotation at all.
    assert verify_webhook_signature(body, signed_with_old, old_secret) is True


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_verify_webhook_signature_round_trips(tmp_path):

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    source = client_path.read_text(encoding="utf-8")
    # node:crypto is loaded lazily so the client still bundles for browsers.
    assert 'from "node:crypto"' not in source and "loadNodeCrypto()" in source
    assert "export function verifyWebhookSignature(" in source

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        import crypto from "node:crypto";
        const {{ verifyWebhookSignature }} = await import({json.dumps(str(client_path))});

        const secret = "s3cr3t";
        const body = Buffer.from(JSON.stringify({{ task_id: "abc", status: "completed" }}));
        const validSignature = "sha256=" + crypto.createHmac("sha256", secret).update(body).digest("hex");

        console.log(JSON.stringify({{
          valid: verifyWebhookSignature(body, validSignature, secret),
          tamperedBody: verifyWebhookSignature(Buffer.from("tampered"), validSignature, secret),
          wrongSecret: verifyWebhookSignature(body, validSignature, "wrong-secret"),
          missingHeader: verifyWebhookSignature(body, undefined, secret),
          malformedHeader: verifyWebhookSignature(body, "not-a-signature", secret),
        }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output == {
        "valid": True,
        "tamperedBody": False,
        "wrongSecret": False,
        "missingHeader": False,
        "malformedHeader": False,
    }


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_generate_typescript_sdk_verify_webhook_signature_accepts_several_secrets(
    tmp_path,
):
    """Mirrors test_verify_webhook_signature_accepts_any_of_several_secrets
    for the TypeScript client -- the identical zero-downtime rotation gap,
    closed here via `secret: string | string[]`.
    """

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(client_path))

    source = client_path.read_text(encoding="utf-8")
    assert "secret: string | string[]" in source

    runner_path = tmp_path / "run_rotation.mjs"
    runner_path.write_text(
        f"""
        import crypto from "node:crypto";
        const {{ verifyWebhookSignature }} = await import({json.dumps(str(client_path))});

        const oldSecret = "old-secret";
        const newSecret = "new-secret";
        const body = Buffer.from(JSON.stringify({{ task_id: "abc", status: "completed" }}));
        const signedWithOld = "sha256=" + crypto.createHmac("sha256", oldSecret).update(body).digest("hex");
        const signedWithNew = "sha256=" + crypto.createHmac("sha256", newSecret).update(body).digest("hex");

        console.log(JSON.stringify({{
          acceptsOldDuringRotation: verifyWebhookSignature(body, signedWithOld, [oldSecret, newSecret]),
          acceptsNewDuringRotation: verifyWebhookSignature(body, signedWithNew, [oldSecret, newSecret]),
          rejectsUnknownSecret: verifyWebhookSignature(body, signedWithOld, [newSecret]),
          stillAcceptsASingleStringSecret: verifyWebhookSignature(body, signedWithOld, oldSecret),
        }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr

    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output == {
        "acceptsOldDuringRotation": True,
        "acceptsNewDuringRotation": True,
        "rejectsUnknownSecret": False,
        "stillAcceptsASingleStringSecret": True,
    }


def _python_client_with_response_headers(tmp_path, monkeypatch, schema_paths,
                                         headers):
    schema_path = _write_schema(tmp_path, schema_paths)
    output_path = tmp_path / "client.py"
    generate_python_sdk(str(schema_path), str(output_path))
    source = output_path.read_text(encoding="utf-8")
    ast.parse(source)

    class FakeResponse:
        def __init__(self, url):
            self.url = url
            self.headers = headers

        def raise_for_status(self):
            pass

        def json(self):
            return {"result": 1}

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.post = lambda url, *a, **k: FakeResponse(url)
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    namespace = {}
    exec(compile(source, str(output_path), "exec"), namespace)
    return namespace["NotebookAPIClient"]("http://localhost:8000")


def test_python_sdk_warns_when_server_reports_deprecation_at_runtime(
    tmp_path, monkeypatch
):
    """Confirmed missing before this feature: a client generated before an
    endpoint was deprecated never learned about it -- the compiled app's
    own `Deprecation: true` response header was never read."""
    client = _python_client_with_response_headers(
        tmp_path, monkeypatch,
        {"/add": {"post": {"operationId": "add"}}},
        {"Deprecation": "true", "X-Deprecation-Reason": "Use add_v2."},
    )

    with pytest.warns(DeprecationWarning, match=r"/add is deprecated\. Use add_v2\."):
        assert client.add({}) == {"result": 1}


def test_python_sdk_runtime_deprecation_warning_fires_once_per_path(
    tmp_path, monkeypatch
):
    import warnings as warnings_module

    client = _python_client_with_response_headers(
        tmp_path, monkeypatch,
        {"/add": {"post": {"operationId": "add"}}},
        {"Deprecation": "true"},
    )

    with warnings_module.catch_warnings(record=True) as caught:
        warnings_module.simplefilter("always")
        client.add({})
        client.add({})

    messages = [str(w.message) for w in caught
                if issubclass(w.category, DeprecationWarning)]
    assert messages == ["The server reports that /add is deprecated."]


def test_python_sdk_no_runtime_warning_without_or_with_false_header(
    tmp_path, monkeypatch
):
    import warnings as warnings_module

    for headers in ({}, {"Deprecation": "false"}):
        client = _python_client_with_response_headers(
            tmp_path, monkeypatch,
            {"/add": {"post": {"operationId": "add"}}},
            headers,
        )
        with warnings_module.catch_warnings():
            warnings_module.simplefilter("error")
            client.add({})


def test_python_sdk_statically_deprecated_endpoint_is_not_warned_twice(
    tmp_path, monkeypatch
):
    """An endpoint already deprecated at generation time warns statically;
    the runtime header check must not add a second warning for it."""
    import warnings as warnings_module

    client = _python_client_with_response_headers(
        tmp_path, monkeypatch,
        {"/old_add": {"post": {"operationId": "old_add", "deprecated": True}}},
        {"Deprecation": "true"},
    )

    with warnings_module.catch_warnings(record=True) as caught:
        warnings_module.simplefilter("always")
        client.old_add({})

    assert len(caught) == 1
    assert "old_add' is deprecated" in str(caught[0].message)


def _run_typescript_client_with_headers(tmp_path, schema_paths, headers, calls):
    schema_path = _write_schema(tmp_path, schema_paths)
    client_path = tmp_path / "client.ts"
    generate_typescript_sdk(str(schema_path), str(client_path))
    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const headers = new Headers({json.dumps(headers)});
        globalThis.fetch = async () => ({{
          ok: true, status: 200, headers, json: async () => ({{ result: 1 }}),
        }});
        const warnings = [];
        console.warn = (msg) => warnings.push(msg);
        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");
        {calls}
        console.log(JSON.stringify(warnings));
        """,
        encoding="utf-8",
    )
    proc = subprocess.run(
        ["node", str(runner_path)], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


_needs_node = pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)


@_needs_node
def test_typescript_sdk_warns_once_when_server_reports_deprecation(tmp_path):
    """Confirmed missing before this feature: a TypeScript client generated
    before an endpoint was deprecated never read the compiled app's own
    `Deprecation: true` response header."""
    warnings = _run_typescript_client_with_headers(
        tmp_path,
        {"/add": {"post": {"operationId": "add"}}},
        {"Deprecation": "true", "X-Deprecation-Reason": "Use add_v2."},
        "await client.add({}); await client.add({});",
    )

    assert warnings == ["The server reports that /add is deprecated. Use add_v2."]


@_needs_node
def test_typescript_sdk_no_runtime_warning_without_or_with_false_header(tmp_path):
    for headers in ({}, {"Deprecation": "false"}):
        warnings = _run_typescript_client_with_headers(
            tmp_path,
            {"/add": {"post": {"operationId": "add"}}},
            headers,
            "await client.add({});",
        )
        assert warnings == []


@_needs_node
def test_typescript_sdk_statically_deprecated_endpoint_is_not_warned_twice(
    tmp_path,
):
    warnings = _run_typescript_client_with_headers(
        tmp_path,
        {"/old_add": {"post": {"operationId": "old_add", "deprecated": True}}},
        {"Deprecation": "true"},
        "await client.old_add({});",
    )

    assert warnings == ["old_add() is deprecated."]


def test_generate_python_sdk_deprecations_calls_get_deprecations(
    tmp_path, monkeypatch
):
    """Confirmed missing before this feature: the compiled app's own GET
    /deprecations had no client method in the generated Python SDK."""
    schema_path = _write_schema(tmp_path, {"/add": {"post": {"operationId": "add"}}})
    output_path = tmp_path / "client.py"
    generate_python_sdk(str(schema_path), str(output_path))
    source = output_path.read_text(encoding="utf-8")
    payload = {"rejecting": False, "endpoints": []}
    calls = []

    class FakeResponse:
        headers = {}
        url = "http://localhost:8000/deprecations"

        def raise_for_status(self):
            pass

        def json(self):
            return payload

    def fake_get(url, **kwargs):
        calls.append((url, kwargs["headers"]))
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.get = fake_get
    monkeypatch.setitem(sys.modules, "requests", fake_requests)
    namespace = {}
    exec(compile(source, str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000", api_key="k")

    assert client.deprecations() == payload
    assert calls == [("http://localhost:8000/deprecations", {"X-API-Key": "k"})]


def test_notebook_function_named_deprecations_does_not_shadow_client_method(
    tmp_path,
):
    schema_path = _write_schema(
        tmp_path,
        {"/deprecations": {"post": {"operationId": "deprecations"}}},
    )
    py_path = tmp_path / "client.py"
    ts_path = tmp_path / "client.ts"

    generate_python_sdk(str(schema_path), str(py_path))
    generate_typescript_sdk(str(schema_path), str(ts_path))

    py_source = py_path.read_text(encoding="utf-8")
    ts_source = ts_path.read_text(encoding="utf-8")
    assert py_source.count("    def deprecations(self") == 1
    assert ts_source.count("  async deprecations(") == 1


@_needs_node
def test_generate_typescript_sdk_deprecations_calls_get_deprecations(tmp_path):
    schema_path = _write_schema(tmp_path, {"/add": {"post": {"operationId": "add"}}})
    client_path = tmp_path / "client.ts"
    generate_typescript_sdk(str(schema_path), str(client_path))
    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const calls = [];
        globalThis.fetch = async (url, opts) => {{
          calls.push(url);
          return {{ ok: true, status: 200, headers: new Headers(),
                   json: async () => ({{ rejecting: true, endpoints: [] }}) }};
        }};
        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");
        const result = await client.deprecations();
        console.log(JSON.stringify({{ result, calls }}));
        """,
        encoding="utf-8",
    )
    proc = subprocess.run(
        ["node", str(runner_path)], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output == {
        "result": {"rejecting": True, "endpoints": []},
        "calls": ["http://localhost:8000/deprecations"],
    }


def test_sdk_deprecation_warnings_include_the_operations_sunset_date(tmp_path):
    """Confirmed missing before this feature: a generated client's own
    static deprecation warning never said *when* the endpoint goes away,
    even though openapi.json now carries "x-notebook-to-api-sunset"."""
    schema_path = _write_schema(
        tmp_path,
        {"/old_add": {"post": {
            "operationId": "old_add", "deprecated": True,
            "x-notebook-to-api-sunset": "2025-12-31",
        }}},
    )
    py_path = tmp_path / "client.py"
    ts_path = tmp_path / "client.ts"

    generate_python_sdk(str(schema_path), str(py_path))
    generate_typescript_sdk(str(schema_path), str(ts_path))

    py_source = py_path.read_text(encoding="utf-8")
    ast.parse(py_source)
    assert "old_add' is deprecated. Removal scheduled for 2025-12-31." in py_source
    assert (
        'console.warn("old_add() is deprecated. Removal scheduled for 2025-12-31.");'
        in ts_path.read_text(encoding="utf-8")
    )


def test_sdk_ignores_a_malformed_or_injected_sunset_value(tmp_path):
    schema_path = _write_schema(
        tmp_path,
        {"/old_add": {"post": {
            "operationId": "old_add", "deprecated": True,
            "x-notebook-to-api-sunset": '2025-12-31"); evil(); ("',
        }}},
    )
    py_path = tmp_path / "client.py"
    ts_path = tmp_path / "client.ts"

    generate_python_sdk(str(schema_path), str(py_path))
    generate_typescript_sdk(str(schema_path), str(ts_path))

    py_source = py_path.read_text(encoding="utf-8")
    ast.parse(py_source)
    assert "evil" not in py_source
    assert "evil" not in ts_path.read_text(encoding="utf-8")
    assert "Removal scheduled" not in py_source


def _python_client_with_failing_response(tmp_path, monkeypatch, status, headers):
    schema_path = _write_schema(tmp_path, {"/old_add": {"post": {"operationId": "old_add"}}})
    output_path = tmp_path / "client.py"
    generate_python_sdk(str(schema_path), str(output_path))
    source = output_path.read_text(encoding="utf-8")
    ast.parse(source)

    class FakeHTTPError(Exception):
        def __init__(self, *args, response=None):
            super().__init__(*args)
            self.response = response

    class FakeResponse:
        url = "http://localhost:8000/old_add"

        def __init__(self):
            self.status_code = status
            self.headers = headers

        def raise_for_status(self):
            raise FakeHTTPError(f"{self.status_code} error", response=self)

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.HTTPError = FakeHTTPError
    fake_requests.post = lambda *a, **k: FakeResponse()
    monkeypatch.setitem(sys.modules, "requests", fake_requests)
    namespace = {}
    exec(compile(source, str(output_path), "exec"), namespace)
    client = namespace["NotebookAPIClient"]("http://localhost:8000", max_retries=0)
    return client, namespace, FakeHTTPError


def test_python_sdk_raises_endpoint_removed_error_on_a_deprecated_410(
    tmp_path, monkeypatch
):
    """Confirmed missing before this feature: a retired (410) deprecated
    endpoint surfaced as a bare HTTPError, indistinguishable from any other
    client error, with its reason/sunset only in raw headers."""
    client, namespace, http_error = _python_client_with_failing_response(
        tmp_path, monkeypatch, 410,
        {"Deprecation": "true", "X-Deprecation-Reason": "Use add.",
         "Sunset": "Sat, 01 Jan 2000 00:00:00 GMT"},
    )

    with pytest.raises(namespace["EndpointRemovedError"]) as excinfo:
        client.old_add({})

    error = excinfo.value
    assert isinstance(error, http_error)
    assert error.path == "/old_add"
    assert error.reason == "Use add."
    assert error.sunset == "Sat, 01 Jan 2000 00:00:00 GMT"
    assert "/old_add has been retired (410 Gone). Use add." in str(error)


def test_python_sdk_plain_410_without_deprecation_header_stays_http_error(
    tmp_path, monkeypatch
):
    client, namespace, http_error = _python_client_with_failing_response(
        tmp_path, monkeypatch, 410, {},
    )

    with pytest.raises(http_error) as excinfo:
        client.old_add({})

    assert not isinstance(excinfo.value, namespace["EndpointRemovedError"])


def test_python_sdk_other_status_with_deprecation_header_stays_http_error(
    tmp_path, monkeypatch
):
    client, namespace, http_error = _python_client_with_failing_response(
        tmp_path, monkeypatch, 400, {"Deprecation": "true"},
    )

    with pytest.raises(http_error) as excinfo:
        client.old_add({})

    assert not isinstance(excinfo.value, namespace["EndpointRemovedError"])


def _run_typescript_client_failing(tmp_path, status, headers):
    schema_path = _write_schema(tmp_path, {"/old_add": {"post": {"operationId": "old_add"}}})
    client_path = tmp_path / "client.ts"
    generate_typescript_sdk(str(schema_path), str(client_path))
    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        globalThis.fetch = async () => ({{
          ok: false, status: {status}, headers: new Headers({json.dumps(headers)}),
          json: async () => ({{}}),
        }});
        const mod = await import({json.dumps(str(client_path))});
        const client = new mod.NotebookAPIClient("http://localhost:8000", {{ maxRetries: 0 }});
        try {{
          await client.old_add({{}});
          console.log(JSON.stringify({{ threw: false }}));
        }} catch (err) {{
          console.log(JSON.stringify({{
            removed: err instanceof mod.EndpointRemovedError,
            isError: err instanceof Error,
            status: err.status, message: err.message,
            path: err.path ?? null, reason: err.reason ?? null, sunset: err.sunset ?? null,
          }}));
        }}
        """,
        encoding="utf-8",
    )
    proc = subprocess.run(["node", str(runner_path)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


@_needs_node
def test_typescript_sdk_throws_endpoint_removed_error_on_a_deprecated_410(tmp_path):
    """Confirmed missing before this feature: a retired (410) deprecated
    endpoint surfaced from the TypeScript client as a generic Error."""
    result = _run_typescript_client_failing(
        tmp_path, 410,
        {"Deprecation": "true", "X-Deprecation-Reason": "Use add.",
         "Sunset": "Sat, 01 Jan 2000 00:00:00 GMT"},
    )

    assert result == {
        "removed": True, "isError": True, "status": 410,
        "message": "/old_add has been retired (410 Gone). Use add. "
                   "(sunset: Sat, 01 Jan 2000 00:00:00 GMT)",
        "path": "/old_add", "reason": "Use add.",
        "sunset": "Sat, 01 Jan 2000 00:00:00 GMT",
    }


@_needs_node
def test_typescript_sdk_plain_410_or_other_status_stays_a_generic_error(tmp_path):
    for status, headers in ((410, {}), (400, {"Deprecation": "true"})):
        result = _run_typescript_client_failing(tmp_path, status, headers)
        assert result["removed"] is False
        assert result["status"] == status


def test_python_sdk_runtime_deprecation_warning_includes_the_sunset_header(
    tmp_path, monkeypatch
):
    """Confirmed missing before this feature: the runtime warning carried
    X-Deprecation-Reason but dropped the Sunset header -- the date a
    caller most needs to plan around."""
    client = _python_client_with_response_headers(
        tmp_path, monkeypatch,
        {"/add": {"post": {"operationId": "add"}}},
        {"Deprecation": "true", "X-Deprecation-Reason": "Use add_v2.",
         "Sunset": "Thu, 31 Dec 2099 00:00:00 GMT"},
    )

    with pytest.warns(DeprecationWarning) as record:
        client.add({})

    assert str(record[0].message) == (
        "The server reports that /add is deprecated. Use add_v2. "
        "(sunset: Thu, 31 Dec 2099 00:00:00 GMT)"
    )


def test_python_sdk_runtime_warning_without_sunset_is_unchanged(
    tmp_path, monkeypatch
):
    client = _python_client_with_response_headers(
        tmp_path, monkeypatch,
        {"/add": {"post": {"operationId": "add"}}},
        {"Deprecation": "true"},
    )

    with pytest.warns(DeprecationWarning) as record:
        client.add({})

    assert str(record[0].message) == "The server reports that /add is deprecated."


@_needs_node
def test_typescript_sdk_runtime_deprecation_warning_includes_the_sunset_header(
    tmp_path,
):
    warnings = _run_typescript_client_with_headers(
        tmp_path,
        {"/add": {"post": {"operationId": "add"}}},
        {"Deprecation": "true", "Sunset": "Thu, 31 Dec 2099 00:00:00 GMT"},
        "await client.add({});",
    )

    assert warnings == [
        "The server reports that /add is deprecated. "
        "(sunset: Thu, 31 Dec 2099 00:00:00 GMT)"
    ]


def test_generate_python_sdk_reset_deprecation_counters_posts_to_the_reset_route(
    tmp_path, monkeypatch
):
    """Confirmed missing before this feature: the compiled app's own POST
    /deprecations/reset had no method in either generated client."""
    schema_path = _write_schema(tmp_path, {"/add": {"post": {"operationId": "add"}}})
    output_path = tmp_path / "client.py"
    generate_python_sdk(str(schema_path), str(output_path))
    source = output_path.read_text(encoding="utf-8")
    calls = []

    class FakeResponse:
        headers = {}
        url = "http://localhost:8000/deprecations/reset"

        def raise_for_status(self):
            pass

        def json(self):
            return {"reset": ["/old_add"]}

    def fake_post(url, **kwargs):
        calls.append((url, kwargs["headers"]))
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.post = fake_post
    monkeypatch.setitem(sys.modules, "requests", fake_requests)
    namespace = {}
    exec(compile(source, str(output_path), "exec"), namespace)

    client = namespace["NotebookAPIClient"]("http://localhost:8000", api_key="k")

    assert client.reset_deprecation_counters() == {"reset": ["/old_add"]}
    assert calls == [("http://localhost:8000/deprecations/reset", {"X-API-Key": "k"})]


def test_notebook_function_named_reset_deprecation_counters_cannot_shadow_it(tmp_path):
    schema_path = _write_schema(tmp_path, {
        "/reset_deprecation_counters": {"post": {"operationId": "reset_deprecation_counters"}},
        "/resetDeprecationCounters": {"post": {"operationId": "resetDeprecationCounters"}},
    })
    py_path = tmp_path / "client.py"
    ts_path = tmp_path / "client.ts"

    generate_python_sdk(str(schema_path), str(py_path))
    generate_typescript_sdk(str(schema_path), str(ts_path))

    assert py_path.read_text(encoding="utf-8").count(
        "    def reset_deprecation_counters(self") == 1
    assert ts_path.read_text(encoding="utf-8").count(
        "  async resetDeprecationCounters(") == 1


@_needs_node
def test_generate_typescript_sdk_reset_deprecation_counters_posts(tmp_path):
    schema_path = _write_schema(tmp_path, {"/add": {"post": {"operationId": "add"}}})
    client_path = tmp_path / "client.ts"
    generate_typescript_sdk(str(schema_path), str(client_path))
    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const calls = [];
        globalThis.fetch = async (url, opts) => {{
          calls.push({{ url, method: opts.method, key: opts.headers["X-API-Key"] }});
          return {{ ok: true, status: 200, headers: new Headers(),
                   json: async () => ({{ reset: ["/old_add"] }}) }};
        }};
        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000", {{ apiKey: "k" }});
        const result = await client.resetDeprecationCounters();
        console.log(JSON.stringify({{ result, calls }}));
        """,
        encoding="utf-8",
    )
    proc = subprocess.run(["node", str(runner_path)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {
        "result": {"reset": ["/old_add"]},
        "calls": [{"url": "http://localhost:8000/deprecations/reset",
                   "method": "POST", "key": "k"}],
    }


def test_sdks_wait_at_least_an_endpoints_own_server_timeout(tmp_path):
    """Confirmed missing before this feature: a client timeout shorter than
    an endpoint's own "# notebook-to-api: timeout N" abandoned calls the
    server was still allowed to finish, surfacing a bare client-side
    timeout instead of the server's 504 detail."""
    schema_path = _write_schema(tmp_path, {
        "/report": {"post": {"operationId": "report",
                             "x-notebook-to-api-timeout-seconds": 120}},
        "/add": {"post": {"operationId": "add"}},
    })
    py_path = tmp_path / "client.py"
    ts_path = tmp_path / "client.ts"

    generate_python_sdk(str(schema_path), str(py_path))
    generate_typescript_sdk(str(schema_path), str(ts_path))

    py_source = py_path.read_text(encoding="utf-8")
    ast.parse(py_source)
    assert "timeout=max(self.timeout, 125)," in py_source
    ts_source = ts_path.read_text(encoding="utf-8")
    assert 'return this.request("/report", payload, undefined, 125000, undefined, options.signal);' in ts_source
    assert 'return this.request("/add", payload, undefined, undefined, undefined, options.signal);' in ts_source


@pytest.mark.parametrize("value", [0, -5, "120", True, None])
def test_sdks_ignore_an_invalid_or_zero_server_timeout(tmp_path, value):
    schema_path = _write_schema(tmp_path, {
        "/report": {"post": {"operationId": "report",
                             "x-notebook-to-api-timeout-seconds": value}},
    })
    py_path = tmp_path / "client.py"
    ts_path = tmp_path / "client.ts"

    generate_python_sdk(str(schema_path), str(py_path))
    generate_typescript_sdk(str(schema_path), str(ts_path))

    assert "max(self.timeout" not in py_path.read_text(encoding="utf-8")
    assert "undefined, " not in ts_path.read_text(encoding="utf-8").replace("undefined, undefined, undefined, options.signal", "")


@_needs_node
def test_typescript_sdk_request_uses_the_longer_of_the_two_timeouts(tmp_path):
    schema_path = _write_schema(tmp_path, {
        "/report": {"post": {"operationId": "report",
                             "x-notebook-to-api-timeout-seconds": 120}},
    })
    client_path = tmp_path / "client.ts"
    generate_typescript_sdk(str(schema_path), str(client_path))
    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const seen = [];
        const original = AbortSignal.timeout;
        AbortSignal.timeout = (ms) => {{ seen.push(ms); return original.call(AbortSignal, ms); }};
        globalThis.fetch = async () => ({{ ok: true, status: 200, headers: new Headers(),
                                          json: async () => ({{ result: 1 }}) }});
        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000", {{ timeoutMs: 1000 }});
        await client.report({{}});
        console.log(JSON.stringify(seen));
        """,
        encoding="utf-8",
    )
    proc = subprocess.run(["node", str(runner_path)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == [125000]


def _python_client_counting_calls(tmp_path, monkeypatch, headers):
    schema_path = _write_schema(tmp_path, {"/report": {"post": {"operationId": "report"}}})
    output_path = tmp_path / "client.py"
    generate_python_sdk(str(schema_path), str(output_path))
    source = output_path.read_text(encoding="utf-8")

    class FakeHTTPError(Exception):
        def __init__(self, *args, response=None):
            super().__init__(*args)
            self.response = response

    calls = []

    class FakeResponse:
        url = "http://localhost:8000/report"
        status_code = 504

        def __init__(self):
            self.headers = headers

        def raise_for_status(self):
            raise FakeHTTPError("504 error", response=self)

    def fake_post(*a, **k):
        calls.append(1)
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.HTTPError = FakeHTTPError
    fake_requests.post = fake_post
    monkeypatch.setitem(sys.modules, "requests", fake_requests)
    namespace = {}
    exec(compile(source, str(output_path), "exec"), namespace)
    client = namespace["NotebookAPIClient"]("http://localhost:8000", max_retries=2)
    client._retry_delay = lambda response, attempt: 0
    return client, calls, FakeHTTPError


def test_python_sdk_does_not_retry_the_apps_own_request_timeout(tmp_path, monkeypatch):
    """Confirmed wrong before this feature: every 504 was retried as
    transient -- including the app's own request timeout, re-running the
    same slow notebook function (and its side effects) max_retries times."""
    client, calls, http_error = _python_client_counting_calls(
        tmp_path, monkeypatch, {"X-Notebook-API-Timeout": "true"}
    )

    with pytest.raises(http_error):
        client.report({})

    assert len(calls) == 1


def test_python_sdk_still_retries_a_plain_gateway_504(tmp_path, monkeypatch):
    client, calls, http_error = _python_client_counting_calls(tmp_path, monkeypatch, {})

    with pytest.raises(http_error):
        client.report({})

    assert len(calls) == 3


@_needs_node
def test_typescript_sdk_does_not_retry_the_apps_own_request_timeout(tmp_path):
    schema_path = _write_schema(tmp_path, {"/report": {"post": {"operationId": "report"}}})
    client_path = tmp_path / "client.ts"
    generate_typescript_sdk(str(schema_path), str(client_path))
    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const counts = {{}};
        for (const marked of [true, false]) {{
          let calls = 0;
          globalThis.fetch = async () => {{
            calls++;
            return {{ ok: false, status: 504,
                     headers: new Headers(marked ? {{ "X-Notebook-API-Timeout": "true" }} : {{}}),
                     json: async () => ({{}}) }};
          }};
          const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
          const client = new NotebookAPIClient("http://localhost:8000", {{ maxRetries: 2, backoffFactor: 0 }});
          try {{ await client.report({{}}); }} catch (e) {{}}
          counts[marked ? "marked" : "plain"] = calls;
        }}
        console.log(JSON.stringify(counts));
        """,
        encoding="utf-8",
    )
    proc = subprocess.run(["node", str(runner_path)], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {"marked": 1, "plain": 3}


def test_sdk_wait_methods_default_to_outlasting_a_task_timeout(tmp_path):
    """Confirmed missing before this feature: a generated wait method gave
    up after a fixed 60s even for a background endpoint whose own task
    timeout was longer, abandoning a task the server could still finish."""
    schema_path = _write_schema(tmp_path, {
        "/train_model": {"post": {"operationId": "train_model",
                                  "x-notebook-to-api-async": True,
                                  "x-notebook-to-api-timeout-seconds": 300}},
        "/fit_model": {"post": {"operationId": "fit_model",
                                "x-notebook-to-api-async": True,
                                "x-notebook-to-api-timeout-seconds": 10}},
    })
    py_path = tmp_path / "client.py"
    ts_path = tmp_path / "client.ts"

    generate_python_sdk(str(schema_path), str(py_path))
    generate_typescript_sdk(str(schema_path), str(ts_path))

    py_source = py_path.read_text(encoding="utf-8")
    ast.parse(py_source)
    ts_source = ts_path.read_text(encoding="utf-8")
    train_def = next(line for line in py_source.splitlines() if "def train_model_and_wait(" in line)
    fit_def = next(line for line in py_source.splitlines() if "def fit_model_and_wait(" in line)
    assert "timeout: float = 305.0)" in train_def
    # Shorter task timeout -- the usual 60s default already outlasts it.
    assert "timeout: float = 60.0)" in fit_def
    assert "{ timeoutMs: 305000, ...options }" in ts_source
    # once for train_model_and_wait and once for train_model_result; fit_model keeps the 60s default
    assert ts_source.count("...options }") == 2


def test_python_sdk_retry_task_can_force_a_timed_out_task(tmp_path, monkeypatch):
    """Confirmed missing before this feature: the app's own ?force=true on
    POST /tasks/{task_id}/retry (needed to retry a timed-out task) had no
    way through either generated client."""
    schema_path = _write_schema(tmp_path, {"/add": {"post": {"operationId": "add"}}})
    output_path = tmp_path / "client.py"
    generate_python_sdk(str(schema_path), str(output_path))
    source = output_path.read_text(encoding="utf-8")
    calls = []

    class FakeResponse:
        headers = {}
        url = "http://localhost:8000/tasks/t1/retry"

        def raise_for_status(self):
            pass

        def json(self):
            return {"task_id": "t2"}

    def fake_post(url, **kwargs):
        calls.append((url, kwargs.get("params")))
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.post = fake_post
    monkeypatch.setitem(sys.modules, "requests", fake_requests)
    namespace = {}
    exec(compile(source, str(output_path), "exec"), namespace)
    client = namespace["NotebookAPIClient"]("http://localhost:8000")

    client.retry_task("t1")
    client.retry_task("t1", force=True)

    assert calls == [
        ("http://localhost:8000/tasks/t1/retry", None),
        ("http://localhost:8000/tasks/t1/retry", {"force": "true"}),
    ]


@_needs_node
def test_typescript_sdk_retry_task_can_force_a_timed_out_task(tmp_path):
    schema_path = _write_schema(tmp_path, {"/add": {"post": {"operationId": "add"}}})
    client_path = tmp_path / "client.ts"
    generate_typescript_sdk(str(schema_path), str(client_path))
    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const urls = [];
        globalThis.fetch = async (url) => {{
          urls.push(url);
          return {{ ok: true, status: 200, headers: new Headers(), json: async () => ({{}}) }};
        }};
        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");
        await client.retryTask("t1");
        await client.retryTask("t1", true);
        console.log(JSON.stringify(urls));
        """,
        encoding="utf-8",
    )
    proc = subprocess.run(["node", str(runner_path)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == [
        "http://localhost:8000/tasks/t1/retry",
        "http://localhost:8000/tasks/t1/retry?force=true",
    ]


def test_python_sdk_list_tasks_can_filter_by_timed_out(tmp_path, monkeypatch):
    """Confirmed missing before this feature: the app's own GET
    /tasks?timed_out= filter had no way through either generated client."""
    schema_path = _write_schema(tmp_path, {"/add": {"post": {"operationId": "add"}}})
    output_path = tmp_path / "client.py"
    generate_python_sdk(str(schema_path), str(output_path))
    source = output_path.read_text(encoding="utf-8")
    seen = []

    class FakeResponse:
        headers = {}
        url = "http://localhost:8000/tasks"

        def raise_for_status(self):
            pass

        def json(self):
            return {"tasks": {}}

    def fake_get(url, **kwargs):
        seen.append(kwargs.get("params"))
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.get = fake_get
    monkeypatch.setitem(sys.modules, "requests", fake_requests)
    namespace = {}
    exec(compile(source, str(output_path), "exec"), namespace)
    client = namespace["NotebookAPIClient"]("http://localhost:8000")

    client.list_tasks(timed_out=True)
    client.list_tasks(timed_out=False, status="failed")
    client.list_tasks()

    assert seen == [
        {"timed_out": "true"},
        {"status": "failed", "timed_out": "false"},
        {},
    ]


@_needs_node
def test_typescript_sdk_list_tasks_can_filter_by_timed_out(tmp_path):
    schema_path = _write_schema(tmp_path, {"/add": {"post": {"operationId": "add"}}})
    client_path = tmp_path / "client.ts"
    generate_typescript_sdk(str(schema_path), str(client_path))
    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const urls = [];
        globalThis.fetch = async (url) => {{
          urls.push(url);
          return {{ ok: true, status: 200, headers: new Headers(), json: async () => ({{ tasks: {{}} }}) }};
        }};
        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");
        await client.listTasks({{ timedOut: true }});
        await client.listTasks();
        console.log(JSON.stringify(urls));
        """,
        encoding="utf-8",
    )
    proc = subprocess.run(["node", str(runner_path)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == [
        "http://localhost:8000/tasks?timed_out=true",
        "http://localhost:8000/tasks",
    ]


def test_python_sdk_delete_failed_tasks_can_target_timed_out_ones(tmp_path, monkeypatch):
    """Confirmed missing before this feature: the app's own DELETE
    /tasks/failed?timed_out= had no way through either generated client."""
    schema_path = _write_schema(tmp_path, {"/add": {"post": {"operationId": "add"}}})
    output_path = tmp_path / "client.py"
    generate_python_sdk(str(schema_path), str(output_path))
    source = output_path.read_text(encoding="utf-8")
    ast.parse(source)
    seen = []

    class FakeResponse:
        headers = {}
        url = "http://localhost:8000/tasks/failed"

        def raise_for_status(self):
            pass

        def json(self):
            return {"deleted": 0}

    def fake_delete(url, **kwargs):
        seen.append(kwargs.get("params"))
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.delete = fake_delete
    monkeypatch.setitem(sys.modules, "requests", fake_requests)
    namespace = {}
    exec(compile(source, str(output_path), "exec"), namespace)
    client = namespace["NotebookAPIClient"]("http://localhost:8000")

    client.delete_failed_tasks()
    client.delete_failed_tasks(timed_out=True)
    client.delete_failed_tasks(timed_out=False)

    assert seen == [None, {"timed_out": "true"}, {"timed_out": "false"}]


@_needs_node
def test_typescript_sdk_delete_failed_tasks_can_target_timed_out_ones(tmp_path):
    schema_path = _write_schema(tmp_path, {"/add": {"post": {"operationId": "add"}}})
    client_path = tmp_path / "client.ts"
    generate_typescript_sdk(str(schema_path), str(client_path))
    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const urls = [];
        globalThis.fetch = async (url) => {{
          urls.push(url);
          return {{ ok: true, status: 200, headers: new Headers(), json: async () => ({{}}) }};
        }};
        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");
        await client.deleteFailedTasks();
        await client.deleteFailedTasks(true);
        console.log(JSON.stringify(urls));
        """,
        encoding="utf-8",
    )
    proc = subprocess.run(["node", str(runner_path)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == [
        "http://localhost:8000/tasks/failed",
        "http://localhost:8000/tasks/failed?timed_out=true",
    ]


def test_generate_python_sdk_clear_cache_sends_correct_request(tmp_path, monkeypatch):
    """Confirmed missing before this feature: DELETE /cache existed
    server-side with no client method of its own."""
    schema_path = _write_schema(
        tmp_path, {"/predict": {"post": {"operationId": "predict"}}}
    )
    output_path = tmp_path / "client.py"
    generate_python_sdk(str(schema_path), str(output_path))
    calls = []

    class FakeResponse:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            pass

        def json(self):
            return {"cleared": 3, "remaining_entries": 0}

    def fake_delete(url, headers=None, timeout=None, params=None):
        calls.append({"url": url, "params": params, "headers": headers})
        return FakeResponse()

    namespace = _exec_python_client_with_fake_requests(
        output_path, monkeypatch, delete=fake_delete
    )
    client = namespace["NotebookAPIClient"]("http://localhost:8000", api_key="k")

    assert client.clear_cache() == {"cleared": 3, "remaining_entries": 0}
    client.clear_cache("predict")

    assert calls[0]["url"] == "http://localhost:8000/cache"
    assert calls[0]["params"] is None
    assert calls[1]["params"] == {"endpoint": "predict"}
    assert calls[1]["headers"] == {"X-API-Key": "k"}


def test_generate_python_sdk_renames_a_notebook_function_named_clear_cache(tmp_path):
    schema_path = _write_schema(
        tmp_path, {"/clear_cache": {"post": {"operationId": "clear_cache"}}}
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))

    assert output_path.read_text(encoding="utf-8").count("def clear_cache(") == 1


def test_generate_typescript_sdk_clear_cache_sends_correct_request(tmp_path):
    schema_path = _write_schema(
        tmp_path, {"/predict": {"post": {"operationId": "predict"}}}
    )
    client_path = tmp_path / "client.ts"
    generate_typescript_sdk(str(schema_path), str(client_path))
    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const calls = [];
        globalThis.fetch = async (url, opts) => {{
          calls.push({{ url, method: opts.method, key: opts.headers["X-API-Key"] }});
          return {{ ok: true, json: async () => ({{ cleared: 1, remaining_entries: 0 }}) }};
        }};
        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");
        const result = await client.clearCache();
        await client.clearCache("/predict");
        console.log(JSON.stringify({{ calls, result }}));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)], capture_output=True, text=True, timeout=30
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    output = json.loads(proc.stdout.strip().splitlines()[-1])
    assert output["result"] == {"cleared": 1, "remaining_entries": 0}
    assert output["calls"] == [
        {"url": "http://localhost:8000/cache", "method": "DELETE", "key": "notebook-to-api-dev-key"},
        {"url": "http://localhost:8000/cache?endpoint=%2Fpredict", "method": "DELETE", "key": "notebook-to-api-dev-key"},
    ]


def _cached_schema(tmp_path):
    return _write_schema(
        tmp_path,
        {
            "/lookup": {"post": {"operationId": "lookup", "x-notebook-to-api-cache-ttl-seconds": 30}},
            "/plain": {"post": {"operationId": "plain"}},
        },
    )


def test_generate_python_sdk_no_cache_bypasses_a_cached_endpoint(tmp_path, monkeypatch):
    """Confirmed missing before this feature: a client could not ask a
    "# notebook-to-api: cache N" endpoint for a fresh result."""
    output_path = tmp_path / "client.py"
    generate_python_sdk(str(_cached_schema(tmp_path)), str(output_path))
    calls = []

    class FakeResponse:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            pass

        def json(self):
            return {"result": 1}

    def fake_post(url, json=None, headers=None, timeout=None, params=None):
        calls.append(headers)
        return FakeResponse()

    namespace = _exec_python_client_with_fake_requests(
        output_path, monkeypatch, post=fake_post
    )
    client = namespace["NotebookAPIClient"]("http://localhost:8000", api_key="k")

    client.lookup({})
    client.lookup({}, no_cache=True)

    assert calls == [{"X-API-Key": "k"}, {"X-API-Key": "k", "Cache-Control": "no-cache"}]
    source = output_path.read_text(encoding="utf-8")
    assert "def plain(self, payload: PlainRequest) ->" in source


def test_generate_typescript_sdk_no_cache_bypasses_a_cached_endpoint(tmp_path):
    client_path = tmp_path / "client.ts"
    generate_typescript_sdk(str(_cached_schema(tmp_path)), str(client_path))
    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const calls = [];
        globalThis.fetch = async (url, opts) => {{
          calls.push(opts.headers["Cache-Control"] ?? null);
          return {{ ok: true, json: async () => ({{ result: 1 }}) }};
        }};
        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");
        await client.lookup({{}});
        await client.lookup({{}}, true);
        await client.plain({{}});
        console.log(JSON.stringify(calls));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["node", str(runner_path)], capture_output=True, text=True, timeout=30
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == [None, "no-cache", None]
    assert "async plain(payload: PlainRequest, options: RequestOptions = {}): " in client_path.read_text(encoding="utf-8")


def test_python_sdk_list_tasks_can_filter_by_endpoint(tmp_path, monkeypatch):
    schema_path = _write_schema(tmp_path, {"/add": {"post": {"operationId": "add"}}})
    output_path = tmp_path / "client.py"
    generate_python_sdk(str(schema_path), str(output_path))
    source = output_path.read_text(encoding="utf-8")
    seen = []

    class FakeResponse:
        headers = {}
        url = "http://localhost:8000/tasks"

        def raise_for_status(self):
            pass

        def json(self):
            return {"tasks": {}}

    def fake_get(url, **kwargs):
        seen.append(kwargs.get("params"))
        return FakeResponse()

    fake_requests = types.ModuleType("requests")
    if not hasattr(fake_requests, "HTTPError"):
        fake_requests.HTTPError = type("HTTPError", (Exception,), dict())
    fake_requests.get = fake_get
    monkeypatch.setitem(sys.modules, "requests", fake_requests)
    namespace = {}
    exec(compile(source, str(output_path), "exec"), namespace)
    client = namespace["NotebookAPIClient"]("http://localhost:8000")

    client.list_tasks(endpoint="train_model")
    client.list_tasks(endpoint="/train_model", status="failed")
    client.list_tasks()

    assert seen == [
        {"endpoint": "/train_model"},
        {"status": "failed", "endpoint": "/train_model"},
        {},
    ]


@_needs_node
def test_typescript_sdk_list_tasks_can_filter_by_endpoint(tmp_path):
    schema_path = _write_schema(tmp_path, {"/add": {"post": {"operationId": "add"}}})
    client_path = tmp_path / "client.ts"
    generate_typescript_sdk(str(schema_path), str(client_path))
    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const urls = [];
        globalThis.fetch = async (url) => {{
          urls.push(url);
          return {{ ok: true, status: 200, headers: new Headers(), json: async () => ({{ tasks: {{}} }}) }};
        }};
        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");
        await client.listTasks({{ endpoint: "train_model" }});
        await client.listTasks({{ endpoint: "/train_model" }});
        await client.listTasks();
        console.log(JSON.stringify(urls));
        """,
        encoding="utf-8",
    )
    proc = subprocess.run(["node", str(runner_path)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == [
        "http://localhost:8000/tasks?endpoint=%2Ftrain_model",
        "http://localhost:8000/tasks?endpoint=%2Ftrain_model",
        "http://localhost:8000/tasks",
    ]


_TEMPLATED_BUILTIN_PATHS = {
    "/add": {"post": {"operationId": "add"}},
    "/tasks/{task_id}/retry": {"post": {"operationId": "retry_task_tasks_task_id_retry_post"}},
    "/tasks/{task_id}/redeliver-webhook": {
        "post": {"operationId": "redeliver_task_webhook_tasks_task_id_redeliver_webhook_post"}
    },
}


def test_python_sdk_has_no_generic_method_for_templated_builtin_paths(tmp_path):
    schema_path = _write_schema(tmp_path, _TEMPLATED_BUILTIN_PATHS)
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))
    source = output_path.read_text(encoding="utf-8")

    ast.parse(source)
    # The broken generic methods referenced an undefined `task_id`.
    assert "tasks_task_id" not in source
    assert "TasksTaskId" not in source
    # The purpose-built methods that take the id as an argument remain.
    assert "def retry_task(self, task_id: str" in source
    assert "def redeliver_task_webhook(self, task_id: str" in source
    assert "def add(self, payload: AddRequest) -> AddResponse:" in source


def test_typescript_sdk_never_posts_to_a_literal_templated_path(tmp_path):
    schema_path = _write_schema(tmp_path, _TEMPLATED_BUILTIN_PATHS)
    output_path = tmp_path / "client.ts"

    generate_typescript_sdk(str(schema_path), str(output_path))
    source = output_path.read_text(encoding="utf-8")

    assert "tasks_task_id" not in source
    assert 'this.request("/tasks/{task_id}' not in source
    assert "async retryTask(taskId: string" in source
    assert "async redeliverTaskWebhook(taskId: string" in source
    assert "async add(payload: AddRequest, options: RequestOptions = {})" in source


@pytest.mark.skipif(
    shutil.which("node") is None,
    reason="requires a Node.js runtime to execute the generated TypeScript client",
)
def test_typescript_sdk_error_carries_the_servers_detail(tmp_path):
    """A failed call threw only "Request to /x failed with status 422", hiding
    which field was invalid or what the notebook function raised. The server's
    JSON detail now rides on the error's message, `.detail` and `.body`; a
    non-JSON error body still throws the status-only error."""

    schema_path = _write_schema(
        tmp_path,
        {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    client_path = tmp_path / "client.ts"
    generate_typescript_sdk(str(schema_path), str(client_path))

    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const responses = [
          {{ ok: false, status: 500, json: async () => ({{ detail: "'f' raised KeyError: 'k'" }}) }},
          {{ ok: false, status: 422, json: async () => ({{ detail: [{{ loc: ["body", "n"], msg: "bad" }}] }}) }},
          {{ ok: false, status: 404, json: async () => {{ throw new Error("not json"); }} }},
          {{ ok: false, status: 404, json: async () => ({{ detail: "Task x not found" }}) }},
        ];
        globalThis.fetch = async () => responses.shift();

        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000");
        const out = [];
        for (const call of [
          () => client.train_model({{ a: 1 }}),
          () => client.train_model({{ a: 1 }}),
          () => client.train_model({{ a: 1 }}),
          () => client.getTask("x"),
        ]) {{
          try {{ await call(); }} catch (e) {{
            out.push({{ status: e.status, message: e.message, detail: e.detail }});
          }}
        }}
        console.log(JSON.stringify(out));
        """,
        encoding="utf-8",
    )

    proc = subprocess.run(["node", str(runner_path)], capture_output=True, text=True, timeout=30)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    errors = json.loads(proc.stdout.strip().splitlines()[-1])
    assert errors[0] == {
        "status": 500,
        "message": "Request to /train_model failed with status 500: 'f' raised KeyError: 'k'",
        "detail": "'f' raised KeyError: 'k'",
    }
    assert errors[1]["status"] == 422
    assert errors[1]["detail"] == [{"loc": ["body", "n"], "msg": "bad"}]
    assert '"msg":"bad"' in errors[1]["message"]
    assert errors[2] == {"status": 404, "message": "Request to /train_model failed with status 404"}
    assert errors[3]["message"] == "Request to /tasks/x failed with status 404: Task x not found"


def test_python_sdk_is_importable_when_a_function_is_named_like_a_keyword(tmp_path, monkeypatch):
    """A notebook function `class_` / `import_` (the usual way to dodge a
    keyword) has path "/class_"; the sanitizer stripped the underscore, so
    the client contained `def class(self, ...)` -- a SyntaxError that made
    the whole generated SDK unimportable."""
    schema_path = _write_schema(
        tmp_path,
        {
            "/class_": {"post": {"operationId": "class_"}},
            "/import_": {"post": {"operationId": "import_"}},
            "/pass": {"post": {"operationId": "pass"}},
            "/train": {"post": {"operationId": "train"}},
        },
    )
    output_path = tmp_path / "client.py"

    generate_python_sdk(str(schema_path), str(output_path))
    client_cls = _exec_generated_client(output_path, monkeypatch)

    for method in ("class_", "import_", "pass_", "train"):
        assert callable(getattr(client_cls, method)), method


def test_generate_python_sdk_client_error_includes_the_servers_detail(
    tmp_path, monkeypatch
):
    """requests' HTTPError reports only the status line, hiding the response
    body where the server says which field failed validation or why the
    notebook function raised; the client must surface that detail.
    """

    schema_path = _write_schema(
        tmp_path, {"/train_model": {"post": {"operationId": "train_model"}}},
    )
    output_path = tmp_path / "client.py"
    generate_python_sdk(str(schema_path), str(output_path))
    client_cls = _exec_generated_client(output_path, monkeypatch)

    class FakeHTTPError(Exception):
        pass

    class FakeResponse:
        status_code = 422
        headers = {}
        url = "http://x/train_model"

        def json(self):
            return {"detail": [{"loc": ["body", "epochs"], "msg": "Field required"}]}

        def raise_for_status(self):
            error = FakeHTTPError("422 Client Error: Unprocessable Content")
            error.response = self
            raise error

    client = client_cls("http://x", max_retries=0)

    with pytest.raises(FakeHTTPError) as caught:
        client._request(lambda: FakeResponse())

    assert "422 Client Error" in str(caught.value)
    assert "Field required" in str(caught.value)
    assert "epochs" in str(caught.value)


def test_generated_python_client_explains_how_to_install_missing_requests(tmp_path):
    """On a clean machine the single-file client died with a bare
    ModuleNotFoundError; it now says which package to install."""

    schema_path = _write_schema(
        tmp_path, {"/add": {"post": {"operationId": "add"}}}
    )
    output_path = tmp_path / "client.py"
    generate_python_sdk(str(schema_path), str(output_path))

    script = (
        "import sys, importlib.util\n"
        "sys.modules['requests'] = None  # simulate a machine without requests\n"
        f"spec = importlib.util.spec_from_file_location('client', {str(output_path)!r})\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "try:\n"
        "    spec.loader.exec_module(module)\n"
        "except ImportError as exc:\n"
        "    assert 'pip install requests' in str(exc), exc\n"
        "    print('HINT_OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=str(tmp_path), capture_output=True, text=True, timeout=60,
    )
    assert "HINT_OK" in proc.stdout, proc.stdout + proc.stderr


def test_generated_python_sdk_scopes_task_cleanup_to_one_endpoint_like_the_app(tmp_path):
    """The app's DELETE /tasks/completed and /tasks/failed take ?endpoint= to
    purge one background endpoint's tasks, but the SDK's delete_completed_tasks
    and delete_failed_tasks could not send it, so a caller could only purge
    every endpoint's tasks. Runs the SDK generated from a real compiled app's
    OpenAPI against that app."""
    import subprocess
    import textwrap

    import nbformat

    project_root = Path(__file__).resolve().parent.parent
    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def train_a(n: int) -> int:\n    return n\n"
            "def train_b(n: int) -> int:\n    return n\n"
            "def train_bad_a(n: int) -> int:\n    raise ValueError('x')\n"
            "def train_bad_b(n: int) -> int:\n    raise ValueError('x')\n"
            "def _unused():\n    pass\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = textwrap.dedent(f"""
        import json, sys, types
        sys.path.insert(0, {str(project_root)!r})
        sys.path.insert(0, {str(workdir)!r})
        from backend.compiler import compile_notebook
        compile_notebook({str(notebook_path)!r}, "generated")
        from generated.app import app
        from fastapi.testclient import TestClient
        from backend.exporters.sdk_generator import generate_python_sdk

        with open("openapi.json", "w") as f:
            json.dump(app.openapi(), f)
        generate_python_sdk("openapi.json", "client.py")

        http = TestClient(app, raise_server_exceptions=False)

        class Reply:
            def __init__(self, r):
                self._r = r
                self.status_code = r.status_code
                self.headers = r.headers
                self.text = r.text
            def raise_for_status(self):
                assert self._r.status_code < 400, self._r.text
            def json(self):
                return self._r.json()

        def route(method):
            def call(url, params=None, headers=None, timeout=None, json=None, **kw):
                path = url.split("http://app", 1)[1]
                return Reply(http.request(method, path, params=params, headers=headers, json=json))
            return call

        fake = types.ModuleType("requests")
        if not hasattr(fake, "HTTPError"):
            fake.HTTPError = type("HTTPError", (Exception,), dict())
        fake.get, fake.post, fake.delete = route("GET"), route("POST"), route("DELETE")
        sys.modules["requests"] = fake
        namespace = {{}}
        exec(compile(open("client.py").read(), "client.py", "exec"), namespace)
        client = namespace["NotebookAPIClient"]("http://app", api_key="notebook-to-api-dev-key")

        def endpoints():
            tasks = client.list_tasks()["tasks"]
            return sorted(t["endpoint"] for t in tasks.values())

        for name in ("train_a", "train_b", "train_bad_a", "train_bad_b"):
            http.post("/" + name, json={{"n": 1}}, headers={{"X-API-Key": "notebook-to-api-dev-key"}})
        assert endpoints() == ["/train_a", "/train_b", "/train_bad_a", "/train_bad_b"], endpoints()

        assert client.delete_completed_tasks(endpoint="train_a")["deleted"] == 1
        assert endpoints() == ["/train_b", "/train_bad_a", "/train_bad_b"], endpoints()
        assert client.delete_failed_tasks(endpoint="/train_bad_b")["deleted"] == 1
        assert endpoints() == ["/train_b", "/train_bad_a"], endpoints()
        client.delete_completed_tasks()
        client.delete_failed_tasks()
        assert endpoints() == [], endpoints()
        print("SDK_CLEANUP_SCOPE_OK")
    """)

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir), capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SDK_CLEANUP_SCOPE_OK" in proc.stdout


# --- cancel_task / cancelTask: POST /tasks/{task_id}/cancel (200, 404 unknown, 409 finished) ---


def test_generate_python_sdk_cancel_task_sends_authenticated_post_and_surfaces_errors(
    tmp_path, monkeypatch
):
    schema_path = _write_schema(tmp_path, {"/train_model": {"post": {"operationId": "train_model"}}})
    output_path = tmp_path / "client.py"
    generate_python_sdk(str(schema_path), str(output_path))
    ast.parse(output_path.read_text(encoding="utf-8"))

    calls = []

    class HTTPError(Exception):
        def __init__(self, message, response):
            super().__init__(message)
            self.response = response  # like requests.HTTPError: the client reads response.status_code

    class FakeResponse:
        headers = {}

        def __init__(self, status, payload):
            self.status_code, self._payload = status, payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise HTTPError(f"{self.status_code} {self._payload['detail']}", self)

        def json(self):
            return self._payload

    outcomes = {
        "live": FakeResponse(200, {"task_id": "live", "status": "cancelled"}),
        "nope": FakeResponse(404, {"detail": "Task nope not found"}),
        "done": FakeResponse(409, {"detail": "Task done is already completed and cannot be cancelled"}),
    }

    def fake_post(url, headers=None, timeout=None, params=None):
        calls.append({"url": url, "headers": headers, "timeout": timeout})
        return outcomes[url.rsplit("/", 2)[1]]

    namespace = _exec_python_client_with_fake_requests(output_path, monkeypatch, post=fake_post)
    client = namespace["NotebookAPIClient"]("http://localhost:8000", api_key="secret")

    assert client.cancel_task("live") == {"task_id": "live", "status": "cancelled"}
    with pytest.raises(HTTPError, match="404 Task nope not found"):
        client.cancel_task("nope")
    with pytest.raises(HTTPError, match="409 .*cannot be cancelled"):
        client.cancel_task("done")
    assert [c["url"] for c in calls] == [
        "http://localhost:8000/tasks/live/cancel",
        "http://localhost:8000/tasks/nope/cancel",
        "http://localhost:8000/tasks/done/cancel",
    ]
    assert all(c["headers"] == {"X-API-Key": "secret"} and c["timeout"] for c in calls)


def test_generate_typescript_sdk_cancel_task_is_a_post_to_the_cancel_route():
    """Source-level check that needs no Node: method, path, auth header and timeout."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        client_path = tmp_path / "client.ts"
        generate_typescript_sdk(str(_write_schema(tmp_path, {"/train_model": {"post": {}}})), str(client_path))
        source = client_path.read_text(encoding="utf-8")
    body = source.split("async cancelTask(taskId: string): Promise<any> {", 1)[1].split("\n  }\n", 1)[0]
    assert "`/tasks/${taskId}/cancel`" in body and 'method: "POST"' in body
    assert '"X-API-Key": this.apiKey' in body and "AbortSignal.timeout(this.timeoutMs)" in body


@pytest.mark.skipif(shutil.which("node") is None, reason="requires Node.js to run the generated client")
def test_generate_typescript_sdk_cancel_task_resolves_and_rejects_with_status(tmp_path):
    client_path = tmp_path / "client.ts"
    generate_typescript_sdk(
        str(_write_schema(tmp_path, {"/train_model": {"post": {"operationId": "train_model"}}})), str(client_path)
    )
    runner_path = tmp_path / "run.mjs"
    runner_path.write_text(
        f"""
        const calls = [];
        const replies = {{
          live: [200, {{ task_id: "live", status: "cancelled" }}],
          nope: [404, {{ detail: "Task nope not found" }}],
          done: [409, {{ detail: "already completed" }}],
        }};
        globalThis.fetch = async (url, opts) => {{
          calls.push({{ url, method: opts.method, key: opts.headers["X-API-Key"] }});
          const [status, body] = replies[url.split("/")[4]];
          return {{ ok: status < 400, status, headers: new Headers(), json: async () => body }};
        }};
        const {{ NotebookAPIClient }} = await import({json.dumps(str(client_path))});
        const client = new NotebookAPIClient("http://localhost:8000", {{ apiKey: "secret" }});
        const result = await client.cancelTask("live");
        const errors = [];
        for (const id of ["nope", "done"]) {{
          try {{ await client.cancelTask(id); }} catch (e) {{ errors.push([e.status, e.detail]); }}
        }}
        console.log(JSON.stringify({{ calls, result, errors }}));
        """,
        encoding="utf-8",
    )
    proc = subprocess.run(["node", str(runner_path)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["result"] == {"task_id": "live", "status": "cancelled"}
    assert out["errors"] == [[404, "Task nope not found"], [409, "already completed"]]
    assert [(c["url"], c["method"], c["key"]) for c in out["calls"]] == [
        (f"http://localhost:8000/tasks/{t}/cancel", "POST", "secret") for t in ("live", "nope", "done")
    ]


def test_cancel_task_names_take_priority_over_colliding_notebook_paths(tmp_path):
    schema_path = _write_schema(
        tmp_path, {"/cancel_task": {"post": {"operationId": "cancel_task"}}}
    )
    py, ts = tmp_path / "client.py", tmp_path / "client.ts"
    generate_python_sdk(str(schema_path), str(py))
    generate_typescript_sdk(str(schema_path), str(ts))
    py_source = py.read_text(encoding="utf-8")
    assert "def cancel_task(self, task_id: str) -> dict:" in py_source
    assert py_source.count("def cancel_task(") == 1 and "def cancel_task_2(self, payload" in py_source
    ts_source = ts.read_text(encoding="utf-8")
    assert "async cancelTask(taskId: string): Promise<any> {" in ts_source
    assert ts_source.count("async cancelTask(") == 1


def test_sdk_generation_with_cancel_is_deterministic(tmp_path):
    schema_path = _write_schema(tmp_path, {"/train_model": {"post": {"operationId": "train_model"}}})
    outputs = []
    for run in ("a", "b"):
        py, ts = tmp_path / f"{run}.py", tmp_path / f"{run}.ts"
        generate_python_sdk(str(schema_path), str(py))
        generate_typescript_sdk(str(schema_path), str(ts))
        outputs.append((py.read_text(encoding="utf-8"), ts.read_text(encoding="utf-8")))
    assert outputs[0] == outputs[1]
    for name in ("def get_task(", "def retry_task(", "def redeliver_task_webhook(", "def delete_task("):
        assert name in outputs[0][0]
    for name in ("async getTask(", "async retryTask(", "async deleteTask("):
        assert name in outputs[0][1]


def test_python_sdk_typeddicts_accept_keyword_and_non_identifier_property_names(tmp_path):
    import ast
    import json
    from backend.exporters.sdk_generator import generate_python_sdk

    spec = {"openapi": "3.0.0", "info": {"title": "T", "version": "1"}, "paths": {"/predict": {"post": {
        "operationId": "predict",
        "requestBody": {"content": {"application/json": {"schema": {
            "type": "object", "required": ["x", "class"],
            "properties": {"x": {"type": "number"}, "class": {"type": "string"}, "my-key": {"type": "integer"}}}}}},
        "responses": {"200": {"description": "ok"}}}}}}
    (tmp_path / "openapi.json").write_text(json.dumps(spec))
    out = tmp_path / "client.py"
    generate_python_sdk(str(tmp_path / "openapi.json"), str(out))
    source = out.read_text()
    ast.parse(source)
    assert "'class': 'str'" in source and "'my-key': 'int'" in source


def test_typescript_sdk_quotes_property_names_that_are_not_identifiers(tmp_path):
    import json
    from backend.exporters.sdk_generator import generate_typescript_sdk

    spec = {"openapi": "3.0.0", "info": {"title": "T", "version": "1"}, "paths": {"/p": {"post": {
        "operationId": "p",
        "requestBody": {"content": {"application/json": {"schema": {
            "type": "object", "properties": {"2x": {"type": "string"}, "my-key": {"type": "integer"}, "ok": {"type": "string"}}}}}},
        "responses": {"200": {"description": "ok"}}}}}}
    (tmp_path / "openapi.json").write_text(json.dumps(spec))
    out = tmp_path / "client.ts"
    generate_typescript_sdk(str(tmp_path / "openapi.json"), str(out))
    source = out.read_text()
    assert '  "2x"?: string;' in source and '  "my-key"?: number;' in source and "  ok?: string;" in source


def test_python_sdk_signatures_have_no_implicit_optional_defaults(tmp_path):
    import ast
    import json
    from backend.exporters.async_python_sdk import generate_python_async_sdk
    from backend.exporters.sdk_generator import generate_python_sdk

    spec = {"openapi": "3.0.0", "info": {"title": "T", "version": "1"}, "paths": {"/f": {"post": {
        "operationId": "f", "requestBody": {"required": False, "content": {"application/json": {"schema": {
            "type": "object", "properties": {"a": {"type": "string"}}}}}},
        "responses": {"200": {"description": "ok"}}}}}}
    (tmp_path / "openapi.json").write_text(json.dumps(spec))
    generate_python_sdk(str(tmp_path / "openapi.json"), str(tmp_path / "s.py"))
    generate_python_async_sdk(str(tmp_path / "openapi.json"), str(tmp_path / "a.py"))
    for name in ("s.py", "a.py"):
        tree = ast.parse((tmp_path / name).read_text())
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            positional = node.args.args
            defaults = [None] * (len(positional) - len(node.args.defaults)) + list(node.args.defaults)
            for arg, default in zip(positional, defaults):
                if isinstance(default, ast.Constant) and default.value is None and arg.annotation is not None:
                    assert "Optional" in ast.unparse(arg.annotation) or "None" in ast.unparse(arg.annotation), (
                        name, node.name, arg.arg)
