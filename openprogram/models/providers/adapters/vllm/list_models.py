"""vLLM model discovery: ``/v1/models`` extracting ``max_model_len``."""
from __future__ import annotations

from typing import Any

from openprogram.models.providers.catalog.local_discovery import (
    fetch_openai_compat_models as _fetch_openai_compat,
)


def fetch(provider_id: str, timeout: float) -> Any:
    """List vLLM models, normalizing ``max_model_len`` into ``context_window``."""
    items = _fetch_openai_compat(provider_id, timeout)
    if not isinstance(items, list) or not items:
        return items
    out: list[dict[str, Any]] = []
    for it in items:
        row = dict(it) if isinstance(it, dict) else {"id": it, "name": it}
        max_len = row.get("max_model_len")
        if isinstance(max_len, (int, float)) and not isinstance(max_len, bool) and int(max_len) > 0:
            row.setdefault("context_window", int(max_len))
        out.append(row)
    return out
