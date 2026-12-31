"""Which model each outside agent uses (Settings → Third-Party Harnesses → Models).

  GET  /api/harnesses/models    the agents of the registry that are here or
                                connected, each with its picks, whether its own
                                config has the gateway, drift, and a running
                                app behind its config; supported desktop rows
                                also carry follow_cli_enabled and follow_cli_source
  PUT  /api/harnesses/models    {"harness", "model", "tiers"?, "terminal"?}
                                or {"harness", "follow_cli_enabled"}
                                or {"harness", "restore_sign_in": true}: give an
                                app its own sign-in back (rows with ``signIn``),
                                whether or not its connection is recorded here
  POST /api/harnesses/restart   {"harness"}: restart its app on the new config
                                (after a connect, or a disconnect)
  GET  /api/harnesses/restore-on-quit, PUT {"on"}
                                whether quitting OpenProgram puts every
                                connected agent's settings back, connecting
                                them again at the next start (off by default;
                                agents/lifecycle.restore_on_quit)

The rows come from the agent registry (``models/gateway/agents``). ``model``
is ``""`` for the agent's own setup or a ``provider/model`` ref of an
OpenProgram model; for an agent whose own models are offered beside
OpenProgram's (``with_catalog``: DeepSeek Harness, whose models the runtime
reads from dsh itself) it is either. Client defaults, including Claude Code’s,
come from the installed client’s own configuration.
Turning it off, or going back to the agent's own setup, restores what was
there. A ``kept`` field among ``tiers`` (Claude Code's effort) is the user's own
setting and is set whether the agent is connected or not.
"""
from __future__ import annotations

from typing import Any

from fastapi import Body
from fastapi.responses import JSONResponse

from openprogram.host._platform.language import said, tr


def _agents():
    from openprogram.models.gateway.agents import all_agents
    return all_agents()


def _row(agent) -> dict[str, Any]:
    from openprogram.models.gateway.agents.engine import status
    try:
        row = status(agent.id)
    except Exception as exc:  # noqa: BLE001 - shown on the card, never hidden
        row = {"id": agent.id, "label": agent.name, "icon": agent.icon, "kind": agent.kind,
               "harness": agent.harness, "installed": True, "cliGone": False, "appVersion": "", "values": {}, "notice": "",
               "restart": False, "fields": [],
               "config": {"path": "", "applied": False, "drift": [], "error": said(exc)}}
    tiers = [f.key for f in agent.fields if f.quiet]
    # This page edits the installed client. Conversation harness preferences
    # live separately, including when the client is Claude Code.
    row["harness"] = False
    values = row.get("values") or {}
    row["model"] = values.get("model", "")
    row["terminal"] = bool(row["config"].get("applied"))
    if tiers:
        row["tiers"] = {tier: values.get(tier, "") for tier in tiers}
    from openprogram.models.gateway.agents.cli_follow import row_fields
    row.update(row_fields(agent.id))
    return row


def _listed(agent) -> bool:
    from openprogram.models.gateway import stash
    try:
        return agent.installed() or stash.entry(agent.id) is not None
    except stash.StashUnreadable:
        return True


def _codex_options() -> dict[str, Any]:
    from openprogram.runtime.harnesses.codex.maintenance import prompt_versions
    return {"codex_versions": prompt_versions()}


def _dsh_models() -> list[dict[str, Any]]:
    """DeepSeek Harness's own models as dsh lists them, from the kept
    reading of it; none yet starts one in the background."""
    from openprogram.runtime.harnesses.models import cached_harness, warm
    entry = cached_harness("deepseek-harness")
    if entry is None:
        warm("deepseek-harness")
        return []
    return [{"id": m["id"], "label": m.get("label") or m["id"]} for m in entry.get("models") or [] if m.get("id")]


def _own(agent) -> set[str]:
    """The agent's own models offered beside OpenProgram's (``Field.with_catalog``)."""
    field = agent.field("model")
    if field is None or not field.with_catalog or field.options is None:
        return set()
    try:
        return {value for value, _label in field.options()}
    except Exception:  # noqa: BLE001 - an agent that can't list its models offers none
        return set()


