"""Another app's conversation, read before the conversation here is locked and passed on as JSON values."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.state.store import SessionStore
from openprogram.state.store.session.external_import import (
    antigravity, app_sync, bring, codex, codex_sync, engine_turns, live, placing, service, shown, writer,
)
from openprogram.state.store.session.external_import.model import ANTIGRAVITY, ExternalSession, ToolBlock, Turn
from openprogram.state.store.session.external_import.reading import Reading, decode, encode
from tests.component.store.session import test_hermes_cursor_import as stores
from tests.component.store.session.test_app_sync import DEEPSEEK_TURN, Apps, _ag_turn, _antigravity, _cc
from tests.component.store.session.test_codex_sync import Codex, _turn as _codex_turn
from tests.support.sources import converted, entries_of, entry_of, put_entry

#: Shaped as a GitHub token; made here, it opens nothing.
SECRET = "ghp_" + "a1B2" * 9
PICTURE = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


@pytest.fixture(autouse=True)
def _apart_from_this_computer(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.store.session.external_import.app_removals.in_trash", lambda: set())
    monkeypatch.setattr(placing, "folder_project", lambda _cwd: None)
    monkeypatch.setattr(service, "_default_agent_id", lambda: "main")
    monkeypatch.setattr(engine_turns, "running", {})
    monkeypatch.setattr(engine_turns, "_started", {})


@pytest.fixture
def make_store(tmp_path):
    made = []

    def make(name="sessions"):
        made.append(SessionStore(tmp_path / name))
        return made[-1]
    yield make
    for store in made:
        store.close()


# -- Each app's files, written anew with the turns named -------------------------------


def _asks(index):
    return f"question {index} with {SECRET}"


class _Claude:
    """The Claude app's conversation; ``terminal``: one started with ``claude`` instead."""

    def __init__(self, root: Path, terminal: bool = False) -> None:
        self.apps, self.terminal = Apps(root), terminal

    def write(self, turns):
        records, parent = [], None
        for at, index in enumerate(turns):
            ask, call, result, reply = (f"{kind}{index}" for kind in "ucra")
            content = [{"type": "text", "text": _asks(index)}]
            if index == 0:
                content.append({"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PICTURE}})
            records += [
                _cc(ask, parent, "user", content, at * 4),
                _cc(call, ask, "assistant", [{"type": "tool_use", "id": f"t{index}", "name": "Bash",
                                              "input": {"command": "env", "token": SECRET}}], at * 4 + 1),
                _cc(result, call, "user", [{"type": "tool_result", "tool_use_id": f"t{index}", "content": f"KEY={SECRET}"}],
                    at * 4 + 2),
                _cc(reply, result, "assistant", [{"type": "text", "text": f"answer {index}: {SECRET}"}], at * 4 + 3)]
            parent = reply
        if not self.terminal:
            self.apps.claude("cli-1", 1, title=f"About {SECRET}")
        path = self.apps.claude_home / "projects" / "-work-repo" / "cli-1.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        for record in records:
            record["entrypoint"] = "cli" if self.terminal else "claude-desktop"
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")

    def items(self):
        return self.apps.items()


class _DeepSeek:
    def __init__(self, root: Path) -> None:
        self.apps = Apps(root)

    def write(self, turns):
        events = []
        for index in turns:
            text = json.dumps(DEEPSEEK_TURN).replace("List the files", _asks(index)).replace("a.py", f"a{index}.py {SECRET}")
            events += [{**event, "time": 1_793_954_000_000 + index * 60_000 + n} for n, event in enumerate(json.loads(text))]
        self.apps.deepseek("session-1", events)

    def items(self):
        return self.apps.items()


class _Stores:
    """An app read through one of ``app_sync.items``'s other folders."""

    def __init__(self, root: Path, homes: str, home: str) -> None:
        self.root, self.homes, self.home = root, homes, root / home

    def items(self):
        given = {name: [] for name in ("claude_homes", "antigravity_homes", "cursor_homes", "hermes_homes")}
        return app_sync.items(claude_app=self.root / "none", dsh_home=self.root / "none",
                              **{**given, self.homes: [self.home]})


class _Antigravity(_Stores):
    def __init__(self, root):
        super().__init__(root, "antigravity_homes", "antigravity")

    def write(self, turns):
        steps = []
        for index in turns:
            for n, step in enumerate(_ag_turn(_asks(index), f"answer {index}: {SECRET}")):
                steps.append({**step, "created_at": f"2026-11-30T05:{index:02d}:{n:02d}Z"})
        _antigravity(self.home, "c1", steps)


class _Editor(_Stores):
    def __init__(self, root):
        super().__init__(root, "cursor_homes", "User")

    def write(self, turns):
        shutil.rmtree(self.home, ignore_errors=True)
        con = stores._editor_store(self.home)
        at = 1_790_000_000.0
        bubbles = []
        for index in turns:
            bubbles += [{"type": 1, "text": f"<user_query>{_asks(index)}</user_query>", "createdAt": stores._iso(at + index * 9)},
                        {"type": 2, "createdAt": stores._iso(at + index * 9 + 1), "toolFormerData": {
                            "toolCallId": f"t{index}", "name": "read_file_v2", "status": "completed",
                            "rawArgs": json.dumps({"path": SECRET}), "result": f"package {SECRET}"}},
                        {"type": 2, "text": f"answer {index}: {SECRET}", "createdAt": stores._iso(at + index * 9 + 2)}]
        stores._composer(con, "c1", bubbles, at, name=f"About {SECRET}", lastUpdatedAt=int((at + turns[-1] * 9) * 1000))
        con.commit()
        con.close()


class _CursorAgent(_Stores):
    def __init__(self, root):
        super().__init__(root, "cursor_homes", ".cursor")

    def write(self, turns):
        shutil.rmtree(self.home, ignore_errors=True)
        messages = []
        for index in turns:
            messages += [
                {"role": "user", "content": [{"type": "text", "text": f"<user_query>{_asks(index)}</user_query>"},
                                             {"type": "image", "image": PICTURE, "mimeType": "image/png"}]},
                {"role": "assistant", "content": [{"type": "reasoning", "text": f"hm {SECRET}"},
                                                  {"type": "tool-call", "toolCallId": f"c{index}", "toolName": "Shell",
                                                   "input": {"command": f"echo {SECRET}"}}]},
                {"role": "tool", "content": [{"type": "tool-result", "toolCallId": f"c{index}", "toolName": "Shell",
                                              "output": {"type": "text", "value": f"ok {SECRET}"}}]},
                {"role": "assistant", "content": f"answer {index}: {SECRET}"}]
        stores._cli_chat(self.home, "main", messages, meta={"lastUsedModel": "m"}, meta_json={
            "title": f"About {SECRET}", "createdAtMs": 1790500000000, "updatedAtMs": 1790500000000 + turns[-1] * 1000})


class _Hermes(_Stores):
    def __init__(self, root):
        super().__init__(root, "hermes_homes", ".hermes")

    def write(self, turns):
        shutil.rmtree(self.home, ignore_errors=True)
        con = stores._hermes_store(self.home)
        at = 1_790_000_000.0
        stores._session(con, "s1", at, title=f"About {SECRET}")
        for index in turns:
            n = at + index * 10
            stores._row(con, "s1", n + 1, "user", _asks(index))
            stores._row(con, "s1", n + 2, "assistant", "", reasoning=f"hm {SECRET}",
                        calls=[stores._call(f"c{index}", "terminal", {"command": f"echo {SECRET}"})])
            stores._row(con, "s1", n + 3, "tool", f"ok {SECRET}", call_id=f"c{index}", name="terminal")
            stores._row(con, "s1", n + 4, "assistant", f"answer {index}: {SECRET}")
        con.commit()
        con.close()


class _CodexThread:
    def __init__(self, root: Path) -> None:
        root.mkdir(exist_ok=True)
        self.codex = Codex(root / "codex")

    def write(self, turns):
        self.codex.thread("app", [_codex_turn(f"t{index}", _asks(index), f"answer {index}: {SECRET}", index + 1)
                                  for index in turns], updated=1000 + len(turns))

    def items(self):
        return codex_sync.threads(self.codex.home)


APPS = {
    "claude-app": _Claude, "claude-terminal": lambda root: _Claude(root, terminal=True), "deepseek": _DeepSeek,
    "antigravity": _Antigravity, "cursor-editor": _Editor, "cursor-agent": _CursorAgent, "hermes": _Hermes,
    "codex": _CodexThread,
}


# -- The two ways in --------------------------------------------------------------------


def _sync(found, store, **kw):
    return bring.sync(found, store=store, agent_id="main", **kw)


def _entries(store):
    return entries_of(store, *app_sync.APPS, "codex")


def _name(item):
    return f"{item.agent}:{item.id}"


def _read(item, entries, **kw):
    """``item`` as ``sync`` gets it from another process."""
    text = json.dumps(encode(item, bring.read_item(item, entries.get(_name(item)) or {}, **kw)))
    assert SECRET not in text
    return decode(json.loads(text))


def _sync_read(found, store):
    """As the follower: read, sync, and read whole what was wanted. (results, how many were wanted)"""
    results = _sync([_read(item, _entries(store)) for item in found], store)
    wanted = {row["source_id"] for row in results if row["status"] == "wanted"}
    results = [row for row in results if row["status"] != "wanted"]
    again = [_read(item, _entries(store), whole=True) for item in found if item.id in wanted]
    return results + _sync(again, store), len(wanted)


#: When something was written here; the rest is the source's.
_OWN_TIMES = {"imported_at", "at", "synced_at"}


def _held(store):
    """Everything the store holds and knows of its sources, without the times and the place of this run."""
    folder = str(store.root_path)

    def plain(value):
        if isinstance(value, dict):
            return {key: plain(item) for key, item in value.items() if key not in _OWN_TIMES}
        if isinstance(value, list):
            return [plain(item) for item in value]
        if isinstance(value, str):
            for place in (folder, json.dumps(folder)[1:-1]):  # As text, and in JSON kept as text.
                value = value.replace(place, "<store>")
        return value

    sessions = {}
    for row in store.list_sessions(limit=100, include_archived=True):
        nodes = store.read_index(row["id"], lambda index: [node.to_dict()
                                                           for node in index.nodes_by_id.values()])
        sessions[row["id"]] = {"row": store.get_session_meta(row["id"]), "nodes": nodes}
    return plain(json.loads(json.dumps({"sessions": sessions, "sources": _entries(store)}, default=str)))


def _texts(store, session_id):
    head = store.get_session(session_id)["head_id"]
    return [m["content"] for m in store.get_branch(session_id, head) if m["role"] in ("user", "assistant")]


def test_a_claude_app_conversation_keeps_its_title_as_it_grows(tmp_path, make_store) -> None:
    source, store = APPS["claude-app"](tmp_path / "source"), make_store("direct")
    for turns in ([0], [0, 1], [0, 1, 2]):
        source.write(turns)
        _sync(source.items(), store)
        assert [row["title"] for row in store.list_sessions(limit=9)] == ["About [secret removed]"]


@pytest.mark.parametrize("app", APPS)
def test_a_conversation_read_apart_is_the_one_sync_reads_itself(app, tmp_path, make_store, monkeypatch) -> None:
    # A turn whose app keeps no time is written with the time it came in.
    monkeypatch.setattr(writer, "time", SimpleNamespace(time=lambda: 1_797_000_000.0))
    source = APPS[app](tmp_path / "source")
    direct, apart = make_store("direct"), make_store("apart")
    for turns, status in (([0], "created"), ([0], None), ([0, 1, 2, 3], "appended"), ([0, 1, 14, 15], "appended")):
        source.write(turns)
        rows = _sync(source.items(), direct)
        read_rows, _wanted = _sync_read(source.items(), apart)
        assert read_rows == rows
        if status:
            assert [row["status"] for row in rows] == [status]
        held = _held(apart)
        assert held == _held(direct)
        assert held["sessions"] and SECRET not in json.dumps(held)
    [session_id] = held["sessions"]
    assert "[secret removed]" in json.dumps(_texts(apart, session_id))


def test_only_what_a_sync_may_write_is_read(tmp_path, make_store) -> None:
    source, store = _CodexThread(tmp_path), make_store()
    source.write([0, 1, 2])
    _sync(source.items(), store)
    [item] = [_read(item, _entries(store)) for item in source.items()]
    assert item.reading.news is None  # as it stands, its rollout is not opened

    source.write([0, 1, 2, 3])
    [item] = [_read(item, _entries(store)) for item in source.items()]
    news = item.reading.news
    assert (news.first, news.position["turns"]) == (2, 4)       # the last one here, of which nothing is new, and the next
    assert [(turn.skip, len(turn.blocks)) for turn in news.turns] == [(1, 0), (0, 1)]
    assert _sync([item], store)[0]["status"] == "appended"


# -- No text that was not cleaned ---------------------------------------------------------


def _raw_session():
    return ExternalSession("claude-code", "s", Path("/work/s.jsonl"), title=f"About {SECRET}", turns=[
        Turn(user_text=f"{index} {SECRET}", timestamp=float(index), turn_id=f"r{index}", images=[(SECRET, "image/png", None)],
             blocks=[{"type": "text", "text": SECRET},
                     # What JSON has no form for is not looked into when secrets are removed.
                     ToolBlock("t", "Bash", {"command": SECRET, "raw": SECRET.encode(), "more": (SECRET, {"token": "x"})},
                               SECRET)]) for index in range(3)])


def test_no_text_that_was_not_cleaned_is_passed_on() -> None:
    raw = _raw_session()
    for turn in raw.turns:
        turn.images = []
    item = app_sync.Item(agent="claude-code", id="s", title=f"About {SECRET}", cwd=None, updated_at=1.0)
    news = shown.everything(raw)
    text = json.dumps(encode(item, Reading(None, 0, [], news)))
    assert SECRET not in text
    assert decode(json.loads(text)).reading.news == news
    # What tells a turn from another is that of the text as it was read: a rule for secrets that changes later
    # does not make another conversation of it.
    assert [turn.fingerprint for turn in news.turns] == [turn.fingerprint() for turn in raw.turns]


# -- Conversations that came in before --------------------------------------------------------


@pytest.mark.parametrize("app", APPS)
def test_a_converted_conversation_is_compared_once_and_followed_from_then_on(app, tmp_path, make_store) -> None:
    """The conversion knows where the source was read to, and nothing of what was said there."""
    source, store = APPS[app](tmp_path), make_store()
    source.write([0, 1])
    [created] = _sync(source.items(), store)
    agent, source_id = source.items()[0].agent, source.items()[0].id
    before = _texts(store, created["session_id"])
    put_entry(store, created["session_id"], agent, source_id, converted(entry_of(store, agent, source_id)))
    assert _sync(source.items(), store) == []       # it stands as it was read: nothing is read again

    source.write([0, 1, 2])
    [row] = _sync(source.items(), store)
    assert (row["status"], row["turns_added"], row["session_id"]) == ("appended", 1, created["session_id"])
    assert _texts(store, created["session_id"])[:4] == before and len(store.list_branches(created["session_id"])) == 1
    assert "digest" in entry_of(store, agent, source_id)


@pytest.mark.parametrize("apart", [False, True])
def test_a_transcript_that_cannot_be_read_changes_nothing(apart, tmp_path, make_store, monkeypatch) -> None:
    source, store = _Antigravity(tmp_path), make_store()
    source.write([0])
    _sync(source.items(), store)
    source.write([0, 1])
    before = _held(store)

    def gone(_conversation):
        raise OSError(f"not readable: {SECRET}")

    with monkeypatch.context() as broken:
        broken.setattr(antigravity, "parse", gone)
        [row] = _sync_read(source.items(), store)[0] if apart else _sync(source.items(), store)
        assert row["status"] == "failed" and SECRET not in row["error"]
    assert _held(store) == before
    assert _sync(source.items(), store)[0]["turns_added"] == 1


# -- Readings that came too late, or lack something -------------------------------------------


@pytest.mark.parametrize("app", ["antigravity", "codex"])
def test_a_reading_that_does_not_go_on_from_what_is_here_is_not_written(app, tmp_path, make_store) -> None:
    source, store = APPS[app](tmp_path), make_store()
    source.write([0])
    _sync(source.items(), store)
    source.write([0, 1, 2])
    _sync(source.items(), store)
    source.write([0, 1, 2, 3])
    [item] = [_read(item, _entries(store)) for item in source.items()]

    # Its conversation is not here at all: made anew, it needs every turn.
    elsewhere = make_store("elsewhere")
    [row] = _sync([item], elsewhere)
    assert row["status"] == "wanted" and elsewhere.list_sessions(limit=5) == [] and _entries(elsewhere) == {}
    item.reading.seen = [None, None, None]
    [row] = _sync([item], elsewhere)
    assert row["status"] == "wanted" and elsewhere.list_sessions(limit=5) == [] and _entries(elsewhere) == {}


@pytest.mark.parametrize("app", ["claude-app", "codex"])
def test_a_reading_older_than_what_is_here_is_made_again(app, tmp_path, make_store) -> None:
    source, store = APPS[app](tmp_path), make_store()
    source.write([0])
    [created] = _sync(source.items(), store)
    source.write([0, 1])
    [older] = [_read(item, _entries(store)) for item in source.items()]
    source.write([0, 1, 2])
    _sync(source.items(), store)  # another reader was faster
    before = _held(store)
    [row] = _sync([older], store)
    assert row["status"] == "wanted" and _held(store) == before
    assert len(_texts(store, created["session_id"])) == 6


def test_a_rollout_replaced_while_it_was_read_is_read_again(tmp_path, make_store, monkeypatch) -> None:
    source, store = _CodexThread(tmp_path), make_store()
    source.write([0])
    parse, path = codex.parse, source.codex.home / "sessions" / "rollout-app.jsonl"

    def replaced(rollout, titles=None):
        session = parse(rollout, titles)
        new = path.with_suffix(".new")
        new.write_bytes(path.read_bytes())
        new.replace(path)
        return session

    monkeypatch.setattr(codex, "parse", replaced)
    [item] = [_read(item, {}) for item in source.items()]
    assert _sync([item], store) == [{"agent": "codex", "source_id": "app", "status": "wanted"}]
    monkeypatch.undo()


# -- The follower ---------------------------------------------------------------------------


def _follower(tmp_path, store, **homes):
    given = {"claude_homes": [], "antigravity_homes": [], "cursor_homes": [], "hermes_homes": []}
    return live.Follower(claude_app=tmp_path / "none", dsh_home=tmp_path / "none", codex_home=tmp_path / "none",
                         store=store, **{**given, **homes})


def test_an_engine_turn_begun_after_the_reading_refuses_it_and_the_next_one_is_written(
        tmp_path, make_store, monkeypatch) -> None:
    source, store = _Antigravity(tmp_path), make_store()
    follower = _follower(tmp_path, store, antigravity_homes=[source.home])
    source.write([0])
    follower.wake(everything=True)
    [session_id] = follower.sessions_changed
    path = [str(source.home / "brain" / "c1" / antigravity.TRANSCRIPT)]
    key = ("antigravity-harness", "c1")
    reads, parse, sync = [], antigravity.parse, bring.sync
    monkeypatch.setattr(antigravity, "parse", lambda conversation: reads.append(1) or parse(conversation))

    def begun(found, **kw):
        engine_turns.enter_running(key)  # a turn sent here, after the transcript was read
        engine_turns.leave_running(key)  # and over before what was read is written
        return sync(found, **kw)

    source.write([0, 1])
    monkeypatch.setattr(bring, "sync", begun)
    assert follower.wake(paths=path)[0] is False
    assert len(_texts(store, session_id)) == 2 and reads == [1]

    monkeypatch.setattr(bring, "sync", sync)
    turn = _read(source.items()[0], {}).reading.news.turns
    source.write([0, 1, 2])  # the engine's own turn, kept by its id
    engine_id = _read(source.items()[0], {}).reading.news.turns[2].turn_id
    assert engine_id not in {t.turn_id for t in turn}
    store.update_session_dict(session_id, "harness_threads", lambda current: {
        **current, key[0]: {name: {**record, "own_turns": [engine_id]} for name, record in current[key[0]].items()}})
    reads.clear()
    follower._rests.clear()
    assert follower.wake(paths=path)[0] is True
    assert reads == [1]
    texts = _texts(store, session_id)
    assert len(texts) == 4 and "question 1" in texts[2] and "answer 1" in texts[3]
    follower.wake(everything=True)
    assert _texts(store, session_id) == texts and len(store.list_sessions(limit=5)) == 1


def test_a_conversation_wanted_whole_is_read_again_in_the_same_wake(tmp_path, make_store, monkeypatch) -> None:
    source, store = _Claude(tmp_path), make_store()
    follower = _follower(tmp_path, store, claude_homes=[source.apps.claude_home])
    follower.claude_apps = [source.apps.claude_app]
    source.write([0])
    follower.wake(everything=True)
    [session_id] = follower.sessions_changed
    source.write([0, 1])
    wanted, sync = [], bring.sync

    def another_was_faster(found, **kw):
        if not wanted:
            sync(source.items(), store=store)
            source.write([0, 1, 2])
        rows = sync(found, **kw)
        wanted.append([row["status"] for row in rows])
        return rows

    monkeypatch.setattr(bring, "sync", another_was_faster)
    follower.wake(everything=True)
    assert wanted == [["wanted"], ["appended"]] and len(_texts(store, session_id)) == 6


def test_nothing_more_is_read_once_the_worker_is_stopping(tmp_path, make_store, monkeypatch) -> None:
    source = _Antigravity(tmp_path)
    source.write([0])
    follower = _follower(tmp_path, make_store(), antigravity_homes=[source.home])
    monkeypatch.setattr(live.stopping, "requested", lambda: True)
    monkeypatch.setattr(bring, "read_parts", lambda *_args, **_kw: pytest.fail("read while stopping"))
    assert follower.wake(everything=True)[0] is False


def test_the_part_written_before_a_later_one_fails_is_told_of(tmp_path, make_store, monkeypatch) -> None:
    store, sync, told, tried = make_store(), bring.sync, [], []

    def session(name):
        return ExternalSession(ANTIGRAVITY, name, tmp_path / name, turns=[
            Turn("go on", timestamp=1.0, blocks=[{"type": "text", "text": name}])])

    listed = [app_sync.Item(ANTIGRAVITY, name, "", None, 1000.0, lambda name=name: session(name)) for name in "abc"]
    monkeypatch.setattr(app_sync, "listing", lambda agent, **_homes: listed if agent == ANTIGRAVITY else [])
    monkeypatch.setattr(live, "READ_CHARACTERS", 1)  # each conversation is a part of its own

    def second_fails(found, **kw):
        tried.append(1)
        if len(tried) == 2:
            raise TimeoutError("the disk did not answer")
        return sync(found, **kw)

    monkeypatch.setattr(bring, "sync", second_fails)
    follower = _follower(tmp_path, store)
    monkeypatch.setattr(follower.writer, "removals", lambda _standing: set())
    monkeypatch.setattr(live, "sync_enabled", lambda: True)

    async def follow():
        stop = asyncio.Event()

        def notify(ids):
            told.append(ids)
            stop.set()

        await asyncio.wait_for(live.run(stop, notify, follower=follower), 10)

    asyncio.run(follow())
    [row] = store.list_sessions(limit=5)
    assert told == [{row["id"]}]


class _Clock:
    """Time that passes only when the test says so, CPU time apart from the clock's."""

    def __init__(self) -> None:
        self.now, self.cpu = 1000.0, 0.0

    def monotonic(self) -> float:
        return self.now

    def thread_time(self) -> float:
        return self.cpu

    def burn(self, seconds: float) -> None:
        self.now += seconds
        self.cpu += seconds

    time = staticmethod(time.time)


@pytest.mark.parametrize("cost", [0.3, 4.0])
def test_a_costly_conversation_keeps_its_rest_while_all_others_are_checked(cost, tmp_path, make_store, monkeypatch) -> None:
    clock, reads, store = _Clock(), [], make_store()
    monkeypatch.setattr(live, "time", clock)
    monkeypatch.setattr("openprogram.state.store.session.external_import.reading.time", clock)
    log = tmp_path / "costly.jsonl"
    log.touch()

    def costly():
        clock.burn(cost)
        reads.append(1)
        return ExternalSession(ANTIGRAVITY, "costly", log, turns=[
            Turn("go on", timestamp=1.0, blocks=[{"type": "text", "text": "word " * len(reads)}])])

    def idle(name):
        return ExternalSession(ANTIGRAVITY, name, tmp_path / name)

    listed = [app_sync.Item(ANTIGRAVITY, "costly", "", None, time.time(), costly, log=log)]
    listed += [app_sync.Item(ANTIGRAVITY, f"idle-{n}", "", None, 1000.0 + n, lambda n=n: idle(f"idle-{n}")) for n in range(400)]
    monkeypatch.setattr(app_sync, "listing", lambda agent, **_homes: listed if agent == ANTIGRAVITY else [])
    follower = _follower(tmp_path, store)
    follower.batch_size = live.SYNC_BATCH_SIZE
    follower.files = SimpleNamespace(of=lambda path: (ANTIGRAVITY, None, str(path)), held=[])
    monkeypatch.setattr(follower.writer, "removals", lambda _standing: set())

    def follow(seconds):
        """Wakes a second apart, the conversation written before each, everything read every minute."""
        began, last_full = clock.now, float("-inf")
        while clock.now - began < seconds:
            woke = clock.now
            with open(log, "a", encoding="utf-8") as fh:
                fh.write("x")
            everything = woke - last_full >= live.RECONCILE_SECONDS
            last_full = woke if everything else last_full
            follower.wake(everything, {str(log)})
            clock.now = max(clock.now, woke + live.MIN_WAKE_INTERVAL_SECONDS)
        return clock.now - began

    follow(100)  # the first import, and the two readings that show what this one costs
    reads.clear()
    cpu = clock.cpu
    elapsed = follow(600)
    assert len(reads) > 5
    assert (clock.cpu - cpu) / elapsed < 0.1


# -- The import asked for by hand --------------------------------------------------------------


def test_an_import_reads_its_transcripts_before_it_locks_the_conversation(tmp_path, make_store, monkeypatch) -> None:
    source, store = _Claude(tmp_path), make_store()
    source.write([0])
    homes = {"claude-code": source.apps.claude_home, "codex": tmp_path / "none"}
    monkeypatch.setattr(service, "_project_for", lambda _cwd: None)
    held, read_in_lock = [], []
    lock, read = SessionStore._head_file_lock, service._read

    @contextlib.contextmanager
    def locked(self, *args, **kw):
        with lock(self, *args, **kw):
            held.append(True)
            try:
                yield
            finally:
                held.pop()

    monkeypatch.setattr(SessionStore, "_head_file_lock", locked)
    monkeypatch.setattr(service, "_read", lambda *args: read_in_lock.append(bool(held)) or read(*args))

    def run():
        return service.import_transcripts(["claude-code"], homes=homes, store=store, agent_id="main")

    [first] = run()
    source.write([0, 1])
    [second] = run()
    assert (first["status"], second["status"]) == ("created", "appended") and read_in_lock == [False, False]
    assert run()[0]["status"] == "unchanged" and len(read_in_lock) == 2

    # The sync writes the conversation between the reading and the lock: it is read again.
    source.write([0, 1, 2])
    transcript = source.apps.claude_home / "projects" / "-work-repo" / "cli-1.jsonl"
    os.utime(transcript, (1, 1))  # so the last message does not count as seen

    def overtaken(*args):
        news = read(*args)
        if len(read_in_lock) == 2:
            _sync(source.items(), store, refresh={("claude-code", "cli-1")})
        read_in_lock.append(bool(held))
        return news

    monkeypatch.setattr(service, "_read", overtaken)
    [third] = run()
    assert read_in_lock[2:] == [False, False] and third["status"] == "unchanged"
    assert third["session_id"] == first["session_id"] and len(_texts(store, first["session_id"])) == 6
    assert len(store.list_sessions(limit=5)) == 1
