"""Set up the terminal this command runs in so Shift+Enter adds a new line.

The terminal UI inserts a new line on Shift+Enter or Alt+Enter and sends on
Enter. Terminals that speak the kitty keyboard protocol or xterm's
modifyOtherKeys (iTerm2, Ghostty, WezTerm, Kitty) report Shift+Enter on
their own, so nothing changes there. The others send a plain Enter for it
until their configuration maps it:

* VS Code, Cursor, Windsurf and VS Code Insiders: a ``shift+enter`` binding
  in the user ``keybindings.json`` that sends ``ESC [ 13 ; 2 u`` to the
  integrated terminal, the sequence a kitty-protocol terminal sends.
* Windows Terminal: the same as a ``sendInput`` action in ``settings.json``.
* Alacritty: a ``[[keyboard.bindings]]`` entry in ``alacritty.toml``.
* Terminal.app: cannot tell Shift+Enter from Enter at all; "Use Option as
  Meta key" in the default profile makes Option+Enter the new-line key.

Claude Code and GitHub Copilot CLI ship ``/terminal-setup`` with these
mappings. Like Copilot, this refuses to touch a file that already binds
Shift+Enter to something else or that it cannot parse; like Claude Code, it
lists every change before making one. :func:`plan` only reads; :func:`apply`
backs each file up beside itself and writes it, and the result names the
backup to restore. JSON files keep their comments: the entry is inserted as
text, not by re-serializing the file. A symlinked file is written through
the link.
"""
from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Optional

from openprogram.host._platform.language import tr
from openprogram.host._platform.filesystem import replace_file

#: What a kitty-protocol terminal sends for Shift+Enter; the TUI reads it as such.
SHIFT_ENTER = "\x1b[13;2u"
_SHIFT_ENTER_JSON = "\\u001b[13;2u"

#: Terminals whose own key reporting already gives Shift+Enter.
NATIVE = {"iterm2": "iTerm2", "ghostty": "Ghostty", "wezterm": "WezTerm", "kitty": "Kitty"}
#: VS Code family: terminal id -> (name, user folder name).
EDITORS = {
    "vscode": ("VS Code", "Code"),
    "vscode-insiders": ("VS Code Insiders", "Code - Insiders"),
    "cursor": ("Cursor", "Cursor"),
    "windsurf": ("Windsurf", "Windsurf"),
}
NAMES = {**NATIVE, **{k: v[0] for k, v in EDITORS.items()},
         "windows-terminal": "Windows Terminal", "alacritty": "Alacritty", "apple-terminal": "Terminal.app"}

TMUX_LINES = ("set -s extended-keys on", "set -as terminal-features 'xterm*:extkeys'")


@dataclass
class Change:
    """One edit to one configuration."""
    path: Path
    summary: str
    #: The file's whole new text; ``None`` for a change made through ``write``.
    text: Optional[str] = None
    write: Optional[Callable[[Path], None]] = None
    #: How to undo it when no backup file can (filled in by :func:`apply`).
    undo: str = ""


@dataclass
class Plan:
    terminal: Optional[str]
    name: str
    #: ``native`` | ``configured`` | ``changes`` | ``unsupported`` | ``refused``
    state: str
    message: str
    changes: list[Change] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


# Detection


def detect(env: Mapping[str, str]) -> Optional[str]:
    """Which terminal ``env`` belongs to, or ``None`` when it cannot be told."""
    program = env.get("TERM_PROGRAM", "")
    askpass = env.get("VSCODE_GIT_ASKPASS_MAIN", "").lower()
    if env.get("CURSOR_TRACE_ID") or "cursor" in askpass:
        return "cursor"
    if "windsurf" in askpass:
        return "windsurf"
    if program == "vscode" or env.get("VSCODE_GIT_IPC_HANDLE") or "code" in askpass:
        return "vscode-insiders" if "insiders" in askpass or "insider" in env.get("TERM_PROGRAM_VERSION", "") else "vscode"
    if program == "iTerm.app" or env.get("ITERM_SESSION_ID"):
        return "iterm2"
    if program == "ghostty" or env.get("GHOSTTY_RESOURCES_DIR"):
        return "ghostty"
    if program == "WezTerm" or env.get("WEZTERM_EXECUTABLE"):
        return "wezterm"
    if env.get("TERM") == "xterm-kitty" or env.get("KITTY_WINDOW_ID"):
        return "kitty"
    if program == "Apple_Terminal":
        return "apple-terminal"
    if env.get("WT_SESSION"):
        return "windows-terminal"
    if env.get("ALACRITTY_WINDOW_ID") or env.get("ALACRITTY_SOCKET") or env.get("TERM") == "alacritty":
        return "alacritty"
    return None


