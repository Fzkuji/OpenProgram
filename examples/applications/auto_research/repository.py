"""Git in the paper's repository, as the app's pages read it."""

import subprocess
from pathlib import Path

from openprogram.programs.host_api import run_with_deadline

#: Seconds a reading may take. Git waits without end on a file that a cloud drive does not deliver.
TIMEOUT = 30

#: These change the repository, run its hooks and are the author's own request: they are waited for.
_WRITES = {"add", "checkout", "commit", "rm"}


def git(paper: Path, *args: str) -> subprocess.CompletedProcess:
    """`git <args>` in the project, its output in bytes. A reading that does not answer is
    an error, and takes no lock on the index, which ending it would leave behind."""
    command = ["git", "-C", str(paper), *args]
    if args[0] in _WRITES:
        return subprocess.run(command, capture_output=True)
    try:
        return run_with_deadline(command, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        raise ValueError(f"Git did not answer in {TIMEOUT}s for {paper}; if the folder is in a cloud "
                         "drive, make it available offline") from None


def output(paper: Path, *args: str) -> str:
    """What `git <args>` prints, "" when it fails."""
    return git(paper, *args).stdout.decode("utf-8", "replace")
