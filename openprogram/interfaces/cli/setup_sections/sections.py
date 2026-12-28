"""Per-section runners: providers / model / tools / agent / skills / ui /
memory / profile / tts. Each ``run_*_section`` returns 0 on success, 1
on user-cancel or failure.

Prompts (``_choose_one``, ``_checkbox``, ``_text``, ``_confirm``,
``_password``) come from ``prompts``; config storage comes from
``openprogram.state.user.config`` and ``openprogram.state.user.preferences``.
"""
from __future__ import annotations

from typing import Any

from openprogram.host._platform.language import said, tr


def _cancelled() -> int:
    print(tr("Cancelled.", "已取消。"))
    return 1


def _ensure_default_agent():
    """Return the default agent, creating an empty ``main`` if none exists."""
    from openprogram.runtime.agent_registry.builtin_agents import ensure_default_agent
    return ensure_default_agent()


def run_view_section() -> int:
    """Ask what OpenProgram is mainly for; the answer picks the simple or the full view."""
    from openprogram.interfaces.cli.setup_sections.prompts import _choose_key
    from openprogram.state.settings import set_setting, setting_value

    views = {"everyday": "simple", "code": "full", "both": "full"}
    picked = _choose_key(tr("What do you mainly use OpenProgram for?", "你主要用 OpenProgram 做什么？"), {
        "everyday": tr("Everyday tasks: writing, files, research", "日常事务：写作、整理文件、查资料"),
        "code": tr("Writing code", "编写代码"),
        "both": tr("Both", "两者都有"),
    }, next(answer for answer, view in views.items() if view == setting_value("interface.view")))
    if picked is None:
        return _cancelled()
    result = set_setting("interface.view", views[picked])
    if result.get("error"):
        print(tr("Not saved: ", "没有保存：") + str(result["error"]))
        return 1
    shown = {"simple": "简洁视图", "full": "完整视图"}.get(result["value"], result["value"])
    print(tr(f"View: {result['value']}. Change it any time with /simple-view or in Settings > General.",
             f"已选择{shown}。随时可以用 /simple-view 或在“设置 > 通用”中更改。"))
    return 0


def run_providers_section() -> int:
    """Provider setup — always interactive. Imports CLI logins, OAuth, or
    pasted API keys. QuickStart can't skip — at least one provider required.
    """
    from openprogram.interfaces.cli.commands.providers.interactive import run_interactive_setup
    return run_interactive_setup()


def run_model_section() -> int:
    """Pick the model new chats start on; recorded as the last used model."""
    from openprogram.interfaces.cli.setup_sections.prompts import _choose_key
    from openprogram.models import listing as mc
    from openprogram.models.providers.catalog.last_used import read_last_used_model, record_last_used_model
    enabled = mc.list_enabled_models()
    if not enabled:
        print(tr("No enabled models yet. Enable a provider in "
                 "`openprogram providers setup`, then rerun "
                 "`openprogram config model`.",
                 "还没有启用的模型。请先用 `openprogram providers setup` 启用一个服务商，"
                 "再运行 `openprogram config model`。"))
        return 1

    last = read_last_used_model()
    picked = _choose_key(tr("Model for new chats:", "新对话使用的模型："),
                         {f"{m['provider']}/{m['id']}": f"{m['provider']}/{m['id']}  ({m.get('name', m['id'])})" for m in enabled},
                         f"{last[0]}/{last[1]}" if last else None)
    if picked is None:
        return _cancelled()
    provider, model = picked.split("/", 1)
    record_last_used_model(provider, model)
    print(tr(f"New chats start on {provider}/{model} until you pick another model.",
             f"新对话将使用 {provider}/{model}，直到你选择其他模型。"))
    return 0


def run_tools_section() -> int:
    """Pick which tools the default agent can use."""
    from openprogram.interfaces.cli.setup_sections.prompts import _checkbox
    from openprogram.programs import list_registered_agent_tools
    from openprogram.runtime.agent_registry import manager as _agents
    agent = _ensure_default_agent()
    disabled = set((agent.tools or {}).get("disabled") or [])
    names = sorted(list_registered_agent_tools())
    items = [(n, n not in disabled) for n in names]

    picked = _checkbox(tr(f"Tools for agent `{agent.id}`:", f"Agent `{agent.id}` 可用的工具："), items)
    if picked is None:
        return _cancelled()
    new_disabled = sorted(set(names) - set(picked))
    _agents.update(agent.id, {"tools": {"disabled": new_disabled}})
    print(tr(f"Enabled: {len(picked)} / {len(names)} tools", f"已启用 {len(picked)} / {len(names)} 个工具"))
    if new_disabled:
        print(tr("Disabled: ", "已停用：") + ", ".join(new_disabled))
    return 0


