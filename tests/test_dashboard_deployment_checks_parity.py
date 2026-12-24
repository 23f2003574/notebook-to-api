"""The dashboard's deployment checks run the checks `notebook-to-api validate-project` runs, so the two agree: an app
whose openapi.json no longer matches the schema it serves fails in both, and a clean app fails in neither."""
import json
import os
import subprocess
import sys

from backend.project_validation import validate_project
from tests.test_dashboard_operational_contract import _compile, client  # noqa: F401 (fixture)
import backend.routes.upload as upload


def _cli(app_dir):
    run = subprocess.run([sys.executable, "-m", "backend.cli", "validate-project", "--app-dir", app_dir, "--json"],
                         capture_output=True, text=True, timeout=600)
    return json.loads(run.stdout)["status"]


def test_the_dashboard_and_validate_project_agree(client):  # noqa: F811
    assert _compile(client, "parity.ipynb").status_code == 200
    root = upload._generated_root("parity.ipynb")
    clean = client.get("/api/deployment-checks", params={"notebook": "parity.ipynb"}).json()
    assert clean["project"]["status"] != "failed", clean["project"]
    assert clean["status"] != "failed" and _cli(root) != "failed"
    assert any(c["check"] == "api-contract" and c["status"] == "pass" for c in clean["project"]["checks"])

    path = os.path.join(root, "openapi.json")
    doc = json.load(open(path))
    doc["paths"]["/f"]["post"]["requestBody"]["content"]["application/json"]["schema"] = {
        "type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}
    json.dump(doc, open(path, "w"))
    drifted = client.get("/api/deployment-checks", params={"notebook": "parity.ipynb"}).json()
    failing = [c["check"] for c in drifted["project"]["checks"] if c["status"] == "fail"]
    assert drifted["status"] == "failed" and "api-contract" in failing, drifted["project"]
    assert _cli(root) == "failed"
    assert [c["check"] for c in validate_project(root) if c["status"] == "fail"] == failing
