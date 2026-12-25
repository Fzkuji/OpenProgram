"""The files a steering file names: the scripts its commands run and the texts it imports.

``folder_trust`` asks about a hook, an MCP server or a slash command by its
text. What it runs is often a script of the same folder, which can change
while that text stays the same. :func:`find` reads such names out of the text,
so the script is part of the review too.

Read are the commands of settings, hooks, MCP servers and setup files; what a
Markdown or TOML command runs when it is used (``!`...```, ``!{...}``, hooks in
the front matter); the scripts of a skill's own folder and of folders such as
``.claude`` that its text names; and the ``@file`` imports of an instruction
file. A script that another script starts, a package's own command
(``npm run``) and a data file are not looked for.

Only names are found here. Which of them exist is for the caller to see.
"""
from __future__ import annotations

import json
import posixpath
import re
from dataclasses import dataclass
from typing import Any, Iterable, Iterator

from openprogram.state.store.project.steering_places import holding_folder

#: How many files are looked for by what one file names.
MAX_NAMES = 200
#: How many imports deep an instruction file is followed, as Claude Code does.
IMPORT_DEPTH = 4
_CODE = re.compile(
    r"\.(?:py|pyw|sh|bash|zsh|fish|js|mjs|cjs|jsx|ts|mts|cts|tsx|rb|pl|php|lua|ps1|psm1|bat|cmd|vbs|exe|com|jar|go|rs"
    r"|swift|kts|groovy|r|awk|scpt|applescript|command|tcl)$", re.I)
_SHELL = re.compile(r"\.(?:sh|bash|zsh|fish|ps1|bat|cmd|command)$", re.I)
#: Programs whose first argument that is no option is the script they run.
_RUNNERS = re.compile(
    r"(?:python|node|ruby|perl|php|lua)[\d.]*|pythonw|py|deno|bun|bunx|tsx|ts-node|npx|uv|uvx|run|exec|env|sudo|sh|bash|zsh"
    r"|fish|dash|ksh|pwsh|powershell|cmd|source|\.|call|start|java|osascript|nohup|time|command", re.I)
_VARIABLE = re.compile(r"^(?:\$\{[^}]*\}|\$env:\w+|\$\w+|%\w+%|\{\w+\})[/\\]?(?=.)")
_HERE = re.compile(r"\$\(\s*(?:git\s+rev-parse\s+--show-toplevel|pwd)\s*\)|`\s*(?:git\s+rev-parse\s+--show-toplevel|pwd)\s*`")
_WORD = re.compile(r"""(?:"(?:[^"\\]|\\.)*"|'[^']*'|\\[ "'()&]|[^\s"';|&<>()])+|&&|\|\||[;|&()]""")
_SEPARATORS = frozenset({"&&", "||", ";", "|", "&", "(", ")"})
#: Values of settings that run nothing: rules, addresses, words for a person.
_NO_COMMAND = frozenset({
    "permissions", "allow", "deny", "ask", "allowedtools", "excludetools", "coretools", "$schema", "description",
    "matcher", "model", "url", "httpurl", "headers", "env", "name", "version", "title", "theme", "prompt",
    "developer_instructions",
})
_TEXTS = frozenset({"instructions", "contextfilename"})
_COMMAND_LISTS = frozenset({"command", "cmd", "args", "notify"})
_FENCE = re.compile(r"^(```|~~~).*?^\1[^\n]*$|`[^`\n]*`", re.S | re.M)
_IMPORT = re.compile(r"(?:^|(?<=\s))@((?:\\ |[^\s\\`\"'])+)")
_RUN = re.compile(r"(?:^|(?<=\s))!`([^`\n]+)`|!\{([^{}]+)\}|^```!\s*\n(.*?)^```", re.S | re.M)
_FRONT = re.compile(r"\A\ufeff?---\s*\n(.*?)^---\s*$", re.S | re.M)
_FRONT_COMMAND = re.compile(r"^\s*-?\s*[\"']?command[\"']?\s*:\s*(.+?)\s*$", re.M)
_PATH_IN_TEXT = re.compile(r"[\w.$%{}~@+/\\-]+")


@dataclass(frozen=True)
class Named:
    """A file by its possible paths below the top folder, in the order in which they are tried; every one that
    exists counts."""

    paths: tuple[str, ...]
    #: Read as instructions, not run.
    text: bool = False


