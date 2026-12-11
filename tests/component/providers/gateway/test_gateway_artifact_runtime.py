"""An artifact page's runtime capabilities, its viewer's shell, its app
files and its reader's copy on the gateway.

After yetone/magpie ``internal/gateway/artifacts_api_test.go``,
``artifacts_app_test.go``, ``artifacts_assets_test.go``,
``artifacts_comments_test.go``, ``artifacts_send_test.go``,
``artifacts_sample_test.go``, ``artifacts_tts_test.go``,
``artifacts_dictation_test.go``, ``artifacts_pagefiles_test.go``,
``artifacts_room_test.go``, ``artifacts_self_test.go`` and
``internal/artifact/svg_test.go`` (MIT License, Copyright (c) yetone).
Agents, models, speech engines and subprocesses are stood in for;
everything is written under the test's own state folder.
"""
from __future__ import annotations

import asyncio
import base64
import json
import struct
import time
import zlib

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

BASE = "http://127.0.0.1:18100"
PAGE = b"<!doctype html><html><head><title>Lunch poll</title></head><body>hi</body></html>"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    from openprogram.models.gateway.artifacts import store as artifact_store
    return artifact_store


@pytest.fixture
def client(state, monkeypatch):
    from openprogram.interfaces.server.routes import gateway
    from openprogram.models.gateway.mcp import serve as mcp_serve
    monkeypatch.setattr(mcp_serve, "local", lambda request: True)
    app = FastAPI()
    gateway.register(app)
    return TestClient(app, base_url=BASE)


def _art(store, caps=None, **kw):
    return store.publish(page=PAGE, capabilities=caps, agent=kw.pop("agent", "claude-code"), **kw)


def _post(client, ident, what, body, **kw):
    return client.post(f"/gateway/artifacts/{ident}/_api/{what}", content=json.dumps(body),
                       headers={"Content-Type": "text/plain", "Origin": "null"}, **kw)


# The frame and the reader (serveArtifact, artifactShell, SharedRuntime)

def test_a_tab_gets_the_shell_which_frames_the_page(client, state) -> None:
    from openprogram.models.gateway.artifacts import page as artifact_page
    a = _art(state, {"comments": {}, "tts": {}})
    shell = client.get(f"/gateway/artifacts/{a.id}/?x=1", headers={"Sec-Fetch-Dest": "document",
                                                                  "Sec-Fetch-Mode": "navigate"})
    assert shell.status_code == 200 and shell.headers["cache-control"] == "no-store"
    csp = shell.headers["content-security-policy"]
    nonce = csp.split("'nonce-", 1)[1].split("'", 1)[0]
    assert csp == artifact_page.shell_csp(nonce) and "frame-ancestors 'none'" in csp
    body = shell.text
    assert f'<script nonce="{nonce}">' in body and '<iframe id="page"' in body
    assert state.shell_token(a.id) in body and state.page_token(a.id) not in body
    assert f'"src":"/gateway/artifacts/{a.id}/?x=1"' in body and "app-icon-192.png" in body
    assert "access-control-allow-origin" not in shell.headers
    # the frame's request gets the page, with the runtime and its token
    frame = client.get(f"/gateway/artifacts/{a.id}/", headers={"Sec-Fetch-Dest": "iframe",
                                                              "Sec-Fetch-Mode": "navigate"})
    assert frame.headers["content-security-policy"] == artifact_page.PAGE_CSP
    assert state.page_token(a.id) in frame.text and '"tts":{}' in frame.text
    # a pinned version's shell installs nothing
    pinned = client.get(f"/gateway/artifacts/{a.id}@1/", headers={"Sec-Fetch-Dest": "document"})
    assert 'rel="manifest"' not in pinned.text and '"pinned":true' in pinned.text


def test_another_computer_reads_the_page_alone(client, state, monkeypatch) -> None:
    from openprogram.models.gateway.mcp import serve as mcp_serve
    a = _art(state, {"db": {}, "comments": {}})
    monkeypatch.setattr(mcp_serve, "local", lambda request: False)
    page = client.get(f"/gateway/artifacts/{a.id}/", headers={"Sec-Fetch-Dest": "document",
                                                             "Host": "laptop.tailnet.example"})
    assert page.status_code == 200 and '"shared":true' in page.text and '"caps":{}' in page.text
    assert state.page_token(a.id) not in page.text and state.shell_token(a.id) not in page.text
    assert '<iframe id="page"' not in page.text
    assert client.get(f"/gateway/artifacts/{a.id}/_api/app.webmanifest").status_code == 404
    assert _post(client, a.id, "db", {"t": state.page_token(a.id), "op": "get", "path": "a/b"}).status_code == 404


