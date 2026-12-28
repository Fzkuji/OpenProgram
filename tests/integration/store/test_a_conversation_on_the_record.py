"""One conversation from its first message to a restart of the Worker, all of it in its record.

The Worker is the production one with a scripted model (``tests.support.live_worker``):
create, send, stream, a tool call, stop, a second branch, the list, the search,
and all of it again from another Worker on the same state.
"""
from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path

from openprogram.interfaces.sdk import ApprovalRequest, AsyncOpenProgram, TextDelta
from openprogram.state.store.record import close_all
from openprogram.state.store.session.reading.index_refresh import bring_up_to_date
from tests.support.live_worker import Call, Hold, LiveWorker, Say, live_worker
from tests.support.waiting import wait_until


def _run(worker: LiveWorker, scenario):
    async def go():
        async with AsyncOpenProgram(url=worker.url, token=worker.token) as op:
            return await asyncio.wait_for(scenario(op), 60)

    return asyncio.run(go())


def _store():
    from openprogram.runtime.context.session_database import default_db

    return default_db()


def test_a_conversation_from_its_first_message_to_a_restart(tmp_path: Path) -> None:
    with live_worker(tmp_path) as worker:
        worker.model.reply(Say("Let me look."), Call("lookup", {"target": "zircon"}))
        worker.model.reply(Say("The zircon is blue."))

        async def talk(op):
            session = op.session()
            first = await session.send("What colour is the zircon?")
            pieces = []
            async for event in first:
                assert not isinstance(event, ApprovalRequest), "the scripted lookup should run without approval"
                if isinstance(event, TextDelta):
                    pieces.append(event.text)
            done = await first.result()
            assert worker.model.calls == 2
            worker.model.reply(Say("On my way"), Hold())
            stopped = await session.send("Take your time.")
            while not worker.model.held.is_set():
                await asyncio.sleep(0.02)
            await stopped.cancel()
            ended = await stopped.result()
            return session.id, pieces, done, ended

        sid, pieces, done, ended = _run(worker, talk)
        assert len(pieces) > 2 and done.text.endswith("The zircon is blue.") and worker.tools.ran == ["lookup"]
        assert (ended.status, ended.text) == ("cancelled", "On my way")
        worker.wait_idle(sid)

        store = _store()
        before = store.get_branch(sid)
        assert [row["role"] for row in before] == ["user", "assistant"] * 2
        stopped_head = store.get_session(sid)["head_id"]

        async def again(op):
            return await op.session(sid).retry_turn(before[2]["id"])

        worker.model.release()
        worker.model.reply(Say("Another answer."))
        _run(worker, again)
        worker.wait_idle(sid)
        shown = store.get_branch(sid)
        assert shown[-1]["content"] == "Another answer." and [row["id"] for row in shown[:2]] == [row["id"] for row in before[:2]]
        assert {row["head_msg_id"] for row in store.list_branches(sid)} == {stopped_head, shown[-1]["id"]}
        store.close()

    folder = tmp_path / "state" / "conversations" / sid
    assert (folder / "record.sqlite").is_file() and not list((tmp_path / "state").rglob("main.jsonl"))
    close_all()
    with closing(sqlite3.connect(folder / "record.sqlite")) as db:
        assert db.execute("SELECT count(*) FROM node WHERE ended IS NULL").fetchone()[0] == 0
        assert db.execute("SELECT name, status FROM node WHERE name='lookup'").fetchall() == [("lookup", "done")]

    with live_worker(tmp_path) as worker:
        worker.model.reply(Say("Still blue."))

        async def later(op):
            listed = {row.id for row in await op.sessions()}
            session = op.session(sid)
            texts = [message.text for message in await session.messages()]
            last = await (await session.send("And today?")).result()
            return listed, texts, last

        listed, texts, last = _run(worker, later)
        assert sid in listed and texts[-1] == "Another answer." and last.text == "Still blue."
        worker.wait_idle(sid)
        store = _store()
        assert [row["id"] for row in store.get_branch(sid)][:4] == [row["id"] for row in shown]
        # A search can return while indexing is still pending after a restart.
        bring_up_to_date(store, sid)
        assert wait_until(lambda: store.unindexed_count(session_ids={sid}) == 0)
        assert [hit["session_id"] for hit in store.search_messages("zircon")][:1] == [sid]
        store.set_head(sid, stopped_head)
        assert store.get_branch(sid)[-1]["content"] == "On my way"
        store.close()
