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


def test_permission_preset_does_not_launch_closed_app(monkeypatch):
    from openprogram.runtime.harnesses.antigravity import client
    client.clear_hub_cache()
    client.clear_permission_preset_cache()
    monkeypatch.setattr(client, "hub", lambda app_home=None: None)
    monkeypatch.setattr(client, "running", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not launch")))
    assert client.permission_preset() is None


def test_hub_discovery_caches_while_pid_alive_and_invalidates_on_death(tmp_path, monkeypatch):
    from openprogram.runtime.harnesses.antigravity import client
    client.clear_hub_cache()
    daemon = tmp_path / "daemon"
    daemon.mkdir()
    hub_file = daemon / "hub_1.json"
    hub_file.write_text(json.dumps({"pid": 12345, "httpPort": 7788, "csrfToken": "tok-a"}), encoding="utf-8")

    alive = True
    monkeypatch.setattr(client, "_alive", lambda pid: alive and pid == 12345)
    assert client.hub(tmp_path) == (7788, "tok-a")

    # Cached while pid is alive: overwrite file with a different port and ensure cached value stays until expiry/death.
    hub_file.write_text(json.dumps({"pid": 12345, "httpPort": 9999, "csrfToken": "tok-b"}), encoding="utf-8")
    assert client.hub(tmp_path) == (7788, "tok-a")

    # When pid dies, cache invalidates immediately.
    alive = False
    assert client.hub(tmp_path) is None
    client.clear_hub_cache()


def test_permission_preset_reads_live_hub_caches_and_handles_errors(monkeypatch):
    from openprogram.runtime.harnesses.antigravity import client
    client.clear_permission_preset_cache()
    calls = 0

    def post(port, token, service, method, body, timeout=60.0):
        nonlocal calls
        calls += 1
        return {"globalPreset": "AGENT_PERMISSION_PRESET_TURBO" if calls == 1 else "AGENT_PERMISSION_PRESET_AUTO"}

    monkeypatch.setattr(client, "hub", lambda app_home=None: (4242, "tok"))
    monkeypatch.setattr(client, "_post", post)
    assert client.permission_preset() == "AGENT_PERMISSION_PRESET_TURBO"
    assert client.permission_preset() == "AGENT_PERMISSION_PRESET_TURBO"
    assert calls == 1
    assert client.permission_preset(refresh=True) == "AGENT_PERMISSION_PRESET_AUTO"
    assert calls == 2

    def fail(*a, **kw):
        raise client.AntigravityError("down")

    monkeypatch.setattr(client, "_post", fail)
    assert client.permission_preset(refresh=True) is None


def test_normalize_permission_preset():
    from openprogram.runtime.harnesses.antigravity import client
    assert client.normalize_permission_preset("AGENT_PERMISSION_PRESET_TURBO") == "turbo"
    assert client.normalize_permission_preset("AGENT_PERMISSION_PRESET_AUTO") == "auto"
    assert client.normalize_permission_preset("AGENT_PERMISSION_PRESET_DEFAULT") == "default"
    assert client.normalize_permission_preset("AGENT_PERMISSION_PRESET_REQUEST_REVIEW") == "request_review"
    assert client.normalize_permission_preset("AGENT_PERMISSION_PRESET_UNSPECIFIED") is None
    assert client.normalize_permission_preset(None) is None
    assert client.normalize_permission_preset("CUSTOM_MODE") == "custom_mode"


def test_plan_mode_prepends_read_only_prefix_on_app_turn(app):
    app.reply = [{"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Planned."}]
    plan_req = _request("make a plan")
    plan_req.permission_mode = "plan"
    _run(plan_req)
    assert app.sent[-1][1].startswith("[Plan mode:")
    assert "make a plan" in app.sent[-1][1]

    app.reply = [{"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Done."}]
    bypass_req = _request("do work", msg="m2")
    bypass_req.permission_mode = "bypass"
    history = [{"id": "m1", "role": "user", "content": "make a plan"}, {"id": "m1_reply", "role": "assistant", "content": "Planned."}]
    _run(bypass_req, history=history)
    assert app.sent[-1][1] == "do work"


def test_app_turn_strips_internal_attachment_markers_when_pictures_attached(app):
    import base64
    app.reply = [{"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Got it."}]
    marker = (
        '[attachment: Screenshot.png (png, 15 KB) '
        '@json "/tmp/workdir/attachments/Screenshot.png" '
        '@previewjson "/tmp/workdir/attachments/Screenshot.png"]'
    )
    req = _request(f"{marker}\n\nflow是啥")
    req.attachments = [{"type": "image", "media_type": "image/png", "data": base64.b64encode(b"png!").decode()}]
    (text, _, _), _, _ = _run(req)
    assert text == "Got it."
    assert app.pictures == [[("image/png", b"png!")]]
    assert app.sent == [("c1", "flow是啥")]


def test_windows_client_uses_process_alive_and_discovers_and_launches_exe(tmp_path, monkeypatch):
    from openprogram.host._platform import processes
    from openprogram.models.gateway.agents import desktop_apps
    from openprogram.runtime.harnesses.antigravity import client

    seen: list[int] = []
    monkeypatch.setattr(processes, "process_alive", lambda pid: seen.append(pid) or pid == 4242)
    assert client._alive(4242) is True
    assert client._alive("4242") is True
    assert client._alive(9999) is False
    assert client._alive(True) is False
    assert client._alive(0) is False
    assert client._alive("bad") is False
    assert seen == [4242, 4242, 9999]

    monkeypatch.setattr(client.sys, "platform", "win32")
    local = tmp_path / "Local"
    exe = local / "Programs" / "antigravity" / "Antigravity.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("MZ")
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setattr(client, "home", lambda: tmp_path / "missing-home")
    monkeypatch.setattr(desktop_apps, "registered", lambda app: ("", ""))
    monkeypatch.setattr(desktop_apps, "version", lambda app: "2.35.0")

    assert client.installed() is True
    assert client.app_version() == "2.35.0"

    launched: list[Path] = []
    hubs = iter([None, (5151, "tok")])
    monkeypatch.setattr(client, "hub", lambda app_home=None: next(hubs))
    monkeypatch.setattr(client, "_launch_windows", lambda path: launched.append(path))
    assert client.running(wait=1.0) == (5151, "tok")
    assert launched == [exe]


def test_group_models_folds_efforts_filters_tiered_and_adds_orchestrator():
    from openprogram.runtime.harnesses.antigravity import client

    raw = [
        "claude-opus-5-5-high", "claude-opus-5-5-low", "claude-opus-5-5-medium",
        "claude-sonnet-5-5-high", "claude-sonnet-5-5-low", "claude-sonnet-5-5-medium",
        "gemini-3.5-flash-lite", "gemini-3.8-flash-tiered",
        "gemini-4-carbon-high", "gemini-4-carbon-low", "gemini-4-carbon-medium",
        "gemini-4-hydrogen-high", "gemini-4-hydrogen-low", "gemini-4-hydrogen-medium",
        "gemini-4-hydrogen-tiered-high", "gemini-4-hydrogen-tiered-xhigh", "gemini-4-hydrogen-xhigh",
        "gemini-4-neon-high", "gemini-4-neon-low", "gemini-4-neon-medium", "gemini-4-neon-xhigh",
        "gemini-helium-high", "gemini-helium-low", "gemini-helium-medium", "gemini-helium-tiered-high",
    ]
    grouped = client.group_models(raw)
    assert [m["id"] for m in grouped] == [
        "gemini-4-neon",
        "gemini-4-carbon",
        "gemini-helium",
        "gemini-4-hydrogen",
        "gemini-pro-orchestrator",
        "claude-opus-5-5",
        "claude-sonnet-5-5",
    ]
    assert grouped[0]["default"] is True
    assert grouped[0]["efforts"] == ["low", "medium", "high", "xhigh"]
    assert grouped[0]["default_effort"] == "high"
    assert grouped[0]["provider"] == "google"
    orch = grouped[4]
    assert orch["label"] == "Orchestrator"
    assert orch["efforts"] == []
    assert orch["provider"] == "antigravity-color"
    assert [v["id"] for v in orch["variants"]] == ["gemini-pro-orchestrator-neon", "gemini-pro-orchestrator"]
    assert grouped[5]["provider"] == "anthropic" and grouped[5]["efforts"] == ["low", "medium", "high"]

    # Free-tier catalog without Neon/Carbon/Argon omits Orchestrator and defaults to Gemini Helium.
    free = client.group_models([
        "gemini-3.5-flash-lite",
        "gemini-helium-low", "gemini-helium-medium", "gemini-helium-high",
        "gemini-4-hydrogen-low", "gemini-4-hydrogen-medium",
    ])
    assert [m["id"] for m in free] == ["gemini-helium", "gemini-4-hydrogen"]
    assert free[0]["default"] is True


def test_available_models_reads_live_hub_without_launching_closed_app(tmp_path, monkeypatch):
    from openprogram.runtime.harnesses.antigravity import client

    client.clear_models_cache()
    monkeypatch.setattr(client, "home", lambda: tmp_path)
    monkeypatch.setattr(client, "hub", lambda app_home=None: None)
    monkeypatch.setattr(client, "running", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not launch")))
    assert client.available_models() == []

    calls = 0

    def fake_post(port, token, service, method, body, timeout=60.0):
        nonlocal calls
        calls += 1
        assert service == client.CONVERSATIONS and method == "CreateConversation"
        raise client.AntigravityError(
            'invalid_argument: unknown model "__probe__"; available models: '
            "gemini-4-neon-low, gemini-4-neon-high, gemini-4-neon-xhigh, claude-opus-5-5-medium "
            "(error ID: abc123)",
            status_code=400,
            error_code="invalid_argument",
        )

    monkeypatch.setattr(client, "hub", lambda app_home=None: (4242, "tok"))
    monkeypatch.setattr(client, "_post", fake_post)
    first = client.discover_models()
    second = client.discover_models()
    assert calls == 1
    assert [m["id"] for m in first] == ["gemini-4-neon", "gemini-pro-orchestrator", "claude-opus-5-5"]
    assert second == first
    client.clear_models_cache()


def test_starting_model_combines_concrete_model_with_effort_and_supports_orchestrator(app):
    from openprogram.runtime.harnesses.antigravity.engine import _starting_model

    assert _starting_model("gemini-4-neon", "xhigh") == "gemini-4-neon-xhigh"
    assert _starting_model("gemini-4-neon", None) == "gemini-4-neon-high"
    assert _starting_model("gemini-4-carbon", "xhigh") == "gemini-4-carbon-high"
    assert _starting_model("claude-opus-5-5", "low") == "claude-opus-5-5-low"
    assert _starting_model("gemini-pro-orchestrator", "xhigh") == "gemini-pro-orchestrator"
    assert _starting_model("gemini-pro-orchestrator-neon", "high") == "gemini-pro-orchestrator-neon"
    assert _starting_model("gemini-4-neon-low", None) == "gemini-4-neon-low"
    assert _starting_model("gemini-4-neon-low", "xhigh") == "gemini-4-neon-xhigh"

    app.reply = [{"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Done."}]
    req = _request("hi", model="antigravity-harness/gemini-4-neon")
    req.thinking_effort = "xhigh"
    _run(req)
    assert app.created[-1]["model"] == "gemini-4-neon-xhigh"


def test_harness_model_and_thinking_config_resolve_antigravity_efforts_and_variants(monkeypatch):
    from openprogram.runtime.harnesses import models, thinking_effort
    from openprogram.runtime.harnesses.antigravity import agy, client

    models.forget()
    client.clear_models_cache()
    monkeypatch.setattr(client, "installed", lambda: True)
    monkeypatch.setattr(client, "app_version", lambda: "2.43.1")
    monkeypatch.setattr(client, "hub", lambda app_home=None: (4242, "tok"))
    monkeypatch.setattr(client, "discover_models", lambda **kw: client.clone_models(client.MODELS))
    monkeypatch.setattr(agy, "binary_path", lambda quick=False: None)

    entry = models.read_harness("antigravity", refresh=True)
    assert entry["models"][0]["id"] == "gemini-4-neon"
    assert models.harness_model("antigravity-harness", "gemini-4-neon-xhigh")["id"] == "gemini-4-neon"
    assert models.harness_model("antigravity-harness", "gemini-pro-orchestrator-neon")["id"] == "gemini-pro-orchestrator"

    neon_cfg = thinking_effort.get_thinking_config_for_model("antigravity-harness", "gemini-4-neon")
    assert [o["value"] for o in neon_cfg["options"]] == ["low", "medium", "high", "xhigh"]
    assert neon_cfg["default"] == "high"

    orch_cfg = thinking_effort.get_thinking_config_for_model("antigravity-harness", "gemini-pro-orchestrator-neon")
    assert orch_cfg["options"] == []
    models.forget()


def test_parse_model_selection_normalizes_db_and_transcript_formats():
    from openprogram.runtime.harnesses.antigravity import client

    assert client.parse_model_selection("gemini-4-neon", "Gemini Neon (XHigh)") == ("gemini-4-neon", "xhigh")
    assert client.parse_model_selection("gemini-4-hydrogen-tiered-high", "") == ("gemini-4-hydrogen", "high")
    assert client.parse_model_selection("", "Gemini 4 Hydrogen (High)") == ("gemini-4-hydrogen", "high")
    assert client.parse_model_selection("", "Claude Opus 5.5 (Medium)") == ("claude-opus-5-5", "medium")
    assert client.parse_model_selection("", "Orchestrator (Neon)") == ("gemini-pro-orchestrator-neon", None)
    assert client.parse_model_selection("", "Gemini Neon (Extra High)") == ("gemini-4-neon", "xhigh")


def test_permission_preset_change_emits_agent_settings_changed(monkeypatch):
    from openprogram.runtime.harnesses.antigravity import client

    client.clear_permission_preset_cache()
    frames: list[dict] = []
    presets = iter([
        "AGENT_PERMISSION_PRESET_AUTO",
        "AGENT_PERMISSION_PRESET_AUTO",
        "AGENT_PERMISSION_PRESET_TURBO",
    ])
    monkeypatch.setattr(client, "hub", lambda app_home=None: (4242, "tok"))
    monkeypatch.setattr(client, "_post", lambda *a, **kw: {"globalPreset": next(presets)})
    monkeypatch.setattr("openprogram.runtime.events.emit_ws_frame", frames.append)

    assert client.permission_preset(refresh=True) == "AGENT_PERMISSION_PRESET_AUTO"
    assert frames == []  # Initial read establishes baseline without spurious broadcast.
    assert client.permission_preset(refresh=True) == "AGENT_PERMISSION_PRESET_AUTO"
    assert frames == []  # Unchanged preset does not broadcast.
    assert client.permission_preset(refresh=True) == "AGENT_PERMISSION_PRESET_TURBO"
    assert frames == [{"type": "agent_settings_changed", "data": {}}]
    client.clear_permission_preset_cache()


def test_app_turn_reconciles_executed_model_and_effort_from_db(app, monkeypatch):
    import sqlite3
    from openprogram.state.store.session.branch_config import config_for_branch

    def _varint(n: int) -> bytes:
        out = b""
        while True:
            byte = n & 0x7F
            n >>= 7
            if not n:
                return out + bytes([byte])
            out += bytes([byte | 0x80])

    def _field(num: int, data: bytes) -> bytes:
        return _varint(num << 3 | 2) + _varint(len(data)) + data

    # Pre-create conversation db showing Antigravity actually ran Claude Opus 5.5 (Medium) on step 1.
    db_path = app.home / "conversations" / "c1.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    kv = _field(1, b"last_step_index") + _field(2, b"0")
    gen = _field(1, _field(19, b"claude-opus-5-5") + _field(20, kv) + _field(21, b"Claude Opus 5.5 (Medium)"))
    con = sqlite3.connect(db_path)
    con.executescript(
        "CREATE TABLE steps (idx integer PRIMARY KEY, metadata blob);"
        "CREATE TABLE gen_metadata (idx integer PRIMARY KEY, data blob);"
    )
    con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (gen,))
    con.commit()
    con.close()

    app.sessions.update_branch_config("s1", None, {
        "harness": "antigravity",
        "provider_override": "antigravity-harness",
        "model_override": "gemini-4-neon",
        "thinking_effort": "xhigh",
    })
    app.reply = [{"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Done."}]
    req = _request("hi", model="antigravity-harness/gemini-4-neon")
    req.thinking_effort = "xhigh"
    _run(req)

    row = app.sessions.get_session("s1")
    cfg = config_for_branch(row, row.get("active_branch_id"))
    assert cfg["model_override"] == "claude-opus-5-5"
    assert cfg["thinking_effort"] == "medium"


def test_list_annotations_paginates_and_never_launches_closed_app(monkeypatch):
    from openprogram.runtime.harnesses.antigravity import client

    monkeypatch.setattr(client, "hub", lambda app_home=None: None)
    monkeypatch.setattr(client, "running", lambda *a, **kw: pytest.fail("must not launch closed app"))
    assert client.list_annotations() is None

    pages = [
        {
            "conversations": [
                {"id": "c1", "annotations": {"title": "First", "pinned": True, "archived": False}},
            ],
            "nextPageToken": "p2",
        },
        {
            "conversations": [
                {"id": "c2", "annotations": {"title": "Second", "pinned": False}},
            ],
            "nextPageToken": "",
        },
    ]
    seen_tokens: list[str] = []

    def fake_post(port, token, service, method, body, timeout=5.0):
        assert service == client.CONVERSATIONS and method == "ListConversations"
        seen_tokens.append(str(body.get("pageToken") or ""))
        return pages.pop(0)

    monkeypatch.setattr(client, "hub", lambda app_home=None: (4242, "tok"))
    monkeypatch.setattr(client, "_post", fake_post)
    result = client.list_annotations()
    assert seen_tokens == ["", "p2"]
    assert result == {
        "c1": {"pinned": True, "title": "First", "archived": False},
        "c2": {"pinned": False, "title": "Second", "archived": False},
    }


def test_live_sync_refreshes_preset_and_syncs_pinned_with_anti_clobber(tmp_path, monkeypatch):
    from openprogram.runtime.harnesses.antigravity import client, live_sync
    from openprogram.state.store import SessionStore
    from openprogram.state.store.session.external_import import live as ext_live
    from openprogram.state.store.session.external_import.model import ANTIGRAVITY
    from tests.support.sources import put_entry

    store = SessionStore(tmp_path / "sessions")
    try:
        # s1 starts unpinned locally; s2 starts pinned locally (must not be unpinned on first observation).
        store.create_session("s1", "main", title="One", source=ANTIGRAVITY, pinned=False,
                             imported_from={"agent": ANTIGRAVITY, "source_id": "c1"})
        store.create_session("s2", "main", title="Two", source=ANTIGRAVITY, pinned=True,
                             imported_from={"agent": ANTIGRAVITY, "source_id": "c2"})
        put_entry(store, "s1", ANTIGRAVITY, "c1", {"turns": 1})
        put_entry(store, "s2", ANTIGRAVITY, "c2", {"turns": 1})

        # Closed app -> no-op, never launches.
        monkeypatch.setattr(client, "hub", lambda app_home=None: None)
        monkeypatch.setattr(client, "running", lambda *a, **kw: pytest.fail("must not launch closed app"))
        assert live_sync.sync_once(store=store) == set()

        # Running app -> refreshes preset and syncs pins.
        preset_calls: list[bool] = []
        annotations = {
            "c1": {"pinned": True, "title": "One", "archived": False},
            "c2": {"pinned": False, "title": "Two", "archived": False},
        }
        updated_events: list[tuple[str, dict]] = []
        monkeypatch.setattr(client, "hub", lambda app_home=None: (4242, "tok"))
        monkeypatch.setattr(client, "permission_preset", lambda **kw: preset_calls.append(bool(kw.get("refresh"))) or "AGENT_PERMISSION_PRESET_AUTO")
        monkeypatch.setattr(client, "list_annotations", lambda **kw: dict(annotations))
        monkeypatch.setattr(ext_live, "sync_enabled", lambda: True)

        changed = live_sync.sync_once(store=store, on_session_updated=lambda sid, fields: updated_events.append((sid, fields)))
        assert preset_calls == [True]
        assert changed == {"s1"}
        assert store.get_session("s1")["pinned"] is True
        assert store.get_session("s2")["pinned"] is True  # first observation never unpins local pin
        assert updated_events == [("s1", {"pinned": True})]

        # Local user unpins s1 in OpenProgram; Antigravity still reports pinned=True -> anti-clobber keeps False.
        store.update_session("s1", pinned=False)
        assert live_sync.sync_once(store=store) == set()
        assert store.get_session("s1")["pinned"] is False

        # Re-pin locally, then Antigravity itself unpins c1 -> sync propagates False.
        store.update_session("s1", pinned=True)
        annotations["c1"] = {"pinned": False, "title": "One", "archived": False}
        assert live_sync.sync_once(store=store) == {"s1"}
        assert store.get_session("s1")["pinned"] is False
    finally:
        store.close()


def test_picked_reply_preserves_antigravity_app_thread_flag():
    from openprogram.interfaces.server.routes.execution.runtime import picked_reply

    row = {
        "id": "s-ag-app",
        "harness": "antigravity",
        "provider_override": "antigravity-harness",
        "model_override": "gemini-4-neon",
        "harness_threads": {"antigravity-harness": {"main": {"thread_id": "conv-1"}}},
    }
    reply = picked_reply(row)
    assert reply["chat"].get("antigravity_app_thread") is True

    agy_row = {
        "id": "s-agy",
        "harness": "antigravity",
        "provider_override": "antigravity-harness",
        "model_override": "gemini-4-neon",
        "harness_threads": {"antigravity-harness": {"main": {"thread_id": "conv-2", "via": "agy"}}},
    }
    assert "antigravity_app_thread" not in picked_reply(agy_row)["chat"]


def test_starting_model_normalizes_db_alias_gemini_4_helium():
    from openprogram.runtime.harnesses.antigravity import client
    from openprogram.runtime.harnesses.antigravity.engine import _starting_model

    catalog = list(client.MODELS)
    assert _starting_model("gemini-4-helium", "high", catalog=catalog) == "gemini-helium-high"
    assert _starting_model("gemini-4-helium-low", None, catalog=catalog) == "gemini-helium-low"


def test_live_sync_reconciles_titles_with_user_lock_scaffolding_repair_and_secret_redaction(tmp_path, monkeypatch):
    from openprogram.runtime.harnesses.antigravity import client, live_sync
    from openprogram.state.store import SessionStore
    from openprogram.state.store.session.external_import import live as ext_live
    from openprogram.state.store.session.external_import.model import ANTIGRAVITY
    from tests.support.sources import put_entry

    store = SessionStore(tmp_path / "sessions")
    try:
        win_ref = "- [项目根目录](/C:/Users/fzkuj/Dropbox/LLM Knowledge) C:\\Users\\fzkuj\\Dropbox\\LLM Knowledge"
        # s1: normal synced session whose title + pin both update live.
        store.create_session(
            "s1", "main", title="Old Fallback", source=ANTIGRAVITY, pinned=False,
            imported_from={"agent": ANTIGRAVITY, "source_id": "c1", "title": "Old Fallback"},
        )
        # s2: manually renamed by the user -> live title change MUST NOT overwrite.
        store.create_session(
            "s2", "main", title="My Manual Title", source=ANTIGRAVITY, pinned=False,
            _user_titled=True,
            imported_from={"agent": ANTIGRAVITY, "source_id": "c2", "title": "Original"},
        )
        # s3: legacy scaffolding title without imported_from["title"] -> repaired by live title.
        store.create_session(
            "s3", "main", title=win_ref, source=ANTIGRAVITY, pinned=False,
            imported_from={"agent": ANTIGRAVITY, "source_id": "c3"},
        )
        put_entry(store, "s1", ANTIGRAVITY, "c1", {"turns": 1, "title": "Old Fallback"})
        put_entry(store, "s2", ANTIGRAVITY, "c2", {"turns": 1, "title": "Original"})
        put_entry(store, "s3", ANTIGRAVITY, "c3", {"turns": 1, "title": win_ref})

        secret = "sk-proj-" + "A1b2" * 10
        annotations = {
            "c1": {"pinned": True, "title": f"Real Title {secret}", "archived": False},
            "c2": {"pinned": False, "title": "Antigravity Renamed", "archived": False},
            "c3": {"pinned": False, "title": "Knowledge Base Cleanup", "archived": False},
        }
        updated_events: list[tuple[str, dict]] = []
        monkeypatch.setattr(client, "hub", lambda app_home=None: (4242, "tok"))
        monkeypatch.setattr(client, "permission_preset", lambda **kw: "AGENT_PERMISSION_PRESET_AUTO")
        monkeypatch.setattr(client, "list_annotations", lambda **kw: dict(annotations))
        monkeypatch.setattr(ext_live, "sync_enabled", lambda: True)

        changed = live_sync.sync_once(
            store=store,
            on_session_updated=lambda sid, fields: updated_events.append((sid, fields)),
        )
        assert changed == {"s1", "s3"}
        assert store.get_session("s1")["title"] == "Real Title [secret removed]"
        assert store.get_session("s1")["pinned"] is True
        assert store.get_session("s2")["title"] == "My Manual Title"
        assert store.get_session("s3")["title"] == "Knowledge Base Cleanup"
        assert dict(updated_events) == {
            "s1": {"pinned": True, "title": "Real Title [secret removed]"},
            "s3": {"title": "Knowledge Base Cleanup"},
        }

        # Second identical pass is a complete no-op.
        updated_events.clear()
        assert live_sync.sync_once(
            store=store,
            on_session_updated=lambda sid, fields: updated_events.append((sid, fields)),
        ) == set()
        assert updated_events == []
    finally:
        store.close()