def test_a_fragment_is_served_as_a_whole_document() -> None:
    from openprogram.models.gateway.artifacts import page as artifact_page
    assert artifact_page.served(b"<p>x</p>").startswith(b"<!doctype html>\n<html><head><meta charset")
    assert b"<title>Artifact</title>" in artifact_page.served(b"<p>x</p>")
    assert artifact_page.served(b"<html><p>x</p></html>") == b"<!doctype html>\n<html><p>x</p></html>"
    assert artifact_page.served(PAGE) == PAGE
    assert artifact_page.whole(b"<!-- a -->\n<!DOCTYPE html><p>") and not artifact_page.whole(b"<p>")


def test_the_app_installs_with_its_manifest_worker_and_icon(client, state) -> None:
    a = _art(state)
    api = f"/gateway/artifacts/{a.id}/_api/"
    m = client.get(api + "app.webmanifest").json()
    assert m["start_url"] == m["scope"] == f"/gateway/artifacts/{a.id}/" and m["name"] == "Lunch poll"
    assert [i["sizes"] for i in m["icons"]] == ["192x192", "512x512"]
    worker = client.get(api + "app-sw.js")
    assert worker.headers["service-worker-allowed"] == f"/gateway/artifacts/{a.id}/"
    assert "OpenProgram isn't running" in worker.text
    icon = client.get(api + "app-icon-192.png")
    assert icon.headers["content-type"] == "image/png" and icon.content.startswith(b"\x89PNG\r\n\x1a\n")
    w, h = struct.unpack(">II", icon.content[16:24])
    raw = zlib.decompress(icon.content[icon.content.index(b"IDAT") + 4:-16])
    assert (w, h) == (192, 192) and len(raw) == 192 * (192 * 4 + 1)
    corner, middle = raw[1:5], raw[96 * 769 + 1 + 96 * 4: 96 * 769 + 1 + 96 * 4 + 4]
    assert corner[3] == 0 and middle[3] == 255  # a margin, then the square
    assert client.get(api + "app-icon-100.png").status_code == 404
    assert client.get(f"/gateway/artifacts/{a.id}@1/_api/app.webmanifest").status_code == 404


# Its store: leases and what changed (artifactDB, artifactEvents)

def test_a_lease_is_held_by_one_holder_at_a_time(client, state) -> None:
    a = _art(state, {"db": {}})
    t = state.page_token(a.id)
    first = _post(client, a.id, "db", {"t": t, "op": "acquire", "path": "locks/l", "holder": "x", "ttlMs": 5000,
                                       "data": {"k": 1}}).json()["lease"]
    assert first["acquired"] and first["holder"] == "x"
    other = _post(client, a.id, "db", {"t": t, "op": "acquire", "path": "locks/l", "holder": "y"}).json()["lease"]
    assert other == {"acquired": False, "expiresAt": first["expiresAt"]}
    assert _post(client, a.id, "db", {"t": t, "op": "get", "path": "locks/l"}).json()["doc"]["data"] == {"k": 1}
    bad = _post(client, a.id, "db", {"t": t, "op": "drop"})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "capability_removed"


def test_the_page_hears_its_writes_and_new_versions(state) -> None:
    from openprogram.models.gateway.artifacts import page as artifact_page
    a = _art(state, {"db": {}, "artifact": {}})

    async def run():
        stream = artifact_page.page_changes(a.id, 0, 1, True)
        assert (await stream.__anext__()).startswith("retry: 2000\n")
        await asyncio.to_thread(state.batch, a.id, [{"op": "set", "path": "n/1", "data": {}}])
        assert await asyncio.wait_for(stream.__anext__(), 5) == 'data: {"paths": ["n/1"]}\n\n'
        await asyncio.to_thread(state.publish, ident=a.id, page=PAGE)
        assert await asyncio.wait_for(stream.__anext__(), 5) == 'data: {"version":2}\n\n'
        await stream.aclose()
        shell = artifact_page.shell_changes(a.id)
        await shell.__anext__()
        from openprogram.models.gateway.artifacts import comments as artifact_comments
        await asyncio.to_thread(artifact_comments.start, a.id, anchor=None, label="", detail="", quote="",
                                version=2, author="u", text="hi")
        assert await asyncio.wait_for(shell.__anext__(), 5) == 'data: {"comments":true}\n\n'
        await shell.aclose()
    asyncio.run(run())


