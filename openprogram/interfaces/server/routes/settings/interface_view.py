"""What every open window draws by: the view offered at the first start, and the names it covers.

  GET /api/settings?scope=interface   the ``interface.*`` and ``editor.*`` settings and ``offer`` (config.py)
  GET /api/personal-info              the names of this person and their computers, for windows that
                                      cover them on screen (``interface.hide_personal``)

The names are read when asked for and kept nowhere else. E-mail addresses need no list: a window
finds them by their form (apps/web/lib/interface-view/personal-text.ts).
"""
from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Iterable
from pathlib import Path

from fastapi import Request
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.rbac import require_owner_route

_log = logging.getLogger(__name__)

#: How many of the newest conversations are looked at for one the person began here.
_LOOKED_AT = 200
_LONGEST = 120

#: Names that say nothing about who somebody is. Covering them would cover ordinary words.
_ORDINARY = frozenset("""
    account admin administrator api api-key bot chatgpt claude codex computer default desktop dev docker
    gemini guest home key laptop linux local localhost mac macbook main openai openprogram owner pc
    personal phone private root server shared staging team test ubuntu user users vm windows work worker
    个人 主 云端 公司 团队 工作 服务器 本机 本地 测试 电脑 笔记本 默认
""".split())

_began_a_conversation = False


def view_offered() -> bool:
    """Whether to ask which view suits this person: nothing chosen, and no conversation of their own yet.

    Conversations brought in from another app do not count. Once one of their own
    was seen, this process does not look again.
    """
    global _began_a_conversation
    from openprogram.state.settings import setting_is_stored

    if _began_a_conversation or setting_is_stored("interface.view"):
        return False
    from openprogram.runtime.context.session_database import default_db

    rows = default_db().list_sessions(limit=_LOOKED_AT, include_archived=True)
    _began_a_conversation = any(not row.get("imported_from") for row in rows)
    return not _began_a_conversation


def _computers() -> Iterable[str]:
    from openprogram.host.machines import here, list_machines

    yield here.own_name()
    for machine in list_machines():
        if machine.id != "local":
            yield machine.name


def _system_user() -> Iterable[str]:
    yield Path.home().name
    yield os.environ.get("USERNAME") or os.environ.get("USER") or ""


def _git_user() -> Iterable[str]:
    """``user.name`` of the person's Git settings, read from the file: no process is started for it."""
    settings = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    for path in (Path.home() / ".gitconfig", Path(settings) / "git" / "config"):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        section = ""
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("["):
                section = line.lower()
            elif section == "[user]" and (found := re.match(r"name\s*=\s*(.+)", line, re.IGNORECASE)):
                yield found.group(1).strip().strip('"')


def _git_hosting() -> Iterable[str]:
    """The user names at GitHub (kept by ``gh``) and at GitLab, as they are stored here."""
    from openprogram.models.auth.sources.gh_cli import signed_in_users
    from openprogram.state.worktree.gitlab_api import accounts

    yield from signed_in_users()
    for account in accounts().values():
        yield account.get("user") if isinstance(account, dict) else None


def _model_accounts() -> Iterable[str]:
    from openprogram.models.auth.store import get_store

    for pool in get_store().list_pools():
        for credential in pool.credentials:
            yield credential.label
            # "email", "org" and "name" of a sign-in; its plan and ids are not names.
            for part in ("email", "org", "org_name", "organization", "name"):
                yield credential.identity.get(part)


def _channel_accounts() -> Iterable[str]:
    from openprogram.interfaces.channels.accounts import list_all_accounts

    for account in list_all_accounts():
        yield account.name
        yield account.account_id


_SOURCES: tuple[Callable[[], Iterable[str]], ...] = (
    _computers, _system_user, _git_user, _git_hosting, _model_accounts, _channel_accounts,
)


def _long_enough(name: str) -> bool:
    """Three characters, or two of a script like Chinese, where that is a whole name."""
    return len(name) >= (3 if name.isascii() else 2)


def personal_names(*more: Callable[[], Iterable[str]]) -> list[str]:
    """The names to cover, longest first, each once. A source that cannot be read leaves out only its own."""
    found: dict[str, None] = {}
    for source in (*_SOURCES, *more):
        try:
            for name in source():
                clean = " ".join(name.split()) if isinstance(name, str) else ""
                if _long_enough(clean) and len(clean) <= _LONGEST and not clean.isdigit() \
                        and clean.casefold() not in _ORDINARY:
                    found.setdefault(clean)
        except Exception:
            _log.warning("names of %s not read", source.__name__.strip("_"), exc_info=True)
    return sorted(found, key=lambda name: (-len(name), name))


def register(app):
    # A plain function: FastAPI runs it in its thread pool, so the files it reads never hold the event loop.
    @app.get("/api/personal-info")
    def get_personal_info(request: Request):
        _, refused = require_owner_route(request, "system:read")
        if refused is not None:
            return refused

        def paired_devices() -> Iterable[str]:
            auth = getattr(request.app.state, "owner_auth", None)
            for device in auth.devices.list() if auth is not None else ():
                yield device.get("label") or ""

        return JSONResponse({"names": personal_names(paired_devices)}, headers={"Cache-Control": "no-store"})
