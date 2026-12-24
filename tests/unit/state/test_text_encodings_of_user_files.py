"""Files a person writes: UTF-8 with or without a mark, UTF-16, or the ANSI code page."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.state.files import last_good, text_encoding

RULE = "始终使用中文回答。"
#: As an editor saves text: PowerShell 5.1's ``Set-Content -Encoding utf8``, its
#: ``>``, and its ``Set-Content`` on a Chinese Windows.
ENCODINGS = ["utf-8", "utf-8-sig", "utf-16", "cp936"]
MARKED = b"\xef\xbb\xbf"


@pytest.fixture(autouse=True)
def _chinese_code_page(monkeypatch):
    monkeypatch.setattr(text_encoding, "_FALLBACK", "cp936")
    monkeypatch.setattr(text_encoding, "_reported", set())


def _front_matter(name: str) -> str:
    return f"---\r\nname: {name}\r\ndescription: {RULE}\r\n---\r\n{RULE}\r\n"


def _files(folder: Path, name="{}.md") -> None:
    """One file per encoding, and one that holds no text."""
    for encoding in ENCODINGS:
        path = folder / name.format(encoding)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_front_matter(encoding).encode(encoding))
    broken = folder / name.format("broken")
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_bytes(b"\x00\x01\x02\xff\x00")


@pytest.mark.parametrize("encoding", [*ENCODINGS, "utf-32"])
def test_the_shared_reader_reads_every_encoding(tmp_path, encoding):
    path = tmp_path / "notes.md"
    path.write_bytes(f"{RULE}\r\ntwo".encode(encoding))
    assert text_encoding.read_text(path) == f"{RULE}\ntwo"


#: The bytes of this word in code page 936 are also valid UTF-8.
AMBIGUOUS = "学习"


def test_a_short_line_follows_the_encoding_of_the_file(tmp_path):
    assert AMBIGUOUS.encode("cp936").decode("utf-8") != AMBIGUOUS
    text = f"---\nname: {AMBIGUOUS}\ndescription: {RULE}\n---\n# {AMBIGUOUS}\n"
    path = tmp_path / "SKILL.md"
    path.write_bytes(text.replace("\n", "\r\n").encode("cp936"))
    assert text_encoding.read_text(path) == text


@pytest.mark.parametrize(("code_page", "head", "tail"), [("cp936", RULE, "使用制表符"), ("cp1252", "Déjà vu", "Zoë")])
def test_a_line_appended_in_the_code_page_leaves_the_utf8_lines(monkeypatch, code_page, head, tail):
    monkeypatch.setattr(text_encoding, "_FALLBACK", code_page)
    data = f"{head}\r\n".encode() + f"{tail}\r\n".encode(code_page)
    assert text_encoding.decoded(data) == f"{head}\n{tail}\n"


def test_an_unreadable_file_is_named_in_the_log_once(tmp_path, caplog):
    path = tmp_path / "image.md"
    path.write_bytes(b"\x89PNG\x00\x00")
    with caplog.at_level(logging.WARNING):
        assert text_encoding.text_or_none(path) is None
        assert text_encoding.text_or_none(path) is None
        assert text_encoding.text_or_none(tmp_path / "absent.md") is None
    assert [str(path) in record.getMessage() for record in caplog.records] == [True]


def test_one_unreadable_skill_leaves_the_others(tmp_path, monkeypatch, caplog):
    from openprogram.extensions.skills import loader, tool

    _files(tmp_path / "skills", "{}/SKILL.md")
    monkeypatch.setattr(loader, "_source_dirs", lambda cwd=None: [("user", tmp_path / "skills")])
    with caplog.at_level(logging.WARNING):
        found = {skill.name: skill for skill in loader.list_skills()}
    assert set(ENCODINGS) <= set(found) and "broken" not in found
    assert all(found[name].description == RULE for name in ENCODINGS)
    assert "broken" in caplog.text
    assert all(RULE in tool._read_skill_text(found[name]) for name in ENCODINGS)


def test_a_marked_skill_keeps_the_text_its_pin_was_computed_from(tmp_path):
    from openprogram.extensions.skills.loader import skill_text

    path = tmp_path / "SKILL.md"
    path.write_bytes(MARKED + RULE.encode())
    assert skill_text(path) == "\ufeff" + RULE


def test_one_unreadable_command_file_leaves_the_others(tmp_path):
    from openprogram.runtime.commands import loader

    _files(tmp_path)
    found = {command.spec.name: command.spec for command in loader._load_dir(tmp_path, "user", "(user)")}
    assert set(found) == set(ENCODINGS)
    assert all(spec.description == RULE and RULE in spec.body for spec in found.values())


def test_one_unreadable_agent_file_leaves_the_others(tmp_path):
    from openprogram.runtime.agent_registry import markdown_imports

    _files(tmp_path / ".claude" / "agents")
    found = {spec.name: spec for spec in markdown_imports.list_imports([tmp_path])}
    assert set(found) == set(ENCODINGS)
    assert all(spec.description == RULE and spec.system_prompt == RULE for spec in found.values())


def test_plugin_commands_and_output_styles_are_read_the_same_way(tmp_path):
    from openprogram.extensions.plugins import loader
    from openprogram.state.user import output_style

    _files(tmp_path)
    plugin = SimpleNamespace(name="p", manifest=SimpleNamespace(root=tmp_path))
    assert {row["name"]: row["prompt"] for row in loader._md_commands(plugin, ".")} == dict.fromkeys(ENCODINGS, RULE)
    assert all(output_style._read_style_file(tmp_path / f"{name}.md") == RULE for name in ENCODINGS)
    assert output_style._read_style_file(tmp_path / "broken.md") is None


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_project_instructions_reach_the_prompt_in_every_encoding(tmp_path, encoding):
    from openprogram.runtime.context.prompt_assembly import agents_md

    path = tmp_path / "AGENTS.md"
    path.write_bytes(f"{RULE}Use tabs.\r\n".encode(encoding))
    assert f">\n{RULE}Use tabs.\n</agents_md>" in agents_md.render([path])


def test_instructions_that_hold_no_text_are_named_in_the_log(tmp_path, caplog):
    from openprogram.runtime.context.prompt_assembly import agents_md

    path = tmp_path / "AGENTS.md"
    path.write_bytes(b"\x00\x01\x02")
    with caplog.at_level(logging.WARNING):
        assert agents_md.render([path]) == ""
    assert str(path) in caplog.text


def test_the_instruction_budget_never_splits_a_character(tmp_path):
    from openprogram.runtime.context.prompt_assembly import agents_md

    path = tmp_path / "AGENTS.md"
    path.write_bytes(("始" * 10).encode("utf-16"))
    text, truncated = agents_md._read(path, 10)
    assert truncated and text.startswith("始始始\n... (truncated")


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
def test_config_json_with_a_mark_is_not_damaged(tmp_path, monkeypatch, encoding):
    from openprogram.host.worker import process
    from openprogram.models.providers.settings import config_read
    from openprogram.state import paths, project_commit
    from openprogram.state.user import config

    path = tmp_path / "config.json"
    saved = {"providers": {"openai": {"note": RULE}}, "default_workdir": str(tmp_path), "project_auto_commit": True,
             "ui": {"web_port": 18555}}
    path.write_bytes(json.dumps(saved, ensure_ascii=False).encode(encoding))
    for module in (paths, config, config_read):
        monkeypatch.setattr(module, "get_config_path", lambda: path)
    monkeypatch.setattr(config_read, "_parsed", None)
    for name in ("OPENPROGRAM_WORKDIR", "OPENPROGRAM_WEB_PORT"):
        monkeypatch.delenv(name, raising=False)
    config.clear_config_cache()

    assert config.read_config() == saved
    assert process.explicit_web_port() == (18555, "ui.web_port")  # As the App reads it (web-port.js).
    assert config_read.read_providers_config() == saved["providers"]
    with pytest.warns(DeprecationWarning):
        assert project_commit.is_enabled() is True
    assert last_good.load_json(path, path.read_bytes()) == saved
    assert list(tmp_path.iterdir()) == [path]  # Nothing was set aside.
    config.clear_config_cache()


@pytest.fixture
def mcp_file(tmp_path, monkeypatch):
    from openprogram.extensions.mcp import config

    monkeypatch.setattr(config, "get_config_path", lambda: tmp_path / "mcp_servers.json")
    monkeypatch.setattr(config._paths, "get_state_dir", lambda: tmp_path)
    return tmp_path / "mcp_servers.json"


def _add_mcp_server(name: str) -> dict:
    """What the file holds after a server was added the way the management page adds it."""
    from openprogram.extensions.mcp import config

    present, revision = config.load_configs_with_revision(include_disabled=True)
    added = config.MCPServerConfig(name=name, command=[name])
    path = config.save_configs([*present, added], expected_revision=revision)
    return json.loads(path.read_bytes())


MCP_DOCUMENT = {"servers": {"files": {"type": "local", "command": ["C:/Users/张三/files.exe"]}},
                "roots": [{"uri": "file:///张三"}]}


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_a_new_mcp_server_keeps_the_others_in_every_encoding(mcp_file, encoding):
    from openprogram.extensions.mcp import config

    mcp_file.write_bytes(json.dumps(MCP_DOCUMENT, ensure_ascii=False).encode(encoding))
    assert [root["uri"] for root in config.load_roots()] == ["file:///张三"]
    after = _add_mcp_server("new")
    assert set(after["servers"]) == {"files", "new"}
    assert after["servers"]["files"]["command"] == ["C:/Users/张三/files.exe"]
    assert after["roots"] == MCP_DOCUMENT["roots"]
    assert not list(mcp_file.parent.glob("*.bad-*"))


def test_new_mcp_roots_keep_the_servers_of_a_code_page_file(mcp_file):
    from openprogram.extensions.mcp import config

    mcp_file.write_bytes(json.dumps(MCP_DOCUMENT, ensure_ascii=False).encode("cp936"))
    config.save_roots([{"uri": "file:///b"}])
    assert json.loads(mcp_file.read_bytes())["servers"] == MCP_DOCUMENT["servers"]


def test_an_mcp_file_that_is_no_json_is_kept_and_its_last_good_copy_used(mcp_file):
    from openprogram.extensions.mcp import config

    broken = b'{"servers": {"files": {"command": ["files"],}}}'
    mcp_file.write_bytes(broken)
    assert config.load_configs() == []  # There is no good copy yet.
    assert set(_add_mcp_server("one")["servers"]) == {"one"}
    assert [path.read_bytes() for path in mcp_file.parent.glob("*.bad-*")] == [broken]

    assert set(_add_mcp_server("two")["servers"]) == {"one", "two"}  # The write keeps the file it replaces.
    mcp_file.write_bytes(broken)
    assert [server.name for server in config.load_configs()] == ["one"]
    assert set(_add_mcp_server("three")["servers"]) == {"one", "three"}


def test_an_mcp_file_in_no_known_encoding_is_kept(mcp_file, monkeypatch):
    monkeypatch.setattr(text_encoding, "_FALLBACK", "utf-8")  # As outside Windows.
    raw = json.dumps(MCP_DOCUMENT, ensure_ascii=False).encode("cp936")
    mcp_file.write_bytes(raw)
    _add_mcp_server("new")
    assert [path.read_bytes() for path in mcp_file.parent.glob("*.bad-*")] == [raw]


def test_codex_config_toml_with_a_mark_names_its_provider(tmp_path):
    from openprogram.models.usage.harnesses import codex
    from openprogram.runtime.harnesses.codex import engine

    (tmp_path / "config.toml").write_bytes(MARKED + b'model_provider = "mine"\n')
    assert engine._configured_provider(tmp_path) == "mine"
    assert codex._config(tmp_path) == {"model_provider": "mine"}


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_claude_code_settings_are_read_in_every_encoding(tmp_path, encoding):
    from openprogram.models.gateway.claude_plan import plan

    settings = {"env": {"CLAUDE_CODE_PROMPT_CACHE_TTL": "5m", plan.QUIET_ENV[0]: "1"}, "note": RULE}
    (tmp_path / "settings.json").write_bytes(json.dumps(settings, ensure_ascii=False).encode(encoding))
    assert plan._picked_ttl({}, tmp_path) == "5m"
    assert plan.run_env({}, "1h", tmp_path)[plan.QUIET_ENV[0]] == "1"


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_a_codex_sign_in_is_read_in_every_encoding(tmp_path, encoding):
    from openprogram.models.providers.adapters.openai_codex import auth_adapter

    login = {"auth_mode": "chatgpt", "tokens": {"access_token": "a", "refresh_token": "r"}, "note": RULE}
    path = tmp_path / "auth.json"
    path.write_bytes(json.dumps(login, ensure_ascii=False).encode(encoding))
    assert auth_adapter.read_shared_login(path)["access_token"] == "a"


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_a_plugin_manifest_is_read_in_every_encoding(tmp_path, encoding):
    from openprogram.extensions.plugins.manifest import parse_manifest_dir

    (tmp_path / "plugin.json").write_bytes(
        json.dumps({"name": "notes", "description": RULE}, ensure_ascii=False).encode(encoding))
    manifest = parse_manifest_dir(tmp_path)
    assert (manifest.name, manifest.description) == ("notes", RULE)


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_requirements_of_a_program_are_read_in_every_encoding(tmp_path, encoding):
    """``pip freeze > requirements.txt`` in Windows PowerShell 5.1 writes UTF-16."""
    from openprogram.programs._host.dependencies import declared

    (tmp_path / "requirements.txt").write_bytes(f"# {RULE}\r\nhttpx==0.28.1\r\n".encode(encoding))
    assert declared(tmp_path) == ["httpx==0.28.1"]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_a_terminals_key_bindings_may_start_with_a_mark(tmp_path, encoding):
    from openprogram.host import terminal_setup

    path = tmp_path / "keybindings.json"
    path.write_bytes(f"// {RULE}\n[]\n".encode(encoding))
    assert terminal_setup._read(path) == f"// {RULE}\n[]\n"


def test_bytes_that_hold_no_text_are_told_apart(monkeypatch):
    assert text_encoding.decoded_or_none(RULE.encode("cp936")) == RULE
    assert text_encoding.decoded_or_none(b"\x89PNG\x00\xff") is None
    monkeypatch.setattr(text_encoding, "_FALLBACK", "utf-8")  # macOS and Linux name no code page.
    assert text_encoding.decoded_or_none(RULE.encode("utf-16")) == RULE
    assert text_encoding.decoded_or_none(RULE.encode("cp936")) is None
