import nbformat

from backend.compiler import dependency_reproducibility_findings as find
from backend.inspector import print_compile_summary


def _msgs(*cells):
    return {(sev, pkg): msg for sev, pkg, msg in find(list(cells))}


def test_pinned_dependencies_report_nothing():
    assert find(["# notebook-to-api: requires numpy==1.26.4\n!pip install pandas==2.2.0\n"]) == []


def test_unpinned_declared_and_installed_are_warnings():
    got = _msgs("# notebook-to-api: requires requests>=2\n", "# !pip install rich\n")
    assert got[("warning", "requests")].startswith("declared as 'requests>=2'")
    assert "without a pinned version" in got[("warning", "rich")]


def test_conflicting_installs_across_cells_are_an_error():
    got = _msgs("# !pip install pandas==1.5.3\n", "# !pip install pandas==2.0.0\n")
    assert ("error", "pandas") in got and "different constraints" in got[("error", "pandas")]


def test_directive_vs_pip_install_disagreement_names_the_winner():
    got = _msgs("# notebook-to-api: requires pandas==2.0.0\n", "# !pip install pandas==1.5.3\n")
    assert "directive wins" in got[("error", "pandas")]


def test_malformed_and_local_specs_are_ignored_not_crashing():
    # Never crashes, and (unlike before) nothing it cannot represent is dropped silently.
    messages = " | ".join(f[2] for f in find(["# !pip install -r requirements.txt ./local ../x.whl\n# !pip install 'unterminated\n"]))
    assert "-r requirements.txt" in messages and "local path" in messages and "unbalanced quotes" in messages


def test_compile_summary_shows_findings_and_is_deterministic(tmp_path, capsys):
    nb = nbformat.v4.new_notebook()
    nb.cells = [nbformat.v4.new_code_cell("# !pip install rich\n# !pip install attrs==23.1.0\ndef f(x: int) -> int:\n    return x\n")]
    path = tmp_path / "nb.ipynb"
    nbformat.write(nb, str(path))
    outs = []
    for i in range(2):
        print_compile_summary(str(path), str(tmp_path / f"o{i}"))
        outs.append([l for l in capsys.readouterr().out.splitlines() if "dependency " in l])
    assert outs[0] == outs[1] and len(outs[0]) == 1 and "rich" in outs[0][0]
