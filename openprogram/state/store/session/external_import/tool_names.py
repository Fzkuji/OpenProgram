"""Other apps' tool calls by the names and arguments OpenProgram's own tools take.

A conversation synced from another app keeps every call it made; a call
whose tool has an OpenProgram counterpart is written as that tool, so its
card reads as OpenProgram's would: a command with its output, an edit with
its diff, a checklist. Claude Code's are named while its transcript is read
(``claude_code.TOOL_NAMES``); DeepSeek Harness's already carry OpenProgram's
names. The rest are named here as a turn is written (``writer``):

=============  ===================================================  ==========
OpenProgram    Antigravity · Cursor · Hermes · Codex                 Arguments
=============  ===================================================  ==========
``bash``       ``run_command`` · ``run_terminal_command_v2`` ·       ``command``, ``workdir``
               ``terminal`` · ``exec_command``, ``shell``
``read``       ``read_file``, ``view_file`` · ``read_file_v2`` ·     ``file_path``, ``offset``, ``limit``
               ``read_file`` · ``view_image``
``write``      ``write_file``, ``write_to_file`` · ``write`` ·       ``file_path``, ``content``
               ``write_file``
``edit``       ``edit_file``, ``replace_file_content`` ·             ``file_path``, ``old_string``, ``new_string``
               ``edit_file_v2``, ``search_replace`` · ``patch``
``grep``       ``grep_search`` · ``ripgrep_raw_search``, ``rg`` ·    ``pattern``, ``path``, ``glob``
               ``search_files`` (content)
``glob``       ``find_by_name`` · ``glob_file_search`` ·             ``pattern``, ``path``
               ``search_files`` (files)
``list``       ``list_dir`` · ``list_dir``, ``list_dir_v2``          ``path``
``web_search`` ``search_web`` · ``web_search`` · ``web_search``      ``query``
``web_fetch``  ``read_url_content`` · ``web_fetch`` · ``web_extract`` ``url``
``todo_write`` · ``todo_write`` · ``todo`` · ``update_plan``         ``todos``
=============  ===================================================  ==========

A Cursor MCP call (``mcp-<server>-<tool>``) is written as OpenProgram names
one, ``mcp__<server>__<tool>`` with the tool's own arguments. A call that
starts a subagent keeps its app's name: OpenProgram's own spawn cards open
that agent's run, which a synced conversation has none of. A result the app
wrote as JSON is shown as its text (a command's ``output``, a page's
``markdown``, a file's ``content``).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Optional

from .model import ANTIGRAVITY, CODEX, CURSOR, HERMES, ExternalSession, ToolBlock

Args = dict[str, Any]


def _first(args: Args, *keys: str) -> Any:
    for key in keys:
        value = args.get(key)
        if value not in (None, ""):
            return value
    return None


def _kept(**fields: Any) -> Args:
    return {k: v for k, v in fields.items() if v not in (None, "")}


def _command(args: Args, *keys: str) -> Args:
    command = _first(args, *keys)
    if isinstance(command, list):
        command = _typed(command)
    return _kept(command=command, workdir=_first(args, "workdir", "cwd", "Cwd"))


def _typed(argv: list) -> str:
    """A command Codex ran as a list, as typed: without its ``bash -lc`` wrapper."""
    import shlex
    parts = [str(p) for p in argv]
    if len(parts) == 3 and Path(parts[0]).name in ("bash", "zsh", "sh") and parts[1] in ("-lc", "-c"):
        return parts[2]
    return shlex.join(parts)


def _read(path_keys: tuple[str, ...], start: str, end: Optional[str], limit: Optional[str]) -> Callable[[Args], Args]:
    def convert(args: Args) -> Args:
        offset = _number(args.get(start))
        count = _number(args.get(limit)) if limit else None
        if end and count is None and offset is not None and _number(args.get(end)) is not None:
            count = _number(args.get(end)) - offset + 1
        return _kept(file_path=_first(args, *path_keys), offset=offset, limit=count)
    return convert


def _number(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _write(path_keys: tuple[str, ...], content_keys: tuple[str, ...]) -> Callable[[Args], Args]:
    return lambda args: _kept(file_path=_first(args, *path_keys), content=_first(args, *content_keys))


def _edit(path_keys: tuple[str, ...], old: str, new: str) -> Callable[[Args], Optional[Args]]:
    def convert(args: Args) -> Optional[Args]:
        if not isinstance(args.get(old), str) or not isinstance(args.get(new), str):
            return None  # no text to show the change by: the app's own card
        return {"file_path": _first(args, *path_keys), "old_string": args[old], "new_string": args[new],
                **({"replace_all": True} if args.get("replace_all") else {})}
    return convert


def _search_files(args: Args) -> tuple[str, Args]:
    if args.get("target") == "files":
        return "glob", _kept(pattern=args.get("pattern"), path=args.get("path"))
    return "grep", _kept(pattern=args.get("pattern"), path=args.get("path"), glob=args.get("file_glob"))


def _todos(items: Any) -> Optional[Args]:
    if not isinstance(items, list):
        return None
    todos = [{"content": str(t.get("content") or t.get("step") or ""),
              "status": "in_progress" if t.get("status") in ("inProgress", "in_progress") else str(t.get("status") or "pending")}
             for t in items if isinstance(t, dict)]
    return {"todos": todos}


def _cursor_todos(block: ToolBlock) -> Optional[Args]:
    """Cursor's call lists only the todos changed; its result holds the whole list."""
    result = _json(block.result)
    final = result.get("finalTodos") if isinstance(result, dict) else None
    return _todos(final if final is not None else (block.arguments or {}).get("todos"))


