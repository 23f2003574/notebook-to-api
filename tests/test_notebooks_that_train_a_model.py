"""What a notebook that trains a model needs beyond plain functions: joblib workers (`n_jobs`) that know its own classes, a
model using OpenMP that still answers in the warm worker, and limits and costs that say what to change."""
import decimal
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import types

import pytest

from backend import cli
from backend.compiler import write_runtime_module
from backend.runtime import isolated_execution as ie

OWN_CLASS = "class Encoder:\n    factor = 3\n\n    def scale(self, x):\n        return x * self.factor"


def _load(tmp_path, cells, name):
    write_runtime_module(cells, str(tmp_path / name))
    spec = importlib.util.spec_from_file_location(name, tmp_path / name / "runtime" / "notebook_module.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules[name]
    return module


@pytest.mark.parametrize("pickler", ["cloudpickle", "joblib.externals.cloudpickle"])
def test_a_notebook_using_joblib_workers_registers_its_own_classes_by_value(tmp_path, monkeypatch, pickler):
    """The workers cannot import the compiled notebook, so `n_jobs=-1` with a notebook class broke the whole app. joblib
    1.6 uses the cloudpickle package, earlier versions their own copy."""
    registered = []
    for name in ("cloudpickle", "joblib", "joblib.externals", "joblib.externals.cloudpickle"):
        monkeypatch.setitem(sys.modules, name, None)  # not installed
    parts = pickler.split(".")
    for depth in range(1, len(parts)):
        package = types.ModuleType(".".join(parts[:depth]))
        package.__path__ = []
        monkeypatch.setitem(sys.modules, package.__name__, package)
    fake = types.ModuleType(pickler)
    fake.register_pickle_by_value = lambda module: registered.append(module.__name__)
    monkeypatch.setitem(sys.modules, pickler, fake)

    _load(tmp_path, [OWN_CLASS, "SEARCH = dict(n_jobs=-1)"], "nb_with_workers")
    assert registered == ["nb_with_workers"]
    _load(tmp_path, [OWN_CLASS], "nb_without_workers")
    assert registered == ["nb_with_workers"]


def test_joblib_workers_really_run_a_notebooks_own_class(tmp_path, monkeypatch):
    monkeypatch.setenv("KMP_INIT_AT_FORK", "FALSE")  # joblib sets it on import; this way it is put back
    pytest.importorskip("joblib")
    module = _load(tmp_path, ["from joblib import Parallel, delayed", OWN_CLASS,
                              "RESULT = Parallel(n_jobs=2)(delayed(Encoder().scale)(i) for i in range(4))"], "nb_real_workers")
    assert module.RESULT == [0, 3, 6, 9]


TEAM = """
int team(void) {
    int n = 0;
    #pragma omp parallel num_threads(4) reduction(+:n)
    n += 1;
    return n;
}
"""


@pytest.fixture(scope="module")
def openmp_library():
    compiler = shutil.which("gcc")
    if not compiler or not sys.platform.startswith("linux"):
        pytest.skip("needs gcc on Linux")
    folder = tempfile.mkdtemp(prefix="omp-")
    source, library = os.path.join(folder, "team.c"), os.path.join(folder, "team.so")
    with open(source, "w") as handle:
        handle.write(TEAM)
    built = subprocess.run([compiler, "-shared", "-fPIC", "-fopenmp", source, "-o", library], capture_output=True, text=True)
    if built.returncode:
        pytest.skip(f"gcc cannot build OpenMP code here: {built.stderr[-200:]}")
    os.chmod(folder, 0o755)
    yield library
    shutil.rmtree(folder, ignore_errors=True)


@pytest.mark.parametrize("signal_mode", ["filter", "1"])
def test_a_model_trained_with_openmp_answers_in_the_warm_worker(monkeypatch, openmp_library, signal_mode):
    """GNU OpenMP cannot be used again in a process forked from the thread that used it: a call of a model the worker had
    trained (XGBoost, scikit-learn's histogram models) hung until its time limit."""
    monkeypatch.setenv("NOTEBOOK_API_ISOLATE_SIGNAL_ISOLATION", signal_mode)
    state = {}

    def setup():
        import ctypes

        state["team"] = ctypes.CDLL(openmp_library).team
        state["trained_with"] = state["team"]()
        decimal.getcontext().prec = 7

    def resolve(spec):
        return lambda: [state["trained_with"], state["team"](), decimal.getcontext().prec,
                        threading.current_thread() is threading.main_thread()]

    worker = ie.WarmWorker(setup, resolve)
    try:
        for _ in range(3):
            assert worker.call({}, 20) == [4, 4, 7, True]
    finally:
        worker.close()


def test_a_worker_killed_by_the_cpu_limit_names_the_setting_to_raise():
    """joblib reports only `{SIGXCPU(-24)}` and suggests a segmentation fault or too much memory."""
    def search():
        raise RuntimeError("A worker process was unexpectedly terminated. The exit codes of the workers are {SIGXCPU(-24)}")

    with pytest.raises(ie.IsolatedExecutionError, match=r"RuntimeError: CPU limit exceeded in a worker process.*CPU_LIMIT_SECONDS.*SIGXCPU"):
        ie.run_isolated(search, timeout=30)


def test_a_call_over_its_cpu_limit_names_the_setting_to_raise():
    def spin():
        while True:
            pass

    with pytest.raises(ie.IsolatedExecutionError, match="CPU limit exceeded.*NOTEBOOK_API_ISOLATE_CPU_LIMIT_SECONDS"):
        ie.run_isolated(spin, timeout=30, cpu_limit_seconds=1)


@pytest.mark.parametrize("threshold,mentioned", [(0, True), (3600, False)])
def test_compile_mentions_the_warm_worker_when_the_notebooks_own_code_is_slow(tmp_path, monkeypatch, capsys, threshold, mentioned):
    import nbformat

    notebook = tmp_path / "nb.ipynb"
    notebook.write_text(nbformat.writes(nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell("def f(x: int) -> int:\n    return x")])))
    monkeypatch.setattr(cli, "SLOW_NOTEBOOK_SECONDS", threshold)
    monkeypatch.setattr(sys, "argv", ["notebook-to-api", "compile", str(notebook), "--no-resolve-versions", "--output", str(tmp_path / "out")])
    try:
        cli.main()
    except SystemExit as exc:
        assert not exc.code
    assert ("NOTEBOOK_API_ISOLATE_WARM=1" in capsys.readouterr().err) is mentioned


def test_the_readmes_settings_for_training_notebooks_exist():
    from backend.generator.api_generator import GENERATED_APP_ENV_VARS

    readme = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "README.md"), encoding="utf-8").read()
    named = re.findall(r"^export (NOTEBOOK_API_\w+)=", readme.split("## Notebooks that train a model")[1].split("\n## ")[0], re.M)
    assert named[0] == "NOTEBOOK_API_ISOLATE_WARM" and len(named) == 4
    assert set(named) <= {variable["name"] for variable in GENERATED_APP_ENV_VARS}