# Comment-preserving JSON


def _scan(text: str):
    """Yield ``(index, char, depth)`` for each structural character outside
    strings and comments of a JSON-with-comments document."""
    depth = 0
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            i += 1
            continue
        if text.startswith("//", i):
            end = text.find("\n", i)
            i = n if end < 0 else end
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                raise ValueError("unclosed block comment")
            i = end + 2
            continue
        if c in "[{":
            yield i, c, depth
            depth += 1
        elif c in "]}":
            depth -= 1
            yield i, c, depth
        elif c in ",:":
            yield i, c, depth
        i += 1


def _strip_jsonc(text: str) -> str:
    """The document without comments and trailing commas, for ``json.loads``."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            if j >= n:
                raise ValueError("unclosed string")
            out.append(text[i:j + 1])
            i = j + 1
        elif text.startswith("//", i):
            end = text.find("\n", i)
            i = n if end < 0 else end
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                raise ValueError("unclosed block comment")
            i = end + 2
        else:
            out.append(c)
            i += 1
    return re.sub(r",(\s*[\]}])", r"\1", "".join(out))


def parse_jsonc(text: str):
    return json.loads(_strip_jsonc(text)) if text.strip() else None


def _insert_first(text: str, open_at: int, entry: str, indent: str) -> str:
    """``text`` with ``entry`` as the first element of the array opening at ``open_at``."""
    rest = _strip_jsonc(text[open_at + 1:]).lstrip()
    empty = rest.startswith("]")
    item = "\n" + "\n".join(indent + line for line in entry.splitlines())
    return text[:open_at + 1] + item + ("\n" if empty else ",") + text[open_at + 1:]


def _root_array_start(text: str) -> int:
    for index, char, depth in _scan(text):
        if depth == 0:
            if char != "[":
                raise ValueError("not a JSON array")
            return index
    raise ValueError("no JSON array")


def _member_array_start(text: str, key: str) -> Optional[int]:
    """Where the root object's ``key`` array opens, ``None`` when it has none."""
    pattern = re.compile(r'"' + re.escape(key) + r'"\s*:\s*\[')
    structural = {index: (char, depth) for index, char, depth in _scan(text)}
    for match in pattern.finditer(text):
        bracket = match.end() - 1
        if structural.get(bracket) == ("[", 1):
            return bracket
    return None


def _still_parses(text: str, check: Callable[[object], bool]) -> bool:
    """Whether an edited document still reads, and reads as ``check`` expects."""
    try:
        return check(parse_jsonc(text))
    except ValueError:
        return False


# Files


def _backup_path(path: Path) -> Path:
    return path.with_name(f"{path.name}.openprogram-backup-{time.strftime('%Y%m%d-%H%M%S')}")


def _write_text(path: Path, text: str) -> None:
    """Write through a symlink, atomically, keeping the file's mode."""
    target = path.resolve() if path.is_symlink() else path
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = target.stat().st_mode & 0o777 if target.exists() else 0o644
    fd, temp = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.chmod(temp, mode)
        replace_file(temp, target)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None


def _restore_command(backup: Path, path: Path) -> str:
    if sys.platform == "win32":
        return f'copy "{backup}" "{path}"'
    return f"cp '{backup}' '{path}'"


# Per terminal


