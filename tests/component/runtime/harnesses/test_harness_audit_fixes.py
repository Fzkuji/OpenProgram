"""Tests for all-harness audit fixes: grouped option disambiguation, ACP configOptions
fallback, Claude Code resolvedModel/supportsEffort handling, Cursor maker marks, and
Codex manifest freshness."""
from __future__ import annotations

import json
from pathlib import Path


def test_deepseek_read_options_disambiguates_duplicate_labels_across_groups() -> None:
    from openprogram.runtime.harnesses.deepseek import client

    options = [{
        "id": "model",
        "currentValue": json.dumps(["deepseek-official", "deepseek-v4.1-flash"]),
        "options": [
            {
                "name": "DeepSeek",
                "options": [
                    {"value": json.dumps(["deepseek-official", "deepseek-v4.1-flash"]), "name": "DeepSeek-V4.1-Flash"},
                    {"value": json.dumps(["deepseek-official", "deepseek-v4-pro"]), "name": "DeepSeek-V4-Pro"},
                    {"value": json.dumps(["deepseek-official", "deepseek-unique"]), "name": "DeepSeek-Unique"},
                ],
            },
            {
                "name": "DeepSeek Account",
                "options": [
                    {"value": json.dumps(["deepseek-account", "deepseek-v4.1-flash"]), "name": "DeepSeek-V4.1-Flash"},
                    {"value": json.dumps(["deepseek-account", "deepseek-v4-pro"]), "name": "DeepSeek-V4-Pro"},
                ],
            },
        ],
    }]
    models, _efforts, _default_effort = client.read_options(options)
    by_id = {m["id"]: m["label"] for m in models}
    assert by_id["deepseek-official:deepseek-v4.1-flash"] == "DeepSeek-V4.1-Flash · DeepSeek"
    assert by_id["deepseek-account:deepseek-v4.1-flash"] == "DeepSeek-V4.1-Flash · DeepSeek Account"
    assert by_id["deepseek-official:deepseek-v4-pro"] == "DeepSeek-V4-Pro · DeepSeek"
    assert by_id["deepseek-account:deepseek-v4-pro"] == "DeepSeek-V4-Pro · DeepSeek Account"
    # Unique labels across groups stay plain without redundant suffix.
    assert by_id["deepseek-official:deepseek-unique"] == "DeepSeek-Unique"


def test_acp_rows_disambiguates_duplicate_labels_across_groups() -> None:
    from openprogram.runtime.harnesses.acp import client

    rows = client._rows([
        {"name": "Provider A", "options": [{"value": "a/m1", "name": "Model X"}, {"value": "a/u1", "name": "Solo"}]},
        {"name": "Provider B", "options": [{"value": "b/m1", "name": "Model X"}]},
    ])
    assert rows == [
        {"value": "a/m1", "name": "Model X · Provider A"},
        {"value": "a/u1", "name": "Solo"},
        {"value": "b/m1", "name": "Model X · Provider B"},
    ]


def test_gemini_cli_and_hermes_options_of_support_modern_acp_config_options() -> None:
    from openprogram.runtime.harnesses.gemini_cli import client as gemini_client
    from openprogram.runtime.harnesses.hermes import client as hermes_client

    modern_answer = {
        "configOptions": [
            {
                "id": "model",
                "category": "model",
                "type": "select",
                "currentValue": "gemini-3.5-pro",
                "options": [
                    {"value": "gemini-3.5-pro", "name": "Gemini 3.5 Pro"},
                    {"value": "gemini-3.5-flash", "name": "Gemini 3.5 Flash"},
                ],
            },
        ],
    }
    legacy_answer = {
        "models": {
            "currentModelId": "legacy-1",
            "availableModels": [{"modelId": "legacy-1", "name": "Legacy 1"}],
        },
        "configOptions": modern_answer["configOptions"],
    }
    for mod in (gemini_client, hermes_client):
        parsed = mod.options_of(modern_answer)
        assert len(parsed) == 1
        assert parsed[0]["currentValue"] == "gemini-3.5-pro"
        assert [r["value"] for r in parsed[0]["options"]] == ["gemini-3.5-pro", "gemini-3.5-flash"]
        # Legacy models.availableModels still takes precedence when present.
        legacy = mod.options_of(legacy_answer)
        assert [r["value"] for r in legacy[0]["options"]] == ["legacy-1"]


def test_claude_code_read_respects_supports_effort_and_resolved_model(monkeypatch) -> None:
    from openprogram.runtime.harnesses import models
    from openprogram.runtime.harnesses.claude_code import account, client

    models.forget()
    monkeypatch.setattr(client, "binary_path", lambda **_kw: "/usr/local/bin/claude")
    monkeypatch.setattr(client, "installed_version", lambda _b: "2.1.358")
    monkeypatch.setattr(account, "mark", lambda *_a, **_kw: "m1")
    monkeypatch.setattr(account, "keep", lambda *_a, **_kw: None)
    monkeypatch.setattr(client, "read_listing", lambda *_a, **_kw: {
        "account": {"email": "dev@example.com"},
        "models": [
            {
                "value": "default", "displayName": "Default (recommended)",
                "resolvedModel": "claude-opus-5-6",
                "supportsEffort": True, "supportedEffortLevels": ["low", "medium", "high", "max"],
            },
            {
                "value": "opus", "displayName": "Opus",
                "resolvedModel": "claude-opus-5-6",
                "supportsEffort": True, "supportedEffortLevels": ["low", "medium", "high", "max"],
            },
            {
                "value": "haiku", "displayName": "Haiku",
                "resolvedModel": "claude-haiku-4-5",
                "supportsEffort": False, "supportedEffortLevels": ["low", "high"],
            },
        ],
        "agents": [],
    })
    entry = models.read_harness("claude-code", refresh=True)
    by_id = {m["id"]: m for m in entry["models"]}
    assert by_id["opus"]["resolved_model"] == "claude-opus-5-6"
    assert by_id["opus"]["efforts"] == ["low", "medium", "high", "max"]
    assert by_id["haiku"]["efforts"] == []
    assert by_id["haiku"]["resolved_model"] == "claude-haiku-4-5"
    # harness_model resolves full concrete model id to the specific non-"default" alias.
    assert models.harness_model("claude-code-harness", "claude-opus-5-6")["id"] == "opus"
    assert models.harness_model("claude-code-harness", "claude-haiku-4-5")["id"] == "haiku"
    models.forget()


def test_cursor_models_have_maker_providers_and_codex_manifest_includes_astra() -> None:
    from openprogram.runtime.harnesses.cursor import client as cursor_client

    providers = {m["id"]: m["provider"] for m in cursor_client.MODELS}
    assert providers == {
        "auto": "cursor",
        "sonnet-4": "anthropic",
        "sonnet-4-thinking": "anthropic",
        "gpt-5": "openai",
    }
    for row in cursor_client.MODELS:
        assert row["efforts"] == []
        assert row["default_effort"] is None
        assert row["images"] is False
        assert row["personality"] is False

    manifest_path = Path(cursor_client.__file__).resolve().parents[1] / "codex" / "model-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert "gpt-6.3-astra" in {m["slug"] for m in manifest["models"]}