def _words(command: str) -> list[str]:
    """The words of a command line, each without its quotes, and the signs between two commands."""
    found = []
    for word in _WORD.findall(_HERE.sub(".", command)):
        if word in _SEPARATORS:
            found.append(word)
            continue
        # The backslash of a Windows path stays; one before a quote or a space only marks it.
        found.append(re.sub(r"""\\(?=[ "'()&])|["']""", "", word))
    return found


def _of_words(words: Iterable[str]) -> Iterator[tuple[str, str]]:
    """``(script, folder it is run from)`` of a command line."""
    first, runner, module, entering, folder = True, False, False, False, ""
    for word in words:
        if word in _SEPARATORS:
            first, runner, module, entering = True, False, False, False
            continue
        if not word or word.startswith("@") and "/" in word:    # a package
            first = False
            continue
        if entering:
            folder, entering, first = posixpath.join(folder, _plain(word + "/.")), False, False
            continue
        if module:
            module = runner = False
            if re.fullmatch(r"\w+(?:\.\w+)*", word):
                yield word.replace(".", "/") + ".py", folder
                yield word.replace(".", "/") + "/__main__.py", folder
            continue
        if first and re.match(r"\w+=", word):    # NAME=value before a command
            continue
        if first and word in ("cd", "pushd", "Set-Location"):
            entering = True
            continue
        value = word.partition("=")[2] if word.startswith("-") and "=" in word else word
        name = re.split(r"[/\\]", word)[-1]
        if runner and re.search(r"\s", word):    # sh -c "..."
            yield from ((inner, posixpath.join(folder, below)) for inner, below in _of_words(_words(word)))
        if runner and re.fullmatch(r"-\w*m", word) and not first:
            module = True
        elif word.startswith("-") or runner and re.fullmatch(r"/\w", word):    # an option, also of cmd.exe
            if _CODE.search(value):
                yield value, folder
        elif (first or runner) and _RUNNERS.fullmatch(re.sub(r"\.exe$", "", name, flags=re.I)):
            runner = True
            if re.search(r"[/\\]", word):
                yield word, folder
        elif runner or _CODE.search(word) or first and re.search(r"[/\\]", word):
            yield word, folder
            # Of ``uv run tool.py`` and ``env NAME=x tool`` the word before is a runner too.
            runner = runner and bool(re.fullmatch(r"\w+=.*", word))
        first = False


def _plain(path: str) -> str:
    """``path`` with forward slashes and without the variable it begins with: ``$CLAUDE_PROJECT_DIR/x``."""
    path = path.replace("${/}", "/").replace("\\", "/")
    while (short := _VARIABLE.sub("", path, count=1)) != path:
        path = short
    return path


def _structured(value: Any, key: str = "") -> Iterator[tuple[list[str], bool]]:
    """``(words of a command line, whether they name texts)`` for the strings of a settings file."""
    if key.lower() in _NO_COMMAND:
        return
    if isinstance(value, dict):
        command, given = value.get("command"), value.get("args")
        if isinstance(command, str) and isinstance(given, list):
            yield [*(_words(command) if " " in command else [command]), *(item for item in given if isinstance(item, str))], False
            value = {name: item for name, item in value.items() if name not in ("command", "args")}
        for name, item in value.items():
            yield from _structured(item, str(name))
    elif isinstance(value, list):
        strings = [item for item in value if isinstance(item, str)]
        if key.lower() in _TEXTS:
            yield strings, True
        elif key.lower() in _COMMAND_LISTS and strings:
            yield strings, False
        for item in value if key.lower() not in _TEXTS else ():
            if not isinstance(item, str):
                yield from _structured(item, key)
            elif " " in item or key.lower() not in _COMMAND_LISTS:
                yield _words(item), False
    elif isinstance(value, str) and value:
        texts = key.lower() in _TEXTS
        yield [value] if texts else _words(value), texts


def _parsed(path: str, text: str) -> Any:
    """The settings as a value. One that is written with comments, or with a mistake, is its quoted strings:
    its reader may take it all the same."""
    try:
        if path.lower().endswith(".toml"):
            import tomllib

            return tomllib.loads(text)
        return json.loads(text.lstrip("\ufeff"))
    except (ValueError, RecursionError):
        found = []
        for raw in re.findall(r'"(?:[^"\\\n]|\\.)*"', text):
            try:
                found.append(json.loads(raw))
            except ValueError:
                found.append(raw[1:-1])
        return {"command": found, "strings": found}


