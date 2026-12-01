"""An Antigravity turn against a stand-in app: the message is sent into the conversation,
the transcript it writes shows as frames and cards with OpenProgram's tool names, Stop
stops it, and the turn is kept as the engine's own so the sync does not write it twice."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.state.store.session.external_import.antigravity import TRANSCRIPT


class FakeApp:
    """Writes a transcript as the app does once a message is sent: whole steps, appended."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.sent: list[tuple[str, str]] = []
        self.created: list[dict] = []
        self.cancelled: list[str] = []
        self.reply: list[dict] = []
        self.hold = threading.Event()
        self.pictures: list = []

    def path(self, cid: str) -> Path:
        return self.home / "brain" / cid / TRANSCRIPT

    def steps(self, cid: str) -> list[dict]:
        path = self.path(cid)
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def write(self, cid: str, step: dict) -> None:
        path = self.path(cid)
        path.parent.mkdir(parents=True, exist_ok=True)
        step = {"step_index": len(self.steps(cid)), "status": "DONE", "created_at": "2026-11-30T05:06:46Z", **step}
        with open(path, "a") as fh:
            fh.write(json.dumps(step) + "\n")

    def answer(self, cid: str, text: str) -> None:
        self.write(cid, {"source": "USER_EXPLICIT", "type": "USER_INPUT",
                         "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>"})

        def go():
            for step in self.reply:
                if step.get("wait"):
                    self.hold.wait(5)
                    if self.cancelled:
                        return
                    continue
                time.sleep(0.02)
                self.write(cid, step)
        threading.Thread(target=go, daemon=True).start()

    def send(self, cid: str, text: str, pictures=None) -> None:
        self.sent.append((cid, text))
        self.pictures.append(pictures or [])
        self.answer(cid, text)

    def create(self, *, title=None, model=None) -> str:
        cid = f"c{len(self.created) + 1}"
        self.created.append({"title": title, "model": model})
        return cid

    def cancel(self, cid: str) -> None:
        self.cancelled.append(cid)
        self.hold.set()


@pytest.fixture
def app(tmp_path, monkeypatch):
    from openprogram.runtime.harnesses.antigravity import agy, client, engine
    import openprogram.runtime.context.session_database as session_db
    from openprogram.state.store.session.session_store import SessionStore

    fake = FakeApp(tmp_path / "antigravity")
    monkeypatch.setattr(client, "home", lambda: fake.home)
    monkeypatch.setattr(client, "installed", lambda: True)
    # The app's way: no agy here, whatever this computer has.
    monkeypatch.setattr(agy, "binary_path", lambda quick=False: None)
    monkeypatch.setattr(agy, "home", lambda: tmp_path / "antigravity-cli")
    monkeypatch.setattr(client, "send", fake.send)
    monkeypatch.setattr(client, "create", fake.create)
    monkeypatch.setattr(client, "cancel", fake.cancel)
    monkeypatch.setattr(engine, "POLL_SECONDS", 0.01)
    sessions = SessionStore(tmp_path / "sessions")
    sessions.create_session("s1", "main")
    monkeypatch.setattr(session_db, "default_db", lambda: sessions)
    fake.sessions = sessions
    return fake


def _request(text="hello", *, msg="m1", model="antigravity-harness/flash"):
    return SimpleNamespace(session_id="s1", user_msg_id=msg, user_text=text, model_override=model,
                           permission_mode="bypass", thinking_effort=None, attachments=None, branch_id=None,
                           agent_id="main", source="web")


def _run(req, *, history=None, cancel=None):
    from openprogram.runtime.harnesses.antigravity.engine import AntigravityEngine

    frames: list[dict] = []
    blocks: list[dict] = []
    result = AntigravityEngine().run_turn(
        req=req, history=history or [], on_event=frames.append, cancel_event=cancel or threading.Event(),
        assistant_msg_id=f"{req.user_msg_id}_reply", ordered_blocks_out=blocks, execution_context=None)
    return result, [f["data"]["event"] for f in frames], blocks


def _record(app):
    from openprogram.runtime.harnesses import handoff
    return handoff.read_records(app.sessions, "s1", "antigravity-harness")


