"""Hooks that post to a URL or ask the model (runtime/events/hook_handlers.py)."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from openprogram.runtime.events import make_event
from openprogram.runtime.events import hook_handlers
from openprogram.runtime.events.hook_handlers import denial, subscriber, verdict
from openprogram.runtime.events.shell_hooks import install_config_hooks


@pytest.fixture()
def endpoint():
    """A local endpoint that records what it got and answers ``reply``."""
    state = {"reply": (200, "{}"), "got": [], "headers": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            state["got"].append(json.loads(body))
            state["headers"].append(dict(self.headers))
            status, text = state["reply"]
            self.send_response(status)
            self.end_headers()
            self.wfile.write(text.encode())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{server.server_port}/hook"
    yield state
    server.shutdown()


def _event(tool="bash"):
    return make_event("tool.before", "tool", {"tool": tool, "arguments": {"command": "ls"}})


def test_an_http_gate_posts_the_event_and_reads_the_decision(endpoint, monkeypatch):
    monkeypatch.setenv("HOOK_TOKEN", "secret")
    _, gate = subscriber({"type": "http", "url": endpoint["url"],
                          "headers": {"Authorization": "Bearer $HOOK_TOKEN"}}, "gate")
    assert gate(_event()) is None
    assert endpoint["got"][0]["payload"]["tool"] == "bash"
    assert endpoint["headers"][0]["Authorization"] == "Bearer secret"

    endpoint["reply"] = (200, json.dumps({"decision": "block", "reason": "not on main"}))
    assert gate(_event()) == "not on main"
    endpoint["reply"] = (403, "forbidden here")
    assert gate(_event()) == "forbidden here"


def test_an_http_gate_that_cannot_be_reached_allows():
    _, gate = subscriber({"type": "http", "url": "http://127.0.0.1:9/none", "timeout": 1}, "gate")
    assert gate(_event()) is None


def test_claude_code_replies_deny_too():
    reply = {"hookSpecificOutput": {"permissionDecision": "deny",
                                    "permissionDecisionReason": "no"}}
    assert denial(200, json.dumps(reply)) == "no"
    assert denial(200, json.dumps({"decision": "approve"})) is None
    assert denial(500, "boom") is None


def test_a_prompt_gate_asks_the_model_with_the_event(monkeypatch):
    asked = []

    def build(**_):
        def llm(system, user):
            asked.append(user)
            return 'Sure: {"ok": false, "reason": "it deletes files"}'
        return llm

    import openprogram.models.providers.streaming.background_llm as background
    monkeypatch.setattr(background, "build_background_llm", build)
    _, gate = subscriber({"type": "prompt", "prompt": "Block deletions. Action: $ARGUMENTS"}, "gate")
    assert gate(_event()) == "it deletes files"
    assert asked[0].startswith("Block deletions. Action: {") and '"tool": "bash"' in asked[0]


def test_a_prompt_gate_allows_on_ok_on_garbage_and_without_a_model(monkeypatch):
    import openprogram.models.providers.streaming.background_llm as background
    for answer in ('{"ok": true}', "no idea"):
        monkeypatch.setattr(background, "build_background_llm",
                            lambda answer=answer, **_: (lambda s, u: answer))
        assert subscriber({"type": "prompt", "prompt": "p"}, "gate")[1](_event()) is None
    monkeypatch.setattr(background, "build_background_llm", lambda **_: None)
    assert subscriber({"type": "prompt", "prompt": "p"}, "gate")[1](_event()) is None
    assert verdict('{"ok": false}') == "denied by hook"


def test_a_prompt_gate_can_refuse_what_the_model_did_not_judge(monkeypatch):
    import time

    import openprogram.models.providers.streaming.background_llm as background

    def failing(_system, _user):
        raise RuntimeError("no connection")

    gate = subscriber({"type": "prompt", "prompt": "p", "timeout": 1, "fail_closed": True}, "gate")[1]
    for llm, why in ((None, "no model"), (failing, "no connection"), (lambda s, u: "no idea", "unreadable"),
                     (lambda s, u: "", "unreadable"), (lambda s, u: time.sleep(3), "within 1 seconds")):
        monkeypatch.setattr(background, "build_background_llm", lambda llm=llm, **_: llm)
        assert why in (gate(_event()) or "")
    monkeypatch.setattr(background, "build_background_llm", lambda **_: lambda s, u: '{"ok": true}')
    assert gate(_event()) is None


def test_entries_that_cannot_subscribe_are_skipped():
    assert subscriber({"type": "prompt", "prompt": "p"}, "notify") is None
    assert subscriber({"type": "http", "url": "file:///etc/passwd"}, "gate") is None
    assert subscriber({"type": "http", "url": "http://x"}, "transform") is None
    assert subscriber({"type": "http", "url": "http://x"}, "notify")[0] == "notify"


def test_config_hooks_take_http_and_prompt_entries(endpoint, monkeypatch):
    class Bus:
        def __init__(self):
            self.gates, self.subs = [], []

        def subscribe_gate(self, event_type, gate, name=None):
            self.gates.append((event_type, gate))

        def subscribe(self, function, types):
            self.subs.append((types, function))

    bus = Bus()
    count = install_config_hooks(bus, {
        "tool.before": [{"type": "http", "url": endpoint["url"]},
                        {"type": "prompt", "prompt": "p"},
                        {"type": "agent", "prompt": "verify safety", "max_turns": 3}],
        "tool.after": [{"type": "prompt", "prompt": "p"},
                       {"type": "agent", "prompt": "audit post tool"}],
    })
    assert count == 4 and len(bus.gates) == 3 and len(bus.subs) == 1
    endpoint["reply"] = (200, json.dumps({"ok": False, "reason": "stop"}))
    assert bus.gates[0][1](_event()) == "stop"
    assert hook_handlers.TYPES == ("command", "http", "prompt", "agent")
