"""The README steps a new user follows: starting the dashboard and running the built image."""
import os
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")


def _stub(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + text, encoding="utf-8")
    path.chmod(0o755)


def test_the_dashboard_script_can_be_run_as_the_readme_writes_it():
    """It was committed without the executable bit: `./start-dashboard.sh` said "Permission denied"."""
    assert os.access(ROOT / "start-dashboard.sh", os.X_OK)


def test_the_dashboard_script_uses_the_projects_venv_and_installs_the_frontend_once(tmp_path):
    """The README never activates .venv, so a plain `python` had none of the dashboard's packages."""
    project = tmp_path / "project"
    (project / "frontend").mkdir(parents=True)
    shutil.copy2(ROOT / "start-dashboard.sh", project)
    log = tmp_path / "log"
    _stub(project / ".venv" / "bin" / "python", f'echo "venv python $*" >> {log}\nexec sleep 30\n')
    _stub(tmp_path / "bin" / "npm", f'echo "npm $*" >> {log}\n[ "$1" = install ] && mkdir node_modules\nexit 0\n')
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}

    for _ in range(2):  # from another folder, as a script may be started
        subprocess.run([str(project / "start-dashboard.sh")], cwd=tmp_path, env=env, check=True, timeout=30,
                       stdout=subprocess.DEVNULL)

    start = "venv python -m backend.dashboard"
    assert log.read_text().splitlines() == [start, "npm install", "npm run dev", start, "npm run dev"]


def test_the_readmes_docker_run_command_sets_what_the_image_refuses_to_start_without():
    """`docker run -p 8000:8000 notebook-api` exited at once: the image needs a key and explicit origins."""
    commands = re.findall(r"^docker run .*$", README, re.M)
    assert commands
    for command in commands:
        assert re.search(r"-e NOTEBOOK_API_KEY=\S+", command), command
        assert re.search(r"-e NOTEBOOK_API_ALLOWED_ORIGINS=http\S+", command), command
