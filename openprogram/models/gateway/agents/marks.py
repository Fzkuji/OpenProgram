"""What the engine keeps of agents beside the stash: which the user turned
off here, and the ones a quit put back to connect again at the next start.

After yetone/magpie ``internal/agent/applied.go`` (``disconnectedKey``) and
``quitrestore.go`` (MIT License, Copyright (c) yetone).
``<state>/gateway/agent-marks.json`` holds:

* ``disconnected``: ``{agent id: when}`` of each agent disconnected here,
  until it is connected again. Its row shows the advice for the off state
  (``Agent.notice_off``) and offers a restart of an app still on what it
  read before; a quit leaves it connected again at the next start only
  without this mark;
* ``restore_on_quit``: the user's switch, off by default: whether quitting
  OpenProgram puts every connected agent's settings back
  (``lifecycle.restore_on_quit``);
* ``quit_restored``: ``{agent id: picks}`` a quit put back, taken out as
  the next start connects them again (``lifecycle.rewire_after_quit``).
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Optional

_lock = threading.Lock()


def _path() -> Path:
    from ..keys import gateway_dir
    return gateway_dir() / "agent-marks.json"


def _load() -> dict[str, Any]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(data: dict[str, Any]) -> None:
    path = _path()
    data = {key: value for key, value in data.items() if value}
    if not data:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    from openprogram.host._platform.filesystem import replace_file
    replace_file(tmp, path)


def _section(data: dict[str, Any], name: str) -> dict[str, Any]:
    value = data.get(name)
    return dict(value) if isinstance(value, dict) else {}


def disconnected_at(agent_id: str) -> Optional[float]:
    """When ``agent_id`` was disconnected here, ``None`` while it isn't."""
    value = _section(_load(), "disconnected").get(agent_id)
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def mark_disconnected(agent_id: str, at: float) -> None:
    with _lock:
        data = _load()
        marks = _section(data, "disconnected")
        marks[agent_id] = at
        data["disconnected"] = marks
        _save(data)


def forget_disconnected(agent_id: str) -> None:
    with _lock:
        data = _load()
        marks = _section(data, "disconnected")
        if marks.pop(agent_id, None) is None:
            return
        data["disconnected"] = marks
        _save(data)


def restore_on_quit() -> bool:
    """Whether quitting OpenProgram puts connected agents back (off by default)."""
    return _load().get("restore_on_quit") is True


def set_restore_on_quit(on: bool) -> None:
    with _lock:
        data = _load()
        data["restore_on_quit"] = bool(on)
        _save(data)


def keep_quit_restored(restored: dict[str, dict[str, str]]) -> None:
    """Record the agents a quit put back, with the picks each was connected with."""
    with _lock:
        data = _load()
        data["quit_restored"] = {agent_id: dict(values) for agent_id, values in restored.items()}
        _save(data)


def codex_split_state() -> tuple[bool, dict]:
    data = _load()
    return data.get("codex_clients_split") is True, _section(data, "quit_restored")


def finish_codex_split(*, cli_only: bool = False) -> None:
    with _lock:
        data = _load()
        if cli_only:
            # The old "codex" profile was used only by the terminal.
            restored = _section(data, "quit_restored")
            restored.pop("codex", None)
            data["quit_restored"] = restored
        data["codex_clients_split"] = True
        _save(data)


def take_quit_restored(*, keep_codex: bool = False) -> dict[str, dict[str, str]]:
    """The agents the last quit put back, taken out of the record: one that
    can't be connected again is said once, not tried at every start."""
    with _lock:
        data = _load()
        restored = _section(data, "quit_restored")
        pending = {"codex": restored.pop("codex")} if keep_codex and "codex" in restored else {}
        if restored:
            data["quit_restored"] = pending
            _save(data)
    return {str(agent_id): {str(k): str(v) for k, v in (values or {}).items()}
            for agent_id, values in restored.items() if isinstance(values, dict)}
