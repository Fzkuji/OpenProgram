"""Process-wide merge of every command source.

The registry reads the user and project command files itself. What a
project adds (its trusted command files, its trusted skills) is no part of the shared
table: :func:`list_all`, :func:`get` and :func:`resolve` take the folder of
the conversation's project and add it for that call. The sources above the
runtime push their commands in: plugins and skills register a sync with
:func:`register_source` (``extensions.lower_layers``) that :func:`reload`
runs, MCP servers call :func:`sync_mcp_prompts` with their clients when one
connects, and a Program adds a shared built-in with
:func:`register_shared_builtin` (the Goal tool's ``/goal``). Each of them
calls :func:`register_external` or :func:`register_builtin`; the registry
never imports them.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import Any, Optional

from openprogram.host import runtime_facts
from openprogram.host._platform.language import tr

from .frontmatter import ParsedCommand
from .loader import LoadedCommand, load_project, load_user
import logging

_log = logging.getLogger(__name__)


# Source priority (low → high). Later entries override earlier on
# name collisions; aliases follow the same rule.
SOURCE_ORDER: list[str] = ["builtin", "plugin", "mcp", "skill", "user", "project"]


#: What the built-in commands do, for a client in Chinese. The key is the command's name.
_DESCRIPTIONS_ZH = {
    "commit-message": "根据当前的 Git 差异生成提交说明",
    "terminal-setup": "设置此终端，使 Shift+Enter 换行",
    "review": "审查当前代码更改中的问题、回归、安全隐患与缺失测试",
    "security-review": "审查当前更改中的安全漏洞",
    "commit-push-pr": "提交并推送当前更改，然后创建拉取请求",
    "translate": "把 Word、PowerPoint、Excel 或 PDF 文件翻译成另一种语言，保存为新文件",
    "usage": "显示最近几天的 token 用量和费用",
    "references": "列出、添加或移除 @名称 所指的文件夹",
    "hooks": "列出事件发生时运行的命令，打开、关闭、移除或预检 Hook",
    "permissions": "检查并说明各权限层级如何判定一次工具调用",
    "vim": "打开或关闭输入框的 Vim 键位",
    "simple-view": "用平常的话说明每一步，不显示分支、差异、工具细节和终端",
    "hide-personal": "在屏幕上遮住你的姓名、邮箱地址、账号标签和电脑名称",
    "keybindings": "查看或更改快捷键",
    "goal": "以当前对话的上下文运行 Goal 工作流，或查看、清除它的状态",
    "persistent": "启动持久 Goal：它自行工作、休息和继续，直到截止时间（不指定时为 24 小时）",
    "import": "导入这台电脑上其他 Agent 的设置，或撤销一次导入",
    "pull-requests": "列出此仓库打开的拉取请求，显示其中一个，或开关对失败检查的自动修复",
    "research": "深度研究一个问题：先给出需要确认的计划，再给出带编号来源的报告",
    "deep-research": "深度研究一个问题：先给出需要确认的计划，再给出带编号来源的报告",
    "routine": "把这个对话的工作保存为 routine，或列出、运行、定时和分享 routine",
    "knowledge": "列出、搜索、添加和更新知识库，或选择此对话使用的知识库",
}


@dataclass
class CommandSpec:
    """One concrete, resolved command entry — what the dispatcher and
    the UI see. ``raw`` is the parsed frontmatter / body; ``source``
    plus ``source_label`` keep provenance visible."""
    name: str
    source: str
    source_label: str
    path: str = ""                       # file path if any; "" for in-memory
    raw: Optional[ParsedCommand] = None
    plugin_name: str = ""                # set when source == "plugin"
    builtin_handler: Any = None          # callable for source == "builtin"

    @property
    def description(self) -> str:
        return self.raw.description if self.raw else ""

    @property
    def hidden(self) -> bool:
        return bool(self.raw.hidden) if self.raw else False

    @property
    def user_invocable(self) -> bool:
        return bool(self.raw.user_invocable) if self.raw else True

    def to_view(self) -> dict[str, Any]:
        r = self.raw
        return {
            "name": self.name,
            "source": self.source,
            "source_label": self.source_label,
            "plugin": self.plugin_name,
            "path": self.path,
            "description": self.description if self.source != "builtin" else tr(
                self.description, _DESCRIPTIONS_ZH.get(self.name) or self.description),
            "when_to_use": (r.when_to_use if r else ""),
            "argument_hint": (r.argument_hint if r else ""),
            "arguments": (r.arguments if r else []),
            "type": (r.type if r else "prompt"),
            "context": (r.context if r else "inline"),
            "agent": (r.agent if r else "general-purpose"),
            "model": (r.model if r else "inherit"),
            "effort": (r.effort if r else "inherit"),
            "allowed_tools": (r.allowed_tools if r else []),
            "paths": (r.paths if r else []),
            "requires": (r.requires if r else {}),
            "version": (r.version if r else ""),
            "hidden": (r.hidden if r else False),
            "user_invocable": (r.user_invocable if r else True),
            "aliases": (r.aliases if r else []),
        }


# ---------------------------------------------------------------------------
# Internal state — single registry per process
# ---------------------------------------------------------------------------

_lock = RLock()
# Per-source bucket; each bucket holds ``{name: CommandSpec}``.
_buckets: dict[str, dict[str, CommandSpec]] = {s: {} for s in SOURCE_ORDER}
# Aliases — separate index, same override rules. value is the spec name.
_aliases: dict[str, dict[str, str]] = {s: {} for s in SOURCE_ORDER}
# True once a reload has populated the file-backed layers.
_loaded = False
# What re-snapshots a pushed source's bucket on ``reload``, by source.
_source_syncs: dict[str, Any] = {}
# What a pushed source adds for one project: ``folder -> [CommandSpec]``.
_project_sources: dict[str, Any] = {}
# Built-ins with callable handlers that every host shares, by name:
# ``(handler, description, argument_hint)``.
_shared_builtins: dict[str, tuple[Any, str, str]] = {}


def register_source(source: str, sync: Any, *, for_project: Any = None) -> None:
    """Make ``sync()`` re-snapshot the ``source`` bucket on every
    :func:`reload` (plugins, skills). The last one registered wins.
    A source with ``for_project`` is one whose files a person can change at
    any time: it is snapshot again on every read (its ``sync`` reads a file
    only when that changed), and ``for_project(folder)`` gives the specs one
    project adds to it."""
    if source not in SOURCE_ORDER:
        raise ValueError(f"unknown source: {source!r}")
    _source_syncs[source] = sync
    if for_project is not None:
        _project_sources[source] = for_project


def _resync(source: str) -> None:
    kept = _buckets.get(source, {}), _aliases.get(source, {})
    _buckets[source], _aliases[source] = {}, {}
    try:
        _source_syncs[source]()
    except Exception:
        _buckets[source], _aliases[source] = kept
        _log.warning("command source %s not synced", source, exc_info=True)


def _of_project(spec: CommandSpec, project: Any) -> bool:
    """Whether a prompt of an MCP server is for the conversations of the project in folder ``project``."""
    limited = (spec.raw.extras or {}).get("_mcp_projects") if spec.raw else None
    if not limited:
        return True
    if project is None:
        return False
    from openprogram.state.store.project import project_store

    folder = Path(project).resolve()
    known = (project_store.get_project(ident) for ident in limited)
    return any(entry is not None and entry.path and Path(entry.path).expanduser().resolve() == folder for entry in known)


def _with_project(project: Any) -> tuple[dict[str, dict[str, CommandSpec]], dict[str, dict[str, str]]]:
    """The buckets and aliases of every source, with what ``project`` adds."""
    _ensure_loaded()
    with _lock:
        for source in _project_sources:
            _resync(source)
        buckets = {source: dict(_buckets.get(source, {})) for source in SOURCE_ORDER}
        aliases = {source: dict(_aliases.get(source, {})) for source in SOURCE_ORDER}
    buckets["mcp"] = {name: spec for name, spec in buckets["mcp"].items() if _of_project(spec, project)}
    if project is None:
        return buckets, aliases
    added = [_file_spec(item) for item in load_project(Path(project))]
    for source, provide in list(_project_sources.items()):
        try:
            added += provide(project)
        except Exception:
            _log.warning("project commands of %s not read", source, exc_info=True)
    for spec in added:
        _put(spec, buckets, aliases)
    return buckets, aliases


def register_shared_builtin(
    name: str, *, handler: Any, description: str = "", argument_hint: str = "",
) -> None:
    """Offer a built-in with a callable handler to every host; it is
    registered by :func:`register_shared_builtins`."""
    _shared_builtins[name] = (handler, description, argument_hint)


def _put(spec: CommandSpec, buckets: Any = None, aliases: Any = None) -> None:
    bucket = (_buckets if buckets is None else buckets).setdefault(spec.source, {})
    bucket[spec.name] = spec
    if spec.raw and spec.raw.aliases:
        ab = (_aliases if aliases is None else aliases).setdefault(spec.source, {})
        for alias in spec.raw.aliases:
            if alias and alias != spec.name:
                ab[alias] = spec.name


def register_builtin(
    name: str, *,
    handler: Any,
    description: str = "",
    argument_hint: str = "",
    aliases: Optional[list[str]] = None,
) -> None:
    """Register a built-in (type: local) command from host code.

    Built-ins skip frontmatter — they're invoked via ``handler``.
    ``handler`` is either a callable the dispatcher's caller invokes
    with ``(session_ctx, raw_args)`` (returning a
    ``LocalCommandResult``-shaped dict, or None for no-op), or an
    opaque marker (e.g. the action name string) that the host UI maps
    to its own local implementation — the TUI does the latter.
    """
    raw = ParsedCommand(
        name=name,
        aliases=list(aliases or []),
        description=description,
        argument_hint=argument_hint,
        type="local",
    )
    spec = CommandSpec(
        name=name, source="builtin", source_label="(builtin)",
        raw=raw, builtin_handler=handler,
    )
    with _lock:
        _put(spec)


def register_external(
    name: str, *,
    source: str,
    raw: ParsedCommand,
    source_label: str = "",
    path: str = "",
    plugin_name: str = "",
) -> None:
    """Hook for adapters (plugins / mcp / skill) to inject commands
    without going through the file scanner."""
    if source not in SOURCE_ORDER:
        raise ValueError(f"unknown source: {source!r}")
    spec = CommandSpec(
        name=name, source=source,
        source_label=source_label or f"({source})",
        raw=raw, path=path, plugin_name=plugin_name,
    )
    with _lock:
        _put(spec)


def _file_spec(item: LoadedCommand) -> CommandSpec:
    return CommandSpec(name=item.spec.name, source=item.source, source_label=item.source_label,
                       path=item.path, raw=item.spec)


def reload() -> None:
    """Re-scan the user's command files and re-ingest the pushed
    sources. Built-ins stay put — host code registers them at
    startup and they don't need re-scanning.

    Other source layers (mcp, skill) get their own reload triggers
    elsewhere; this function does not touch their buckets."""
    global _loaded
    with _lock:
        # Wipe file-backed + sync adapter layers. The MCP bucket has
        # its own async lifecycle (servers connect/disconnect) so it
        # is refreshed via ``sync_mcp_prompts()`` instead.
        for s in ("user", "plugin", "skill"):
            _buckets[s] = {}
            _aliases[s] = {}

    for item in load_user():
        _put(_file_spec(item))

    # The pushed sources (plugins, skills) register when the extensions
    # load, which the Programs do.
    runtime_facts.load_programs()
    # Sources are best-effort: a broken upstream shouldn't poison
    # the rest of the registry.
    for source, sync in list(_source_syncs.items()):
        try:
            sync()
        except Exception:
            # Sources are optional; the rest of the registry still loads.
            _log.warning("command source %s not synced", source, exc_info=True)

    register_shared_builtins()

    _loaded = True


def builtin_names() -> set[str]:
    """The names and aliases of the built-ins registered so far, in lower case; nothing is loaded for it."""
    with _lock:
        return {name.casefold() for name in (*_buckets["builtin"], *_aliases["builtin"], *_shared_builtins)}


def register_shared_builtins() -> None:
    """Package-owned builtins with CALLABLE handlers, usable by every
    host (web chat handler, invoke API). Idempotent. A host that
    shadowed one of these names with its own non-callable marker
    handler (the Rich REPL's ``register_repl_builtins``) keeps its
    shadow — that host maps the marker to a richer local action, and
    ``reload()`` running after it must not steal the name back."""
    with _lock:
        existing_commit = _buckets.get("builtin", {}).get("commit-message")
    if existing_commit is None:
        from .commit_message import commit_message_builtin_handler

        register_builtin(
            "commit-message",
            handler=commit_message_builtin_handler,
            description="generate a commit message from the current Git diff",
        )

    from .directory_references import references_builtin_handler
    from .hooks import hooks_builtin_handler
    from .interface_view import hide_personal_builtin_handler, simple_view_builtin_handler
    from .keybindings import keybindings_builtin_handler
    from .permissions import permissions_builtin_handler
    from .terminal_setup import terminal_setup_handler
    from .usage_report import usage_builtin_handler
    from .vim_mode import vim_builtin_handler
    from .workflow_prompts import commit_push_pr_handler, review_handler, security_review_handler, translate_handler

    for name, handler, description, hint in (
        ("terminal-setup", terminal_setup_handler,
         "set up this terminal so Shift+Enter adds a new line", "[apply] [TERMINAL]"),
        ("review", review_handler,
         "review code changes for correctness, regressions, security, and missing tests",
         "[target|branch|staged]"),
        ("security-review", security_review_handler,
         "review the current changes for security vulnerabilities", "[focus]"),
        ("commit-push-pr", commit_push_pr_handler,
         "commit the current changes, push them and open a pull request", "[notes]"),
        ("translate", translate_handler,
         "translate a Word, PowerPoint, Excel or PDF file into another language, as a new file", "[FILE] [LANGUAGE]"),

        ("usage", usage_builtin_handler,
         "report token use and cost over the last days", "[DAYS]"),
        ("references", references_builtin_handler,
         "list, add or remove the folders @name mentions refer to",
         "[add NAME FOLDER [--writable] | remove NAME | refresh NAME]"),
        ("hooks", hooks_builtin_handler,
         "list the commands that run at an event, switch one on or off, remove it, or dry-run test matching hooks",
         "[on N | off N | remove N | test <event> [tool] [args_json] [--execute]]"),
        ("permissions", permissions_builtin_handler,
         "inspect and explain how permission layers decide a tool call",
         "explain <tool> [args_json] [--mode MODE]"),
        ("vim", vim_builtin_handler,
         "turn Vim keybindings for the message input on or off", "[on|off]"),
        ("simple-view", simple_view_builtin_handler,
         "tell steps in ordinary words and leave out branches, diffs, tool details and terminals", "[on|off]"),
        ("hide-personal", hide_personal_builtin_handler,
         "cover your name, e-mail addresses, account labels and computer names on screen", "[on|off]"),
        ("keybindings", keybindings_builtin_handler,
         "show or change keyboard shortcuts",
         "[set ACTION KEYS | add ACTION KEYS | remove ACTION | reset ACTION|all]"),
    ):
        with _lock:
            existing = _buckets.get("builtin", {}).get(name)
        if existing is None:
            register_builtin(name, handler=handler, description=description,
                             argument_hint=hint)

    # The Programs' shared built-ins (``/goal``) register when they load.
    runtime_facts.load_programs()
    for name, (handler, description, argument_hint) in list(_shared_builtins.items()):
        with _lock:
            existing = _buckets.get("builtin", {}).get(name)
        if existing is not None and not callable(existing.builtin_handler):
            continue
        register_builtin(name, handler=handler, description=description,
                         argument_hint=argument_hint)


async def sync_mcp_prompts(clients: Any) -> None:
    """Re-snapshot MCP prompts from ``clients``, the connected MCP
    servers. Runs in an event loop so it can await
    ``client.list_prompts()`` against live sessions. Called from the
    MCP registry after a server reaches ready state. A server in standby
    is not started for it: its prompts are known from its last run."""
    with _lock:
        _buckets["mcp"] = {}
        _aliases["mcp"] = {}

    for client in list(clients or ()):
        standby = bool(getattr(client, "standby", False))
        if not standby and not getattr(client, "is_ready", False):
            continue
        server_name = client.config.name
        try:
            prompts = client.prompts if standby else await client.list_prompts()
        except Exception:
            prompts = []
        for p in prompts or []:
            if not isinstance(p, dict):
                continue
            remote_name = str(p.get("name") or "").strip()
            if not remote_name:
                continue
            cmd_name = f"{server_name}:{remote_name}"
            args_decl: list[dict[str, Any]] = []
            for arg in (p.get("arguments") or []):
                if not isinstance(arg, dict):
                    continue
                n = str(arg.get("name") or "").strip()
                if not n or n.isdigit():
                    continue
                args_decl.append({
                    "name": n,
                    "description": str(arg.get("description") or ""),
                    "required": bool(arg.get("required", False)),
                })
            raw = ParsedCommand(
                name=cmd_name,
                description=str(p.get("description") or ""),
                arguments=args_decl,
                extras={
                    "_mcp_server": server_name,
                    "_mcp_prompt": remote_name,
                    "_mcp_projects": list(getattr(client.config, "projects", None) or ()),
                },
            )
            register_external(
                cmd_name, source="mcp",
                source_label=f"(mcp:{server_name})",
                raw=raw,
            )


def _ensure_loaded() -> None:
    if not _loaded:
        reload()


def list_all(*, include_hidden: bool = False, project: Any = None) -> list[CommandSpec]:
    """Flatten every source bucket into one list, with override
    semantics applied; ``project`` is the folder of the conversation's
    project. The first occurrence in iteration order wins,
    so we walk ``SOURCE_ORDER`` from highest priority back to lowest
    and skip names already seen."""
    buckets, _names = _with_project(project)
    seen: set[str] = set()
    out: list[CommandSpec] = []
    for source in reversed(SOURCE_ORDER):
        for name, spec in buckets[source].items():
            if name in seen:
                continue
            if spec.hidden and not include_hidden:
                continue
            seen.add(name)
            out.append(spec)
    out.sort(key=lambda s: (SOURCE_ORDER.index(s.source), s.name))
    return out


def _find(name: str, sources: list[str], buckets: Any, aliases: Any) -> Optional[CommandSpec]:
    for source in sources:
        bucket = buckets.get(source, {})
        if name in bucket:
            return bucket[name]
        target = aliases.get(source, {}).get(name)
        if target in bucket:
            return bucket[target]
    return None


def get(name: str, *, project: Any = None) -> Optional[CommandSpec]:
    """Resolve a literal name (no alias / no namespace prefix)."""
    return _find(name, SOURCE_ORDER[::-1], *_with_project(project))


def resolve(text: str, *, project: Any = None) -> Optional[CommandSpec]:
    """Resolve a user-typed command string. Accepts:

      * ``name`` — bare name; pick the winner per the override table
      * ``(source)name`` or ``(source:sub)name`` — pin to a specific
        source. Examples: ``(user)review``, ``(plugin)foo``,
        ``(mcp:linear)create_issue``.

    ``project`` is the folder of the conversation's project.
    """
    s = (text or "").strip()
    if not s:
        return None
    if s.startswith("/"):
        s = s[1:]
    if s.startswith("("):
        end = s.find(")")
        if end > 1:
            source = s[1:end].split(":", 1)[0]
            return _find(s[end + 1:], [source], *_with_project(project))
    return get(s, project=project)


def clear_all() -> None:
    """Test helper. Wipes every bucket so the next ``reload`` starts
    from a known state."""
    global _loaded
    with _lock:
        for s in SOURCE_ORDER:
            _buckets[s] = {}
            _aliases[s] = {}
        _loaded = False
