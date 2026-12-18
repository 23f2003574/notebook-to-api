"""The asynchronous Python SDK client, derived from the synchronous one.

The async client is not a second hand-written copy of every endpoint: it is the text of the synchronous client that
generate_python_sdk produces, transformed mechanically -- the same TypedDicts, methods, retries, deprecation handling and
error details, with `requests` calls replaced by awaited `httpx.AsyncClient` calls and `time.sleep` by `asyncio.sleep`.
A change to the endpoint generation therefore reaches both clients."""
import contextlib
import io
import os
import re
import tempfile

_REQUESTS_IMPORT = (
    "try:\n    import requests\nexcept ImportError as _import_error:\n"
    "    raise ImportError(\"This generated client needs the 'requests' package: pip install requests\") from _import_error\n"
)
_HTTPX_IMPORT = (
    "import asyncio\n"
    "try:\n    import httpx\nexcept ImportError as _import_error:\n"
    "    raise ImportError(\"This generated async client needs the 'httpx' package: pip install httpx\") from _import_error\n"
)
_SHIM = '''

class _AsyncHTTP:
    """requests-style verbs (`await http.get(url, headers=..., timeout=...)`) over one shared httpx.AsyncClient, created
    on first use so the client can be constructed outside a running event loop."""

    def __init__(self):
        self._client = None

    def _session(self):
        if self._client is None:
            self._client = httpx.AsyncClient()
        return self._client

    async def request(self, method, url, **kwargs):
        return await self._session().request(method, url, **kwargs)

    async def get(self, url, **kwargs):
        return await self.request("GET", url, **kwargs)

    async def post(self, url, **kwargs):
        return await self.request("POST", url, **kwargs)

    async def put(self, url, **kwargs):
        return await self.request("PUT", url, **kwargs)

    async def delete(self, url, **kwargs):
        return await self.request("DELETE", url, **kwargs)

    async def patch(self, url, **kwargs):
        return await self.request("PATCH", url, **kwargs)

    async def aclose(self):
        if self._client is not None:
            client, self._client = self._client, None
            await client.aclose()

'''
_LIFECYCLE = '''
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        await self.aclose()

    async def aclose(self):
        """Close the underlying connection pool; the client may be used again afterwards (a new pool is opened)."""
        await self._http.aclose()
'''


def to_async_source(sync_source: str) -> str:
    if _REQUESTS_IMPORT not in sync_source or "class NotebookAPIClient:" not in sync_source:
        raise ValueError("not a generated synchronous client: cannot derive the async client from it")
    source = sync_source.replace(_REQUESTS_IMPORT, _HTTPX_IMPORT, 1)
    source = source.replace("class EndpointRemovedError(requests.HTTPError):",
                            "class EndpointRemovedError(httpx.HTTPError):", 1)
    head, _, body = source.partition("class NotebookAPIClient:")
    body = "class AsyncNotebookAPIClient:" + body
    method_names = re.findall(r"^    def ([^\W\d]\w*)\(", body, re.M)
    awaited = [n for n in method_names if not n.startswith("_")] + ["_request"]
    # An endpoint method may itself start with "_" (a path like /9a becomes `_9a`): the generated
    # ENDPOINT_METHODS table names every one of them, so they are awaited like the rest.
    table = re.search(r"^    ENDPOINT_METHODS = (\{.*\})$", body, re.M)
    if table:
        import ast
        awaited += [n for n in ast.literal_eval(table.group(1)).values() if n in method_names and n not in awaited]
    for name in awaited:
        body = re.sub(rf"^    def {name}\(", f"    async def {name}(", body, flags=re.M)
        body = re.sub(rf"(?<!await )self\.{name}\(", f"await self.{name}(", body)
    body = body.replace("        self.backoff_factor = backoff_factor\n",
                        "        self.backoff_factor = backoff_factor\n        self._http = _AsyncHTTP()\n", 1)
    # lifecycle methods go right after __init__ (before the first helper)
    body = body.replace("    def _retry_delay(", _LIFECYCLE.lstrip("\n") + "\n    def _retry_delay(", 1)
    body = re.sub(r"lambda: requests\.(get|post|put|delete|patch)\(", r"lambda: self._http.\1(", body)
    body = re.sub(r"(?<!lambda: )\brequests\.(get|post|put|delete|patch)\(", r"await self._http.\1(", body)
    body = body.replace("time.sleep(", "await asyncio.sleep(")
    if "response = request_fn()" not in body:
        raise ValueError("the synchronous client's _request has an unexpected shape")
    body = body.replace("response = request_fn()", "response = await request_fn()")
    # the docstring/comment mentions of requests stay readable; no executable `requests.` reference may remain
    code_lines = [line for line in body.splitlines() if not line.lstrip().startswith(("#", '"""')) and "requests." in line
                  and "`" not in line]
    if code_lines:
        raise ValueError("the async client still references requests: " + code_lines[0].strip())
    head = head.replace("\n\nclass EndpointRemovedError", _SHIM + "\nclass EndpointRemovedError", 1) if "class EndpointRemovedError" in head else head + _SHIM
    return head + body


def generate_python_async_sdk(openapi_path: str = "generated/openapi.json",
                              output_path: str = "generated/sdk/python_async_client.py"):
    """Write the async client for `openapi_path` to `output_path`."""
    from backend.exporters.sdk_generator import generate_python_sdk

    with tempfile.TemporaryDirectory() as scratch:
        sync_path = os.path.join(scratch, "client.py")
        with contextlib.redirect_stdout(io.StringIO()):  # its "generated at <scratch path>" line is not ours to print
            generate_python_sdk(openapi_path, sync_path)
        with open(sync_path, encoding="utf-8") as f:
            source = f.read()
    code = to_async_source(source)
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(code)
    print(f"Python async SDK generated at {output_path}")
    return output_path