#: Each app's tools by OpenProgram's name and how their arguments read there; a convert
#: that returns None leaves the call as the app wrote it.
_SAME: dict[str, dict[str, tuple[str, Callable[[Args], Optional[Args]]]]] = {
    ANTIGRAVITY: {
        "run_command": ("bash", lambda a: _command(a, "CommandLine", "Command")),
        "read_file": ("read", _read(("Path", "AbsolutePath"), "StartLine", "EndLine", None)),
        "view_file": ("read", _read(("AbsolutePath", "Path"), "StartLine", "EndLine", None)),
        "write_file": ("write", _write(("Path", "TargetFile"), ("Content", "CodeContent"))),
        "write_to_file": ("write", _write(("TargetFile", "Path"), ("CodeContent", "Content"))),
        "edit_file": ("edit", _edit(("Path", "TargetFile"), "Target", "Replacement")),
        "replace_file_content": ("edit", _edit(("TargetFile", "Path"), "TargetContent", "ReplacementContent")),
        "grep_search": ("grep", lambda a: _kept(pattern=_first(a, "Query", "Pattern"),
                                               path=_first(a, "SearchPath", "SearchDirectory"))),
        "find_by_name": ("glob", lambda a: _kept(pattern=_first(a, "Pattern", "Query"),
                                                path=_first(a, "SearchDirectory", "SearchPath"))),
        "list_dir": ("list", lambda a: _kept(path=_first(a, "DirectoryPath", "Path"))),
        "search_web": ("web_search", lambda a: _kept(query=_first(a, "query", "Query"))),
        "read_url_content": ("web_fetch", lambda a: _kept(url=_first(a, "Url", "url"))),
    },
    CURSOR: {
        "run_terminal_command_v2": ("bash", lambda a: _command(a, "command")),
        "run_terminal_cmd": ("bash", lambda a: _command(a, "command")),
        "read_file_v2": ("read", _read(("path", "target_file"), "offset", None, "limit")),
        "read_file": ("read", _read(("target_file", "path"), "offset", None, "limit")),
        "write": ("write", _write(("file_path", "path"), ("contents", "content"))),
        "edit_file_v2": ("edit", _edit(("path", "relativeWorkspacePath"), "old_string", "new_string")),
        "search_replace": ("edit", _edit(("file_path", "path"), "old_string", "new_string")),
        "ripgrep_raw_search": ("grep", lambda a: _kept(pattern=a.get("pattern"), path=a.get("path"), glob=a.get("glob"))),
        "rg": ("grep", lambda a: _kept(pattern=a.get("pattern"), path=a.get("path"), glob=a.get("glob"))),
        "grep_search": ("grep", lambda a: _kept(pattern=_first(a, "query", "pattern"), path=a.get("path"))),
        "glob_file_search": ("glob", lambda a: _kept(pattern=_first(a, "globPattern", "glob_pattern"),
                                                    path=_first(a, "targetDirectory", "target_directory"))),
        "list_dir": ("list", lambda a: _kept(path=_first(a, "target_directory", "targetDirectory", "path"))),
        "list_dir_v2": ("list", lambda a: _kept(path=_first(a, "targetDirectory", "target_directory", "path"))),
        "web_search": ("web_search", lambda a: _kept(query=_first(a, "searchTerm", "search_term", "query"))),
        "web_fetch": ("web_fetch", lambda a: _kept(url=a.get("url"))),
        # ``cursor-agent``'s own chats name their calls as its CLI does.
        "Shell": ("bash", lambda a: _command(a, "command")),
        "Read": ("read", _read(("path", "file_path"), "offset", None, "limit")),
        "Write": ("write", _write(("path", "file_path"), ("contents", "content"))),
        "StrReplace": ("edit", _edit(("path", "file_path"), "old_string", "new_string")),
        "Edit": ("edit", _edit(("path", "file_path"), "old_string", "new_string")),
        "Grep": ("grep", lambda a: _kept(pattern=a.get("pattern"), path=a.get("path"), glob=a.get("glob"))),
        "Glob": ("glob", lambda a: _kept(pattern=_first(a, "glob_pattern", "globPattern", "pattern"),
                                         path=_first(a, "target_directory", "targetDirectory", "path"))),
        "LS": ("list", lambda a: _kept(path=_first(a, "path", "target_directory"))),
    },
    HERMES: {
        "terminal": ("bash", lambda a: _command(a, "command")),
        "read_file": ("read", _read(("path",), "offset", None, "limit")),
        "write_file": ("write", _write(("path",), ("content",))),
        "patch": ("edit", _edit(("path",), "old_string", "new_string")),
        "web_search": ("web_search", lambda a: _kept(query=a.get("query"))),
        "todo": ("todo_write", lambda a: _todos(a.get("todos"))),
    },
    CODEX: {
        "exec_command": ("bash", lambda a: _command(a, "cmd", "command")),
        "shell": ("bash", lambda a: _command(a, "command")),
        "update_plan": ("todo_write", lambda a: {**(_todos(a.get("plan")) or {"todos": []}),
                                                 **_kept(title=a.get("explanation"))}),
        "view_image": ("read", lambda a: _kept(file_path=a.get("path"))),
    },
}

