"""Setup wizard orchestrator: intro / mode select / linear walk / summary
/ next-action picker. Plus the OpenClaw-style ``run_configure_menu`` loop.

Section lists are defined here because both ``run_full_setup`` (linear
walk) and ``run_configure_menu`` (pick-loop) need the same metadata.
"""
from __future__ import annotations

from openprogram.host._platform.language import tr
from openprogram.interfaces.cli.terminal import fit
from openprogram.interfaces.cli.setup_sections.sections import (
    run_view_section,
    run_providers_section,
    run_model_section,
    run_tools_section,
    run_agent_section,
    run_skills_section,
    run_ui_section,
    run_memory_section,
    run_profile_section,
    run_search_section,
    run_tts_section,
)
from openprogram.interfaces.cli.setup_sections.channels import run_channels_section
from openprogram.interfaces.cli.setup_sections.backend import run_backend_section


# QuickStart = the things a user MUST answer to have a working chat:
#   provider login, model, reasoning effort.
# Advanced   = detail knobs with sane defaults, plus channel bots which
#   are an opt-in "let external users talk to my agent" feature.
# A row is the section's name, its title and its description, each in both
# languages (``tr(*title)`` when shown), and what runs it.
_QUICKSTART_SECTIONS = [
    ("view", ("What you use OpenProgram for", "你用 OpenProgram 做什么"),
     ("Sets how much the windows show. The simple view tells steps in ordinary "
      "words and leaves out branches, diffs and terminals.",
      "决定界面显示多少内容。简洁视图用平常的话说明步骤，不显示分支、差异和终端。"),
     run_view_section),
    ("providers", ("Connect LLM provider(s)", "连接模型服务商"),
     ("Import existing CLI logins (Claude Code / Codex / Gemini / GH CLI), "
      "or add API keys. At least one provider is required.",
      "导入命令行工具已有的登录（Claude Code、Codex、Gemini、GH CLI），或添加 API key。至少需要一个服务商。"),
     run_providers_section),
    ("model", ("Pick a chat model", "选择对话模型"),
     ("New conversations start on the model you used last; pick the first one here.",
      "新对话使用你上次用过的模型，在这里选择第一个。"),
     run_model_section),
    ("agent", ("Default reasoning effort", "默认思考强度"),
     ("How hard should the model think by default? "
      "low = fastest, xhigh = deepest.",
      "模型默认思考多少？low 最快，xhigh 最深入。"),
     run_agent_section),
]

