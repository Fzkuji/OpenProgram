"""The plugins installed in Claude Code and Codex, as plugins here.

Claude Code names them in ``plugins/installed_plugins.json`` and says in
``settings.json`` (``enabledPlugins``) which are on; Codex keeps each in
``plugins/cache/<marketplace>/<plugin>/<version>/`` and says so in
``config.toml``. The installed version is copied, so the copy does not go
when the other app updates or removes its own. Its skills, commands,
agents, hooks and servers are then those of an ordinary plugin here
(``extensions.plugins``).
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Iterator, Optional

from openprogram.host._platform.filesystem import walk
from openprogram.state.files.text_encoding import text_or_none

from .found import PLUGIN, Found

#: Where a plugin without a manifest gets the one its copy needs.
MANIFEST = ".claude-plugin/plugin.json"
MAX_FILES = 5000
MAX_BYTES = 128 * 1024 * 1024
#: What a plugin's folder can hold and is no part of it.
LEFT_BEHIND = frozenset({".git", "__pycache__", ".DS_Store"})
_PARTS = {"skills": "skills", "commands": "commands", "agents": "agents", "hooks": "hooks",
          "mcpServers": "MCP servers", "lspServers": "language servers"}
_MARKET_PARTS = (*_PARTS, "description", "version")


def _json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(text_or_none(path) or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def files(folder: Path) -> Optional[dict[str, int]]:
    """The plugin's files and their sizes, ``None`` for a folder too large to be one or with a link in it."""
    found: dict[str, int] = {}
    for root, folders, names in walk(folder):
        folders[:] = [name for name in folders if name not in LEFT_BEHIND]
        if any((Path(root) / name).is_symlink() for name in (*folders, *names)):
            return None
        for name in names:
            if name in LEFT_BEHIND:
                continue
            path = Path(root) / name
            found[path.relative_to(folder).as_posix()] = path.stat().st_size
            if len(found) > MAX_FILES:
                return None
    return found if sum(found.values()) <= MAX_BYTES else None


def written_text(manifest: dict[str, Any]) -> bytes:
    return json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8")


def digest(folder: Path, manifest: dict[str, Any] | None = None) -> str:
    """The digest of a plugin's files; ``manifest`` is one the copy gets beside them."""
    contents = files(folder) or {}
    own = {MANIFEST: written_text(manifest)} if manifest is not None else {}
    total = hashlib.sha256()
    for name in sorted(contents.keys() | own.keys()):
        data = own.get(name) or (folder / name).read_bytes()
        total.update(f"{name}\0{len(data)}\0".encode("utf-8", "surrogatepass") + data)
    return total.hexdigest()


def _written_manifest(folder: Path, name: str, extra: dict[str, Any]) -> dict[str, Any] | None:
    """The manifest the copy needs, ``None`` when the plugin's own says everything."""
    own = next((place for place in (".claude-plugin", ".codex-plugin") if (folder / place / "plugin.json").is_file()), "")
    if own and not extra:
        return None
    manifest = _json(folder / own / "plugin.json") if own else {}
    portable = {} if own else _json(folder / "plugin.json")
    manifest = {"name": name, **{k: v for k, v in portable.items() if k in ("name", "version", "description", *_PARTS)},
                **extra, **manifest}
    if not own and "mcpServers" not in manifest and (folder / "mcp.json").is_file():
        manifest["mcpServers"] = "./mcp.json"
    return manifest


def _renamed(manifest: Any) -> list[dict[str, str]]:
    """What the plugin calls its commands, skills and Agents, and what each is
    called here, for those whose name something else has."""
    from openprogram.extensions.plugins import loader
    from openprogram.extensions.skills.loader import _iter_source_skills
    from openprogram.runtime.commands.own_names import plugin_command

    plugin, parts = loader.Plugin(manifest), manifest.entrypoints
    commands = parts.get("commands")
    try:
        names = [str(name) for name, entry in commands.items() if isinstance(entry, dict)] \
            if isinstance(commands, dict) else [entry["name"] for entry in loader._md_commands(plugin, commands)]
        for folder in loader._listed(parts.get("skills")):
            if isinstance(folder, str):
                names += [s.name for s in _iter_source_skills(f"plugin:{plugin.name}", loader._rel(plugin, folder))]
        labels = [str(entry.get("name") or "").strip() for entry in loader._agent_definitions(plugin, parts.get("agents"))]
    except (OSError, ValueError):
        return []  # A path out of its folder: the plugin's own page says so once it is here.
    pairs = [(f"/{name}", f"/{plugin_command(plugin.name, name)}") for name in names]
    pairs += [(label, loader.agent_name(plugin.name, label)[1]) for label in labels if label]
    return [{"from": before, "to": after} for before, after in dict.fromkeys(pairs) if before != after]


