"""The model another agent is set to, when OpenProgram offers it too.

There is no default model here: a new conversation starts on the model used
last (``models.providers.catalog.last_used``), so that is what the choice
becomes.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Iterator, Optional

from openprogram.state.store.session.external_import.model import CLAUDE_CODE

from .found import SETTING, Found

_log = logging.getLogger(__name__)
#: Claude Code's names for the newest model of a family; ``best`` and ``opusplan`` start on Opus.
_FAMILIES = {"opus": "opus", "sonnet": "sonnet", "haiku": "haiku", "fable": "fable", "best": "opus", "opusplan": "opus"}
#: Which provider's copy of a model is taken when several offer it.
_NEAREST = {CLAUDE_CODE: "anthropic", "codex": "openai"}


def _version(model: str) -> tuple[int, ...]:
    """The version in a model's name, without the date some names end in."""
    return tuple(int(part) for part in re.findall(r"(?<!\d)\d{1,2}(?!\d)", model))


def _offered(app: str, wanted: str) -> Optional[tuple[str, str]]:
    from openprogram.models.listing.listing import list_enabled_models
    from openprogram.models.providers.catalog.last_used import read_last_used_model

    rows = [(str(row["provider"]), str(row["id"])) for row in list_enabled_models()]
    family = _FAMILIES.get(wanted) if app == CLAUDE_CODE else None
    fitting = [row for row in rows if (f"claude-{family}" in row[1] if family else row[1].rpartition("/")[2] == wanted)]
    if family:
        newest = max(map(_version, (model for _p, model in fitting)), default=())
        fitting = [row for row in fitting if _version(row[1]) == newest]
    used = (read_last_used_model() or ("", ""))[0]
    return min(fitting, key=lambda row: (row[0] != used, _NEAREST.get(app, "") not in row[0]), default=None)


def read(app: str, name: Any, source: Path) -> Iterator[Found]:
    wanted = re.sub(r"\[\w+\]$", "", name.strip()) if isinstance(name, str) else ""
    if not wanted or wanted == "default":
        return
    try:
        model = _offered(app, wanted)
    except Exception:  # noqa: BLE001 - the models cannot be listed; the rest of the setup can
        _log.warning("setup import: the enabled models are not known", exc_info=True)
        return
    if model is not None:
        yield Found(app, SETTING, "model", model[1], str(source), detail="model", payload={"model": model})
