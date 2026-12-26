"""Inventory helpers + Hermes-style welcome banner for the CLI chat REPL."""
from __future__ import annotations

import os

from openprogram.host._platform.language import tr


def _tool_inventory() -> tuple[int, list[str]]:
    from openprogram.programs import list_available, list_registered_agent_tools
    names = list_available()  # only tools whose check_fn currently passes
    # Prefer the gated list; if the helper returns empty (no gating), fall
    # back to the full registry so the banner isn't misleadingly blank.
    if not names:
        names = list_registered_agent_tools()
    return len(names), names


def _skill_inventory() -> tuple[int, list[tuple[str, str]]]:
    """Return (count, [(name, description), ...]) for enabled skills.

    Leaves out those switched off on the Skills page or for the default Agent.
    """
    try:
        from openprogram.extensions.skills.loader import offered_skills
        from openprogram.operations.setup import read_disabled_skills
        skills = offered_skills(os.getcwd())
        disabled = read_disabled_skills()
        skills = [s for s in skills if s.name not in disabled]
    except Exception:
        return 0, []
    return len(skills), [(s.name, getattr(s, "description", "") or "") for s in skills]


def _application_inventory() -> tuple[int, list[str]]:
    """Return (count, [name, ...]) of the harnesses installed on this machine.

    A harness is a git repository recorded in ``~/.openprogram/programs/``
    by ``openprogram programs install <directory | git URL | owner/repo>``.
    """
    try:
        from openprogram.programs._host.registry import _iter_external_harness_dirs
        names = [name for name, _root in _iter_external_harness_dirs()]
        return len(names), names
    except Exception:
        return 0, []


def _section_text(label: str, items: list[str], count: int, accent: str,
                  empty_msg: str = "") -> "Text":  # noqa: F821
    from rich.text import Text
    t = Text()
    t.append(f"{label} ", style="bold")
    t.append(f"({count})\n", style="dim")
    if count == 0:
        t.append(empty_msg or tr("none", "无"), style="dim italic")
        return t
    preview = items[:6]
    t.append(", ".join(preview), style=accent)
    if count > len(preview):
        t.append(tr(f" (+{count - len(preview)} more)", f"（另有 {count - len(preview)} 个）"), style="dim")
    return t


def _print_banner(console, provider: str, model: str,
                  agent_id: str = "", session_id: str = "") -> None:
    """Welcome banner: session metadata on top, capability inventory below.

    Layout:

      ┌──── OpenProgram ────────────────────────┐
      │                                         │
      │    Model: openai-codex / gpt-5.5        │
      │    Agent: main                          │
      │  Session: local_xxx                     │
      │                                         │
      │  Tools (50)            Skills (1)       │
      │  tool_search, ...      agentic-programming
      │                                         │
      │  Functions (9)         Applications (0) │
      │  ask_user, ...         no applications  │
      │                                         │
      │  50 tools · 1 skills · 9 functions ·    │
      │  /help for commands                     │
      └─────────────────────────────────────────┘

    The detailed inventory rows are preserved (the user explicitly
    asked for them — they're how you discover what tools / skills /
    functions are loaded without leaving the prompt). The Model /
    Agent / Session header rows are added on top because the user
    needs to know which agent owns the session and which model
    backs it — that info used to only appear in the panel title and
    was easy to miss.
    """
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text
    from rich import box

    # Strip the redundant ``provider:`` prefix from a model id like
    # ``openai-codex:gpt-5.5`` so the banner doesn't say
    # ``openai-codex / openai-codex:gpt-5.5``.
    pretty_model = model
    if isinstance(model, str) and ":" in model:
        head, _, tail = model.partition(":")
        if head == provider:
            pretty_model = tail

    tool_count, tool_names = _tool_inventory()
    skill_count, skill_items = _skill_inventory()
    app_count, app_names = _application_inventory()

    # --- Header rows: Model / Agent / Session ---------------------
    header = Table.grid(padding=(0, 1))
    header.add_column(style="dim", justify="right")
    header.add_column()
    header.add_row(tr("Model:", "模型："), Text(f"{provider} / {pretty_model}", style="bold cyan"))
    if agent_id:
        header.add_row(tr("Agent:", "Agent："), Text(agent_id, style="green"))
    if session_id:
        header.add_row(tr("Session:", "对话："), Text(session_id, style="dim"))

    # --- Inventory grid (Tools/Skills then Applications) ---
    grid = Table.grid(padding=(0, 2), expand=True)
    grid.add_column(ratio=1)
    grid.add_column(ratio=1)

    grid.add_row(
        _section_text(tr("Tools", "工具"), tool_names, tool_count, "cyan"),
        _section_text(tr("Skills", "技能"), [n for n, _ in skill_items], skill_count,
                      "magenta", empty_msg=tr("no skills loaded", "没有加载技能")),
    )
    grid.add_row(Text(""), Text(""))  # spacer
    grid.add_row(
        _section_text(tr("Applications", "应用"), app_names, app_count, "yellow",
                      empty_msg=tr("no applications registered", "没有已注册的应用")),
        Text(""),
    )

    # --- Footer: totals + /help hint -----------------------------
    footer = Text()
    footer.append(tr(f"{tool_count} tools", f"{tool_count} 个工具"), style="cyan")
    footer.append(" · ")
    footer.append(tr(f"{skill_count} skills", f"{skill_count} 个技能"), style="magenta")
    footer.append(" · ")
    footer.append(tr(f"{app_count} apps", f"{app_count} 个应用"), style="yellow")
    footer.append(tr(" · /help for commands", " · 用 /help 查看命令"), style="dim")

    panel_body = Table.grid(padding=(1, 0))
    panel_body.add_row(header)
    panel_body.add_row(grid)
    panel_body.add_row(footer)

    console.print()
    console.print(Panel(
        panel_body,
        title=Text("OpenProgram", style="bold bright_blue"),
        border_style="bright_blue",
        box=box.ROUNDED,
        padding=(1, 2),
    ))