def _editor_keybindings(terminal: str, home: Path, env: Mapping[str, str]) -> Path:
    folder = EDITORS[terminal][1]
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support"
    elif sys.platform == "win32":
        base = Path(env.get("APPDATA") or home / "AppData" / "Roaming")
    else:
        base = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    return base / folder / "User" / "keybindings.json"


_EDITOR_ENTRY = (
    '{\n'
    '  "key": "shift+enter",\n'
    '  "command": "workbench.action.terminal.sendSequence",\n'
    f'  "args": {{ "text": "{_SHIFT_ENTER_JSON}" }},\n'
    '  "when": "terminalFocus"\n'
    '}'
)


def _plan_editor(terminal: str, home: Path, env: Mapping[str, str]) -> Plan:
    name = EDITORS[terminal][0]
    if env.get("SSH_CONNECTION") or env.get("SSH_TTY") or env.get("VSCODE_REMOTE_CONTAINERS_SESSION"):
        return Plan(terminal, name, "unsupported",
                    tr(f"This is a remote {name} session; its key bindings live on your own computer. "
                       f"Run this in {name}'s terminal there, or add the binding by hand:",
                       f"这是远程 {name} 对话，它的快捷键保存在你自己的电脑上。请在那台电脑的 {name} 终端里运行，或手动添加："
                       ) + f"\n{_EDITOR_ENTRY}")
    path = _editor_keybindings(terminal, home, env)
    text = _read(path)
    if text is None:
        new = "// Place your key bindings in this file to override the defaults\n[\n" \
              + "\n".join("  " + line for line in _EDITOR_ENTRY.splitlines()) + "\n]\n"
        return Plan(terminal, name, "changes", tr(f"{name} will send Shift+Enter to the terminal UI.",
                                                  f"{name} 会把 Shift+Enter 发送给终端界面。"),
                    [Change(path, tr("create it with a Shift+Enter binding for the integrated terminal",
                                     "创建文件，并为集成终端添加 Shift+Enter 绑定"), new)])
    try:
        bindings = parse_jsonc(text) or []
        if not isinstance(bindings, list):
            raise ValueError("not a JSON array")
        start = _root_array_start(text) if text.strip() else None
    except ValueError as exc:
        return Plan(terminal, name, "refused",
                    tr(f"{path} could not be read as a list of key bindings ({exc}). Fix it, then run this again.",
                       f"无法把 {path} 读取为快捷键列表（{exc}）。请修正后重新运行。"))
    for binding in bindings:
        if not isinstance(binding, dict) or str(binding.get("key", "")).lower() != "shift+enter":
            continue
        when = str(binding.get("when", ""))
        if when and "terminal" not in when.lower():
            continue  # an editor-only binding does not reach the terminal
        args = binding.get("args") if isinstance(binding.get("args"), dict) else {}
        if binding.get("command") == "workbench.action.terminal.sendSequence" and args.get("text") == SHIFT_ENTER:
            return Plan(terminal, name, "configured", tr(f"{name} already sends Shift+Enter to the terminal UI.",
                                                         f"{name} 已经会把 Shift+Enter 发送给终端界面。"))
        return Plan(terminal, name, "refused",
                    tr(f"{path} already binds Shift+Enter in the terminal to something else; it is left as it is. "
                       "Remove that binding and run this again, or keep it.",
                       f"{path} 已把终端里的 Shift+Enter 绑定到其他操作，未作更改。可以删除该绑定后重新运行，或保留它。"))
    new = _insert_first(text, start, _EDITOR_ENTRY, "  ") if start is not None else "[\n" + _EDITOR_ENTRY + "\n]\n"
    if not _still_parses(new, lambda value: isinstance(value, list) and len(value) == len(bindings) + 1):
        return Plan(terminal, name, "refused", tr(
            f"{path} could not be edited safely; add this binding by hand:", f"无法安全地编辑 {path}；请手动添加：") + f"\n{_EDITOR_ENTRY}")
    return Plan(terminal, name, "changes", tr(f"{name} will send Shift+Enter to the terminal UI.",
                                              f"{name} 会把 Shift+Enter 发送给终端界面。"),
                [Change(path, tr("add a Shift+Enter binding for the integrated terminal",
                                 "为集成终端添加 Shift+Enter 绑定"), new)])


