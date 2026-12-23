"""An app's own sign-in comes back whatever happened to the record of its
connection: the record gone, made while the files were on OpenProgram
already, or made by a version that recorded its own values."""
from __future__ import annotations

import json

import pytest

from .test_agent_claude_desktop import _json, _off, _on, _tree, _write, home  # noqa: F401 - fixture

DESKTOP = "claude_desktop"


def _lose_record() -> None:
    from openprogram.models.gateway import stash
    stash._path().unlink()


def _signs_in(paths) -> bool:
    """Desktop starts with the Anthropic sign-in: no profile applied, no 3p left."""
    return (not _json(paths.meta).get("appliedId") if paths.meta.exists() else True) and not paths.prof.exists() and all(
        _json(path).get("deploymentMode") in (None, "1p") for path in (paths.config, paths.config3p) if path.exists())


@pytest.fixture
def page(home):  # noqa: F811
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from openprogram.interfaces.server.routes.settings import harness_models
    app = FastAPI()
    harness_models.register(app)
    return TestClient(app)


def test_the_way_back_inside_desktop_stays_open(home) -> None:  # noqa: F811
    """No profile of OpenProgram's hides the Anthropic sign-in, one written by
    an earlier version included, and Desktop still starts on the gateway."""
    from openprogram.models.gateway.agents import claude_desktop as cd
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.edit import edit
    _on()
    assert cd.CHOOSER_OFF not in _json(home.prof) and cd.three_p(home, home.prof)
    earlier = edit("json", home.prof.read_text(), sets={cd.CHOOSER_OFF: True})
    home.prof.write_text(earlier)
    assert engine.sync(DESKTOP) and cd.CHOOSER_OFF not in _json(home.prof)
    row = engine.status(DESKTOP)
    assert not row["config"]["drift"] and not row["config"]["error"] and engine.owned(DESKTOP)
    # one an earlier version kept through a disconnect doesn't bring it back
    _off()
    _write(cd._keep_path(home), json.dumps({cd.CHOOSER_OFF: True, "userAutoMode": True}))
    _on()
    assert cd.CHOOSER_OFF not in _json(home.prof) and _json(home.prof)["userAutoMode"] is True


@pytest.mark.parametrize("way", ["disconnect", "disconnect_all", "page"])
def test_desktop_signs_in_again_with_the_record_lost(home, page, way) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import engine
    _write(home.config, '{"deploymentMode":"1p","globalShortcut":"Alt+Space"}')
    _on()
    _lose_record()
    row = engine.status(DESKTOP)
    assert row["config"]["applied"] and row["signIn"] == "Anthropic" and not row["values"].get("model")
    if way == "disconnect":
        _off()
    elif way == "disconnect_all":
        assert engine.disconnect_all() == []
    else:
        listed = {r["id"]: r for r in page.get("/api/harnesses/models").json()["harnesses"]}
        assert listed[DESKTOP]["config"]["applied"]
        reply = page.put("/api/harnesses/models", json={"harness": DESKTOP, "restore_sign_in": True})
        assert reply.status_code == 200 and not reply.json()["config"]["applied"]
        assert "sign in with Anthropic again" in reply.json()["notice"]
    assert _signs_in(home) and _json(home.config)["globalShortcut"] == "Alt+Space"
    assert not engine.status(DESKTOP)["config"]["applied"]
    before = _tree(home)
    _off()
    assert _tree(home) == before


