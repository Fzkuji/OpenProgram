"""Keenable web search provider.

Semantic web search API returning ranked results with markdown snippets.
Requires KEENABLE_API_KEY.

Docs: https://docs.keenable.ai/api-reference/search
"""

from __future__ import annotations

from dataclasses import dataclass

from openprogram.models.auth.services import service_key

from .._http import post_json
from ..registry import SearchResult

API_URL = "https://api.keenable.ai/v1/search"
TIMEOUT = 20.0


@dataclass
class KeenableProvider:
    name: str = "keenable"
    priority: int = 50  # opt-in; below existing keyed providers, above unauthed fallbacks
    requires_env: tuple = ("KEENABLE_API_KEY",)

    def is_available(self) -> bool:
        return bool(service_key("keenable"))

    def search(self, query: str, *, num_results: int = 8) -> list[SearchResult]:
        key = service_key("keenable")
        if not key:
            raise RuntimeError("No Keenable key is configured. Add one in Settings > Search.")
        payload = {
            "query": query,
            "max_results": max(1, min(int(num_results), 100)),
        }
        data = post_json(
            API_URL,
            body=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {key}",
            },
            timeout=TIMEOUT,
            provider_label="Keenable",
        )
        results: list[SearchResult] = []
        for r in data.get("results", []):
            extras = {}
            if r.get("published_at"):
                extras["published_at"] = r["published_at"]
            if r.get("acquired_at"):
                extras["acquired_at"] = r["acquired_at"]
            results.append(
                SearchResult(
                    title=str(r.get("title", "")),
                    url=str(r.get("url", "")),
                    snippet=str(r.get("snippet", "")),
                    extras=extras,
                )
            )
        return results
