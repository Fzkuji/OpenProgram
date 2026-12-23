"""Code references are drawn only from a conversation's authorized index."""
from __future__ import annotations

import time
from contextlib import closing, contextmanager

import pytest

from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.context.prompt_assembly import turn_context
from openprogram.runtime.context.session_database import default_db
from openprogram.runtime.conversation.turn_runtime.preparation import prepare_turn
from openprogram.runtime.conversation.turn_runtime.turn_writer import TurnWriter
from openprogram.runtime.permissions.authority import local_owner_authority
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.state.code_index import get_pooled_repo_index, names_as_code
from openprogram.state.store.session import session_store


@contextmanager
def _project(tmp_path):
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
        patch.setenv("OPENPROGRAM_PROACTIVE_CODE_PREFETCH", "1")
        root = tmp_path / "project"
        root.mkdir(parents=True)
        (root / "tax.py").write_text("def calculate_tax(amount):\n    return amount * 0.2\n", encoding="utf-8")
        # The process store keeps the root it opened, even after a test
        # redirects the state directory. Restore it after closing ours.
        patch.setattr(session_store.shared, "_default_store", None)
        with closing(session_store.default_store()) as db:
            assert default_db() is db
            db.create_session("indexed-project", "main", work_dir=str(root))
            assert db.get_session("indexed-project")["work_dir"] == str(root)
            assert not db.get_messages_by_id("indexed-project", ["question"])
            yield root


@pytest.fixture
def project(tmp_path):
    with _project(tmp_path) as root:
        yield root


def references(*, owner=True, source="web", text="Find calculate_tax() in tax.py", **kwargs):
    db = default_db()
    req = TurnRequest("indexed-project", text, "main", source,
                      **(local_owner_authority() if owner else {}), **kwargs)
    prepare_turn(db=db, req=req, writer=TurnWriter(db, req), user_msg_id="question",
                 on_event=lambda _: None)
    node, = db.get_messages_by_id(req.session_id, ["question"])
    return turn_context.entry_text(turn_context.entries(node), "memory_prefetch")


def test_turn_attaches_real_indexed_symbol_and_range(project):
    get_pooled_repo_index(project, refresh=True)
    assert "calculate_tax (tax.py:1-2)" in references()


@pytest.mark.parametrize(("text", "shown"), [
    ("What rate does calculate_tax use?", "calculate_tax (tax.py:1-2)"),
    ("看一下calculate_tax怎么算的", "calculate_tax (tax.py:1-2)"),
    ("How does tax.calculate_tax round?", "calculate_tax (tax.py:1-2)"),
    ("Fix TaxTable.rate for zero", "TaxTable.rate (table.py:2-3)"),
    ("load() in table.py fails", "load (table.py:5-6)"),
    # Words of a sentence, and a name three files define, name no definition.
    ("Calculate the tax for me and load the table", ""),
    ("OpenProgram should be faster than JavaScript here", ""),
    ("load() fails", ""),
])
def test_only_names_written_as_code_are_shown(project, text, shown):
    (project / "table.py").write_text(
        "class TaxTable:\n    def rate(self):\n        return 1\n\ndef load():\n    return 1\n", encoding="utf-8")
    for at in range(3):
        (project / f"other{at}.py").write_text("def load():\n    return 2\n", encoding="utf-8")
    get_pooled_repo_index(project, refresh=True)
    found = references(text=text)
    assert shown in found if shown else "proactive-code-context" not in found


def test_lines_are_those_of_the_file_as_it_is(project):
    """Another program edits files without telling the index."""
    get_pooled_repo_index(project, refresh=True)
    path = project / "tax.py"
    path.write_text("import math\n\n\n" + path.read_text(encoding="utf-8"), encoding="utf-8")
    assert "calculate_tax (tax.py:4-5)" in references()


def test_a_definition_that_is_gone_is_not_shown(project):
    get_pooled_repo_index(project, refresh=True)
    (project / "tax.py").write_text("def other():\n    return 1\n", encoding="utf-8")
    assert "calculate_tax" not in references()


def test_a_message_reads_only_the_entries_of_its_names(project, monkeypatch):
    """No ranking, no scan of the symbols: a project of 100,000 symbols took 12 s before the first request."""
    index = get_pooled_repo_index(project, refresh=True)
    asked = []
    index._conn.set_trace_callback(asked.append)
    monkeypatch.setattr(index, "hybrid_search", None)
    assert "calculate_tax" in references(text="calculate_tax and " + "other_name_{} " * 50)
    assert 0 < len(asked) <= 10
    assert all("WHERE name = " in one or "WHERE relpath = " in one for one in asked)


