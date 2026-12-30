"""Plugin discovery and loading.

A plugin is declarative (see ``manifest``): its skills, slash commands,
agents, hooks, MCP servers and provider directories mount through one
:class:`ProgramContext` owned by ``plugin:<name>`` (the Program host's, reached
through ``runtime.program_host``), and disposing the context takes all of
them out again. No plugin code runs in the worker; a
manifest that names code is refused with a pointer to applications.

Sources, later ones winning a name clash: npm
(``~/.openprogram/plugins/node_modules/<name>/``), path
(``~/.openprogram/plugins/<name>/``, often a link) and project-pinned.
"""
from __future__ import annotations

import logging
import importlib.metadata as md
import json
import os
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock
from typing import Any

from . import hooks as _hooks, paths, registry, trust as _trust
from openprogram.host._platform.filesystem import is_directory_link
from openprogram.runtime import program_host
from openprogram.state.files.text_encoding import read_text, text_or_none
from .manifest import (
    PluginContainsCode,
    PluginManifest,
    check_compatibility,
    code_refusal,
    parse_manifest_dir,
)

_log = logging.getLogger(__name__)


# ---------- 数据 ----------

@dataclass
class Plugin:
    manifest: PluginManifest
    enabled: bool = False
    loaded: bool = False
    error: str = ""
    contrib: dict[str, Any] = field(default_factory=dict)
    ctx: Any = None  # the ProgramContext holding the running plugin's registrations

    @property
    def name(self) -> str:
        return self.manifest.name


_lock = RLock()
_plugins: dict[str, Plugin] = {}
_errors: dict[str, str] = {}  # name → error 字符串 (扫描期失败也记)


# ---------- 启用持久化 ----------

def _enabled_file() -> Path:
    return paths.root() / "plugins-enabled.json"


def _load_enabled() -> set[str]:
    f = _enabled_file()
    if not f.exists():
        return set()
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {str(x) for x in data}
    except (OSError, ValueError):
        _log.warning("enabled-plugins file %s unreadable; treating as empty",
                     f, exc_info=True)
    return set()


def _save_enabled(s: set[str]) -> None:
    _enabled_file().write_text(json.dumps(sorted(s), indent=2), encoding="utf-8")


# ---------- 扫描 ----------

def _scan_npm() -> list[PluginManifest]:
    out: list[PluginManifest] = []
    mods = paths.npm_modules_dir()
    if not mods.is_dir():
        return out
    for child in sorted(mods.iterdir()):
        if not child.is_dir():
            continue
        # 跳 scoped 索引
        if child.name.startswith("@"):
            for sub in sorted(child.iterdir()):
                if sub.is_dir():
                    mf = parse_manifest_dir(sub)
                    if mf:
                        mf.source_kind = "npm"
                        out.append(mf)
            continue
        mf = parse_manifest_dir(child)
        if mf:
            mf.source_kind = "npm"
            out.append(mf)
    return out


def _scan_local() -> list[PluginManifest]:
    out: list[PluginManifest] = []
    base = paths.plugins_dir()
    for child in sorted(base.iterdir()):
        if not child.is_dir() or child.name == "node_modules":
            continue
        mf = parse_manifest_dir(child)
        if mf:
            mf.source_kind = "link" if is_directory_link(child) else "path"
            out.append(mf)
    return out


def _scan_project(cwd: Path | None = None) -> list[PluginManifest]:
    out: list[PluginManifest] = []
    pin = paths.project_pins(cwd)
    from openprogram.state.store.project import folder_trust

    if not pin.is_file() or not folder_trust.allows(pin):
        return out
    try:
        data = json.loads(pin.read_text(encoding="utf-8"))
    except Exception as e:
        _errors["__project_pins__"] = f"parse {pin}: {e}"
        return out
    entries = data.get("plugins") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        return out
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        path_s = entry.get("path") or entry.get("source")
        if not path_s:
            continue
        p = Path(path_s).expanduser()
        if not p.is_absolute():
            p = (pin.parent / p).resolve()
        mf = parse_manifest_dir(p)
        if mf:
            mf.source_kind = "project"
            out.append(mf)
        else:
            _errors[str(p)] = "no manifest found"
    return out


