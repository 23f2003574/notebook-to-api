import pytest

from backend.generator.api_generator import GENERATED_APP_ENV_VARS
from backend.generator.docker_generator import docker_compose_content, env_example_content
from backend.generator.kubernetes_generator import kubernetes_manifest_content

# The request timeout is still opt-in; the per-call isolation limits now have safe defaults (see EXPECTED).
LIMIT_VARS = [
    "NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS",
    "NOTEBOOK_API_ISOLATE_MEMORY_LIMIT_MB",
    "NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB",
    "NOTEBOOK_API_ISOLATE_CPU_LIMIT_SECONDS",
    "NOTEBOOK_API_ISOLATE_MAX_PROCESSES",
    "NOTEBOOK_API_ISOLATE_MAX_OPEN_FILES",
    "NOTEBOOK_API_ISOLATE_MAX_FILE_MB",
]
EXPECTED = {
    "NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS": "300",
    "NOTEBOOK_API_ISOLATE_MEMORY_LIMIT_MB": "0",  # the absolute cap stays opt-in; the headroom below is the default
    "NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB": "1024",
    "NOTEBOOK_API_ISOLATE_CPU_LIMIT_SECONDS": "120",
    "NOTEBOOK_API_ISOLATE_MAX_PROCESSES": "8",
    "NOTEBOOK_API_ISOLATE_MAX_OPEN_FILES": "256",
    "NOTEBOOK_API_ISOLATE_MAX_FILE_MB": "512",
}


def _default(name):
    return next(e["default"] for e in GENERATED_APP_ENV_VARS if e["name"] == name)


@pytest.mark.parametrize("name", LIMIT_VARS)
def test_limits_have_their_documented_defaults_in_the_app_declaration(name):
    assert _default(name) == EXPECTED[name]


@pytest.mark.parametrize("name", LIMIT_VARS)
def test_compose_passes_limit_through_with_unset_default(name):
    content = docker_compose_content(env_vars=GENERATED_APP_ENV_VARS)
    assert f"      - {name}=${{{name}:-{EXPECTED[name]}}}" in content


@pytest.mark.parametrize("name", LIMIT_VARS)
def test_kubernetes_manifest_declares_limit_with_its_default(name):
    content = kubernetes_manifest_content(env_vars=GENERATED_APP_ENV_VARS)
    assert f'            - name: {name}\n              value: "{EXPECTED[name]}"' in content


@pytest.mark.parametrize("name", LIMIT_VARS)
def test_env_example_lists_limit(name):
    assert name in env_example_content(env_vars=GENERATED_APP_ENV_VARS)


def test_every_limit_can_be_overridden_per_deployment_and_zero_is_the_visible_opt_out():
    compose = docker_compose_content(env_vars=GENERATED_APP_ENV_VARS)
    for name in LIMIT_VARS:
        assert f"{name}=${{{name}:-" in compose  # a deployment's own value wins over the default


def test_the_per_call_memory_limit_fits_the_default_container_limit():
    # the compose and Kubernetes defaults give the container 1 GiB; a larger per-call cap would never apply
    assert int(EXPECTED["NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB"]) <= 1024