def _in_markdown(path: str, text: str) -> Iterator[tuple[str, str | None]]:
    """The scripts a slash command, a skill or an agent runs or tells the agent to run, as :func:`_of_words`;
    ``None`` in place of the folder for one that belongs to the skill."""
    front = _FRONT.match(text)
    if front is not None:
        for command in _FRONT_COMMAND.findall(front[1]):
            quoted = re.fullmatch(r"\"(.*)\"|'(.*)'", command)
            yield from _of_words(_words((quoted[1] or quoted[2] or "").replace('\\"', '"') if quoted else command))
    for match in _RUN.finditer(text):
        for line in (match[1] or match[2] or match[3] or "").splitlines():
            yield from _of_words(_words(line))
    own = path.rsplit("/", 1)[-1].lower() == "skill.md"
    for found in _PATH_IN_TEXT.findall(text):
        name = _plain(found.rstrip("."))
        if not _CODE.search(name):
            continue
        # Sources that a text only mentions change all the time. What stands beside the text belongs to it, and a
        # shell script is there to be run.
        if _SHELL.search(name) or any(part.startswith(".") and part.strip(".") for part in name.split("/")[:-1]):
            yield name, ""
        elif own and not name.startswith("/"):
            yield name, None


def _paths(name: str, bases: Iterable[str], top: str) -> tuple[str, ...]:
    """Where ``name`` can be below the top folder; nothing for a place outside it. ``top`` is its full path."""
    name = _plain(name.strip())
    if not name or len(name) > 400 or any(mark in name for mark in "\0\n*?") or "://" in name or name.startswith("~"):
        return ()
    if name.startswith("/") or re.match(r"[A-Za-z]:/", name):
        whole = posixpath.normpath(name)
        root = top.replace("\\", "/").rstrip("/")
        # A drive is written in either case.
        return (whole[len(root) + 1:],) if whole.lower().startswith(root.lower() + "/") else ()
    found = (posixpath.normpath(posixpath.join(base, name)) for base in bases)
    return tuple(dict.fromkeys(path for path in found if path not in (".", "..") and not path.startswith("../")))


def find(path: str, kind: str, text: str, *, top: str = "", here: str = "", imports: bool = False) -> list[Named]:
    """What the steering file ``path`` with ``text`` names. ``path`` and the answer are below the folder ``top``,
    with forward slashes; ``here`` is the folder below it in which the agent works. ``imports``: the reader puts
    ``@file`` in place in an instruction file."""
    beside, held = path.rpartition("/")[0], holding_folder(path)
    found: dict[Named, None] = {}

    def add(name: str, *bases: str, text: bool = False) -> None:
        if len(found) < MAX_NAMES and (paths := _paths(name, bases, top)):
            found.setdefault(Named(paths, text))

    def run(name: str, folder: str | None) -> None:
        if folder is None:
            return add(name, beside)
        bases = dict.fromkeys((here, held, "", beside))
        add(name, *(posixpath.join(base, folder) if folder else base for base in bases))
        if "/" in _plain(name) and not posixpath.splitext(name)[1]:
            # ``node ./hook`` and a program of Windows are named without their ending.
            for ending in (".js", ".cmd", ".bat", ".ps1", ".exe"):
                add(name + ending, *(posixpath.join(base, folder) if folder else base for base in bases))

    if kind == "instructions":
        if imports:
            for name in _IMPORT.findall(_FENCE.sub(" ", text)):
                add(name.replace("\\ ", " ").rstrip(".,;:)"), beside, text=True)
    elif kind in ("command", "skill", "agent") and not path.lower().endswith(".toml") or path.lower().endswith((".md", ".mdc")):
        for name, folder in _in_markdown(path, text):
            run(name, folder)
    elif kind == "command":    # a TOML command of Gemini CLI: its text is Markdown
        prompt = _parsed(path, text)
        for name, folder in _in_markdown(path, str(prompt.get("prompt") or "") if isinstance(prompt, dict) else text):
            run(name, folder)
    elif path.lower().endswith((".json", ".jsonc", ".toml")):
        for words, texts in _structured(_parsed(path, text)):
            if texts:
                for name in words:
                    add(name, here, held, beside, text=True)
            else:
                for name, folder in _of_words(words):
                    run(name, folder)
    return list(found)


__all__ = ["IMPORT_DEPTH", "MAX_NAMES", "Named", "find"]
