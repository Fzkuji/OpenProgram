"""Upgrade a shared native Codex gateway connection to independent App and CLI settings."""
from __future__ import annotations

from openprogram.state.user.config import update_config

from .. import stash
from ..agent_accounts import KEY
from ..agents import engine, find, marks, own_mcp


def _copy_provider_pins(cfg: dict) -> None:
    for provider in (cfg.get("providers") or {}).values():
        pins = provider.get(KEY) if isinstance(provider, dict) else None
        if not isinstance(pins, dict):
            continue
        existing = {str(k).strip().lower(): v for k, v in pins.items()}
        if "codex_cli" not in existing and isinstance(existing.get("codex"), str):
            pins["codex_cli"] = existing["codex"]


def migrate_codex_cli() -> bool:
    """Run before ordinary startup rewiring. An old profile-only connection
    must stay pending if the terminal cannot yet be configured."""
    done, quit_restored = marks.codex_split_state()
    if done:
        return True
    record = stash.entry("codex")
    values = (record or {}).get("values") or quit_restored.get("codex") or {}
    if not values.get("model") or (record or {}).get("codex_client") == "app":
        marks.finish_codex_split()
        return True
    if record and not engine.owned("codex"):
        # A different instance or the user has replaced the old connection.
        marks.finish_codex_split()
        return True

    cli_only = values.get("scope") == "profile"
    cli = find("codex_cli")
    if cli is None:
        return False
    explicit_cli = (stash.entry("codex_cli") is not None or "codex_cli" in quit_restored
                    or marks.disconnected_at("codex_cli") is not None)
    if not explicit_cli and cli.installed():
        from ..agents.lifecycle import options_for
        own_mcp.copy_legacy_codex_picks()
        update_config(_copy_provider_pins)
        engine.connect("codex_cli", {"model": values["model"]}, options=options_for("codex_cli"))
    elif cli_only and not explicit_cli:
        return False
    if cli_only and record:
        engine.disconnect("codex", mark=False)
    marks.finish_codex_split(cli_only=cli_only)
    return True