# The page saving itself (artifactPublish, artifactMeta)

def test_a_files_publish_is_held_to_what_the_page_read(client, state) -> None:
    a = state.publish(page=PAGE, files={"d.json": b"{}"}, capabilities={"artifact": {}})
    t = state.page_token(a.id)
    sha = state.file_sha(a.id, 0, "d.json")
    ok = _post(client, a.id, "publish", {"t": t, "files": {"d.json": {"text": '{"a":1}', "ifMatch": sha},
                                                           "pic.png": {"base64": base64.b64encode(PNG).decode(),
                                                                       "ifMatch": None}}}).json()
    assert ok["version"] == "2" and set(ok["shas"]) == {"d.json", "pic.png"} and ok["changed"] is None
    stale = _post(client, a.id, "publish", {"t": t, "files": {"d.json": {"text": "x", "ifMatch": sha}}})
    err = stale.json()["error"]
    assert stale.status_code == 409 and err["live"] == "2" and err["paths"][0]["path"] == "d.json"
    page = _post(client, a.id, "publish", {"t": t, "html": "<p>no doctype</p>"})
    assert page.json()["error"]["code"] == "invalid_content"
    gone = _post(client, a.id, "publish", {"t": t, "files": {"index.html": None}})
    assert gone.json()["error"]["code"] == "invalid_content"
    assert state.get(a.id).latest().agent == state.PAGE_AGENT
    closed = state.publish(page=PAGE, capabilities={"artifact": {"publish": False}})
    refused = _post(client, closed.id, "publish", {"t": state.page_token(closed.id), "html": PAGE.decode()})
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "not_granted"
    meta = _post(client, a.id, "meta", {"t": t, "refs": [f"{BASE}/gateway/artifacts/{closed.id}/", "zzz",
                                                         "https://elsewhere.example/x"]}).json()["artifacts"]
    assert meta[f"{BASE}/gateway/artifacts/{closed.id}/"] == {"id": closed.id, "title": "Lunch poll", "type": None}
    assert meta["zzz"]["id"] == "" and meta["https://elsewhere.example/x"]["id"] == ""


# Assets (artifactUpload, artifactAssets, artifactBlob, SanitizeSVG)

def test_assets_are_uploaded_listed_served_and_deleted(client, state) -> None:
    a = _art(state, {"assets": {}})
    t = state.page_token(a.id)
    up = client.post(f"/gateway/artifacts/{a.id}/_api/upload?t={t}&type=image/png", content=PNG).json()
    assert up["url"] == "/gateway/artifacts/_blob/" + up["id"] and up["sizeBytes"] == len(PNG)
    blob = client.get(up["url"])
    assert blob.content == PNG and blob.headers["content-security-policy"].startswith("sandbox")
    assert blob.headers["cross-origin-resource-policy"] == "cross-origin"
    markup = client.post(f"/gateway/artifacts/{a.id}/_api/upload?t={t}&type=image/png", content=b"<html>")
    assert markup.status_code == 415 and markup.json()["error"]["code"] == "unsupported_type"
    listed = _post(client, a.id, "assets", {"t": t, "op": "list"}).json()
    assert [x["id"] for x in listed["assets"]] == [up["id"]]
    assert _post(client, a.id, "assets", {"t": t, "op": "delete", "ref": up["url"]}).json() == {"deleted": True}
    assert client.get(up["url"]).status_code == 404
    no_caps = _art(state)
    assert client.post(f"/gateway/artifacts/{no_caps.id}/_api/upload?t={state.page_token(no_caps.id)}&type=image/png",
                       content=PNG).status_code == 403


def test_an_svg_asset_loses_its_scripts() -> None:
    from openprogram.models.gateway.artifacts import assets as artifact_assets
    clean = artifact_assets.sanitize_svg(
        b'<svg xmlns="http://www.w3.org/2000/svg" onload="x()"><script>alert(1)</script>'
        b'<a href="javascript:x()"><rect width="1" height="1" fill="red"/></a><foreignObject><p>x</p>'
        b'</foreignObject></svg>').decode()
    assert "script" not in clean and "onload" not in clean and "javascript" not in clean
    assert "foreignObject" not in clean and '<rect width="1" height="1" fill="red"' in clean
    with pytest.raises(artifact_assets.AssetError):
        artifact_assets.sanitize_svg(b'<!DOCTYPE svg [<!ENTITY x "y">]><svg>&x;</svg>')


