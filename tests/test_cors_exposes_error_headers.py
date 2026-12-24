"""A browser can read the failure diagnostics the generated TypeScript client exposes: the running app lists them
in Access-Control-Expose-Headers for an allowed origin, next to the headers it already exposed."""
import json
import urllib.error
import urllib.request

from tests.live_service import KEY, serving

ORIGIN = "https://dashboard.example"
DIAGNOSTICS = {"x-error-type", "x-error-location", "x-error-category", "x-request-id"}


def _post(url, path, origin):
    request = urllib.request.Request(f"{url}{path}", data=json.dumps({"n": 0}).encode(), method="POST",
                                     headers={"X-API-Key": KEY, "Content-Type": "application/json", "Origin": origin})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, response.headers
    except urllib.error.HTTPError as err:
        return err.code, err.headers


def test_an_allowed_origin_may_read_the_error_headers(tmp_path):
    with serving(tmp_path, "def div(n: int) -> float:\n    return 1 / n\n", NOTEBOOK_API_ALLOWED_ORIGINS=ORIGIN,
                 NOTEBOOK_API_ISOLATE_DROP_PRIVILEGES="0") as (url, _):
        status, headers = _post(url, "/div", ORIGIN)
        _, other = _post(url, "/div", "https://elsewhere.example")
    exposed = {h.strip().lower() for h in (headers.get("Access-Control-Expose-Headers") or "").split(",")}
    assert status == 500 and headers.get("Access-Control-Allow-Origin") == ORIGIN
    assert DIAGNOSTICS <= exposed and {"x-ratelimit-limit", "retry-after"} <= exposed  # earlier ones still listed
    assert headers.get("X-Error-Type") == "ZeroDivisionError"
    assert other.get("Access-Control-Allow-Origin") is None  # origins are still restricted
