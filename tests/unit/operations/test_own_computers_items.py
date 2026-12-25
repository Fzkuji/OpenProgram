"""Writing an item of another computer leaves what the person keeps elsewhere, behind a link, as it is."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from openprogram.host._platform.filesystem import link_directory
from openprogram.operations.own_computers import items
from openprogram.state import paths


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    folder = tmp_path / "state"
    folder.mkdir()
    monkeypatch.setattr(paths, "get_state_dir", lambda: folder)
    return folder


def refused(ident: str, content: object) -> str:
    with pytest.raises(items.Refused) as caught:
        items.write(ident, content)
    return caught.value.reason


def test_a_linked_skill_or_command_folder_is_not_written_through(state, tmp_path):
    from openprogram.extensions.skills.loader import user_dir

    mine = tmp_path / "work" / "notes"
    mine.mkdir(parents=True)
    (mine / "SKILL.md").write_text("my own", encoding="utf-8")
    user_dir().mkdir(parents=True, exist_ok=True)
    link_directory(mine, user_dir() / "notes")
    (state / "commands").mkdir()
    link_directory(mine, state / "commands" / "team")
    theirs = {"files": {"SKILL.md": {"data": "eA=="}}}
    assert refused("skills/notes", theirs) == refused("commands/team/SKILL.md", "x") == "name_taken"
    assert (mine / "SKILL.md").read_text(encoding="utf-8") == "my own"
    assert refused("commands/../../outside.md", "x") == "bad_name"


@pytest.mark.skipif(os.name == "nt", reason="a link to a file needs a right there")
def test_instructions_behind_a_link_are_written_where_they_are_kept(state, tmp_path):
    kept = tmp_path / "dotfiles.md"
    kept.write_text("old", encoding="utf-8")
    (state / "AGENTS.md").symlink_to(kept)
    items.write("instructions/AGENTS.md", "new")
    assert kept.read_text(encoding="utf-8") == "new" and (state / "AGENTS.md").is_symlink()


@pytest.mark.parametrize(("entry", "missing"), [
    ({"command": "ruff check --fix"}, False),
    ({"command": "~/no-such-folder/ring.sh now"}, True),
    ({"command": "'/Applications/No Such.app/ring' now"}, True),
    ({"command": "/no-such-folder/ring.sh", "enabled": False}, False),
    ({"args": ["C:\\\\no such folder\\\\ring.exe", "now"]}, True),
])
def test_a_hook_whose_program_is_not_here_stays_there(entry, missing):
    if missing:
        with pytest.raises(items.Refused) as caught:
            items.check("settings/hooks", {"turn.end": [entry]})
        assert caught.value.reason == "program_missing"
    else:
        items.check("settings/hooks", {"turn.end": [entry]})


@pytest.mark.parametrize(("entry", "held"), [
    ({"command": ["npx", "mssql-mcp", "--user", "sa", "--password", "Hunter2!"]}, True),
    ({"command": ["npx", "mssql-mcp", "--password=Hunter2!"]}, True),
    ({"command": ["mysql", "-uroot", "-pHunter2!", "shop"]}, True),
    ({"command": ["sh", "-c", "docker exec db mysqldump -u root -p'Hunter2!' shop"]}, True),
    ({"command": ["C:\\Program Files\\MySQL\\bin\\mysql.exe", "-pHunter2!"]}, True),
    ({"command": ["sshpass", "-p", "Hunter2!", "ssh", "lab"]}, True),
    ({"command": ["/usr/bin/sqlcmd", "-S", "lab", "-P", "Hunter2!"]}, True),
    ({"command": ["mysql", "-uroot", "-p", "shop"], "env": {"MODE": "fast"}}, False),
    ({"command": ["sh", "-c", 'mysql -p"$MYSQL_PW" shop'], "env": {"MODE": "fast"}}, False),
    ({"command": ["docker", "run", "-p8080:80", "-p", "9090:90", "some/mcp"], "env": {"MODE": "fast"}}, False),
    ({"command": ["npx", "-y", "mysql-mcp", "-p", "3306"], "env": {"MODE": "fast"}}, False),
    ({"command": ["docker", "run", "-e", "MYSQL_PASS=Hunter2!", "mysql-mcp"]}, True),
    ({"command": ["sh", "-c", "PGPASSWORD=Hunter2! pg-mcp"]}, True),
    ({"command": ["mssql-mcp", "Server=db;User Id=sa;Password=Hunter2!;"]}, True),
    ({"command": ["mcp-remote", "https://db.example.com/mcp", "--header", "X-Auth-Token: Hunter2!"]}, True),
    ({"command": ["pg-mcp", "postgresql://sa:Hunter2!@db.example.com/app"]}, True),
    ({"type": "http", "url": "https://db.example.com/mcp?pwd=Hunter2!"}, True),
    ({"command": ["pg-mcp"], "env": {"PGPASSWORD": "Hunter2!", "MODE": "fast"}}, False),
    ({"command": ["pg-mcp"], "env": {"MYSQL_PWD": "Hunter2!", "MYSQL_PASS": "Hunter2!", "MODE": "fast"}}, False),
    ({"command": ["pg-mcp"], "env": {"DSN": "Server=db;Pwd=Hunter2!", "MODE": "fast"}}, False),
    ({"command": ["npx", "-y", "@scope/pg-mcp@1.2.3", "--port", "8080", "--password", "${PW}"], "env": {"MODE": "fast"}}, False),
])
def test_the_password_of_a_server_stays_while_keys_are_not_shared(state, monkeypatch, entry, held):
    from openprogram.extensions.mcp.config import parse_entry, save_configs
    from openprogram.operations.own_computers import answers

    monkeypatch.setattr(answers, "gives_keys", lambda: False)
    save_configs([parse_entry("db", entry)])
    listed = answers.catalog([items.MCP, items.KEYS], keys=True)
    given = answers.contents(["mcp/db", "keys/mcp/db"], keys=True)
    assert "Hunter2" not in json.dumps([listed, given])
    server = items.read([items.MCP])["mcp/db"]
    assert server.held == ("key_inside" if held else "")
    if not held:
        assert given["mcp/db"]["env"] == {"MODE": "fast"}


def test_a_hook_with_a_password_in_its_command_stays_while_keys_are_not_shared():
    hooks = {"turn.end": [{"command": "notify --user me --password Hunter2!"}]}
    assert items._Settings._item("hooks", hooks, "Hooks", "钩子", False).held == "key_inside"
    assert items._Settings._item("hooks", {"turn.end": [{"command": "notify --user me"}]}, "Hooks", "钩子", False).held == ""
    short = items._Settings._item("hooks", {"turn.end": [{"command": "mysql -pHunter2! shop"}]}, "Hooks", "钩子", False)
    assert short.held == "key_inside" and "Hunter2" not in json.dumps(short.listed())