#: What a result the app wrote as JSON reads as: the first of these that is text.
_TEXT_KEYS = ("output", "markdown", "content", "contents", "diff", "result", "text", "error")


def _json(text: Any) -> Any:
    if not isinstance(text, str) or not text.lstrip().startswith(("{", "[")):
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _result_text(result: Optional[str]) -> Optional[str]:
    found = _json(result)
    if not isinstance(found, dict):
        return result
    for key in _TEXT_KEYS:
        value = found.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return result


def _named(agent: str, block: ToolBlock) -> Optional[tuple[str, Args]]:
    args = block.arguments if isinstance(block.arguments, dict) else {}
    if agent == CURSOR and block.name == "todo_write":
        todos = _cursor_todos(block)
        return ("todo_write", todos) if todos else None
    if agent == CURSOR and block.name.startswith("mcp-") and args.get("toolName"):
        server = str(args.get("serverIdentifier") or args.get("providerIdentifier") or "server")
        server = server.removeprefix("user-").removeprefix("cursor-")
        inner = args.get("args")
        return f"mcp__{server}__{args['toolName']}", inner if isinstance(inner, dict) else {"arguments": inner}
    if agent == HERMES and block.name == "search_files":
        return _search_files(args)
    if agent == HERMES and block.name == "web_extract":
        urls = args.get("urls") if isinstance(args.get("urls"), list) else []
        return ("web_fetch", {"url": str(urls[0])}) if len(urls) == 1 else None
    found = _SAME.get(agent, {}).get(block.name)
    if found is None:
        return None
    name, convert = found
    converted = convert(args)
    return (name, converted) if converted is not None else None


def name_tools(session: ExternalSession) -> ExternalSession:
    """Each call of ``session`` with an OpenProgram counterpart as that tool, in place."""
    if session.agent not in _SAME:
        return session
    for turn in session.turns:
        for block in turn.blocks:
            if not isinstance(block, ToolBlock):
                continue
            named = _named(session.agent, block)
            if named is not None:
                block.name, block.arguments = named
            block.result = _result_text(block.result)
    return session


def named_call(agent: str, name: str, arguments: Any, result: Optional[str] = None) -> tuple[str, Any, Optional[str]]:
    """One call of ``agent``'s as OpenProgram's own tool: its name, arguments and result."""
    block = ToolBlock(call_id="", name=name, arguments=arguments, result=result)
    named = _named(agent, block)
    if named is not None:
        block.name, block.arguments = named
    return block.name, block.arguments, _result_text(block.result)