def register(app) -> None:
    # The runtime hands the models layer what Codex's catalog needs (the
    # instructions of the installed Codex's release) and the models
    # DeepSeek Harness reaches on its own.
    from openprogram.models.gateway.agents.lifecycle import provide_options, provide_own_models
    provide_options("codex", _codex_options)
    provide_options("codex_cli", _codex_options)
    provide_own_models("dsh", _dsh_models)

    @app.get("/api/harnesses/models")
    def api_harness_models():
        return JSONResponse({"harnesses": [_row(agent) for agent in _agents() if _listed(agent)]})

    @app.put("/api/harnesses/models")
    def api_set_harness_model(body: Any = Body(default=None)):
        from openprogram.models.gateway.agents import find
        from openprogram.models.gateway.agents.engine import AgentConfigError, connect, disconnect, set_kept
        agent = find(body.get("harness", "")) if isinstance(body, dict) and isinstance(body.get("harness"), str) else None
        if agent is None:
            return JSONResponse({"error": "harness must be one of the agents listed"}, status_code=400)
        if "follow_cli_enabled" in body:
            from openprogram.models.gateway.agents import cli_follow
            if agent.id not in cli_follow.FOLLOWERS:
                return JSONResponse({"error": tr("this client cannot follow a CLI", "这个客户端不能跟随 CLI")}, status_code=400)
            enabled = body.get("follow_cli_enabled")
            if not isinstance(enabled, bool):
                return JSONResponse({"error": "follow_cli_enabled must be true or false"}, status_code=400)
            if any(key in body for key in ("model", "terminal", "tiers")):
                return JSONResponse({"error": "follow_cli_enabled must be changed on its own"}, status_code=400)
            try:
                cli_follow.set_follow(agent.id, enabled)
            except Exception as exc:  # noqa: BLE001 - return the reason and leave the flag unchanged
                return JSONResponse({"error": said(exc), **_row(agent)}, status_code=409)
            return JSONResponse(_row(agent))
        from openprogram.models.gateway.agents import cli_follow
        if body.get("restore_sign_in") is True:
            if not agent.sign_in:
                return JSONResponse({"error": tr(f"{agent.name} keeps its own sign-in", f"{agent.name} 保留它自己的登录")}, status_code=400)
            try:
                cli_follow.leave(agent.id)
                disconnect(agent.id)
            except AgentConfigError as exc:
                return JSONResponse({"error": said(exc), **_row(agent)}, status_code=409)
            cli_follow.sync_source(agent.id)
            return JSONResponse(_row(agent))
        current = _row(agent)
        following_cli = agent.id in cli_follow.FOLLOWERS and cli_follow._setting(agent.id)
        if following_cli and ("model" in body or "terminal" in body):
            return JSONResponse({"error": tr("This desktop follows its CLI model source; turn off following before changing it.", "这个桌面端跟随它的 CLI 的模型来源；更改之前请先关闭跟随。")},
                                status_code=409)
        tier_keys = {f.key for f in agent.fields if f.quiet}
        model = body.get("model", current["model"])
        terminal = body.get("terminal", bool(model)) if agent.id == "claude_code" else bool(model)
        tiers = body.get("tiers", current.get("tiers"))
        if not isinstance(model, str) or (model and "/" not in model and model not in _own(agent)):
            return JSONResponse({"error": "model must be empty, provider/model or one of the agent's own"},
                                status_code=400)
        if not isinstance(terminal, bool):
            return JSONResponse({"error": "terminal must be true or false"}, status_code=400)
        if tiers is not None and (not isinstance(tiers, dict) or any(
                k not in tier_keys or not isinstance(v, str) for k, v in tiers.items())):
            return JSONResponse({"error": f"tiers maps {', '.join(sorted(tier_keys)) or 'nothing'} to models"},
                                status_code=400)
        terminal = terminal and bool(model)
        values = {"model": model, **{k: v for k, v in (tiers or {}).items() if v}}
        try:
            if terminal:
                from openprogram.models.gateway.agents.lifecycle import options_for
                connect(agent.id, values, options=options_for(agent.id))
            elif current["config"].get("applied") or current["config"].get("error"):
                # an unreadable stash makes this refuse rather than forget
                disconnect(agent.id)
            if not terminal and isinstance(body.get("tiers"), dict):
                # kept choices are the user's own, set while disconnected too;
                # a connect above has kept them already
                set_kept(agent.id, body["tiers"])
        except AgentConfigError as exc:
            return JSONResponse({"error": said(exc), **_row(agent)}, status_code=409)
        if "model" in body or "terminal" in body:
            cli_follow.sync_source(agent.id)
        if following_cli and isinstance(body.get("tiers"), dict):
            cli_follow.remember_independent_fields(agent.id, body["tiers"])
        return JSONResponse(_row(agent))

    @app.post("/api/harnesses/restart")
    def api_restart_harness_app(body: Any = Body(default=None)):
        from openprogram.models.gateway import stash
        from openprogram.models.gateway.agents import find
        from openprogram.models.gateway.agents.engine import changed_at
        from openprogram.models.gateway.agents.running import RESTART_APPS, restart_app
        agent = find(body.get("harness", "")) if isinstance(body, dict) and isinstance(body.get("harness"), str) else None
        if agent is None or agent.id not in RESTART_APPS:
            return JSONResponse({"error": tr("this agent has no app to restart", "这个 Agent 没有可以重启的 App")}, status_code=400)
        try:
            at = changed_at(agent.id)
        except stash.StashUnreadable as exc:
            return JSONResponse({"error": said(exc), **_row(agent)}, status_code=409)
        problem = restart_app(agent, at)
        if problem:
            return JSONResponse({"error": problem, **_row(agent)}, status_code=409)
        return JSONResponse(_row(agent))

    @app.get("/api/harnesses/restore-on-quit")
    def api_restore_on_quit():
        from openprogram.models.gateway.agents import marks
        return JSONResponse({"on": marks.restore_on_quit()})

    @app.put("/api/harnesses/restore-on-quit")
    def api_set_restore_on_quit(body: Any = Body(default=None)):
        from openprogram.models.gateway.agents import marks
        on = body.get("on") if isinstance(body, dict) else None
        if not isinstance(on, bool):
            return JSONResponse({"error": "on must be true or false"}, status_code=400)
        marks.set_restore_on_quit(on)
        return JSONResponse({"on": marks.restore_on_quit()})
