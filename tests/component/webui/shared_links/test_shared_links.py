"""Links to a conversation or a page: made by the owner's calls, opened through ``ShareApp``."""
from __future__ import annotations

import asyncio
import re
import socket
import time

import httpx
import pytest
from fastapi import FastAPI

from openprogram.interfaces.server import share_app, share_listener
from openprogram.interfaces.server.routes.files import shares as routes
from openprogram.operations.sharing import reach, records, snapshots
from openprogram.state.store import SessionStore

PHONE = "192.168.1.77"
END_DELETED = share_listener._end_deleted


@pytest.fixture
def state(tmp_path, monkeypatch):
    """An empty data folder, a store in it, and a computer on a local network."""
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda *_a, **_k: tmp_path / "state")
    monkeypatch.setattr(records, "_kept", None)
    monkeypatch.setattr(share_app, "_tries", {})
    monkeypatch.setattr(share_listener, "_state", None)
    monkeypatch.setattr(share_listener, "_end_deleted", lambda: None)
    monkeypatch.setattr(snapshots, "_held_keys", lambda: {"provider-key-of-this-computer"})
    monkeypatch.setattr(reach, "here", lambda: reach.Reach(lan="127.0.0.1"))
    monkeypatch.setattr(reach, "signature", lambda: ("home",))
    store = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.state.store.current.current_store", lambda: store)
    monkeypatch.setattr("openprogram.state.attachments.readable_roots", lambda _session=None: [tmp_path / "work"])
    (tmp_path / "work").mkdir()
    yield store
    store.close()


@pytest.fixture
def owner(state, monkeypatch):
    app = FastAPI()
    routes.register(app)
    monkeypatch.setattr(routes, "require_owner_route", lambda request, scope="*": ({}, None))
    return app


def _conversation(store, work, *, private=False):
    store.create_session("s1", "main", title="Trip plan", private=private or None)
    picture = work / "map.png"
    picture.write_bytes(b"\x89PNG picture")
    store.append_message("s1", {"id": "u1", "role": "user", "content": "The key idea? See [attachment: map.png (png, 1 KB) @json "
                                + f'"{picture.as_posix()}"]'})
    store.append_message("s1", {"id": "a1", "role": "assistant", "content": "**Go by train.**", "predecessor": "u1"})
    store.append_message("s1", {"id": "t1", "role": "tool", "content": "DB_PASSWORD=kX83hHs73hsQz", "caller": "a1",
                                "function": "read_env", "extra": {"tool_use": {"arguments": {"path": ".env"}}}})
    store.append_message("s1", {"id": "u2", "role": "user", "content": "And provider-key-of-this-computer?", "predecessor": "a1"})
    store.append_message("s1", {"id": "a2", "role": "assistant", "content": "kX83hHs73hsQz stays here.", "predecessor": "u2"})


async def _call(app, method, path, **options):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18100") as client:
        return await client.request(method, path, **options)


async def _visit(path, method="GET", *, way="lan", client=PHONE, **options):
    transport = httpx.ASGITransport(app=share_app.ShareApp(way), client=(client, 5000))
    async with httpx.AsyncClient(transport=transport, base_url="http://192.168.1.20:18190") as visitor:
        return await visitor.request(method, path, **options)


def _path(share) -> str:
    return re.sub(r"^https?://[^/]+", "", share["links"][0]["url"])


async def _made(app, **body):
    answer = await _call(app, "POST", "/api/shares", json=body)
    assert answer.status_code == 200, answer.text
    return answer.json()["share"]


def _run(work):
    async def scene():
        try:
            await work()
        finally:
            await share_listener.stop()
    asyncio.run(scene())


