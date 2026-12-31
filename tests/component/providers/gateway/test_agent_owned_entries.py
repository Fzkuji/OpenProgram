"""Entries owned whole, a file kept as it was written and one that two agents share."""
from __future__ import annotations

import json

from openprogram.models.gateway.agents import engine
from tests.support.started_command import command_file


def test_a_byte_order_mark_is_kept(agent_home, monkeypatch) -> None:
    from openprogram.models.gateway import agents
    from openprogram.models.gateway.agents import Agent, Write
    path = agent_home / "cmd_config.json"
    path.write_bytes(b'\xef\xbb\xbf{"a": 1}\n')
    made = Agent(id="bom", name="Bom", icon="", path=lambda: path,
                 wire=lambda at: [Write(path, "json", sets={"model": at.model})])
    monkeypatch.setattr(agents, "all_agents", lambda: [made])
    engine.connect("bom", {"model": "openai/gpt-5"})
    assert path.read_bytes().startswith(b'\xef\xbb\xbf{')
    engine.disconnect("bom")
    assert path.read_bytes().startswith(b"\xef\xbb\xbf") and json.loads(path.read_text(encoding="utf-8-sig")) == {"a": 1}


def test_an_owned_entry_goes_whole_and_loose_fields_stay_owned(agent_home, monkeypatch) -> None:
    """An object OpenProgram owns (magpie DelJSON of its own entry): the user's
    additions inside it stay while connected and go with it on disconnect; a
    loose field the agent rewrites is no drift and keeps sync and rewire on."""
    from openprogram.models.gateway import agents
    from openprogram.models.gateway.agents import Agent, Write
    path = agent_home / "settings.json"
    path.write_text('{"providers": {"mine": {"url": "x"}}, "list": [{"id": "a"}]}\n')

    def wire(at):
        entry = {"url": at.base("openai-chat"), "key": at.key, "model": at.model}
        return [Write(path, "json", sets={"providers.openprogram": entry, "model": at.model},
                      owns=("providers.openprogram",), loose=("providers.openprogram.key",))]
    made = Agent(id="owner", name="Owner", icon="", path=lambda: path, wire=wire)
    monkeypatch.setattr(agents, "all_agents", lambda: [made])
    engine.connect("owner", {"model": "openai/gpt-5"})
    data = json.loads(path.read_text())
    data["providers"]["openprogram"]["headers"] = {"x": "y"}   # added by the user: kept, not drift
    data["providers"]["openprogram"]["key"] = "ENC:secret"     # rewritten by the agent: loose
    path.write_text(json.dumps(data))
    assert engine.status("owner")["config"]["drift"] == [] and engine.owned("owner")
    engine.connect("owner", {"model": "deepseek/deepseek-chat"})
    assert json.loads(path.read_text())["providers"]["openprogram"]["headers"] == {"x": "y"}
    data = json.loads(path.read_text())
    data["providers"]["openprogram"]["url"] = "http://elsewhere"
    path.write_text(json.dumps(data))
    assert engine.status("owner")["config"]["drift"] == ["providers.openprogram"]
    engine.disconnect("owner")
    assert json.loads(path.read_text()) == {"providers": {"mine": {"url": "x"}}, "list": [{"id": "a"}]}


def test_detect_and_sign(tmp_path, monkeypatch) -> None:
    from openprogram.models.gateway.agents import Agent
    binary = command_file(tmp_path / "bin", "tool")
    monkeypatch.setenv("PATH", str(binary.parent))
    folder = tmp_path / ".tool"
    folder.mkdir()
    (folder / "settings.json").write_text("{}")
    base = dict(id="tool", name="Tool", icon="", path=lambda: folder / "settings.json", wire=lambda at: [],
                bin="tool", dir=lambda: folder)
    assert Agent(**base).bin_path() and not Agent(**base).cli_gone()
    binary.unlink()
    assert Agent(**base).cli_gone()
    assert not Agent(**base, sign=lambda: True).cli_gone()
    assert not Agent(**base, detect=lambda: False, detect_only=True).installed()


def test_a_shared_file_keeps_the_original_of_the_first_agent(agent_home, monkeypatch) -> None:
    from openprogram.models.gateway import agents
    from openprogram.models.gateway.agents import Agent, Write
    path = agent_home / "shared.json"
    path.write_text('{"mine": 1, "url": "theirs"}\n')

    def make(agent_id):
        return Agent(id=agent_id, name=agent_id, icon="", path=lambda: path,
                     wire=lambda at: [Write(path, "json", sets={"url": at.base("openai-chat")}, shared=True)])
    made = [make("one"), make("two")]
    monkeypatch.setattr(agents, "all_agents", lambda: made)
    engine.connect("one", {"model": "openai/gpt-5"})
    engine.connect("two", {"model": "openai/gpt-5"})
    engine.disconnect("one")
    assert json.loads(path.read_text())["url"].endswith("/openai/v1")
    engine.disconnect("two")
    assert json.loads(path.read_text()) == {"mine": 1, "url": "theirs"}
