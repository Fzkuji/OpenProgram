"""A message sent while an Antigravity turn runs: the app takes it into the running
conversation, agy in another run of the same turn."""
from __future__ import annotations

import sys
import threading
from types import SimpleNamespace

import pytest

from . import test_antigravity_agy as _agy, test_antigravity_engine as _app

# Shared pytest fixtures, bound at module level so pytest collects them here.
agy_cli, app = _agy.agy_cli, _app.app


class Steering:
    """The execution's queue of sent messages. The engine looks at it between two reads of
    the transcript, so each look also does the next thing of ``script``: a callable, or
    None to let the engine look once more."""

    def __init__(self, monkeypatch, tmp_path) -> None:
        from openprogram.runtime.conversation.turn_runtime import loop_runner

        self.queue: list[dict] = []
        self.script: list = []
        self.folder = tmp_path
        self.context = {"safe_point_hook": SimpleNamespace(take_open_steers=self._look), "steer_inputs": self.queue}
        monkeypatch.setattr(loop_runner, "_steering_source", self._source)

    def _look(self) -> None:
        if self.script and (step := self.script.pop(0)) is not None:
            step()

    def say(self, text: str, *, picture: bytes | None = None):
        def put() -> None:
            images = []
            if picture is not None:
                (self.folder / "shot.png").write_bytes(picture)
                images = [{"path": str(self.folder / "shot.png"), "media_type": "image/png"}]
            self.queue.append({"command_id": f"c{text}", "payload": {"message": text, "images": images}})
        return put

    def _source(self, _req, **_kwargs):
        delivered: dict[str, dict] = {}

        async def take() -> list:
            messages = []
            while self.queue:
                item = self.queue.pop(0)
                text = item["payload"]["message"]
                delivered[f"n-{text}"] = {"type": "user_message", "msg_id": f"n-{text}", "content": text,
                                          "timestamp": 1.0, "command_id": item["command_id"], "steering": True}
                messages.append(SimpleNamespace(recorded_as=f"n-{text}"))
            return messages
        return take, delivered


@pytest.fixture
def steering(monkeypatch, tmp_path) -> Steering:
    return Steering(monkeypatch, tmp_path)


def _turn(steering, req, *, history=None, cancel=None):
    from openprogram.runtime.harnesses.antigravity.engine import AntigravityEngine

    frames: list[dict] = []
    blocks: list[dict] = []
    text, usage, _calls = AntigravityEngine().run_turn(
        req=req, history=history or [], on_event=frames.append, cancel_event=cancel or threading.Event(),
        assistant_msg_id=f"{req.user_msg_id}_reply", ordered_blocks_out=blocks, execution_context=steering.context)
    shown = [f["data"]["content"] for f in frames if f["data"].get("steering")]
    assert shown == [b["text"] for b in blocks if b["type"] == "steering"]
    return text, usage, [b["text"] if "text" in b else b["tool"] for b in blocks]


@pytest.fixture
def writes(app, monkeypatch):
    """What the app writes in the conversation, each a thing to do; it takes messages and
    writes nothing on its own."""
    from openprogram.runtime.harnesses.antigravity import client

    monkeypatch.setattr(client, "send", lambda cid, text, pictures=None: (
        app.sent.append((cid, text)), app.pictures.append(pictures or [])))

    def step(**fields):
        return lambda: app.write("c1", fields)
    return SimpleNamespace(
        said=lambda text: step(source="USER_EXPLICIT", type="USER_INPUT",
                               content=f"<USER_REQUEST>\n{text}\n</USER_REQUEST>"),
        call=step(source="MODEL", type="PLANNER_RESPONSE",
                  tool_calls=[{"name": "run_command", "args": {"CommandLine": "ls"}}]),
        result=step(source="MODEL", type="RUN_COMMAND", content="a.txt"),
        reply=lambda text: step(source="MODEL", type="PLANNER_RESPONSE", content=text),
    )


