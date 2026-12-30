"""What two computers can have in common, one item at a time.

An item is one setting, skill, command, MCP server, instruction file, model
service or key. Its ``content`` is JSON both computers read the same way and
its ``digest`` says whether they have the same one. An item that cannot be
the same on both is ``held`` with the reason, and stays where it is.

Secrets are never in an item of another kind: a server's or a service's are
an item of the kind ``keys``, which the person switches on by itself, and a
text that holds one is held while keys are not shared.

Which setting is shared and which belongs to the computer it is set on is
said here, key by key or by the part of the name before a dot; a contract
test fails for a new setting that neither list names.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import shutil
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Optional
from urllib.parse import urlsplit

from openprogram.state import paths

_log = logging.getLogger(__name__)

SETTINGS, SKILLS, COMMANDS, MCP = "settings", "skills", "commands", "mcp"
INSTRUCTIONS, MODELS, KEYS = "instructions", "models", "keys"
#: In the order they are written: a setting may name an output style, a key belongs to a server or a service.
KINDS = (MCP, SKILLS, COMMANDS, INSTRUCTIONS, MODELS, KEYS, SETTINGS)
#: Shared from the start; keys only once the person says so.
DEFAULT_KINDS = (SETTINGS, SKILLS, COMMANDS, MCP, INSTRUCTIONS, MODELS)

SHARED_SETTINGS = (
    "agent.", "auto_model.", "compare.", "computer_use.ask_on_sensitive_pages",
    "computer_use.refused_apps", "context.", "documents.", "editor.", "execution.auto_resume_window_seconds",
    "execution.code_change_policy", "execution.file_snapshots", "execution.instant_steer",
    "execution.trash_retention_days", "hooks", "interface.language", "interface.view", "knowledge.", "limits.", "live_control.", "memory.", "model_fallback.", "models.",
    "privacy.", "projects.", "research.", "search.", "security.injection_keywords_escalate", "sessions.", "skills.", "tools.", "tts.",
    "voice.language",
)
#: Of the computer they are set on: its network, disk, screen, sandbox, programs and what it allows others.
OWN_SETTINGS = (
    "backup.", "computer_use.", "execution.", "harnesses.", "interface.", "mcp_server.", "memory.backend", "mesh.",
    "own_computers.", "record_replay.", "sandbox.", "security.", "shell.", "skills.install_scan_policy", "storage.", "telemetry.", "ui.", "update.", "usage.",
    "voice.", "web.",
)
_RULES, _DISABLED, _SHORTCUTS, _SKILLS_OFF = "tools.permission_rules", "tools.disabled", "keybindings", "skills.disabled"
_EXTRA = {_RULES: ("Permission rules", "权限规则"), _DISABLED: ("Tools switched off", "关闭的工具"),
          _SKILLS_OFF: ("Skills switched off", "关闭的技能"), _SHORTCUTS: ("Keyboard shortcuts", "键盘快捷键")}

#: Also a secret by its last word: ``PGPASSWORD`` has no mark before it, ``MYSQL_PWD`` a short one.
_SECRET_NAME = re.compile(r"(?i)(?:password|passwd|passphrase|passcode|secret|token|apikey|credentials?|authorization|cookie"
                          r"|(?:^|[-_])(?:pwd|pass|pw|auth))$")
_QUOTES = "\"'`,;()[]{}"
#: ``name=value`` and ``name: value``, also inside a longer text; the value without its quotes.
_GIVEN = re.compile(r"""([A-Za-z][\w.-]*)["']?\s*[=:]\s*["']?([^\s"',;&]*)""")
#: Programs with a short option for the password, that option, and whether it also takes the next word;
#: after ``mysql -p`` that is the database. ``login`` is that of ``docker``, ``helm`` and ``az``.
_PASSWORD_OPTIONS = (
    (re.compile(r"mysql(?:dump|admin|import|check|show|slap|binlog|pump|sh)?|mariadb(?:-\w+)?"), "-p", False),
    (re.compile(r"sshpass|mycli|mongo(?:sh|dump|restore|import|export|stat|top|files)?|cqlsh|cypher-shell|login"), "-p", True),
    (re.compile(r"sqlcmd|bcp|mssql-cli"), "-P", True),
    (re.compile(r"redis-cli|valkey-cli"), "-a", True),
    (re.compile(r"ldap\w+"), "-w", True),
)

#: Longer texts and skills stay on their computer.
MAX_TEXT_BYTES = 1024 * 1024
_SHOWN = 160


class Refused(Exception):
    """An item that cannot be written here; ``reason`` is a code of :data:`REASONS`."""

    def __init__(self, reason: str, message: str = "") -> None:
        super().__init__(message or reason)
        self.reason, self.message = reason, message


class Unreadable(Exception):
    """The file that holds the items of a kind cannot be read, which says nothing about whether they are gone."""


#: Why an item stays on its computer, in English and in Chinese.
REASONS: dict[str, tuple[str, str]] = {
    "key_inside": ("holds a key; it goes along once keys are shared", "含有密钥；共享密钥后才会一起同步"),
    "project_only": ("belongs to projects of that computer", "属于那台电脑上的项目"),
    "paired_sign_in": ("uses the sign-in of that computer at another OpenProgram", "使用那台电脑在另一个 OpenProgram 的登录状态"),
    "local_service": ("is a service that runs on that computer", "是在那台电脑上运行的服务"),
    "too_large": ("is too large", "过大"),
    "unreadable": ("cannot be read", "无法读取"),
    "program_missing": ("starts a program the other computer does not have at that place", "它启动的程序在另一台电脑的该位置不存在"),
    "folder_missing": ("starts in a folder the other computer does not have", "它的起始文件夹在另一台电脑上不存在"),
    "bad_name": ("has a name the other computer's system does not allow", "另一台电脑的系统不允许这个名称"),
    "name_taken": ("has a name something else uses on the other computer", "这个名称在另一台电脑上已被其他内容使用"),
    "invalid": ("is not accepted by the other computer", "另一台电脑不接受它"),
    "unknown": ("is a setting only the newer OpenProgram of the two has", "是两台中较新的 OpenProgram 才有的设置"),
    "apart": ("was kept different by you", "由你保留为不同"),
    "changed": ("changed while it was being written, and waits for the next time", "写入期间有改动，等待下一次同步"),
    "failed": ("could not be written", "无法写入"),
}


@dataclass
class Item:
    kind: str
    name: str
    content: Any
    label: str = ""
    label_zh: str = ""
    #: What a person sees of the content in a list.
    shown: str = ""
    held: str = ""
    #: What of it is a secret and is left out.
    secrets: tuple[str, ...] = ()

    @property
    def id(self) -> str:
        return f"{self.kind}/{self.name}"

    @property
    def digest(self) -> str:
        return digest(self.content)

    def listed(self) -> dict[str, Any]:
        row = {"digest": self.digest, "label": self.label or self.name, "shown": self.shown}
        if self.label_zh:
            row["label_zh"] = self.label_zh
        if self.held:
            row["held"] = self.held
        if self.secrets:
            row["secrets"] = list(self.secrets)
        return row


def digest(content: Any) -> str:
    if content is None:
        return ""
    files = content.get("files") if isinstance(content, dict) else None
    if isinstance(files, dict) and "SKILL.md" in files:
        # Which file may be run is not known on Windows, so it is no difference.
        content = {name: file.get("data") for name, file in files.items()}
    return hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def size_of(content: Any) -> int:
    """About how many bytes it takes in a request."""
    if isinstance(content, dict) and isinstance(content.get("files"), dict):
        return 200 + sum(len(path) + len(file.get("data") or "") + 40 for path, file in content["files"].items())
    return 200 + len(content if isinstance(content, str) else json.dumps(content))


def split_id(ident: str) -> tuple[str, str]:
    kind, _, name = str(ident).partition("/")
    if kind not in _KINDS or not name:
        raise ValueError(f"not an item: {ident!r}")
    return kind, name


def _listed_in(key: str, names: Iterable[str]) -> int:
    """How much of ``key`` the closest entry of ``names`` says, 0 for none."""
    return max((len(name) for name in names if key == name or name.endswith(".") and key.startswith(name)), default=0)


def is_shared_setting(key: str) -> Optional[bool]:
    """Whether both computers have it in common; ``None`` when neither list names it."""
    shared, own = _listed_in(key, SHARED_SETTINGS), _listed_in(key, OWN_SETTINGS)
    return None if not shared and not own else shared > own


def known_settings() -> list[str]:
    """The settings this version can share: one only the other version has is no item that was removed here."""
    from openprogram.state import settings
    return [*(spec.key for spec in settings.SETTINGS if not spec.secret and is_shared_setting(spec.key)), *_EXTRA]


def _readable(path: Path, held: Any) -> None:
    """Raise when ``path`` holds something that is no JSON and has no good copy, so that ``held`` is empty."""
    from openprogram.state.files.last_good import is_valid_json

    if held:
        return
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise Unreadable(path.name) from exc
    if raw.strip() and not is_valid_json(raw):
        raise Unreadable(path.name)


def _config() -> dict[str, Any]:
    from openprogram.state.user.config import get_config_path, read_config

    config = read_config()
    _readable(get_config_path(), config)
    return config


def _server_configs() -> list[Any]:
    from openprogram.extensions.mcp.config import get_config_path, load_configs

    configs = load_configs(include_disabled=True)
    _readable(get_config_path(), configs)
    return configs


def _has_secret(text: str) -> bool:
    from openprogram.state.secrets.shapes import find_secrets
    return bool(find_secrets(text))


def _names_secret(name: str) -> bool:
    """Whether what goes by this name is a secret, however plain it looks: ``API_KEY``, ``PGPASSWORD``, ``MYSQL_PWD``."""
    from openprogram.state.secrets.removal import is_secret_field_name
    return is_secret_field_name(name) or bool(_SECRET_NAME.search(name))


def _command_has_secret(text: str) -> bool:
    """Whether a command, an address or a connection text gives a value to a name of a secret: ``--password x``,
    ``PASSWORD=x``, ``Authorization: x``, or to the password option of a program: ``mysql -px``. A reference such as ``${DB_PASSWORD}`` is none."""
    from openprogram.operations.app_import.servers import looks_secret

    if looks_secret(text) or any(looks_secret(word) for word in text.split()):
        return True
    given = [(found[1], found[2]) for found in _GIVEN.finditer(text)]
    words = [word.strip(_QUOTES) for word in text.split()]
    given += [(word.lstrip("-"), value) for word, value in zip(words, words[1:])
              if word.startswith("-") and "$" not in word and not value.startswith("-")]
    return any(_is_given(value) and _names_secret(name) for name, value in given) or any(map(_is_given, _short_passwords(words)))


def _is_given(value: str) -> bool:
    return bool(value) and not value.startswith(("$", "%"))


def _short_passwords(words: list[str]) -> Iterator[str]:
    """What the words of a command give to the password option of a program before it (``_PASSWORD_OPTIONS``)."""
    options: dict[str, bool] = {}
    for at, word in enumerate(words):
        if options.get(word) and at + 1 < len(words) and not words[at + 1].startswith("-"):
            yield words[at + 1]
        elif word[:2] in options:
            yield word[2:].lstrip("=" + _QUOTES + "\\")
        program = re.split(r"[\\/]", word)[-1].removesuffix(".exe")
        options.update({option: next_word for names, option, next_word in _PASSWORD_OPTIONS if names.fullmatch(program)})


def _short(text: str) -> str:
    from openprogram.state.secrets.removal import remove_secrets
    line = " ".join(remove_secrets(text[:2000]).split())
    return line[:_SHOWN] + ("…" if len(line) > _SHOWN else "")


# --- settings ---------------------------------------------------------------------

class _Settings:
    def read(self, keys: bool) -> Iterator[Item]:
        from openprogram.extensions.skills.loader import disabled_names
        from openprogram.state import settings
        from openprogram.state.user.keybindings import KeybindingsError, read_overrides

        config = _config()
        for spec in settings.SETTINGS:
            if spec.secret or not is_shared_setting(spec.key):
                continue
            value = settings._get_at(config, spec.path, None)
            if value is not None:
                yield self._item(spec.key, value, spec.label, spec.label_zh, keys)
        tools = config.get("tools") if isinstance(config.get("tools"), dict) else {}
        for name, value in ((_RULES, tools.get("permission_rules")), (_DISABLED, tools.get("disabled"))):
            if value:
                yield self._item(name, value, *_EXTRA[name], keys)
        skills_off = sorted(disabled_names())
        if skills_off:
            yield self._item(_SKILLS_OFF, skills_off, *_EXTRA[_SKILLS_OFF], keys)
        try:
            shortcuts = read_overrides()
        except KeybindingsError:
            yield Item(SETTINGS, _SHORTCUTS, None, *_EXTRA[_SHORTCUTS], held="unreadable")
            return
        if shortcuts:
            yield self._item(_SHORTCUTS, shortcuts, *_EXTRA[_SHORTCUTS], keys)

    @staticmethod
    def _item(name: str, value: Any, label: str, label_zh: str, keys: bool) -> Item:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        # Hooks and permission rules hold commands.
        inside = name in ("hooks", _RULES) and _command_has_secret(text)
        held = "key_inside" if not keys and (inside or _has_secret(text)) else ""
        return Item(SETTINGS, name, value, label, label_zh, "" if inside else _short(text), held)

    def write(self, name: str, content: Any) -> None:
        from openprogram.state import settings
        from openprogram.state.user.config import update_config

        if name == _SHORTCUTS:
            from openprogram.state.user.keybindings import read_overrides, update_overrides
            wanted = content if isinstance(content, dict) else {}
            update_overrides({**{key: None for key in read_overrides() if key not in wanted}, **wanted})
            return
        self.check(name, content)
        if name == _SKILLS_OFF:
            from openprogram.extensions.skills.loader import replace_disabled_names
            replace_disabled_names(str(skill) for skill in content or ())
            return
        if name in _EXTRA:
            key = name.partition(".")[2]
            if content is not None and not isinstance(content, dict if name == _RULES else list):
                raise Refused("invalid")

            def put(config: dict) -> None:
                tools = config.setdefault("tools", {})
                if content is None:
                    tools.pop(key, None)
                else:
                    tools[key] = content
            update_config(put)
            return
        if name not in settings._BY_KEY or settings._BY_KEY[name].secret or not is_shared_setting(name):
            raise Refused("invalid", f"this version has no setting {name}")
        if content is None:
            settings.forget_setting(name)
            return
        answer = settings.set_setting(name, content)
        if answer.get("error"):
            raise Refused("invalid", str(answer["error"]))

    def check(self, name: str, content: Any) -> None:
        from openprogram.state import settings
        if name not in _EXTRA and name not in settings._BY_KEY:
            raise Refused("invalid", f"this version has no setting {name}")
        if name == _SKILLS_OFF and content is not None and not isinstance(content, list):
            raise Refused("invalid")
        if name == "hooks" and isinstance(content, dict) and (program := _missing_program(content)):
            raise Refused("program_missing", program)


def _missing_program(hooks: dict[str, Any]) -> str:
    """The first program a hook names by its whole path that this computer does not have there, or its shell."""
    for entries in hooks.values():
        for entry in entries if isinstance(entries, list) else ():
            if not isinstance(entry, dict) or entry.get("enabled") is False:
                continue
            if entry.get("shell") == "powershell" and not entry.get("args") and not (shutil.which("pwsh") or shutil.which("powershell")):
                return "PowerShell"
            args, command = entry.get("args"), str(entry.get("command") or "").strip()
            if isinstance(args, list) and args:
                program = str(args[0])
            else:
                quote = command[:1] if command[:1] in ("'", '"') else ""
                program = command[1:].partition(quote)[0] if quote else command.partition(" ")[0]
            place = Path(program).expanduser() if program.startswith("~") else Path(program)
            # The shell of a hook on Windows is Git Bash, which has folders of its own and names a drive "/c/".
            of_bash = os.name == "nt" and program.startswith("/") and (
                program.startswith(("/bin/", "/usr/", "/mingw64/")) or program[2:3] == "/")
            if (_absolute(program) or program.startswith("~/")) and not of_bash and not place.exists():
                return program
    return ""


# --- files -------------------------------------------------------------------------

def _names_allowed(root: Path, relative: str) -> Path:
    """``relative`` below ``root``; refused where this system names the file otherwise or has another case of it,
    and where a link leads to a file or folder that is kept somewhere else."""
    from openprogram.host._platform.filesystem import is_directory_link, name_kept_by_windows

    parts = PurePosixPath(relative).parts
    if not parts or PurePosixPath(relative).is_absolute() or ".." in parts:
        raise Refused("bad_name")
    place = root
    for part in parts:
        if name_kept_by_windows(part) != part or "\\" in part:
            raise Refused("bad_name")
        try:
            others = [entry.name for entry in place.iterdir()]
        except OSError:
            others = []
        if part not in others and any(name.casefold() == part.casefold() for name in others):
            raise Refused("name_taken")
        place /= part
        if place.is_symlink() or is_directory_link(place):
            raise Refused("name_taken", str(place))
    return place


class _Texts:
    """Markdown files below one folder."""

    def __init__(self, kind: str, prefix: str = "") -> None:
        self.kind, self.prefix = kind, prefix

    def root(self) -> Path:
        return paths.get_state_dir() / "commands"

    def _files(self) -> Iterator[tuple[str, Path]]:
        from openprogram.host._platform.filesystem import is_directory_link

        root = self.root()
        if not root.is_dir() or is_directory_link(root):
            return
        for folder, folders, names in os.walk(root):
            folders[:] = sorted(name for name in folders if not is_directory_link(Path(folder) / name))
            for name in sorted(names):
                path = Path(folder) / name
                if name.lower().endswith(".md") and not path.is_symlink():
                    yield self.prefix + path.relative_to(root).as_posix(), path

    def read(self, keys: bool) -> Iterator[Item]:
        for name, path in self._files():
            yield self._item(name, path, keys)

    def _item(self, name: str, path: Path, keys: bool) -> Item:
        from openprogram.state.files.text_encoding import text_or_none

        try:
            large = path.stat().st_size > MAX_TEXT_BYTES
            text = None if large else text_or_none(path)
        except OSError:
            large, text = False, None
        if text is None:
            return Item(self.kind, name, None, held="too_large" if large else "unreadable")
        text = text.removeprefix("\ufeff").replace("\r\n", "\n")
        return Item(self.kind, name, text, shown=_short(text.removeprefix("---")),
                    held="key_inside" if not keys and _has_secret(text) else "")

    def _place(self, name: str) -> Path:
        return _names_allowed(self.root(), name.removeprefix(self.prefix))

    def check(self, name: str, content: Any) -> None:
        if content is not None and not isinstance(content, str):
            raise Refused("invalid")
        self._place(name)

    def write(self, name: str, content: Any) -> None:
        from openprogram.host._platform.filesystem import deep_directory, replace_file

        self.check(name, content)
        path = self._place(name)
        folder = Path(deep_directory(path.parent))
        if content is None:
            (folder / path.name).unlink(missing_ok=True)
            return
        folder.mkdir(parents=True, exist_ok=True)
        # Beside the file and renamed: whoever reads it meanwhile has the old one or the new one.
        made = folder / f".{path.name}.shared"
        made.write_text(content, encoding="utf-8", newline="\n")
        replace_file(made, folder / path.name)


class _Instructions(_Texts):
    """``AGENTS.md`` of the state folder and the output styles."""

    def __init__(self) -> None:
        super().__init__(INSTRUCTIONS, "output-styles/")

    def root(self) -> Path:
        from openprogram.state import output_style
        return output_style.user_dir()

    def read(self, keys: bool) -> Iterator[Item]:
        own = paths.get_state_dir() / "AGENTS.md"
        if own.is_file():
            yield self._item("AGENTS.md", own, keys)
        yield from super().read(keys)

    def _place(self, name: str) -> Path:
        if name == "AGENTS.md":
            own = paths.get_state_dir() / name
            # A link leads to where the person keeps the file; it stays a link.
            return own.resolve() if own.is_symlink() else own
        if not name.startswith(self.prefix):
            raise Refused("bad_name")
        return super()._place(name)


class _Skills:
    """The folders with a ``SKILL.md`` in the person's skills folder, or one level further down."""

    @staticmethod
    def _root() -> Path:
        from openprogram.extensions.skills.loader import user_dir
        return user_dir()

    def _folders(self) -> Iterator[tuple[str, Path]]:
        from openprogram.host._platform.filesystem import is_directory_link

        def children(folder: Path) -> list[Path]:
            try:
                return sorted(entry for entry in folder.iterdir()
                              if not entry.name.startswith(".") and entry.is_dir() and not is_directory_link(entry))
            except OSError:
                return []

        for folder in children(self._root()):
            if (folder / "SKILL.md").is_file():
                yield folder.name, folder
            else:
                yield from ((f"{folder.name}/{below.name}", below) for below in children(folder)
                            if (below / "SKILL.md").is_file())

    def read(self, keys: bool) -> Iterator[Item]:
        from openprogram.host._platform.filesystem import deep_directory
        from openprogram.operations.app_import.sources import skill_files

        for name, folder in self._folders():
            folder = Path(deep_directory(folder))
            try:
                found = skill_files(folder)
            except OSError:
                yield Item(SKILLS, name, None, held="unreadable")
                continue
            if found is None:
                yield Item(SKILLS, name, None, held="too_large")
                continue
            files = {}
            for path, data in sorted(found.items()):
                files[path] = {"data": base64.b64encode(data).decode("ascii")}
                if os.name != "nt" and os.access(folder / path, os.X_OK):
                    files[path]["run"] = True
            held = "" if keys or not any(_has_secret(data.decode("utf-8", "replace")) for data in found.values()
                                         if b"\0" not in data) else "key_inside"
            yield Item(SKILLS, name, {"files": files}, held=held,
                       shown=_short(found["SKILL.md"].decode("utf-8", "replace").removeprefix("---")))

    def check(self, name: str, content: Any) -> None:
        folder = _names_allowed(self._root(), name)
        if len(PurePosixPath(name).parts) > 2:
            raise Refused("bad_name")
        if content is None:
            return
        files = content.get("files") if isinstance(content, dict) else None
        if not isinstance(files, dict) or "SKILL.md" not in files:
            raise Refused("invalid")
        for path in files:
            _names_allowed(folder, path)

    def write(self, name: str, content: Any) -> None:
        """Files are written into the folder that is there: a repository or an environment in it stays."""
        from openprogram.host._platform.filesystem import deep_directory, remove_tree
        from openprogram.operations.app_import.sources import holds_own_work, skill_files

        self.check(name, content)
        folder = Path(deep_directory(self._root())) / PurePosixPath(name)
        before = (skill_files(folder) or {}) if folder.is_dir() else {}
        files = content["files"] if content is not None else {}
        for path, file in files.items():
            place, data = folder / path, base64.b64decode(file["data"], validate=True)
            if before.get(path) != data:
                place.parent.mkdir(parents=True, exist_ok=True)
                place.write_bytes(data)
            if os.name != "nt" and file.get("run"):
                place.chmod(place.stat().st_mode | 0o111)
        for path in before.keys() - files.keys():
            (folder / path).unlink(missing_ok=True)
        if content is None and folder.is_dir() and not holds_own_work(folder):
            remove_tree(folder)


