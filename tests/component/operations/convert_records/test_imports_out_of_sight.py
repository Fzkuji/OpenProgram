"""A folder of the old form that cannot be listed holds back what may belong to a conversation in it, and nothing else."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.operations.convert_records import convert_some
from openprogram.state.store.record import Record, close_all, old_form, old_ids, old_imports
from openprogram.state.store.session.external_import import bring, live
from openprogram.state.store.session.external_import.followed import Followed
from openprogram.state.store.session.external_import.model import CODEX, ExternalSession, Turn
from openprogram.state.store.session.external_import.service import plan_imports
from openprogram.state.store.session.session_store import SessionStore
from tests.support.conversation_record import user
from tests.support.conversations import use_state
from tests.support.old_conversations import folder

pytestmark = pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs permissions that hold")
#: When the former program wrote its list last. It ran no more after that.
ENDED = 1_700_100_000.0


def lists(state: Path) -> None:
    """What the former program wrote of its conversations, and that one of them follows ``known``."""
    index = state / "projects/.chats-index.json"
    index.write_text(json.dumps({id: {"id": id, "title": id, "created_at": 1.0} for id in ("helpers", "copied", "rewound")}))
    os.utime(index, (ENDED, ENDED))
    ledger = state / "imports/external_sessions.json"
    ledger.parent.mkdir()
    ledger.write_text(json.dumps({"version": 5, "sources": {"codex:known": {"session_id": "helpers", "path": "/p"}}}))


def in_a_project(state: Path, place: Path) -> Path:
    """Move ``helpers`` into the folder of a project."""
    old = place / "code/.openprogram/sessions/helpers"
    old.parent.mkdir(parents=True)
    folder(state, "helpers").rename(old)
    (state / "projects/.chats-locations.json").write_text(json.dumps({"helpers": str(old)}))
    return old


@pytest.fixture
def closed(state: Path) -> Iterator[Path]:
    """A project whose conversations nobody can list. ``helpers`` is one of them; the others were converted."""
    chats = state / "projects/other/chats"
    chats.mkdir(parents=True)
    shutil.move(folder(state, "helpers"), chats / "helpers")
    lists(state)
    chats.chmod(0)
    convert_some(state)
    yield chats
    chats.chmod(0o700)


@pytest.fixture
def store(state: Path, monkeypatch: pytest.MonkeyPatch) -> SessionStore:
    return use_state(monkeypatch, state)


class Threads:
    """Conversations of another app; which of them were read."""

    def __init__(self) -> None:
        self.read: list[str] = []

    def item(self, id: str, began: float, written: float | None = None) -> bring.Item:
        def read() -> ExternalSession:
            self.read.append(id)
            return ExternalSession(CODEX, id, Path(f"/{id}"), title=id, turns=[
                Turn(f"ask {id}", began, [{"type": "text", "text": f"answer {id}"}], ended_at=began + 1)])
        return bring.Item(CODEX, id, id, None, written or began + 1, read=read, engine=False)

    def all(self) -> list[bring.Item]:
        return [self.item("known", ENDED + 50), self.item("early", ENDED - 100),
                self.item("early and long", ENDED - 100, ENDED + 100), self.item("late", ENDED + 100)]


def statuses(rows: list[dict]) -> dict[str, str]:
    return {row["source_id"]: row["status"] for row in rows}


def test_only_what_may_belong_to_one_in_it_waits_and_comes_in_once(state: Path, store: SessionStore, closed: Path) -> None:
    root, threads = state / "conversations", Threads()
    assert not old_form.any_waits(root)
    rows = statuses(bring.sync(threads.all(), store=store, agent_id="main"))
    assert rows == {"known": "deferred", "early": "deferred", "early and long": "deferred", "late": "created"}
    assert set(threads.read) == {"early and long", "late"}      # of the others it is known without reading them
    assert old_imports.follower_of(root, "codex:known") == "helpers"
    closed.chmod(0o700)
    convert_some(state)
    rows = statuses(bring.sync(threads.all(), store=store, agent_id="main"))
    assert (rows["early"], rows["early and long"]) == ("created", "created") and "late" not in rows
    followed = Followed(store)
    assert followed.entry(CODEX, "known")["session_id"] == "helpers"
    assert len(store.list_sessions(limit=None, include_archived=True)) == 6 + 3


def test_a_new_conversation_is_made_and_one_in_it_is_not_doubled(state: Path, store: SessionStore, closed: Path) -> None:
    store.create_session("new", "main")
    assert store.is_created("new") and store.get_session("nobody") is None
    for asked in (lambda: store.create_session("helpers", "main"), lambda: store.get_session("helpers")):
        with pytest.raises(old_form.StillOld, match=old_form.OUT_OF_SIGHT):
            asked()
    assert not (state / "conversations/helpers").exists()


def test_without_the_former_list_everything_new_waits(state: Path, store: SessionStore, closed: Path) -> None:
    """Nothing says then which conversations are in it, nor when the last of them was written."""
    (state / "projects/.chats-index.json").unlink()
    rows = statuses(bring.sync(Threads().all(), store=store, agent_id="main"))
    assert set(rows.values()) == {"deferred"}


def test_a_folder_that_holds_none_of_them_holds_nothing_back(state: Path, store: SessionStore, closed: Path) -> None:
    closed.chmod(0o700)
    convert_some(state)
    stray = state / "projects/stray"
    stray.mkdir()
    stray.chmod(0)
    try:
        assert old_form.look(state).unseen and old_form.out_of_sight(state / "conversations") is None
        rows = statuses(bring.sync([Threads().item("early", ENDED - 100)], store=store, agent_id="main"))
        assert rows == {"early": "created"}
    finally:
        stray.chmod(0o700)


@pytest.mark.parametrize("closes", ["the conversation", "its logs", "the conversations of its project"])
def test_one_whose_logs_cannot_be_listed_holds_back_only_what_may_be_its_own(
        state: Path, store: SessionStore, tmp_path: Path, closes: str) -> None:
    root, old = state / "conversations", folder(state, "helpers")
    if closes == "the conversations of its project":
        old = in_a_project(state, tmp_path)
    lists(state)
    closed = {"the conversation": old, "its logs": old / "agents"}.get(closes, old.parent)
    closed.chmod(0)
    try:
        for tried in range(2):
            assert not old_form.any_waits(root) or not tried    # before the first step the others wait too
            convert_some(state)
            rows = statuses(bring.sync(Threads().all(), store=store, agent_id="main"))
            assert {id: rows.pop(id) for id in ("known", "early", "early and long")} == dict.fromkeys(
                ("known", "early", "early and long"), "deferred")
            assert rows == ({} if tried else {"late": "created"})
    finally:
        closed.chmod(0o700)
    convert_some(state, first=["helpers"], seconds=0)
    rows = statuses(bring.sync(Threads().all(), store=store, agent_id="main"))
    assert (rows["early"], rows["early and long"]) == ("created", "created")
    assert Followed(store).entry(CODEX, "known")["session_id"] == "helpers"


@pytest.mark.parametrize("breaks", ["the folder of its project", "its record"])
def test_a_converted_one_that_cannot_be_read_holds_nothing_back(state: Path, store: SessionStore, tmp_path: Path, breaks: str) -> None:
    root, old = state / "conversations", in_a_project(state, tmp_path)
    lists(state)
    assert not convert_some(state).more
    old_ids._through.clear()        # as at the next start
    close_all()
    if breaks == "its record":
        (root / "helpers/record.sqlite").write_bytes(b"no database" * 1000)
    else:
        old.parent.chmod(0)
    try:
        for id in ("late", "early"):
            assert not old_form.any_waits(root) and old_form.out_of_sight(root) is None
            assert statuses(bring.sync([Threads().item(id, ENDED - 100 if id == "early" else ENDED + 100)], store=store,
                                       agent_id="main")) == {id: "created"}
            convert_some(state)
        if breaks != "its record":      # nothing is left to do for it, so it is not tried again and again
            assert old_form.noted(root)["failed"] == {} and not old_form.needs_a_pass(root) and old_form.due(root) is None
    finally:
        old.parent.chmod(0o700)
    if breaks != "its record":
        assert old_form.waits(root, "helpers", old) is False


def test_one_whose_id_is_taken_and_whose_logs_cannot_be_listed_holds_back_only_what_may_be_its_own(
        state: Path, store: SessionStore, tmp_path: Path) -> None:
    root, old = state / "conversations", in_a_project(state, tmp_path)
    lists(state)
    record = Record(root / "helpers", session_id="helpers", create=True)
    user(record, "another", "another one")
    record.close()
    old.chmod(0)
    try:
        convert_some(state)
        rows = statuses(bring.sync(Threads().all(), store=store, agent_id="main"))
        assert rows == {"known": "deferred", "early": "deferred", "early and long": "deferred", "late": "created"}
    finally:
        old.chmod(0o700)
    convert_some(state, first=["helpers"], seconds=0)
    assert Followed(store).entry(CODEX, "known")["session_id"] == old_ids.next_id("helpers")


def test_the_apps_are_followed_meanwhile(state: Path, store: SessionStore, closed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    began = asyncio.Event()

    async def follow() -> None:
        async def answer(*_args: object) -> object:
            began.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(live, "_answer", answer)
        stop = asyncio.Event()
        monkeypatch.setattr(live, "sync_enabled", lambda: True)
        loop = asyncio.create_task(live.run(stop, lambda _ids: None, follower=SimpleNamespace(writer=None)))
        try:
            await asyncio.wait_for(began.wait(), 20)
        finally:
            loop.cancel()
    asyncio.run(follow())


def test_a_preview_names_what_waits(state: Path, store: SessionStore, closed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from openprogram.state.store.session.external_import import service

    candidate = SimpleNamespace(agent=CODEX, source_id="known", path=Path("/known"), title="known", cwd=None)
    monkeypatch.setattr(service, "_selected", lambda *_args: [candidate])
    monkeypatch.setattr(service, "_result", lambda candidate: {"source_id": candidate.source_id})
    row, = plan_imports(store=store)
    assert row["status"] == "failed" and "helpers" in row["error"]
