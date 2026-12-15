from openprogram.state.settings import get_settings, set_setting


def _setting(key: str) -> dict:
    return next(row for row in get_settings() if row["key"] == key)


def test_mcp_exposed_tools_missing_config_is_default_empty(monkeypatch):
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {})

    row = _setting("mcp_server.exposed_tools")

    assert row == {
        "key": "mcp_server.exposed_tools",
        "group": "MCP server",
        "label": "Exposed Runtime tools",
        "widget": "json",
        "apply": "next_start",
        "help": (
            "Runtime tools available to authenticated MCP clients. Empty by "
            "default; changes apply on the next server start."
        ),
        "value": "[]",
        "minimum": None,
    }


def test_mcp_exposed_tools_validates_before_persistence(monkeypatch):
    saved = []

    def capture_update(mutator):
        config = {}
        mutator(config)
        saved.append(config)

    monkeypatch.setattr("openprogram.state.user.config.update_config", capture_update)

    accepted = set_setting("mcp_server.exposed_tools", '["read", "memory_get"]')
    assert accepted == {
        "applied": "next_start",
        "value": ["read", "memory_get"],
    }
    assert saved == [{"mcp_server": {"exposed_tools": ["read", "memory_get"]}}]

    for invalid in ('{"read": true}', '["read", 7]', "null"):
        assert "error" in set_setting("mcp_server.exposed_tools", invalid)
    assert len(saved) == 1


def test_every_setting_the_web_shows_has_its_label_and_help_in_chinese():
    from openprogram.state import settings
    # The groups SchemaSettings renders: General, Model Services and Third-Party Harnesses.
    shown = [s for s in settings.SETTINGS if s.group in ("Ports", "Models", "Harnesses")]
    assert shown
    for spec in shown:
        assert spec.label_zh and spec.help_zh, spec.key
    row = _setting("ui.web_port")
    assert row["label_zh"] == "前端端口" and row["help_zh"]
