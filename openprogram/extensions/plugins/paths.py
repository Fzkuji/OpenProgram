"""统一路径：~/.openprogram/ 下的插件相关目录。

插件状态跟随当前 profile 的状态目录（默认 ``~/.openprogram/``）。这里集中管理，避免散落。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping


def root() -> Path:
    """The active profile's state directory (``~/.openprogram`` by default)."""
    from openprogram.state.paths import get_state_dir
    p = Path(get_state_dir())
    p.mkdir(parents=True, exist_ok=True)
    return p


def plugins_dir() -> Path:
    p = root() / "plugins"
    p.mkdir(parents=True, exist_ok=True)
    return p


def npm_root() -> Path:
    """npm install --prefix 的根；node_modules/<name> 是实际包。"""
    p = plugins_dir()
    p.mkdir(parents=True, exist_ok=True)
    return p


def npm_modules_dir() -> Path:
    return npm_root() / "node_modules"


def trust_file() -> Path:
    return root() / "plugin-trust.json"


def options_dir() -> Path:
    p = root() / "plugin-options"
    p.mkdir(parents=True, exist_ok=True)
    return p


def marketplaces_file() -> Path:
    return root() / "marketplaces.json"


def project_pins(cwd: Path | None = None) -> Path:
    base = Path(cwd) if cwd else Path.cwd()
    return base / ".openprogram" / "plugins.json"


def data_dir(name: str) -> Path:
    """A plugin's own folder for what it keeps across updates (``${CLAUDE_PLUGIN_DATA}``)."""
    return root() / "plugin-data" / sanitize_name(name)


def options_file(name: str) -> Path:
    """A plugin's settings, which can hold a credential."""
    return options_dir() / f"{name}.json"


def npm_package(root: str | Path) -> str:
    """The name npm knows the package at ``root`` by: its folder below
    ``node_modules``, which can be a link to ``root``. The plugin's manifest
    may name it otherwise. ``LookupError`` when no folder there is ``root``."""
    modules, wanted = npm_modules_dir(), Path(root).resolve()
    if modules.is_dir():
        for folder in modules.iterdir():
            for package in folder.iterdir() if folder.name.startswith("@") and folder.is_dir() else (folder,):
                if package.resolve() == wanted:
                    return package.relative_to(modules).as_posix()
    raise LookupError(f"{root} is no package in {modules}")


_VARIABLE = re.compile(r"\$\{(CLAUDE_PLUGIN_ROOT|CLAUDE_PLUGIN_DATA|user_config\.(\w+))\}")


def with_variables(value: Any, name: str, folder: str, options: Mapping[str, Any] | None = None) -> Any:
    """``value`` with the variables of a Claude Code plugin replaced in every string of it:
    its folder, its data folder, and with ``options`` its settings
    (``${user_config.KEY}``). A setting without a value stays as written."""
    if isinstance(value, dict):
        return {key: with_variables(item, name, folder, options) for key, item in value.items()}
    if isinstance(value, list):
        return [with_variables(item, name, folder, options) for item in value]
    if not isinstance(value, str) or "${" not in value:
        return value

    def named(match: re.Match[str]) -> str:
        if match[1] == "CLAUDE_PLUGIN_ROOT":
            return Path(folder).as_posix()
        if match[1] == "CLAUDE_PLUGIN_DATA":
            place = data_dir(name)
            place.mkdir(parents=True, exist_ok=True)
            return place.as_posix()
        known = (options or {}).get(match[2])
        return match.group() if known in (None, "") else str(known)

    return _VARIABLE.sub(named, value)


def sanitize_name(name: str) -> str:
    """允许 [a-zA-Z0-9_-]，其余拒绝。防 path traversal。"""
    import re
    if not name or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise ValueError(f"invalid plugin name: {name!r}")
    return name