def test_a_conversation_is_shared_without_what_was_not_chosen_and_without_secrets(owner, state, tmp_path):
    _conversation(state, tmp_path / "work")

    async def scene():
        share = await _made(owner, session_id="s1")
        page = await _visit(_path(share))
        assert page.status_code == 200 and "<strong>Go by train.</strong>" in page.text
        assert "The key idea?" in page.text, "a word before 'idea' is no secret"
        for hidden in ("read_env", "files/1", "kX83hHs73hsQz", "provider-key-of-this-computer", "s1<", str(tmp_path)):
            assert hidden not in page.text
        assert "map.png" in page.text and share["secrets_removed"] == 2 and share["files"] == 0
        assert "set-cookie" not in page.headers and "script" not in page.headers["content-security-policy"]
        listing = (await _call(owner, "GET", "/api/shares")).json()["shares"]
        assert [(row["title"], row["views"]) for row in listing] == [("Trip plan", 1)]
        # Reading ahead and looking are not views.
        await _visit(_path(share), headers={"Sec-Purpose": "prefetch"})
        await _visit(_path(share), "HEAD")
        assert (await _call(owner, "GET", "/api/shares")).json()["shares"][0]["views"] == 1
    _run(scene)


def test_what_is_chosen_is_in_the_copy_and_only_up_to_the_message(owner, state, tmp_path):
    _conversation(state, tmp_path / "work")

    async def scene():
        share = await _made(owner, session_id="s1", head_id="a1", tools=True, files=True, language="zh")
        page = await _visit(_path(share))
        assert "read_env" in page.text and "stays here" not in page.text and 'lang="zh-CN"' in page.text
        assert "kX83hHs73hsQz" not in page.text and share["messages"] == 2 and share["names"] == ["map.png"]
        picture = await _visit(_path(share) + "files/1/map.png")
        assert picture.content == b"\x89PNG picture" and picture.headers["content-type"] == "image/png"
        for outside in ("files/1/../../../shares.json", "..%2f..%2fshares.json", "files/2/x", "files"):
            assert (await _visit(_path(share) + outside)).status_code == 404
    _run(scene)


def test_files_the_conversation_keeps_are_shared_and_no_others_of_the_computer(owner, state, tmp_path, monkeypatch):
    """An attachment lies in OpenProgram's own folder, beside the other conversations."""
    from openprogram.operations.sharing.conversation_files import ConversationFiles
    from openprogram.state import attachments
    from openprogram.state.store.session.files.placement import conversations_of

    chats = conversations_of(tmp_path / "state" / "projects")
    store = SessionStore(tmp_path / "state" / "projects")
    monkeypatch.setattr("openprogram.state.store.current.current_store", lambda: store)
    work = tmp_path / "work"
    monkeypatch.setattr(attachments, "readable_roots", lambda _session=None: [chats.resolve(), work])
    for session in ("s1", "s2"):
        store.create_session(session, "main", title=session)
        store.append_message(session, {"id": f"{session}-u", "role": "user", "content": "hello"})
    own, other = (next(chats.glob(f"*{session}*")) / "files" for session in ("s1", "s2"))
    for folder in (own, other, work / ".private", work / "notes"):
        folder.mkdir(parents=True, exist_ok=True)
    kept = {name: own / (digit * 64 + ending) for digit, (name, ending) in zip("abcd", (
        ("plan: a?.txt", ".txt"), ("id_rsa", ""), ("report.html", ".html"), ("setup.service", ".service")), strict=True)}
    kept["plan: a?.txt"].write_text("DB_PASSWORD=kX83hHs73hsQz\n", encoding="utf-16")
    kept["id_rsa"].write_text("a key", encoding="utf-8")
    kept["report.html"].write_text("<title>Sales &amp; costs</title><img src=x.png>", encoding="utf-8")
    kept["setup.service"].write_text("DB_PASSWORD=kX83hHs73hsQz\n", encoding="utf-8")
    others = [other / ("e" * 64 + ".txt"), work / ".private" / "diary.txt"]
    for path in others:
        path.write_text("not for a visitor", encoding="utf-8")
    (work / "notes" / "day.txt").write_text("in the project", encoding="utf-8")
    named = [*((name, path) for name, path in kept.items()), (others[1].name, others[1]), ("day.txt", work / "notes" / "day.txt")]
    store.append_message("s1", {"id": "u2", "role": "user", "predecessor": "s1-u", "content": " ".join(
        f'[attachment: {name} (txt, 1 KB) @json "{path.as_posix()}"]' for name, path in named)
        # A link: an attachment of another conversation that is sent on becomes one of this conversation.
        + f" [theirs]({others[0].as_posix()})"})

    async def scene():
        share = await _made(owner, session_id="s1", files=True)
        assert share["names"] == ["plan_ a_.txt", "report.html", "setup.service", "day.txt"] and share["left_out"] == 2
        assert not ConversationFiles("s1").admitted(others[0], others[0].name)
        text = await _visit(_path(share) + "files/1/plan_%20a_.txt")
        assert "[secret removed]" in text.content.decode("utf-16")
        assert "kX83hHs73hsQz" not in (await _visit(_path(share) + "files/3/setup.service")).text
        page = await _made(owner, kind="page", session_id="s1", path=str(kept["report.html"]), folder=True)
        assert page["title"] == "Sales & costs" and page["files"] == 1 and page["missing"] == ["x.png"]
        assert (await _visit(_path(page))).status_code == 200
    try:
        _run(scene)
    finally:
        store.close()