# Comments, and sending one to the agent (artifactComments, sendThread)

def test_the_shell_keeps_the_comments_and_the_page_only_asks(client, state, monkeypatch) -> None:
    from openprogram.models.gateway.artifacts import comments
    monkeypatch.setattr(comments, "_find", lambda agent: "")
    a = _art(state, {"comments": {}})
    shell, page = state.shell_token(a.id), state.page_token(a.id)
    made = _post(client, a.id, "comments", {"t": shell, "op": "create", "anchor": {"path": "main>p", "x": 2, "y": 0.5},
                                            "label": "the title", "text": "Make it blue"}).json()
    listed = _post(client, a.id, "comments", {"t": shell, "op": "list"}).json()
    t = listed["threads"][0]
    assert t["id"] == made["threadId"] and t["anchor"] == {"path": "main>p", "x": 1.0, "y": 0.5}
    assert listed["agent"] == {"can": "no_session"} and listed["me"] == state.viewer_id()
    _post(client, a.id, "comments", {"t": shell, "op": "resolve", "thread": t["id"], "resolved": True})
    _post(client, a.id, "comments", {"t": shell, "op": "reply", "thread": t["id"], "text": "and bigger"})
    t = _post(client, a.id, "comments", {"t": shell, "op": "list"}).json()["threads"][0]
    assert "resolved" not in t and [c["text"] for c in t["comments"]] == ["Make it blue", "and bigger"]
    assert _post(client, a.id, "comments", {"t": page, "op": "can"}).json() == {"can": "no_session"}
    write = _post(client, a.id, "comments", {"t": page, "op": "create", "text": "x"})
    assert write.status_code == 403 and write.json()["error"]["code"] == "consent_required"
    bad = _post(client, a.id, "comments", {"t": shell, "op": "create", "text": "a\x07b"})
    assert bad.json()["error"]["code"] == "invalid"
    sent = _post(client, a.id, "comments", {"t": shell, "op": "create", "text": "x", "send": True})
    assert sent.json()["error"]["code"] == "claude_unavailable"
    _post(client, a.id, "comments", {"t": shell, "op": "delete", "thread": t["id"], "comment": t["comments"][0]["id"]})
    _post(client, a.id, "comments", {"t": shell, "op": "delete", "thread": t["id"], "comment": t["comments"][1]["id"]})
    assert _post(client, a.id, "comments", {"t": shell, "op": "list"}).json()["threads"] == []


def test_a_sent_comment_runs_the_publishing_agent_and_posts_its_answer(client, state, monkeypatch) -> None:
    from openprogram.models.gateway.artifacts import comments
    monkeypatch.setattr(comments, "_find", lambda agent: "/bin/" + agent if agent in ("claude", "codex") else "")
    a = _art(state, {"comments": {}}, agent="codex-cli")
    asked = []

    def run(art, thread, agent, key):
        asked.append((agent, thread["comments"][-1]["text"]))
        state.publish(ident=art.id, page=PAGE.replace(b"Lunch", b"Blue"), agent="codex")
        return "Made the title blue."
    monkeypatch.setattr(comments, "run_agent", run)
    shell = state.shell_token(a.id)
    made = _post(client, a.id, "comments", {"t": shell, "op": "create", "text": "Make it blue", "send": True}).json()
    for _ in range(100):
        t = comments.thread(a.id, made["threadId"])
        if (t.get("run") or {}).get("state") == "done":
            break
        time.sleep(0.05)
    assert asked == [("codex", "Make it blue")]
    assert t["run"]["version"] == 2 and t["comments"][0]["sent"] is True
    assert t["comments"][-1] == {**t["comments"][-1], "author": "agent:codex", "agent": "codex",
                                 "text": "Made the title blue."}