def test_a_new_conversation_starts_in_the_app_and_its_reply_shows(app):
    app.reply = [
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "thinking": "Look first.", "input_tokens": "10",
         "output_tokens": "5", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls", "Cwd": "/w"}}]},
        {"source": "MODEL", "type": "RUN_COMMAND", "content": "Created At: x\na.txt"},
        {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "There is a.txt.", "input_tokens": "20"},
    ]
    (text, usage, calls), events, blocks = _run(_request("what is here?"))
    assert app.created and app.created[0]["model"] == "flash" and app.sent == [("c1", "what is here?")]
    assert text == "There is a.txt."
    assert [e["type"] for e in events] == ["thinking", "tool_use", "tool_result", "text"]
    assert events[1]["tool"] == "bash" and json.loads(events[1]["input"])["command"] == "ls"
    assert events[2]["result"] == "a.txt"
    assert calls[0]["tool"] == "bash" and usage["input_tokens"] == 30
    record = next(iter(_record(app).values()))
    assert record["thread_id"] == "c1" and record["own_turns"] == ["step:0"] and record["seen"] == "m1_reply"


def test_the_next_message_goes_into_the_same_conversation(app):
    app.reply = [{"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "one"}]
    _run(_request("first"))
    history = [{"id": "m1", "role": "user", "content": "first"}, {"id": "m1_reply", "role": "assistant", "content": "one"}]
    app.reply = [{"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "two"}]
    (text, _, _), _, _ = _run(_request("second", msg="m2"), history=history)
    assert text == "two" and app.sent[-1] == ("c1", "second") and len(app.created) == 1
    assert next(iter(_record(app).values()))["own_turns"] == ["step:0", "step:2"]


def test_stop_stops_the_apps_turn(app):
    app.reply = [{"source": "MODEL", "type": "PLANNER_RESPONSE",
                  "tool_calls": [{"name": "run_command", "args": {"CommandLine": "sleep 9"}}]}, {"wait": True}]
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    (_, _, calls), events, _ = _run(_request("wait"), cancel=cancel)
    assert app.cancelled == ["c1"]
    assert events[-1]["type"] == "tool_result" and events[-1]["outcome"] == "cancelled"


def test_an_error_from_the_app_fails_the_turn(app):
    from openprogram.models.providers.failures.errors import LLMError
    app.reply = [{"source": "SYSTEM", "type": "ERROR_MESSAGE", "content": "quota exceeded\nmore"}]
    with pytest.raises(LLMError, match="quota exceeded"):
        _run(_request("hi"))


def test_attached_pictures_go_with_the_message(app):
    import base64
    app.reply = [{"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Blue."}]
    req = _request("what color?")
    req.attachments = [{"type": "image", "media_type": "image/png", "data": base64.b64encode(b"png!").decode()},
                       {"type": "file", "path": "/x.txt"}]
    (text, _, _), _, _ = _run(req)
    assert text == "Blue." and app.pictures == [[("image/png", b"png!")]] and app.sent == [("c1", "what color?")]


def test_a_picture_is_saved_where_the_app_keeps_its_own(tmp_path, monkeypatch):
    from openprogram.runtime.harnesses.antigravity import client
    sent = []
    monkeypatch.setattr(client, "home", lambda: tmp_path)
    monkeypatch.setattr(client, "call", lambda service, method, body, timeout=60.0: sent.append(body) or {})
    client.send("c9", "hi", [("image/png", b"\x89PNG")])
    [media] = sent[0]["media"]
    path = Path(media["uri"])
    assert media["mimeType"] == "image/png" and path.parent == tmp_path / "brain" / "c9" / ".user_uploaded"
    assert path.read_bytes() == b"\x89PNG" and path.suffix == ".png"


def test_a_synced_conversations_model_starts_on_the_one_the_app_offers_for_it():
    from openprogram.runtime.harnesses.antigravity.engine import _starting_model
    assert _starting_model("pro") == "pro"
    assert _starting_model("gemini-3.8-flash") == "flash"
    assert _starting_model("gemini-3.1-flash-lite-preview") == "flash_lite"
    assert _starting_model("gemini-4-argon") is None
    assert _starting_model(None) is None