def test_a_copy_no_link_has_is_deleted_and_one_being_made_is_not(owner, state, tmp_path):
    _conversation(state, tmp_path / "work")

    async def scene():
        share = await _made(owner, session_id="s1")
        cut_off, being_made, old = (records.folder() / name for name in ("0" * 16, "1" * 16, f"{share['id']}/before"))
        for folder in (cut_off, being_made, old):
            folder.mkdir()
        with records.making(being_made.name):
            await share_listener.apply()
        assert not cut_off.exists() and being_made.exists() and not old.exists()
        assert (await _visit(_path(share))).status_code == 200
    _run(scene)


def test_the_copy_changes_when_the_owner_updates_it(owner, state, tmp_path):
    _conversation(state, tmp_path / "work")

    async def scene():
        share = await _made(owner, session_id="s1")
        state.append_message("s1", {"id": "u3", "role": "user", "content": "One more thing", "predecessor": "a2"})
        assert "One more thing" not in (await _visit(_path(share))).text
        updated = (await _call(owner, "POST", f"/api/shares/{share['id']}/update")).json()["share"]
        assert _path(updated) == _path(share) and updated["views"] == 1
        assert "One more thing" in (await _visit(_path(share))).text
        assert len(list((records.folder() / share["id"]).iterdir())) == 1
    _run(scene)


def test_a_password_opens_the_link_for_the_visitor_who_gave_it(owner, state, tmp_path, monkeypatch):
    _conversation(state, tmp_path / "work")
    monkeypatch.setattr(share_app, "_VISITOR_TRIES", 3)

    async def scene():
        accented = await _made(owner, session_id="s1", password="caf\u00e9 noir")
        assert (await _visit(_path(accented) + "_password", "POST", data={"password": "cafe\u0301 noir"})).status_code == 303
        share = await _made(owner, session_id="s1", password="open sesame", files=True)
        asked = await _visit(_path(share), headers={"Accept-Language": "zh-CN"})
        assert asked.status_code == 401 and "密码" in asked.text and "Trip plan" not in asked.text
        assert (await _visit(_path(share) + "files/1/map.png")).status_code == 401
        assert "open sesame" not in (records.folder() / "shares.json").read_text(encoding="utf-8")
        form = _path(share) + "_password"
        right = await _visit(form, "POST", data={"password": "open sesame"})
        inside = right.headers["location"]
        assert right.status_code == 303 and "Go by train" in (await _visit(inside)).text
        assert (await _visit(inside + "files/1/map.png")).status_code == 200
        for made_up in ("_g/%C2%B2.aaa/", "_g/1999999999.%C3%A9/"):
            assert (await _visit(_path(share) + made_up)).headers["location"] == _path(share)
        # The address is of no use to another device, nor after the password changed.
        assert (await _visit(inside, client="192.168.1.99")).headers["location"] == _path(share)
        assert (await _visit(form, "POST", data={"password": "no"})).status_code == 403
        changed = await _call(owner, "PATCH", f"/api/shares/{share['id']}", json={"password": "another"})
        assert changed.json()["share"]["password"] is True and (await _visit(inside)).status_code == 303
        codes = [(await _visit(form, "POST", data={"password": "no"})).status_code for _ in range(3)]
        assert codes == [403, 403, 429]
        assert (await _call(owner, "PATCH", f"/api/shares/{share['id']}", json={"password": ""})).json()["share"]["password"] is False
        assert (await _visit(_path(share))).status_code == 200
    _run(scene)