def _windows_terminal_settings(env: Mapping[str, str]) -> list[Path]:
    local = env.get("LOCALAPPDATA")
    if not local:
        return []
    base = Path(local)
    return [base / "Packages" / "Microsoft.WindowsTerminal_8wekyb3d8bbwe" / "LocalState" / "settings.json",
            base / "Packages" / "Microsoft.WindowsTerminalPreview_8wekyb3d8bbwe" / "LocalState" / "settings.json",
            base / "Microsoft" / "Windows Terminal" / "settings.json"]


_WT_ENTRY = (
    '{\n'
    f'  "command": {{ "action": "sendInput", "input": "{_SHIFT_ENTER_JSON}" }},\n'
    '  "keys": "shift+enter"\n'
    '}'
)


def _plan_windows_terminal(env: Mapping[str, str]) -> Plan:
    name = NAMES["windows-terminal"]
    path = next((p for p in _windows_terminal_settings(env) if p.is_file()), None)
    if path is None:
        return Plan("windows-terminal", name, "unsupported",
                    tr("Windows Terminal's settings.json was not found. Open Windows Terminal once, then run this again.",
                       "没有找到 Windows Terminal 的 settings.json。请先打开一次 Windows Terminal，然后重新运行。"))
    text = _read(path) or ""
    try:
        settings = parse_jsonc(text) or {}
        if not isinstance(settings, dict):
            raise ValueError("not a JSON object")
    except ValueError as exc:
        return Plan("windows-terminal", name, "refused",
                    tr(f"{path} could not be read ({exc}). Fix it, then run this again.",
                       f"无法读取 {path}（{exc}）。请修正后重新运行。"))
    actions = settings.get("actions") if isinstance(settings.get("actions"), list) else []
    for action in actions:
        if not isinstance(action, dict) or str(action.get("keys", "")).lower() != "shift+enter":
            continue
        command = action.get("command") if isinstance(action.get("command"), dict) else {}
        if command.get("action") == "sendInput" and command.get("input") == SHIFT_ENTER:
            return Plan("windows-terminal", name, "configured", tr("Windows Terminal already sends Shift+Enter.",
                                                                   "Windows Terminal 已经会发送 Shift+Enter。"))
        return Plan("windows-terminal", name, "refused",
                    tr(f"{path} already binds Shift+Enter to something else; it is left as it is.",
                       f"{path} 已把 Shift+Enter 绑定到其他操作，未作更改。"))
    start = _member_array_start(text, "actions")
    if start is not None:
        new = _insert_first(text, start, _WT_ENTRY, "        ")
    else:
        root = next(index for index, char, depth in _scan(text) if depth == 0)
        block = '\n    "actions": [\n' + "\n".join("        " + line for line in _WT_ENTRY.splitlines()) + "\n    ],"
        new = text[:root + 1] + block + text[root + 1:]
    if not _still_parses(new, lambda value: isinstance(value, dict)
                         and len(value.get("actions") or []) == len(actions) + 1):
        return Plan("windows-terminal", name, "refused",
                    tr(f"{path} could not be edited safely; add this action by hand:", f"无法安全地编辑 {path}；请手动添加：")
                    + f"\n{_WT_ENTRY}")
    return Plan("windows-terminal", name, "changes", tr("Windows Terminal will send Shift+Enter to the terminal UI.",
                                                        "Windows Terminal 会把 Shift+Enter 发送给终端界面。"),
                [Change(path, tr("add a Shift+Enter sendInput action", "添加 Shift+Enter 的 sendInput 操作"), new)],
                [tr("Close every Windows Terminal window and open it again for the change to apply.",
                    "关闭所有 Windows Terminal 窗口并重新打开后生效。")])


def _alacritty_config(home: Path, env: Mapping[str, str]) -> Path:
    if sys.platform == "win32":
        return Path(env.get("APPDATA") or home / "AppData" / "Roaming") / "alacritty" / "alacritty.toml"
    base = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
    return base / "alacritty" / "alacritty.toml"