def _found(app: str, key: str, folder: Path, version: str, options: dict[str, Any], extra: dict[str, Any],
           enabled: bool, left_out: Any) -> Iterator[Found]:
    from openprogram.extensions.plugins.manifest import _from_dict, _standard_layout, _lift_entrypoints, code_refusal
    from openprogram.extensions.plugins.manifest import parse_manifest_dir

    from .sources import fingerprint

    name = key.rpartition("@")[0] or key
    contents = files(folder)
    written = _written_manifest(folder, name, extra)
    manifest = parse_manifest_dir(folder) if written is None else _from_dict(
        _standard_layout(folder, _lift_entrypoints({**written, "__form__": ".claude-plugin/plugin.json"})), str(folder))
    parts = [label for part, label in _PARTS.items() if manifest is not None and manifest.entrypoints.get(part)]
    if contents is None or manifest is None or not parts or code_refusal(manifest):
        left_out(app, PLUGIN, 1, "plugin")
        return
    yield Found(app, PLUGIN, key, manifest.name, str(folder), detail=", ".join(parts),
                payload={"folder": folder, "manifest": written, "options": options, "enabled": enabled,
                         "stamp": fingerprint((version, sorted(contents.items()), written))},
                notes=[] if enabled else [{"code": "off"}], renamed=_renamed(manifest),
                # One with hooks or servers runs programs of its own: the person says so.
                suggested=enabled and not ({"hooks", "mcpServers", "lspServers"} & manifest.entrypoints.keys()))


def _market_entry(root: Path, key: str) -> dict[str, Any]:
    """What the marketplace says of a plugin beside its folder: some have no manifest of their own."""
    name, _, market = key.rpartition("@")
    listing = _json(root / "marketplaces" / market / ".claude-plugin" / "marketplace.json").get("plugins")
    entry = next((e for e in listing if isinstance(e, dict) and e.get("name") == name), {}) \
        if isinstance(listing, list) else {}
    return {key: entry[key] for key in _MARKET_PARTS if entry.get(key)} if entry.get("strict") is False else {}


def claude_code(app: str, home: Path, settings: dict[str, Any], left_out: Any) -> Iterator[Found]:
    root = home / "plugins"
    installed = _json(root / "installed_plugins.json").get("plugins")
    enabled = settings.get("enabledPlugins") if isinstance(settings.get("enabledPlugins"), dict) else {}
    configured = settings.get("pluginConfigs") if isinstance(settings.get("pluginConfigs"), dict) else {}
    for key, installs in (installed.items() if isinstance(installed, dict) else ()):
        installs = [i for i in (installs if isinstance(installs, list) else [installs]) if isinstance(i, dict)]
        # The person's own install before one a project made.
        installs.sort(key=lambda i: i.get("scope", "user") != "user")
        folder = next((Path(i["installPath"]) for i in installs
                       if isinstance(i.get("installPath"), str) and Path(i["installPath"]).is_dir()), None)
        if folder is None:
            continue
        options = configured.get(key) if isinstance(configured.get(key), dict) else {}
        yield from _found(app, str(key), folder, str(installs[0].get("version") or ""),
                          options.get("options") if isinstance(options.get("options"), dict) else {},
                          _market_entry(root, str(key)), enabled.get(key) is True, left_out)


def codex(app: str, home: Path, config: dict[str, Any], left_out: Any) -> Iterator[Found]:
    states = config.get("plugins") if isinstance(config.get("plugins"), dict) else {}
    for key, state in states.items():
        name, _, market = str(key).rpartition("@")
        cache = home / "plugins" / "cache" / market / name
        if not name or not market or not cache.is_dir():
            continue
        versions = [folder for folder in cache.iterdir() if folder.is_dir()]
        if versions:
            newest = max(versions, key=lambda folder: folder.stat().st_mtime)
            yield from _found(app, str(key), newest, newest.name, {}, {},
                              not (isinstance(state, dict) and state.get("enabled") is False), left_out)


def copy_into(source: Path, target: Path, manifest: dict[str, Any] | None) -> None:
    """The plugin in ``source`` as the new folder ``target``."""
    import shutil

    for relative in files(source) or {}:
        path = target / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((source / relative).read_bytes())
        if os.name != "nt":
            shutil.copymode(source / relative, path)
    if manifest is not None:
        place = target / MANIFEST
        place.parent.mkdir(parents=True, exist_ok=True)
        place.write_bytes(written_text(manifest))