def test_who_can_open_it(owner, state, tmp_path):
    _conversation(state, tmp_path / "work")

    async def scene():
        path = _path(await _made(owner, session_id="s1"))
        assert (await _visit(path)).status_code == 200
        # A router that forwards a port, another way than the chosen one, and anything but a link.
        assert (await _visit(path, client="203.0.113.9")).status_code == 404
        assert (await _visit(path, way="tailnet", client="100.64.0.9")).status_code == 404
        assert (await _visit(path, way="builtin", client="127.0.0.1")).status_code == 404
        for other in ("/", "/api/shares", "/api/sessions", "/share/", "/share/" + "x" * 32 + "/"):
            answer = await _visit(other)
            assert answer.status_code == 404 and "This link does not open" in answer.text
        assert (await _visit(path, "DELETE")).status_code == 404
    _run(scene)


def test_a_link_ends_with_its_time(owner, state, tmp_path, monkeypatch):
    _conversation(state, tmp_path / "work")

    async def scene():
        short = await _made(owner, session_id="s1", hours=1)
        monkeypatch.setattr(records, "time", type("Later", (), {"time": staticmethod(lambda: time.time() + 3700)}))
        assert (await _visit(_path(short))).status_code == 404
    _run(scene)


def test_ended_links_leave_nothing(owner, state, tmp_path):
    _conversation(state, tmp_path / "work")

    async def scene():
        first, second, third = [await _made(owner, session_id="s1", hours=None) for _ in range(3)]
        assert first["expires_at"] is None and len({_path(first), _path(second), _path(third)}) == 3
        assert (await _call(owner, "DELETE", f"/api/shares/{first['id']}")).status_code == 200
        assert (await _call(owner, "DELETE", f"/api/shares/{first['id']}")).status_code == 404
        assert (await _visit(_path(first))).status_code == 404 and not (records.folder() / first["id"]).exists()
        await share_listener.conversations_deleted("another", "s1")
        assert (await _visit(_path(second))).status_code == 404
        fourth = await _made(owner, session_id="s1")
        assert (await _call(owner, "DELETE", "/api/shares")).json()["shares"] == []
        assert (await _visit(_path(fourth))).status_code == 404 and not share_listener.origins()
    _run(scene)


@pytest.mark.parametrize(("body", "code", "status"), [
    ({"session_id": "none"}, "no_conversation", 404), ({"session_id": "s1", "head_id": "gone"}, "no_message", 404),
    ({"session_id": "s1", "ways": []}, "bad_ways", 400), ({"session_id": "s1", "ways": ["internet"]}, "bad_ways", 400),
    ({"session_id": "s1", "hours": 0}, "bad_time", 400), ({"session_id": "s1", "password": "47118"}, "short_password", 400),
    ({"session_id": "s1", "password": "a" * 201}, "long_password", 400), ({"kind": "page", "path": "C:/a\0.html"}, "not_shareable", 403),
    ({"session_id": "s1", "ways": ["tailnet"]}, "no_network", 409), ({"kind": "disk"}, "bad_kind", 400),
    ({"kind": "page", "path": "notes.txt"}, "not_shareable", 403)])
