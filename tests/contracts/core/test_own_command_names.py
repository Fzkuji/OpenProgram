"""``runtime.commands.own_names`` repeats the slash names the clients run themselves: both lists agree."""
from __future__ import annotations

import re
from pathlib import Path

from openprogram.runtime.commands import registry
from openprogram.runtime.commands.own_names import OWN_NAMES, is_own, plugin_command

ROOT = Path(__file__).resolve().parents[3]


def _found(path: str, pattern: str, text: str = "") -> set[str]:
    names = set(re.findall(pattern, text or (ROOT / path).read_text(encoding="utf-8"), re.MULTILINE))
    assert names, f"{path} no longer lists its commands the way this test reads them"
    return names


def _clients() -> dict[str, set[str]]:
    from openprogram.interfaces.channels.inbound._room import COMMANDS
    from openprogram.interfaces.cli.repl.handlers import _BUILTIN_SPECS

    commands = "apps/cli/src/commands"
    handler = (ROOT / commands / "handler.ts").read_text(encoding="utf-8")
    dispatch = handler[handler.index("export function handleSlash("):]
    return {
        "web composer": _found("apps/web/components/chat/composer/slash/slash-commands.ts", r'^    name: "/([a-z-]+)"'),
        "terminal, listed": _found(f"{commands}/registry.ts", r"^  \{ name: '([a-z-]+)'"),
        "terminal, short": _found("ALIASES", r"^  '?([a-z-]+)'?: '", handler.split("const ALIASES")[1].split("};")[0]),
        "terminal, handled": _found("handleSlash", r"^    case '([a-z_-]+)'", dispatch)
        | _found(f"{commands}/domainCommands.ts", r"^    case '([a-z_-]+)'")
        | _found(f"{commands}/workCommands.ts", r"^    case '/([a-z_-]+)'"),
        "Rich REPL": {word for name, aliases, _hint, _about in _BUILTIN_SPECS for word in (name, *aliases)},
        "channels": {command.removeprefix("/") for command in COMMANDS},
        # runtime/conversation/turn_admission/chat_input.py
        "chat text": {"task", "spawn", "merge", "compact"},
    }


def test_every_name_a_client_runs_itself_is_known_and_none_besides():
    registry.reload()
    known = {**_clients(), "worker": registry.builtin_names()}
    missing = {client: sorted(names - OWN_NAMES) for client, names in known.items() if names - OWN_NAMES}
    assert not missing, f"add these to OWN_NAMES: {missing}"
    assert not OWN_NAMES - set().union(*known.values()), "no client runs these any more: take them out of OWN_NAMES"


def test_a_plugins_command_steps_aside_in_any_case():
    assert is_own("Review") and not is_own("review-codex")
    assert (plugin_command("kit", "review"), plugin_command("kit", "ship")) == ("kit:review", "ship")