def rescan(cwd: Path | None = None) -> dict[str, Plugin]:
    """重新扫描所有来源。来源优先级越后越高，覆盖之前同名。

    A plugin that is running keeps its runtime state across a rescan when
    it still resolves to the same directory; one that disappeared or moved
    is unloaded first, so nothing it registered outlives it.
    """
    global _plugins
    with _lock:
        enabled_persist = _load_enabled()
        merged: dict[str, Plugin] = {}
        for mf in _scan_npm() + _scan_local() + _scan_project(cwd):
            merged[mf.name] = Plugin(manifest=mf, enabled=mf.name in enabled_persist,
                                     error=code_refusal(mf))
        for name, old in list(_plugins.items()):
            if not old.loaded:
                continue
            new = merged.get(name)
            if new is not None and new.manifest.root == old.manifest.root:
                new.loaded, new.enabled, new.ctx = True, True, old.ctx
                new.contrib, new.error = old.contrib, old.error
            else:
                _deactivate(old)
        _plugins = merged
        return dict(_plugins)


# ---------- 加载 ----------

def _host_version() -> str:
    """真实 host 版本，用于 plugin compatibility 门控。

    openprogram 没有模块级 ``__version__``，但安装后 dist metadata 有；
    读不到时退回 ``0.0.0`` 让 compatibility 检查保守通过。"""
    try:
        return md.version("openprogram")
    except Exception:
        return "0.0.0"


_HOST_VERSION = _host_version()


def _options(name: str) -> dict[str, Any]:
    f = paths.options_file(name)
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _rel(plugin: Plugin, value: str) -> Path:
    base = Path(plugin.manifest.root) if plugin.manifest.root else Path.cwd()
    path = (base / value).resolve()
    if not path.is_relative_to(base.resolve()):
        raise ValueError(f"{value} is outside the plugin directory")
    return path


def _listed(value: Any) -> list[Any]:
    """A manifest entry that may be one value or a list of them."""
    return value if isinstance(value, list) else [] if value in (None, "", {}) else [value]


def _md_files(plugin: Plugin, value: Any, *, deep: bool) -> list[Path]:
    """The ``.md`` files the paths of ``value`` name: files, and folders of them.

    Any discovered file whose resolved target escapes the plugin root (for example
    via a symlink inside a subdirectory) is skipped.
    """
    base = (Path(plugin.manifest.root) if plugin.manifest.root else Path.cwd()).resolve()
    files: list[Path] = []
    for item in _listed(value):
        if not isinstance(item, str) or "*" in item:
            continue
        path = _rel(plugin, item)
        if path.is_dir():
            for candidate in sorted(path.rglob("*.md") if deep else path.glob("*.md")):
                try:
                    resolved = candidate.resolve()
                except OSError:
                    continue
                if resolved.is_relative_to(base) and resolved.is_file():
                    files.append(candidate)
        elif path.suffix.lower() == ".md" and path.is_file():
            files.append(path)
    return files


def _md_commands(plugin: Plugin, value: Any) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for md_file in _md_files(plugin, value, deep=True):
        text = text_or_none(md_file)
        if text is None:
            continue
        fm, body = _split_frontmatter(text)
        out.append({"name": fm.get("name", md_file.stem), "description": fm.get("description", ""),
                    "prompt": paths.with_variables(body.strip(), plugin.name, plugin.manifest.root)})
    return out


def _mapped_command(plugin: Plugin, definition: dict[str, Any]) -> tuple[str, str]:
    """The prompt and description of a command the manifest defines by name:
    its own ``prompt`` or ``content``, or the file ``source`` names."""
    prompt, description = definition.get("prompt") or definition.get("content") or "", ""
    if not prompt and isinstance(definition.get("source"), str):
        fm, prompt = _split_frontmatter(text_or_none(_rel(plugin, definition["source"])) or "")
        description = fm.get("description", "")
    return (paths.with_variables(str(prompt).strip(), plugin.name, plugin.manifest.root),
            str(definition.get("description") or description))


def _agent_definitions(plugin: Plugin, value: Any) -> list[dict[str, Any]]:
    """Agents as objects, or as Claude-style ``.md`` files and folders of them."""
    rows = [dict(item) for item in _listed(value) if isinstance(item, dict)]
    for md_file in _md_files(plugin, value, deep=False):
        text = text_or_none(md_file)
        if text is None:
            continue
        fm, body = _split_frontmatter(text)
        rows.append({"name": fm.get("name", md_file.stem), "description": fm.get("description", ""),
                     "prompt": paths.with_variables(body.strip(), plugin.name, plugin.manifest.root),
                     "tools": fm.get("tools", "")})
    return rows


