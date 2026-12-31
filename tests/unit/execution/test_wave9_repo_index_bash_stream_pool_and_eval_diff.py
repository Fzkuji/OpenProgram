"""Wave 9E tests: RepoCodeIndex, bash streaming and idle Docker containers."""
from __future__ import annotations

from openprogram.host.backend import docker
from openprogram.programs.tools.code.semble.shared import get_repo_code_index
from openprogram.programs.tools.files.bash import session as bash_session


def test_repo_code_index_incremental_and_call_graph(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    repo.mkdir()
    py_file = repo / "app.py"
    py_file.write_text(
        "import os\n\n"
        "def helper(x):\n"
        "    return str(x)\n\n"
        "class Worker:\n"
        "    def run(self, task):\n"
        "        return helper(task)\n",
        encoding="utf-8",
    )
    ts_file = repo / "web.ts"
    ts_file.write_text("export async function renderView() { return 1; }\n", encoding="utf-8")

    idx = get_repo_code_index(repo, refresh=False)
    try:
        first = idx.refresh()
        assert first == {"reindexed": 2, "skipped": 0, "removed": 0}

        second = idx.refresh()
        assert second == {"reindexed": 0, "skipped": 2, "removed": 0}

        py_syms = idx.search_symbols("helper")
        assert len(py_syms) == 1
        assert py_syms[0]["kind"] == "function"
        assert py_syms[0]["signature"] == "(x)"

        ts_syms = idx.search_symbols("renderView")
        assert len(ts_syms) == 1
        assert ts_syms[0]["relpath"] == "web.ts"

        refs = idx.find_references("helper")
        assert any(r["caller"] == "Worker.run" and r["callee"] == "helper" for r in refs)

        cg = idx.call_graph("Worker.run", depth=2)
        assert any(e["callee"] == "helper" for e in cg["edges"])

        # Modify one file -> incremental reindex only touches modified file
        py_file.write_text(py_file.read_text(encoding="utf-8") + "\ndef extra():\n    return helper(2)\n", encoding="utf-8")
        third = idx.refresh()
        assert third == {"reindexed": 1, "skipped": 1, "removed": 0}
        assert len(idx.search_symbols("extra")) == 1

        # Remove file -> pruned from index
        ts_file.unlink()
        fourth = idx.refresh()
        assert fourth["removed"] == 1
        assert idx.search_symbols("renderView") == []
    finally:
        idx.close()


def test_bash_session_collect_streams_coalesced_updates(monkeypatch):
    chunks = [(b"line-1\n", 0), (b"line-2\n", 0), (b"", 0)]
    states = [
        {"id": "proc_1", "status": "running", "supervisor_pid": 0},
        {"id": "proc_1", "status": "running", "supervisor_pid": 0},
        {"id": "proc_1", "status": "exited", "exit_code": 0, "supervisor_pid": 0},
    ]
    call_idx = {"i": 0}

    class FakeStore:
        def get(self, pid):
            i = min(call_idx["i"], len(states) - 1)
            return dict(states[i])

        def take(self, pid):
            i = call_idx["i"]
            call_idx["i"] += 1
            if i < len(chunks):
                return chunks[i]
            return b"", 0

        def update(self, pid, **fields):
            rec = self.get(pid)
            rec.update(fields)
            return rec

    class FakeWatch:
        def __init__(self, record):
            self.ended = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def wake(self):
            return None

        def wait(self, timeout):
            return None

    monkeypatch.setattr(bash_session.channel, "Watch", FakeWatch)
    monkeypatch.setattr("openprogram.host.cancellation.on_cancel", lambda cb: (lambda: None))

    emitted: list[str] = []
    clock = iter([0.0, 1.0, 1.0, 2.0, 2.0, 3.0, 3.0, 4.0, 5.0])
    monkeypatch.setattr(bash_session.time, "monotonic", lambda: next(clock, 10.0))

    reply = bash_session.collect(
        FakeStore(),
        "proc_1",
        5000,
        0.0,
        on_update=emitted.append,
        stream_interval_s=0.1,
    )
    assert reply.running is False
    assert "line-1" in reply.output and "line-2" in reply.output
    assert "".join(emitted) == "line-1\nline-2\n"


def test_ending_idle_containers_reaps_used_ones(monkeypatch):
    asked = []
    monkeypatch.setattr(docker, "reap_idle_containers", lambda **kw: asked.append(kw) or ["used-1"])
    assert docker.end_idle() == ["used-1"]
    assert asked == [{}]