_ADVANCED_EXTRA_SECTIONS = [
    ("tools", ("Enable / disable tools", "启用或停用工具"),
     ("Which of the built-in tools should the agent have access to. "
      "QuickStart enables everything.",
      "Agent 可以使用哪些内置工具。快速设置会全部启用。"),
     run_tools_section),
    ("skills", ("Enable / disable skills", "启用或停用技能"),
     ("SKILL.md instruction packs the agent can load on demand. "
      "QuickStart enables everything discovered.",
      "Agent 按需加载的 SKILL.md 说明。快速设置会启用找到的全部技能。"),
     run_skills_section),
    ("channels", ("Chat-channel bots (optional)", "聊天渠道机器人（可选）"),
     ("Let Telegram / Discord / Slack / WeChat / Feishu / DingTalk users talk to your agent. "
      "Leave for later if you only want local chat.",
      "让 Telegram、Discord、Slack、微信、飞书或钉钉用户与你的 Agent 对话。只在本机对话时可以以后再设置。"),
     run_channels_section),
    ("tts", ("Text-to-speech", "语音合成（TTS）"),
     ("Spoken replies in CLI chat. Providers: openai / elevenlabs. "
      "QuickStart leaves TTS off.",
      "在命令行聊天中朗读回复。服务商：openai、elevenlabs。快速设置不开启。"),
     run_tts_section),
    ("ui", ("Web UI preferences", "网页界面偏好"),
     ("Port and auto-open-browser for `openprogram web`. "
      "QuickStart uses 18100 with auto-open.",
      "`openprogram web` 的端口，以及是否自动打开浏览器。快速设置使用端口 18100，并自动打开。"),
     run_ui_section),
    ("memory", ("Memory backend", "记忆后端"),
     ("Local JSON store or 'none' (disables the memory tool). "
      "QuickStart uses local.",
      "local 为本机 JSON 存储，none 停用记忆工具。快速设置使用 local。"),
     run_memory_section),
    ("search", ("Web search backend", "网页搜索后端"),
     ("Default backend for the `web_search` tool. 'auto' picks the "
      "highest-priority configured provider; pin one (Tavily / Brave / "
      "Google PSE / …) to force it.",
      "`web_search` 工具的默认后端。auto 使用已配置服务商中优先级最高的；也可以固定使用一个（Tavily、Brave、Google PSE 等）。"),
     run_search_section),
    ("profile", ("Named profile", "命名的 profile"),
     ("Stored profile name. Per-profile state-dir isolation is done via "
      "`--profile <name>` at launch. QuickStart uses 'default'.",
      "保存的 profile 名称。启动时用 `--profile <名称>` 才会使用独立的状态目录。快速设置使用 default。"),
     run_profile_section),
    ("backend", ("Machines", "机器"),
     ("The machines a project can be on: this computer, or a machine with a "
      "shell. A project's conversations run on its machine. QuickStart adds none.",
      "项目所在的机器：这台电脑，或一台有 shell 的机器。项目的对话在它所在的机器上运行。快速设置不添加机器。"),
     run_backend_section),
]


def _section_header(idx: int, total: int, title: str, desc: str) -> None:
    """Rich-aware section header; falls back to plain text."""
    try:
        from rich.console import Console
        from rich.panel import Panel
        from rich.text import Text
        console = Console()
        console.print()
        header = Text(tr(f"Step {idx}/{total}  ", f"第 {idx} 步，共 {total} 步  "), style="bold bright_blue")
        header.append(title, style="bold")
        body = Text(desc, style="dim")
        console.print(Panel(body, title=header, border_style="bright_blue",
                            padding=(0, 1)))
    except ImportError:
        print()
        print(tr(f"--- Step {idx}/{total}: {title} ---", f"--- 第 {idx} 步，共 {total} 步：{title} ---"))
        print(f"    {desc}")


def _print_intro() -> None:
    try:
        from rich.console import Console
        from rich.panel import Panel
        from rich.text import Text
        console = Console()
        body = Text()
        body.append(tr("Welcome to OpenProgram.\n\n", "欢迎使用 OpenProgram。\n\n"), style="bold bright_blue")
        body.append(
            tr("  ▸ QuickStart — what you use it for, provider login, model, reasoning "
               "effort, optional chat channels\n"
               "  ▸ Advanced   — everything in QuickStart, plus tool toggles, "
               "skills, TTS, Web UI port, memory backend, profile, terminal "
               "backend\n\n",
               "  ▸ 快速设置 — 用途、服务商登录、模型、思考强度，以及可选的聊天渠道\n"
               "  ▸ 高级设置 — 快速设置的全部内容，以及工具开关、技能、语音合成、\n"
               "               网页界面端口、记忆后端、profile 和机器\n\n"),
            style="dim",
        )
        body.append(
            tr("All prompts use arrow keys + Enter. Ctrl+C exits; partial "
               "progress is saved. Rerun any section alone with "
               "`openprogram config <name>`.",
               "所有选择都用方向键和回车。按 Ctrl+C 退出，已完成的部分会保存。"
               "用 `openprogram config <名称>` 可以单独重新设置某一项。"),
            style="dim italic",
        )
        console.print()
        console.print(Panel(body, title=Text(tr("OpenProgram setup", "OpenProgram 设置"),
                                             style="bold bright_blue"),
                            border_style="bright_blue", padding=(1, 2)))
    except ImportError:
        print()
        print("=" * 60)
        print(tr("  OpenProgram setup", "  OpenProgram 设置"))
        print("=" * 60)
        print(tr("  QuickStart — view/provider/model/effort/channels",
                 "  快速设置 — 视图、服务商、模型、思考强度、渠道"))
        print(tr("  Advanced   — + tools/skills/tts/ui/memory/profile/backend",
                 "  高级设置 — 另有工具、技能、语音合成、界面、记忆、profile、机器"))
        print(tr("All prompts use arrow keys + Enter.", "所有选择都用方向键和回车。"))
        print(tr("Ctrl+C to exit; partial progress is saved.", "按 Ctrl+C 退出，已完成的部分会保存。"))
        print()


