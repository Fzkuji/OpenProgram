"""Tavily web search provider.

Tavily is an LLM-tuned search API — the snippets returned are longer
and pre-summarised, which tends to be what agents actually want.
Requires TAVILY_API_KEY. Free tier: 1000 queries/month.

Docs: https://docs.tavily.com/docs/rest-api/api-reference
"""

from __future__ import annotations

from openprogram.models.auth.services import service_key

from dataclasses import dataclass

from .._http import post_json
from ..registry import SearchResult


API_URL = "https://api.tavily.com/search"
TIMEOUT = 20.0


@dataclass
class TavilyProvider:
    name: str = "tavily"
    priority: int = 100  # highest quality for agent use
    requires_env: tuple = ("TAVILY_API_KEY",)

    def is_available(self) -> bool:
        return bool(service_key("tavily"))

    def search(self, query: str, *, num_results: int = 8) -> list[SearchResult]:
        key = service_key("tavily")
        if not key:
            raise RuntimeError("No Tavily key is configured. Add one in Settings > Search.")
        payload = {
            "api_key": key,
            "query": query,
            "max_results": max(1, min(int(num_results), 20)),
            # `basic` returns snippets; `advanced` is slower but pulls
            # fuller extracts. Default to basic — agents can always
            # web_fetch a URL if they need more body.
            "search_depth": "basic",
            "include_answer": False,
        }
        data = post_json(
            API_URL,
            body=payload,
            headers={"Content-Type": "application/json"},
            timeout=TIMEOUT,
            provider_label="Tavily",
        )
        results: list[SearchResult] = []
        for r in data.get("results", []):
            results.append(SearchResult(
                title=str(r.get("title", "")),
                url=str(r.get("url", "")),
                snippet=str(r.get("content", "")),
                extras={"score": r.get("score")},
            ))
        return results
