"""The constant-return placeholder engines that only a pipeline class and package re-exports referenced are gone."""
import importlib
from pathlib import Path

import pytest
pytestmark = pytest.mark.invariant  # repository contract: run by the CI invariants job and scripts/preflight.py

ROOT = Path(__file__).resolve().parent.parent
REMOVED = [
    "backend.analyzer.call_graph_engine", "backend.analyzer.compiler_optimization_pipeline",
    "backend.analyzer.data_flow_analysis_engine", "backend.analyzer.incremental_compilation_engine",
    "backend.analyzer.intermediate_representation_engine", "backend.analyzer.program_dependence_graph_engine",
    "backend.analyzer.semantic_ast_engine", "backend.analyzer.semantic_code_transformation_engine",
    "backend.analyzer.static_single_assignment_engine", "backend.analyzer.symbol_resolution_engine",
    "backend.analyzer.type_inference_engine", "backend.cloud.infrastructure_fault_recovery_engine",
    "backend.generator.deployment_target", "backend.generator.failure_pattern_detection",
    "backend.generator.health_check", "backend.generator.metrics_definition",
    "backend.generator.reliability_forecasting", "backend.project.project_cicd_pipeline_engine",
    "backend.project.project_security_compliance_engine", "backend.runtime.runtime_middleware_pipeline",
    "backend.runtime.runtime_plugin_system",
]
METHODS = ["build_call_graph", "build_optimization_pipeline", "analyze_data_flow", "plan_incremental_compilation",
           "generate_intermediate_representation", "build_program_dependence_graph", "build_semantic_ast",
           "generate_transformation_plan", "build_ssa", "resolve_symbols", "infer_types", "generate_deployment_targets",
           "generate_health_check", "generate_metrics_definitions", "create_plugin_registry",
           "create_middleware_pipeline", "analyze_project_security", "recover_infrastructure_component",
           "create_project_pipeline"]


@pytest.mark.parametrize("module", REMOVED)
def test_the_placeholder_module_is_gone(module):
    assert not (ROOT / (module.replace(".", "/") + ".py")).exists()
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(module)


def test_the_baseline_only_lists_what_still_has_real_callers():
    listed = [line.strip() for line in (ROOT / "tests" / "constant_return_modules_baseline.txt").read_text().splitlines()
              if line.strip() and not line.startswith("#")]
    assert listed == ["backend.generator.distributed_tracing"]
    callers = [p for p in (ROOT / "backend" / "observability").glob("*.py") if "distributed_tracing" in p.read_text()]
    assert callers, "a baseline entry without a production caller should be deleted, not listed"


def test_the_pipeline_class_no_longer_exposes_the_placeholder_methods():
    from backend.generator.pipeline_schema_generator import PipelineSchemaGenerator

    assert not [name for name in METHODS if hasattr(PipelineSchemaGenerator, name)]
    generator = PipelineSchemaGenerator()
    assert not [a for a in vars(generator) if a.endswith("_engine") and any(
        k in a for k in ("call_graph", "semantic_ast", "health_check", "symbol_resolution", "type_inference"))]


def test_the_packages_and_lazy_exports_still_import_without_the_removed_names():
    import backend.analyzer, backend.cloud, backend.generator, backend.project, backend.runtime  # noqa: F401,E401

    for name in backend.generator._EXPORTS:
        getattr(backend.generator, name)
    for package in (backend.analyzer, backend.cloud, backend.project, backend.runtime):
        for name in ("SemanticASTEngine", "RuntimePluginSystem", "ProjectCICDPipelineEngine", "InfrastructureFaultRecoveryEngine"):
            assert not hasattr(package, name)


def test_the_constant_return_invariant_runs_in_the_ci_invariants_job():
    assert "pytest.mark.invariant" in (ROOT / "tests" / "test_no_constant_return_modules.py").read_text()
    assert "-m invariant" in (ROOT / ".github" / "workflows" / "tests.yml").read_text()
