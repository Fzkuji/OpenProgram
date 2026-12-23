"""The shadow repository's git beside a standard input that another thread reads."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_git_does_not_wait_for_a_stdin_another_thread_reads(tmp_path: Path):
    project_dir = tmp_path / "my_project"
    project_dir.mkdir()
    # As under ACP: stdin is a pipe with a read outstanding and nothing sent.
    (project_dir / "a.txt").write_text("a\n")
    code = (
        "import os, sys, threading, time\n"
        "from pathlib import Path\n"
        "from openprogram.state.store.shadow_git import store as shadow\n"
        "threading.Thread(target=lambda: os.read(0, 1), daemon=True).start()\n"
        "time.sleep(0.5)\n"
        "shadow._shadow_root = lambda: Path(sys.argv[1])\n"
        "store = shadow.ShadowGitStore(sys.argv[2])\n"
        "sha = store.commit_turn('t1', [sys.argv[3]])\n"
        "print(sha, store._git_bytes('show', 'HEAD:a.txt') if sha else None, flush=True)\n"
        "os._exit(0)\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code, str(tmp_path / "shadow"), str(project_dir), str(project_dir / "a.txt")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[4])},
    )
    try:
        child.wait(timeout=60)
        out, err = child.stdout.read(), child.stderr.read()
    finally:
        child.kill()
        for pipe in (child.stdin, child.stdout, child.stderr):
            pipe.close()
    assert out.split()[:1] != ["None"] and "b'a" in out, out + err