def _record(fake) -> dict:
    return next(iter(fake.sessions.get_session("s1")["harness_threads"]["antigravity-harness"].values()))


def _own(fake) -> list[str]:
    return _record(fake)["own_turns"]


def test_the_app_gets_a_message_while_its_command_runs(app, writes, steering):
    sent_during_the_command = []
    steering.script = [
        writes.said("start"), writes.call, steering.say("also the tests"),
        lambda: sent_during_the_command.append(app.sent[-1]),
        writes.result, writes.said("also the tests"), writes.reply("Both done."),
    ]
    text, _usage, blocks = _turn(steering, _app._request("start"))
    assert sent_during_the_command == [("c1", "also the tests")]
    assert text == "Both done." and blocks[1:] == ["also the tests", "Both done."]
    assert _own(app) == ["step:0", "step:3"]


@pytest.mark.parametrize("together", [False, True])
def test_messages_the_app_kept_for_after_the_reply_are_answered_in_the_turn(app, writes, steering, together):
    kept = ([writes.said("second\n\nthird")] if together else [writes.said("second"), writes.said("third")])
    steering.script = [
        writes.said("start"), steering.say("second"), steering.say("third"), writes.reply("First."), None, None,
        *kept, writes.reply("The rest."),
    ]
    text, _usage, _blocks = _turn(steering, _app._request("start"))
    assert "First." in text and text.endswith("The rest.")
    assert _own(app) == (["step:0", "step:2"] if together else ["step:0", "step:2", "step:3"])


def test_a_message_sent_as_the_reply_is_read_is_still_this_turns(app, writes, steering):
    def reply_and_say() -> None:
        writes.reply("First.")()
        steering.script.insert(0, steering.say("second"))
    steering.script = [writes.said("start"), reply_and_say, None, writes.said("second"), writes.reply("Second.")]
    text, _usage, _blocks = _turn(steering, _app._request("start"))
    assert text.startswith("First.") and text.endswith("Second.")


def test_a_message_with_a_picture_goes_as_the_first_one_does(app, writes, steering):
    marker = '[attachment: shot.png (png, 1 KB) @json "/w/shot.png" @previewjson "/w/shot.png"]'
    steering.script = [
        writes.said("start"), steering.say(f"{marker}\n\nwhat is this?", picture=b"png!"),
        writes.said("what is this?"), writes.reply("A cat."),
    ]
    text, _usage, _blocks = _turn(steering, _app._request("start"))
    assert app.sent[1] == ("c1", "what is this?") and app.pictures[1] == [("image/png", b"png!")]
    assert text == "A cat."


def test_a_message_the_app_refused_is_sent_again_after_the_reply(app, writes, steering, monkeypatch):
    from openprogram.runtime.harnesses.antigravity import client

    send, refused = client.send, []

    def busy_once(cid, text, pictures=None):
        if text == "second" and not refused:
            refused.append(text)
            raise client.AntigravityError("busy")
        send(cid, text, pictures)
    monkeypatch.setattr(client, "send", busy_once)
    steering.script = [writes.said("start"), steering.say("second"), writes.reply("First."), None,
                       writes.said("second"), writes.reply("Second.")]
    text, _usage, _blocks = _turn(steering, _app._request("start"))
    assert refused and app.sent == [("c1", "start"), ("c1", "second")] and text.endswith("Second.")


def test_a_message_that_never_arrives_fails_the_turn_with_its_reply_kept(app, writes, steering, monkeypatch):
    from openprogram.models.providers.failures.errors import LLMError
    from openprogram.runtime.harnesses.antigravity import engine

    monkeypatch.setattr(engine, "SENT_SECONDS", 0.2)
    steering.script = [writes.said("start"), steering.say("second"), writes.reply("First.")]
    with pytest.raises(LLMError, match="did not reach"):
        _turn(steering, _app._request("start"))
    record = _record(app)
    assert record["seen"] == "n-second" and record["own_turns"] == ["step:0"]


