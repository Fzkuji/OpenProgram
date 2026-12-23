"""Jobs for the tests of the Utility host, and the child process that runs them."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

from openprogram.operations.utility_host.jobs import Job

ROOT = Path(__file__).resolve().parents[2]


def where(note=None):
    from openprogram.state.paths import get_state_dir

    return {"pid": os.getpid(), "state": str(get_state_dir()), "note": note}


def spin(pid_file, beside=False):
    """Compute without end; ``beside`` leaves a second process running."""
    pids = [os.getpid()]
    if beside:
        pids.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]).pid)
    staged = Path(f"{pid_file}.new")
    staged.write_text(" ".join(map(str, pids)))
    staged.replace(pid_file)
    while True:
        pass


def held(pid_file):
    """One call into C that keeps the interpreter lock for good."""
    staged = Path(f"{pid_file}.new")
    staged.write_text(str(os.getpid()))
    staged.replace(pid_file)
    re.match(r"(a+)+$", "a" * 64 + "b")


def counted(log, seconds=0.0, more=0):
    """One line in ``log`` a run; ``more`` further steps are wanted at first."""
    began = time.time()
    time.sleep(min(seconds, 0.2))
    with open(log, "a", encoding="utf-8") as stream:
        stream.write(f"{began} {time.time()}\n")
    done = len(Path(log).read_text().splitlines())
    return {"runs": done, "more": done <= more}


def crash():
    os._exit(3)


def read(paths, slowly=True, end_after=False, starting=None):
    """The files' text; one that says ``crash`` ends the process while it is read,
    ``end_after`` once all of them were."""
    texts = []
    for path in paths:
        if starting is not None and not starting(path):
            continue
        text = Path(path).read_text()
        if text == "crash":
            time.sleep(1.0 if slowly else 0)
            os._exit(3)
        texts.append(text)
    if starting is not None:
        starting(None)
    if end_after:
        time.sleep(0.6)
        os._exit(3)
    return texts


def fill(limit_mb):
    held = []
    while len(held) < limit_mb:
        held.append(bytearray(os.urandom(1024)) * 1024)
        time.sleep(0.002)
    return len(held)


def noisy():
    print("a stray print")
    os.write(1, b'{"type":"result","id":1,"text":"3"}\n')
    subprocess.run([sys.executable, "-c", "print('from a program')"], check=True)
    return {"input": sys.stdin.read()}


def big(size):
    return "\u00e9" * size + "\udcff"


def fails():
    raise LookupError("nothing here")


def _job(function, limit=20, **options):
    return Job(f"tests.support.utility_jobs:{function.__name__}", limit, **options)


JOBS = {
    "where": _job(where), "spin": _job(spin), "counted": _job(counted), "crash": _job(crash),
    "read": _job(read, reads_files=True), "fill": _job(fill), "noisy": _job(noisy), "big": _job(big),
    "fails": _job(fails), "held": _job(held, limit=60), "slow": Job("tests.support.utility_jobs:spin", 1),
}


def command(setup: str = "", **options) -> list[str]:
    """The child with these jobs; ``setup`` runs before it says hello."""
    given = "".join(f", {name}={value!r}" for name, value in options.items())
    return [sys.executable, "-B", "-c",
            f"import sys; sys.path.insert(0, {str(ROOT)!r})\n"
            "from openprogram.operations.utility_host import __main__ as child\n"
            "from tests.support.utility_jobs import JOBS\n"
            f"{setup}\nchild.main(jobs=JOBS{given})", "bulk"]