def run_agent_section() -> int:
    """Default reasoning effort for the default agent."""
    from openprogram.interfaces.cli.setup_sections.prompts import _choose_one
    from openprogram.runtime.agent_registry import manager as _agents
    from openprogram.runtime.agent_registry import runtime_registry as _runtimes
    agent = _ensure_default_agent()
    current = agent.thinking_effort or "medium"

    levels = ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"]
    picked = _choose_one(
        tr(f"Reasoning effort for agent `{agent.id}`:", f"Agent `{agent.id}` 的思考强度："), levels, current,
    )
    if picked is None:
        return _cancelled()
    _agents.update(agent.id, {"thinking_effort": picked})
    _runtimes.invalidate(agent.id)
    print(tr(f"Agent {agent.id}: reasoning effort = {picked}", f"Agent {agent.id}：思考强度 = {picked}"))
    return 0


def run_skills_section() -> int:
    """Pick which skills (SKILL.md entries) are enabled."""
    from openprogram.interfaces.cli.setup_sections.prompts import _checkbox
    try:
        from openprogram.extensions.skills import list_skills
        skills = list_skills()
    except Exception as e:
        print(tr("Failed to scan skills: ", "无法扫描技能：") + said(e))
        return 1
    if not skills:
        print(tr("Skills: no skills discovered.", "没有找到技能。"))
        return 0

    from openprogram.runtime.agent_registry import manager as _agents
    agent = _ensure_default_agent()
    disabled = set((agent.skills or {}).get("disabled") or [])
    names = sorted(s.name for s in skills)
    items = [(n, n not in disabled) for n in names]

    picked = _checkbox(tr(f"Skills for agent `{agent.id}`:", f"Agent `{agent.id}` 可用的技能："), items)
    if picked is None:
        return _cancelled()
    new_disabled = sorted(set(names) - set(picked))
    _agents.update(agent.id, {"skills": {"disabled": new_disabled}})
    print(tr(f"Enabled: {len(picked)} / {len(names)} skills", f"已启用 {len(picked)} / {len(names)} 个技能"))
    if new_disabled:
        print(tr("Disabled: ", "已停用：") + ", ".join(new_disabled))
    return 0


def run_ui_section() -> int:
    """Web UI settings — rendered from the config schema's Ports group, so
    this wizard, the TUI panel, and ``openprogram config`` never drift."""
    from openprogram.interfaces.cli.setup_sections.prompts import prompt_schema_group
    from openprogram.state.user.preferences import read_ui_prefs
    rc = prompt_schema_group("Ports")
    if rc != 0:
        return rc
    p = read_ui_prefs()
    print(tr(f"UI: web_port={p['web_port']}, open_browser={p['open_browser']}",
             f"界面：端口 {p['web_port']}，{'自动' if p['open_browser'] else '不自动'}打开浏览器"))
    print(tr("Takes effect on the next `openprogram web` / `openprogram worker` start.",
             "下次启动 `openprogram web` 或 `openprogram worker` 时生效。"))
    return 0


def run_memory_section() -> int:
    """Memory backend for the ``memory`` tool. local | none."""
    from openprogram.interfaces.cli.setup_sections.prompts import _choose_one
    from openprogram.state.user.config import read_config, update_config
    cfg = read_config()
    cur = (cfg.get("memory", {}) or {}).get("backend") or "local"
    choices = ["local", "none"]
    picked = _choose_one(tr("Memory backend:", "记忆后端："), choices, cur)
    if picked is None:
        return _cancelled()
    update_config(
        lambda current: current.setdefault("memory", {}).__setitem__("backend", picked),
    )
    print(tr(f"Memory backend: {picked}", f"记忆后端：{picked}"))
    if picked == "none":
        from openprogram.state.memory.tool_names import MEMORY_TOOL_NAMES
        names = " / ".join(MEMORY_TOOL_NAMES)
        print(tr(f"({names} are hidden from the model until a backend is selected.)",
                 f"（选择后端之前，模型看不到 {names}。）"))
    return 0


def run_profile_section() -> int:
    """Named profile (active config slot). Only persists the name; per-
    profile isolation lives in the ``--profile`` launch flag."""
    from openprogram.interfaces.cli.setup_sections.prompts import _text
    from openprogram.state.user.config import read_config, update_config
    cfg = read_config()
    cur = cfg.get("profile", "default") or "default"
    name = _text(tr("Active profile name:", "当前 profile 的名称："), default=cur)
    if not name:
        return _cancelled()
    update_config(
        lambda current: current.__setitem__("profile", name),
    )
    print(tr(f"Active profile: {name}", f"当前 profile：{name}"))
    print(tr("[info] Per-profile config isolation is not wired yet — only "
             "the active-profile name is persisted.",
             "[提示] 这里只保存 profile 的名称，还不会按 profile 隔离配置。"))
    return 0