def agent_name(plugin: str, label: str) -> tuple[str, str]:
    """The id and the name of the Agent a plugin calls ``label``. Under a name
    another Agent has here only that one would be found, so it is called by its id."""
    import re
    from openprogram.runtime.agent_registry import manager
    from openprogram.runtime.agent_registry.delegation import name_taken

    agent_id = re.sub(r"[^a-z0-9_-]+", "-", f"{plugin}-{label}".lower()).strip("-")[:40]
    if not agent_id[:1].isalpha():
        agent_id = f"p-{agent_id}"[:40]
    here = manager.get(agent_id)
    return agent_id, here.name if here is not None else agent_id if name_taken(label) else label


def _install_agents(ctx: Any, plugin: Plugin, value: Any) -> None:
    """Create the plugin's Agents that do not exist yet.

    Agents are user records with their own sessions, so they stay when the
    plugin is disabled; enabling again reuses them untouched.
    """
    from openprogram.runtime.agent_registry import manager
    for definition in _agent_definitions(plugin, value):
        label = str(definition.get("name") or "").strip()
        if not label:
            continue
        agent_id, name = agent_name(plugin.name, label)
        if manager.get(agent_id) is None:
            manager.create(agent_id, name=name, system_prompt=str(definition.get("prompt") or ""))
            patch: dict[str, Any] = {"description": str(definition.get("description") or "")}
            tools = definition.get("tools")
            if isinstance(tools, str) and tools.strip():
                tools = [t.strip().lower() for t in tools.split(",") if t.strip()]
            if isinstance(tools, list) and tools:
                patch["tools"] = {"mode": "selected", "allowed": [str(t) for t in tools]}
            elif isinstance(tools, dict):
                patch["tools"] = tools
            manager.update(agent_id, patch, replace_tool_policy="tools" in patch)
        ctx._record("agents", agent_id)


def _mcp_entries(plugin: Plugin, value: Any) -> dict[str, dict[str, Any]]:
    """``mcpServers`` inline or as a ``.mcp.json``-style file; of a list, the later entry of a name wins."""
    found = _keyed_entries(plugin, value, "mcpServers")
    return paths.with_variables(found, plugin.name, plugin.manifest.root, _options(plugin.name))


def _keyed_entries(plugin: Plugin, value: Any, key: str) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for item in _listed(value):
        if isinstance(item, str):
            if not item.endswith(".json"):
                _log.warning("plugin %s: %s %r is no JSON file, skipped", plugin.name, key, item)
                continue
            item = json.loads(read_text(_rel(plugin, item)))
        if isinstance(item, dict) and isinstance(item.get(key), dict):
            item = item[key]
        if isinstance(item, dict):
            found.update({str(k): dict(v) for k, v in item.items() if isinstance(v, dict)})
    return found


def _lsp_entries(plugin: Plugin, value: Any) -> dict[str, dict[str, Any]]:
    """``lspServers`` inline or as a plugin-relative JSON file."""
    found = paths.with_variables(_keyed_entries(plugin, value, "lspServers"), plugin.name, plugin.manifest.root)
    for entry in found.values():
        # Claude Code names the extensions as the keys of a map to language ids.
        if not entry.get("extensions") and isinstance(entry.get("extensionToLanguage"), dict):
            entry["extensions"] = list(entry["extensionToLanguage"])
    return found


def _hook_values(plugin: Plugin, value: Any) -> list[Any]:
    """Each hooks mapping of the manifest, a file's read."""
    return [json.loads(read_text(_rel(plugin, item))) if isinstance(item, str) else item for item in _listed(value)]


def _output_styles(plugin: Plugin, value: Any) -> list[tuple[str, str]]:
    """Output styles from ``.md`` files/folders or inline dict entries, with plugin vars expanded."""
    from openprogram.state.output_style import BUILTIN_STYLES, DEFAULT_STYLE

    styles: dict[str, str] = {}
    if isinstance(value, dict):
        for sname, sdef in value.items():
            name = str(sname or "").strip()
            if not name or name == DEFAULT_STYLE or name in BUILTIN_STYLES:
                continue
            body = ""
            if isinstance(sdef, str):
                body = sdef
            elif isinstance(sdef, dict):
                body = str(sdef.get("content") or sdef.get("prompt") or sdef.get("text") or "")
                if not body and isinstance(sdef.get("source"), str):
                    raw_text = text_or_none(_rel(plugin, sdef["source"]))
                    if raw_text is not None:
                        _, body = _split_frontmatter(raw_text)
            rendered = paths.with_variables(body.strip(), plugin.name, plugin.manifest.root)
            if rendered:
                styles[name] = rendered
        return list(styles.items())

    for md_file in _md_files(plugin, value, deep=True):
        text = text_or_none(md_file)
        if text is None:
            continue
        fm, body = _split_frontmatter(text)
        name = str(fm.get("name") or md_file.stem).strip()
        rendered = paths.with_variables(body.strip(), plugin.name, plugin.manifest.root)
        if name and name != DEFAULT_STYLE and name not in BUILTIN_STYLES and rendered:
            styles[name] = rendered
    return list(styles.items())