def _print_summary() -> None:
    """Recap the stored config at the end of the wizard."""
    from openprogram.state.user.config import read_config
    from openprogram.models.providers.catalog.last_used import read_last_used_model
    cfg = read_config()
    last = read_last_used_model()
    model_label = f"{last[0]}/{last[1]}" if last else tr("(none yet)", "（尚未选择）")
    none = tr("(none)", "（无）")
    effort = str((cfg.get("agent") or {}).get("thinking_effort", "medium"))
    try:
        from rich.console import Console
        from rich.table import Table
        console = Console()
        tbl = Table.grid(padding=(0, 2))
        tbl.add_column(style="bold")
        tbl.add_column()
        tbl.add_row(tr("model:", "模型："), model_label)
        tbl.add_row(tr("thinking effort:", "思考强度："), effort)
        tools_disabled = (cfg.get("tools", {}) or {}).get("disabled", []) or []
        tbl.add_row(tr("disabled tools:", "已停用的工具："),
                    ", ".join(tools_disabled) if tools_disabled else none)
        channels = cfg.get("channels", {}) or {}
        enabled_ch = [k for k, v in channels.items() if isinstance(v, dict) and v.get("enabled")]
        tbl.add_row(tr("channels:", "渠道："),
                    ", ".join(enabled_ch) if enabled_ch else none)
        tts = (cfg.get("tts") or {}).get("provider") or "none"
        tbl.add_row(tr("tts:", "语音合成："), tts)
        profile = cfg.get("profile", "default")
        tbl.add_row(tr("profile:", "profile："), profile)
        console.print()
        console.print(f"[bold green]{tr('Setup complete.', '设置完成。')}[/]")
        console.print(tbl)
    except ImportError:
        print(tr("\nSetup complete.", "\n设置完成。"))
        print(f"  {fit(tr('model:', '模型：'), 18)}{model_label}")
        print(f"  {fit(tr('thinking effort:', '思考强度：'), 18)}{effort}")

    print(tr("Used another agent app before? `openprogram import` lists the MCP servers, skills, instructions and "
             "settings it can copy from Claude Code, Claude Desktop, Codex, Cursor and others.",
             "以前用过其他 Agent 应用？`openprogram import` 会列出能从 Claude Code、Claude Desktop、Codex、Cursor 等"
             "复制过来的 MCP 服务器、技能、指令和设置。"))
    print(tr("Optional desktop access: open Settings > System on the execution computer before using desktop control. "
             "Ordinary chat needs no screen permission; setup never opens system permission prompts automatically.",
             "可选的桌面访问：使用桌面控制之前，先在执行任务的电脑上打开“设置 > 系统”。"
             "普通对话不需要屏幕权限；设置过程不会自动弹出系统权限请求。"))


def _mode_select() -> str | None:
    from openprogram.interfaces.cli.setup_sections.prompts import _choose_key
    return _choose_key(tr("Setup mode:", "设置方式："), {
        "quickstart": tr("QuickStart   — view / provider / model / effort / channels",
                         "快速设置 — 视图、服务商、模型、思考强度、渠道"),
        "advanced": tr("Advanced     — QuickStart + tools / skills / tts / ui / memory / profile / backend",
                       "高级设置 — 快速设置，以及工具、技能、语音合成、界面、记忆、profile、机器"),
    }, "quickstart")


