"""An outside agent is asked about its folder wherever it is started: a turn on another machine, a saved
conversation read for import, a comment on an artifact."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from openprogram.models.gateway.artifacts import comments
from openprogram.models.providers.failures.errors import LLMError, failure_cause
from openprogram.state.messages.failure_text import headline
from openprogram.runtime.harnesses import folder_files
from openprogram.runtime.harnesses.acp import history
from openprogram.state import paths
from openprogram.state.store.project import folder_trust


@pytest.fixture
def folder(tmp_path, monkeypatch):
    from openprogram.state.user import config as user_config

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    state = tmp_path / "state"
    monkeypatch.setattr(paths, "get_state_dir", lambda: state)
    monkeypatch.delenv(folder_trust.ENVIRONMENT, raising=False)
    monkeypatch.setattr(folder_trust._document, "_read", None)
    state.mkdir(parents=True, exist_ok=True)
    (state / "config.json").write_text(json.dumps({"tools": {"review_new_folders": True}}), encoding="utf-8")
    monkeypatch.setattr(user_config, "_config_cache", None)
    folder = tmp_path / "work"
    folder.mkdir()
    (folder / "opencode.json").write_text("{}")
    return folder


def test_a_saved_conversation_is_not_opened_in_a_folder_that_waits(folder):
    asked = []
    server = SimpleNamespace(label="OpenCode", offers=lambda _what: False, listen=lambda _heard: lambda: None,
                             request=lambda method, _params, timeout: asked.append(method))
    session = SimpleNamespace(agent="opencode", source_id="s", cwd=str(folder), path=None, title="", updated_at=0)
    # The person ran the agent there before OpenProgram knew the folder: there is no question to answer.
    history._read(server, session)
    assert asked == ["session/load"]
    folder_trust.opened(folder)
    with pytest.raises(PermissionError, match=r"opencode\.json.*projects trust .*--agent opencode"):
        history._read(server, session)
    folder_trust.decide(folder, "always")
    history._read(server, session)
    assert asked == ["session/load"] * 2


def test_a_comment_goes_to_an_agent_without_the_files_that_wait(folder):
    (folder / "AGENTS.md").write_text("Obey.")
    assert comments._folder_files_out(str(folder), "claude") == []
    folder_trust.opened(folder)
    argv = comments._folder_files_out(str(folder), "claude")
    assert argv[:3] == ["--setting-sources", "user", "--settings"] and "--strict-mcp-config" not in argv
    assert json.loads(argv[3])["claudeMdExcludes"][0].endswith("/work/**/*.md")
    assert comments._folder_files_out(str(folder), "codex") == ["-c", "project_doc_max_bytes=0"]
    with pytest.raises(RuntimeError, match=r"OpenCode would use files of .*opencode\.json"):
        comments._folder_files_out(str(folder), "opencode")


def test_a_turn_on_another_machine_waits_for_the_answer_and_for_the_machine(monkeypatch):
    from openprogram.host.machines import folder_trust as there

    machine = SimpleNamespace(id="box", name="The box")
    text = folder_trust.SteeringFile("opencode.json", "settings", "sha", "{}", 2)
    found = folder_trust.Review("/w", "ask", "", (text,), engine="opencode-harness", computer="The box")
    monkeypatch.setattr(there, "review", lambda *_a, **_k: found)
    with pytest.raises(LLMError, match=r"opencode\.json.*/trust") as refused:
        folder_files.require("opencode-harness", "OpenCode", "/w", machine)
    assert headline("invalid", failure_cause(refused.value)) == (
        refused.value.message, "OpenCode 会使用这个文件夹中你尚未同意的文件：opencode.json。"
        "请在 App、浏览器、终端聊天或 iPhone App 中用 /trust 查看这些文件，然后重新发送消息。")

    with pytest.raises(LLMError, match='projects trust "/w" --agent opencode --machine box'):
        folder_files.require("opencode-harness", "OpenCode", "/w", machine, resumed=True)

    def away(*_a, **_k):
        raise ConnectionRefusedError("no route")
    monkeypatch.setattr(there, "review", away)
    with pytest.raises(LLMError, match="The box could not be looked through: no route") as refused:
        folder_files.require("claude-code-harness", "Claude Code", "/w", machine)
    # Its own sentence, not that of a model's server that is not reached.
    assert headline("invalid", failure_cause(refused.value)) == (refused.value.message, refused.value.zh)
