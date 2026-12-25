"""The environment variables of the agents the person added, kept with the other credentials.

A variable of an agent is often its key, so ``config.json`` holds the names only
(``env_names``) and the values are in ``<state>/auth/_acp_agents/<id>.json``: the
credential store's folder, written whole and owner-only (``state/files/private.py``),
encrypted when ``OPENPROGRAM_ENCRYPT_SECRETS`` is on, left out of a backup unless
credentials are included, and deleted with the agent.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

_log = logging.getLogger(__name__)

#: The folder below ``auth``; the leading underscore keeps it apart from the providers'.
FOLDER = "_acp_agents"


def _place(slug: str) -> tuple[Path, Path]:
    """The agent's file and the state folder it is in."""
    from openprogram.state.paths import get_state_dir
    state = Path(get_state_dir())
    return state / "auth" / FOLDER / f"{slug}.json", state


def read(slug: str) -> dict[str, str]:
    """The agent's variables; none when the file is missing or cannot be opened."""
    from openprogram.state.files.private import _read_private_bytes
    from openprogram.state.secrets.envelope import decrypt_bytes, is_envelope
    path, state = _place(slug)
    try:
        raw = _read_private_bytes(path, root=state) if path.exists() else None
        if raw is None:
            return {}
        parsed = json.loads(raw)
        if is_envelope(parsed):
            parsed = json.loads(decrypt_bytes(parsed, state_dir=state))
    except (OSError, ValueError):
        _log.warning("the variables of the agent %s could not be read", slug, exc_info=True)
        return {}
    return {str(k): v for k, v in parsed.items() if isinstance(v, str)} if isinstance(parsed, dict) else {}


def write(slug: str, values: dict[str, str]) -> None:
    """Keep ``values`` as the agent's variables; none removes the file."""
    from openprogram.state.files.last_good import backup_path
    from openprogram.state.files.private import _private_atomic_write
    from openprogram.state.secrets.envelope import encrypt_bytes, encrypt_secrets_enabled
    if not values:
        remove(slug)
        return
    path, state = _place(slug)
    payload = json.dumps(values, ensure_ascii=False).encode("utf-8")
    if encrypt_secrets_enabled():
        payload = json.dumps(encrypt_bytes(payload, state_dir=state), ensure_ascii=False).encode("utf-8")
    _private_atomic_write(path, lambda handle: handle.write(payload), root=state)
    backup_path(path).unlink(missing_ok=True)  # a value that was replaced or dropped is gone


def remove(slug: str) -> None:
    from openprogram.state.files.last_good import backup_path
    path, _ = _place(slug)
    for file in (path, backup_path(path)):
        file.unlink(missing_ok=True)