def test_refusals_say_why_and_keep_nothing(owner, state, tmp_path, body, code, status):
    _conversation(state, tmp_path / "work")

    async def scene():
        answer = await _call(owner, "POST", "/api/shares", json=body)
        assert (answer.status_code, answer.json()["code"]) == (status, code), answer.text
        assert re.search("[\u4e00-\u9fff]", answer.json()["message_zh"])
        assert not records.active() and not [path for path in records.folder().glob("*") if path.is_dir()]
    _run(scene)


def test_a_private_chat_and_an_empty_conversation_are_refused(owner, state, tmp_path):
    state.create_session("empty", "main")
    state.create_session("p1", "main", private=True)
    state.append_message("p1", {"id": "u", "role": "user", "content": "hush"})

    async def scene():
        for session, code in (("empty", "empty"), ("p1", "private")):
            assert (await _call(owner, "POST", "/api/shares", json={"session_id": session})).json()["code"] == code
    _run(scene)


def test_an_api_key_and_a_client_of_one_conversation_are_refused(state):
    app = FastAPI()
    routes.register(app)

    async def scene():
        for method, path in (("GET", "/api/shares"), ("POST", "/api/shares"), ("DELETE", "/api/shares"),
                             ("PATCH", "/api/shares/x"), ("DELETE", "/api/shares/x"), ("POST", "/api/shares/x/update")):
            options = {"json": {}} if method in ("POST", "PATCH") else {}
            assert (await _call(app, method, path, **options)).status_code == 401
    _run(scene)


def test_a_page_runs_from_its_copy(owner, state, tmp_path):
    site = tmp_path / "work" / "site"
    (site / "assets").mkdir(parents=True)
    (site / "index.html").write_text(
        '<!doctype html><head><title>Notes</title><script type="module" src="/assets/app.js"></script>'
        '<link rel="stylesheet" href="assets/app.css"></head><img src="lost.png">', encoding="utf-8")
    (site / "assets" / "app.js").write_text('import "./part.js"; fetch("data.json"); localStorage.x = 1; const password = "kX83hHs73hsQz"', encoding="utf-8")
    (site / "assets" / "part.js").write_text("export {}", encoding="utf-8")
    (site / "assets" / "app.css").write_text("body{background:url(../back.png)}", encoding="utf-8")
    (site / "back.png").write_bytes(b"png")
    (site / "data.json").write_text("[]", encoding="utf-8")
    (site / ".env").write_text("SECRET=1", encoding="utf-8")
    (site / "unnamed.txt").write_text("not named", encoding="utf-8")

    async def scene():
        share = await _made(owner, kind="page", path=str(site / "index.html"))
        assert sorted(share["names"]) == ["assets/app.css", "assets/app.js", "assets/part.js", "back.png", "data.json", "index.html"]
        assert share["title"] == "site" and share["missing"] == ["lost.png"] and share["secrets_removed"] == 1
        page = await _visit(_path(share))
        assert 'src="assets/app.js"' in page.text and "sandbox allow-scripts" in page.headers["content-security-policy"]
        assert "allow-same-origin" not in page.headers["content-security-policy"]
        assert page.text.index("sessionStorage") < page.text.index("app.js")
        script = await _visit(_path(share) + "assets/app.js", headers={"Origin": "null"})
        assert script.headers["content-type"].startswith("text/javascript") and script.headers["access-control-allow-origin"] == "*"
        assert "kX83hHs73hsQz" not in script.text
        whole = await _made(owner, kind="page", path=str(site / "index.html"), folder=True)
        assert "unnamed.txt" in whole["names"] and ".env" not in whole["names"]
    _run(scene)


def test_a_page_below_the_files_it_names_opens_at_its_own_place(owner, state, tmp_path):
    work = tmp_path / "work"
    (work / "docs").mkdir()
    (work / "style.css").write_text("p{}", encoding="utf-8")
    (work / "docs" / "guide one.html").write_text('<link href="../style.css"><a href="../../outside.html">x</a>', encoding="utf-8")
    (tmp_path / "outside.html").write_text("outside", encoding="utf-8")

    async def scene():
        share = await _made(owner, kind="page", session_id="s1", path=str(work / "docs" / "guide one.html"))
        moved = await _visit(_path(share))
        assert moved.headers["location"] == _path(share) + "docs/guide%20one.html"
        assert (await _visit(moved.headers["location"])).status_code == 200
        assert (await _visit(_path(share) + "style.css")).text == "p{}" and "outside.html" not in str(share["names"])
        assert (await _call(owner, "GET", "/api/shares")).json()["shares"][0]["views"] == 1
    _run(scene)