def test_a_failing_index_is_told_once_and_stops_no_turn(project, monkeypatch, caplog):
    from openprogram.runtime.conversation.turn_runtime import preparation

    index = get_pooled_repo_index(project, refresh=True)

    def fail(*_args, **_kwargs):
        raise RuntimeError("index damaged")
    monkeypatch.setattr(index, "definitions_named_in", fail)
    monkeypatch.setattr(preparation, "_code_context_failures", set())
    assert "calculate_tax" not in references()
    req = TurnRequest("indexed-project", "Find calculate_tax() again", "main", "web", **local_owner_authority())
    prepare_turn(db=default_db(), req=req, writer=TurnWriter(default_db(), req), user_msg_id="again",
                 on_event=lambda _: None)
    told = [record.levelname for record in caplog.records if "index damaged" in record.getMessage()]
    assert told.count("WARNING") == 1


def test_restricted_turn_starts_fresh_after_the_default_store_was_used(project, tmp_path):
    get_pooled_repo_index(project, refresh=True)
    assert "calculate_tax (tax.py:1-2)" in references()
    previous = default_db()

    # A prior test may already have opened the process store and used the
    # same session and message IDs. Exercise that order within one test.
    with _project(tmp_path / "second") as other:
        get_pooled_repo_index(other, refresh=True)
        assert "calculate_tax" not in references(profile_snapshot={"tools": {"mode": "none"}})
        assert default_db() is not previous
    assert default_db() is previous
    assert previous.get_session("indexed-project")["work_dir"] == str(project)


@pytest.mark.parametrize("settings", [
    {"profile_snapshot": {"tools": {"mode": "none"}}},
    {"owner": False}, {"recall_query": ""}, {"tools_override": []},
    {"permission_rules": PermissionRules(deny=["read"])},
    {"permission_rules": PermissionRules(ask=["read"])},
])
def test_restricted_turn_does_not_prefetch(project, settings):
    get_pooled_repo_index(project, refresh=True)
    assert "calculate_tax" not in references(**settings)


def test_no_new_index_or_cross_project_fallback(project, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "tax.py").write_text("def calculate_tax(private):\n    return private\n")
    get_pooled_repo_index(other, refresh=True)
    default_db().update_session("indexed-project", workdir=str(other), workspace_dir=str(other))
    assert "calculate_tax" not in references()
    assert len(list((tmp_path / "state" / "repo_index").glob("*.sqlite"))) == 1


def test_index_hit_now_pointing_outside_project_is_skipped(project, tmp_path):
    get_pooled_repo_index(project, refresh=True)
    (project / "tax.py").unlink()
    (tmp_path / "private.py").write_text("def calculate_tax(private):\n    return private\n")
    (project / "tax.py").symlink_to(tmp_path / "private.py")
    assert "calculate_tax" not in references()


def test_active_sandbox_excludes_denied_file(project, monkeypatch):
    from openprogram.host import sandbox

    get_pooled_repo_index(project, refresh=True)
    policy = sandbox.SandboxPolicy(deny_read=(str((project / "tax.py").resolve()),))
    monkeypatch.setattr(sandbox, "resolve_policy", lambda **_: policy)
    assert "calculate_tax" not in references()


def test_branch_reads_only_its_bound_worktree(project, tmp_path):
    from openprogram.state.worktree.store import save_worktree
    from openprogram.state.worktree.types import Worktree

    separate = tmp_path / "feature"
    separate.mkdir()
    (separate / "tax.py").write_text("def calculate_tax(branch_amount):\n    return branch_amount\n")
    for root in (project, separate):
        get_pooled_repo_index(root, refresh=True)
    save_worktree(Worktree("separate", str(project), str(separate), "feature",
                           parent_session="indexed-project", parent_branch="feature"))
    assert "calculate_tax (tax.py:1-2) :: (branch_amount)" in references(branch_id="feature", sandbox_config_frozen=True)


def test_prefetch_flag_turns_off_an_indexed_project(project, monkeypatch):
    get_pooled_repo_index(project, refresh=True)
    monkeypatch.setenv("OPENPROGRAM_PROACTIVE_CODE_PREFETCH", "0")
    assert "calculate_tax" not in references()


