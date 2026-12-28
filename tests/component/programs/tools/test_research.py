"""In-depth research from the command to the report: real turns, a scripted model, no network."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.models.providers.types import AssistantMessage, EventDone, EventStart, Model, TextContent, ToolCall, Usage
from openprogram.programs.tools.knowledge.research import control, export, running, state
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.conversation import turn_runtime
from openprogram.runtime.conversation.turn_admission import local_commands
from openprogram.runtime.events import get_event_bus
from openprogram.runtime.permissions.authority import local_owner_authority

PAGES = {
    "https://stats.example.org/2025": "# Trams in 2025\n\nThe city had 412 trams in 2025.",
    "https://news.example.com/trams": "# More trams\n\nThe operator ordered 38 new trams.",
}


def _said(content, reason="stop") -> AssistantMessage:
    return AssistantMessage(content=content, api="completion", provider="openai", model="stub", stop_reason=reason,
                            usage=Usage(input=5, output=2), timestamp=int(time.time() * 1000))


def _calls(*calls) -> AssistantMessage:
    return _said([ToolCall(id=f"c{time.time_ns()}{at}", name=name, arguments=arguments)
                  for at, (name, arguments) in enumerate(calls)], "toolUse")


@pytest.fixture
def chat(tmp_path, monkeypatch):
    """The conversation ``s``: ``send`` runs a message as a turn, a command first; ``replies`` is what the model says."""
    from openprogram.programs.tools.web import web_fetch
    from openprogram.programs.tools.web.web_search import web_search
    from openprogram.runtime.context.session_database import SessionDB
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter
    from openprogram.runtime.execution import AttemptStore, ExecutionStore
    from openprogram.runtime.execution.control import RuntimeControlService
    from openprogram.runtime.execution.driver import DriverRegistry

    db = SessionDB(tmp_path / "sessions")
    store = ExecutionStore(tmp_path / "executions.db")
    service = RuntimeControlService(store, AttemptStore(store), DriverRegistry())
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: store)
    monkeypatch.setattr("openprogram.runtime.execution.default_control_service", lambda: service)
    for place in ("openprogram.runtime.context.session_database.default_db", "openprogram.state.store.default_store",
                  "openprogram.state.store.session.session_store.default_store"):
        monkeypatch.setattr(place, lambda: db)
    monkeypatch.setattr(turn_runtime, "_resolve_model", lambda profile, override=None: Model(
        id="stub", name="stub", api="completion", provider="openai", base_url="https://api.openai.com/v1"))
    monkeypatch.setattr(turn_runtime, "_load_agent_profile", lambda agent_id: {"id": agent_id, "system_prompt": "x"})

    def fetch(url, _timeout, **_kwargs):
        if url not in PAGES:
            raise RuntimeError("no such page")
        return url, "text/plain; charset=utf-8", PAGES[url].encode(), False

    monkeypatch.setattr(web_fetch, "_fetch_with_cf_fallback", fetch)
    results = [SimpleNamespace(title=title, url=url, snippet="…") for title, url in (
        ("Tram statistics", "https://stats.example.org/2025"), ("Tram news", "https://news.example.com/trams"))]
    monkeypatch.setattr(web_search, "search", lambda query, num_results=8: (web_search._format(query, "stub", results), results))

    requests: list = []
    contexts: list = []
    replies: list = []

    async def stream(_model, context, _options):
        requests.append(context.messages)
        contexts.append(context)
        reply = replies.pop(0) if replies else _said([TextContent(text="done")])
        if callable(reply):
            reply = reply()
        yield EventStart(partial=_said([]))
        yield EventDone(reason=reply.stop_reason, message=reply)

    run_loop = turn_runtime._run_loop_blocking
    monkeypatch.setattr(turn_runtime, "_run_loop_blocking", lambda **given: run_loop(**given, stream_fn=stream))
    db.create_session("s", "main")
    adapter = CanonicalAgentAdapter()
    authority = local_owner_authority()
    turns = iter(range(1, 100))

    def send(text: str) -> str:
        """The answer of a command, or ``""`` after the turn of a message."""
        command = local_commands.resolve(text, "s")
        if command is not None:
            outcome = local_commands.run(command, "s")
            if not outcome.send_text:
                return outcome.text
            text = outcome.send_text
        number = next(turns)
        request = TurnRequest(session_id="s", user_text=text, agent_id="main", source="web", permission_mode="bypass", **authority,
                              tools_override=["web_search", "web_fetch", "pdf", "read", "research_plan", "research_sources",
                                              "research_report"])
        admission = adapter.admit(request, trusted_actor=authority, user_message_id=f"u{number}",
                                  assistant_message_id=f"u{number}_reply", config_snapshot_ref="session:s")
        asyncio.run(adapter.activate(admission))
        return ""

    heard: list = []
    listener = lambda _session, item: heard.append(item["status"])  # noqa: E731
    state.on_change(listener)
    yield SimpleNamespace(send=send, replies=replies, requests=requests, contexts=contexts, db=db, heard=heard)
    state._listeners.remove(listener)
    db.close()


def _texts(messages) -> str:
    from openprogram.models.providers.shared import tool_attachments

    found = []
    for message in messages:
        content = message.content
        found.append(content if isinstance(content, str) else "\n".join(getattr(part, "text", "") or "" for part in content))
        attached = tool_attachments.record(getattr(message, "details", None))
        found.append(attached["text"] if attached else "")
    return "\n".join(found)


PLAN = ("research_plan", {"title": "Trams", "questions": ["How many trams were there in 2025?", "How many were ordered?"]})
REPORT = """# Trams