def test_a_connect_with_the_record_lost_keeps_nothing_of_openprograms(home, monkeypatch) -> None:  # noqa: F811
    """Its own values are recorded as absent, and the copies the first connect
    took of the user's files are not written over."""
    from openprogram.models.gateway import stash
    from openprogram.models.gateway.agents import claude_desktop as cd
    from openprogram.models.gateway.agents.engine import _copy_path
    _write(home.config, '{"deploymentMode":"1p"}')
    _write(home.config3p, '{"deploymentMode":"1p"}')
    _write(home.meta, '{"entries":[{"id":"mine","name":"Bedrock"}]}')
    _write(home.library / "mine.json", '{"inferenceProvider":"bedrock"}')
    _on(sonnet="anthropic/claude-haiku-5-5")
    # another state folder on another port: nothing of the first connection is known
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(home.dir.parent / "state2"))
    monkeypatch.setattr("openprogram.models.gateway.address.worker_base_url",
                        lambda stable=False: "http://127.0.0.1:18200")
    _on()
    files = stash.entry(DESKTOP)["files"]
    assert "inferenceModels" not in _json(home.prof)  # the first connection's list is not the user's
    for path, key in ((home.config, "deploymentMode"), (home.config3p, "deploymentMode"), (home.meta, "appliedId"),
                      (home.prof, "inferenceGatewayBaseUrl"), (home.prof, "inferenceGatewayApiKey")):
        assert files[str(path)]["originals"][key] == {"had": False}, key
        assert "text" not in files[str(path)]
    for path in (home.config, home.config3p):
        assert _json(_copy_path(path)) == {"deploymentMode": "1p"}
    assert not _copy_path(home.prof).exists()
    _off()
    assert _signs_in(home)
    assert _json(home.meta)["entries"] == [{"id": "mine", "name": "Bedrock"}]
    assert cd.PROFILE_ID not in home.meta.read_text()
    assert not _copy_path(home.config).exists()


def test_a_record_of_openprograms_own_values_ends_in_the_sign_in(home) -> None:  # noqa: F811
    """A record an earlier version made of files that were in 3p already."""
    from openprogram.models.gateway import stash
    from openprogram.models.gateway.agents.claude_desktop import PROFILE_ID
    from openprogram.models.gateway.agents.engine import _copy_path
    _on()
    record = stash.entry(DESKTOP)
    for path, key, value in ((home.config, "deploymentMode", "3p"), (home.config3p, "deploymentMode", "3p"),
                             (home.meta, "appliedId", PROFILE_ID)):
        kept = record["files"][str(path)]
        kept["originals"][key] = {"had": True, "value": value}
        kept.pop("absent"), kept.pop("text", None)
        kept["copy"] = str(_copy_path(path))
        _copy_path(path).write_bytes(path.read_bytes())
    _copy_path(home.prof).write_bytes(home.prof.read_bytes())
    stash.put(DESKTOP, record)
    _off()
    assert _signs_in(home)
    assert not [path for path in _tree(home) if path.endswith(".before-openprogram")]


def test_a_mode_file_that_does_not_parse_keeps_nobody_out(home) -> None:  # noqa: F811
    _on()
    _lose_record()
    _write(home.config3p, "{ not json")
    _off()
    assert not home.prof.exists() and not _json(home.meta).get("appliedId")
    assert "deploymentMode" not in _json(home.config) and home.config3p.read_text() == "{ not json"


def test_a_profile_the_user_never_applied_is_not_applied(home) -> None:  # noqa: F811
    _write(home.meta, '{"entries":[{"id":"mine","name":"Bedrock"}]}')
    _on()
    _lose_record()
    _off()
    assert "appliedId" not in _json(home.meta) and [e["id"] for e in _json(home.meta)["entries"]] == ["mine"]


def test_a_profile_of_the_users_applied_since_stays(home) -> None:  # noqa: F811
    from openprogram.models.gateway.agents.claude_desktop import three_p
    _on()
    _lose_record()
    _write(home.library / "mine.json", '{"inferenceProvider":"bedrock"}')
    meta = _json(home.meta)
    meta["entries"].append({"id": "mine", "name": "Bedrock"})
    _write(home.meta, json.dumps({**meta, "appliedId": "mine"}))
    _off()
    assert _json(home.meta) == {"entries": [{"id": "mine", "name": "Bedrock"}], "appliedId": "mine"}
    assert three_p(home, home.library / "mine.json")


def test_the_users_choice_in_desktop_outlives_a_worker_start(home, monkeypatch) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import lifecycle
    _on()
    _write(home.config3p, '{"deploymentMode":"1p"}')
    monkeypatch.setattr("openprogram.models.gateway.address.worker_base_url",
                        lambda stable=False: "http://127.0.0.1:18200")
    assert lifecycle.rewire() == ["Claude Desktop"]
    assert _json(home.prof)["inferenceGatewayBaseUrl"].startswith("http://127.0.0.1:18200/")
    assert _json(home.config3p)["deploymentMode"] == "1p"
    assert lifecycle.reseat(["anthropic/claude-opus-5-5", "x/deepseek-chat"])
    assert _json(home.config3p)["deploymentMode"] == "1p"
    # another profile applied in Desktop stays applied too
    _write(home.config3p, "{}")
    meta = _json(home.meta)
    _write(home.meta, json.dumps({**meta, "appliedId": "mine", "entries": [*meta["entries"], {"id": "mine"}]}))
    monkeypatch.setattr("openprogram.models.gateway.address.worker_base_url",
                        lambda stable=False: "http://127.0.0.1:18300")
    assert lifecycle.rewire() == ["Claude Desktop"]
    assert _json(home.meta)["appliedId"] == "mine"
    # a pick of the user's own puts Desktop on OpenProgram again
    _write(home.config3p, '{"deploymentMode":"1p"}')
    _on(model="anthropic/claude-opus-5-5")
    assert _json(home.config3p)["deploymentMode"] == "3p"


