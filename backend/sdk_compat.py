"""One verdict on whether the OpenAPI contract, the three generated SDKs and the running service agree.

Each component gets exactly one status:
  verified          it ran against the service and every endpoint it could call answered as documented
  contract_mismatch it ran and something disagrees with the contract (route, key, schema, body)
  endpoint_failure  every endpoint failed on the sample input, so nothing could be concluded (never a pass)
  unsupported       it could not be run here (for example no Node for the TypeScript client)
"""
import os
import shutil
import tempfile

COMPONENTS = ("openapi_http", "python", "python-async", "typescript")


def classify(report):
    """Status of one LiveReport."""
    findings = list(report)
    if report.verified and not findings:
        return "verified"
    if not report.verified and report.unverified and all(f.startswith("no endpoint could be verified") for f in findings):
        return "endpoint_failure"
    return "contract_mismatch" if findings else "endpoint_failure"


def check_sdk_compatibility(openapi_path, base_url, api_key=None, include_http=True):
    from backend.exporters.async_python_sdk import generate_python_async_sdk
    from backend.exporters.openapi_contract import check_live_behaviour
    from backend.exporters.sdk_conformance import check_python_async_sdk_live, check_python_sdk_live, check_typescript_sdk_live
    from backend.exporters.sdk_generator import generate_python_sdk, generate_typescript_sdk

    results = []

    def record(component, report):
        results.append({"component": component, "status": classify(report), "summary": report.summary(), "findings": list(report),
                        "unverified": len(report.unverified)})

    if include_http:  # release-check has already driven the endpoints directly (its live_contract stage)
        record("openapi_http", check_live_behaviour(openapi_path, base_url, api_key))
    with tempfile.TemporaryDirectory(prefix="n2a-sdk-compat-") as scratch:
        for component, generate, name, check in (
            ("python", generate_python_sdk, "python_client.py", check_python_sdk_live),
            ("python-async", generate_python_async_sdk, "python_async_client.py", check_python_async_sdk_live),
            ("typescript", generate_typescript_sdk, "typescript_client.ts", check_typescript_sdk_live),
        ):
            if component == "typescript" and not shutil.which("node"):
                results.append({"component": component, "status": "unsupported", "summary": "not run",
                                "findings": ["node is not installed, so the TypeScript client cannot be driven live"]})
                continue
            path = os.path.join(scratch, name)
            import contextlib
            import io

            with contextlib.redirect_stdout(io.StringIO()):
                generate(openapi_path, path)
            record(component, check(openapi_path, path, base_url, api_key))
    failing = [r for r in results if r["status"] in ("contract_mismatch", "endpoint_failure")]
    if failing:
        overall = "failed"
    elif all(r["status"] == "verified" for r in results):
        overall = "verified"
    else:
        overall = "partial"
    return {"overall": overall, "components": results}
