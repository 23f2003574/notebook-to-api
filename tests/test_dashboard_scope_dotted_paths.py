import pytest

from backend.dashboard import required_scope, scope_allows


@pytest.mark.parametrize("path", [
    "/plugins/acme.tools", "/security/secrets/db.password", "/gateway/routes/v1.0", "/cluster/workers/w.1",
])
def test_dotted_resource_names_outside_api_need_admin(path):
    assert required_scope("GET", path) == "admin"
    assert not scope_allows("read", "GET", path)
    assert not scope_allows("compile", "GET", path)


@pytest.mark.parametrize("path", ["/", "/docs", "/openapi.json", "/favicon.ico", "/assets/app.js", "/vite.svg"])
def test_real_frontend_assets_stay_public(path):
    assert scope_allows("read", "GET", path)
