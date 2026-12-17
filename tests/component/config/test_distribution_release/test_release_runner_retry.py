"""A Release run that GitHub had no machine for starts its unserved jobs again by itself."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[4]
WORKFLOW = ROOT / ".github/workflows/release-runner-retry.yml"
UNSERVED = "The job was not acquired by Runner of type hosted even after multiple attempts"
QUEUE = "Due to capacity constraints, jobs targeting macOS arm64 runners may experience longer queue times."

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the step runs in bash on Ubuntu")

FAKE_GH = '''
import json, os, pathlib, sys
here = pathlib.Path(os.environ["FAKE"])
world = json.loads((here / "world.json").read_text())
path = next(arg for arg in sys.argv[2:] if arg.startswith("repos/"))
if "--method" in sys.argv:
    (here / "asked").write_text(path)
elif path.split("?")[0].endswith("/jobs"):
    for job in world:
        print(f"{job}\\t{job}")
else:
    job = path.split("/")[-2]
    fault = here / f"fault-{job}"
    if fault.exists():
        fault.unlink()
        sys.exit("EOF")
    print("\\n".join(world[job]))
'''


def retried(tmp_path, jobs, *, fault=None) -> str | None:
    """Run the step for a run whose unsuccessful ``jobs`` carry these messages; what it asked GitHub for."""
    (tmp_path / "world.json").write_text(json.dumps(jobs))
    if fault:
        (tmp_path / f"fault-{fault}").touch()
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    (gh.parent / "fake_gh.py").write_text(FAKE_GH)
    gh.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{gh.parent}/fake_gh.py" "$@"\n')
    gh.chmod(0o755)
    script = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["retry"]["steps"][0]["run"]
    done = subprocess.run(
        ["bash", "-c", script], cwd=tmp_path, capture_output=True, text=True, timeout=60,
        env={**os.environ, "PATH": f"{gh.parent}{os.pathsep}{os.environ['PATH']}", "FAKE": str(tmp_path),
             "GITHUB_REPOSITORY": "o/r", "RUN": "7", "ATTEMPT": "1", "RETRY_PAUSE": "0"})
    assert done.returncode == 0, done.stdout + done.stderr
    asked = tmp_path / "asked"
    return asked.read_text() if asked.exists() else None


def test_a_job_no_machine_took_is_asked_for_again_with_those_that_needed_it(tmp_path):
    jobs = {"seed": [UNSERVED, QUEUE], "desktop": ["Process completed with exit code 1."]}
    assert retried(tmp_path, jobs) == "repos/o/r/actions/runs/7/rerun-failed-jobs"


def test_a_network_fault_while_reading_does_not_give_up(tmp_path):
    assert retried(tmp_path, {"seed": [UNSERVED]}, fault="seed")


@pytest.mark.parametrize("jobs", [
    {"desktop": ["Process completed with exit code 1."]},
    {"desktop": [QUEUE]},
    {"seed": [UNSERVED], "desktop": ["The run was canceled by @someone."]},
    {},
])
def test_a_real_failure_and_a_cancelled_run_stay_as_they_ended(tmp_path, jobs):
    assert retried(tmp_path, jobs) is None


def test_it_follows_the_release_workflow_by_its_name():
    release = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    retry = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    # YAML 1.1 reads the key ``on`` as true.
    assert retry[True]["workflow_run"]["workflows"] == [release["name"]]
