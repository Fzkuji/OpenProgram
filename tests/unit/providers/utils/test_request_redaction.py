from __future__ import annotations

import asyncio
import json
import random
import string

import pytest

from openprogram.models.providers.types import (
    AssistantMessage,
    Context,
    EventDone,
    EventStart,
    EventTextDelta,
    EventTextEnd,
    EventTextStart,
    EventToolCallDelta,
    EventToolCallEnd,
    ImageContent,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from openprogram.models.providers.streams.event_stream import AssistantMessageEventStream
from openprogram.models.providers.request_hygiene import redaction
from openprogram.models.providers.request_hygiene.redaction import NOTE, Vault, redact_context, redacting_stream_fn
from openprogram.state.secrets.shapes import field_secret, secret_values

KEY = "sk-ant-api03-" + "Zk4vQ9tLw2Rb7XcN" * 3
TOKEN = "ghp_" + "q7Wm2Zx9Lr4Tn8Kd5Vb1" * 2
PASSWORD = "hunter2hunter2"


@pytest.fixture(autouse=True)
def _empty_memory(monkeypatch):
    """No values from other tests, and a placeholder key of this test alone."""
    monkeypatch.setattr(redaction, "_placeholder_key", lambda: b"k" * 32)
    for kept in (redaction._seen, redaction._found, redaction._messages):
        kept.clear()
    yield
    for kept in (redaction._seen, redaction._found, redaction._messages):
        kept.clear()


def _shown(value: str) -> str:
    """The placeholder a value gets."""
    vault = Vault()
    vault.add(value)
    return vault.hide(value)


def _message(content) -> AssistantMessage:
    return AssistantMessage(
        content=content, api="anthropic-messages", provider="test", model="m",
        usage=Usage(), timestamp=1,
    )


def test_secrets_become_placeholders_and_come_back() -> None:
    vault = Vault()
    text = f"key {KEY}, token {TOKEN}, password={PASSWORD}, mail me@example.com, again {KEY}"
    redacted = vault.redact(text)
    assert redacted == (
        f"key {_shown(KEY)}, token {_shown(TOKEN)}, password={_shown(PASSWORD)}, "
        f"mail me@example.com, again {_shown(KEY)}"
    )
    assert vault.restore(redacted) == text


def test_mail_addresses_are_replaced_when_asked_for() -> None:
    vault = Vault(emails=True)
    redacted = vault.redact("mail me@example.com")
    assert redacted.startswith("mail [[EMAIL_") and vault.restore(redacted) == "mail me@example.com"


def test_a_key_assigned_to_a_name_is_replaced_once() -> None:
    """A token that is also an assigned value has one placeholder, not a
    placeholder of a placeholder that would come back half restored."""
    vault = Vault()
    for text in (f"API_KEY={KEY}", f'{{"api_key": "{KEY}"}}', f"Authorization: Bearer {KEY}"):
        redacted = vault.redact(text)
        assert redacted == text.replace(KEY, _shown(KEY))
        assert vault.redact(redacted) == redacted
        assert vault.restore(redacted) == text


def test_a_value_is_replaced_where_nothing_marks_it() -> None:
    """The model called a tool with a password it knows by placeholder: the
    call holds the real value, alone, in the next request."""
    call = ToolCall(id="c1", name="login", arguments={"user": "root", "with": PASSWORD})
    context = Context(messages=[
        UserMessage(content=f"DB_PASSWORD={PASSWORD}", timestamp=1),
        _message([call, TextContent(text=f"I signed in with {PASSWORD}")]),
    ])
    assert PASSWORD not in str(redact_context(context, Vault()).model_dump())


def test_a_placeholder_does_not_depend_on_what_stands_before_it() -> None:
    long = Context(messages=[UserMessage(content=f"token: {TOKEN}", timestamp=1),
                             UserMessage(content=f"key: {KEY}", timestamp=2)])
    short = Context(messages=long.messages[1:])
    assert redact_context(long, Vault()).messages[1] == redact_context(short, Vault()).messages[0]


def test_an_unchanged_message_stays_the_same_object() -> None:
    context = Context(messages=[UserMessage(content=f"key: {KEY}", timestamp=1), UserMessage(content="go", timestamp=2)])
    first, second = redact_context(context, Vault()), redact_context(context, Vault())
    assert first.messages[0] is second.messages[0] and first.messages[1] is context.messages[1]


def test_another_secret_leaves_the_messages_before_it_as_they_were_sent() -> None:
    """What the wire form and the token counts keep for a message is kept with the object."""
    first = [UserMessage(content=f"key: {KEY}", timestamp=1), UserMessage(content="go", timestamp=2)]
    more = [*first, UserMessage(content=f"token: {TOKEN}", timestamp=3), UserMessage(content=f"use {TOKEN}", timestamp=4)]
    sent, later = redact_context(Context(messages=first), Vault()), redact_context(Context(messages=more), Vault())
    assert later.messages[0] is sent.messages[0] and later.messages[1] is first[1]
    assert [message.content for message in later.messages[2:]] == [f"token: {_shown(TOKEN)}", f"use {_shown(TOKEN)}"]


def test_a_value_the_user_adds_or_allows_is_followed_in_messages_searched_before(monkeypatch) -> None:
    context = Context(messages=[UserMessage(content=f"key: {KEY}, call it Bluebird-7", timestamp=1)])
    before = redact_context(context, Vault()).messages[0].content
    assert before == f"key: {_shown(KEY)}, call it Bluebird-7"
    monkeypatch.setattr(redaction.choices, "own_entries", lambda: (("Bluebird-7", "project"),))
    vault = Vault()
    hidden = redact_context(context, vault).messages[0].content
    assert hidden == f"key: {_shown(KEY)}, call it {_shown('Bluebird-7')}"
    assert {found["kind"] for found in vault.found.values()} == {"anthropic", "own"}
    allowed = Vault(allowed=frozenset({redaction.choices.digest(KEY, b"k" * 32)}))
    assert redact_context(context, allowed).messages[0].content == f"key: {KEY}, call it {_shown('Bluebird-7')}"


def test_signed_thinking_keeps_words_the_provider_signed() -> None:
    signed = ThinkingContent(thinking=f"password={PASSWORD} or {KEY}", thinking_signature="sig")
    context = Context(messages=[UserMessage(content=f"key {KEY}", timestamp=1), _message([signed])])
    sent = redact_context(context, Vault()).messages[1].content[0]
    assert sent.thinking == f"password={PASSWORD} or {_shown(KEY)}"


def test_the_model_is_told_how_to_use_placeholders() -> None:
    context = Context(system_prompt="be brief", messages=[UserMessage(content=KEY, timestamp=1)])
    assert redact_context(context, Vault()).system_prompt == f"be brief\n\n{NOTE}"
    plain = Context(system_prompt="be brief", messages=[UserMessage(content="hello", timestamp=1)])
    assert redact_context(plain, Vault()) is plain


@pytest.mark.parametrize("line", [
    'password = os.environ["DB_PASSWORD2"]', "password: str | None = None", "token = secrets.token_hex(32)",
    "api_key=settings.openai_api_key_v2", "const token = await getToken2(request);", "password=${DB_PASSWORD1}",
    'api_key = "your-api-key-1234"', "ANTHROPIC_API_KEY=sk-ant-xxxxxxxxxxxxxxxxxxxxxxxx", "token: {{ secrets.TOKEN1 }}",
    "token_type: bearer, max_tokens: 128000", "sk-loading-spinner-container-wrapper-2", "secret_name: prod-db-secret-1",
    "PWD=/home/user1/project2", r"pwd: C:\Users\me1\project2", '"password": "Password must have 8 characters"',
    "https://example.com:8443/a@b", "token = sha256_of_request_v2", "Basic authentication requires version2",
    "key: 9f8a7b6c5d4e3f2a", "commit 3925851bb0c1d2e3f4a5b6c7d8e9f0a1b2c3d4e5", "import token from './token2.js'",
])
def test_code_and_documentation_are_not_secrets(line: str) -> None:
    assert secret_values(line) == []


@pytest.mark.parametrize("form", [
    "DB_PASSWORD={}", 'export API_TOKEN="{}"', '"clientSecret": "{}"', "password: {}", "mysql --password {} -u root",
    "Authorization: Bearer {}", "X-Api-Key: {}", "postgres://admin:{}@db.internal/app", "密码：{}", "api_key: str = '{}'",
    '{{\\"password\\": \\"{}\\"}}', "https://x.test/?token={}&page=2", "secret_key := `{}` ".replace("`", '"'),
])
def test_random_values_are_found_in_every_form(form: str) -> None:
    rng = random.Random(form)
    missed = 0
    for _ in range(300):
        value = "".join(rng.choices(string.ascii_letters + string.digits, k=rng.randint(20, 40)))
        text = f"before\n{form.format(value)}\nafter"
        vault = Vault()
        redacted = vault.redact(text)
        missed += value in redacted
        assert vault.restore(redacted) == text
    assert missed <= 6


@pytest.mark.parametrize(("text", "value"), [
    ("aws_secret_access_key = /JalrXUtnFEMI7K7MDENGbPxRfiCYzEXkMPLEKEY", "/JalrXUtnFEMI7K7MDENGbPxRfiCYzEXkMPLEKEY"),
    ('{"client_secret": "/JalrXUt9FEMI/K7MDENG+bPxRfiC="}', "/JalrXUt9FEMI/K7MDENG+bPxRfiC="),
    ("DB_PASSWORD=@k3Jd92LsQx7", "@k3Jd92LsQx7"), ("password: <k3Jd92LsQx7", ""),
    # A line of a .env file is one value, also with what elsewhere is code or ends a value.
    ("A=1\nDB_PASSWORD=k3Jd(92LsQx7\nB=2", "k3Jd(92LsQx7"), ("DB_PASSWORD=k3Jd92Ls)Qx7)", "k3Jd92Ls)Qx7)"),
    ("export DB_PASSWORD=k3J;d92LsQx7ab8  # the test one", "k3J;d92LsQx7ab8"),
    ("    12\tDB_PASSWORD=k3Jd9,2LsQx7bQ8\r\n", "k3Jd9,2LsQx7bQ8"),
    ("app/.env:3:DB_PASSWORD=[k3Jd92LsQx7", "[k3Jd92LsQx7"),
    ('{"content": "A=1\\nDB_PASSWORD=k3J;d92LsQx7ab8\\nB=2"}', "k3J;d92LsQx7ab8"),
    ("Password=k3Jd92LsQx7;Server=db1", "k3Jd92LsQx7"), ("    token=k3Jd92LsQx7,", "k3Jd92LsQx7"),
    # Paths, references and code.
    ("PRIVATE_KEY=/etc/ssl/k1/9f2aB3c4.pem", ""), ("private_key: /run/secrets/3f9aB2c4D5e6", ""),
    ('token = "@acme/x1-y2z3"', ""), ("password=~/k1/a2b3c4d5", ""), ('api_key = "<token-1a2b>"', ""),
    ("API_KEY=cfg[k1].a2b3()", ""), ("TOKEN=getToken2(x1)", ""), ("    password=mk(a1b2c3d4),", ""),
    ("TOKEN=$(a1b2c3d4)", ""),
])
def test_a_first_character_or_a_bracket_does_not_show_a_random_value(text: str, value: str) -> None:
    assert secret_values(text) == ([value] if value else [])


@pytest.mark.parametrize(("text", "value"), [
    ("DB_PASSWORD=@Summer2024!", "@Summer2024!"), ("DB_PASSWORD=&Sunshine42!", "&Sunshine42!"),
    ('password: "@Welcome2024!"', "@Welcome2024!"), ('password: "~Welcome2024"', "~Welcome2024"),
    ('{"password": "/Welcome2024!"}', "/Welcome2024!"), ("postgres://u:&Summer24!@h/db", "&Summer24!"),
    ('password: "(Summer2024!"', "(Summer2024!"),
    # Paths, references, addresses and sums; and a name that is not a password's.
    ("password = @param2024", ""), ("password=&buffer12", ""), ("password = &buffer1+16", ""),
    ("password: <token-12!>", ""), ("password: /run/secrets/db1!", ""), ('password: "/reset2024?step=1"', ""),
    ('password: "/reset%202024"', ""), ('token: "@Welcome2024!"', ""),
])
def test_a_chosen_password_is_found_behind_the_first_character_of_a_reference(text: str, value: str) -> None:
    assert secret_values(text) == ([value] if value else [])


def test_a_secret_argument_is_known_by_its_name() -> None:
    assert field_secret("dbPassword", "Summer2024!") == "Summer2024!"
    assert field_secret("password", "@Welcome2024!") == "@Welcome2024!"
    assert field_secret("api_key", "k3jf9dkq2mz8") == "k3jf9dkq2mz8"
    assert field_secret("old_string", "k3jf9dkq2mz8") == "" and field_secret("password", "required") == ""


def test_the_same_history_redacts_to_the_same_request() -> None:
    context = Context(system_prompt="be brief", messages=[
        UserMessage(content=f"use {KEY}", timestamp=1),
        ToolResultMessage(tool_call_id="c1", tool_name="read",
                          content=[TextContent(text=f"TOKEN={TOKEN}")], timestamp=2),
    ])
    first = redact_context(context, Vault())
    second = redact_context(context, Vault())
    assert first.model_dump() == second.model_dump()
    assert KEY not in str(first.model_dump()) and TOKEN not in str(first.model_dump())
    # The caller's history is never rewritten.
    assert context.messages[0].content == f"use {KEY}"


def test_binary_data_and_signatures_are_left_alone() -> None:
    image = ImageContent(data="eyJhbGciOi.eyJzdWIiOiIx.c2lnbmF0dXJl", mime_type="image/png")
    call = ToolCall(id="me@example.com", name="send", arguments={"to": "me@example.com"},
                    thought_signature="me@example.com")
    context = Context(messages=[
        UserMessage(content=[image], timestamp=1),
        _message([call]),
    ])
    redacted = redact_context(context, Vault(emails=True))
    assert redacted.messages[0].content[0].data == image.data
    sent = redacted.messages[1].content[0]
    assert sent.id == "me@example.com" and sent.thought_signature == "me@example.com"
    assert sent.arguments["to"].startswith("[[EMAIL_")


def test_nothing_to_redact_leaves_the_stream_untouched() -> None:
    sentinel = object()
    fn = redacting_stream_fn(lambda model, context, options: sentinel)
    context = Context(messages=[UserMessage(content="hello", timestamp=1)])
    assert fn(object(), context, None) is sentinel


def test_the_provider_sees_placeholders_and_the_reply_gets_real_values() -> None:
    async def run() -> None:
        sent: list[Context] = []

        def provider(model, context, options):
            sent.append(context)
            stream = AssistantMessageEventStream()

            async def produce() -> None:
                message = _message([])
                stream.push(EventStart(partial=message))
                stream.push(EventTextStart(content_index=0, partial=message))
                text = ""
                # The placeholder arrives split over three deltas.
                shown = _shown(KEY)
                for piece in ("Using [", shown[1:12], shown[12:] + " now"):
                    text += piece
                    message = _message([TextContent(text=text)])
                    stream.push(EventTextDelta(content_index=0, delta=piece, partial=message))
                stream.push(EventTextEnd(content_index=0, content=text, partial=message))
                call = ToolCall(id="c1", name="bash", arguments={"command": f"curl -H 'x: {shown}'"})
                message = _message([TextContent(text=text), call])
                stream.push(EventToolCallEnd(content_index=1, tool_call=call, partial=message))
                stream.push(EventDone(reason="toolUse", message=message))

            asyncio.create_task(produce())
            return stream

        fn = redacting_stream_fn(provider)
        context = Context(messages=[UserMessage(content=f"call it with {KEY}", timestamp=1)])
        events = [event async for event in fn(object(), context, None)]

        assert KEY not in str(sent[0].model_dump())
        deltas = "".join(e.delta for e in events if e.type == "text_delta")
        assert deltas == f"Using {KEY} now"
        assert all("[[" not in str(e.partial.model_dump()) for e in events if hasattr(e, "partial"))
        done = events[-1]
        assert done.message.content[0].text == f"Using {KEY} now"
        assert done.message.content[1].arguments == {"command": f"curl -H 'x: {KEY}'"}
        tool_end = next(e for e in events if e.type == "toolcall_end")
        assert tool_end.tool_call.arguments == {"command": f"curl -H 'x: {KEY}'"}

    asyncio.run(run())


def test_a_reply_cut_off_without_an_end_reads_as_it_does_without_secrets() -> None:
    async def run() -> None:
        async def provider(model, context, options):
            yield EventStart(partial=_message([]))

        context = Context(messages=[UserMessage(content=f"call it with {KEY}", timestamp=1)])
        stream = redacting_stream_fn(provider)(object(), context, None)
        assert [event.type async for event in stream] == ["start"]
        with pytest.raises(RuntimeError, match="without a final message"):
            await stream.result()

    asyncio.run(run())


def test_a_bracket_at_the_end_of_the_reply_is_not_lost() -> None:
    async def run() -> None:
        def provider(model, context, options):
            stream = AssistantMessageEventStream()

            async def produce() -> None:
                message = _message([TextContent(text="see [")])
                stream.push(EventStart(partial=message))
                stream.push(EventTextStart(content_index=0, partial=message))
                stream.push(EventTextDelta(content_index=0, delta="see [", partial=message))
                stream.push(EventTextEnd(content_index=0, content="see [", partial=message))
                stream.push(EventDone(reason="stop", message=message))

            asyncio.create_task(produce())
            return stream

        fn = redacting_stream_fn(provider)
        context = Context(messages=[UserMessage(content=f"{KEY}", timestamp=1)])
        events = [event async for event in fn(object(), context, None)]
        assert "".join(e.delta for e in events if e.type == "text_delta") == "see ["

    asyncio.run(run())


def test_a_stop_reaches_the_provider_request_under_the_redaction_wrapper() -> None:
    from openprogram.models.providers.streams.event_stream import close_stream

    async def run() -> None:
        ended: list[bool] = []

        def provider(model, context, options):
            stream = AssistantMessageEventStream()

            async def produce() -> None:
                stream.push(EventStart(partial=_message([])))
                try:
                    await asyncio.Event().wait()
                finally:
                    ended.append(True)

            stream.attach_producer(asyncio.ensure_future(produce()))
            return stream

        fn = redacting_stream_fn(provider)
        context = Context(messages=[UserMessage(content=f"call it with {KEY}", timestamp=1)])
        stream = fn(object(), context, None)
        assert (await stream.__anext__()).type == "start"

        await close_stream(stream)  # what a stopped turn does with its response stream

        assert ended == [True]

    asyncio.run(run())


def test_a_restarted_reply_does_not_inherit_a_half_placeholder() -> None:
    from openprogram.models.providers.types import EventRetry

    async def run() -> None:
        def provider(model, context, options):
            stream = AssistantMessageEventStream()

            async def produce() -> None:
                stream.push(EventStart(partial=_message([])))
                # The first attempt stops inside a placeholder...
                stream.push(EventTextDelta(content_index=0, delta="Using [[SEC",
                                           partial=_message([TextContent(text="Using [[SEC")])))
                stream.push(EventRetry(attempt=2, reason="transport", restart=True))
                # ...and the request is sent again from its start.
                message = _message([TextContent(text="Fresh")])
                stream.push(EventTextDelta(content_index=0, delta="Fresh", partial=message))
                stream.push(EventDone(reason="stop", message=message))

            asyncio.create_task(produce())
            return stream

        fn = redacting_stream_fn(provider)
        context = Context(messages=[UserMessage(content=f"call it with {KEY}", timestamp=1)])
        events = [event async for event in fn(object(), context, None)]
        deltas = [e.delta for e in events if e.type == "text_delta"]
        assert deltas == ["Using ", "Fresh"]

    asyncio.run(run())


def test_a_tool_calls_deltas_stay_valid_json() -> None:
    pem = "-----BEGIN PRIVATE KEY-----\n" + "MIIEvQIBADANBgkqhkiG9w0B\n" * 12 + "-----END PRIVATE KEY-----"

    async def run() -> None:
        shown = _shown(pem)
        message = _message([])

        async def provider():
            arguments = json.dumps({"content": shown})
            for piece in (arguments[:20], arguments[20:]):
                yield EventToolCallDelta(content_index=0, delta=piece, partial=message)
            call = ToolCall(id="c1", name="write", arguments={"content": shown})
            yield EventToolCallEnd(content_index=0, tool_call=call, partial=message)

        vault = Vault()
        vault.add(pem)
        events = [event async for event in redaction.restored_events(provider(), vault)]
        assert json.loads("".join(e.delta for e in events if e.type == "toolcall_delta")) == {"content": pem}
        assert events[-1].tool_call.arguments == {"content": pem}

    asyncio.run(run())


@pytest.mark.parametrize(("powershell", "before", "value", "expected"), [
    (False, "curl -u 'me:", "it's", "it'\\''s"),
    (True, "curl -u 'me:", "it's", "it''s"),
    (False, 'echo "', 'a"$b`', '\\"'.join(("a", "")) + "\\$b\\`"),
    (True, 'echo "', 'a"$b', 'a`"`$b'),
    (False, "echo \"don't\" ", "a$b", "a$b"),
    (False, "curl -d '{\"p\": \"", 'a"b', 'a\\"b'),
    (False, "cat > x <<'EOF'\nP=\"", "a$b", "a$b"),
])
def test_a_value_fits_the_word_of_a_shell_command(powershell, before, value, expected) -> None:
    assert redaction.fitted_command(value, before, powershell=powershell) == expected


def test_a_shell_command_runs_with_the_value_itself(monkeypatch) -> None:
    from types import SimpleNamespace

    from openprogram.host._platform import command_shell

    monkeypatch.setattr(command_shell, "resolve_shell", lambda: SimpleNamespace(is_powershell=False))
    vault = Vault()
    vault.add("it's a moon")
    call = ToolCall(id="1", name="bash", arguments={"command": f"echo '{vault.hide(chr(39).join(('it', 's a moon')))}'"})
    restored = redaction._commands_restored(_message([call]), vault)
    assert restored.content[0].arguments["command"] == "echo 'it'\\''s a moon'"


def test_a_call_that_names_an_unknown_placeholder_does_not_run() -> None:
    from openprogram.runtime.tool_calls.call import GuardedToolCall
    from openprogram.models.providers.types import AgentTool

    for held in (redaction._unknown, redaction._literal):
        held.clear()
    tool = AgentTool(name="write", description="", label="write", parameters={"type": "object"},
                     execute=lambda *_: None)
    problem = lambda text: GuardedToolCall(tool, ToolCall(id="1", name="write", arguments={"content": text})).problem  # noqa: E731
    vault = Vault()
    vault.add(KEY)
    known, wrong = vault.hide(KEY), "[[SECRET_00000000]]"
    assert problem(wrong) is None, "a text no reply was given is a text"
    assert vault.restore(f"KEY={wrong}") == f"KEY={wrong}"
    said = str(problem(f"KEY={wrong}"))
    assert "nothing was run" in said and wrong in said
    assert known in str(problem(f"KEY={known.strip('[]')}")) and KEY not in str(problem(known.strip("[]")))
    # The model has read the answer: the same call again means the text itself.
    vault.collect(said, "tool_result")
    assert problem(f"KEY={wrong}") is None


def test_a_value_that_left_the_conversation_still_comes_back() -> None:
    """Sealed reasoning may name a value whose message was dropped since."""
    redact_context(Context(messages=[UserMessage(content=KEY, timestamp=1)]), Vault())
    assert Vault().restore(f"use {_shown(KEY)}") == f"use {KEY}"


def test_an_agent_of_the_gateway_gets_no_value_of_another_one_or_of_a_conversation(monkeypatch) -> None:
    from types import SimpleNamespace

    from openprogram.models.providers import usage_port

    for held in (redaction._unknown, redaction.hidden._missed):
        held.clear()
    own, codex = Vault().redact(KEY), Vault(agent="codex").redact(TOKEN)
    text = f"{own} {codex}"
    assert Vault().restore(text) == f"{KEY} {codex}"
    assert Vault(agent="codex").restore(text) == f"{own} {TOKEN}"
    assert Vault(agent="pi").restore(text) == text
    # The provider call the gateway makes for an agent's turn is the agent's as well.
    for kind, seen in (("harness", f"{own} {TOKEN}"), ("advisor", f"{own} {TOKEN}"), ("chat", f"{KEY} {codex}")):
        monkeypatch.setitem(usage_port._providers, "request_context",
                            lambda _=None, kind=kind: SimpleNamespace(call_kind=kind, call_label="codex"))
        _, vault = redaction.prepared(Context(messages=[UserMessage(content=text, timestamp=1)]))
        assert vault is not None and vault.restore(text) == seen


def test_every_model_call_redacts_and_restores(monkeypatch) -> None:
    """Summaries, classifiers and planners call ``stream_simple`` themselves."""
    from types import SimpleNamespace

    from openprogram.models.providers.streaming import stream as streaming
    from openprogram.models.providers.types import SimpleStreamOptions

    sent = []

    async def delivered(stream_fn, provider, model, context, opts, budget, receipt):
        sent.append(context)
        yield EventDone(reason="stop", message=_message([TextContent(text=f"it is {_shown(KEY)}")]))

    async def running(model):
        return None

    monkeypatch.setattr(streaming, "_delivered", delivered)
    monkeypatch.setattr(streaming.BudgetedRequest, "begin", lambda *args: None)
    monkeypatch.setattr(streaming, "begin_request", lambda *args, **kwargs: None)
    monkeypatch.setattr("openprogram.models.providers.streaming.local_server.ensure_running", running)
    context = Context(messages=[UserMessage(content=f"key {KEY}", timestamp=1)])

    async def ask():
        return [event async for event in streaming._prepare_and_deliver(
            SimpleNamespace(), None, SimpleNamespace(provider="test", input=["text"]), context, SimpleStreamOptions())]

    monkeypatch.setattr(redaction, "redaction_enabled", lambda: True)
    assert asyncio.run(ask())[-1].message.content[0].text == f"it is {KEY}"
    assert KEY not in str(sent[-1].model_dump())
    monkeypatch.setattr(redaction, "redaction_enabled", lambda: False)
    asyncio.run(ask())
    assert sent[-1] is context


def test_it_is_on_until_the_setting_turns_it_off(monkeypatch) -> None:
    from openprogram.state.user import config

    for saved, on in (({}, True), ({"privacy": {}}, True), ({"privacy": {"redact_requests": False}}, False)):
        monkeypatch.setattr(config, "read_config_value", lambda key, saved=saved: saved.get(key))
        assert redaction.redaction_enabled() is on
