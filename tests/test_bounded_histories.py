"""Plugin, AI and pipeline analytics and execution histories keep only their newest entries."""
import threading

import pytest

from backend.ai.inference_analytics import InferenceAnalyticsService
from backend.pipeline.checkpoint_manager import CheckpointRecoveryManager
from backend.pipeline.etl_engine import ETLWorkflowEngine
from backend.pipeline.pipeline_analytics import PipelineAnalyticsService
from backend.pipeline.transformation_engine import (
    DataTransformationEngine,
    UnknownTransformationResultError,
)
from backend.plugins.plugin_analytics import PluginAnalyticsService
from backend.plugins.plugin_config import ConfigField, PluginConfigurationManager
from backend.retention import BoundedHistory

ROWS = [{"id": 1, "amount": 5}, {"id": 2, "amount": 7}]


def test_bounded_history_evicts_oldest_first_and_cleans_its_index(monkeypatch):
    monkeypatch.setenv("TEST_HISTORY_MAX", "3")
    history = BoundedHistory("TEST_HISTORY_MAX", key=lambda item: item["id"])

    for index in range(5):
        history.append({"id": index})

    assert [item["id"] for item in history] == [2, 3, 4]
    assert [item["id"] for item in reversed(history)] == [4, 3, 2]
    assert history.get(0) is None and history.get(4) == {"id": 4}
    assert len(history._index) == 3
    assert history.status() == {"retained": 3, "limit": 3, "evicted": 2}


ANALYTICS = [
    pytest.param("NOTEBOOK_API_PLUGIN_ANALYTICS_MAX", lambda: PluginAnalyticsService(),
                 lambda service, i: service.record("csv-exporter", "execution", float(i)), id="plugin"),
    pytest.param("NOTEBOOK_API_INFERENCE_ANALYTICS_MAX", lambda: InferenceAnalyticsService(),
                 lambda service, i: service.record("gpt", "success", float(i)), id="inference"),
    pytest.param("NOTEBOOK_API_PIPELINE_ANALYTICS_MAX", lambda: PipelineAnalyticsService(),
                 lambda service, i: service.record("orders-etl", "success", float(i)), id="pipeline"),
]


@pytest.mark.parametrize("env, make, record", ANALYTICS)
def test_analytics_records_are_capped_and_keep_the_newest(monkeypatch, env, make, record):
    monkeypatch.setenv(env, "50")
    service = make()

    for index in range(200):
        record(service, index)

    records = service.list_records()
    assert len(records) == 50
    assert service.retention_status() == {"retained": 50, "limit": 50, "evicted": 150}
    assert len(service.recent(limit=5)) == 5
    assert service.summary()  # summaries still work over the retained window
    assert service.export(format="csv")


@pytest.mark.parametrize("env, make, record", ANALYTICS)
def test_concurrent_analytics_writes_respect_the_cap(monkeypatch, env, make, record):
    monkeypatch.setenv(env, "100")
    service = make()

    def write():
        for index in range(250):
            record(service, index)

    threads = [threading.Thread(target=write) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert service.retention_status() == {"retained": 100, "limit": 100, "evicted": 900}


def test_transformation_history_is_capped_and_evicted_results_are_unknown(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_TRANSFORMATION_HISTORY_MAX", "3")
    engine = DataTransformationEngine()

    results = [engine.transform(ROWS, []) for _ in range(5)]

    assert [result.result_id for result in engine.history()] == [r.result_id for r in reversed(results[2:])]
    assert engine.get_result(results[4].result_id) is results[4]
    with pytest.raises(UnknownTransformationResultError):
        engine.get_result(results[0].result_id)
    assert len(engine._history._index) == 3


def test_etl_execution_history_is_capped(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_ETL_EXECUTION_HISTORY_MAX", "4")
    engine = ETLWorkflowEngine()
    engine.register_workflow("orders-etl", "orders-db", [], "warehouse.orders")

    for _ in range(10):
        engine.execute("orders-etl", ROWS)

    assert len(engine.list_executions()) == 4
    assert len(engine.list_executions("orders-etl")) == 4


def test_recovery_history_is_capped_but_checkpoints_are_kept(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_CHECKPOINT_RECOVERY_HISTORY_MAX", "2")
    manager = CheckpointRecoveryManager()
    checkpoint = manager.create_checkpoint("run-1", "orders-etl", ROWS, "transform")

    for _ in range(6):
        manager.restore(checkpoint.checkpoint_id)

    assert len(manager.list_recoveries()) == 2
    # The checkpoint a resume depends on is never evicted by the history bound.
    assert manager.get(checkpoint.checkpoint_id) is checkpoint
    assert manager.restore(checkpoint.checkpoint_id).status == "restored"


def test_plugin_config_history_is_capped_and_versions_keep_counting(monkeypatch):
    monkeypatch.setenv("NOTEBOOK_API_PLUGIN_CONFIG_HISTORY_MAX", "3")
    manager = PluginConfigurationManager()
    manager.register_schema("csv-exporter", [ConfigField(name="max_rows", type="integer", required=True)])

    for rows in range(1, 8):
        latest = manager.save("csv-exporter", {"max_rows": rows})

    history = manager.get_history("csv-exporter")
    assert [config.version for config in history] == [5, 6, 7]
    assert latest.version == 7
    assert manager.load("csv-exporter").values == {"max_rows": 7}


def test_finished_pipeline_runs_are_bounded_and_queued_runs_are_kept(monkeypatch):
    from backend.pipeline.pipeline_executor import PipelineExecutionEngine

    monkeypatch.setenv("NOTEBOOK_API_PIPELINE_RUNS_MAX", "50")
    engine = PipelineExecutionEngine()
    waiting = engine.submit("wf", [{"a": 1}])  # stays queued
    for _ in range(300):
        engine.cancel(engine.submit("wf", [{"a": 1}]).run_id)
    runs = engine.list_runs()
    assert len(runs) <= 51
    assert waiting.run_id in {run.run_id for run in runs}


def test_finished_inference_batches_are_bounded(monkeypatch):
    from backend.ai.batch_inference import BatchInferenceEngine

    monkeypatch.setenv("NOTEBOOK_API_BATCH_INFERENCE_MAX", "20")
    engine = BatchInferenceEngine()
    waiting = engine.submit("model", [{"x": 1}])
    for _ in range(100):
        engine.cancel(engine.submit("model", [{"x": 1}]).request.batch_id)
    assert len(engine._batches) <= 21
    assert waiting.request.batch_id in engine._batches


def test_validation_reports_are_bounded(monkeypatch):
    from backend.pipeline.data_validation import DataValidationEngine, UnknownValidationReportError

    monkeypatch.setenv("NOTEBOOK_API_VALIDATION_REPORTS_MAX", "10")
    engine = DataValidationEngine()
    reports = [engine.validate([{"a": 1}], []) for _ in range(40)]
    assert engine.report(reports[-1].report_id) == reports[-1]
    with pytest.raises(UnknownValidationReportError):
        engine.report(reports[0].report_id)


def test_stopped_profiler_sessions_are_bounded_and_running_ones_kept(monkeypatch):
    from backend.performance.profiler import PerformanceProfiler

    monkeypatch.setenv("NOTEBOOK_API_PROFILER_SESSIONS_MAX", "10")
    profiler = PerformanceProfiler()
    running = profiler.start("long")
    for i in range(50):
        profiler.stop(profiler.start(f"s{i}").session_id)
    assert len(profiler._sessions) <= 11
    assert running.session_id in profiler._sessions
    assert len(profiler._clocks) == 1  # only the running session keeps its start clock
