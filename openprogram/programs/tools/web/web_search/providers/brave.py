"""Brave Search API provider.

Independent index (not bing/google rerank), good privacy story. Requires
``BRAVE_API_KEY``. Free tier (Data for AI plan): 2000 queries/month.

Docs: https://api.search.brave.com/app/documentation/web-search/get-started
"""

from __future__ import annotations

from openprogram.models.auth.services import service_key

from dataclasses import dataclass

from .._http import get_json
from ..registry import SearchResult


API_URL = "https://api.search.brave.com/res/v1/web/search"
TIMEOUT = 20.0


@dataclass
class BraveProvider:
    name: str = "brave"
    priority: int = 85
    requires_env: tuple = ("BRAVE_API_KEY",)

    def is_available(self) -> bool:
        return bool(service_key("brave"))

    def search(self, query: str, *, num_results: int = 8) -> list[SearchResult]:
        key = service_key("brave")
        if not key:
            raise RuntimeError("No Brave key is configured. Add one in Settings > Search.")
        params = {
            "q": query,
            # Brave's count is 1-20 for the regular endpoint.
            "count": max(1, min(int(num_results), 20)),
            "safesearch": "moderate",
        }
        data = get_json(
            API_URL,
            params=params,
            headers={
                "Accept": "application/json",
                "X-Subscription-Token": key,
            }, timeout=TIMEOUT, provider_label="Brave",
        )
        web = data.get("web") or {}
        results: list[SearchResult] = []
        for r in web.get("results", []) or []:
            results.append(SearchResult(
                title=str(r.get("title", "")),
                url=str(r.get("url", "")),
                snippet=str(r.get("description", "")),
                extras={
                    "age": r.get("age"),
                    "language": r.get("language"),
                },
            ))
        return results