# --- MCP servers -------------------------------------------------------------------

def _split_server(entry: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str], bool]:
    """A stored server without its secrets, the secrets by their place, and whether one is in its command or address."""
    clean = json.loads(json.dumps(entry))
    secrets: dict[str, str] = {}
    for part in ("env", "headers"):
        for name, value in list((clean.get(part) or {}).items()):
            if value and (_names_secret(name) or _command_has_secret(str(value))):
                secrets[f"{part}/{name}"] = value
                del clean[part][name]
    for name in ("token", "client_secret"):
        if (clean.get("auth") or {}).get(name):
            secrets[f"auth/{name}"] = clean["auth"].pop(name)
    fixed = (" ".join(map(str, clean.get("command") or ())), str(clean.get("url") or ""))
    return clean, secrets, any(map(_command_has_secret, fixed))


def _absolute(path: str) -> bool:
    return PureWindowsPath(path).is_absolute() or PurePosixPath(path).is_absolute()


def _merge_secrets(entry: dict[str, Any], secrets: dict[str, str]) -> dict[str, Any]:
    for place, value in secrets.items():
        part, _, name = place.partition("/")
        if part in ("env", "headers", "auth") and name:
            entry.setdefault(part, {})[name] = value
    return entry


def _change_servers(name: str, change: Any) -> None:
    """Replace the stored server ``name`` by ``change(entry or None)``; ``None`` removes it."""
    from openprogram.extensions.mcp.config import load_configs_with_revision, parse_entry, save_configs_revision
    from openprogram.state.files.private import PrivateAtomicWriteError

    for attempt in range(3):
        configs, revision = load_configs_with_revision(include_disabled=True)
        now = next((config for config in configs if config.name == name), None)
        entry = change(now.to_storage_dict() if now is not None else None)
        made = parse_entry(name, entry) if entry is not None else None
        if entry is not None and made is None:
            raise Refused("invalid")
        kept = [made if config.name == name else config for config in configs]
        if now is None:
            kept.append(made)
        try:
            save_configs_revision([config for config in kept if config is not None], expected_revision=revision)
            return
        except PrivateAtomicWriteError as exc:
            if exc.code != "conflict" or attempt == 2:
                raise


