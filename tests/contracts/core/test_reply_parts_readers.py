"""What a message holds is read through ``reading/parts.py`` and nowhere else.

How a reply is stored (``metadata.extra`` with ``blocks`` and ``tool_calls``,
a tool row's ``extra.tool_use``) is known to that file and to what writes it,
so the record can take the stored form's place by changing one reader
(docs/reference/design/runtime/session/conversation-record.html). The keys
below are the marks of the old form. ``STILL_STORED`` names every file that
handles it and what ends that: the list may only shrink. ``OTHER_MEANING``
names the files where such a key belongs to another format.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from scripts.testing.file_facts import cached_reader

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "openprogram"
READER = "state/store/session/reading/parts.py"

#: The stored form itself, and the two functions that hand it to a writer.
STORED_KEYS = {"extra", "tool_use"}
WRITERS_ONLY = {"extra_of", "extra_text"}
#: Keys the stored form shares with the clients' frames and the providers' messages.
SHARED_KEYS = {"blocks", "tool_calls"}
_MAY_NAME_ONE = re.compile(r"""["'](?:extra|tool_use|blocks|tool_calls)["']|extra_of|extra_text""")

#: File -> what replaces it: the store on the record, turns that write parts, or a write of a card or summary to the record.
STILL_STORED = {
    # The store: a node of the record as the callers of the store know it, and back.
    "state/store/session/_message_adapter.py": "store",
    "state/store/session/record_form.py": "store",
    "state/store/session/record_nodes.py": "store",
    # A turn writes its reply and its user's message.
    "runtime/agent/runtime/history.py": "turns",
    "runtime/conversation/turn_admission/turn_lifecycle.py": "turns",
    "runtime/conversation/turn_runtime/persistence.py": "turns",
    "runtime/conversation/turn_runtime/preparation.py": "turns",
    "runtime/conversation/turn_runtime/stream_tap.py": "turns",
    "runtime/conversation/turn_runtime/turn_writer.py": "turns",
    "runtime/execution/event_effects.py": "turns",
    # One node is written or copied whole.
    "runtime/context/compaction/persistence.py": "nodes",
    "runtime/context/session_dag/branch_session.py": "nodes",
    "runtime/conversation/turn_runtime/slash_actions.py": "nodes",
    "runtime/jobs/runner/progress.py": "nodes",
}
STILL_STORED_COUNT = 14

#: File, or folder ending in ``/`` -> whose format the key belongs to.
OTHER_MEANING = {
    "models/": "a provider's messages, an account's record or a gateway's request",
    "programs/_authoring/reports/": "the pieces of a page read from the web",
    "programs/tools/code/ptc_execute.py": "a count of calls",
    "programs/tools/knowledge/memory/memory.py": "the pieces of a memory page",
    "programs/tools/web/web_search/providers/moonshot.py": "a provider's messages",
    "state/memory/retrieval/inspect.py": "the pieces of a memory page",
    "state/memory/runtime/recall_usage.py": "memory block recall counters in recall-usage.json",
    "state/store/session/external_import/antigravity.py": "the other app's file",
    "state/store/session/external_import/bring.py": "how many blocks of an imported reply are written",
    "state/store/session/external_import/shown.py": "how many blocks of an imported reply are written",
    "state/store/session/external_import/writer.py": "how many blocks of an imported reply are written",
    "state/store/session/session_store/sessions.py": "a conversation's own settings",
    "operations/convert_records/": "the form before the records, which nothing else reads",
    "operations/mesh/session_sync.py": "the copy of a message for another computer",
    "operations/self_update/trial/fake_model.py": "a provider's messages",
    "operations/telemetry/trace_store.py": "a count of calls",
    "runtime/agent/runtime/execution_stream/state.py": "a live frame",
    "runtime/agent/runtime/providers.py": "a request's own content",
    "runtime/context/engine.py": "a provider's message given to the engine",
    "runtime/conversation/turn_runtime/__init__.py": "a live frame",
    "runtime/conversation/turn_runtime/completion.py": "a live frame",
    "runtime/evals/simulator.py": "a simulated user's answer",
    "runtime/execution/trajectory.py": "an exported trajectory",
    "runtime/harnesses/antigravity/engine.py": "the other app's file",
    "runtime/harnesses/codex/engine.py": "the other app's settings",
    "runtime/jobs/agent_result.py": "a count of calls",
    "runtime/jobs/agent_status.py": "a count of calls",
    "interfaces/cli/print_mode/print_turn.py": "a printed result",
    "interfaces/cli/print_mode/worker_turn.py": "a client's frame",
    "interfaces/server/persistence.py": "a client's frame",
    "interfaces/server/routes/execution/evals.py": "a count of calls",
    "interfaces/server/routes/files/office_fallback.py": "the pieces of a document's preview",
    "interfaces/server/routes/files/workdir.py": "the pieces of a document's preview",
    "interfaces/server/routes/openai_compatible.py": "a provider's messages",
    "interfaces/server/transcript/children.py": "a client's frame",
    "interfaces/server/transcript/flat_rows.py": "a client's frame",
    "interfaces/server/transcript/open_reply.py": "a client's frame",
    "interfaces/server/transcript/resume.py": "a client's frame",
    "interfaces/server/transcript/rows.py": "a client's frame",
    "interfaces/server/websocket_actions/runtime.py": "a client's frame",
    "interfaces/server/websocket_actions/session/tool_output.py": "a client's frame",
}


def keys_used(source: str) -> set[str]:
    """The marks a source reads, writes or tests for as a key, and the writers' functions it uses."""
    found: set[str] = set()

    def note(node: ast.AST | None) -> None:
        if isinstance(node, ast.Constant) and node.value in STORED_KEYS | SHARED_KEYS:
            found.add(node.value)

    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Subscript):
            note(node.slice)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr in {"get", "pop", "setdefault"} and node.args:
                note(node.args[0])
        elif isinstance(node, ast.Dict):
            for key in node.keys:
                note(key)
        elif isinstance(node, ast.Compare) and isinstance(node.ops[0], (ast.In, ast.NotIn)):
            note(node.left)
        elif isinstance(node, (ast.For, ast.comprehension)) and isinstance(node.iter, (ast.Tuple, ast.List, ast.Set)):
            for key in node.iter.elts:
                note(key)
        elif isinstance(node, ast.Name) and node.id in WRITERS_ONLY:
            found.add(node.id)
        elif isinstance(node, ast.Attribute) and node.attr in WRITERS_ONLY:
            found.add(node.attr)
    return found