def _activate(plugin: Plugin) -> str:
    """Mount the plugin's manifest contents through its context.

    Returns what the owner has to know about a hook this computer cannot run
    (``hooks.mount``), ``""`` when everything is mounted.

    Everything goes through one :class:`ProgramContext`; a failure part way
    undoes what already registered, so a broken plugin leaves no trace.
    """
    mf = plugin.manifest
    refusal = code_refusal(mf)
    if refusal:
        raise PluginContainsCode(refusal)
    ctx = program_host.host().ProgramContext(mf.name, mf.root, _options(mf.name))
    plugin.ctx = ctx
    ep = dict(mf.entrypoints)
    contrib: dict[str, Any] = {}
    notice = ""
    try:
        for number, folder in enumerate(item for item in _listed(ep.get("skills")) if isinstance(item, str)):
            ctx.skills(folder, number=number)
            contrib.setdefault("skills", str(_rel(plugin, folder)))
        cmds = ep.get("commands")
        if isinstance(cmds, dict):
            for cname, cdef in cmds.items():
                if isinstance(cdef, dict):
                    ctx.command(str(cname), *_mapped_command(plugin, cdef))
        else:
            for c in _md_commands(plugin, cmds):
                ctx.command(c["name"], c["prompt"], c["description"])
        for hooks_ep in _hook_values(plugin, ep.get("hooks")):
            for hook in _hooks.command_hooks(hooks_ep, mf.root, str(paths.data_dir(mf.name))):
                notice = _hooks.mount(ctx, hook) or notice
        for server, entry in _mcp_entries(plugin, ep.get("mcpServers")).items():
            ctx.mcp_server(server, entry)
        for lang_id, entry in _lsp_entries(plugin, ep.get("lspServers")).items():
            ctx.lsp_server(lang_id, entry)
        if isinstance(ep.get("providers"), str) and _rel(plugin, ep["providers"]).is_dir():
            ctx.provider_root(ep["providers"])
        if ep.get("outputStyles"):
            mounted_styles: list[str] = []
            for style_name, style_body in _output_styles(plugin, ep.get("outputStyles")):
                ctx.output_style(style_name, style_body)
                mounted_styles.append(style_name)
            if mounted_styles:
                contrib["outputStyles"] = mounted_styles
        if ep.get("agents"):
            _install_agents(ctx, plugin, ep["agents"])
    except BaseException:
        ctx.dispose()
        plugin.ctx = None
        raise
    if ctx.commands:
        contrib["_commands"] = ctx.commands
    plugin.contrib = contrib
    registry.set_plugin_contrib(mf.name, contrib)
    return notice


def _deactivate(plugin: Plugin) -> list[str]:
    """Undo everything the plugin registered. Returns undo errors."""
    from openprogram.runtime.events import emit_safe
    emit_safe("plugin.disable", "system", {"plugin": plugin.name})
    errors = plugin.ctx.dispose() if plugin.ctx is not None else []
    registry.clear_plugin_contrib(plugin.name)
    plugin.ctx = None
    plugin.loaded = False
    plugin.contrib = {}
    return errors


def _announce(name: str) -> None:
    """Refresh what reads plugin contributions and tell the Web page."""
    try:
        from openprogram.runtime.commands import registry as commands
        commands.reload()
    except Exception:
        # The Web page is still told; the command list catches up on the
        # next reload.
        _log.warning("slash command reload after plugin %s change failed",
                     name, exc_info=True)
    from openprogram.runtime.events import emit_ws_frame
    emit_ws_frame({"type": "plugins:changed", "data": {"plugin": name}})