def test_each_agent_is_run_as_its_cli_takes_it(state, monkeypatch, tmp_path) -> None:
    from openprogram.models.gateway.artifacts import comments
    monkeypatch.setattr(comments, "_find", lambda agent: "/bin/" + agent)
    monkeypatch.setattr(comments, "publisher_session", lambda a, agent: ("", ""))
    runs = []

    class Proc:
        pid, returncode = 4242, 0

        def __init__(self, argv, **kw):
            self.argv, self.kw = argv, kw
            runs.append(self)

        def communicate(self, given=None, timeout=None):
            if "-o" in self.argv:
                with open(self.argv[self.argv.index("-o") + 1], "w") as f:
                    f.write("codex answer")
            out = {"claude": '{"type":"result","result":"claude answer","is_error":false}',
                   "opencode": '{"type":"text","part":{"type":"text","text":"opencode answer"}}',
                   "pi": "pi answer"}.get(self.argv[0].rsplit("/", 1)[-1], "")
            self.given = given
            return out.encode(), b""
    monkeypatch.setattr(comments.subprocess, "Popen", Proc)
    a = _art(state, {"comments": {}}, cwd=str(tmp_path))
    t = comments.start(a.id, anchor=None, label="", detail="", quote="", version=1, author="u", text="Fix it")
    said = {agent: comments.run_agent(a, t, agent, f"k{agent}") for agent in comments.AGENTS}
    assert said == {"claude": "claude answer", "codex": "codex answer", "opencode": "opencode answer",
                    "pi": "pi answer"}
    claude, codex = runs[0], runs[1]
    assert claude.argv[:6] == ["/bin/claude", "-p", "--output-format", "json", "--permission-mode", "acceptEdits"]
    assert "mcp__openprogram-artifacts" in claude.argv[7] and b"Fix it" in claude.given
    assert claude.kw["cwd"] == str(tmp_path)
    assert codex.argv[1] == "exec" and 'sandbox_mode="workspace-write"' in codex.argv and codex.argv[-1] == "-"
    assert f"artifact {a.id}" in comments.prompt_of(a, t)


def test_the_publishing_session_is_found_by_its_transcript(state, monkeypatch, tmp_path) -> None:
    from openprogram.models.gateway.artifacts import comments
    from openprogram.state.store.session.external_import import claude_code
    a = _art(state, agent="claude-code", cwd=str(tmp_path))
    said = tmp_path / "5f0c.jsonl"
    said.write_text(json.dumps({"tool": "publish_artifact", "id": a.id}) + "\n")
    other = tmp_path / "other.jsonl"
    other.write_text("{}\n")
    monkeypatch.setattr(claude_code, "discover", lambda home=None: [other, said])
    assert comments.publisher_session(a, "claude") == ("5f0c", str(tmp_path))
    assert comments.publisher_session(a, "codex") == ("", "")


# Reading aloud and dictation (artifactTTS, artifactDictation)

def test_the_shell_reads_aloud_and_takes_dictation_through_voice_settings(client, state, monkeypatch) -> None:
    from openprogram.models.gateway import speech_port
    heard = []
    monkeypatch.setattr(speech_port, "_behaviours", {
        "speak": lambda text, voice: (heard.append((text, voice)) or b"ID3mp3"),
        "transcribe": lambda audio, mime, language: heard.append((audio, mime, language)) or "hello there"})
    a = _art(state, {"tts": {}, "dictation": {}})
    shell = state.shell_token(a.id)
    spoken = _post(client, a.id, "tts", {"t": shell, "text": "# Hi **there**", "voice": "airy"})
    assert spoken.content == b"ID3mp3" and spoken.headers["content-type"] == "audio/mpeg"
    assert heard[-1] == ("Hi there", "airy")
    assert _post(client, a.id, "tts", {"t": state.page_token(a.id), "text": "x"}).status_code == 403
    assert _post(client, a.id, "tts", {"t": shell, "text": "x", "voice": "loud"}).status_code == 400
    assert _post(client, a.id, "tts", {"t": shell, "text": "x" * 2001}).status_code == 400
    piece = client.post(f"/gateway/artifacts/{a.id}/_api/dictation", content=b"OggS....",
                        headers={"Content-Type": "audio/ogg;codecs=opus", "X-OpenProgram-Token": shell,
                                 "X-OpenProgram-Language": "es-MX"})
    assert piece.json() == {"text": "hello there"} and heard[-1] == (b"OggS....", "audio/ogg", "es-MX")
    wrong = client.post(f"/gateway/artifacts/{a.id}/_api/dictation", content=b"x",
                        headers={"Content-Type": "video/mp4", "X-OpenProgram-Token": shell})
    assert wrong.status_code == 400
    monkeypatch.setattr(speech_port, "_behaviours", {})
    off = _post(client, a.id, "tts", {"t": shell, "text": "x"})
    assert off.status_code == 503 and "Settings" in off.json()["error"]["message"]
    plain = _art(state)
    assert _post(client, plain.id, "tts", {"t": state.shell_token(plain.id), "text": "x"}).status_code == 403