def test_a_message_typed_in_the_app_and_its_answer_stay_out_of_the_turn(app, writes, steering):
    steering.script = [
        writes.said("start"), writes.call, writes.result, steering.say("second"), writes.said("typed in the app"),
        writes.reply("For the app."), writes.said("second"), writes.reply("For the second."),
    ]
    text, _usage, _blocks = _turn(steering, _app._request("start"))
    assert text == "For the second." and _own(app) == ["step:0", "step:5"]


def test_a_message_typed_in_the_app_ends_a_turn_that_waits_for_none(app, writes, steering):
    steering.script = [writes.said("start"), writes.call, writes.result, writes.said("typed in the app"),
                       writes.reply("For the app.")]
    text, _usage, _blocks = _turn(steering, _app._request("start"))
    assert text == "" and _own(app) == ["step:0"]


def test_a_call_made_before_a_message_typed_in_the_app_keeps_its_result(app, writes, steering):
    cancel = threading.Event()
    steering.script = [
        writes.said("start"), writes.call, steering.say("second"), writes.said("typed in the app"), writes.result,
        writes.reply("For the app."), writes.said("second"), writes.reply("For the second."),
        *[None] * 5, cancel.set,  # ends a turn that waits for the result for ever
    ]
    text, _usage, _blocks = _turn(steering, _app._request("start"), cancel=cancel)
    assert text == "For the second." and not cancel.is_set()


def test_a_call_the_app_gave_up_for_a_message_does_not_keep_the_turn_open(app, writes, steering):
    cancel = threading.Event()
    steering.script = [
        writes.said("start"), writes.call, steering.say("second"), writes.said("second"), writes.reply("Second."),
        *[None] * 5, cancel.set,  # ends a turn that waits for the result for ever
    ]
    text, _usage, _blocks = _turn(steering, _app._request("start"), cancel=cancel)
    assert text == "Second." and not cancel.is_set()


def test_a_message_the_app_put_in_one_with_the_turns_own_is_answered(app, writes, steering, monkeypatch):
    from openprogram.runtime.harnesses.antigravity import engine

    monkeypatch.setattr(engine, "SENT_SECONDS", 0.2)
    steering.script = [steering.say("second"), writes.said("start\n\nsecond"), writes.reply("Both.")]
    text, _usage, _blocks = _turn(steering, _app._request("start"))
    assert text == "Both." and _own(app) == ["step:0"]


def test_a_stopped_turn_leaves_a_refused_message_for_the_next_turn_to_tell(app, writes, steering, monkeypatch):
    from openprogram.runtime.harnesses import handoff
    from openprogram.runtime.harnesses.antigravity import client

    send = client.send

    def refuses(cid, text, pictures=None):
        if text == "second":
            raise client.AntigravityError("busy")
        send(cid, text, pictures)
    monkeypatch.setattr(client, "send", refuses)
    cancel = threading.Event()
    steering.script = [writes.said("start"), steering.say("second"), None, cancel.set]
    _turn(steering, _app._request("start"), cancel=cancel)
    history = [{"id": "m1", "role": "user", "content": "start"}, {"id": "n-second", "role": "user", "content": "second"},
               {"id": "m1_reply", "role": "assistant", "content": ""}]
    plan = handoff.plan_thread({"main": _record(app)}, "main", history, "next")
    assert plan.action == "resume" and [m["content"] for m in plan.missed] == ["second"]


