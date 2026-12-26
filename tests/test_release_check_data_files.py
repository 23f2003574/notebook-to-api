from pathlib import Path

from backend.dashboard_release_tasks import _with_data_files


def test_uploaded_data_files_sit_beside_the_checked_notebook(tmp_path):
    notebook = tmp_path / "nb.ipynb"
    notebook.write_text("{}")
    data = tmp_path / ".nb.ipynb.files" / "competitions" / "titanic"
    data.mkdir(parents=True)
    (data / "train.csv").write_text("a\n1\n")
    work = tmp_path / "work"
    work.mkdir()

    staged = Path(_with_data_files(str(notebook), str(work)))

    assert staged.name == "nb.ipynb" and staged.read_text() == "{}"
    assert (staged.parent / "competitions" / "titanic" / "train.csv").read_text() == "a\n1\n"


def test_a_notebook_without_data_files_is_checked_in_place(tmp_path):
    notebook = tmp_path / "nb.ipynb"
    notebook.write_text("{}")
    assert _with_data_files(str(notebook), str(tmp_path)) == str(notebook)
