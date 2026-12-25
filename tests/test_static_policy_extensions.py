"""The compile-time openapi.json carries the same x-notebook-to-api-* policy keys (timeout, cache, rate limit,
category, sunset) the running app publishes, so SDKs generated before deployment wait and cache like served ones."""
import json

from backend.exporters.sdk_generator import generate_python_sdk, generate_typescript_sdk
from tests.live_service import serving

POLICIES = ("# notebook-to-api: cache 60\ndef cached(n: int) -> int:\n    return n\n",
            "# notebook-to-api: timeout 300\n# notebook-to-api: background\ndef long_job(n: int) -> int:\n    return n\n",
            "# notebook-to-api: rate-limit 5\ndef limited(n: int) -> int:\n    return n\n",
            "# notebook-to-api: tag Reports\ndef report(n: int) -> int:\n    return n\n")


def _policy_keys(document):
    return {path: {k: v for k, v in item["post"].items() if k.startswith("x-notebook-to-api-")
                   and k not in ("x-notebook-to-api-result-schema", "x-notebook-to-api-async", "x-notebook-to-api-return-type")}
            for path, item in document["paths"].items() if "post" in item}


def test_static_policy_keys_equal_the_served_ones_and_sdks_match(tmp_path):
    with serving(tmp_path, *POLICIES) as (_url, served_path):
        static_path = tmp_path / "livesvc" / "openapi.json"
        static, served = json.loads(static_path.read_text()), json.loads(open(served_path).read())
        keys = _policy_keys(static)
        assert keys == {path: value for path, value in _policy_keys(served).items() if path in keys}
        assert keys["/cached"]["x-notebook-to-api-cache-ttl-seconds"] == 60
        assert keys["/long_job"]["x-notebook-to-api-timeout-seconds"] == 300
        assert keys["/limited"]["x-notebook-to-api-rate-limit-per-minute"] == 5
        assert keys["/report"]["x-notebook-to-api-category"] == "Reports"

        outputs = {}
        for label, source in (("static", static_path), ("served", served_path)):
            generate_python_sdk(str(source), str(tmp_path / f"{label}.py"))
            generate_typescript_sdk(str(source), str(tmp_path / f"{label}.ts"))
            outputs[label] = ((tmp_path / f"{label}.py").read_text(), (tmp_path / f"{label}.ts").read_text())
    python_sdk, typescript_sdk = outputs["static"]
    assert "no_cache" in python_sdk and "305.0" in python_sdk
    result_method = typescript_sdk[typescript_sdk.index("async long_job_result("):]
    result_method = result_method[:result_method.index("\n  }\n")]
    assert "timeoutMs: 305000" in result_method
    # The served app also publishes its admin routes and generated summaries; every policy-driven line is the same.
    def policy_lines(sdk):
        admin = ("tasks_cleanup", "tasks_reset", "deprecations_reset", "ENDPOINT_METHODS")
        return [line for line in sdk.splitlines() if not any(name in line for name in admin) and "'" not in line.lstrip()[:1]
                and (line.lstrip().startswith(("def ", "async ")) or "wait_for_task(" in line or "waitForTask(" in line
                     or "no_cache" in line or "timeoutMs:" in line)]
    for static_sdk, served_sdk in zip(outputs["static"], outputs["served"]):
        assert policy_lines(static_sdk) == policy_lines(served_sdk)
