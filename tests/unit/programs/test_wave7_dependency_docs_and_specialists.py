"""Unit tests for Wave 7E: dependency_docs tool and deep-research / dependency-docs specialists."""
from __future__ import annotations

import json

from openprogram.interfaces.acp.server import _tool_kind
from openprogram.programs.tools.web import dependency_docs as dep_mod
from openprogram.runtime.agent_registry import builtin_agents
from openprogram.runtime.execution.agent_journal import _READ_ONLY_TOOLS


def test_dependency_docs_parses_manifests_and_fetches_authoritative_metadata(tmp_path, monkeypatch):
    assert dep_mod.dependency_docs.name == "dependency_docs"

    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = ["fastapi==0.115.0", "httpx>=0.27"]\n',
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        json.dumps({"dependencies": {"react": "^19.0.0"}, "devDependencies": {"typescript": "~5.7.2"}}),
        encoding="utf-8",
    )
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "demo"\n[dependencies]\nserde = { version = "1.0.210" }\n',
        encoding="utf-8",
    )
    (tmp_path / "go.mod").write_text(
        "module example.com/demo\nrequire (\n\tgithub.com/gin-gonic/gin v1.10.0\n)\n",
        encoding="utf-8",
    )

    listed = dep_mod._dependency_docs_impl(cwd=str(tmp_path))
    assert not listed.is_error
    names = {(d["ecosystem"], d["name"]): d["version_spec"] for d in listed.json_data["dependencies"]}
    assert names[("pypi", "fastapi")] == "==0.115.0"
    assert names[("npm", "react")] == "^19.0.0"
    assert names[("cargo", "serde")] == "1.0.210"
    assert names[("go", "github.com/gin-gonic/gin")] == "v1.10.0"

    # Mock remote registry fetch and verify exact pinned PyPI URL + summarized fields.
    seen_urls: list[str] = []

    def _fake_fetch(url: str, *, timeout_s: float = 15.0):
        seen_urls.append(url)
        return {
            "info": {
                "version": "0.115.0",
                "summary": "FastAPI web framework",
                "home_page": "https://fastapi.tiangolo.com",
                "project_urls": {"Docs": "https://fastapi.tiangolo.com"},
                "requires_python": ">=3.8",
                "description": "# FastAPI\nModern API framework.",
            }
        }

    monkeypatch.setattr(dep_mod, "_fetch_registry_json", _fake_fetch)
    fetched = dep_mod._dependency_docs_impl(package="fastapi", cwd=str(tmp_path), fetch_remote=True)
    assert not fetched.is_error
    assert seen_urls == ["https://pypi.org/pypi/fastapi/0.115.0/json"]
    assert fetched.json_data["remote_docs"]["version"] == "0.115.0"
    assert "FastAPI web framework" == fetched.json_data["remote_docs"]["summary"]

    # Path traversal package name rejected cleanly.
    bad = dep_mod._dependency_docs_impl(package="../etc/passwd", ecosystem="pypi", fetch_remote=True)
    assert bad.is_error


def test_deep_research_and_dependency_docs_specialists_registered_with_valid_fingerprints():
    assert "deep-research" in builtin_agents.BUILTIN_IDS
    assert "dependency-docs" in builtin_agents.BUILTIN_IDS
    assert "dependency-docs" in builtin_agents.UTILITY_TIER
    assert "dependency_docs" in _READ_ONLY_TOOLS
    assert _tool_kind("dependency_docs") == "fetch"

    for aid in ("deep-research", "dependency-docs"):
        for lang in ("en", "zh"):
            fp = builtin_agents._fingerprint(builtin_agents._shipped_record(aid, lang))
            assert builtin_agents._KNOWN_FINGERPRINTS[aid].get(fp) == lang


def test_dependency_docs_strict_validation_extras_pep503_and_go_escape(tmp_path):
    from openprogram.programs.tools.web.dependency_docs import _dependency_docs_impl, _registry_url
    import pytest

    (tmp_path / "requirements.txt").write_text("httpx[http2,socks]==0.27.*\nMy_Pkg==1.2.3\n", encoding="utf-8")
    res = _dependency_docs_impl(package="my-pkg", cwd=str(tmp_path), fetch_remote=False)
    assert not res.is_error
    assert res.json_data["local_matches"][0]["version_spec"] == "==1.2.3"

    # Wildcard == pins do not construct invalid versioned PyPI URLs.
    assert _registry_url("pypi", "httpx", "==0.27.*") == "https://pypi.org/pypi/httpx/json"
    assert _registry_url("pypi", "my-pkg", "==1.2.3") == "https://pypi.org/pypi/my-pkg/1.2.3/json"
    # Go uppercase GOPROXY escaping.
    assert _registry_url("go", "github.com/Azure/azure-sdk", None) == "https://proxy.golang.org/github.com/!azure/azure-sdk/@latest"
    # Reject invalid names per ecosystem.
    with pytest.raises(ValueError):
        _registry_url("pypi", "@scope/bad", None)
    with pytest.raises(ValueError):
        _registry_url("npm", "bad//pkg", None)