def _split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Very small YAML-ish frontmatter parser — same shape as the
    skills loader's parser. Returns ``(dict, body)``."""
    if not text.startswith("---"):
        return {}, text
    lines = text.split("\n")
    if len(lines) < 2:
        return {}, text
    end = -1
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end = i
            break
    if end < 0:
        return {}, text
    fm: dict[str, str] = {}
    for line in lines[1:end]:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        fm[k.strip()] = v.strip().strip("\"'")
    return fm, "\n".join(lines[end + 1:])


def _check(p: Plugin, *, force: bool = False) -> None:
    """Refuse a plugin that names code, or whose trust, static security scan,
    compatibility or dependencies fail."""
    name = p.name
    refusal = code_refusal(p.manifest)
    if refusal:
        p.error = refusal
        raise PluginContainsCode(refusal)
    level = _trust.get_trust(name)
    if level == "untrusted":
        p.error = "trust=untrusted; please elevate trust before enabling"
        raise PermissionError(p.error)
    from openprogram.state.safeguards.extension_supply_chain import (
        compute_directory_sha256,
        get_extension_supply_chain_store,
    )

    pin_mode = os.environ.get("OPENPROGRAM_EXTENSION_PIN_MODE", "warn").strip().lower() or "warn"
    store = get_extension_supply_chain_store()
    obs_digest = ""
    pin_verified = False
    if p.manifest.root:
        root_path = Path(p.manifest.root)
        if pin_mode != "off" and store.get_pin("plugin", name) is not None:
            try:
                obs_digest = compute_directory_sha256(root_path)
                pin_ok, pin_reason = store.verify_pin("plugin", name, obs_digest)
            except Exception as exc:
                pin_ok, pin_reason = False, f"plugin SHA-256 verification error: {exc}"
            pin_verified = pin_ok
            if not pin_ok:
                if pin_mode == "strict":
                    p.error = pin_reason
                    raise PermissionError(pin_reason)
                _log.warning("plugin %s supply-chain warning: %s", name, pin_reason)

        from openprogram.state.safeguards.skill_scanner import (
            SecurityScanBlockedError,
            evaluate_scan_policy,
            get_install_scan_policy,
            has_scan_override,
            record_scan_override,
            scan_directory,
        )

        scan_policy = get_install_scan_policy()
        if scan_policy != "off" and root_path.is_dir():
            report = scan_directory(root_path, trust_tier=f"plugin:{p.manifest.source_kind or 'local'}")
            if report.verdict != "clean":
                if not obs_digest:
                    try:
                        obs_digest = compute_directory_sha256(root_path)
                    except Exception:
                        obs_digest = ""
                owner_override = bool(
                    report.verdict == "block"
                    and (
                        (obs_digest and has_scan_override("plugin", name, obs_digest))
                        or (level == "verified" and pin_verified)
                    )
                )
                allowed, detail = evaluate_scan_policy(
                    report,
                    kind="plugin",
                    subject=name,
                    policy=scan_policy,
                    force=force,
                    owner_override=owner_override,
                )
                if not allowed:
                    p.error = f"plugin {name!r} blocked by static security scanner: {detail}"
                    raise SecurityScanBlockedError(report, p.error)
                if report.verdict == "block" and force and obs_digest:
                    record_scan_override(
                        "plugin",
                        name,
                        obs_digest,
                        reason="activation_force_override",
                        findings=report.blocking_findings,
                    )
    ok, reason = check_compatibility(p.manifest.compatibility, _HOST_VERSION)
    if not ok:
        p.error = f"incompatible: {reason}"
        raise RuntimeError(p.error)
    # Dependency resolution — every plugin in ``requires`` must be
    # installed AND loaded. We don't auto-enable upstream deps;
    # that would be too magical. We just report the gap.
    missing: list[str] = []
    not_enabled: list[str] = []
    for dep in p.manifest.requires:
        dep_p = _plugins.get(dep)
        if dep_p is None:
            missing.append(dep)
        elif not dep_p.loaded:
            not_enabled.append(dep)
    if missing or not_enabled:
        parts: list[str] = []
        if missing:
            parts.append(f"missing dependencies: {', '.join(missing)}")
        if not_enabled:
            parts.append(f"deps not enabled: {', '.join(not_enabled)}")
        p.error = "; ".join(parts)
        raise RuntimeError(p.error)