def test_a_message_waits_for_the_command_the_conversation_is_at(app, writes, steering, monkeypatch):
    """The app was at a command of its own when the turn was sent, for longer than a
    message may take to show."""
    import time
    from openprogram.runtime.harnesses import handoff
    from openprogram.runtime.harnesses.antigravity import engine

    monkeypatch.setattr(engine, "SENT_SECONDS", 0.1)
    handoff.write_record(app.sessions, "s1", "antigravity-harness", "main",
                         {"thread_id": "c1", "via": "app", "seen": "h_reply", "own_turns": ["step:0"]})
    command = {"step_index": 1, "source": "MODEL", "type": "RUN_COMMAND", "content": "x"}
    app.write("c1", {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "before"})
    app.write("c1", {**command, "status": "RUNNING"})
    steering.script = [
        lambda: time.sleep(0.15), lambda: time.sleep(0.15), lambda: app.write("c1", command),
        lambda: app.write("c1", {"step_index": 2, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "next"}),
        lambda: app.write("c1", {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Now."}),
    ]
    history = [{"id": "h", "role": "user", "content": "before"}, {"id": "h_reply", "role": "assistant", "content": "x"}]
    text, _usage, _blocks = _turn(steering, _app._request("next", msg="m2"), history=history)
    assert text == "Now." and _own(app) == ["step:0", "step:2"]


def test_a_stopped_turn_keeps_the_message_the_app_had_just_taken(app, writes, steering):
    cancel = threading.Event()

    def take_and_stop() -> None:
        writes.call()
        app.write("c1", {"source": "MODEL", "type": "RUN_COMMAND", "status": "RUNNING", "content": ""})
        writes.said("second")()
        cancel.set()
    steering.script = [writes.said("start"), steering.say("second"), take_and_stop]
    _turn(steering, _app._request("start"), cancel=cancel)
    assert app.cancelled == ["c1"] and _own(app) == ["step:0", "step:3"]


def test_agy_answers_a_message_in_another_run_of_the_turn(agy_cli, steering):
    def says(text: str, usage: dict, **more) -> dict:
        return {"steps": [{"source": "MODEL", "type": "PLANNER_RESPONSE", "content": text}],
                "envelope": {"response": text, "num_turns": 1, "usage": usage}, **more}
    agy_cli.script([
        says("Done.", {"input_tokens": 100, "output_tokens": 20, "thinking_tokens": 5, "cache_read_tokens": 10}),
        says("Done.", {"input_tokens": 150, "output_tokens": 30, "thinking_tokens": 10, "cache_read_tokens": 50}),
    ])
    steering.script = [steering.say("also the tests", picture=b"png!")]
    text, usage, blocks = _turn(steering, _agy._request("start"))
    first, second = agy_cli.runs()
    assert first["argv"][:2] == ["-p", "start"] and "-r" not in first["argv"]
    assert second["argv"][1].startswith("also the tests\n\n[1 attached image could not be passed on")
    assert second["argv"][second["argv"].index("-r") + 1] == "conv-1"
    assert blocks == ["Done.", "also the tests", "Done."]
    assert (usage["input_tokens"], usage["output_tokens"], usage["cache_read_tokens"]) == (250, 65, 60)
    assert usage["agent_iteration_count"] == 2 and _own(agy_cli) == ["step:0", "step:2"]


def test_a_message_agy_failed_before_reading_is_told_with_the_next_turn(agy_cli, steering):
    from openprogram.models.providers.failures.errors import LLMError

    agy_cli.script([
        {"steps": [{"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Done."}],
         "envelope": {"response": "Done."}},
        {"unread": True, "envelope": None, "exit": 1},
    ])
    steering.script = [steering.say("second")]
    with pytest.raises(LLMError):
        _turn(steering, _agy._request("start"))
    assert len(agy_cli.runs()) == 2 and _record(agy_cli)["seen"] == "m1"


@pytest.mark.skipif(sys.platform != "win32", reason="the length of a Windows command line")
def test_a_message_too_long_for_agys_command_line_is_told_with_the_next_turn(agy_cli, steering):
    from openprogram.models.providers.failures.errors import ErrorReason, LLMError

    agy_cli.script([{"steps": [{"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Done."}],
                     "envelope": {"response": "Done."}}])
    steering.script = [steering.say("y" * 33_000)]
    with pytest.raises(LLMError, match="the message is too long: Windows starts") as caught:
        _turn(steering, _agy._request("start"))
    assert caught.value.reason is ErrorReason.INVALID_REQUEST
    assert len(agy_cli.runs()) == 1 and _record(agy_cli)["seen"] == "m1"
