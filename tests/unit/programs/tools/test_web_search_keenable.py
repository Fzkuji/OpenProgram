"""Unit tests for the Keenable web search provider."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from openprogram.programs.tools.web.web_search import catalog
from openprogram.programs.tools.web.web_search.providers.keenable import (
    API_URL,
    KeenableProvider,
)
from openprogram.programs.tools.web.web_search.registry import registry


def test_keenable_registered_and_in_catalog():
    assert registry.get("keenable") is not None
    info = catalog.all_dicts()["keenable"]
    assert info["name"] == "Keenable"
    assert info["docs_url"] == "https://docs.keenable.ai/api-reference/search"


def test_keenable_availability():
    provider = KeenableProvider()
    with patch(
        "openprogram.programs.tools.web.web_search.providers.keenable.service_key",
        return_value=None,
    ):
        assert provider.is_available() is False
    with patch(
        "openprogram.programs.tools.web.web_search.providers.keenable.service_key",
        return_value="kn_test",
    ):
        assert provider.is_available() is True


def test_keenable_search_maps_snippet_and_bearer_header():
    provider = KeenableProvider()
    fake_response = {
        "query": "openprogram",
        "mode": "pro",
        "results": [
            {
                "title": "OpenProgram",
                "url": "https://example.com/openprogram",
                "snippet": "Self-programming AI agent framework.",
                "published_at": "2026-11-01T00:00:00Z",
            }
        ],
    }
    with (
        patch(
            "openprogram.programs.tools.web.web_search.providers.keenable.service_key",
            return_value="kn_test_123",
        ),
        patch(
            "openprogram.programs.tools.web.web_search.providers.keenable.post_json",
            return_value=fake_response,
        ) as mock_post,
    ):
        results = provider.search("openprogram", num_results=5)

    assert len(results) == 1
    assert results[0].title == "OpenProgram"
    assert results[0].url == "https://example.com/openprogram"
    assert results[0].snippet == "Self-programming AI agent framework."
    assert results[0].extras["published_at"] == "2026-11-01T00:00:00Z"

    args, kwargs = mock_post.call_args
    assert args[0] == API_URL
    assert kwargs["body"] == {"query": "openprogram", "max_results": 5}
    assert kwargs["headers"]["Authorization"] == "Bearer kn_test_123"


def test_keenable_search_requires_key():
    provider = KeenableProvider()
    with patch(
        "openprogram.programs.tools.web.web_search.providers.keenable.service_key",
        return_value=None,
    ):
        with pytest.raises(RuntimeError, match="No Keenable key"):
            provider.search("test")
