from openprogram.state.settings import get_settings, set_setting


def _setting(key: str) -> dict:
    return next(row for row in get_settings() if row["key"] == key)


def test_mcp_exposed_tools_missing_config_is_default_empty(monkeypatch):
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {})

    row = _setting("mcp_server.exposed_tools")

    assert {key: value for key, value in row.items() if not key.endswith("_zh")} == {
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


def test_every_setting_has_its_label_and_help_in_chinese():
    from pathlib import Path
    import re

    from openprogram.state import settings
    # The web shows some groups from these rows, the terminal interface all of them.
    for spec in settings.SETTINGS:
        assert spec.label_zh and (spec.help_zh or not spec.help), spec.key
    panel = Path(__file__).parents[3] / "apps/cli/src/components/SettingsPanel.tsx"
    names = panel.read_text(encoding="utf-8").split("GROUPS_ZH", 1)[1].split("};", 1)[0]
    named = {a or b for a, b in re.findall(r"^  (?:'([^']+)'|(\w+)): ", names, re.M)}
    assert {spec.group for spec in settings.SETTINGS} - named == set()
    row = _setting("ui.web_port")
    assert row["label_zh"] == "前端端口" and row["help_zh"]