def test_the_listener_runs_only_while_there_is_a_link(owner, state, tmp_path, monkeypatch):
    """A real connection, on a port another program does not have."""
    _conversation(state, tmp_path / "work")
    monkeypatch.setattr(reach, "in_lan", lambda address: address == "127.0.0.1")
    taken = socket.socket()
    taken.bind(("127.0.0.1", 0))
    taken.listen()
    monkeypatch.setattr(share_listener, "PORT_OFFSET", taken.getsockname()[1] - 18100)

    async def scene():
        assert share_listener.origins() == {}
        share = await _made(owner, session_id="s1")
        url = share["links"][0]["url"]
        assert url.startswith("http://127.0.0.1:") and f":{taken.getsockname()[1]}/" not in url
        async with httpx.AsyncClient(trust_env=False) as visitor:
            assert "Go by train" in (await visitor.get(url)).text
            assert (await visitor.get(url.partition("/share/")[0] + "/api/shares")).status_code == 404
            # The same port after a restart, so a link that was sent keeps its address.
            await share_listener.stop()
            monkeypatch.setattr(share_listener, "_state", None)
            with pytest.raises(httpx.TransportError):
                await visitor.get(url)
            await share_listener.apply()
            assert (await visitor.get(url)).status_code == 200
            await _call(owner, "DELETE", "/api/shares")
            with pytest.raises(httpx.TransportError):
                await visitor.get(url)
    try:
        _run(scene)
    finally:
        taken.close()


def test_the_listener_moves_with_the_network_and_ends_a_link_in_time(owner, state, tmp_path, monkeypatch):
    _conversation(state, tmp_path / "work")
    monkeypatch.setattr(share_listener, "_LOOK_SECONDS", 0.05)
    network = {"address": "127.0.0.1"}
    monkeypatch.setattr(reach, "here", lambda: reach.Reach(lan=network["address"]))
    monkeypatch.setattr(reach, "signature", lambda: (network["address"],))

    async def until(wanted):
        for _ in range(600):
            if wanted():
                return
            await asyncio.sleep(0.02)
        raise AssertionError(share_listener.origins())

    async def scene():
        share = await _made(owner, session_id="s1")
        network["address"] = ""
        await until(lambda: not share_listener.origins())
        assert (await _call(owner, "GET", "/api/shares")).json()["shares"][0]["links"] == [{"way": "lan", "url": ""}]
        network["address"] = "127.0.0.1"
        await until(lambda: "lan" in share_listener.origins())
        records.change(share["id"], lambda held: setattr(held, "expires_at", time.time() + 0.1))
        await until(lambda: not share_listener.origins())
        assert not (records.folder() / share["id"]).exists()
    _run(scene)


def test_deleting_a_conversation_ends_its_links_also_when_no_worker_ran(owner, state, tmp_path, monkeypatch):
    _conversation(state, tmp_path / "work")

    async def scene():
        first = await _made(owner, session_id="s1")
        await share_listener.conversations_deleted("another", "s1")
        assert (await _visit(_path(first))).status_code == 404 and records.active() == []
        second = await _made(owner, session_id="s1")
        monkeypatch.setattr("openprogram.interfaces.server.server._session_deleted", lambda session: session == "s1")
        await asyncio.to_thread(END_DELETED)
        assert (await _visit(_path(second))).status_code == 404 and records.active() == []
    _run(scene)