_ALACRITTY_ENTRY = (
    "\n# Added by openprogram terminal-setup: Shift+Enter adds a new line.\n"
    "[[keyboard.bindings]]\n"
    'key = "Enter"\n'
    'mods = "Shift"\n'
    'chars = "\\u001b[13;2u"\n'
)


def _plan_alacritty(home: Path, env: Mapping[str, str]) -> Plan:
    import tomllib

    name = NAMES["alacritty"]
    path = _alacritty_config(home, env)
    text = _read(path)
    if text is None and (path.parent / "alacritty.yml").is_file():
        return Plan("alacritty", name, "unsupported",
                    tr(f"Alacritty reads {path.parent / 'alacritty.yml'}, the old format this does not edit. "
                       "Run `alacritty migrate` to turn it into alacritty.toml, then run this again.",
                       f"Alacritty 使用旧格式的 {path.parent / 'alacritty.yml'}，此命令不编辑它。"
                       "请先运行 `alacritty migrate` 转换为 alacritty.toml，然后重新运行。"))
    if text is not None:
        try:
            config = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            return Plan("alacritty", name, "refused", tr(f"{path} could not be read ({exc}). Fix it, then run this again.",
                                                         f"无法读取 {path}（{exc}）。请修正后重新运行。"))
        bindings = (config.get("keyboard") or {}).get("bindings") or []
        for binding in bindings if isinstance(bindings, list) else []:
            if not isinstance(binding, dict) or str(binding.get("key", "")).lower() not in ("enter", "return"):
                continue
            if str(binding.get("mods", "")).replace(" ", "").lower() != "shift":
                continue
            if binding.get("chars") == SHIFT_ENTER:
                return Plan("alacritty", name, "configured", tr("Alacritty already sends Shift+Enter.",
                                                                "Alacritty 已经会发送 Shift+Enter。"))
            return Plan("alacritty", name, "refused",
                        tr(f"{path} already binds Shift+Enter to something else; it is left as it is.",
                           f"{path} 已把 Shift+Enter 绑定到其他操作，未作更改。"))
    new = (text or "") + ("" if not text or text.endswith("\n") else "\n") + _ALACRITTY_ENTRY
    try:
        tomllib.loads(new)
    except tomllib.TOMLDecodeError:
        # The bindings are written inline (``bindings = [...]``), which a
        # ``[[keyboard.bindings]]`` table cannot extend.
        return Plan("alacritty", name, "refused",
                    tr(f"{path} lists its key bindings in a way this cannot extend; add this entry to them by hand:\n",
                       f"{path} 中快捷键的写法无法自动扩展；请手动添加这一项：\n") +
                    '{ key = "Enter", mods = "Shift", chars = "\\u001b[13;2u" }')
    return Plan("alacritty", name, "changes", tr("Alacritty will send Shift+Enter to the terminal UI.",
                                                 "Alacritty 会把 Shift+Enter 发送给终端界面。"),
                [Change(path, tr("add a Shift+Enter key binding", "添加 Shift+Enter 绑定"), new)],
                [tr("Alacritty reloads its configuration on its own; open a new window if it does not.",
                    "Alacritty 会自动重新加载配置；如果没有，请打开新窗口。")])


Runner = Callable[..., subprocess.CompletedProcess]


def _defaults(runner: Runner, *args: str, input: Optional[bytes] = None) -> subprocess.CompletedProcess:
    return runner(["defaults", *args], input=input, capture_output=True, check=False)


