"""What request redaction hides, as Settings, the chat and the command line show it.

One place for the three clients: the secrets of a conversation and what the
user allows of them, entries of the user's own, and the counts. No function
here returns a value or a part of one, except :func:`check`, which is given
the text and answers with where a secret stands in it.
"""
from __future__ import annotations

from typing import Any

from openprogram.host._platform.language import tr
from openprogram.state.secrets import choices, hidden
from openprogram.state.secrets.choices import NotAccepted, NotStored
from openprogram.state.secrets.shapes import KIND_LABELS

ONCE = "once"
SCOPES = (ONCE, choices.PROJECT, choices.ALWAYS)


class NotFound(LookupError):
    """No such entry, or no longer."""


def enabled() -> bool:
    from openprogram.models.providers.request_hygiene.redaction import redaction_enabled

    return redaction_enabled()


def _id(placeholder: str) -> str:
    """``[[SECRET_3f9a1c2b]]`` as ``3f9a1c2b``, the form a person types."""
    return placeholder.strip().removeprefix("[[").removesuffix("]]").rsplit("_", 1)[-1].lower()


def _labelled(row: dict[str, Any]) -> dict[str, Any]:
    label, label_zh = KIND_LABELS.get(str(row.get("kind")), KIND_LABELS["named"])
    return {**row, "label": label, "label_zh": label_zh}


def _project(session_id: str) -> tuple[str, str]:
    """``(id, name)`` of the project a conversation belongs to, or empty."""
    from openprogram.state.store.project.project_store import get_project
    from openprogram.state.store.session.session_store import default_store

    project_id = str((default_store().get_session(session_id) or {}).get("project_id") or "")
    project = get_project(project_id) if project_id else None
    return (project_id, str(getattr(project, "name", "") or project_id)) if project is not None else ("", "")


def _agent_name(agent: str) -> str:
    """What the gateway's page calls the agent ``agent``."""
    fixed = {"": "", "gateway": tr("the model gateway", "模型网关"),  # a request that names no agent
             "codex": "Codex"}  # its App and its terminal program send alike
    if agent in fixed:
        return fixed[agent]
    module = agent.replace("-", "_")
    if not module.isidentifier():
        return agent
    from importlib import import_module

    try:
        found = import_module(f"openprogram.models.gateway.agents.{module}").agent()
        return str(found.name) if found.id.replace("-", "_") == module else agent
    except Exception:  # noqa: BLE001 - a profile's own id, or no agent's: the id names it too
        return agent


def _shown(row: dict[str, Any]) -> dict[str, Any]:
    """A hidden value's row for a client: its short id, no digest, and the
    outside agent it was hidden from the request of, if one's."""
    session = str(row.get("session") or "")
    agent = session.removeprefix(hidden.AGENT) if session.startswith(hidden.AGENT) else ""
    return _labelled({"id": _id(row["placeholder"]), "placeholder": row["placeholder"],
                      "agent": agent, "agent_name": _agent_name(agent),
                      **{name: row[name] for name in ("kind", "name", "place", "first", "last", "requests")}})


def conversation(session_id: str) -> dict[str, Any]:
    """The secrets hidden in a conversation, each with what the user allows of it."""
    rows = hidden.session_rows(session_id)
    project_id, project_name = _project(session_id) if rows else ("", "")
    allowed = {(row["digest"], row["scope"], row["project_id"]): row["id"] for row in choices.allowed_rows()}
    once = hidden.once_of(session_id)
    out = []
    for row in rows:
        shown = _shown(row)
        for scope, key in ((choices.ALWAYS, (row["digest"], choices.ALWAYS, "")),
                           (choices.PROJECT, (row["digest"], choices.PROJECT, project_id))):
            if key in allowed:
                shown.update(allowed=scope, allowed_id=allowed[key])
                break
        else:
            shown.update(allowed=ONCE if row["digest"] in once else "", allowed_id="")
        out.append(shown)
    return {"enabled": enabled(), "secrets": out, "project": {"id": project_id, "name": project_name}}


def _find(session_id: str, placeholder: str) -> dict[str, Any]:
    wanted = _id(placeholder)
    rows = hidden.session_rows(session_id) if session_id else hidden.recent(200)
    row = next((row for row in rows if _id(row["placeholder"]) == wanted), None)
    if row is None:
        raise NotFound(tr(f"No hidden value {wanted!r}.", f"没有隐去的值 {wanted!r}。"))
    return row