class _Killed(BaseException):
    """The process ends: no handler of the code under test runs."""


def _killed_at(monkeypatch, write: int, act) -> bool:
    """Run ``act``, ended before the ``write``-th change of an app's file."""
    from openprogram.models.gateway.edit import ConfigText
    count, real = [0], ConfigText.write

    def counted(self, text):
        count[0] += 1
        if count[0] == write:
            raise _Killed
        return real(self, text)

    with monkeypatch.context() as patch:
        patch.setattr(ConfigText, "write", counted)
        try:
            act()
        except _Killed:
            return True
    return False


@pytest.mark.parametrize("then", ["disconnect", "lost", "reconnect"])
def test_a_connect_or_disconnect_cut_off_between_two_files_ends_in_the_sign_in(home, monkeypatch, then) -> None:  # noqa: F811
    """The user has a profile of their own applied and went back to the
    Anthropic sign-in: that is how Desktop starts again."""
    from openprogram.models.gateway.agents.claude_desktop import PROFILE_ID
    for act in (_on, _off):
        for write in range(1, 20):
            _write(home.config, '{"deploymentMode":"1p"}')
            _write(home.config3p, '{"deploymentMode":"1p"}')
            _write(home.meta, '{"appliedId":"mine","entries":[{"id":"mine","name":"Bedrock"}]}')
            _write(home.library / "mine.json", '{"inferenceProvider":"bedrock"}')
            if act is _off:
                _on()
            cut = _killed_at(monkeypatch, write, act)
            if then == "lost":
                _lose_record()
            elif then == "reconnect":
                _on()
            _off()
            assert PROFILE_ID not in home.meta.read_text(), (act, write)
            if then == "lost":
                assert _json(home.config3p).get("deploymentMode") == "1p" or _signs_in(home), (act, write)
            else:
                assert not home.prof.exists(), (act, write)
                assert _json(home.config3p) == {"deploymentMode": "1p"}, (act, write)
                assert _json(home.meta)["appliedId"] == "mine"
            if not cut:
                break
        assert write > 2


def test_claude_code_cut_off_while_its_address_moves_gets_its_own_back(home, monkeypatch) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import engine, find, lifecycle
    path, own = find("claude_code").path(), {"env": {"ANTHROPIC_BASE_URL": "https://corp.example"}, "theme": "dark"}
    _write(path, json.dumps(own))

    def connect() -> None:
        engine.connect("claude_code", {"model": "openrouter/gpt-6"})

    # after the file is written, before what was written is recorded
    record = engine._merged_wrote
    monkeypatch.setattr(engine, "_merged_wrote", lambda *a: (_ for _ in ()).throw(_Killed()))
    with pytest.raises(_Killed):
        connect()
    monkeypatch.setattr(engine, "_merged_wrote", record)
    engine.disconnect("claude_code")
    assert _json(path) == own
    connect()
    monkeypatch.setattr("openprogram.models.gateway.address.worker_base_url",
                        lambda stable=False: "http://127.0.0.1:18200")
    monkeypatch.setattr(engine, "_merged_wrote", lambda *a: (_ for _ in ()).throw(_Killed()))
    with pytest.raises(_Killed):
        lifecycle.rewire()
    monkeypatch.setattr(engine, "_merged_wrote", record)
    engine.disconnect("claude_code")
    assert "127.0.0.1" not in path.read_text() and "opgw-" not in path.read_text()
    assert not engine.status("claude_code")["config"]["applied"]


def test_a_connection_of_an_earlier_version_offers_the_sign_in_without_a_catalog_change(home) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import claude_desktop as cd
    from openprogram.models.gateway.agents import lifecycle
    from openprogram.models.gateway.edit import edit
    _on()
    home.prof.write_text(edit("json", home.prof.read_text(), sets={cd.CHOOSER_OFF: True}))
    assert lifecycle.keep_once() and cd.CHOOSER_OFF not in _json(home.prof)