def _plan_apple_terminal(runner: Runner) -> Plan:
    name = NAMES["apple-terminal"]
    exported = _defaults(runner, "export", "com.apple.Terminal", "-")
    if exported.returncode != 0 or not exported.stdout:
        return Plan("apple-terminal", name, "unsupported", tr("Terminal.app's settings could not be read.",
                                                              "无法读取 Terminal.app 的设置。"))
    try:
        prefs = plistlib.loads(exported.stdout)
    except Exception as exc:  # noqa: BLE001 - plistlib raises several kinds
        return Plan("apple-terminal", name, "refused", tr(f"Terminal.app's settings could not be read ({exc}).",
                                                          f"无法读取 Terminal.app 的设置（{exc}）。"))
    profile = prefs.get("Default Window Settings") or "Basic"
    windows = prefs.get("Window Settings") if isinstance(prefs.get("Window Settings"), dict) else {}
    current = windows.get(profile) if isinstance(windows.get(profile), dict) else {}
    if current.get("useOptionAsMetaKey") is True:
        return Plan("apple-terminal", name, "configured",
                    tr(f"The {profile} profile already uses Option as Meta: Option+Enter adds a new line. "
                       "Terminal.app sends Shift+Enter as a plain Enter, so Shift+Enter cannot.",
                       f"描述文件 {profile} 已把 Option 用作 Meta 键：Option+Enter 换行。"
                       "Terminal.app 把 Shift+Enter 当作普通 Enter 发送，因此 Shift+Enter 不能换行。"))
    original = exported.stdout

    def write(backup: Path) -> None:
        backup.write_bytes(original)
        fresh = plistlib.loads(_defaults(runner, "export", "com.apple.Terminal", "-").stdout)
        fresh.setdefault("Window Settings", {}).setdefault(profile, {})["useOptionAsMetaKey"] = True
        done = _defaults(runner, "import", "com.apple.Terminal", "-", input=plistlib.dumps(fresh))
        if done.returncode != 0:
            raise OSError((done.stderr or b"").decode(errors="replace").strip() or "defaults import failed")

    change = Change(Path("com.apple.Terminal"), f'turn on "Use Option as Meta key" in the {profile} profile',
                    write=write)
    return Plan("apple-terminal", name, "changes",
                tr("Terminal.app sends Shift+Enter as a plain Enter, so it cannot add a new line there. "
                   "With Option as Meta, Option+Enter adds one instead.",
                   "Terminal.app 把 Shift+Enter 当作普通 Enter 发送，因此不能用它换行。把 Option 用作 Meta 键后，可以用 Option+Enter 换行。"),
                [change],
                [tr("Option then no longer types special characters such as é or ©; "
                    "the Option+letter shortcuts of the terminal UI work instead.",
                    "之后 Option 不再输入 é、© 等特殊字符；终端界面的 Option+字母快捷键可以使用。"),
                 tr("Open a new Terminal window for the change to apply.", "打开新的“终端”窗口后生效。")])


def _tmux_notes(env: Mapping[str, str]) -> list[str]:
    if not env.get("TMUX"):
        return []
    return [tr("Inside tmux, Shift+Enter also needs tmux to pass extended keys on. Add to ~/.tmux.conf:\n",
               "在 tmux 中，还需要让 tmux 传递扩展按键。请在 ~/.tmux.conf 中添加：\n")
            + "\n".join(f"  {line}" for line in TMUX_LINES)
            + tr("\nthen run `tmux source-file ~/.tmux.conf`.", "\n然后运行 `tmux source-file ~/.tmux.conf`。")]


def plan(env: Optional[Mapping[str, str]] = None, *, home: Optional[Path] = None,
         terminal: Optional[str] = None, runner: Runner = subprocess.run) -> Plan:
    """What setting up ``terminal`` (detected from ``env`` when not named) would change."""
    env = os.environ if env is None else env
    home = Path(home or env.get("HOME") or Path.home())
    terminal = terminal or detect(env)
    notes = _tmux_notes(env)
    if terminal is None:
        inside = tr(" (tmux hides which terminal runs it; name it with --terminal)",
                    "（tmux 隐藏了所在的终端；请用 --terminal 指定）") if env.get("TMUX") else ""
        result = Plan(None, tr("this terminal", "此终端"), "unsupported",
                      tr(f"Could not tell which terminal this is{inside}. Alt+Enter adds a new line in any terminal. Supported: ",
                         f"无法判断这是哪个终端{inside}。Alt+Enter 在任何终端中都可以换行。支持：")
                      + ", ".join(sorted(NAMES)) + tr(".", "。"))
    elif terminal in NATIVE:
        result = Plan(terminal, NATIVE[terminal], "native",
                      tr(f"{NATIVE[terminal]} reports Shift+Enter on its own; nothing needs to change.",
                         f"{NATIVE[terminal]} 本身支持 Shift+Enter，无需更改。"))
    elif terminal in EDITORS:
        result = _plan_editor(terminal, home, env)
    elif terminal == "windows-terminal":
        result = _plan_windows_terminal(env)
    elif terminal == "alacritty":
        result = _plan_alacritty(home, env)
    elif terminal == "apple-terminal":
        result = _plan_apple_terminal(runner)
    else:
        result = Plan(terminal, terminal, "unsupported",
                      tr(f"Unknown terminal {terminal!r}. Supported: ", f"未知终端 {terminal!r}。支持：")
                      + ", ".join(sorted(NAMES)) + tr(".", "。"))
    result.notes = [*result.notes, *notes]
    return result