def run_search_section() -> int:
    """Pick the default web_search backend.

    "auto" means "use priority order, take the highest-priority available
    one at search time"; any explicit pick wins over priority if available.
    Each entry is annotated with its env var + configured/unconfigured
    status so users know which need an API key first.
    """
    from openprogram.interfaces.cli.setup_sections.prompts import _choose_key
    from openprogram.state.user.preferences import (
        read_search_default_provider,
        write_search_default_provider,
    )
    # Import the registry the same way the tool does — populates the
    # builtin provider list as a side effect of importing `providers`.
    from openprogram.programs.tools.web.web_search.registry import registry as _wsr
    import openprogram.programs.tools.web.web_search.providers  # noqa: F401

    providers = list(_wsr.all())
    if not providers:
        print(tr("No web_search providers registered.", "没有已注册的 web_search 服务商。"))
        return 1

    current = read_search_default_provider() or "auto"

    def _key_set(env_var: str | None) -> bool:
        if not env_var:
            return True
        from openprogram.models.auth.services import key_for_env_var
        try:
            return bool(key_for_env_var(env_var))
        except Exception:
            return False

    options = {"auto": tr("auto  (highest-priority available)", "auto（可用服务商中优先级最高的）")}
    for p in providers:
        env_var = (list(getattr(p, "requires_env", ()) or []) or [None])[0]
        configured = _key_set(env_var)
        try:
            available = bool(p.is_available())
        except Exception:
            available = False
        if env_var:
            status = tr("available", "可用") if available else (
                tr("configured but inactive", "已配置，但不可用") if configured else tr(f"needs {env_var}", f"需要 {env_var}")
            )
        else:
            status = tr("no key needed", "不需要 key")
        options[p.name] = tr(f"{p.name}  ({status})", f"{p.name}（{status}）")

    name = _choose_key(tr("Default web search backend:", "默认的网页搜索后端："), options, current)
    if name is None:
        return _cancelled()
    write_search_default_provider(None if name == "auto" else name)
    if name == "auto":
        print(tr("Default search backend: auto (priority order)", "默认搜索后端：auto（按优先级）"))
    else:
        print(tr(f"Default search backend: {name}", f"默认搜索后端：{name}"))

    # If the user picked a backend that isn't ready (its required env
    # var is missing or its is_available() returns False), surface the
    # catalog setup hint so the CLI flow tells them where to go next
    # instead of leaving them staring at "configured but inactive".
    # We don't try to handle key entry in the TUI — the webui Settings
    # page owns that. The TUI just hints the path forward.
    if name != "auto":
        picked_provider = next(
            (p for p in providers if p.name == name), None,
        )
        try:
            picked_available = bool(picked_provider and picked_provider.is_available())
        except Exception:
            picked_available = False
        if picked_provider and not picked_available:
            from openprogram.programs.tools.web.web_search import catalog as _wsc
            info = _wsc.get(name)
            if info and (info.signup_url or info.setup_steps):
                print()
                print(tr(f"To enable {info.name}:", f"启用 {info.name}："))
                steps = info.setup_steps or []
                for i, step in enumerate(tr(steps, info.setup_steps_zh or steps), 1):
                    print(f"  {i}. {step}")
                if info.signup_url:
                    print(tr("  Signup: ", "  注册：") + info.signup_url)
                if info.docs_url:
                    print(tr("  Docs:   ", "  文档：") + info.docs_url)
                print(tr("  Finish key entry in Settings → Web Search in the webui.",
                         "  最后在网页界面的“设置 → 网页搜索”中填写 key。"))
    return 0


def run_tts_section() -> int:
    """Text-to-speech backend + credentials."""
    from openprogram.interfaces.cli.setup_sections.prompts import _choose_one, _password
    from openprogram.state.user.config import read_config, update_config
    cfg = read_config()
    tts = cfg.get("tts", {}) or {}
    cur_prov = tts.get("provider") or "none"

    providers = [
        "none",
        "openai",
        "elevenlabs",
    ]
    picked = _choose_one(tr("TTS provider:", "语音合成（TTS）服务商："), providers, cur_prov)
    if picked is None:
        return _cancelled()

    entry: dict[str, Any] = {"provider": picked}
    prompted_key: tuple[str, str] | None = None
    if picked in ("openai", "elevenlabs"):
        env_map = {
            "openai": "OPENAI_API_KEY",
            "elevenlabs": "ELEVENLABS_API_KEY",
        }
        entry["api_key_env"] = env_map[picked]
        from openprogram.models.auth.services import key_for_env_var
        if not key_for_env_var(entry["api_key_env"]):
            key = _password(tr(f"{entry['api_key_env']} (leave blank to set later):", f"{entry['api_key_env']}（留空表示以后再设置）："))
            if key:
                prompted_key = (entry["api_key_env"], key)

    if prompted_key is not None:
        from openprogram.models.auth.services import save_key
        save_key(prompted_key[0], prompted_key[1], source="cli")

    def update(current: dict) -> None:
        current["tts"] = entry

    update_config(update)
    print(tr(f"TTS: {picked}", f"语音合成：{picked}"))
    if picked != "none":
        print(tr("The terminal's plain chat reads each reply aloud with it. In the App and the browser, the speaker "
                 "button under a reply does.",
                 "终端的纯文本聊天会用它朗读每条回复。在 App 和浏览器中，点击回复下方的喇叭按钮来朗读。"))
    return 0