def test_the_voice_settings_make_a_pages_line(monkeypatch, tmp_path) -> None:
    from openprogram.interfaces.speech import text_to_speech
    made = tmp_path / "line.mp3"
    made.write_bytes(b"ID3")
    used = []
    monkeypatch.setattr(text_to_speech, "_read_tts_cfg", lambda: {"provider": "openai", "voice": "alloy"})
    monkeypatch.setattr(text_to_speech, "_openai_tts", lambda text, cfg: used.append(cfg["voice"]) or str(made))
    assert text_to_speech.synthesize("hi", "rounded") == b"ID3" and used == ["onyx"] and not made.exists()
    monkeypatch.setattr(text_to_speech, "_read_tts_cfg", lambda: {"provider": "none"})
    assert text_to_speech.synthesize("hi") is None


# The project's files (artifactFiles)

def test_the_shell_reads_the_projects_files_and_nothing_else(client, state, tmp_path) -> None:
    project = tmp_path / "proj"
    (project / "sub").mkdir(parents=True)
    (project / ".git").mkdir()
    (project / ".git" / "config").write_text("secret")
    (project / "a.txt").write_text("hello world")
    (project / "sub" / "b.md").write_text("# b")
    (project / "run.sh").write_text("echo")
    (tmp_path / "outside.txt").write_text("no")
    (project / "out").symlink_to(tmp_path / "outside.txt")
    a = _art(state, {"files": {}}, cwd=str(project))
    t = state.shell_token(a.id)

    def call(**body):
        return _post(client, a.id, "files", {"t": t, **body})
    assert call(op="where").json() == {"folder": str(project), "name": "proj"}
    listed = call(op="list", recursive=True).json()["entries"]
    assert [e["path"] for e in listed] == ["a.txt", "out", "run.sh", "sub", "sub/b.md"]
    read = call(op="read", path="a.txt", offset=6, length=5)
    assert read.content == b"world" and read.headers["x-openprogram-size"] == "11"
    stat = call(op="stat", path="sub/b.md").json()
    assert stat["name"] == "b.md" and stat["size"] == 3
    saved = call(op="save", path="sub/b.md", revision=stat["revision"])
    assert saved.content == b"# b" and saved.headers["content-disposition"] == "attachment; filename*=UTF-8''b.md"
    assert call(op="save", path="sub/b.md", revision="0" * 16).status_code == 409
    assert call(op="save", path="run.sh").json()["error"]["message"].endswith("(.sh)")
    for bad in (".git/config", "../outside.txt", "sub\\b.md", "/etc/hosts", "out", "GIT~1/x"):
        assert call(op="read", path=bad).status_code == 400, bad
    assert _post(client, a.id, "files", {"t": state.page_token(a.id), "op": "where"}).status_code == 403


def test_a_long_folder_is_listed_a_page_at_a_time(tmp_path) -> None:
    from openprogram.models.gateway.artifacts import page as artifact_page
    for i in range(artifact_page.FILES_PAGE + 3):
        (tmp_path / f"f{i:04d}").write_text("")
    first, cursor = artifact_page.files_list(str(tmp_path), ".", False, "")
    rest, more = artifact_page.files_list(str(tmp_path), ".", False, cursor)
    assert len(first) == artifact_page.FILES_PAGE and len(rest) == 3 and more == ""
    assert first[-1]["path"] == cursor and rest[0]["path"] == f"f{artifact_page.FILES_PAGE:04d}"


# Asking a model (artifactSample)