def apply(result: Plan) -> Plan:
    """Make ``result``'s changes, each after a backup; fills in each change's undo."""
    for change in result.changes:
        backup = _backup_path(change.path if change.write is None
                              else Path.home() / "Library" / "Preferences" / "com.apple.Terminal.plist")
        if change.write is not None:
            backup.parent.mkdir(parents=True, exist_ok=True)
            change.write(backup)
            change.undo = f"defaults import com.apple.Terminal '{backup}'"
            continue
        target = change.path.resolve() if change.path.is_symlink() else change.path
        if target.exists():
            backup = _backup_path(target)
            shutil.copy2(target, backup)
            change.undo = _restore_command(backup, target)
        else:
            change.undo = f"delete {target}"
        _write_text(change.path, change.text or "")
    return result


def render(result: Plan, *, applied: bool = False, apply_hint: str = "") -> str:
    """The plan or its outcome as text."""
    lines = [tr(f"Terminal: {result.name}", f"终端：{result.name}"), result.message]
    if result.changes:
        lines.append("")
        lines.append(tr("Changed:", "已更改：") if applied else tr("Will change:", "将更改："))
        for change in result.changes:
            if applied and not change.undo:
                continue  # not reached
            where = change.path if change.write is None else tr("Terminal.app settings", "Terminal.app 的设置")
            lines.append(tr(f"  - {where}: ", f"  - {where}：") + change.summary)
            if applied and change.undo:
                lines.append(tr("    Undo: ", "    撤销：") + change.undo)
        if not applied:
            lines.append(tr("  Each file is backed up beside itself first.", "  更改之前会在原位置备份每个文件。"))
            if apply_hint:
                lines.append("")
                lines.append(apply_hint)
    for note in result.notes:
        lines.extend(["", note])
    return "\n".join(lines)


def run(*, apply_changes: bool, terminal: Optional[str] = None, env: Optional[Mapping[str, str]] = None,
        apply_hint: str = "") -> tuple[int, str]:
    """``(exit code, text)`` of one run, for the CLI and ``/terminal-setup`` alike."""
    apply_hint = apply_hint or tr("Run `openprogram terminal-setup --apply` to make these changes.",
                                  "运行 `openprogram terminal-setup --apply` 进行这些更改。")
    if terminal is not None and terminal not in NAMES:
        return 2, tr(f"Unknown terminal {terminal!r}. Choose one of: {', '.join(sorted(NAMES))}.",
                     f"未知终端 {terminal!r}。可选：{'、'.join(sorted(NAMES))}。")
    result = plan(env, terminal=terminal)
    if not apply_changes or result.state != "changes":
        return (1 if result.state == "refused" else 0), render(result, apply_hint=apply_hint)
    try:
        apply(result)
    except OSError as exc:
        return 1, render(result, applied=True) + tr(f"\n\nStopped before the rest: {exc}", f"\n\n其余更改未完成：{exc}")
    return 0, render(result, applied=True)


__all__ = ["Change", "NAMES", "Plan", "SHIFT_ENTER", "apply", "detect", "parse_jsonc", "plan", "render", "run"]