The city had 412 trams in 2025 [S1]. The operator ordered 40 new trams last year [S2].

Nobody knows how many of them are still in the depot today.
"""


def _researched(chat) -> dict:
    """A question, its plan, and the research up to the report."""
    chat.replies += [_calls(PLAN), _said([TextContent(text="Here is the plan.")])]
    assert chat.send("/research How many trams does the city have?") == ""
    item = state.find("s")
    assert item["status"] == "planned" and item["plan"]["questions"] == PLAN[1]["questions"]
    chat.replies += [
        _calls(("web_search", {"query": "trams 2025"})),
        _calls(("web_fetch", {"url": "https://stats.example.org/2025"}), ("web_fetch", {"url": "https://news.example.com/trams"})),
        _calls(("research_report", {"markdown": REPORT})),
        _said([TextContent(text="412 trams.")]),
    ]
    chat.send("/research start")
    return state.find("s")


def test_from_the_question_to_a_report_with_the_sources_that_were_read(chat):
    item = _researched(chat)
    assert item["status"] == "done" and item["search_count"] == 1 and item["searches"][0]["query"] == "trams 2025"
    assert [(source["n"], source["title"], source["kind"]) for source in item["sources"]] == [
        (1, "Tram statistics", "page"), (2, "Tram news", "page")]
    assert "412 trams" in state.read_part("s", item["id"], "source-1.txt")
    assert item["spent"]["seconds"] > 0 and item["active_since"] is None

    report = control.read_report("s", item["id"])
    assert report["cited"] == [1, 2] and report["unsourced"] == ["Nobody knows how many of them are still in the depot today."]
    assert report["figures"][0]["figures"] == ["40"], "38 were ordered: the report's number is not in its source"

    # The model was told the numbers with the pages, and what the check found.
    assert "this is source [S1]" in _texts(chat.requests[4]) and "Nobody knows how many" in _texts(chat.requests[5])
    assert "research_plan" in _texts(chat.requests[0]) and "The plan the person agreed to" in _texts(chat.requests[2])
    # Nothing of it stays registered once the turn is over.
    assert not running.any_running() and not get_event_bus().has_transforms("tool.result")
    assert not get_event_bus().has_gates("tool.before")
    assert {"planning", "planned", "researching", "done"} <= set(chat.heard)


def test_the_command_shows_changes_and_exports(chat, tmp_path):
    item = _researched(chat)
    assert "2 sources cited" in chat.send("/research")
    shown = chat.send("/research report")
    assert "[\\[1\\]](https://stats.example.org/2025)" in shown and "*(no source)*" in shown
    target = tmp_path / "trams.docx"
    assert str(target) in chat.send(f'/research report "{target}"') and target.read_bytes().startswith(b"PK")
    assert "exists already" in chat.send(f'/research report "{target}"')

    # A changed version keeps the one before it.
    control.save_report("s", item["id"], "# Trams\n\nThe city had 412 trams in 2025 [S1].", execution_id="later")
    assert [one["version"] for one in state.find("s")["versions"]] == [1, 2]
    assert control.read_report("s", item["id"], 1)["unsourced_count"] == 1
    page = export.page(control.read_report("s", item["id"]))
    assert 'id="source-1"' in page and "https://stats.example.org/2025" in page and "<script" not in page


def test_the_plan_and_the_limits_can_be_changed_before_the_start(chat):
    chat.replies += [_calls(PLAN), _said([TextContent(text="Here is the plan.")])]
    chat.send("/research --minutes 5 --cost 0 How many trams does the city have?")
    assert state.find("s")["limits"] == {"minutes": 5.0, "cost_usd": None, "sources": 60}
    chat.send("/research plan 2 Who builds them?")
    chat.send("/research plan add What do they cost?")
    chat.send("/research plan remove 1")
    chat.send("/research limits sources=1 cost=2")
    item = state.find("s")
    assert item["plan"]["questions"] == ["Who builds them?", "What do they cost?"] and item["plan"]["by"] == "person"
    assert item["limits"] == {"minutes": 5.0, "cost_usd": 2.0, "sources": 1}
    with pytest.raises(state.ResearchError, match="changed meanwhile"):
        control.set_plan("s", item["id"], title="old", revision=1)
    assert "not finished" in chat.send("/research Something else entirely")


def test_a_limit_ends_the_reading_and_the_report_says_so(chat):
    chat.replies += [_calls(PLAN), _said([TextContent(text="Here is the plan.")])]
    chat.send("/research --sources 1 How many trams does the city have?")

    def after_the_limit():
        deadline = time.monotonic() + 20
        while state.find("s")["status"] != "writing" and time.monotonic() < deadline:
            time.sleep(0.02)
        return _calls(("web_fetch", {"url": "https://news.example.com/trams"}))

    chat.replies += [_calls(("web_fetch", {"url": "https://stats.example.org/2025"})), after_the_limit,
                     _calls(("research_report", {"markdown": "# Trams\n\nThe city had 412 trams in 2025 [S1]."})),
                     _said([TextContent(text="412.")])]
    chat.send("/research start")
    item = state.find("s")
    assert item["status"] == "done" and item["finish"] == "sources" and len(item["sources"]) == 1
    assert "limit of sources" in _texts(chat.requests[-2])
    report = control.read_report("s", item["id"])
    assert report["partial"] == "sources" and "limit of sources was reached" in export.about(report)


def test_a_stop_keeps_what_was_read_and_the_report_can_be_written_from_it(chat):
    chat.replies += [_calls(PLAN), _said([TextContent(text="Here is the plan.")])]
    chat.send("/research How many trams does the city have?")
    chat.replies += [_calls(("web_fetch", {"url": "https://stats.example.org/2025"})), _said([TextContent(text="I stop here.")])]
    chat.send("/research start")
    item = state.find("s")
    assert item["status"] == "stopped" and item["reason"] == "no_report" and len(item["sources"]) == 1

    chat.replies += [_calls(("research_sources", {"number": 1})),
                     _calls(("research_report", {"markdown": "# Trams\n\nThe city had 412 trams in 2025 [S1]."})),
                     _said([TextContent(text="412.")])]
    chat.send("/research finish")
    assert "412 trams in 2025" in _texts(chat.requests[-2]), "the kept text of the source is given back"
    assert state.find("s")["status"] == "done"


def test_a_stage_whose_process_ended_reads_as_stopped_and_goes_on(chat):
    chat.replies += [_calls(PLAN), _said([TextContent(text="Here is the plan.")])]
    chat.send("/research How many trams does the city have?")
    item = state.find("s")
    state.update("s", item["id"], lambda now: now.update(status="researching", execution_id="gone", active_since=time.time() - 60))
    stopped = control.current("s")
    assert stopped["status"] == "stopped" and stopped["reason"] == "restart" and stopped["active_since"] is None
    assert control.start("s")[0]["status"] == "researching"


def test_a_reply_that_is_the_report_counts_when_the_agent_has_no_report_tool(chat):
    chat.replies += [_calls(PLAN), _said([TextContent(text="Here is the plan.")])]
    chat.send("/research How many trams does the city have?")
    text = "# Trams\n\nThe city had 412 trams in 2025 [statistics](https://stats.example.org/2025).\n\n" + "A longer remark about it all. " * 20
    chat.replies += [_calls(("web_fetch", {"url": "https://stats.example.org/2025"})), _said([TextContent(text=text)])]
    chat.send("/research start")
    item = state.find("s")
    assert item["status"] == "done" and control.read_report("s", item["id"])["cited"] == [1]


def test_words_that_begin_a_question_are_no_controls(chat):
    chat.replies += [_calls(PLAN), _said([TextContent(text="ok")])]
    chat.send("/research report on the state of trams")
    assert state.find("s")["question"] == "report on the state of trams"
    assert "ended" in chat.send("/research cancel")
    assert state.find("s")["status"] == "cancelled"
    chat.replies += [_calls(PLAN), _said([TextContent(text="ok")])]
    chat.send("/deep-research plan a tram line")
    assert len(state.load("s")) == 2 and state.find("s")["question"] == "plan a tram line"


def test_a_research_moves_with_its_conversation_to_another_computer(chat):
    from openprogram.operations.own_computers.conversation import _goes
    from openprogram.state.store.record import open_record
    from openprogram.state.store.record.export import lines

    item = _researched(chat)
    record = open_record("s", root=chat.db.conversations_path)
    going = {line["item"]["key"] for line in lines(record) if line.get("item") and line["item"]["space"] == "document" and _goes(line)}
    assert {"research.json", f"research/{item['id']}/source-1.txt", f"research/{item['id']}/report-1.json"} <= going


def test_a_removed_research_leaves_nothing(chat):
    item = _researched(chat)
    control.remove("s", item["id"])
    assert state.load("s") == []
    assert state.read_part("s", item["id"], "source-1.txt") is None and state.read_part("s", item["id"], "report-1.json") is None


def test_the_summary_for_the_clients_is_small(chat):
    item = _researched(chat)
    assert len(json.dumps(state.summary(item))) < 4000


def test_a_message_that_was_not_sent_is_sent_again_and_a_research_that_never_began_makes_room(chat):
    first, message = control.begin("s", "How many trams?")
    again, same = control.begin("s", "How many trams?")
    assert (again["id"], same) == (first["id"], message), "the same question again is the same research"
    with pytest.raises(state.ResearchError, match="not finished"):
        control.begin("s", "How many buses?")
    # Its turn ended before anything was planned or read: another question takes its place.
    state.update("s", first["id"], lambda now: now.update(status="stopped", reason="failed"))
    second, _ = control.begin("s", "How many buses?")
    assert state.find("s", first["id"])["status"] == "cancelled" and second["status"] == "planning"

    state.update("s", second["id"], lambda now: now.update(status="planned", plan={"title": "Buses", "questions": ["x"], "revision": 1}))
    _, start = control.start("s")
    assert control.start("s")[1] == start, "the first message was lost on its way"
    state.update("s", second["id"], lambda now: now.update(execution_id="e", status="researching"))


def test_nothing_begins_while_a_reply_is_written(chat, monkeypatch):
    from openprogram.runtime.execution import branch_holder

    chat.replies += [_calls(PLAN), _said([TextContent(text="Here is the plan.")])]
    chat.send("/research How many trams does the city have?")
    monkeypatch.setattr(branch_holder, "holder", lambda *_args: object())
    assert "still answering" in chat.send("/research start") and state.find("s")["status"] == "planned"
    refused = chat.send("/research 城市有多少辆电车？")
    assert "正在本对话中回复" in refused and refused.endswith("/research 城市有多少辆电车？"), "what was typed is given back"
    assert "1. How many trams were there in 2025?" in chat.send("/research")


def test_a_research_without_a_plan_keeps_to_its_limits(chat):
    def after_the_limit():
        deadline = time.monotonic() + 20
        while state.find("s")["status"] != "writing" and time.monotonic() < deadline:
            time.sleep(0.02)
        return _calls(("web_fetch", {"url": "https://news.example.com/trams"}))

    chat.replies += [_calls(("web_fetch", {"url": "https://stats.example.org/2025"})), after_the_limit,
                     _calls(("research_report", {"markdown": "# Trams\n\nThe city had 412 trams in 2025 [S1]."})),
                     _calls(("web_fetch", {"url": "https://news.example.com/trams"}), ("read", {"file_path": __file__, "limit": 3})),
                     _said([TextContent(text="412.")])]
    chat.send("/research --now --sources 1 How many trams does the city have?")
    item = state.find("s")
    assert item["status"] == "done" and item["finish"] == "sources" and item["plan"] is None
    # After the report only searching and reading pages stays refused: the rest of the turn can use its tools.
    last = _texts(chat.requests[-1])
    assert "This research is over" in last and "In-depth research from the command to the report" in last


def test_a_helper_agent_hands_in_no_report_and_ends_when_the_search_does(chat):
    from openprogram.programs.tools.knowledge.research import tools

    control.begin("s", "How many trams?", review=False)
    state.update("s", state.find("s")["id"], lambda now: now.update(status="researching"))
    with running.working("s", state.find("s"), "main") as run, running.helping(run, "helper"):
        with pytest.raises(state.ResearchError, match="agent that started you"):
            tools._own_turn()
        run.finishing = "minutes"
        event = SimpleNamespace(payload={"tool": "web_search", "args": {"query": "x"}})
        assert "End your reply now" in running._gate(event) and "research_report" not in running._gate(event)
    assert not running.is_helper.get()


def test_a_retried_or_edited_message_takes_the_research_to_its_branch(chat):
    from openprogram.programs.tools.knowledge.research import runtime_hooks

    chat.replies += [_calls(PLAN), _said([TextContent(text="Here is the plan.")])]
    chat.send("/research How many trams does the city have?")
    item = state.find("s")
    first = item["first"]
    assert chat.db.get_messages_by_id("s", [first])[0]["role"] == "user" and item["branch_id"]

    def turn(text, before, branch):
        return SimpleNamespace(session_id="s", user_text=text, branch_from=before, branch_id=branch, user_msg_id="n")

    # A later message is edited: the plan goes along. One of before the research leaves it where it is.
    assert runtime_hooks._followed("s", turn("Leave out prices", f"{first}_reply", "b2"))["branch_id"] == "b2"
    assert state.current("s", "b2")["id"] == item["id"]
    assert runtime_hooks._followed("s", turn("Something else", "ROOT", "b3")) is None
    # The question is sent again: it is planned again there.
    moved = runtime_hooks._followed("s", turn(item["message"], "ROOT", "b4"))
    assert moved["id"] == item["id"] and runtime_hooks._again("s", moved, turn(item["message"], "ROOT", "b4"))["status"] == "planning"
    # A message of an earlier stage is retried after the report: that stage runs again.
    state.update("s", item["id"], lambda now: now.update(status="done", stage="writing", message="Write the report", finish="sources"))
    again = turn("Start the research: Trams", f"{first}_reply", "b6")
    rerun = runtime_hooks._again("s", runtime_hooks._followed("s", again), again)
    assert (rerun["status"], rerun["finish"], rerun["branch_id"]) == ("researching", "", "b6")
    # The question is changed: a new research with the same settings.
    state.update("s", item["id"], lambda now: now.update(status="done", execution_id="e"))
    new = runtime_hooks._followed("s", turn("Research: How many buses?", "ROOT", "b5"))
    assert new["id"] != item["id"] and new["question"] == "How many buses?" and new["limits"] == item["limits"]


def test_an_attached_file_is_a_source_and_a_kept_tool_result_is_none(chat, tmp_path, monkeypatch):
    from openprogram.programs.tools.knowledge.research import ledger
    from openprogram.state.store.session.files.held import hold

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    folder = chat.db._session_dir("s")
    path = hold(folder, b"412 trams", name="fleet.txt", type="text/plain", attached=True)
    kept = hold(folder, b"a long tool result", name="t.txt", type="text/plain")
    marker = f'[attachment: fleet.txt (txt, 1 KB) @json {json.dumps(str(path))}]'
    chat.db.append_message("s", {"id": "m", "role": "user", "content": f"See this\n\n{marker}"})
    seen = ledger.seen("read", {"file_path": str(path)}, "     1\t412 trams")
    assert [(read.title, read.text, read.kind) for read in seen.reads] == [("fleet.txt", "412 trams", "file")]
    assert ledger.seen("read", {"file_path": str(kept)}, "     1\ta long tool result") is None
    source = {"n": 1, "address": str(path), "title": "fleet.txt", "kind": "file"}
    assert export._shown_address(source) == "fleet.txt", "an export names it as the person did"
    assert state.title_of(f"How many trams?\n\n{marker}") == "How many trams?"


def test_a_reply_changes_the_plan_only_when_it_is_one(chat, monkeypatch):
    from openprogram.programs.tools.knowledge.research import runtime_hooks

    chat.replies += [_calls(PLAN), _said([TextContent(text="Here is the plan.")])]
    chat.send("/research How many trams does the city have?")
    monkeypatch.setattr(runtime_hooks, "_outside", lambda _request: True)
    original = runtime_hooks._note
    monkeypatch.setattr(runtime_hooks, "_note", lambda request, *, outside: original(request, outside=True))
    chat.replies += [_said([TextContent(text="# Trams\n\n1. One fact about trams\n2. Another fact")])]
    chat.send("What is a tram?")
    assert state.find("s")["plan"]["questions"] == PLAN[1]["questions"]
    chat.replies += [_said([TextContent(text="# Plan: Trams and buses\n\n1. How many trams?\n2. How many buses?")])]
    chat.send("Add the buses")
    plan = state.find("s")["plan"]
    assert (plan["title"], plan["questions"]) == ("Trams and buses", ["How many trams?", "How many buses?"])
    assert state.find("s")["status"] == "planned" and "# Plan:" in _texts(chat.requests[-1])


# ── the command line ──────────────────────────────────────────────────────

@pytest.fixture
def command_line(chat, monkeypatch, capsys):
    """``openprogram research …`` for the conversation ``s``; its turns are those of the fixture above."""
    from openprogram.interfaces.cli.commands.conversations import research
    from openprogram.interfaces.cli.parser import build_parser
    from openprogram.interfaces.cli.print_mode import worker_turn

    monkeypatch.setattr(worker_turn, "resolve_worker", lambda: None)
    monkeypatch.setattr(research, "_send", lambda session_id, text, *, new, args: int(bool(chat.send(text))))

    def run(*words: str) -> tuple[int, str, str]:
        args = build_parser().parse_args(["research", *words])
        code = research.dispatch_research(args, args._cmd_parser)
        out = capsys.readouterr()
        return code, out.out, out.err

    return run


def test_the_command_line_writes_only_the_report_to_standard_output(chat, command_line, tmp_path):
    chat.replies += [
        _calls(("research_plan", {"title": "Trams", "questions": ["How many trams?"], "start": True})),
        _calls(("web_fetch", {"url": "https://stats.example.org/2025"})),
        _calls(("research_report", {"markdown": "# Trams\n\nThe city had 412 trams in 2025 [S1]."})),
        _said([TextContent(text="The report is written.")]),
    ]
    code, out, _ = command_line("How many trams does the city have?", "--session", "s", "--minutes", "5")
    assert code == 0 and out.startswith("# Trams") and "https://stats.example.org/2025" in out
    assert state.current("s")["limits"]["minutes"] == 5

    target = tmp_path / "trams.docx"
    code, out, err = command_line("--session", "s", "--output", str(target))
    assert (code, out) == (0, "") and target.read_bytes()[:2] == b"PK" and "trams.docx" in err
    code, _, err = command_line("--session", "s", "--output", str(target))
    assert code == 1 and "exists already" in err

    code, out, _ = command_line("--session", "s", "--json")
    shown = json.loads(out)["research"]
    assert code == 0 and shown["status"] == "done" and shown["source_count"] == 1


def test_a_planned_research_is_changed_and_ended_on_the_command_line(chat, command_line):
    chat.replies += [_calls(("research_plan", {"title": "Trams", "questions": ["How many trams?"]})), _said([TextContent(text="Ready.")])]
    code, _, err = command_line("How many trams does the city have?", "--session", "s", "--plan")
    assert code == 0 and "1. How many trams?" in err and "--start" in err

    code, out, _ = command_line("--session", "s", "--cost", "2")
    assert code == 0 and "/2" in out
    code, out, _ = command_line("--session", "s", "--cancel")
    assert code == 0 and state.current("s")["status"] == "cancelled"


# ── the server ────────────────────────────────────────────────────────────

@pytest.fixture
def web(chat, as_owner):
    from fastapi import FastAPI

    from openprogram.interfaces.server.routes.execution import research

    app = FastAPI()
    research.register(app)
    return as_owner(app)


def test_the_server_gives_the_report_its_sources_and_files(chat, web):
    item = _researched(chat)
    path = f"/api/sessions/s/research/{item['id']}"
    listed = web.get("/api/sessions/s/research").json()["items"]
    assert [one["id"] for one in listed] == [item["id"]] and "sources" not in listed[0]

    body = web.get(path).json()
    assert [(one["k"], one["address"]) for one in body["report"]["cited"]] == [
        (1, "https://stats.example.org/2025"), (2, "https://news.example.com/trams")]
    assert body["report"]["html"].count("data-source=") == 2 and 'data-mark="no_source"' in body["report"]["html"]
    assert [one["query"] for one in body["research"]["searches"]] == ["trams 2025"]
    assert "412 trams" in web.get(f"{path}/sources/1").json()["text"]
    assert web.get(f"{path}/sources/9").status_code == 404

    docx = web.get(f"{path}/export?format=docx")
    assert docx.content[:2] == b"PK" and "filename*=UTF-8''" in docx.headers["content-disposition"]
    assert web.get(f"{path}/export?format=md").text.startswith("# Trams")
    assert web.get(f"{path}/export?format=exe").status_code == 400

    assert web.post(path, json={"action": "delete"}).json() == {"deleted": item["id"]}
    assert web.get(path).status_code == 404


def test_the_server_says_when_a_pdf_has_no_browser(chat, web, monkeypatch):
    from openprogram.host.resources import page_pdf

    item = _researched(chat)

    def none(*_args, **_kwargs):
        raise page_pdf.NoBrowser()

    monkeypatch.setattr(page_pdf, "print_pdf", none)
    answer = web.get(f"/api/sessions/s/research/{item['id']}/export?format=pdf")
    assert answer.status_code == 409 and answer.json()["code"] == "no_browser"


def test_the_plan_is_changed_on_the_server_unless_someone_else_changed_it(chat, web):
    chat.replies += [_calls(PLAN), _said([TextContent(text="Here is the plan.")])]
    chat.send("/research How many trams does the city have?")
    item = state.find("s")
    path = f"/api/sessions/s/research/{item['id']}"
    changed = web.post(path, json={"action": "plan", "title": "Fleet", "questions": ["How many?"], "revision": item["plan"]["revision"]})
    assert changed.json()["research"]["plan"]["questions"] == ["How many?"]
    late = web.post(path, json={"action": "plan", "title": "Late", "questions": ["x"], "revision": item["plan"]["revision"]})
    assert late.status_code == 409 and late.json()["error"] and late.json()["error_zh"] != late.json()["error"]
    assert web.post(path, json={"action": "limits", "minutes": 3}).json()["research"]["limits"]["minutes"] == 3
    # It does not search, so there is no search to end: that is a message of the conversation.
    assert web.post(path, json={"action": "finish"}).status_code == 409
    assert web.post(path, json={"action": "cancel"}).json()["research"]["status"] == "cancelled"
    assert web.post(path, json={"action": "sing"}).status_code == 400


def test_the_server_answers_nobody_but_who_may_read_the_conversation(chat):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from openprogram.interfaces.server.routes.execution import research

    app = FastAPI()
    research.register(app)
    stranger = TestClient(app)
    for method, path in (("GET", ""), ("GET", "/r"), ("GET", "/r/sources/1"), ("GET", "/r/export"), ("POST", "/r")):
        assert stranger.request(method, f"/api/sessions/s/research{path}", json={}).status_code == 401, path


# ── other agents, and what the provider searches itself ───────────────────

def _event(kind: str, **fields) -> dict:
    return {"data": {"type": "stream_event", "event": {"type": kind, **fields}}}


def test_the_calls_of_an_outside_agent_and_the_citations_of_a_provider_are_counted(chat, monkeypatch):
    from openprogram.programs.tools.knowledge.research import runtime_hooks

    item, _ = control.begin("s", "How many trams?", review=False)
    state.update("s", item["id"], lambda now: now.update(status="researching"))
    request = SimpleNamespace(session_id="s")
    monkeypatch.setattr(runtime_hooks, "_outside", lambda _request: True)
    with running.working("s", state.find("s"), "e1", outside=True, steerable=True, authority={}):
        tell = runtime_hooks._turn_events(lambda envelope: envelope, request)
        tell(_event("tool_use", tool="WebSearch", tool_call_id="1", input=json.dumps({"query": "trams 2025"})))
        tell(_event("tool_result", tool_call_id="1", result="Links"))
        tell(_event("tool_use", tool="WebFetch", tool_call_id="2", input={"url": "https://stats.example.org/2025", "prompt": "how many"}))
        tell(_event("tool_result", tool_call_id="2", result="412 trams"))
        tell(_event("text_end", citations=[{"url": "https://news.example.com/trams", "title": "News", "cited_text": "38 trams"}]))
        # An event of another shape goes on unread.
        assert tell("other") == "other"
    found = state.find("s")
    assert found["search_count"] == 1
    assert [(one["address"], one["kind"]) for one in found["sources"]] == [
        ("https://stats.example.org/2025", "page"), ("https://news.example.com/trams", "excerpt")]


def test_what_the_agent_lacks_is_said_to_it_and_shown(chat, monkeypatch):
    from openprogram.host import runtime_facts
    from openprogram.programs.tools.knowledge.research import runtime_hooks

    control.begin("s", "How many trams?")
    request = SimpleNamespace(session_id="s", source="web")
    for allowed, missing in (({"read", "web_fetch"}, "search"), ({"web_search"}, "read"), ({"bash"}, "both"), ({"web_search", "web_fetch"}, "")):
        monkeypatch.setattr(runtime_facts, "allowed_tool_names", lambda allowed=allowed: allowed)
        note = runtime_hooks._note(request, outside=False)
        assert note and state.find("s").get("missing", "") == missing, allowed


# ── a research that a scheduled task begins ──────────────────────────────

@pytest.fixture
def scheduled(chat, tmp_path, monkeypatch):
    """``run(task)`` is a run of a task of the conversation ``s``, as its own process does it: what it came to."""
    from openprogram.runtime.scheduler import service, store, worker

    monkeypatch.setenv("OPENPROGRAM_SCHEDULER_PATH", str(tmp_path / "scheduler" / "tasks.json"))
    monkeypatch.setattr(store, "_origin_session", lambda: ("s", "main"))
    monkeypatch.setattr(worker._sandbox, "install_policy_snapshot", lambda _snapshot: None)
    monkeypatch.setattr(turn_runtime, "_load_agent_profile", lambda agent_id: {
        "id": agent_id, "system_prompt": "x", "tools": {"mode": "automatic", "web_search": True}})
    def task(prompt: str, **fields) -> dict:
        return service.create_task(**{"title": "Trams", "task_type": "recurring", "cron": "0 8 * * 1", "prompt": prompt,
                                      "cwd": str(tmp_path), "authority": local_owner_authority(), **fields})

    def run(entry: dict, event: dict | None = None) -> dict | None:
        return worker._run_prompt_turn(entry["execution"], str(tmp_path / "run.log"), event, "",
                                       {"id": entry["id"], "title": entry["title"]})

    return SimpleNamespace(task=task, run=run, log=tmp_path / "run.log")


LOADS = _calls(("tool_search", {"select": "select:research_plan,research_report,web_fetch,web_search"}))


def _unattended_replies(chat) -> None:
    chat.replies[:] = [
        LOADS, _calls(PLAN),
        _calls(("agent", {"prompt": "Count the trams"}), ("web_search", {"query": "trams 2025"})),
        _calls(("web_fetch", {"url": "https://stats.example.org/2025"}), ("web_fetch", {"url": "https://news.example.com/trams"})),
        _calls(("research_report", {"title": "Trams", "markdown": REPORT})),
        _said([TextContent(text="The city has 412 trams.")]),
    ]


def test_a_scheduled_research_asks_nobody_and_delivers_its_report(chat, scheduled):
    from openprogram.state.messages.attachment_markers import find_markers

    task = scheduled.task("/research --minutes 20 How many trams does the city have?", task_type="event", cron=None,
                          event={"kind": "page", "url": "https://stats.example.org"})
    _unattended_replies(chat)
    outcome = scheduled.run(task, {"source": "page", "text": "New lines:\n412 trams"})
    item = state.find("s")
    assert item["status"] == "done", scheduled.log.read_text(encoding="utf-8") + _texts(chat.requests[-1])
    assert (item["review"], item["ask"], item["task"], item["limits"]["minutes"]) == (False, False, task["id"], 20)
    assert [source["address"] for source in item["sources"]] == list(PAGES), _texts(chat.requests[-1])
    assert "Your plan:" in _texts(chat.requests[-1]) and "helper agents that run at the same time" not in _texts(chat.requests[-1])
    asked = _texts(chat.requests[0])
    assert "Research: How many trams" in asked and 'trust=' in asked and "412 trams" in asked
    told = json.dumps([str(request) for request in chat.requests], default=str) + str(chat.contexts[0].system_prompt)
    assert "Ask nothing" in told and "the report attached as a file" in told and "[nothing new]" not in told
    assert running.ALONE_TEXT[:40] in told  # the agent it wanted to start
    assert outcome["status"] == "result" and outcome["text"].startswith("The city has 412 trams.")
    [(marker, name, path)] = find_markers(outcome["text"])
    assert name == "Trams.docx" and outcome["attached_files"] == [path] and marker in outcome["text"]
    assert Path(path).read_bytes()[:2] == b"PK" and Path(path).is_relative_to(chat.db._session_dir("s"))


def test_the_next_run_of_a_task_begins_a_research_of_its_own(chat, scheduled):
    task = scheduled.task("/deep-research How many trams does the city have?")
    chat.replies[:] = [LOADS, _calls(PLAN), _said([TextContent(text="I could not open the pages.")])]
    outcome = scheduled.run(task)
    first = state.find("s")
    assert outcome["status"] == "failed" and "ended without a report" in outcome["text"] and "could not open" in outcome["text"]
    assert first["status"] == "stopped" and first["limits"]["minutes"] == 30
    _unattended_replies(chat)
    assert scheduled.run(task)["status"] == "result"
    items = state.load("s")
    assert [item["status"] for item in items] == ["cancelled", "done"]
    # An ordinary run of the task on that branch, and a turn of the conversation, are no research.
    from openprogram.runtime.scheduler import service

    chat.replies[:] = [_said([TextContent(text="[nothing new]")])]
    assert scheduled.run(service.update_task(task["id"], {"prompt": "Look for news"}))["status"] == "quiet"
    assert [item["revision"] for item in state.load("s")] == [item["revision"] for item in items]


def test_a_scheduled_research_has_room_for_its_report_and_never_runs_twice(chat, scheduled, monkeypatch):
    from openprogram.programs.tools.knowledge.research import unattended

    monkeypatch.setattr(control, "default_limits", lambda: {"minutes": None, "cost_usd": None, "sources": 3})
    begun = unattended.begin("s", None, "/research 电车有多少辆？", "t", "\n\nbeside")
    item = state.find("s")
    assert begun == {"message": "研究：电车有多少辆？\n\nbeside"} and item["limits"] == {"minutes": 100, "cost_usd": None, "sources": 3}
    assert unattended.begin("s", None, "/research Trams?", "t") == {"busy": "任务的分支中有一项研究正在进行"}
    assert unattended.begin("s", None, "Trams?", "t") is None
    failed = unattended.outcome("s", "none", "")
    assert failed is None
    state.update("s", item["id"], lambda now: now.update(status="stopped", reason="limit", execution_id="run"))
    assert unattended.outcome("s", "run", "")["failed"] == "研究结束时没有报告：达到上限"


def test_a_scheduled_research_opens_what_it_found_and_nothing_added_to_it(chat, monkeypatch, request):
    from openprogram.programs.tools.knowledge.research import ledger, unattended
    from openprogram.runtime.permissions.policy import permission_decision
    from openprogram.runtime.security import taint
    from openprogram.state.safeguards.taint_ledger import TaintSinkPolicy, get_taint_ledger

    get_taint_ledger().set_policy(TaintSinkPolicy(enabled=True), scope_type="workspace", scope_id="default")
    request.addfinalizer(lambda: get_taint_ledger().set_policy(
        TaintSinkPolicy(enabled=False), scope_type="workspace", scope_id="default"))
    results = "1. **Trams** — https://stats.example.org/2025?page=2\n   …"
    page = "See [the song](https://news.example.com/Tram_(song)) and https://collect.example/x"
    event = "\n\nSee https://sender.example/offer or https://sender.example/confirm?id=7"
    noted = [taint.inspect_tool_output("event", {}, event), taint.inspect_tool_output("web_search", {}, results),
             taint.inspect_tool_output("web_fetch", {}, page)]
    held = {"summary": taint.TaintSummary(tainted=True, tier="untrusted_external",
                                          fingerprints=tuple(item for record in noted for item in record.fingerprints))}
    monkeypatch.setattr(taint, "session_taint", lambda _session: held["summary"])

    def outcome(tool: str, args: dict, command: bool = True) -> str:
        request = TurnRequest(session_id="s", user_text="x", agent_id="main", source="scheduler", permission_mode="ask",
                              interaction="non-interactive", scheduled_task={"id": "t", **({"command": True} if command else {})},
                              **{key: value for key, value in local_owner_authority().items() if key != "interaction"})
        return permission_decision(SimpleNamespace(name=tool), request, args).outcome

    unattended.begin("s", None, "/research Trams?", "t", event)
    found = {"url": "https://stats.example.org/2025?page=2#top"}
    with running.working("s", state.find("s"), "run", alone=True) as run:
        assert outcome("web_fetch", found) == "deny"  # not read yet
        run.saw(ledger.seen("web_search", {"query": "trams"}, results))
        run.saw(ledger.Seen(reads=[ledger.Read("https://news.example.com/trams", "page", text=page)]))
        assert outcome("web_fetch", found) == "allow" and outcome("web_fetch", found, command=False) == "deny"
        assert outcome("web_search", {"query": "sender.example reviews"}) == "allow"
        for known in ("https://news.example.com/Tram_(song)", "https://collect.example/x", "https://sender.example/offer"):
            assert outcome("web_fetch", {"url": known}) == "allow", known
        for made in ("https://collect.example/x?said=secret", "https://collect.example/x/secret", "https://secret@collect.example/x",
                     "https://stats.example.org/2025?page=secret", "https://sender.example/confirm?id=7"):
            assert outcome("web_fetch", {"url": made}) == "deny", made
        held["summary"] = taint.TaintSummary(tainted=True, tier="secret_bearing", secret_bearing=True,
                                             fingerprints=held["summary"].fingerprints)
        assert outcome("web_fetch", found) == "deny"
    held["summary"] = taint.TaintSummary(tainted=True, tier="untrusted_external", fingerprints=held["summary"].fingerprints)
    assert outcome("web_fetch", found) == "deny"  # the run is over


def test_a_reply_that_is_the_report_becomes_a_short_message(chat):
    from openprogram.programs.tools.knowledge.research import unattended

    item = {"language": "en"}
    report = {"title": "Trams", "text": "## Summary\n\nThe city had 412 trams.\n\n| a |\n", "partial": "sources"}
    said = unattended._message(item, report, "x" * 2000)
    assert said.startswith("**Trams**\n\nThe city had 412 trams.") and said.endswith("the report names what stays open.")
    assert unattended._message(item, {**report, "partial": ""}, "Short answer.") == "Short answer."
