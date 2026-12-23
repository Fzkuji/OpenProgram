"""The plugin HTTP routes take a declarative plugin from install through reload to disable."""
from __future__ import annotations

from tests.unit.plugins.test_plugin_runtime import write_plugin
from tests.unit.plugins import test_plugin_runtime as _test_plugin_runtime

# Shared pytest fixtures, bound at module level so pytest collects them here.
plugin_home = _test_plugin_runtime.plugin_home


def test_web_routes_serve_a_plugin_from_install_to_reload(plugin_home):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server.routes.catalog import plugins as routes

    root = write_plugin(plugin_home / "src" / "web-demo", "web-demo")
    app = FastAPI()
    routes.register(app)
    client = TestClient(app)

    installed = client.post("/api/plugins/install", json={"source": "path", "spec": str(root)}).json()
    assert installed["success"], installed
    enabled = client.post("/api/plugins/web-demo/toggle", json={"enabled": True}).json()
    assert enabled["loaded"] and enabled["contributions"]["commands"] == ["greet"]
    assert enabled["code"] == []
    assert client.get("/api/plugins/commands").json()["commands"][0]["name"] == "greet"
    assert client.get("/api/plugins/client").status_code == 404
    facts = client.get("/api/plugins/inspect").json()
    assert "deferred" in facts["tiers"] and facts["entries"]

    (root / "commands" / "bye.md").write_text("Say goodbye\n", encoding="utf-8")
    reloaded = client.post("/api/plugins/web-demo/reload").json()
    assert sorted(reloaded["contributions"]["commands"]) == ["bye", "greet"]

    assert not client.post("/api/plugins/web-demo/toggle", json={"enabled": False}).json()["loaded"]
    assert client.get("/api/plugins/commands").json()["commands"] == []


def test_the_cli_warns_about_a_plugin_that_runs_without_one_of_its_hooks(plugin_home, monkeypatch, capsys):
    """Enabling and reloading succeeded, so they exit 0; ``list`` shows what the worker knows."""
    import json

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from types import SimpleNamespace

    from openprogram.extensions.plugins import hooks, loader, trust
    from openprogram.interfaces.cli.commands.capabilities import plugins as cli
    from openprogram.interfaces.server.routes.catalog import plugins as routes

    # The worker's own loader keeps running while the command scans the files.
    running = TestClient(_app(routes, FastAPI))

    class Client:
        def __init__(self, **_kwargs):
            pass

        __enter__ = lambda self: self  # noqa: E731
        __exit__ = lambda self, *_exc: None  # noqa: E731

        def request(self, method, url, json=None, headers=None):
            return running.request(method, url, json=json)

        def post(self, url, json=None, headers=None):
            return running.post(url, json=json)

    monkeypatch.setattr("httpx.Client", Client)
    monkeypatch.setattr("openprogram.host.security.backend_endpoint.resolve_backend_endpoint",
                        lambda: SimpleNamespace(base_url="", authorization_header="", origin=""))
    monkeypatch.setattr(hooks, "mount", lambda ctx, hook: "command hooks do not run: no sandbox")
    root = write_plugin(plugin_home / "src" / "demo", "demo", hooks={"tool.before": [{"command": "exit 2"}]})
    assert cli._cmd_plugins_install("path", str(root)) == 0
    trust.set_trust("demo", "community")
    capsys.readouterr()

    for command, done in ((cli._cmd_plugins_enable, "Enabled: demo"), (cli._cmd_plugins_reload, "Reloaded: demo")):
        assert command("demo") == 0
        shown = capsys.readouterr()
        assert shown.out.strip() == done and "Warning: command hooks do not run" in shown.err

    fresh = loader.Plugin(manifest=loader.get_plugin("demo").manifest, enabled=True)
    monkeypatch.setattr(loader, "list_plugins", _first_then([fresh], loader.list_plugins))
    assert cli._cmd_plugins_list() == 0
    listed = capsys.readouterr().out
    assert "[enabled WARNING]" in listed and "warning: command hooks do not run" in listed

    fresh = loader.Plugin(manifest=fresh.manifest, enabled=True)
    monkeypatch.setattr(loader, "list_plugins", _first_then([fresh], lambda: list(loader._plugins.values())))
    assert cli._cmd_plugins_list(as_json=True) == 0
    row = json.loads(capsys.readouterr().out)[0]
    assert row["loaded"] and "command hooks do not run" in row["error"]

    # A plugin that does not run is still a failure.
    trust.set_trust("demo", "untrusted")
    assert cli._cmd_plugins_disable("demo") == 0
    assert cli._cmd_plugins_enable("demo") == 1
    assert cli._cmd_plugins_reload("demo") == 1


def _first_then(first, later):
    """The command asks first, in its own process; every later call is the worker's."""
    answers = [first]
    return lambda: answers.pop() if answers else later()


def test_a_plugin_with_code_is_refused_by_the_routes(plugin_home):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server.routes.catalog import plugins as routes

    root = write_plugin(plugin_home / "src" / "coder", "coder", client="./client.js")
    client = TestClient(_app(routes, FastAPI))
    refused = client.post("/api/plugins/install", json={"source": "path", "spec": str(root)}).json()
    assert not refused["success"] and "contains code (client)" in refused["log"]


def _app(routes, factory):
    app = factory()
    routes.register(app)
    return app