class _Servers:
    def read(self, keys: bool) -> Iterator[Item]:
        for config in _server_configs():
            clean, secrets, inside = _split_server(config.to_storage_dict())
            clean.pop("name", None)
            held = "project_only" if config.projects else "key_inside" if inside and not keys else ""
            yield Item(MCP, config.name, clean, held=held, secrets=tuple(p.partition("/")[2] for p in secrets),
                       shown="" if inside else _short(config.url or " ".join(config.command)))

    def check(self, name: str, content: Any) -> None:
        if content is None:
            return
        if not isinstance(content, dict):
            raise Refused("invalid")
        program = str((content.get("command") or [""])[0])
        if _absolute(program) and not Path(program).exists():
            raise Refused("program_missing", program)
        folder = str(content.get("cwd") or "")
        if folder and not Path(folder).is_dir():
            raise Refused("folder_missing", folder)

    def write(self, name: str, content: Any) -> None:
        self.check(name, content)
        _change_servers(name, lambda before: None if content is None else _merge_secrets(
            json.loads(json.dumps(content)), _split_server(before)[1] if before else {}))


# --- model services ----------------------------------------------------------------

def _split_service(row: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    clean = json.loads(json.dumps(row))
    secrets: dict[str, str] = {}
    for name in list(clean):
        if name == "headers" and isinstance(clean[name], dict):
            for header, value in list(clean[name].items()):
                if _names_secret(header) or _has_secret(str(value)):
                    secrets[f"headers/{header}"] = str(clean[name].pop(header))
        elif isinstance(clean[name], str) and clean[name] and _names_secret(name):
            secrets[f"/{name}"] = clean.pop(name)
    return clean, secrets


def _change_service(name: str, change: Any) -> None:
    from openprogram.models.providers.settings import storage
    from openprogram.state.files.private import PrivateAtomicWriteError

    def put(providers: dict[str, Any]) -> None:
        now = providers.get(name)
        if isinstance(now, dict) and now.get("source") != "custom":
            raise Refused("name_taken")
        new = change(now if isinstance(now, dict) else None)
        if new is None:
            providers.pop(name, None)
        else:
            providers[name] = new

    try:
        with storage._cache_lock:
            storage._update_providers_cfg(put)
    except PrivateAtomicWriteError as exc:
        if isinstance(exc.__cause__, Refused):
            raise exc.__cause__ from None
        raise


class _Services:
    """The model services the person added by address."""

    @staticmethod
    def rows() -> dict[str, dict[str, Any]]:
        providers = _config().get("providers")
        return {name: row for name, row in (providers if isinstance(providers, dict) else {}).items()
                if isinstance(row, dict) and row.get("source") == "custom"}

    def read(self, keys: bool) -> Iterator[Item]:
        from openprogram.host.security.backend_endpoint import is_loopback_host

        for name, row in self.rows().items():
            clean, secrets = _split_service(row)
            address = str(row.get("base_url") or "")
            try:
                host = urlsplit(address).hostname or ""
            except ValueError:
                host = ""
            held = "paired_sign_in" if row.get("kind") else "local_service" if is_loopback_host(host) else (
                "key_inside" if not keys and _command_has_secret(address) else "")
            yield Item(MODELS, name, clean, str(row.get("label") or name), shown=_short(address), held=held,
                       secrets=tuple(place.partition("/")[2] for place in secrets))

    def check(self, name: str, content: Any) -> None:
        from openprogram.models.providers.settings import storage

        if content is None:
            return
        if not isinstance(content, dict) or content.get("source") != "custom" or not content.get("base_url"):
            raise Refused("invalid")
        if name not in self.rows() and storage._is_known_provider(name):
            raise Refused("name_taken")

    def write(self, name: str, content: Any) -> None:
        self.check(name, content)

        def change(before: dict[str, Any] | None) -> dict[str, Any] | None:
            if content is None:
                return None
            row = json.loads(json.dumps(content))
            for place, value in (_split_service(before)[1] if before else {}).items():
                part, _, field = place.partition("/")
                (row.setdefault(part, {}) if part else row)[field] = value
            return row
        _change_service(name, change)


# --- keys --------------------------------------------------------------------------

class _Keys:
    """API keys of model services, and the secrets of MCP servers and services the person added.

    A sign-in is no key: its provider renews it on one computer and ends the
    copy, so each computer signs in for itself.
    """

    def read(self, keys: bool) -> Iterator[Item]:
        for company, entry in self._entries():
            value = str(entry["value"])
            tail = f"····{value[-4:]}" if len(value) >= 8 else "····"
            yield Item(KEYS, f"api/{company}/{hashlib.sha256(value.encode()).hexdigest()[:16]}",
                       {"company": company, "label": entry.get("label") or "", "value": value},
                       label=f"{company} {entry.get('label') or tail}", shown=tail)
        for config in _server_configs():
            secrets = {} if config.projects else _split_server(config.to_storage_dict())[1]
            if secrets:
                yield Item(KEYS, f"mcp/{config.name}", secrets, label=f"MCP {config.name}",
                           shown=", ".join(place.partition("/")[2] for place in secrets))
        for name, row in _Services.rows().items():
            secrets = _split_service(row)[1]
            if secrets and not row.get("kind"):
                yield Item(KEYS, f"service/{name}", secrets, label=str(row.get("label") or name),
                           shown=", ".join(place.partition("/")[2] for place in secrets))

    @staticmethod
    def _entries() -> Iterator[tuple[str, dict[str, Any]]]:
        from openprogram.models.auth.company_keys import KEYS_DIR
        from openprogram.models.auth.store import get_store

        store = get_store()
        folder = store.base_dir() / KEYS_DIR
        for path in sorted(folder.glob("*.json")) if folder.is_dir() else ():
            for entry in store.company_keys(path.stem):
                if entry.get("value"):
                    yield path.stem, entry

    def check(self, name: str, content: Any) -> None:
        part, _, rest = name.partition("/")
        if part not in ("api", "mcp", "service") or not rest or content is not None and not isinstance(content, dict):
            raise Refused("invalid")
        if content is not None and part != "api" and not all(isinstance(value, str) for value in content.values()):
            raise Refused("invalid")

    def write(self, name: str, content: Any) -> None:
        self.check(name, content)
        part, _, rest = name.partition("/")
        if part == "api":
            self._write_key(rest, content)
        elif part == "mcp":
            def change(entry: dict[str, Any] | None) -> dict[str, Any] | None:
                return None if entry is None else _merge_secrets(_split_server(entry)[0], content or {})
            _change_servers_if_there(rest, change)
        elif rest in _Services.rows():
            def put(row: dict[str, Any] | None) -> dict[str, Any] | None:
                row = _split_service(row or {})[0]
                for place, value in (content or {}).items():
                    where, _, field = place.partition("/")
                    if where in ("", "headers") and field:
                        (row.setdefault(where, {}) if where else row)[field] = value
                return row
            _change_service(rest, put)

    def _write_key(self, name: str, content: Any) -> None:
        from openprogram.models.auth.store import get_store

        company, _, mark = name.partition("/")
        if content is None:
            for found, entry in list(self._entries()):
                if found == company and hashlib.sha256(entry["value"].encode()).hexdigest()[:16] == mark:
                    get_store().remove_company_key(company, entry["id"])
            return
        value = str(content.get("value") or "")
        if content.get("company") != company or hashlib.sha256(value.encode()).hexdigest()[:16] != mark:
            raise Refused("invalid")
        if not company or any(char in company for char in "/\\:.") or company.startswith("-"):
            raise Refused("invalid")
        get_store().add_company_key(company, value, label=str(content.get("label") or ""))


def _change_servers_if_there(name: str, change: Any) -> None:
    from openprogram.extensions.mcp.config import load_configs
    if any(config.name == name for config in load_configs(include_disabled=True)):
        _change_servers(name, change)


_KINDS: dict[str, Any] = {
    SETTINGS: _Settings(), SKILLS: _Skills(), COMMANDS: _Texts(COMMANDS), MCP: _Servers(),
    INSTRUCTIONS: _Instructions(), MODELS: _Services(), KEYS: _Keys(),
}


def read(kinds: Iterable[str], *, keys: bool = False, unreadable: Optional[list[str]] = None) -> dict[str, Item]:
    """The items of ``kinds`` this computer has. ``keys`` lets a text hold a secret.

    A kind that cannot be read raises, or is named in ``unreadable`` when that is given: none of its items are
    known then, which is not the same as none being there.
    """
    wanted, found = set(kinds), {}
    for kind in KINDS:
        if kind not in wanted:
            continue
        try:
            found.update({item.id: item for item in _KINDS[kind].read(keys)})
        except Exception:  # noqa: BLE001 - the other kinds go on; the person is told
            if unreadable is None:
                raise
            _log.warning("the %s cannot be read", kind, exc_info=True)
            unreadable.append(kind)
    return found


def check(ident: str, content: Any) -> None:
    """Raise :class:`Refused` when ``content`` cannot be written here."""
    kind, name = split_id(ident)
    _KINDS[kind].check(name, content)


def write(ident: str, content: Any) -> None:
    """Make the item what ``content`` says; ``None`` removes it."""
    kind, name = split_id(ident)
    _KINDS[kind].write(name, content)


def outline(item: Item) -> Any:
    """What :func:`check` needs of the content to say whether it can be written; without the files of a skill."""
    if item.kind == SKILLS and isinstance(item.content, dict):
        return {"files": {path: {} for path in item.content["files"]}}
    return "" if isinstance(item.content, str) else item.content


def keys_of(ident: str) -> str:
    """The item with the secrets of a server or a service, which a removal of it would lose; "" for any other."""
    kind, name = split_id(ident)
    return {MCP: f"{KEYS}/mcp/{name}", MODELS: f"{KEYS}/service/{name}"}.get(kind, "")


def put_back(row: dict[str, Any]) -> None:
    """Give an item back the content a run saved of it, with its secrets when the run had removed it."""
    write(row["id"], row["before"])
    if row.get("before_keys") is not None:
        write(keys_of(row["id"]), row["before_keys"])


def as_text(item: Item) -> str:
    """An item as text a person can compare; of a key only what lists show of it."""
    from openprogram.state.secrets.removal import remove_secrets

    if item.kind == KEYS:
        return item.shown
    if isinstance(item.content, str):
        return item.content
    if item.kind == SKILLS and isinstance(item.content, dict):
        parts = []
        for path, file in item.content["files"].items():
            data = base64.b64decode(file["data"])
            text = f"({len(data)} bytes)" if b"\0" in data else data.decode("utf-8", "replace")
            parts.append(f"=== {path} ===\n{text}")
        return "\n\n".join(parts)
    return remove_secrets(json.dumps(item.content, indent=2, ensure_ascii=False, sort_keys=True))


__all__ = ["COMMANDS", "DEFAULT_KINDS", "INSTRUCTIONS", "KEYS", "KINDS", "MCP", "MODELS", "OWN_SETTINGS", "REASONS",
           "SETTINGS", "SHARED_SETTINGS", "SKILLS", "Item", "Refused", "Unreadable", "as_text", "check", "digest",
           "is_shared_setting", "keys_of", "known_settings", "outline", "put_back", "read", "size_of", "split_id", "write"]
