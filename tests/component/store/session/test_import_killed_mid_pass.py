"""An import pass killed in the middle leaves nothing the next pass makes twice.

The App ends a Worker that has not stopped within 5 s with SIGKILL, often in
the middle of the first import of other apps' conversations. A conversation
and what is known of its source are written in one transaction, so the next
pass finds both or neither.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

from openprogram.state.store import SessionStore
from openprogram.state.store.session.external_import.followed import session_id_for
from tests.support.sources import entry_of

ROOT = Path(__file__).resolve().parents[4]

PASS = textwrap.dedent("""
    import json, os, signal, sys
    from pathlib import Path

    from openprogram.state.store import SessionStore
    from openprogram.state.store.session.external_import import app_sync, writer
    from openprogram.state.store.session.external_import.model import CURSOR, ExternalSession, Turn

    root, kill_in = Path(sys.argv[1]), sys.argv[2]

    def conversation(source_id):
        turns = [Turn(user_text=f"{source_id} question {i}", timestamp=100.0 + i, ended_at=100.5 + i,
                      blocks=[{"type": "text", "text": f"{source_id} answer {i}"}], model="m")
                 for i in range(3)]
        return ExternalSession(agent=CURSOR, source_id=source_id, path=root / f"{source_id}.db",
                               title=source_id, turns=turns)

    found = [app_sync.Item(agent=CURSOR, id=source_id, title=source_id, cwd=None, updated_at=103.0,
                           read=lambda source_id=source_id: conversation(source_id), engine=False)
             for source_id in ("c1", "c2", "c3")]

    add = writer.TurnWriter.add

    def cut_off(self, turn, number, predecessor, **kw):
        reply = add(self, turn, number, predecessor, **kw)
        if kill_in and turn.text == f"{kill_in} question 0":     # the first turn is written, then the process is killed
            if hasattr(signal, "SIGKILL"):
                os.kill(os.getpid(), signal.SIGKILL)
            os._exit(9)  # TerminateProcess, as the App's kill is on Windows
        return reply

    writer.TurnWriter.add = cut_off
    store = SessionStore(root / "sessions")
    rows = app_sync.sync(store=store, agent_id="main", found=found)
    listed = store.list_sessions(limit=100, include_archived=True)
    print(json.dumps({
        "rows": rows,
        "sessions": {row["id"]: [m["content"] for m in store.get_branch(row["id"], store.get_session(row["id"])["head_id"])
                                 if m["role"] in ("user", "assistant")]
                     for row in listed},
    }))
""")


def _pass(tmp_path: Path, kill_in: str = "") -> subprocess.CompletedProcess:
    script = tmp_path / "import_pass.py"
    script.write_text(PASS, encoding="utf-8")
    env = {"PYTHONPATH": str(ROOT), "HOME": str(tmp_path / "home"), "PATH": os.environ.get("PATH", ""),
           "PYTHONDONTWRITEBYTECODE": "1",
           # Windows starts no sockets, and so no asyncio, without SYSTEMROOT.
           "USERPROFILE": str(tmp_path / "home"), "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
           "SYSTEMDRIVE": os.environ.get("SYSTEMDRIVE", "")}
    return subprocess.run([sys.executable, str(script), str(tmp_path), kill_in], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=120)


def test_a_pass_killed_mid_write_is_finished_by_the_next_without_duplicates(tmp_path):
    killed = _pass(tmp_path, kill_in="c2")
    assert killed.returncode in (-getattr(signal, "SIGKILL", 9), 9), killed.stderr[-2000:]

    # c1 was whole before the kill, and says so itself; of c2 nothing is left.
    store = SessionStore(tmp_path / "sessions")
    assert entry_of(store, "cursor", "c1")["session_id"] == session_id_for("cursor", "c1")
    assert not store.is_created(session_id_for("cursor", "c2")) and "turns" not in entry_of(store, "cursor", "c2")
    store.close()

    again = _pass(tmp_path)
    assert again.returncode == 0, again.stderr[-2000:]
    result = json.loads(again.stdout.strip().splitlines()[-1])
    sessions = result["sessions"]
    assert sorted(sessions) == sorted(session_id_for("cursor", s) for s in ("c1", "c2", "c3"))
    for source_id in ("c1", "c2", "c3"):
        texts = sessions[session_id_for("cursor", source_id)]
        assert texts == [part for i in range(3)
                         for part in (f"{source_id} question {i}", f"{source_id} answer {i}")], texts
    statuses = {row["source_id"]: row["status"] for row in result["rows"]}
    assert statuses == {"c2": "created", "c3": "created"}  # c1 was whole: left as it is


def test_a_source_made_again_goes_to_the_same_session_and_a_second_session_has_its_own_id():
    first = session_id_for("codex", "t1")
    assert first == session_id_for("codex", "t1")
    assert first.startswith("local_") and first != session_id_for("cursor", "t1")
    after = session_id_for("codex", "t1", after=first)
    assert after not in (first, session_id_for("codex", "t1", after=after))


def test_every_import_makes_its_session_under_the_id_made_from_its_source():
    import inspect

    from openprogram.state.store.session.external_import import bring, service

    for module in (bring, service):
        source = inspect.getsource(module)
        assert "uuid" not in source and "new_id(" in source, module.__name__