def test_a_link_ends_soon_after_a_workspace_with_its_conversation_was_removed(owner, state, tmp_path, monkeypatch):
    from openprogram.state.store.session.files.placement import is_deleted

    _conversation(state, tmp_path / "work")
    monkeypatch.setattr(share_listener, "_LOOK_SECONDS", 0.05)
    monkeypatch.setattr(share_listener, "_end_deleted", END_DELETED)
    monkeypatch.setattr("openprogram.interfaces.server.server._session_deleted", lambda session: is_deleted(state.root_path, session))

    async def scene():
        share = await _made(owner, session_id="s1")
        assert (await _visit(_path(share))).status_code == 200
        # The purge asks the store alone, as the command line does.
        await asyncio.to_thread(state.delete_session, "s1")
        for _ in range(600):
            if not records.active():
                break
            await asyncio.sleep(0.02)
        assert (await _visit(_path(share))).status_code == 404 and not (records.folder() / share["id"]).exists()
    _run(scene)


def test_a_browser_that_prints_nothing_is_followed_by_the_next(monkeypatch, tmp_path):
    from openprogram.host.resources import page_pdf

    tried = []

    def printed(program, _page):
        tried.append(program)
        if program == "chrome":
            raise RuntimeError("chrome wrote no PDF")
        return b"%PDF"

    monkeypatch.setattr(page_pdf, "_print", printed)
    monkeypatch.setattr(page_pdf, "browser_programs", lambda: ["chrome", "msedge"])
    assert page_pdf.print_pdf("<p>") == b"%PDF" and tried == ["chrome", "msedge"]
    monkeypatch.setattr(page_pdf, "browser_programs", lambda: ["chrome"])
    with pytest.raises(RuntimeError, match="wrote no PDF"):
        page_pdf.print_pdf("<p>")
    monkeypatch.setattr(page_pdf, "browser_programs", lambda: [])
    with pytest.raises(page_pdf.NoBrowser):
        page_pdf.print_pdf("<p>")
    # Ubuntu's Chromium reads no page in /tmp.
    monkeypatch.setattr(page_pdf.sys, "platform", "linux")
    monkeypatch.setattr(page_pdf.Path, "home", lambda: tmp_path)
    assert page_pdf._workplace("/snap/bin/chromium") == str(tmp_path / "snap" / "chromium" / "common")
    assert page_pdf._workplace("/usr/bin/google-chrome") is None


def test_a_conversation_as_a_pdf_and_without_a_browser_for_it(state, tmp_path, monkeypatch):
    from openprogram.host.resources import page_pdf
    from openprogram.interfaces.server.routes.files import export

    _conversation(state, tmp_path / "work")
    app = FastAPI()
    export.register(app)
    monkeypatch.setattr(export, "authorize_session_request", lambda *_a: ({}, None))
    monkeypatch.setattr(export, "limited_access", lambda _scope: False)  # as the owner
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: state)
    printed = []
    monkeypatch.setattr(page_pdf, "print_pdf", lambda page: printed.append(page) or b"%PDF-1.7")

    async def scene():
        answer = await _call(app, "GET", "/api/sessions/s1/export?format=pdf&language=zh")
        assert answer.content == b"%PDF-1.7" and answer.headers["content-type"] == "application/pdf"
        assert 'filename="s1.pdf"' in answer.headers["content-disposition"]
        assert "filename*=UTF-8''Trip%20plan.pdf" in answer.headers["content-disposition"]
        # The page is one file, with the pictures of its messages inside.
        assert '<img src="data:image/png;base64,' in printed[0]
        text = await _call(app, "GET", "/api/sessions/s1/export")
        assert "map.png" in text.text and "data:" not in text.text
        assert "Go by train." in printed[0] and "kX83hHs73hsQz" not in printed[0] and '<details class="call" open>' in printed[0]

        def none(_page):
            raise page_pdf.NoBrowser
        monkeypatch.setattr(page_pdf, "print_pdf", none)
        answer = await _call(app, "GET", "/api/sessions/s1/export?format=pdf")
        assert answer.status_code == 409 and answer.json()["code"] == "no_browser"
        assert (await _call(app, "GET", "/api/sessions/s1/export?format=docx")).status_code == 400
    _run(scene)
