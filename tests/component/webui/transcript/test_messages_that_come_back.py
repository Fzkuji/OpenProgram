"""Who watches a conversation has what a read shows after a rewind, a deletion and their undo, by any process."""
from __future__ import annotations

import json
import random
import subprocess
import sys
from pathlib import Path

import pytest

from openprogram.interfaces.server.transcript import publisher
from openprogram.runtime.conversation.rewinds.rewind import rewind_to
from openprogram.runtime.conversation.rewinds.rewind_marks import redo_rewind, undo_rewind
from tests.support.transcript.client import Client, read_now
from tests.support.transcript.live_server import live_chat
from tests.support.transcript.old_shapes import Rows

REWINDS = {"rewind_to": rewind_to, "undo_rewind": undo_rewind, "redo_rewind": redo_rewind}

#: Another process of the same store: it does what each line it is given says, and answers with what came of it.
ANOTHER_PROCESS = """
import json, sys
from openprogram.state.store.session.session_store import SessionStore, shared
store = shared._default_store = SessionStore(sys.argv[1])
from openprogram.runtime.conversation.rewinds.rewind import rewind_to
from openprogram.runtime.conversation.rewinds.rewind_marks import redo_rewind, undo_rewind
rewinds = {"rewind_to": rewind_to, "undo_rewind": undo_rewind, "redo_rewind": redo_rewind}
for line in sys.stdin:
    method, args, fields = json.loads(line)
    print(json.dumps((rewinds.get(method) or getattr(store, method))(sys.argv[2], *args, **fields), default=str), flush=True)
"""


@pytest.fixture
def chat(tmp_path: Path):
    with live_chat(tmp_path) as live:
        rows = Rows(live)
        for name in "abcdef":
            rows.turn(name)
        rows.finish()
        yield live


@pytest.mark.parametrize("by_another", [False, True])
@pytest.mark.parametrize("seed", range(4))
def test_who_watched_has_what_a_read_shows(chat, seed, by_another) -> None:
    rng, store, session_id = random.Random(seed), chat.sessions, chat.session_id
    child = subprocess.Popen([sys.executable, "-c", ANOTHER_PROCESS, str(store.root_path), session_id],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) if by_another else None

    def do(method: str, *args, **fields):
        if child is not None and rng.random() < 0.7:
            child.stdin.write(json.dumps([method, args, fields]) + "\n")
            child.stdin.flush()
            return json.loads(child.stdout.readline())
        return (REWINDS.get(method) or getattr(store, method))(session_id, *args, **fields)

    client, deletions, done = Client(chat), [], []
    try:
        for step in range(25):
            shown = [message["id"] for message in store.get_branch(session_id)]
            asked = [id for id in shown[2:] if store.get_node(session_id, id).role == "user"]
            what = rng.choice(["rewind", "undo", "redo", "delete", "restore", "add", "add", "change"])
            done.append(what)
            if what == "rewind" and asked:
                do("rewind_to", rng.choice(asked), mode="conversation")
            elif what in ("undo", "redo"):
                do(f"{what}_rewind")
            elif what == "delete" and len(shown) > 4:
                deletions.append(do("delete_nodes", [rng.choice(shown[1:])])["op_id"])
            elif what == "restore" and deletions:
                do("restore_deleted_nodes", deletions.pop())
            elif what == "change":
                do("update_node", rng.choice(shown), usage={"input": step})
            else:
                do("append_after_head", {"id": f"n{step}", "role": "user", "content": "more", "predecessor": shown[-1]})
                do("append_after_head", {"id": f"n{step}_reply", "role": "assistant", "content": "so", "predecessor": f"n{step}"})
            publisher.current().notice_look((session_id,))       # what the notice of the changed file does
            client.follow()
            held, now = client.rows(), read_now(chat)
            both = min(len(held), len(now))                      # a page may begin at another turn
            assert both and held[-both:] == now[-both:], done
            assert now[-1]["id"] == store.get_branch(session_id)[-1]["id"], done
    finally:
        if child is not None:
            child.stdin.close()
            child.wait(30)
            child.stdout.close()


def test_a_message_of_this_process_that_another_one_moved_is_shown_where_it_stands(chat) -> None:
    store, session_id = chat.sessions, chat.session_id
    client = Client(chat)
    for id, role, before in (("n", "user", "f_reply"), ("n_reply", "assistant", "n"), ("m", "user", "n_reply"), ("m_reply", "assistant", "m")):
        store.append_after_head(session_id, {"id": id, "role": role, "content": id, "predecessor": before})
    publisher.current().notice_look((session_id,))
    client.follow()
    subprocess.run([sys.executable, "-c", "import sys; from openprogram.state.store import SessionStore; "
                    "SessionStore(sys.argv[1]).update_node(sys.argv[2], 'n', predecessor='e_reply')", str(store.root_path), session_id],
                   check=True, timeout=60)
    publisher.current().notice_look((session_id,))
    client.follow()
    held, now = client.rows(), read_now(chat)
    both = min(len(held), len(now))
    assert [row["id"] for row in held[-both:]] == [row["id"] for row in now[-both:]] and "f" not in [row["id"] for row in held]