def load_plugin(name: str, *, force: bool = False) -> Plugin:
    """加载并启用单个 plugin。trust 或静态安全扫描不通过时拒绝。"""
    paths.sanitize_name(name)
    with _lock:
        p = _plugins.get(name)
        if not p:
            raise KeyError(f"unknown plugin: {name}")
        if p.loaded:
            return p
        p.error = ""
        try:
            _check(p, force=force)
            notice = _activate(p)
        except Exception as e:
            p.enabled = False
            p.loaded = False
            if not p.error:
                p.error = f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}"
            _errors[name] = p.error
            raise
        p.loaded = True
        p.enabled = True
        p.error = "; ".join(filter(None, ("deprecated" if p.manifest.deprecated else "", notice)))
        _errors.pop(name, None)
        s = _load_enabled()
        s.add(name)
        _save_enabled(s)
        from openprogram.runtime.events import emit_safe
        emit_safe("plugin.enable", "system", {"plugin": name})
    _announce(name)
    return p


def unload_plugin(name: str) -> Plugin:
    paths.sanitize_name(name)
    with _lock:
        p = _plugins.get(name)
        if not p:
            raise KeyError(f"unknown plugin: {name}")
        errors = _deactivate(p) if p.loaded else []
        p.enabled = False
        p.error = "; ".join(errors)
        s = _load_enabled()
        s.discard(name)
        _save_enabled(s)
    _announce(name)
    return p


def _repin_linked(p: Plugin) -> None:
    """A plugin installed from a path links the owner's own folder, so edits
    apply on reload: a reload the owner asks for takes the files now on disk
    as the plugin's pin. npm and git installs keep the pin of their install,
    and a start checks every pin as it is."""
    from openprogram.state.safeguards.extension_supply_chain import (
        compute_directory_sha256,
        get_extension_supply_chain_store,
    )

    store = get_extension_supply_chain_store()
    pin = store.get_pin("plugin", p.name)
    if pin is None or pin.source != "link" or pin.signature_b64 or not p.manifest.root:
        return
    try:
        store.record_pin("plugin", p.name, compute_directory_sha256(Path(p.manifest.root)), source="link")
    except Exception:  # noqa: BLE001 - the load reports the mismatch
        _log.warning("plugin %s pin not refreshed on reload", p.name, exc_info=True)


def reload_plugin(name: str) -> Plugin:
    """Unload, re-read the manifest and its files from disk, load again.

    A plugin that fails to come back stays enabled with its error, so the
    next fix and reload (or restart) brings it back.
    """
    paths.sanitize_name(name)
    with _lock:
        p = _plugins.get(name)
        if not p:
            raise KeyError(f"unknown plugin: {name}")
        if p.loaded:
            _deactivate(p)
        rescan()
        p = _plugins.get(name)
        if p is None:
            raise KeyError(f"plugin {name} is no longer installed")
        _repin_linked(p)
    try:
        return load_plugin(name)
    except Exception:
        with _lock:
            s = _load_enabled()
            s.add(name)
            _save_enabled(s)
        raise


def load_enabled() -> dict[str, str]:
    """Load every plugin the profile has enabled, dependencies first.

    Called once at worker startup. Returns ``{name: error}`` for the ones
    that could not load; they stay enabled so a fix takes effect on reload.
    """
    with _lock:
        rescan()
        wanted = [p for p in _plugins.values() if p.enabled and not p.loaded]
    failures: dict[str, str] = {}
    pending = {p.name: p for p in wanted}
    while pending:
        ready = [n for n, p in pending.items()
                 if all(dep not in pending for dep in p.manifest.requires)]
        if not ready:  # a dependency cycle: try them anyway, each reports why
            ready = list(pending)
        for name in sorted(ready):
            pending.pop(name)
            try:
                load_plugin(name)
            except Exception as exc:
                failures[name] = str(exc)
                with _lock:
                    s = _load_enabled()
                    s.add(name)
                    _save_enabled(s)
                    if name in _plugins:
                        _plugins[name].enabled = True
    return failures


# ---------- 公共 getter ----------

def list_plugins() -> list[Plugin]:
    with _lock:
        if not _plugins:
            try:
                rescan()
            except Exception as e:
                _errors["__scan__"] = str(e)
        return list(_plugins.values())


def get_plugin(name: str) -> Plugin | None:
    with _lock:
        if not _plugins:
            try:
                rescan()
            except Exception:
                # A lookup must not fail because discovery did; the plugin
                # reads as absent.
                _log.warning("plugin rescan failed while looking up %s", name,
                             exc_info=True)
        return _plugins.get(name)


def all_errors() -> dict[str, str]:
    with _lock:
        out = dict(_errors)
        for p in _plugins.values():
            if p.error:
                out.setdefault(p.name, p.error)
        return out
