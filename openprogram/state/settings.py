"""Single source of truth for user-editable settings.

Every surface that views or edits settings — the ``setup`` CLI sections,
the ``openprogram ports`` command, the TUI settings screen, the web pages
— renders from the one ``SETTINGS`` list here and writes through
``set_setting`` instead of poking the config dict directly. Adding a
setting = one ``SettingSpec``, and it shows up everywhere.

Modelled on openclaw's ``parseConfigPath`` / ``setConfigValueAtPath``
(dot-path access with a prototype-pollution blocklist) and opencode's
typed config service. Per-setting ``apply`` says whether a change takes
effect immediately (``"live"``) or only on the next worker/web start
(``"next_start"``), so the editor can tell the user the truth instead of
implying everything is instant.

A value only a layer above state can judge (a bind host, the outbound URL
policy, a replay recording) is checked through the rules that layer
registers in ``state.setting_rules``; the Providers status rows come from
``state.model_facts``.

See ``docs/design/cli/redesign.md``.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Optional

from openprogram.state.user import config as user_config, preferences
from openprogram.state.sandbox import settings as sandbox_settings
from openprogram.state.facts import setting_rules
from openprogram.state.facts import model as model_facts

_log = logging.getLogger(__name__)

# openclaw's isBlockedObjectKey — never let a dot-path write reach these.
_BLOCKED_KEYS = frozenset({"__proto__", "constructor", "prototype"})

APPLY_LIVE = "live"
APPLY_NEXT_START = "next_start"

@dataclass(frozen=True)
class SettingSpec:
    key: str                              # stable id, e.g. "ui.web_port"
    path: tuple[str, ...]                 # dot-path into config.json
    group: str                            # "Ports" | "Memory" | ...
    label: str
    widget: str                           # "number" | "toggle" | "enum"
    apply: str                            # APPLY_LIVE | APPLY_NEXT_START
    default: Any = None
    choices: Optional[Callable[[], list[str]]] = None   # enum options, lazy
    validate: Optional[Callable[[Any], Optional[str]]] = None  # -> error|None
    choice_labels: Optional[dict[str, tuple[str, str]]] = None  # value -> (en, zh) label
    help: str = ""
    # The label and help in Chinese, for the web page in Chinese; the English shows where they are empty.
    label_zh: str = ""
    help_zh: str = ""
    secret: bool = False
    minimum: int | None = None
    # The default read from the stored config, for one that depends on another setting.
    default_from: Optional[Callable[[dict], Any]] = None


# validators / choice providers


def _validate_port(v: Any) -> Optional[str]:
    try:
        p = int(v)
    except (TypeError, ValueError):
        return "must be a whole number"
    if not 1 <= p <= 65535:
        return "must be in 1–65535"
    return None


def _validate_mcp_exposed_tools(value: Any) -> Optional[str]:
    if not isinstance(value, list) or not all(
        isinstance(name, str) for name in value
    ):
        return "must be a JSON list of tool-name strings"
    return None


def _validate_fallback_models(value: Any) -> Optional[str]:
    if not isinstance(value, list) or not all(
        isinstance(spec, str) and spec.count("/") >= 1 and spec.split("/", 1)[0] and spec.split("/", 1)[1]
        for spec in value
    ):
        return 'must be a JSON list of "provider/model" strings'
    return None


def _validate_otlp_endpoint(v: Any) -> Optional[str]:
    if not isinstance(v, str):
        return "must be an http:// or https:// address"
    text = v.strip()
    if text and not re.fullmatch(r"https?://[^\s/?#]+(/[^\s?#]*)?", text):
        return "must be an http:// or https:// address"
    return None


def _validate_otlp_headers(v: Any) -> Optional[str]:
    if not isinstance(v, dict) or not all(
        isinstance(k, str) and k.strip() and isinstance(val, str) for k, val in v.items()
    ):
        return 'must be a JSON object of header names to strings'
    return None


def _search_choices() -> list[str]:
    """``auto`` + every registered web_search provider. Best-effort: with
    no Programs loaded, or a failing provider, it degrades to just ``auto``
    rather than breaking the whole settings read."""
    try:
        from openprogram.state.facts.program import web_search_provider_names
        return ["auto"] + [n for n in web_search_provider_names() if n]
    except Exception:
        return ["auto"]


def _output_styles() -> list[str]:
    """Every discovered output style, ``default`` first. Best-effort: a
    broken discovery degrades to just ``default``."""
    try:
        from openprogram.state.user.output_style import DEFAULT_STYLE, list_styles
        names = sorted(n for n in list_styles() if n != DEFAULT_STYLE)
        return [DEFAULT_STYLE] + names
    except Exception:
        return ["default"]


def _update_channels() -> list[str]:
    """The channel names ``update.channel`` may take."""
    from openprogram.state.user.update_channels import CHANNELS
    return sorted(CHANNELS)


def _coerce(widget: str, value: Any) -> Any:
    if widget == "number":
        if isinstance(value, bool):
            raise ValueError("boolean is not a whole number")
        if isinstance(value, float) and not value.is_integer():
            raise ValueError("fractional value is not a whole number")
        if isinstance(value, str):
            stripped = value.strip()
            if not re.fullmatch(r"[+-]?\d+", stripped):
                raise ValueError("value is not a whole number")
            value = stripped
        return int(value)
    if widget == "toggle":
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if widget == "json":
        import json
        return json.loads(value) if isinstance(value, str) else value
    return str(value)


def _validate_model_ref(v: Any) -> Optional[str]:
    if not isinstance(v, str) or (v and ("/" not in v or v.startswith("/") or v.endswith("/"))):
        return "must be empty or provider/model"
    return None


def _validate_auto_compact_percent(v: Any) -> Optional[str]:
    if not isinstance(v, int) or not 50 <= v <= 95:
        return "must be a whole number from 50 to 95"
    return None


#: Where automatic compaction runs at the latest, in tokens, on a window whose
#: share is more. Claude Code starts near 400,000 on a one-million window,
#: OpenCode at 367,200.
AUTO_COMPACT_TOKEN_LIMIT = 400_000
#: A compaction can leave some 85,000 tokens on a long window, so a lower limit
#: would compact over and over; Claude Code's least is the same.
AUTO_COMPACT_TOKEN_LIMIT_MIN = 100_000


def _validate_auto_compact_token_limit(v: Any) -> Optional[str]:
    if type(v) is not int or (v != 0 and v < AUTO_COMPACT_TOKEN_LIMIT_MIN):
        return f"must be 0 (no limit) or a whole number from {AUTO_COMPACT_TOKEN_LIMIT_MIN}"
    return None


def _default_auto_compact_token_limit(cfg: dict) -> int:
    """No limit beside a compaction share the user set: theirs alone holds."""
    try:
        own = _coerce("number", _get_at(cfg, ("context", "auto_compact_percent"), None))
    except (TypeError, ValueError):
        return AUTO_COMPACT_TOKEN_LIMIT
    return AUTO_COMPACT_TOKEN_LIMIT if _validate_auto_compact_percent(own) else 0


def _validate_limit(v: Any) -> Optional[str]:
    """A collaboration budget: any whole number ≥ 0, where 0 = no limit."""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return "must be a whole number (0 = no limit)"
    if n < 0:
        return "must be 0 (no limit) or a positive whole number"
    return None


def _validate_nonnegative_number(v: Any) -> Optional[str]:
    """A spend limit: any number >= 0, where 0 = no limit."""
    if isinstance(v, bool):
        return "must be a number (0 = no limit)"
    try:
        n = float(v)
    except (TypeError, ValueError):
        return "must be a number (0 = no limit)"
    if n != n or n < 0 or n == float("inf"):
        return "must be 0 (no limit) or a positive number"
    return None


def _validate_positive_optional(v: Any) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
        return "must be empty (inherit/unlimited) or a positive whole number"
    return None


def _validate_positive_decimal_optional(v: Any) -> Optional[str]:
    if v is None:
        return None
    if not isinstance(v, str):
        return "must be a decimal string"
    try:
        value = Decimal(v)
    except InvalidOperation:
        return "must be a decimal string"
    if not value.is_finite() or value <= 0 or value.as_tuple().exponent < -6:
        return "must be positive with at most 6 decimal places"
    return None


def _validate_memory_writer_trigger(v: Any) -> Optional[str]:
    if v not in {8_000, 16_000, 32_000}:
        return "must be one of 8000, 16000, 32000"
    return None


def _validate_memory_idle_minutes(v: Any) -> Optional[str]:
    if isinstance(v, bool) or not isinstance(v, int) or not 5 <= v <= 10_080:
        return "must be a whole number of minutes from 5 to 10080 (7 days)"
    return None


def _validate_memory_daily_tokens(v: Any) -> Optional[str]:
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 1_000_000_000:
        return "must be a whole number from 0 (no cap) to 1000000000"
    return None


def _validate_memory_top_k(v: Any) -> Optional[str]:
    if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 10:
        return "must be a whole number in 1–10"
    return None


def _validate_memory_recent_limit(v: Any) -> Optional[str]:
    if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 500:
        return "must be a whole number in 1–500"
    return None


def _validate_hooks(v: Any) -> Optional[str]:
    if not isinstance(v, dict):
        return 'must be a JSON object: {"<event>": [{"command": "...", "timeout": 60}]}'
    for event, entries in v.items():
        if not isinstance(entries, list):
            return f"{event}: must map to a list of entries"
        for e in entries:
            needs = {"http": "url", "prompt": "prompt"}.get(e.get("type"), "command") if isinstance(e, dict) else "command"
            if not isinstance(e, dict) or not isinstance(e.get(needs), str) or not e[needs].strip():
                return f'{event}: each entry needs a non-empty "{needs}" string'
            if (m := e.get("matcher")) is not None:
                try:
                    re.compile(m if m != "*" else "")
                except (re.error, TypeError):
                    return f'{event}: matcher must name tools ("Bash|Edit") or be a regular expression'
            if e.get("if") is not None and not isinstance(e["if"], str):
                return f'{event}: if must be a permission rule such as "Bash(git *)"'
            if e.get("enabled") is not None and not isinstance(e["enabled"], bool):
                return f"{event}: enabled must be true or false"
            if e.get("cwd") is not None and not isinstance(e["cwd"], str):
                return f"{event}: cwd must be a folder"
            if e.get("shell") is not None and e.get("shell") not in ("bash", "powershell"):
                return f'{event}: shell must be "bash" or "powershell"'
            a = e.get("args")
            if a is not None and not (isinstance(a, list) and all(isinstance(x, str) for x in a)):
                return f"{event}: args must be a list of strings"
            t = e.get("timeout")
            if t is not None and (not isinstance(t, int) or isinstance(t, bool)
                                  or t <= 0):
                return f"{event}: timeout must be a positive whole number of seconds"
    return None


# the registry

SETTINGS: list[SettingSpec] = [
    SettingSpec(
        key="execution.prevent_idle_sleep", path=("execution", "prevent_idle_sleep"),
        group="Execution", label="Prevent idle system sleep", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="Prevent idle system sleep during active agent execution. Disabled by default. "
             "Read at the next execution; the display may still sleep. Linux needs systemd-inhibit, "
             "and a suspend you ask for waits for the execution there.",
    ),
    SettingSpec(
        key="execution.instant_steer", path=("execution", "instant_steer"),
        group="Execution", label="Steer interrupts the current response", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="On by default. A message sent while the agent is replying stops the response being "
             "generated (text, reasoning or a tool call still being written) and continues with your "
             "message. Tools that already started still finish first. Off: the message waits until the "
             "current response ends.",
    ),
    SettingSpec(
        key="execution.code_change_policy", path=("execution", "code_change_policy"),
        group="Execution", label="Function code after restart", widget="enum",
        apply=APPLY_LIVE, default="keep_original", choices=lambda: ["keep_original", "use_latest"],
        help="Durable functions keep their original code by default. use_latest resumes with current code "
             "and saved step results. Incompatible progress requires explicit recovery. "
             "An individual Continue command can override this choice.",
    ),
    SettingSpec(
        key="execution.auto_resume_window_seconds", path=("execution", "auto_resume_window_seconds"),
        group="Execution", label="Automatic restart window (seconds)", widget="number",
        apply=APPLY_LIVE, default=-1, minimum=-1,
        validate=lambda v: None if type(v) is int and v >= -1 else "must be -1 or a nonnegative whole number",
        help="Automatically continue restart-owned checkpoints after interruption. "
             "Default: -1 (no time limit). Zero disables automatic restart; positive values set a deadline in seconds. Existing deadlines never extend; "
             "user pauses, cancellation and unconfirmed external operations require explicit recovery.",
    ),
    SettingSpec(
        key="execution.native_delete", path=("execution", "native_delete"),
        group="Execution", label="Delete without the trash", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="Off by default: files the agent deletes (rm, rmdir, unlink, find -delete, git clean, "
             "and Python and Node delete calls) move to a trash that `openprogram trash restore` "
             "brings back, on this computer, in Docker containers and on SSH hosts. On: commands "
             "started from then on delete for good. The sandbox and permission rules are unchanged.",
    ),
    SettingSpec(
        key="execution.file_snapshots", path=("execution", "file_snapshots"),
        group="Execution", label="Record files around commands", widget="enum",
        apply=APPLY_LIVE, default="snapshots", choices=lambda: ["snapshots", "compare", "scan"],
        choice_labels={"snapshots": ("Snapshots of the project", "项目快照"),
                       "compare": ("Both, and log differences", "两种都做并记录差异"),
                       "scan": ("Scan for small files", "扫描小文件")},
        help="How the files a command, a tool of an MCP server or a plugin, or an outside agent such as Claude Code "
             "deletes or overwrites are kept for Rewind. snapshots: a copy of the project folder before and after each command or turn, for 30 days. "
             "scan: only files up to 512 KB, 64 for each command or turn. compare: both, and what only the scan found is written to the log.",
        label_zh="记录命令前后的文件",
        help_zh="命令、MCP 服务器或插件的工具、外部智能体（例如 Claude Code）删除或覆盖的文件怎样保存，供回退使用。"
                "snapshots：每条命令或每一轮前后各保存一份项目文件夹的快照，保留 30 天。"
                "scan：只保存 512 KB 以内的文件，每条命令或每一轮最多 64 个。compare：两种都做，只有扫描发现的改动写入日志。",
    ),
    SettingSpec(
        key="execution.trash_retention_days", path=("execution", "trash_retention_days"),
        group="Execution", label="Keep deleted files (days)", widget="number",
        apply=APPLY_LIVE, default=30, minimum=0,
        validate=lambda v: None if type(v) is int and v >= 0 else "must be 0 (keep) or a positive whole number",
        help="A run's deleted files are removed from the trash this many days after its last "
             "deletion. Default 30; 0 keeps them until the size limit applies.",
    ),
    SettingSpec(
        key="execution.trash_max_mb", path=("execution", "trash_max_mb"),
        group="Execution", label="Trash size limit (MB)", widget="number",
        apply=APPLY_LIVE, default=5120, minimum=0,
        validate=lambda v: None if type(v) is int and v >= 0 else "must be 0 (no limit) or a positive whole number",
        help="When the trash on this computer holds more than this, the oldest runs' deleted "
             "files go first. Default 5120 (5 GB); 0 means no limit.",
    ),
    SettingSpec(
        key="ui.web_port", path=("ui", "web_port"), group="Ports",
        minimum=1,
        label="Frontend port", widget="number",
        apply=APPLY_NEXT_START, default=preferences.DEFAULT_WEB_PORT,
        validate=_validate_port,
        help="The port the web UI itself is served on — the address you open "
             "in the browser. Must differ from the backend port.",
        label_zh="前端端口",
        help_zh="网页界面本身使用的端口，也就是在浏览器里打开的地址。必须和后端端口不同。",
    ),
    SettingSpec(
        key="ui.open_browser", path=("ui", "open_browser"), group="Ports",
        label="Auto-open browser", widget="toggle",
        apply=APPLY_NEXT_START, default=True,
        help="When you run `openprogram web`, also pop open a browser window "
             "pointed at the UI. Turn off to start the server only and open "
             "the address yourself (e.g. on a headless server).",
        label_zh="自动打开浏览器",
        help_zh="运行 `openprogram web` 时，同时打开一个指向界面的浏览器窗口。关闭后只启动服务器，地址自己打开（比如在没有显示器的服务器上）。",
    ),
    SettingSpec(
        key="web.host", path=("web", "host"), group="Ports",
        label="Bind address", widget="text",
        apply=APPLY_NEXT_START, default="127.0.0.1",
        validate=setting_rules.validator("web.host"),
        help="Network interface the server listens on. The default only "
             "accepts connections from this machine. Setting 0.0.0.0 exposes "
             "the authenticated UI to other interfaces and requires at least "
             "one exact web.allowed_origins entry. Prefer HTTPS through a "
             "same-host reverse proxy for any untrusted network.",
        label_zh="监听地址",
        help_zh="服务器监听的网络接口。默认只接受本机连接。设为 0.0.0.0 会把需要登录的界面开放给其他网络接口，并且至少要填一个精确的 web.allowed_origins。不可信的网络上，优先通过同机的反向代理走 HTTPS。",
    ),
    SettingSpec(
        key="web.allowed_origins", path=("web", "allowed_origins"),
        group="Ports", label="Allowed browser origins", widget="json",
        apply=APPLY_NEXT_START, default=[],
        validate=setting_rules.validator("web.allowed_origins"),
        help="Exact browser Origins allowed to address this OpenProgram "
             "instance. Each value is scheme://host[:port], such as "
             "https://agent.example.com. This is a request-Origin and Host "
             "allowlist, not a CORS list for cross-origin frontends.",
        label_zh="允许的浏览器来源",
        help_zh="允许访问这个 OpenProgram 的浏览器 Origin，需精确匹配。每项写成 scheme://host[:port]，如 https://agent.example.com。这是请求 Origin 和 Host 的允许名单，不是给跨域前端用的 CORS 列表。",
    ),
    SettingSpec(
        key="web.anywhere", path=("web", "anywhere"), group="Ports",
        label="Open from anywhere", widget="toggle",
        apply=APPLY_NEXT_START, default=False,
        help="Publish this OpenProgram at a public https://<name>.ts.net "
             "address through the Tailscale built into OpenProgram, so "
             "other devices reach it from any network with no app. Every "
             "device still pairs with a one-time code. Settings → Devices "
             "switches it at once; set here, it applies on the next "
             "start.",
        label_zh="随处访问",
        help_zh="通过 OpenProgram 内置的 Tailscale，把这个 OpenProgram 发布到公开的 https://<name>.ts.net 地址，其他设备在任何网络下都能访问，不用装 App。每台设备仍要用一次性验证码配对。在 设置 → 设备 里切换立即生效；在这里设置，下次启动时生效。",
    ),
    SettingSpec(
        key="mesh.discoverable", path=("mesh", "discoverable"), group="Ports",
        label="Always findable on the local network", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="When on, other computers running OpenProgram on the same network always find this one to pair "
             "with. Off by default: this computer announces itself only while a computer is paired with it, "
             "or for a few minutes after you look for computers or begin pairing on it.",
        label_zh="在局域网内始终可被发现",
        help_zh="打开后，同一网络中运行 OpenProgram 的其他电脑始终能找到这台电脑并与它配对。默认关闭："
                "只有已配对电脑时，或在这台电脑上查找电脑、开始配对后的几分钟内，它才会在网络上声明自己。",
    ),
    SettingSpec(
        key="projects.auto_generate_logo",
        path=("projects", "auto_generate_logo"),
        group="Projects",
        label="Auto-generate project logos",
        label_zh="自动生成项目 Logo",
        widget="toggle",
        apply=APPLY_LIVE,
        default=True,
        help="When a text-to-image model is configured, automatically generate a unified flat-style logo in the background whenever a new project folder is added.",
        help_zh="已配置文生图大模型时，新增项目文件夹后自动在后台生成统一扁平化风格的项目 Logo。",
    ),
    SettingSpec(
        key="sessions.auto_archive_after_days",
        path=("sessions", "auto_archive_after_days"),
        group="Sessions",
        label="Auto-archive inactive chats (days)",
        label_zh="自动归档不活跃会话（天数）",
        widget="enum",
        apply=APPLY_LIVE,
        default="0",
        choices=lambda: ["0", "14", "30", "90"],
        choice_labels={
            "0": ("Off", "关闭"),
            "14": ("14 days", "14 天"),
            "30": ("30 days", "30 天"),
            "90": ("90 days", "90 天"),
        },
        help="Automatically archive inactive chats after this many days (0 turns it off). Pinned, unread, running, and active Always-on Goal sessions are never auto-archived.",
        help_zh="超过设定天数无活动的会话将自动归档（0 表示关闭）。置顶、未读、运行中及含活跃 Always-on Goal 的会话不会被自动归档。",
    ),
    SettingSpec(
        key="sessions.auto_archive_sync_external",
        path=("sessions", "auto_archive_sync_external"),
        group="Sessions",
        label="Sync auto-archive to external CLIs",
        label_zh="自动归档同步到外部 CLI",
        widget="toggle",
        apply=APPLY_LIVE,
        default=False,
        help="When enabled, background auto-archiving also schedules archive sync for imported external sessions (Claude Code, Codex, etc.). Off by default to avoid background notice noise.",
        help_zh="开启后，后台自动归档也会同步归档导入的外部会话（Claude Code、Codex 等）。默认关闭以避免后台提示干扰。",
    ),
    SettingSpec(
        key="mcp_server.exposed_tools",
        path=("mcp_server", "exposed_tools"),
        group="MCP server",
        label="Exposed Runtime tools",
        widget="json",
        apply=APPLY_NEXT_START,
        default=[],
        validate=_validate_mcp_exposed_tools,
        help="Runtime tools available to authenticated MCP clients. Empty by "
             "default; changes apply on the next server start.",
    ),
    SettingSpec(
        key="mcp_server.live_control",
        path=("mcp_server", "live_control"),
        group="MCP server",
        label="Allow local MCP clients to request Live Control",
        label_zh="允许本机 MCP 客户端请求实时控制",
        widget="toggle",
        apply=APPLY_LIVE,
        default=False,
        help="When enabled, local loopback HTTP MCP clients can inspect Live Control status, draw 5-second screen annotations (max 20/min), and submit plain-text task requests that require physical approval on the Live Control bar. Off by default; never exposed over stdio or non-loopback connections.",
        help_zh="开启后，本机回环 HTTP MCP 客户端可查看实时控制状态、绘制 5 秒自动消失的屏幕标注（每分钟最多 20 次），并提交纯文本任务请求（须在悬浮条上经本人物理点击批准）。默认关闭，绝不通过 stdio 或非本机连接开放。",
    ),
    SettingSpec(
        key="security.outbound_url",
        path=("security", "outbound_url"),
        group="Security",
        label="Outbound URL security",
        widget="json",
        apply=APPLY_LIVE,
        default={"exceptions": []},
        validate=setting_rules.validator("security.outbound_url"),
        help="Owner-only exact Origin or CIDR exceptions for declared "
             "configured-service consumers, plus an optional policy proxy "
             "that explicitly asserts target-policy enforcement.",
    ),
    SettingSpec(
        key="security.outbound_url.model_tools",
        path=("security", "outbound_url", "model_tools"),
        group="Security", label="Model tool fetches", widget="enum",
        apply=APPLY_LIVE, default="open", choices=lambda: ["open", "strict"],
        help="What web_fetch and image downloads may reach in the owner's own "
             "turns. `open` (default) reaches any address, including this "
             "machine and the private network. `strict` blocks private "
             "addresses and unusual ports. Everyone else's turns are always "
             "strict.",
    ),
    SettingSpec(
        key="voice.engine", path=("voice", "engine"),
        group="Voice", label="Speech-to-text engine", widget="enum",
        apply=APPLY_LIVE, default="auto",
        choices=lambda: ["auto", "openai", "groq", "local"],
        help="Turns the composer microphone's recording into text. `auto` uses local "
             "whisper.cpp when its model is downloaded, then OpenAI, then Groq. "
             "`local` keeps audio on this computer; whisper.cpp and its model download on "
             "first use (an Intel Mac needs `brew install whisper-cpp`).",
    ),
    SettingSpec(
        key="voice.language", path=("voice", "language"),
        group="Voice", label="Spoken language", widget="enum",
        apply=APPLY_LIVE, default="auto",
        choices=lambda: ["auto", "zh", "en", "ja", "ko", "fr", "de", "es"],
        help="`auto` lets the engine detect the language of each phrase.",
    ),
    SettingSpec(
        key="voice.model", path=("voice", "model"),
        group="Voice", label="Speech model", widget="text",
        apply=APPLY_LIVE, default="",
        help="Empty uses the engine's default: gpt-4o-mini-transcribe (OpenAI), "
             "whisper-large-v3-turbo (Groq), large-v3-turbo-q5_0 (local). Applies only when an engine is chosen.",
    ),
    SettingSpec(
        key="tts.provider", path=("tts", "provider"),
        group="Voice", label="Text-to-speech engine", label_zh="文字转语音服务", widget="enum",
        apply=APPLY_LIVE, default="none",
        choices=lambda: ["none", "openai", "elevenlabs"],
        help="Reads answers aloud. `none` uses the voices of the operating system in the App and the browser; "
             "any other engine also speaks each reply of the terminal's plain chat. `openai` and `elevenlabs` "
             "need a key and receive the text.",
        help_zh="朗读回答。`none` 在 App 和浏览器里使用操作系统的语音；选择其他服务后，终端的纯文本聊天也会读出每条回复。"
                "`openai` 和 `elevenlabs` 需要 API key 并会收到文字。",
    ),
    SettingSpec(
        key="tts.voice", path=("tts", "voice"),
        group="Voice", label="Text-to-speech voice", label_zh="朗读语音", widget="text",
        apply=APPLY_LIVE, default="",
        help="The engine's voice name or id. Empty uses the engine's default: alloy (OpenAI) or Rachel "
             "(ElevenLabs). The system voices of the App and the browser are chosen in Settings > Voice, per device.",
        help_zh="该服务的语音名称或 ID。留空使用默认语音：alloy（OpenAI）、Rachel（ElevenLabs）。"
                "App 和浏览器的系统语音在 设置 > 语音 里按设备选择。",
    ),
    SettingSpec(
        key="backup.automatic", path=("backup", "automatic"),
        group="Backup", label="Automatic backup", label_zh="自动备份", widget="enum",
        apply=APPLY_LIVE, default="off",
        choices=lambda: ["off", "daily", "weekly"],
        help="Makes a backup without keys or sign-ins while OpenProgram runs, and keeps the newest five automatic ones.",
        help_zh="OpenProgram 运行时自动创建一份不含密钥和登录信息的备份，只保留最新的五份自动备份。",
    ),
    SettingSpec(
        key="live_control.voice_model", path=("live_control", "voice_model"),
        group="Voice", label="Live Control voice model", widget="enum",
        label_zh="实时控制语音模型",
        apply=APPLY_LIVE, default="auto",
        choices=lambda: ["auto", "openai/gpt-realtime-2.1", "google/gemini-live-1", "cascaded"],
        choice_labels={
            "auto": ("Auto (prefer OpenAI Realtime)", "自动（优先 OpenAI 实时语音）"),
            "openai/gpt-realtime-2.1": ("OpenAI Realtime (gpt-realtime-2.1)", "OpenAI 实时语音 (gpt-realtime-2.1)"),
            "google/gemini-live-1": ("Google Gemini Live (Unverified)", "Google Gemini 实时语音（未验证）"),
            "cascaded": ("Turn-by-turn transcription", "逐句转写"),
        },
        help="Voice model for the Live Control bar. `auto` selects `openai/gpt-realtime-2.1` when an OpenAI API key "
             "is configured, otherwise falls back to turn-by-turn transcription (`google/gemini-live-1` is currently "
             "unverified and not selected by default unless verified or explicitly chosen). Note: on Google's free "
             "tier, audio and screen frames sent to Gemini may be used by Google to improve its products. `cascaded` "
             "always uses turn-by-turn transcription.",
        help_zh="实时控制悬浮条使用的语音模型。`auto` 在配置了 OpenAI API 密钥时优先选择 "
                "`openai/gpt-realtime-2.1`，否则回退到逐句转写（`google/gemini-live-1` 目前未验证，不会作为默认选项，可手动选择）。"
                "注意：使用 Google 免费额度时，发送给 Gemini 的音频与屏幕画面可能会被 Google 用于改进产品；"
                "`cascaded` 始终使用逐句转写。",
    ),
    SettingSpec(
        key="computer_use.refused_apps", path=("computer_use", "refused_apps"),
        group="Computer use", label="Refused apps", widget="json",
        apply=APPLY_LIVE, default=[],
        validate=lambda v: (None if isinstance(v, list) and all(isinstance(x, str) for x in v)
                            else "must be a JSON list of app names or bundle ids"),
        help="Applications computer_use refuses to read or operate, as a JSON list of names or bundle ids. "
             "On Windows a name is the program's (chrome) or the one in the Start menu (Google Chrome), and an "
             "id is the application id list_apps shows. Empty by default. For example com.bitwarden.desktop.",
    ),
    SettingSpec(
        key="computer_use.refuse_password_fields", path=("computer_use", "refuse_password_fields"),
        group="Computer use", label="Refuse password fields", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="When on, computer_use will not type into password fields. Off by default.",
    ),
    SettingSpec(
        key="computer_use.whole_screen", path=("computer_use", "whole_screen"),
        group="Computer use", label="Whole screen", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="When on, computer_use also offers type=\"screen\": a whole display of this computer, "
             "operated with your real pointer and keyboard. It works on macOS, Windows 10 version 2004 and "
             "later, and Linux under X11. Off by default: the agent operates one application at a time.",
    ),
    SettingSpec(
        key="computer_use.locked_use", path=("computer_use", "locked_use"),
        group="Computer use", label="Work while the screen is locked", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="When on (macOS), a computer_use turn you attend, such as one you start from your phone, unlocks "
             "the locked Mac to operate its applications: every display shows that OpenProgram is using it, any "
             "key or pointer touch locks it again, and it locks when the turn ends. Scheduled runs never unlock "
             "it. Turning it on installs an unlock plug-in and asks for an administrator's password; off removes "
             "it. Off by default.",
    ),
    SettingSpec(
        key="computer_use.paired_devices", path=("computer_use", "paired_devices"),
        group="Computer use", label="Let paired devices operate this computer", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="When on, a computer paired with this one can send computer_use calls here: they run on this "
             "computer, under its own settings, permissions and rules (its whole screen stays off unless turned "
             "on here). Off by default.",
    ),
    SettingSpec(
        key="computer_use.allow_any_app", path=("computer_use", "allow_any_app"),
        group="Computer use", label="Allow operating any application", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="When on, computer_use operates local desktop applications without asking per application. "
             "Password fields, system authentication windows, OpenProgram's own windows, browsers, "
             "and apps in refused_apps remain protected or still ask. Off by default.",
    ),
    SettingSpec(
        key="computer_use.ask_on_sensitive_pages", path=("computer_use", "ask_on_sensitive_pages"),
        group="Computer use", label="Ask on sign-in and payment pages", widget="toggle",
        label_zh="登录页和付款页先询问",
        apply=APPLY_LIVE, default=False,
        help="When on, computer_use asks before it opens, reads or acts on a sign-in or payment page in the "
             "built-in browser or your own browser, in every permission mode. A page counts by its address "
             "(/login, /checkout, accounts.google.com, paypal.com) and, in the built-in browser, by a visible "
             "password or card field. A website set to Allow is not asked about. Off by default.",
        help_zh="打开后，computer_use 在内置浏览器或你自己的浏览器里打开、读取或操作登录页、付款页之前先询问，"
                "在每种权限模式下都是如此。按地址判断（/login、/checkout、accounts.google.com、paypal.com），"
                "内置浏览器里还看页面上可见的密码框或银行卡输入框。设为“允许”的网站不询问。默认关闭。",
    ),
    SettingSpec(
        key="computer_use.chrome_extension_token", path=("computer_use", "chrome_extension_token"),
        group="Computer use", label="Playwright Extension token", widget="text",
        apply=APPLY_LIVE, default="", secret=True,
        help="The token shown by the Playwright Extension in your Chromium browser (Chrome, Edge, Brave, Vivaldi, "
             "Opera, Arc or Chromium). With it, computer_use with that browser as app (app=\"chrome\", "
             "app=\"brave\", ...) connects to it without asking which tab to share; empty asks each time. Each "
             "browser's extension shows its own token. Safari and Firefox need no token.",
    ),
    SettingSpec(
        key="computer_use.delivery_mode", path=("computer_use", "delivery_mode"),
        group="Computer use", label="Input delivery mode", widget="enum",
        apply=APPLY_LIVE, default="background",
        choices=lambda: ["background", "foreground_when_needed"],
        help="How computer_use sends keyboard input on macOS. `background` (default) never activates the "
             "target application. `foreground_when_needed` briefly brings a window forward for a single "
             "keyboard step only when macOS drops background keys (a window on another Space or an open "
             "system file dialog), then restores the previous front application and window order.",
    ),
    SettingSpec(
        key="live_control.mode", path=("live_control", "mode"),
        group="Computer use", label="Live Control default mode", widget="enum",
        apply=APPLY_LIVE, default="background",
        choices=lambda: ["background", "dry-run"],
        help="Default mode when opening Live Control: `background` operates the target window without moving "
             "your pointer or taking focus; `dry-run` (Guide) only highlights targets on screen without clicking. "
             "Drive mode is never remembered and always requires consent per session.",
    ),
    SettingSpec(
        key="search.default_provider", path=("search", "default_provider"),
        group="Search", label="Default web-search provider", widget="enum",
        apply=APPLY_LIVE, default="auto", choices=_search_choices,
        help="`auto` picks the highest-priority configured provider.",
    ),
    SettingSpec(
        key="memory.backend", path=("memory", "backend"), group="Memory",
        label="Memory backend", widget="enum", apply=APPLY_NEXT_START,
        default="local", choices=lambda: ["local", "none"],
        help="`local` = on-disk memory tool; `none` = disabled.",
    ),
    SettingSpec(
        key="memory.writer.model", path=("memory", "writer", "model"),
        group="Memory", label="Memory writer model", widget="text",
        apply=APPLY_LIVE, default="",
        help="Empty writes each conversation on the model it chatted with, "
             "and organizes on the last used model, then the default "
             "Agent's. Set provider/model to use one model for all "
             "background memory writing and organizing.",
    ),
    SettingSpec(
        key="memory.writer.enabled", path=("memory", "writer", "enabled"),
        group="Memory", label="Automatic writing", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="Turn completed conversations into Topic records in the background.",
    ),
    SettingSpec(
        key="memory.writer.verify", path=("memory", "writer", "verify"),
        group="Memory", label="Verify after writing", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="After a background write, ask a question about one fact it "
             "recorded, search Memory for the answer, and repair the Topics "
             "when the answer cannot be found. Costs several extra model "
             "calls per write.",
    ),
    SettingSpec(
        key="memory.writer.trigger_tokens",
        path=("memory", "writer", "trigger_tokens"),
        group="Memory", label="Write frequency", widget="number",
        apply=APPLY_LIVE, default=16_000,
        validate=_validate_memory_writer_trigger,
        help="Conversation tokens accumulated before a background write.",
    ),
    SettingSpec(
        key="memory.writer.trigger", path=("memory", "writer", "trigger"),
        group="Memory", label="Write trigger", widget="enum",
        label_zh="写入时机",
        apply=APPLY_LIVE, default="compaction",
        choices=lambda: ["compaction", "tokens"],
        help_zh="进行中的对话何时写入记忆。compaction：等到对话上下文被压缩时再写；"
                "tokens：每积累到“写入频率”的量就写一次。无论哪种，对话闲置超过“闲置多久后写入”也会写。",
        help="When a conversation in progress is written. compaction waits "
             "until its context is compacted; tokens writes each time the "
             "Write frequency amount gathers. A conversation left idle is "
             "written after the idle delay either way.",
    ),
    SettingSpec(
        key="memory.writer.idle_minutes",
        path=("memory", "writer", "idle_minutes"),
        group="Memory", label="Idle delay before writing", widget="number",
        label_zh="闲置多久后写入",
        help_zh="对话无人操作多少分钟后，把还没写入记忆的部分写进去。",
        apply=APPLY_LIVE, default=360,
        validate=_validate_memory_idle_minutes,
        help="Minutes a conversation stays untouched before what it still "
             "owes Memory is written.",
    ),
    SettingSpec(
        key="memory.writer.imported_sessions",
        path=("memory", "writer", "imported_sessions"),
        group="Memory", label="Write imported conversations", widget="toggle",
        label_zh="写入导入的对话",
        help_zh="是否把从其他工具（Claude Code、Codex、Cursor 等）导入的对话内容也写入记忆。"
                "关闭时只写在 OpenProgram 里说的话；导入的对话仍可作为对话阅读和搜索。",
        apply=APPLY_LIVE, default=False,
        help="Also write the turns imported from other tools' histories "
             "(Claude Code, Codex, Cursor and others). Off, only what was "
             "said in OpenProgram is written; imported conversations stay "
             "readable and searchable as conversations.",
    ),
    SettingSpec(
        key="memory.organize.daily_tokens",
        path=("memory", "organize", "daily_tokens"),
        group="Memory", label="Daily organizing cap", widget="number",
        apply=APPLY_LIVE, default=300_000,
        validate=_validate_memory_daily_tokens,
        help="Tokens each memory (personal, each project's, each Agent's) "
             "may spend organizing per day. Once one reaches it, its "
             "organizing waits for the next day and resumes where it "
             "stopped; writing is not limited. 0 turns the cap off.",
    ),
    SettingSpec(
        key="memory.retrieval.method",
        path=("memory", "retrieval", "method"),
        group="Memory", label="Recall method", widget="enum",
        apply=APPLY_LIVE, default="bm25",
        choices=lambda: ["agent", "bm25", "embedding", "hybrid"],
        help="Retrieval used for automatic recall and Memory search.",
    ),
    SettingSpec(
        key="memory.retrieval.hybrid.weighting",
        path=("memory", "retrieval", "hybrid", "weighting"),
        group="Memory", label="Hybrid weighting", widget="enum",
        apply=APPLY_LIVE, default="auto",
        choices=lambda: ["auto", "keyword", "balanced", "semantic"],
        help="How hybrid recall weighs keywords against meaning. `auto` "
             "favours keywords for queries with a date, a quoted phrase or "
             "a name, and balances them otherwise.",
    ),
    SettingSpec(
        key="memory.retrieval.hybrid.file_boost",
        path=("memory", "retrieval", "hybrid", "file_boost"),
        group="Memory", label="Favour well-matched Topics", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="In hybrid recall, raise the best paragraph of a Topic that "
             "several matches come from.",
    ),
    SettingSpec(
        key="memory.retrieval.top_k",
        path=("memory", "retrieval", "top_k"),
        group="Memory", label="Recall depth", widget="number",
        apply=APPLY_LIVE, default=5, validate=_validate_memory_top_k,
        help="Maximum matching records added automatically to a turn.",
    ),
    SettingSpec(
        key="memory.layers.project", path=("memory", "layers", "project"),
        group="Memory", label="Project memory", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="A conversation in a project also reads that project's own "
             "Memory, kept in ~/.openprogram/projects/<project>/memory.",
    ),
    SettingSpec(
        key="memory.layers.project_writes",
        path=("memory", "layers", "project_writes"),
        group="Memory", label="Write to project memory", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="With Project memory on, write what a project's conversations "
             "record into that project's Memory instead of the personal one.",
    ),
    SettingSpec(
        key="memory.core.inject", path=("memory", "core", "inject"),
        group="Memory", label="Core Memory in every chat", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="Inject the compact Core view into each system prompt.",
    ),
    SettingSpec(
        key="memory.recent.limit", path=("memory", "recent", "limit"),
        group="Memory", label="Recent view size", widget="number",
        apply=APPLY_LIVE, default=50,
        validate=_validate_memory_recent_limit,
        help="Latest records retained in the Recent derived view.",
    ),
    SettingSpec(
        key="record_replay.mode", path=("record_replay", "mode"),
        group="Recordings", label="Provider record/replay mode", widget="enum",
        apply=APPLY_NEXT_START, default="off",
        choices=lambda: ["off", "record", "replay"],
        help="Record or strictly replay all LLM provider calls on the next process start.",
    ),
    SettingSpec(
        key="record_replay.file", path=("record_replay", "file"),
        group="Recordings", label="Provider recording selector", widget="text",
        apply=APPLY_NEXT_START, default="",
        help="Managed recording ID or an explicit replay file path; record mode accepts IDs only.",
    ),
    SettingSpec(
        key="model_fallback.mode", path=("model_fallback", "mode"),
        group="Models", label="Fallback models", widget="enum",
        apply=APPLY_LIVE, default="off",
        choices=lambda: ["off", "same-provider", "list"],
        help="When a reply fails before any text arrives because the model is "
             "rate limited, overloaded, down or unreachable, try another model. "
             "`same-provider` tries up to two other enabled models of the same "
             "provider; `list` tries the Fallback model list in order. `off` "
             "shows the error instead.",
        label_zh="备用模型",
        help_zh="模型限流、过载、宕机或连不上，导致回复在出现任何文字之前就失败时，改用另一个模型。`same-provider` 最多再试同一服务商的两个已启用模型；`list` 按备用模型列表依次尝试；`off` 直接显示错误。",
    ),
    SettingSpec(
        key="model_fallback.models", path=("model_fallback", "models"),
        group="Models", label="Fallback model list", widget="json",
        apply=APPLY_LIVE, default=[],
        validate=_validate_fallback_models,
        help='Used when Fallback models is `list`: "provider/model" ids tried '
             'in order, for example ["anthropic/claude-sonnet-5-5"].',
        label_zh="备用模型列表",
        help_zh="备用模型设为 `list` 时使用：按顺序尝试的 \"provider/model\" id，例如 [\"anthropic/claude-sonnet-5-5\"]。",
    ),
    SettingSpec(
        key="auto_model.exclude", path=("auto_model", "exclude"),
        group="Models", label="Models Auto does not use", widget="json",
        apply=APPLY_LIVE, default=[],
        validate=_validate_fallback_models,
        help="Auto picks one of your enabled models for each message. The \"provider/model\" ids "
             "here are left out; a model you enable later may be used. "
             "`openprogram models auto` lists each model with its class.",
        label_zh="自动不使用的模型",
        help_zh="“自动”为每条消息从已启用的模型里选一个。这里列出的 \"provider/model\" id 不参与选择；"
                "以后启用的模型默认可以使用。`openprogram models auto` 列出每个模型和它的等级。",
    ),
    SettingSpec(
        key="limits.auto_continue", path=("limits", "auto_continue"),
        group="Models", label="Continue after a usage limit resets", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="On by default. When a plan or rate limit ends a reply and says when it resets, "
             "the conversation continues by itself then, at most three times in a row, also "
             "after a restart. Holds for OpenProgram's own models and for Claude Code, Codex "
             "and the other agents that run in it. A scheduled task's run starts again then. "
             "The reply's card shows the time and cancels it.",
        label_zh="用量限制重置后继续",
        help_zh="默认开启。套餐用量或速率限制中断了回复、并且给出重置时间时，对话到时间后自动继续，连续最多三次，重启后仍然有效。对 OpenProgram 自己的模型和在其中运行的 Claude Code、Codex 等 agent 都有效。定时任务的那一次运行也会重新开始。回复的卡片会显示时间，也可以在那里取消。",
    ),
    SettingSpec(
        key="context.auto_compact_percent", path=("context", "auto_compact_percent"),
        group="Models", label="Summarize long conversations at (% full)", widget="number",
        apply=APPLY_LIVE, default=80, minimum=50,
        validate=_validate_auto_compact_percent,
        help="When a conversation fills this much of what the model can hold, "
             "its older messages are replaced by a short summary so it can "
             "keep going. Lower: each message uses fewer tokens, but the model "
             "loses details sooner. Higher: the model remembers more, but each "
             "message uses more tokens. Most people can leave this at 80.",
        label_zh="对话占满多少时自动摘要（%）",
        help_zh="对话占到模型能容纳内容的这个比例时，较早的消息会换成一段简短摘要，让对话能继续下去。调低：每条消息用的 token 更少，但模型更早丢失细节。调高：模型记得更多，但每条消息用的 token 更多。大多数人保持 80 即可。",
    ),
    SettingSpec(
        key="context.auto_compact_token_limit", path=("context", "auto_compact_token_limit"),
        group="Models", label="Summarize long conversations no later than (tokens)", widget="number",
        apply=APPLY_LIVE, default=AUTO_COMPACT_TOKEN_LIMIT, minimum=0,
        validate=_validate_auto_compact_token_limit,
        default_from=_default_auto_compact_token_limit,
        help="For models that can hold very long conversations, such as one million tokens: "
             "the summary is made at this many tokens even when the percentage above is not "
             "reached, because every message sends the whole conversation again. Models with "
             "smaller windows follow the percentage alone. 0 turns the limit off. Once you set "
             "the percentage yourself, it is used alone until you set a limit here too.",
        label_zh="对话最迟到多少 token 时自动摘要",
        help_zh="用于能容纳很长对话的模型，例如一百万 token：即使还没达到上面的比例，对话到这个 token 数时也会摘要，因为每条消息都会重新发送整个对话。窗口较小的模型只按比例。填 0 关闭这个上限。你自己设置过比例后，只按你的比例，除非你在这里也设置上限。",
    ),
    SettingSpec(
        key="models.prompt_cache_ttl", path=("models", "prompt_cache_ttl"),
        group="Models", label="Anthropic conversation cache", widget="enum",
        apply=APPLY_LIVE, default="5m",
        choices=lambda: ["5m", "1h"],
        help="Only matters when you use Anthropic models. Between messages, "
             "Anthropic can keep your conversation ready so the next message "
             "costs less. 5 minutes suits back-and-forth chats. 1 hour costs "
             "more up front and is worth it if you often return to a "
             "conversation after a break of more than five minutes.",
        label_zh="Anthropic 对话缓存",
        help_zh="只在使用 Anthropic 模型时有用。两条消息之间，Anthropic 可以把对话保持在就绪状态，下一条消息就更便宜。来回聊天选 5 分钟。1 小时前期花费更多，如果你常隔五分钟以上才回到对话，就值得。",
    ),
    SettingSpec(
        key="models.prompt_cache_refresh", path=("models", "prompt_cache_refresh"),
        group="Models", label="Keep the 5-minute cache while you pause", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="For Anthropic models, including through Amazon Bedrock. While a "
             "conversation rests, its last request is sent again every few "
             "minutes, for 30 minutes at most, so your next message still reads "
             "it from the cache. This happens only when it can save at least "
             "$0.05, and as often as your own pauses of the last 30 days make "
             "worthwhile. Token usage lists these requests as Keeping the prompt cache.",
        label_zh="暂停期间保持 5 分钟缓存",
        help_zh="用于 Anthropic 模型，包括通过 Amazon Bedrock 使用时。对话暂停期间，每隔几分钟重新发送一次它的上一个请求，最长 30 分钟，这样你的下一条消息仍能从缓存读取。只在至少能省 $0.05 时才发送，次数按你最近 30 天的实际停顿决定。用量页把这些请求记为“保持提示词缓存”。",
    ),
    SettingSpec(
        key="usage.third_party_harnesses", path=("usage", "third_party_harnesses"),
        group="Harnesses", label="Read Claude Code, Codex and Antigravity sessions", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="Read the session files Claude Code, Codex and Antigravity keep on this computer "
             "and show their sessions, tokens, estimated cost and Codex plan quota "
             "on the Third-Party Clients page. Read only; the files never leave this computer.",
        label_zh="读取 Claude Code、Codex 和 Antigravity 的会话",
        help_zh="读取 Claude Code、Codex 和 Antigravity 在这台电脑上保存的会话文件，在“第三方客户端”页显示它们的会话、token、估算费用和 Codex 套餐额度。只读；文件不会离开这台电脑。",
    ),
    # The model each harness uses outside a chat (Settings → Third-Party
    # Harnesses → Models; routes/settings/harness_models.py). "" is the
    # harness's own sign-in; otherwise a provider/model ref answered by the
    # model gateway (models/gateway). Edited on that page, which also writes
    # the harness's own config when "terminal" is on, so the group is not
    # one of the schema-rendered ones.
    SettingSpec(
        key="harnesses.codex.model", path=("harnesses", "codex", "model"),
        group="Harness Models", label="Codex model", widget="text",
        apply=APPLY_LIVE, default="", validate=lambda v: _validate_model_ref(v),
        help="Empty for Codex's own sign-in, or an OpenProgram model as provider/model.",
    ),
    SettingSpec(
        key="harnesses.codex.follow_cli_enabled", path=("harnesses", "codex", "follow_cli_enabled"),
        group="Harness Models", label="Codex App follows Codex CLI", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="Use Codex CLI's model source and default model in Codex App. Chats can still choose another model.",
        label_zh="Codex App 跟随 Codex CLI",
        help_zh="在 Codex App 中使用 Codex CLI 的模型来源和默认模型。会话仍可单独选择其他模型。",
    ),
    SettingSpec(
        key="harnesses.codex.terminal", path=("harnesses", "codex", "terminal"),
        group="Harness Models", label="Codex in the terminal", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="Whether ~/.codex/config.toml points Codex at OpenProgram's model.",
    ),
    SettingSpec(
        key="harnesses.codex.tiers", path=("harnesses", "codex", "tiers"),
        group="Harness Models", label="Codex subagent and memory models, what it applies to, and background compaction", widget="json",
        apply=APPLY_LIVE, default={},
        validate=lambda v: (None if isinstance(v, dict) and all(
            (k in {"subagent", "memories"} and not _validate_model_ref(m)) or (k == "scope" and m == "profile")
            or (k == "async" and m in {"on", "50", "75", "85"})
            for k, m in v.items())
            else "must map subagent and memories to provider/model refs, scope to profile, "
                 "and async to on, 50, 75 or 85"),
        help="The model Codex's subagents start on and the one it writes its memories with, each "
             "left out for Codex's own; scope profile wires only `codex -p openprogram`; async turns on "
             "Codex's background compaction, at its own 65% of the window or at the share given.",
    ),
    SettingSpec(
        key="harnesses.claude_code.model", path=("harnesses", "claude_code", "model"),
        group="Harness Models", label="Claude Code model", widget="text",
        apply=APPLY_LIVE, default="", validate=lambda v: _validate_model_ref(v),
        help="Empty for Claude Code's own sign-in, or an OpenProgram model as provider/model.",
    ),
    SettingSpec(
        key="harnesses.claude_desktop.follow_cli_enabled", path=("harnesses", "claude_desktop", "follow_cli_enabled"),
        group="Harness Models", label="Claude Desktop follows Claude Code", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="Use Claude Code's model source and default model in Claude Desktop. Chats can still choose another model.",
        label_zh="Claude Desktop 跟随 Claude Code",
        help_zh="在 Claude Desktop 中使用 Claude Code 的模型来源和默认模型。会话仍可单独选择其他模型。",
    ),
    SettingSpec(
        key="harnesses.antigravity.follow_cli_enabled", path=("harnesses", "antigravity", "follow_cli_enabled"),
        group="Harness Models", label="Antigravity follows Antigravity CLI", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="Use Antigravity CLI's model source and default model in Antigravity. Chats can still choose another model.",
        label_zh="Antigravity 跟随 Antigravity CLI",
        help_zh="在 Antigravity 中使用 Antigravity CLI 的模型来源和默认模型。会话仍可单独选择其他模型。",
    ),
    SettingSpec(
        key="harnesses.claude_code.tiers", path=("harnesses", "claude_code", "tiers"),
        group="Harness Models", label="Claude Code Opus, Sonnet, Haiku and subagent models", widget="json",
        apply=APPLY_LIVE, default={},
        validate=lambda v: (None if isinstance(v, dict) and all(
            k in {"opus", "sonnet", "haiku", "subagent"} and not _validate_model_ref(m) for k, m in v.items())
            else "must map opus, sonnet, haiku and subagent to provider/model refs"),
        help="The model each Claude Code tier and its subagents run on; one left out uses the Claude Code model.",
    ),
    SettingSpec(
        key="harnesses.claude_code.terminal", path=("harnesses", "claude_code", "terminal"),
        group="Harness Models", label="Claude Code in the terminal", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="Whether ~/.claude/settings.json points Claude Code at OpenProgram's model.",
    ),
    # The longest context window an outside agent is told of any model
    # (models/gateway/agents/context_cap.py; magpie settings.ContextCap).
    # A backend setting with no page of its own.
    SettingSpec(
        key="harnesses.context_cap", path=("harnesses", "context_cap"),
        group="Harness Models", label="Longest context window told to outside agents (tokens)", widget="number",
        apply=APPLY_LIVE, default=0, minimum=0,
        validate=lambda v: None if type(v) is int and v >= 0 else "must be 0 (no cap) or a positive whole number",
        help="Every model's window an outside agent is told is held to this many tokens at most, a model "
             "whose window isn't known included (the agent's own default for one, such as ZCode's 200000). "
             "It only lowers: a shorter window is told as it is. 0 is no cap.",
    ),
    SettingSpec(
        key="harnesses.sync_archive", path=("harnesses", "sync_archive"),
        group="Harnesses", label="Sync archive state to external harnesses", widget="toggle",
        apply=APPLY_LIVE, default=True,
        label_zh="归档时同步外部 Harness 对话",
        help="When archiving or unarchiving a synced or external-harness conversation in OpenProgram, "
             "propagate that state to supported harnesses (Codex, Antigravity App, Claude Desktop, "
             "DeepSeek Harness). Unsupported CLIs and editors stay local-only.",
        help_zh="在 OpenProgram 中归档或取消归档外部同步对话或运行在外部 Harness 的对话时，"
                "同步更新原应用中对应会话的归档状态（支持 Codex、Antigravity App、Claude Desktop、DeepSeek Harness；"
                "不支持归档的 CLI 和编辑器仅保留本地归档）。",
    ),
    SettingSpec(
        key="harnesses.sync_sessions", path=("harnesses", "sync_sessions"),
        group="Harnesses", label="Sync conversations from other apps", widget="toggle",
        apply=APPLY_LIVE, default=True,
        label_zh="同步其他应用里的对话",
        help="Follow the conversations of Claude Code, Codex, Antigravity, Cursor, Hermes and DeepSeek "
             "Harness on this machine and show them here as they are written. Off: nothing new comes in "
             "and nothing here is archived after its app; conversations already synced stay, and "
             "`openprogram sessions import` still imports by hand.",
        help_zh="跟随本机 Claude Code、Codex、Antigravity、Cursor、Hermes、DeepSeek Harness 里的对话，"
                "并在这里实时显示。关闭后不再同步新内容，也不再跟随这些应用归档；已同步的对话保留，"
                "仍可用 `openprogram sessions import` 手动导入。",
    ),
    SettingSpec(
        key="security.injection_keywords_escalate", path=("security", "injection_keywords_escalate"),
        group="Security", label="Treat injection-like wording as suspicious", widget="toggle",
        apply=APPLY_LIVE, default=False,
        label_zh="把疑似注入的措辞当作可疑内容",
        help="Off: a page or file whose text matches the prompt-injection wording list (\"you are now\", "
             "\"new instructions:\", \"exfiltration\") gets a notice in front of it for the model, and "
             "nothing else. On: the conversation is also marked suspicious from then on, and later "
             "network calls and sends are reviewed or asked about. Secrets leaving, and external text "
             "copied into an outbound call, are acted on either way.",
        help_zh="关闭：网页或文件里的文字命中提示注入词表（“you are now”“new instructions:”“exfiltration”）时，"
                "只在内容前加一条给模型看的提示。开启：对话从此还会被标记为可疑，之后的联网调用和发送会被审查或询问。"
                "密钥外泄、外部文字被原样带进对外调用，这两种情况不受此开关影响，始终处理。",
    ),
    SettingSpec(
        key="privacy.redact_requests", path=("privacy", "redact_requests"),
        group="Models", label="Redact secrets in requests", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="Before a request goes to the model provider, replace API keys, "
             "tokens, passwords and private keys with placeholders such as "
             "[[SECRET_3f9a1c2b]], and put the real values back into the reply "
             "and the tool calls it makes. Files and commands always get the "
             "real values.",
        label_zh="隐去请求里的密钥",
        help_zh="请求发给模型服务商之前，把 API key、token、密码和私钥换成 [[SECRET_3f9a1c2b]] 这样的占位符，再把真实值放回回复和它发起的工具调用里。文件和命令得到的始终是真实值。",
    ),
    SettingSpec(
        key="privacy.redact_emails", path=("privacy", "redact_emails"),
        group="Models", label="Redact email addresses in requests", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="With secret redaction on, also replace email addresses with "
             "placeholders such as [[EMAIL_3f9a1c2b]] and put them back the same way.",
        label_zh="隐去请求里的邮箱地址",
        help_zh="隐去密钥已开启时，把邮箱地址也换成 [[EMAIL_3f9a1c2b]] 这样的占位符，并以同样方式放回。",
    ),
    SettingSpec(
        key="agent.output_style", path=("agent", "output_style"),
        group="Agent", label="Output style", widget="enum",
        apply=APPLY_LIVE, default="default", choices=_output_styles,
        help="Appends a block of guidance to the system prompt describing how "
             "replies should be written. `default` appends nothing. Drop a "
             "`<name>.md` file in `~/.openprogram/output-styles/` or "
             "`./output-styles/` to add your own.",
    ),
    SettingSpec(
        key="agent.max_spawn_depth", path=("agent", "max_spawn_depth"),
        group="Agent", label="Max spawn depth", widget="number",
        apply=APPLY_LIVE, default=1, validate=_validate_limit,
        help="How many generations of NEW agents one chain may create. "
             "1 (default): the main agent spawns helpers and a helper does "
             "the work itself, so a helper has no agent tool. 2 lets a "
             "helper spawn its own helper; 0 = no limit. Only creating an "
             "agent counts, so an agent that reads a helper's result can "
             "still create the next wave.",
    ),
    SettingSpec(
        key="agent.max_messages", path=("agent", "max_messages"),
        group="Agent", label="Max messages per chain", widget="number",
        apply=APPLY_LIVE, default=0, validate=_validate_limit,
        help="Older limit on how many messages one collaboration chain may "
             "pass. Still honoured when set; agent.max_hops and "
             "agent.max_sends_per_hour now bound agent-to-agent messages. "
             "0 (default) = no limit.",
    ),
    SettingSpec(
        key="agent.max_hops", path=("agent", "max_hops"),
        group="Agent", label="Max message hops", widget="number",
        apply=APPLY_LIVE, default=4, validate=_validate_limit,
        help="How many times one chain of work may pass a message on to "
             "another agent with send_message (A to B to C counts 2). A "
             "reply coming back does not count. 4 (default); 0 = no limit.",
    ),
    SettingSpec(
        key="agent.max_sends_per_hour", path=("agent", "max_sends_per_hour"),
        group="Agent", label="Max messages per agent per hour", widget="number",
        apply=APPLY_LIVE, default=20, validate=_validate_limit,
        help="How many messages one conversation may send to other agents "
             "with send_message in an hour. 20 (default); 0 = no limit.",
    ),
    SettingSpec(
        key="agent.max_running_agents", path=("agent", "max_running_agents"),
        group="Agent", label="Max running agents per conversation", widget="number",
        apply=APPLY_LIVE, default=6, validate=_validate_limit,
        help="How many helper agents one conversation runs at the same "
             "time; more wait in a queue and start as others finish. The "
             "worker pool (OPENPROGRAM_JOB_WORKERS, 8 by default) still "
             "bounds all conversations together. 6 (default); 0 = only the "
             "pool bounds it.",
    ),
    SettingSpec(
        key="agent.max_tree_usd", path=("agent", "max_tree_usd"),
        group="Agent", label="Max spend per delegation (USD)", widget="number",
        apply=APPLY_LIVE, default=2.0, validate=_validate_nonnegative_number,
        help="How much the helpers started from one turn may spend together, "
             "in US dollars. Once reached, no new helper starts from that "
             "turn, the running ones are stopped and the conversation is "
             "told. Usage whose price is unknown does not count. 2 (default); "
             "0 = no limit.",
    ),
    SettingSpec(
        key="agent.stall_minutes", path=("agent", "stall_minutes"),
        group="Agent", label="Stalled after (minutes)", widget="number",
        apply=APPLY_LIVE, default=10, validate=_validate_limit,
        help="A helper agent with no model or tool activity for this long is "
             "marked stalled and the conversation that started it is told; it "
             "keeps running. 10 (default); 0 = never.",
    ),
    SettingSpec(
        key="agent.max_agent_hours", path=("agent", "max_agent_hours"),
        group="Agent", label="Stop helpers after (hours)", widget="number",
        apply=APPLY_LIVE, default=2, validate=_validate_limit,
        help="A helper agent still running after this many hours is stopped "
             "and reported as timed out. 2 (default); 0 = no limit.",
    ),
    SettingSpec(
        key="agent.max_spawn_fanout", path=("agent", "max_spawn_fanout"),
        group="Agent", label="Max spawn fan-out", widget="number",
        apply=APPLY_LIVE, default=0, validate=_validate_limit,
        help="How many agents ONE turn may create, counted per (session, "
             "turn). The chain budgets bound how deep and how far a chain "
             "goes, not how wide one turn opens it. 0 (default) = no limit; "
             "the task pool still bounds how many run at once. A spawn past "
             "the limit is refused and points the agent at the ones it "
             "already has.",
    ),
    *[
        SettingSpec(
            key=f"agent.resource_limits.{name}",
            path=("agent", "resource_limits", name),
            group="Agent resources", label=label,
            widget="text" if name == "max_cost_usd" else "number",
            apply=APPLY_LIVE, default=None,
            minimum=1,
            validate=(
                _validate_positive_decimal_optional
                if name == "max_cost_usd" else _validate_positive_optional
            ),
            help="Empty means inherit or unlimited; non-empty values must be positive.",
        )
        for name, label in (
            ("max_live_per_session", "Max live jobs per session"),
            ("max_queued_per_session", "Max queued jobs per session"),
            ("max_jobs_per_session", "Max admitted jobs per session"),
            ("max_total_tokens", "Max total tokens"),
            ("max_cost_usd", "Max cost (USD)"),
            ("max_runtime_seconds", "Max runtime seconds"),
            ("idle_timeout_seconds", "Idle timeout seconds"),
        )
    ],
    SettingSpec(
        key="hooks", path=("hooks",), group="Hooks",
        label="Event hook commands", widget="json", label_zh="事件 hook 命令",
        apply=APPLY_LIVE, default={},
        validate=_validate_hooks,
        help='Shell commands subscribed to bus events, as {"<event>": '
             '[{"command": "...", "timeout": 60}]}. An entry may add '
             '"matcher": "Bash|Edit" to run for these tools only, '
             '"shell": "bash" (the default) or "powershell", or "args": '
             '[...] to run the command directly without a shell, "if": "Bash(git *)" '
             'to narrow it to the calls a permission rule names, or "enabled": false '
             "to keep it without running it. The event arrives as "
             "JSON on the command's stdin. Gate events (tool.before, "
             "tool.finished, turn.before, turn.stop) follow the Claude Code hooks "
             "exit-code protocol: "
             "exit 0 allows, exit 2 denies with stderr as the reason, any "
             "other exit code is ignored (fail-open). Notify events "
             "(turn.start, turn.end, session.start, goal.update) run the "
             "command in the background and ignore the exit code. Timeout "
             "defaults to 60 seconds per command. A change applies within "
             "seconds.",
        help_zh='订阅事件的 Shell 命令，写作 {"<事件>": [{"command": "...", "timeout": 60}]}。'
                '每项可以加上 "matcher": "Bash|Edit"（只对这些工具运行）、"shell": "bash"（默认）或 "powershell"，'
                '用 "args": [...] 不经 shell 直接运行，用 "if": "Bash(git *)" 限定为权限规则所指的调用，'
                '或用 "enabled": false 保留但不运行。事件以 JSON 从命令的标准输入传入。'
                "可拦截的事件（tool.before、tool.finished、turn.before、turn.stop）按退出码决定：0 放行；2 拒绝，标准错误的内容作为理由；"
                "其他退出码不影响执行。其余事件（turn.start、turn.end、session.start、goal.update）在后台运行命令，"
                "不看退出码。每条命令默认最长 60 秒。修改在几秒内生效。",
    ),
    SettingSpec(
        key="tools.default_permission_mode", path=("tools", "default_permission_mode"),
        group="Security", label="Default permission mode", widget="enum", apply=APPLY_LIVE,
        label_zh="默认权限模式",
        default="auto", choices=lambda: ["auto", "bypass", "ask", "plan"],
        help="Fallback permission mode when neither the conversation nor its project sets one. Product default is auto.",
        help_zh="当对话和项目都未单独设置权限模式时使用的全局默认模式。产品默认为 auto。",
    ),
    SettingSpec(
        key="tools.auto_mode_review", path=("tools", "auto_mode_review"),
        group="Security", label="How Auto decides", widget="enum", apply=APPLY_LIVE,
        label_zh="Auto 模式如何判定",
        default="rules", choices=lambda: ["rules", "model"],
        help="rules: fixed rules, no model call. Reads, edits inside the working directories and ordinary "
             "commands run; a known-dangerous command (sudo, recursive delete, forced push, hard reset), "
             "an edit outside the working directories, a destructive connected-service tool and a "
             "send on your behalf ask you. model: the calls the rules do not settle are reviewed by "
             "the conversation's model first, which costs a model call each.",
        help_zh="rules：按固定规则判定，不调用模型。读取、工作目录内的编辑和普通命令直接运行；已知危险的命令"
                "（sudo、递归删除、强制推送、硬重置）、工作目录外的编辑、破坏性的外部服务工具和代你发送会问你。"
                "model：规则定不下来的调用先交给对话所用的模型审查，每次多一次模型调用。",
    ),
    SettingSpec(
        key="sandbox.mode", path=("sandbox", "mode"), group="Sandbox",
        label="Sandbox mode", widget="enum", apply=APPLY_LIVE,
        label_zh="沙箱模式",
        help_zh="`off`（默认）不在沙箱中运行本地命令，除非对话中打开了 Sandbox 开关；`auto` 在平台或内核支持时对所有对话启用系统沙箱（macOS Seatbelt / Linux bwrap 或 Landlock / Windows WSL2）；`workspace-write` 强制启用系统原生沙箱，没有 WSL2 的 Windows 上只限制写入（工作目录和一个临时文件夹），不限制读取和网络；`danger-full-access` 以完整用户权限运行命令。实时生效。",
        default=sandbox_settings.MODE_OFF, choices=lambda: list(sandbox_settings.MODES),
        help="`off` (the default) runs local commands without a sandbox unless a "
             "conversation turns Sandbox on in its composer menu. "
             "`auto` confines local commands in every conversation when an "
             "OS sandbox backend is available (macOS sandbox-exec, Linux "
             "bubblewrap or kernel Landlock fallback, Windows WSL2 bubblewrap) "
             "and stays usable otherwise. "
             "`danger-full-access` runs local model-driven commands with "
             "your full user authority. "
             "`workspace-write` enforces the host-native sandbox, restricts writes "
             "to the working directory and configured roots, blocks the paths "
             "listed under Blocked read paths, and disables network. On Windows "
             "without WSL2 it limits writing only: to the working directory, "
             "configured roots and a temporary folder. Read per "
             "command, so a change applies to the next command everywhere "
             "— including background threads and spawned subprocesses.",
    ),
    SettingSpec(
        key="sandbox.writable_roots", path=("sandbox", "writable_roots"),
        group="Sandbox", label="Extra writable roots", widget="json",
        label_zh="额外可写目录",
        help_zh="除了工作目录外，沙箱命令允许写入的其他目录列表（JSON 数组，`~` 会自动展开）。",
        apply=APPLY_LIVE, default=[],
        validate=lambda v: (None if isinstance(v, list)
                            and all(isinstance(x, str) for x in v)
                            else "must be a JSON list of directory paths"),
        help="Directories a sandboxed command may write besides the "
             "working directory, as a JSON list. `~` is expanded.",
    ),
    SettingSpec(
        key="sandbox.deny_read", path=("sandbox", "deny_read"),
        group="Sandbox", label="Blocked read paths", widget="json",
        label_zh="禁止读取路径",
        help_zh="沙箱命令禁止读取的路径模式列表（JSON 数组），默认包含 SSH/AWS/Kube/OpenProgram 令牌与 .env 密钥文件。",
        apply=APPLY_LIVE, default=list(sandbox_settings.DEFAULT_DENY_READ),
        validate=lambda v: (None if isinstance(v, list)
                            and all(isinstance(x, str) for x in v)
                            else "must be a JSON list of glob patterns"),
        help="Globs a sandboxed command cannot read, as a JSON list. "
             "Ships loaded with the credential paths, because a command "
             "that reads a key can still deliver it without any network: "
             "the memory writer's output returns to a later session's "
             "context. `**` matches any depth; on Linux a pattern "
             "containing a wildcard in the middle has no equivalent and "
             "is skipped, since bubblewrap masks paths rather than "
             "matching them. Protect sensitive Linux content with an "
             "exact path or a directory-level deny whose prefix is "
             "concrete, such as `/absolute/path/to/secrets/**`; do not "
             "rely on `**/.env` there.",
    ),
    SettingSpec(
        key="sandbox.allow_read", path=("sandbox", "allow_read"),
        group="Sandbox", label="Re-opened read paths", widget="json",
        label_zh="重新放行读取的路径",
        help_zh="在更宽泛的 `sandbox.deny_read` 规则下例外放行的具体路径列表（JSON 数组）；无法重新放行 ~/.openprogram/auth 或 agentics 目录。",
        apply=APPLY_LIVE, default=[],
        validate=lambda v: (None if isinstance(v, list)
                            and all(isinstance(x, str) for x in v)
                            else "must be a JSON list of paths"),
        help="Concrete paths re-opened inside a wider sandbox.deny_read "
             "entry. Narrower path wins; an equally-specific deny still "
             "blocks. Cannot open ~/.openprogram/auth or the agentics "
             "directory.",
    ),
    SettingSpec(
        key="sandbox.deny_write", path=("sandbox", "deny_write"),
        group="Sandbox", label="Blocked write paths", widget="json",
        label_zh="禁止写入路径",
        help_zh="即使在工作目录内也禁止沙箱命令写入的路径模式列表（JSON 数组）。Shell 启动脚本、git hooks 与配置、编辑器任务目录和 OpenProgram 状态目录默认受保护。",
        apply=APPLY_LIVE, default=list(sandbox_settings.DEFAULT_DENY_WRITE),
        validate=lambda v: (None if isinstance(v, list)
                            and all(isinstance(x, str) for x in v)
                            else "must be a JSON list of glob patterns"),
        help="Globs a sandboxed command cannot write even inside the "
             "working directory, as a JSON list — the paths that arrange "
             "for code to run later outside the sandbox. Shell startup "
             "files, the repository's git hooks and config, editor task folders and "
             "OpenProgram's state folder are always blocked too. Empty "
             "otherwise.",
    ),
    SettingSpec(
        key="sandbox.network", path=("sandbox", "network"), group="Sandbox",
        label="Allow network inside the sandbox", widget="toggle",
        label_zh="允许沙箱内访问网络",
        help_zh="关闭时沙箱命令完全断网，防止读取本地信息后外泄；开启后允许安装包下载等所有出站网络请求。",
        apply=APPLY_LIVE, default=False,
        help="Off means a sandboxed command has no network at all, which "
             "is what stops anything it read from leaving the machine. "
             "Turn it on and sandboxed package downloads work again, along "
             "with every other outbound connection.",
    ),
    SettingSpec(
        key="sandbox.network_domains", path=("sandbox", "network_domains"), group="Sandbox",
        label="Allowed and denied network domains", widget="json", apply=APPLY_LIVE, default=None,
        label_zh="网络域名黑白名单",
        help_zh="可选的 macOS 域名映射，例如 {\"example.com\": \"allow\", \"*.example.org\": \"deny\"}。需先开启网络；null 保持普通放行，空对象拒绝所有出站。",
        validate=setting_rules.validator("sandbox.network_domains"),
        help="Optional macOS-only domain map, for example {\"example.com\": \"allow\", \"*.example.org\": \"deny\"}. "
             "Requires network enabled. Null preserves ordinary network mode; an empty map denies all. "
             "Deny wins. Only public HTTP port 80 and HTTPS CONNECT port 443 are supported. "
             "Commands cannot bypass the managed proxy; unsupported platforms fail closed.",
    ),
    SettingSpec(
        key="sandbox.pass_env", path=("sandbox", "pass_env"), group="Sandbox",
        label="Extra environment variables to pass", widget="json",
        label_zh="额外透传的环境变量",
        help_zh="沙箱命令默认仅继承 PATH、HOME、SHELL 等基础环境变量以隔离敏感 API 密钥；需要透传的额外变量名写在此 JSON 数组中。",
        apply=APPLY_LIVE, default=[],
        validate=lambda v: (None if isinstance(v, list)
                            and all(isinstance(x, str) for x in v)
                            else "must be a JSON list of variable names"),
        help="A sandboxed command inherits only PATH, HOME, SHELL, USER, "
             "LOGNAME, TERM, TMPDIR, TZ, PWD, LANG and LC_*, so API keys "
             "in your environment do not reach it. Name any additional "
             "variables here.",
    ),
    SettingSpec(
        key="sandbox.unavailable_policy", path=("sandbox", "unavailable_policy"),
        group="Sandbox", label="When the sandbox cannot run", widget="enum",
        label_zh="沙箱不可用时的策略",
        help_zh="当开启沙箱但当前平台缺少隔离后端时的处理方式：`refuse` 拒绝执行命令并说明原因；`warn` 降级为无沙箱运行并记录警告。",
        apply=APPLY_LIVE, default="refuse",
        choices=lambda: list(sandbox_settings.UNAVAILABLE_POLICY),
        help="What happens when the mode is on but the platform backend is "
             "missing or cannot create its required isolation. `refuse` "
             "fails the command and says why. `warn` "
             "runs it unsandboxed and logs a warning — convenient, and "
             "the reason a security setting can end up doing nothing "
             "without anyone noticing. The default is `refuse`.",
    ),
    SettingSpec(
        key="shell.windows_bash_path", path=("shell", "windows_bash_path"),
        group="Execution", label="Bash for commands on Windows", widget="text",
        apply=APPLY_LIVE, default="",
        validate=lambda v: None if isinstance(v, str) else "must be a path to bash.exe",
        help="The bash.exe commands, hooks and the environment block use on "
             "Windows, for a Git or MSYS2 installed where it is not found on "
             "its own. The environment variable OPENPROGRAM_GIT_BASH_PATH "
             "wins over this setting. A path that is not a file is passed "
             "over: the shell is looked for as usual and `openprogram "
             "doctor` says the path is not used. Ignored on macOS and Linux.",
    ),
    SettingSpec(
        key="telemetry.otel.enabled", path=("telemetry", "otel", "enabled"),
        group="Telemetry", label="Export OpenTelemetry", widget="toggle",
        apply=APPLY_NEXT_START, default=False,
        help="Off by default. On: each turn, model call and tool call is sent as an OpenTelemetry "
             "trace, with token, cost and tool metrics, over OTLP to the endpoint below or to "
             "OTEL_EXPORTER_OTLP_ENDPOINT. The environment variable OPENPROGRAM_ENABLE_TELEMETRY=1 "
             "turns it on as well; OTEL_SDK_DISABLED=true keeps it off. Prompts and tool "
             "content stay out unless the two switches below are on.",
    ),
    SettingSpec(
        key="telemetry.otel.endpoint", path=("telemetry", "otel", "endpoint"),
        group="Telemetry", label="OTLP endpoint", widget="text",
        apply=APPLY_NEXT_START, default="",
        validate=_validate_otlp_endpoint,
        help="The collector's base address, such as http://localhost:4318 for HTTP or "
             "http://localhost:4317 for gRPC; /v1/traces and /v1/metrics are added for HTTP. "
             "Empty uses OTEL_EXPORTER_OTLP_ENDPOINT, then the OpenTelemetry default on this computer.",
    ),
    SettingSpec(
        key="telemetry.otel.protocol", path=("telemetry", "otel", "protocol"),
        group="Telemetry", label="OTLP protocol", widget="enum",
        apply=APPLY_NEXT_START, default="auto",
        choices=lambda: ["auto", "http/protobuf", "grpc"],
        help="auto uses OTEL_EXPORTER_OTLP_PROTOCOL, then http/protobuf. gRPC needs the "
             "telemetry-grpc extra, which the App does not include.",
    ),
    SettingSpec(
        key="telemetry.otel.headers", path=("telemetry", "otel", "headers"),
        group="Telemetry", label="OTLP headers", widget="json",
        apply=APPLY_NEXT_START, default={}, secret=True,
        validate=_validate_otlp_headers,
        help="Headers sent with every export, such as an Authorization header. Empty "
             "uses OTEL_EXPORTER_OTLP_HEADERS. The values go only to the collector.",
    ),
    SettingSpec(
        key="telemetry.otel.log_user_prompts", path=("telemetry", "otel", "log_user_prompts"),
        group="Telemetry", label="Include prompt text", widget="toggle",
        apply=APPLY_NEXT_START, default=False,
        help="Off by default: a turn carries only the prompt's length. On: the prompt text, with "
             "secrets removed, is added to the turn's span.",
    ),
    SettingSpec(
        key="telemetry.otel.log_tool_details", path=("telemetry", "otel", "log_tool_details"),
        group="Telemetry", label="Include tool arguments and results", widget="toggle",
        apply=APPLY_NEXT_START, default=False,
        help="Off by default: a tool call carries its name, outcome, duration and result length. "
             "On: its arguments and result text, with secrets removed, are added to its span.",
    ),
    SettingSpec(
        key="editor.vim_mode", path=("editor", "vim_mode"), group="Editor",
        label="Vim keybindings in the prompt input", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="Off by default. On: the message input in the TUI and the Web "
             "composer edits like Vim, starting in INSERT mode; Esc switches "
             "to NORMAL mode and a NORMAL/INSERT label shows on the input. "
             "/vim turns it on or off.",
    ),
    SettingSpec(
        key="update.channel", path=("update", "channel"), group="Updates",
        label="Update channel", widget="enum", apply=APPLY_LIVE,
        default="stable", choices=_update_channels,
        help="Which line of releases `openprogram upgrade` follows. "
             "Managed installs use the latest stable GitHub Release; "
             "source checkouts use origin/main.",
    ),
]

_BY_KEY = {s.key: s for s in SETTINGS}


# dot-path access (openclaw-style, blocklist-guarded)


def _get_at(cfg: dict, path: tuple[str, ...], default: Any) -> Any:
    node: Any = cfg
    for k in path:
        if not isinstance(node, dict) or k not in node:
            return default
        node = node[k]
    return node if node is not None else default


def _set_at(cfg: dict, path: tuple[str, ...], value: Any) -> None:
    # Reject a blocked key ANYWHERE in the path, not only the segment being
    # traversed — a non-terminal __proto__/constructor/prototype must never
    # slip through if path construction is ever relaxed.
    for k in path:
        if k in _BLOCKED_KEYS:
            raise ValueError(f"blocked config key: {k}")
    node = cfg
    for k in path[:-1]:
        nxt = node.get(k)
        if not isinstance(nxt, dict):
            nxt = {}
            node[k] = nxt
        node = nxt
    node[path[-1]] = value


# public API


def get_settings(
    *,
    key_prefix: str | None = None,
    resolved_resources: Any | None = None,
) -> list[dict]:
    """Resolved current settings for every spec, ready to render.

    Reads the config once; each row carries its value, group, label,
    widget, apply mode, resolved choices (for enums), and help. Secret
    values are returned as a bool ``set`` flag, never the value.

    ``resolved_resources`` is one session's resolved resource limits
    (``runtime.jobs.resource_governance.resolve_resource_limits``); when
    given, each "Agent resources" row also carries its ``effective``
    value and ``source``.
    """
    cfg = user_config.read_config()
    rows: list[dict] = []
    for s in SETTINGS:
        if key_prefix is not None and not s.key.startswith(key_prefix):
            continue
        raw = _get_at(cfg, s.path, s.default_from(cfg) if s.default_from else s.default)
        row: dict = {
            "key": s.key,
            "group": s.group,
            "label": s.label,
            "widget": s.widget,
            "apply": s.apply,
            "help": s.help,
            "minimum": s.minimum if s.minimum is not None else (0 if s.widget == "number" else None),
        }
        # Only the settings a web page shows carry Chinese; the rest go without the two keys.
        if s.label_zh:
            row["label_zh"] = s.label_zh
        if s.help_zh:
            row["help_zh"] = s.help_zh
        if s.secret:
            row["set"] = bool(raw)
        elif s.widget == "json":
            # Serialized so the plain-text input renders/edits it as JSON.
            import json
            row["value"] = json.dumps(raw, ensure_ascii=False)
        else:
            row["value"] = raw
        if resolved_resources is not None and s.group == "Agent resources":
            resolved = resolved_resources.fields[s.key.rsplit(".", 1)[-1]]
            row["effective"] = resolved.effective
            row["source"] = resolved.source
        if s.choices is not None:
            try:
                row["choices"] = list(s.choices())
            except Exception:
                row["choices"] = []
        if s.choice_labels:
            row["choice_labels"] = {
                str(k): {"en": en, "zh": zh}
                for k, (en, zh) in s.choice_labels.items()
            }
        rows.append(row)

    # Providers are read-only status rows (✓ configured / ✗ not) with an
    # action — selecting one runs ``/login``. The provider status is cheap
    # (~1ms; env + which checks). The web already has a full Providers tab;
    # this is the at-a-glance status for the TUI/CLI.
    if key_prefix is not None:
        return rows
    try:
        for name, st in model_facts.provider_status().items():
            ok = bool(st.get("available"))
            rows.append({
                "key": f"providers.{name}",
                "group": "Providers",
                "label": name,
                "widget": "status",
                "apply": APPLY_LIVE,
                "help": f"{st.get('method', '')} · {'configured' if ok else 'not configured'}",
                "value": ok,
                "action": "/login",
            })
    except Exception:
        # The settings list still renders without the provider rows.
        _log.debug("provider status rows unavailable", exc_info=True)

    # Tools are dynamic — one live toggle per registered tool, ``on`` when
    # the user hasn't disabled it. Keyed ``tools.disabled.<name>`` so
    # set_setting can flip membership of ``tools.disabled``.
    try:
        from openprogram.state.facts.program import agent_tool_names
        disabled = set((cfg.get("tools", {}) or {}).get("disabled", []) or [])
        for name in sorted(agent_tool_names()):
            rows.append({
                "key": f"tools.disabled.{name}",
                "group": "Tools",
                "label": name,
                "widget": "toggle",
                "apply": APPLY_LIVE,
                "help": "",
                "value": name not in disabled,
            })
    except Exception:
        # The settings list still renders without the tool rows.
        _log.debug("tool toggle rows unavailable", exc_info=True)
    return rows


def setting_value(key: str) -> Any:
    """One setting's stored value, or its default when none is stored or
    the stored one is not valid for it (a hand-edited config)."""
    spec = _BY_KEY[key]
    cfg = user_config.read_config()
    default = spec.default_from(cfg) if spec.default_from else spec.default
    raw = _get_at(cfg, spec.path, default)
    try:
        value = _coerce(spec.widget, raw)
    except (TypeError, ValueError):
        return default
    if spec.validate is not None and spec.validate(value):
        return default
    if spec.widget == "enum" and spec.choices is not None and value not in spec.choices():
        return default
    return value


def setting_default(key: str) -> Any:
    """The setting's value while the user's config holds none."""
    spec = _BY_KEY[key]
    return spec.default_from(user_config.read_config()) if spec.default_from else spec.default


def forget_setting(key: str) -> None:
    """Remove the setting's stored value; its default holds again."""
    path = _BY_KEY[key].path

    def remove(cfg: dict) -> None:
        node: Any = cfg
        for part in path[:-1]:
            node = node.get(part)
            if not isinstance(node, dict):
                return
        node.pop(path[-1], None)

    user_config.update_config(remove)