def test_a_quit_that_puts_agents_back_keeps_the_users_choice_in_desktop(home) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import engine, lifecycle, marks
    marks.set_restore_on_quit(True)
    _on()
    assert lifecycle.restore_on_quit() == [DESKTOP] and _signs_in(home)
    assert lifecycle.rewire_after_quit() == ["Claude Desktop"]
    _write(home.config3p, '{"deploymentMode":"1p"}')
    assert lifecycle.restore_on_quit() == [] and _signs_in(home)
    assert lifecycle.rewire_after_quit() == [] and _signs_in(home)
    assert not engine.status(DESKTOP)["config"]["applied"]


def test_both_folder_sets_of_a_packaged_desktop_sign_in_again(home, monkeypatch) -> None:  # noqa: F811
    from types import SimpleNamespace

    from openprogram.models.gateway.agents import claude_desktop as cd
    from openprogram.models.gateway.agents import desktop_dirs
    windows = SimpleNamespace(platform="win32")
    monkeypatch.setattr(desktop_dirs, "sys", windows)
    monkeypatch.setattr(cd, "sys", windows)
    monkeypatch.setattr(desktop_dirs, "store_packages", lambda: [])
    (desktop_dirs.find().mode.parent / "Packages" / "Claude_x" / "LocalCache").mkdir(parents=True)
    sets = cd.usual_sets()
    assert len(sets) == 2
    _on()
    assert all(cd.wired(paths) for paths in sets)
    _lose_record()
    _off()
    assert all(_signs_in(paths) for paths in sets)


def test_restoring_the_sign_in_ends_following_claude_code(home, page) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import cli_follow
    _on()
    cli_follow._set_setting(DESKTOP, True)
    cli_follow._save_backup(DESKTOP, {"source": "openprogram", "model": "openrouter/gpt-6", "values": {}})
    assert page.put("/api/harnesses/models", json={"harness": DESKTOP, "restore_sign_in": True}).status_code == 200
    cli_follow.reconcile()  # the next Worker start
    assert _signs_in(home) and not cli_follow._setting(DESKTOP)
    assert page.put("/api/harnesses/models", json={"harness": "zed", "restore_sign_in": True}).status_code == 400


def test_the_command_line_says_what_connecting_does_first(home, monkeypatch, capsys) -> None:  # noqa: F811
    from openprogram.interfaces.cli.commands.providers import gateway
    from openprogram.models.gateway.agents import cli_follow, engine, find
    said = []
    connect = engine.connect
    monkeypatch.setattr(engine, "connect", lambda *a, **k: (said.append(capsys.readouterr().err), connect(*a, **k))[1])
    assert gateway._cmd_connect("claude-desktop", model="deepseek/deepseek-chat") == 0
    assert said == ["While it is connected, Claude Desktop runs on OpenProgram instead of your Anthropic sign-in; "
                    '"openprogram gateway disconnect claude_desktop" gives the sign-in back.\n']
    assert gateway._agent_status_dict(find(DESKTOP))["connected"] is True
    _lose_record()
    cli_follow._set_setting(DESKTOP, True)
    assert gateway._cmd_disconnect(DESKTOP) == 0
    assert "sign in with Anthropic again" in capsys.readouterr().out
    assert _signs_in(home) and not cli_follow._setting(DESKTOP)
    assert gateway._agent_status_dict(find(DESKTOP))["connected"] is False
    assert engine.sign_in_note(find("zed")) == ""


# The other apps whose sign-in a connection replaces

OWN = {
    "claude_code": {"env": {"FOO": "1"}, "theme": "dark"},
    "antigravity": {"theme": "dark"},
    "muse": {"schema_version": 1, "theme": "dark"},
    "qwen": {"theme": "dark", "modelProviders": {"openai": [{"id": "own", "envKey": "OWN_KEY"}]}},
}


