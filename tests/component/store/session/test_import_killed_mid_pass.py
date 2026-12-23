"""An import pass killed in the middle leaves nothing the next pass makes twice.

The App ends a Worker that has not stopped within 5 s with SIGKILL, often in
the middle of the first import of other apps' conversations. A conversation
made but not yet in the saved ledger used to be made again, under a new
random id, by the next pass.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

from openprogram.state.store.session.external_import import ledger as ledger_module

ROOT = Path(__file__).resolve().parents[4]

PASS = textwrap.dedent("""
    import json, os, signal, sys
    from pathlib import Path

    from openprogram.state.store import SessionStore
    from openprogram.state.store.session.external_import import app_sync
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

    write_turns = app_sync.write_turns

    def cut_off(store, session_id, session, **kw):
        if session.source_id == kill_in:
            session.turns = session.turns[:1]  # the first turn is written, then the process is killed
            write_turns(store, session_id, session, **kw)
            if hasattr(signal, "SIGKILL"):
                os.kill(os.getpid(), signal.SIGKILL)
            os._exit(9)  # TerminateProcess, as the App's kill is on Windows
        return write_turns(store, session_id, session, **kw)

    app_sync.write_turns = cut_off
    store = SessionStore(root / "sessions")
    rows = app_sync.sync(store=store, ledger_root=root / "ledger", agent_id="main", found=found)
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

    # c1 was recorded before the kill: the journal kept it, though the ledger file was never saved.
    ledger_root = tmp_path / "ledger"
    assert not (ledger_root / "external_sessions.json").exists()
    entries = ledger_module.Ledger(ledger_root).load().entries
    assert entries["cursor:c1"]["session_id"] == ledger_module.session_id_for("cursor", "c1")
    assert "cursor:c2" not in entries  # made and cut off before it was recorded

    again = _pass(tmp_path)
    assert again.returncode == 0, again.stderr[-2000:]
    result = json.loads(again.stdout.strip().splitlines()[-1])
    sessions = result["sessions"]
    assert sorted(sessions) == sorted(ledger_module.session_id_for("cursor", s) for s in ("c1", "c2", "c3"))
    for source_id in ("c1", "c2", "c3"):
        texts = sessions[ledger_module.session_id_for("cursor", source_id)]
        assert texts == [part for i in range(3)
                         for part in (f"{source_id} question {i}", f"{source_id} answer {i}")], texts
    statuses = {row["source_id"]: row["status"] for row in result["rows"]}
    assert statuses == {"c2": "created", "c3": "created"}  # c1 was recorded: left as it is
    assert not (ledger_root / "external_sessions.journal.jsonl").exists()
    assert set(json.loads((ledger_root / "external_sessions.json").read_text())["sources"]) == {
        "cursor:c1", "cursor:c2", "cursor:c3"}


def test_a_line_cut_off_in_the_journal_loses_only_that_change(tmp_path):
    with ledger_module.locked(tmp_path) as ledger:
        ledger.put("cursor", "a", {"session_id": "s-a"})
    journal = tmp_path / "external_sessions.journal.jsonl"
    journal.write_text(json.dumps({"key": "cursor:b", "entry": {"session_id": "s-b"}}) + "\n"
                       + '{"key": "cursor:c", "entr', encoding="utf-8")
    ledger = ledger_module.Ledger(tmp_path).load()
    assert ledger.entries == {"cursor:a": {"session_id": "s-a"}, "cursor:b": {"session_id": "s-b"}}
    # A pass appending after the cut-off line starts a line of its own.
    ledger.open_journal()
    ledger.put("cursor", "d", {"session_id": "s-d"})
    ledger._journal.close()
    assert set(ledger_module.Ledger(tmp_path).load().entries) == {"cursor:a", "cursor:b", "cursor:d"}


def test_a_source_made_again_goes_to_the_same_session_and_a_second_session_has_its_own_id():
    first = ledger_module.session_id_for("codex", "t1")
    assert first == ledger_module.session_id_for("codex", "t1")
    assert first.startswith("local_") and first != ledger_module.session_id_for("cursor", "t1")
    after = ledger_module.session_id_for("codex", "t1", after=first)
    assert after not in (first, ledger_module.session_id_for("codex", "t1", after=after))


def test_every_import_makes_its_session_under_the_id_made_from_its_source():
    import inspect

    from openprogram.state.store.session.external_import import app_sync, codex_sync, service

    for module in (app_sync, codex_sync, service):
        source = inspect.getsource(module)
        assert "uuid.uuid4()" not in source, module.__name__
        assert "session_id_for(" in inspect.getsource(module._create), module.__name__