def setting_is_stored(key: str) -> bool:
    """Whether the user's config holds a value for the setting."""
    return _get_at(user_config.read_config(), _BY_KEY[key].path, None) is not None


def auto_compact_tokens(window: int) -> int:
    """Where automatic compaction runs in a ``window``-token context, the
    reply's reserve counted in: at ``context.auto_compact_percent`` of it, or
    at ``context.auto_compact_token_limit`` where that is less."""
    share = window * int(setting_value("context.auto_compact_percent")) // 100
    limit = int(setting_value("context.auto_compact_token_limit") or 0)
    return min(share, limit) if limit else share


def set_setting(key: str, value: Any) -> dict:
    """Validate + persist one setting. Returns ``{applied, value[, note]}``
    on success or ``{error}`` on failure. ``applied`` is ``"live"`` or
    ``"next_start"``. Routes through the existing typed writer when one
    exists (``ui.*`` → ``set_ui_ports``), else a guarded dot-path write.
    """
    # Provider status rows are read-only (configure via /login or the web).
    if key.startswith("providers."):
        return {"error": "provider status is read-only — use /login or the Providers page"}

    # Dynamic per-tool toggles: ``on`` = enabled = not in tools.disabled.
    if key.startswith("tools.disabled."):
        name = key[len("tools.disabled."):]
        if not name:
            return {"error": "invalid tool key"}
        enable = _coerce("toggle", value)

        def _toggle_tool(cfg: dict) -> None:
            tools = cfg.setdefault("tools", {})
            disabled = set(tools.get("disabled", []) or [])
            disabled.discard(name) if enable else disabled.add(name)
            tools["disabled"] = sorted(disabled)

        user_config.update_config(_toggle_tool)
        return {"applied": APPLY_LIVE, "value": enable}

    spec = _BY_KEY.get(key)
    if spec is None:
        return {"error": f"unknown setting: {key}"}

    # Resource limits use an empty value for null/inherit. Cost stays a
    # decimal string at the API boundary; integer limits use normal numbers.
    try:
        if spec.key.startswith("agent.resource_limits.") and (
            value is None or (isinstance(value, str) and not value.strip())
        ):
            coerced = None
        elif spec.key == "agent.resource_limits.max_cost_usd":
            if not isinstance(value, str):
                raise ValueError("cost must be a decimal string")
            coerced = value.strip()
        else:
            coerced = _coerce(spec.widget, value)
    except (TypeError, ValueError):
        if spec.key == "security.outbound_url":
            return {
                "error": (
                    "Outbound URL security: "
                    "invalid outbound URL security configuration"
                )
            }
        return {"error": f"invalid value for {spec.label!r}: {value!r}"}

    if spec.validate is not None:
        err = spec.validate(coerced)
        if err:
            return {"error": f"{spec.label}: {err}"}

    if spec.widget == "enum" and spec.choices is not None:
        opts = list(spec.choices())
        if coerced not in opts:
            return {"error": f"{spec.label}: must be one of {', '.join(opts)}"}

    if spec.key == "memory.retrieval.method" and coerced in {
        "embedding", "hybrid",
    }:
        from openprogram.state.memory.retrieval.embedding import (
            default_model_is_available,
        )
        if not default_model_is_available():
            return {
                "error": (
                    f"{spec.label}: embedding model is not available locally"
                )
            }

    if spec.key in {"record_replay.mode", "record_replay.file"}:
        current = user_config.read_config().get("record_replay", {})
        candidate_mode = coerced if spec.key.endswith(".mode") else current.get("mode", "off")
        candidate_file = coerced if spec.key.endswith(".file") else current.get("file", "")
        if candidate_mode in {"record", "replay"} and not str(candidate_file).strip():
            return {"error": "record_replay.file is required when mode is record or replay"}
        if candidate_mode == "record" and (
            Path(str(candidate_file)).is_absolute()
            or "/" in str(candidate_file)
            or "\\" in str(candidate_file)
        ):
            return {"error": "record mode requires a managed recording ID"}

    if setting_rules.has(spec.key, "check"):
        candidate = user_config.read_config()
        _set_at(candidate, spec.path, coerced)
        err = setting_rules.check(spec.key, coerced, candidate)
        if err:
            return {"error": err}

    coerced = setting_rules.normalize(spec.key, coerced)

    # route to the typed writer that already owns this key, else dot-path
    if spec.key == "ui.web_port":
        preferences.set_ui_ports(web_port=coerced)
    elif spec.key == "ui.open_browser":
        preferences.set_ui_ports(open_browser=coerced)
    elif spec.key == "search.default_provider":
        preferences.write_search_default_provider(None if coerced == "auto" else coerced)
    else:
        user_config.update_config(lambda cfg: _set_at(cfg, spec.path, coerced))
    setting_rules.after_write(spec.key, coerced)

    result: dict = {"applied": spec.apply, "value": coerced}

    return result