@pytest.mark.parametrize("again", [False, True])
@pytest.mark.parametrize("agent_id", list(OWN))
def test_the_other_apps_get_their_sign_in_back(home, monkeypatch, tmp_path, agent_id, again) -> None:  # noqa: F811
    """Claude Code's windows, picker and capabilities stay with the record
    lost: they can't be told from ones the user set."""
    from openprogram.models.gateway.agents import engine, find
    monkeypatch.delenv("QWEN_HOME", raising=False)
    agent = find(agent_id)
    path = agent.path()
    _write(path, json.dumps(OWN[agent_id]))
    assert agent.sign_in and not engine.status(agent_id)["config"]["applied"]
    engine.connect(agent_id, {"model": "openrouter/gpt-6"})
    _lose_record()
    assert engine.status(agent_id)["config"]["applied"]
    if again:
        engine.connect(agent_id, {"model": "deepseek/deepseek-chat"})
    engine.disconnect(agent_id)
    doc = json.loads(path.read_text(encoding="utf-8"))
    if agent_id == "claude_code":
        doc = {**doc, "env": {k: v for k, v in doc["env"].items() if k.startswith("ANTHROPIC_") or k == "FOO"}}
        doc.pop("modelPicker"), doc.pop("modelSettings")
    for ours in ("127.0.0.1", "opgw-", "openrouter/gpt-6", "deepseek/deepseek-chat"):
        assert ours not in json.dumps(doc)
    assert not {"endpoint_transport", "gateway", "security", "model"} & set(doc), doc
    assert doc["theme"] == "dark" if "theme" in OWN[agent_id] else True
    if agent_id == "claude_code":
        assert doc["env"] == {"FOO": "1"}
    if agent_id == "qwen":
        assert doc["modelProviders"]["openai"] == OWN["qwen"]["modelProviders"]["openai"]
    assert not engine.status(agent_id)["config"]["applied"]


@pytest.mark.parametrize("first", ["18100", "18200"])
@pytest.mark.parametrize("agent_id", list(OWN))
def test_two_openprograms_on_one_app_end_in_its_sign_in(home, monkeypatch, agent_id, first) -> None:  # noqa: F811
    """The stable and the dev instance share the app's file: whichever is
    disconnected first, no gateway address of the other is put back as the user's."""
    from openprogram.models.gateway.agents import engine, find
    monkeypatch.delenv("QWEN_HOME", raising=False)

    def instance(port: str) -> None:
        monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(home.dir.parent / f"state{port}"))
        monkeypatch.setattr("openprogram.models.gateway.address.worker_base_url",
                            lambda stable=False: f"http://127.0.0.1:{port}")

    path = find(agent_id).path()
    _write(path, json.dumps(OWN[agent_id]))
    for port in ("18100", "18200"):
        instance(port)
        engine.connect(agent_id, {"model": "openrouter/gpt-6"})
    for port in (first, "18200" if first == "18100" else "18100"):
        instance(port)
        engine.disconnect(agent_id)
    text = path.read_text(encoding="utf-8")
    assert "/gateway" not in text and "opgw-" not in text, text


def test_a_record_with_another_openprograms_gateway_as_the_users_ends_in_the_sign_in(home) -> None:  # noqa: F811
    from openprogram.models.gateway import stash
    from openprogram.models.gateway.agents import engine, find
    path = find("claude_code").path()
    _write(path, json.dumps(OWN["claude_code"]))
    engine.connect("claude_code", {"model": "openrouter/gpt-6"})
    record = stash.entry("claude_code")
    originals = record["files"][str(path)]["originals"]
    originals["env.ANTHROPIC_BASE_URL"] = {"had": True, "value": "http://127.0.0.1:18200/gateway/anthropic"}
    originals["env.ANTHROPIC_AUTH_TOKEN"] = {"had": True, "value": "opgw-agent-claude_code.0"}
    stash.put("claude_code", record)
    engine.disconnect("claude_code")
    assert _json(path) == OWN["claude_code"]


def test_a_value_of_the_users_is_kept_on_any_connect(home) -> None:  # noqa: F811
    """A gateway of the user's own is not taken for OpenProgram's."""
    from openprogram.models.gateway.agents import engine, find
    own = {"env": {"ANTHROPIC_BASE_URL": "https://corp.example/gateway/anthropic", "ANTHROPIC_AUTH_TOKEN": "corp"},
           "model": "opus"}
    path = find("claude_code").path()
    _write(path, json.dumps(own))
    assert not engine.status("claude_code")["config"]["applied"]
    engine.connect("claude_code", {"model": "openrouter/gpt-6"})
    engine.disconnect("claude_code")
    assert json.loads(path.read_text()) == own