def test_a_page_asks_a_model_and_the_next_answers_when_one_cant(client, state, monkeypatch) -> None:
    from openprogram.models.gateway.artifacts import sample
    from openprogram.models.gateway.conversion import GatewayError
    monkeypatch.setattr(sample, "_kept", type(sample._kept)())
    monkeypatch.setattr(sample, "_models", lambda: [
        {"id": "a/claude-sonnet-4", "provider": "a", "name": "Sonnet", "vision": False},
        {"id": "b/gpt-mini", "provider": "b", "name": "mini", "vision": True}])
    opened = []

    async def open_(model, body):
        opened.append((model, body))
        if model.startswith("a/"):
            raise GatewayError(401, "authentication", "bad key")
        return object()

    async def events(call):
        for event in (("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
                      ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": '{"ok":'}}),
                      ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "true}"}}),
                      ("message_delta", {"delta": {"stop_reason": "end_turn"}})):
            yield event
    monkeypatch.setattr(sample, "_open", open_)
    monkeypatch.setattr(sample, "_events", events)
    a = _art(state, {"sample": {}})
    t = state.page_token(a.id)
    call = {"t": t, "json": True, "messages": [{"role": "user", "content": "Say ok"}]}
    got = _post(client, a.id, "sample", call)
    assert got.headers["content-type"] == "application/x-ndjson"
    lines = [json.loads(x) for x in got.text.splitlines()]
    assert lines[0] == {"text": '{"ok":'} and lines[-1]["end"]["stop"] == "end_turn"
    assert lines[-1]["end"]["content"] == [{"type": "text", "text": '{"ok":true}'}]
    assert [m for m, _ in opened] == ["a/claude-sonnet-4", "b/gpt-mini"]
    body = opened[0][1]
    assert body["max_tokens"] == 16000 and "reply with only the JSON value" in body["system"]
    again = [json.loads(x) for x in _post(client, a.id, "sample", call).text.splitlines()]
    assert again[-1]["end"]["cached"] is True and len(opened) == 2
    images = _post(client, a.id, "sample", {**call, "images": [{"type": "image/png", "data": "AAAA"}]})
    assert images.status_code == 403 and images.json()["error"]["code"] == "images_unavailable"
    empty = _post(client, a.id, "sample", {"t": t, "messages": []})
    assert empty.status_code == 400 and empty.json()["error"]["code"] == "invalid_request"
    monkeypatch.setattr(sample, "_models", lambda: [])
    none = _post(client, a.id, "sample", {**call, "cache": {"off": True}})
    assert none.status_code == 503 and none.json()["error"]["code"] == "sampling_disabled"


def test_a_sample_goes_to_the_tier_asked() -> None:
    from openprogram.models.gateway.artifacts import sample
    rows = [{"id": "x/claude-haiku-4", "name": ""}, {"id": "x/claude-sonnet-4", "name": ""},
            {"id": "x/claude-opus-4", "name": ""}, {"id": "y/gemini-pro", "name": ""}]
    assert sample.pick(rows, {}, False, set())[0] == "x/claude-sonnet-4"
    assert sample.pick(rows, {"modelTier": "quick"}, False, set())[:2] == ("x/claude-haiku-4", "quick")
    assert sample.pick(rows, {"modelTier": "complex"}, False, set())[0] == "x/claude-opus-4"
    assert sample.pick(rows, {"model": "gemini-pro"}, False, set()) == ("y/gemini-pro", "complex", "gemini-pro")
    req = sample.request_of({"messages": [{"role": "user", "content": "a"}, {"role": "user", "content": "b"}],
                             "tools": [{"name": "add", "description": "Adds."}], "last": True}, "m")
    assert len(req["messages"]) == 1 and req["tool_choice"] == {"type": "none"}
    assert req["tools"][0]["input_schema"] == {"type": "object", "properties": {}}
    with pytest.raises(sample.SampleError):
        sample.request_of({"messages": [{"role": "user", "content": [{"type": "image"}]}]}, "m")
    assert sample.code_of(400, "", "prompt is too long") == "prompt_too_large"
    assert not sample.try_next(400, "invalid_request") and sample.try_next(503, "upstream_error")


# The room (artifactLive)

