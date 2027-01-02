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
        "label_zh": "对外提供的 Runtime 工具",
        "group_zh": "MCP 服务器",
        "widget": "json",
        "apply": "next_start",
        "help": (
            "Runtime tools available to authenticated MCP clients. Empty by "
            "default; changes apply on the next server start."
        ),
        "help_zh": "已认证的 MCP 客户端可以使用的 Runtime 工具。默认为空；更改在服务器下次启动时生效。",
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


def test_every_setting_is_named_and_explained_in_both_languages():
    """The terminal interface and the phone list them all, and the web some of them."""
    from openprogram.state import settings

    for spec in settings.SETTINGS:
        assert spec.help and spec.label_zh and spec.help_zh, spec.key
        # Providers and output styles the person added have only their own name.
        if spec.choices and spec.key not in ("search.default_provider", "agent.output_style"):
            assert set(spec.choices()) <= (spec.choice_labels or {}).keys(), spec.key
    assert all(row["group_zh"] for row in settings.get_settings())
    row = _setting("ui.web_port")
    assert row["label_zh"] == "前端端口" and row["help_zh"]


def test_permission_and_folder_review_defaults(monkeypatch):
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: {})

    perm = _setting("tools.default_permission_mode")
    assert perm["value"] == "bypass"
    assert perm["choices"][0] == "bypass"

    review = _setting("tools.review_new_folders")
    assert review["value"] is False

    assert _setting("computer_use.allow_any_app")["value"] is True
    assert _setting("agent.max_spawn_depth")["value"] == 3
    assert _setting("agent.max_tree_usd")["value"] == 20.0
    assert _setting("agent.max_hops")["value"] == 8
    assert _setting("agent.max_sends_per_hour")["value"] == 60


def test_a_saved_secret_is_not_sent_back(monkeypatch):
    stored = {}
    monkeypatch.setattr("openprogram.state.user.config.update_config", lambda change: change(stored))
    key = "computer_use.chrome_extension_token"
    assert set_setting(key, "tok-123") == {"applied": "live", "set": True}
    assert stored["computer_use"]["chrome_extension_token"] == "tok-123"
    assert set_setting(key, "") == {"applied": "live", "set": False}