def _pick_next_action() -> str:
    """Returns: 'chat' | 'web' | 'later'."""
    from openprogram.interfaces.cli.setup_sections.prompts import _choose_key
    return _choose_key(tr("How do you want to start?", "接下来怎样开始？"), {
        "chat": tr("Chat in terminal (recommended)", "在终端中对话（推荐）"),
        "web": tr("Open the Web UI", "打开网页界面"),
        "later": tr("Do this later", "以后再说"),
    }, "chat") or "later"


def _print_cancelled() -> None:
    message = tr("Cancelled. Partial progress is saved — run `openprogram setup` again to pick up.",
                 "已取消。已完成的部分已保存，再次运行 `openprogram setup` 可以继续。")
    try:
        from rich.console import Console
        Console().print(f"\n[yellow]{message}[/]")
    except ImportError:
        print(f"\n{message}")


def _run_setup_inner(mode: str) -> int:
    """Both QuickStart and Advanced walk _QUICKSTART_SECTIONS; Advanced
    then additionally walks _ADVANCED_EXTRA_SECTIONS.
    """
    sections = list(_QUICKSTART_SECTIONS)
    if mode == "advanced":
        sections += list(_ADVANCED_EXTRA_SECTIONS)
    total = len(sections)

    for i, (name, title, desc, fn) in enumerate(sections, 1):
        _section_header(i, total, tr(*title), tr(*desc))
        rc = fn()
        if rc != 0:
            print(tr(f"[warn] {name} exited with status {rc}; continuing.", f"[警告] {name} 以状态 {rc} 结束，继续下一项。"))

    _print_summary()

    next_action = _pick_next_action()
    if next_action == "chat":
        try:
            from openprogram.interfaces.cli.chat import run_cli_chat
            run_cli_chat()
        except Exception as e:  # noqa: BLE001
            print(tr(f"[setup] couldn't launch chat: {type(e).__name__}: {e}",
                     f"[setup] 无法启动聊天：{type(e).__name__}: {e}"))
            print(tr("Run `openprogram` manually.", "请手动运行 `openprogram`。"))
    elif next_action == "web":
        try:
            from openprogram.interfaces.cli.application import _cmd_web
            _cmd_web(None, None)
        except Exception as e:  # noqa: BLE001
            print(tr(f"[setup] couldn't launch web UI: {type(e).__name__}: {e}",
                     f"[setup] 无法启动网页界面：{type(e).__name__}: {e}"))
            print(tr("Run `openprogram web` manually.", "请手动运行 `openprogram web`。"))
    else:
        print(tr("\nRun `openprogram` when ready.", "\n准备好后运行 `openprogram`。"))
    return 0


def run_full_setup() -> int:
    """Linear onboarding: intro → mode select → sections → summary → next-action."""
    try:
        _print_intro()
        mode = _mode_select()
        if mode is None:
            _print_cancelled()
            return 0
        return _run_setup_inner(mode)
    except KeyboardInterrupt:
        _print_cancelled()
        return 130


def run_configure_menu() -> int:
    """OpenClaw-style pick-loop: pick a section, run it, repeat until 'Continue'."""
    from openprogram.interfaces.cli.setup_sections.prompts import _choose_key
    section_map = {s[0]: s for s in [*_QUICKSTART_SECTIONS, *_ADVANCED_EXTRA_SECTIONS]}

    try:
        while True:
            key = _choose_key(tr("Select a section to configure:", "选择要设置的部分："), {
                **{name: tr(*title) for name, title, _desc, _fn in section_map.values()},
                "done": tr("Continue (done)", "继续（完成）"),
            }, "done")
            if key in (None, "done"):
                return 0
            _, _, desc, fn = section_map[key]
            print()
            print(tr(*desc))
            rc = fn()
            if rc != 0:
                print(tr(f"[warn] {key} exited with status {rc}.", f"[警告] {key} 以状态 {rc} 结束。"))
    except KeyboardInterrupt:
        _print_cancelled()
        return 130