def _file_keys(_name: str, text: str) -> list[str]:
    return sorted(keys_used(text))


@pytest.fixture(scope="module", name="users")
def _users() -> dict[str, set[str]]:
    users = {}
    with cached_reader(_file_keys, checker=__file__) as read:
        for path in PACKAGE.rglob("*.py"):
            if "node_modules" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            name = path.relative_to(PACKAGE).as_posix()
            if name != READER and _MAY_NAME_ONE.search(text) and (used := read(name, text)):
                users[name] = set(used)
    return users


def _other(name: str) -> str | None:
    return next((entry for entry in OTHER_MEANING if name == entry or entry.endswith("/") and name.startswith(entry)), None)


def test_only_the_writers_still_handle_the_stored_form(users):
    unknown = {name: sorted(used) for name, used in users.items() if name not in STILL_STORED and _other(name) is None}
    assert unknown == {}, "read it with openprogram/state/store/session/reading/parts.py"
    assert sorted(set(STILL_STORED) - set(users)) == [], "no longer handles it: take it off the list and lower the count"
    assert sorted(set(OTHER_MEANING) - {_other(name) for name in users}) == [], "no longer uses such a key: take it off"
    assert len(STILL_STORED) == STILL_STORED_COUNT, "the list may only shrink"


def test_no_interface_program_or_operation_handles_the_stored_form(users):
    assert [name for name in STILL_STORED if name.startswith(("interfaces/", "programs/", "operations/"))] == []
    # ``blocks`` and ``tool_calls`` are also what a frame calls them; these are only how a reply is stored.
    assert {name: used for name, used in users.items()
            if name.startswith("interfaces/") and used & (STORED_KEYS | WRITERS_ONLY)} == {}


def test_the_scan_sees_every_way_a_key_is_used():
    for source in ('m["extra"]', 'm["extra"] = 1', 'm.get("extra")', 'm.pop("extra", None)', '{"extra": 1}',
                   '"extra" in m', '"extra" not in m', 'm.get("metadata", {}).get("extra")',
                   'for key in ("id", "extra"):\n    m[key]', '{key: m.get(key) for key in ["id", "extra"]}'):
        assert keys_used(source) == {"extra"}, source
    assert keys_used("from x import extra_of\nextra_of(node)") == {"extra_of"}
    assert keys_used("from x import parts\nparts.extra_of(node)") == {"extra_of"}
    assert keys_used('"""extra"""\nprint("extra")\ndef f(**extra): return extra') == set()
