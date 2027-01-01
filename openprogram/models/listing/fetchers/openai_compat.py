"""Generic OpenAI-compatible ``/v1/models`` fetcher.

The shared fallback: used for every provider listed in
``providers.FETCH_MODELS_PROVIDERS`` (and custom providers) that ships no
``providers/adapters/<name>/list_models.py`` of its own. Delegates to
``providers.catalog.local_discovery.fetch_openai_compat_models`` so provider
adapters can reuse the exact same logic without importing ``models.listing``.
"""
from __future__ import annotations

from openprogram.models.providers.catalog.local_discovery import (
    fetch_openai_compat_models as _fetch_openai_compat,
)

__all__ = ["_fetch_openai_compat"]