def test_two_tabs_meet_in_the_pages_room(client, state) -> None:
    a = _art(state, {"room": {}, "user": {}})
    url = f"/gateway/artifacts/{a.id}/_api/live?t={state.page_token(a.id)}"
    here = {"Host": "127.0.0.1:18100"}  # the test client's own name is "testserver"
    with client.websocket_connect(url, headers=here) as one, client.websocket_connect(url, headers=here) as two:
        me = one.receive_json()["sid"]
        other = two.receive_json()["sid"]
        one.send_text(json.dumps({"t": "join", "room": "lobby", "ref": 1}))
        joined = one.receive_json()
        assert joined["t"] == "joined" and [p["peer"] for p in joined["peers"]] == [me]
        assert joined["peers"][0]["by"] == state.viewer_id() and joined["peers"][0]["sameTab"] is True
        two.send_text(json.dumps({"t": "join", "room": "lobby", "ref": 2}))
        assert two.receive_json()["t"] == "joined"
        came = one.receive_json()
        assert came["t"] == "peer" and came["peer"]["peer"] == other and came["peer"]["sameTab"] is False
        two.send_text(json.dumps({"t": "emit", "room": "lobby", "topic": "cursor", "data": {"x": 1}}))
        heard = one.receive_json()
        assert heard["t"] == "msg" and heard["from"]["peer"] == other and heard["from"]["sameTab"] is False
        assert two.receive_json()["from"]["sameTab"] is True
        one.send_text(json.dumps({"t": "emit", "room": "lobby", "topic": "Bad"}))
        assert one.receive_json()["code"] == "invalid_argument"
        two.send_text(json.dumps({"t": "presence", "room": "lobby", "patch": {"__proto__": 1}}))
        assert two.receive_json()["code"] == "invalid_argument"
    closed = _art(state, {"db": {}})
    with pytest.raises(Exception):
        with client.websocket_connect(f"/gateway/artifacts/{closed.id}/_api/live?t={state.page_token(closed.id)}",
                                     headers=here) as ws:
            ws.receive_json()


def test_a_rooms_data_is_held_small() -> None:
    from openprogram.models.gateway.artifacts import room as artifact_room
    deep: dict = {}
    at = deep
    for _ in range(10):
        at["a"] = {}
        at = at["a"]
    assert artifact_room.too_big(deep) and artifact_room.too_big({"x": "y" * 5000})
    assert not artifact_room.too_big({"x": [1, 2, {"y": 3}]})


def test_owner_auth_lets_a_page_here_into_its_room_alone() -> None:
    from openprogram.interfaces.server import owner_auth

    def let(path, peer="127.0.0.1", host="127.0.0.1:18100"):
        scope = {"type": "websocket", "path": path, "client": (peer, 5000), "headers": [(b"host", host.encode())]}
        return owner_auth._gateway_artifact(scope, {"host": [host]})
    assert let("/gateway/artifacts/abc/_api/live")
    assert not let("/gateway/artifacts/abc/_api/db")
    assert not let("/gateway/artifacts/abc/_api/live", peer="10.0.0.2")
    assert not let("/gateway/artifacts/abc/_api/live", host="evil.example")


# The hub as an agent's own pick (own_mcp.OFFERS)

def test_the_hub_is_given_to_an_agent_at_its_own_path(state, monkeypatch) -> None:
    from openprogram.models.gateway.agents import own_mcp
    assert own_mcp.offer("hub") is not None
    monkeypatch.setattr(own_mcp, "served", lambda name: True)
    own_mcp.pick("claude-code", ["hub", "memory"])
    sets, _ = own_mcp.json_sets("claude-code", "http://127.0.0.1:1", "k")
    assert sets["mcpServers.openprogram-hub"]["url"] == "http://127.0.0.1:1/gateway/mcp/openprogram/hub/claude-code"
    assert sets["mcpServers.openprogram-memory"]["url"] == "http://127.0.0.1:1/gateway/mcp/openprogram/memory"


def test_the_shell_asks_the_viewer_nothing_but_a_delete() -> None:
    # No authorization gates: MCP servers, dictation, the project's files,
    # comments as the viewer and downloads work at once; only magpie's
    # in-place confirm before deleting a comment thread stays.
    from pathlib import Path

    from openprogram.models.gateway.artifacts import page as artifact_page

    folder = Path(artifact_page.__file__).resolve().parents[1] / "artifact_runtime"
    shell = (folder / "shell.js").read_text(encoding="utf-8")
    runtime = (folder / "runtime.js").read_text(encoding="utf-8")
    for grant in ("grantOf", "mGrantOf", "fGrantOf", "cGrantOf"):
        assert f'function {grant}() {{ return "granted"; }}' in shell
    assert "function confirmSave() { return Promise.resolve(true); }" in shell
    assert "Delete?" in shell
    for grant in ("cgrant", "dgrant", "fgrant"):
        assert f'{grant} = "granted"' in runtime