@pytest.mark.parametrize("tool_limits", [
    {"denied_tools": ("read",)},
    {"allowed_tools": ("list",)},
])
def test_subagent_read_limits_apply_before_prefetch(project, tool_limits):
    from openprogram.state.subagent_envelope import (
        SubagentBudgetEnvelope, SubagentEnvelopeTracker, bind_subagent_envelope,
    )

    get_pooled_repo_index(project, refresh=True)
    tracker = SubagentEnvelopeTracker(SubagentBudgetEnvelope(**tool_limits))
    with bind_subagent_envelope(tracker):
        assert "calculate_tax" not in references()


def test_subagent_unmetered_read_can_receive_references(project):
    from openprogram.state.subagent_envelope import (
        SubagentBudgetEnvelope, SubagentEnvelopeTracker, bind_subagent_envelope,
    )

    get_pooled_repo_index(project, refresh=True)
    tracker = SubagentEnvelopeTracker(SubagentBudgetEnvelope(allowed_tools=("read",)))
    with bind_subagent_envelope(tracker):
        assert "calculate_tax (tax.py:1-2)" in references()
        assert tracker.tool_calls_used == 0


def test_session_sandbox_switch_precedes_global_off(project, monkeypatch):
    from openprogram.host import sandbox
    from openprogram.state.user import config

    get_pooled_repo_index(project, refresh=True)
    path = str((project / "tax.py").resolve())
    monkeypatch.setattr(config, "read_config", lambda: {"sandbox": {"mode": "off", "deny_read": [path]}})
    assert sandbox.read_is_denied(path, sandbox.resolve_policy(session_enabled=True))
    assert "calculate_tax" not in references(sandbox_enabled=True, sandbox_config_frozen=True)


@pytest.mark.parametrize(("job", "session", "bound"), [
    ("job1", "indexed-project", True),
    ("job2", "indexed-project", False),
    ("job1", "other-project", False),
    (None, "indexed-project", False),
])
def test_only_the_owned_job_directory_is_prefetched(project, tmp_path, job, session, bound):
    from openprogram.runtime.jobs.runner import _current_job_id
    from openprogram.state.worktree.context import reset_worktree, set_worktree
    from openprogram.state.worktree.store import save_worktree
    from openprogram.state.worktree.types import Worktree

    worktree = tmp_path / "job"
    worktree.mkdir()
    (worktree / "tax.py").write_text("def calculate_tax(job_amount):\n    return job_amount\n")
    for root in (project, worktree):
        get_pooled_repo_index(root, refresh=True)
    save_worktree(Worktree("job-tree", str(project), str(worktree), "job",
                           parent_session=session, parent_job="job1"))
    job_token = _current_job_id.set(job)
    path_token = set_worktree(str(worktree))
    try:
        result = references(source="agent_spawn")
    finally:
        reset_worktree(path_token)
        _current_job_id.reset(job_token)
    assert " :: (amount)" not in result
    assert ("calculate_tax (tax.py:1-2) :: (job_amount)" in result) == bound


@pytest.mark.parametrize("pasted", ["ab12cd34" * 25_000, "a/" * 100_000, "a." * 100_000 + "!", "A" * 200_000, "a\\" * 100_000],
                         ids=["hexadecimal", "folders", "names", "letter", "windows-folders"])  # Windows limits an ID
def test_a_pasted_line_costs_little(pasted):
    """200,000 characters without a space, as minified code or encoded data has them. 40,000 took 7 s."""
    began = time.process_time()
    names_as_code(f"why does load_user fail {pasted}")
    assert time.process_time() - began < 0.5


def test_a_file_named_as_windows_writes_it_keeps_its_folders(project):
    assert names_as_code(r"src\app\users.py, .\tax.py and C:\work\app\src\main.py")[1] == [
        "src/app/users.py", "tax.py", "work/app/src/main.py"]
    for folder in ("src/app", "src/web", "src/old", "lib"):
        (project / folder).mkdir(parents=True)
        (project / folder / "users.py").write_text("def load_user():\n    return 1\n", encoding="utf-8")
    index = get_pooled_repo_index(project, refresh=True)
    for name in (r"src\app\users.py", "src/app/users.py", str(project / "src/app/users.py")):
        assert [row["relpath"] for row in index.definitions_named_in(f"fix load_user in {name}")] == ["src/app/users.py"]


def test_a_file_name_is_found_wherever_its_characters_begin():
    assert names_as_code("看tax.py里的load_user和(src/app/user.ts),x-y/z.go")[1] == ["tax.py", "src/app/user.ts", "x-y/z.go"]