def allow(placeholder: str, scope: str, *, session_id: str = "", project_id: str = "") -> dict[str, Any]:
    """Let the model see a hidden value: for one reply of ``session_id``, in
    its project (or ``project_id``), or always."""
    if scope not in SCOPES:
        raise NotAccepted("scope", tr(f"The scope is one of {', '.join(SCOPES)}.", f"范围只能是 {'、'.join(SCOPES)} 之一。"))
    row = _find(session_id, placeholder)
    if scope == ONCE:
        if not session_id:
            raise NotAccepted("scope", tr("One reply is allowed in a conversation.", "只允许一次回复时需要指定对话。"))
        hidden.allow_once(session_id, row["digest"])
        entry: dict[str, Any] = {"scope": ONCE}
    else:
        name = ""
        if scope == choices.PROJECT:
            if project_id:
                from openprogram.state.store.project.project_store import get_project

                project = get_project(project_id)
                if project is None:
                    raise NotFound(tr(f"No project {project_id!r}.", f"没有项目 {project_id!r}。"))
                name = str(project.name)
            else:
                project_id, name = _project(session_id) if session_id else ("", "")
            if not project_id:
                raise NotAccepted("no_project", tr("This conversation belongs to no project.", "这个对话不属于任何项目。"))
        else:
            project_id = ""
        entry = choices.allow(row["digest"], kind=row["kind"], name=row["name"], project_id=project_id, project_name=name)
        if session_id:
            hidden.end_once(session_id, row["digest"])
    hidden.tell(session_id if scope == ONCE else "")  # the others change what every conversation shows
    return entry


def hide_again(placeholder: str, session_id: str) -> None:
    """Take back what lets the model see this value in ``session_id``."""
    row = _find(session_id, placeholder)
    project_id = _project(session_id)[0]
    hidden.end_once(session_id, row["digest"])
    for entry in choices.allowed_rows():
        if entry["digest"] == row["digest"] and (entry["scope"] == choices.ALWAYS or entry["project_id"] == project_id):
            choices.revoke(entry["id"])
    hidden.tell()


def overview(days: int = 30) -> dict[str, Any]:
    """Settings' view: the counts, the user's own entries and what is allowed."""
    summary = hidden.summary(days)
    kinds = [_labelled({"kind": kind, "amount": amount}) for kind, amount in summary.pop("kinds").items()]
    allowed = {row["digest"] for row in choices.allowed_rows() if row["scope"] == choices.ALWAYS}
    recent = [_shown(row) for row in hidden.recent(20) if row["digest"] not in allowed]
    return {"enabled": enabled(), "summary": {**summary, "kinds": kinds}, "recent": recent,
            "own": choices.own(), "allowed": [_labelled(_with_project(row)) for row in choices.allowed()],
            "problem": choices.problem()}


def _with_project(row: dict[str, Any]) -> dict[str, Any]:
    """An allowed value with its project's name as it is now."""
    if row["scope"] != choices.PROJECT:
        return row
    from openprogram.state.store.project.project_store import get_project

    project = get_project(row["project_id"])
    return {**row, "project_name": str(project.name)} if project is not None else row


def add(name: str, kind: str, text: str) -> dict[str, Any]:
    """Hide ``text`` from now on. An allowance of the same value ends: the later choice counts."""
    entry = choices.add_own(name, kind, text)
    if kind == "value":
        digest = choices.digest(text.strip())
        for row in choices.allowed_rows():
            if row["digest"] == digest:
                choices.revoke(row["id"])
    hidden.tell()
    return entry


def remove(entry_id: str) -> None:
    if not choices.remove_own(entry_id):
        raise NotFound(tr(f"No entry {entry_id!r}.", f"没有条目 {entry_id!r}。"))
    hidden.tell()


def revoke(entry_id: str) -> None:
    if not choices.revoke(entry_id):
        raise NotFound(tr(f"No allowed value {entry_id!r}.", f"没有允许的值 {entry_id!r}。"))
    hidden.tell()


def forget_kept() -> int:
    """Remove the values kept for sealed reasoning; how many there were."""
    count = hidden.forget_kept()
    hidden.tell()
    return count


def check(text: str) -> list[dict[str, Any]]:
    """What a request holding ``text`` would hide: kind, name and line of each."""
    from openprogram.models.providers.request_hygiene.redaction import collect_secrets, new_vault

    vault = new_vault()
    collect_secrets(text, vault)
    out = [_labelled({"kind": row["kind"], "name": row["name"], "line": text.count("\n", 0, text.find(row["value"])) + 1,
                      "length": len(row["value"])}) for row in vault.found.values()]
    return sorted(out, key=lambda row: row["line"])


__all__ = [
    "NotAccepted", "NotFound", "NotStored", "add", "allow", "check", "conversation", "enabled", "forget_kept", "hide_again",
    "overview", "remove", "revoke",
]
