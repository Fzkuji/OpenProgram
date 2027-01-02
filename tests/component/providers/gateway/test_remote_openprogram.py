"""Another computer's OpenProgram as a provider (after magpie's Remote magpie).

The remote is a fake of its gateway (``remote_openprogram.http``); the
serving side is this process's own routes (``routes/gateway_remote.py``).
"""
from __future__ import annotations

import base64
import json
import os
from urllib.parse import parse_qs, urlparse

import pytest

from openprogram.models.gateway import remote_openprogram as remote

ADDRESS = "http://studio:18100"
OTHER = "https://studio.tail.ts.net"


class FakeRemote:
    """The other computer's gateway: ``(method, url without query) → answer``,
    an answer being ``(status, body, headers)``, a callable of the URL and
    headers, or missing (unreachable)."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], object] = {}
        self.calls: list[tuple[str, str, dict]] = []

    def __call__(self, method, url, headers, timeout, max_bytes):
        self.calls.append((method, url, dict(headers)))
        answer = self.routes.get((method, url.split("?", 1)[0]))
        if answer is None:
            raise OSError("ConnectError")
        if callable(answer):
            answer = answer(url, headers)
        status, body, got = answer
        return status, body if isinstance(body, bytes) else json.dumps(body).encode(), got

    def on(self, method: str, url: str, answer) -> None:
        self.routes[(method, url)] = answer


def info_other(url, headers):
    return 200, {"name": "openprogram", "self": "not-this-one"}, {}


def info_self(url, headers):
    from openprogram.models.gateway import self_proof
    nonce = parse_qs(urlparse(url).query)["self"][0]
    return 200, {"name": "openprogram", "self": self_proof.proof(nonce)}, {}


@pytest.fixture
def fake(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    from openprogram.models.listing import listing
    from openprogram.models.providers.catalog import enabled_models, sources
    from openprogram.models.providers.catalog.sources import models_dev
    from openprogram.models.providers.settings import storage
    monkeypatch.setattr(models_dev, "_fetch_catalogue", lambda timeout: {})
    monkeypatch.setattr(sources, "enrich", lambda provider_id, model_id: {})
    from openprogram.models.listing import provider_models
    monkeypatch.setattr(provider_models, "_models_dev_for", lambda provider_id: {})
    monkeypatch.setattr(remote, "paired_key", lambda address: "")
    # what the Worker's routes fill is given back after each test
    monkeypatch.setattr(remote, "sync_hub", None)
    monkeypatch.setattr(remote, "take_library", remote.take_library)
    monkeypatch.setattr(remote, "drop_library", remote.drop_library)
    from openprogram.models.auth.store import AuthStore, set_store_for_testing
    set_store_for_testing(AuthStore(root=tmp_path / "state"))
    storage._reset_spec_migration()
    listing._reset_browse_cache()
    remote.forget()
    saved = dict(enabled_models.ENABLED_MODELS)
    server = FakeRemote()
    monkeypatch.setattr(remote, "http", server)
    server.on("GET", ADDRESS + remote.INFO_PATH, info_other)
    yield server
    set_store_for_testing(None)
    remote.forget()
    listing._reset_browse_cache()
    enabled_models.ENABLED_MODELS.clear()
    enabled_models.ENABLED_MODELS.update(saved)


def add_studio(fake, key: str = "opgw-studio-key") -> str:
    from openprogram.models.listing.manage import add_api_key
    from openprogram.models.providers.settings.storage import create_custom_provider
    created = create_custom_provider("", "Studio", "studio:18100")
    assert created["ok"], created
    assert created["kind"] == remote.KIND
    add_api_key(created["id"], key, validate=False)
    return created["id"]


def listed(*rows):
    return 200, {"object": "list", "data": list(rows)}, {}


SONNET = {"id": "anthropic/claude-sonnet-4-5", "name": "Claude Sonnet 4.5", "api": "anthropic-messages",
          "context_window": 200000, "max_tokens": 64000, "reasoning": True, "thinking_levels": ["low", "high"],
          "input": ["text", "image"], "price": {"input": 3, "output": 15, "cache_read": 0.3, "cache_write": 3.75},
          "via": ["studio-gw"]}
CODEX = {"id": "openai-codex/gpt-5", "name": "GPT-5", "api": "openai-codex", "via": ["studio-gw"]}
DEEPSEEK = {"id": "deepseek/deepseek-chat", "name": "DeepSeek Chat", "api": "openai-completions",
            "via": ["studio-gw"]}


# Addresses

def test_an_address_is_its_root_however_it_was_typed():
    assert remote.root("studio:18100") == "http://studio:18100"
    assert remote.root("https://studio.tail.ts.net/gateway/openai/v1/") == OTHER
    assert remote.root("http://studio:18100/gateway/agent/codex/openai/v1") == ADDRESS
    assert remote.root("https://studio.tail.ts.net/v1/chat/completions") == OTHER
    assert remote.base_for(OTHER, "anthropic-messages") == OTHER + "/gateway/anthropic"
    assert remote.base_for(OTHER, "openai-codex") == OTHER + "/gateway/openai/v1"
    assert remote.wire("google-generative-ai") == "openai-completions"
    assert remote.addresses({"base_url": ADDRESS + "/gateway/openai/v1",
                             "addresses": [OTHER, "studio:18100", OTHER + "/"]}) == [ADDRESS, OTHER]
    assert remote.check_address("ftp://x") and not remote.check_address(OTHER)


def test_only_a_bare_address_or_a_gateway_path_is_asked_whether_it_is_an_openprogram():
    assert remote.worth_probing("https://studio.tail.ts.net")
    assert remote.worth_probing("http://studio:18100/gateway/openai/v1")
    assert not remote.worth_probing("https://api.example.com/v1")


# The way a model came by

def test_a_way_that_leaves_here_and_comes_back_loops(fake):
    me = remote.self_id()
    assert me == remote.self_id() and len(me) == 16
    assert not remote.loops(["a"]) and not remote.loops([me])
    assert remote.loops(["a", me]) and remote.loops(["a", "b", "a"])
    assert remote.loops([str(n) for n in range(remote.MAX_VIA + 1)])
    assert remote.via_here(["a"]) == ["a", me]


# Adding one

def test_a_custom_provider_at_another_openprograms_address_is_a_remote(fake):
    pid = add_studio(fake)
    pcfg = remote.remotes()[pid]
    assert pcfg["base_url"] == ADDRESS + remote.INFO_PATH and pcfg["kind"] == remote.KIND
    assert remote.key_of(pid) == "opgw-studio-key"


def test_this_openprograms_own_address_is_refused(fake):
    from openprogram.models.providers.settings.storage import create_custom_provider
    fake.on("GET", ADDRESS + remote.INFO_PATH, info_self)
    found = create_custom_provider("", "Me", ADDRESS)
    assert not found["ok"] and "itself" in found["error"]


def test_a_paired_computers_address_takes_its_device_credential(fake, monkeypatch):
    from openprogram.models.providers.settings.storage import create_custom_provider
    monkeypatch.setattr(remote, "paired_key", lambda address: "device-credential-of-studio")
    created = create_custom_provider("", "Studio", ADDRESS)
    assert created["ok"] and remote.key_of(created["id"]) == "device-credential-of-studio"


def test_a_computer_paired_again_keeps_its_remote_working(fake, monkeypatch):
    from openprogram.host.machines import credential_replaced
    from openprogram.interfaces.server.remote_machines import links  # noqa: F401  tells this layer
    from openprogram.models.providers.settings.storage import create_custom_provider
    monkeypatch.setattr(remote, "paired_key", lambda address: "device-credential-of-studio")
    paired = create_custom_provider("", "Studio", ADDRESS)["id"]
    credential_replaced("another-credential", "device-credential-of-omen")
    assert remote.key_of(paired) == "device-credential-of-studio"
    credential_replaced("device-credential-of-studio", "device-credential-renewed")
    assert remote.key_of(paired) == "device-credential-renewed"


def test_a_computer_removed_and_added_again_opens_its_remotes_again(fake, monkeypatch):
    from openprogram.host.machines import credential_replaced, delete_machine, save_machine
    from openprogram.interfaces.server.remote_machines import links  # noqa: F401  tells this layer
    from openprogram.models.auth.store import get_store
    from openprogram.models.providers.settings.storage import create_custom_provider

    def credential(letter: str) -> str:
        return f"opd1.{letter * 16}.{letter * 43}"

    def entry(name: str, address: str, letter: str) -> None:
        save_machine({"id": name, "name": name, "connection": {
            "kind": "openprogram", "url": address, "token": credential(letter), "device_id": letter * 16}})

    monkeypatch.setattr(remote, "paired_key", lambda address: credential("a"))
    paired = create_custom_provider("", "Studio", ADDRESS)["id"]
    entry("studio", ADDRESS, "a")
    # Another computer paired at that address: Studio's credential is still in use elsewhere.
    credential_replaced("", credential("b"), [ADDRESS])
    assert remote.key_of(paired) == credential("a")

    delete_machine("studio", wait=True)
    credential_replaced("", credential("c"), ["http://192.168.7.7:18100"])
    assert remote.key_of(paired) == credential("a")
    credential_replaced("", credential("d"), [ADDRESS])
    assert remote.key_of(paired) == credential("d")
    # One without a key, as the development version gets it from the usual one, takes it as well.
    for cred in list(get_store().get(paired).credentials):
        get_store().remove_credential(paired, cred.id)
    credential_replaced("", credential("e"), [ADDRESS])
    assert remote.key_of(paired) == credential("e")


def test_public_provider_list_marks_only_remote_openprogram_custom_entries(fake):
    from openprogram.models.listing import listing
    from openprogram.models.providers.settings.storage import create_custom_provider

    remote_id = add_studio(fake)
    ordinary = create_custom_provider("", "Acme", "https://acme.test/v1")
    assert ordinary["ok"]

    providers = {row["id"]: row for row in listing.list_providers()}
    assert providers[remote_id]["remote_openprogram"] is True
    assert providers[ordinary["id"]]["remote_openprogram"] is False


def test_an_ordinary_openai_compatible_base_is_never_asked(fake):
    from openprogram.models.providers.settings.storage import create_custom_provider
    created = create_custom_provider("", "Acme", "https://acme.test/v1")
    assert created["ok"] and "kind" not in created and not fake.calls


# Models

def test_its_enabled_models_are_taken_each_on_its_providers_api(fake):
    from openprogram.models.listing.fetchers import fetch_models_remote
    from openprogram.models.providers.catalog.enabled_models import ENABLED_MODELS
    pid = add_studio(fake)
    looped = {"id": "back/x", "via": ["studio-gw", remote.self_id(), "studio-gw2"]}
    fake.on("GET", ADDRESS + remote.MODELS_PATH, listed(SONNET, CODEX, DEEPSEEK, looped))
    result = fetch_models_remote(pid)
    assert not result.get("error") and result["added"] == 3
    sonnet = ENABLED_MODELS[f"{pid}/anthropic/claude-sonnet-4-5"]
    assert (sonnet.api, sonnet.base_url) == ("anthropic-messages", ADDRESS + "/gateway/anthropic")
    assert sonnet.cost.input == 3 and sonnet.cost.cache_write == 3.75 and "image" in sonnet.input
    codex = ENABLED_MODELS[f"{pid}/openai-codex/gpt-5"]
    assert (codex.api, codex.base_url) == ("openai-responses", ADDRESS + "/gateway/openai/v1")
    assert f"{pid}/back/x" not in ENABLED_MODELS
    method, url, headers = fake.calls[-1]
    assert headers["Authorization"] == "Bearer opgw-studio-key" and headers["x-api-key"] == "opgw-studio-key"

    # a model no longer listed there goes; one turned off here stays off
    from openprogram.models.providers.settings.storage import _cache_lock, _update_providers_cfg

    def turn_off(cfg):
        cfg[pid]["disabled_models"] = ["deepseek/deepseek-chat"]
        cfg[pid]["models"] = [r for r in cfg[pid]["models"] if r["id"] != "deepseek/deepseek-chat"]
    with _cache_lock:
        _update_providers_cfg(turn_off)
    fake.on("GET", ADDRESS + remote.MODELS_PATH, listed(SONNET, DEEPSEEK))
    fetch_models_remote(pid)
    assert f"{pid}/openai-codex/gpt-5" not in ENABLED_MODELS
    assert f"{pid}/deepseek/deepseek-chat" not in ENABLED_MODELS
    assert f"{pid}/anthropic/claude-sonnet-4-5" in ENABLED_MODELS


def test_the_next_address_is_tried_and_the_models_go_where_it_answered(fake):
    from openprogram.models.listing.fetchers import fetch_models_remote
    from openprogram.models.providers.catalog.enabled_models import ENABLED_MODELS
    pid = add_studio(fake)
    assert remote.set_options(pid, other=[OTHER])["ok"]
    fake.on("GET", OTHER + remote.MODELS_PATH, listed(SONNET))
    assert not fetch_models_remote(pid).get("error")
    assert remote.reached(remote.remotes()[pid]) == OTHER
    assert ENABLED_MODELS[f"{pid}/anthropic/claude-sonnet-4-5"].base_url == OTHER + "/gateway/anthropic"


def test_a_remote_that_is_this_openprogram_is_left_out_unless_kept(fake):
    from openprogram.models.listing.fetchers import fetch_models_remote
    from openprogram.models.providers.catalog.enabled_models import ENABLED_MODELS
    pid = add_studio(fake)
    mine = {**DEEPSEEK, "via": [remote.self_id()]}
    fake.on("GET", ADDRESS + remote.MODELS_PATH, listed(mine))
    assert remote.ERR_SELF in remote.fetch_models(pid)["error"]
    assert remote.left_out(pid, remote.remotes()[pid])
    assert not any(key.startswith(f"{pid}/") for key in ENABLED_MODELS)
    remote.set_options(pid, keep_self=True)
    fetch_models_remote(pid)
    assert f"{pid}/deepseek/deepseek-chat" in ENABLED_MODELS
    # a list from another OpenProgram takes the record away
    remote.set_options(pid, keep_self=False)
    fake.on("GET", ADDRESS + remote.MODELS_PATH, listed(DEEPSEEK))
    assert isinstance(remote.fetch_models(pid), list)
    assert not remote.self_answered(pid, remote.remotes()[pid])


def test_an_empty_list_asks_the_address_to_prove_itself(fake):
    pid = add_studio(fake)
    fake.on("GET", ADDRESS + remote.MODELS_PATH, listed())
    fake.on("GET", ADDRESS + remote.INFO_PATH, info_self)
    assert remote.fetch_models(pid) == {"error": remote.ERR_SELF}


@pytest.mark.parametrize("status,body,said", [
    (401, {}, remote.ERR_KEY),
    (404, "", remote.ERR_OLD),
    (403, {"error": {"code": "gateway_key_held", "message": "x"}}, remote.ERR_HELD),
    (403, "<html>proxy</html>", "a proxy or a check in front of it"),
])
def test_a_refusal_is_said_as_the_user_reads_it(fake, status, body, said):
    pid = add_studio(fake)
    fake.on("GET", ADDRESS + remote.MODELS_PATH, (status, body if isinstance(body, (bytes, dict)) else body.encode(), {}))
    assert said in remote.fetch_models(pid)["error"]


# Quotas

def card(provider, label, **extra):
    return {"provider": provider, "label": label, "account": "c1", "kind": "windowed", "limits": [],
            "via": ["studio-gw"], **extra}


def test_its_cards_are_named_after_it_and_kept_a_while(fake):
    pid = add_studio(fake)
    fake.on("GET", ADDRESS + remote.QUOTAS_PATH, (200, {"data": [
        card("openai-codex", "OpenAI Codex"),
        card("deepseek", "DeepSeek", via=["studio-gw", remote.self_id(), "x"]),
    ]}, {}))
    got = remote.cards(pid)
    assert [(c["provider"], c["label"]) for c in got] == [(f"{pid}/openai-codex", "OpenAI Codex · Studio")]
    asked = len(fake.calls)
    remote.cards(pid)
    assert len(fake.calls) == asked
    # passed on to another OpenProgram, the way it came by with this one after it
    passed = remote.passed_on_cards()
    assert passed[0]["via"] == ["studio-gw", remote.self_id()]


def test_a_remote_that_cant_be_read_shows_why(fake):
    pid = add_studio(fake)
    fake.on("GET", ADDRESS + remote.QUOTAS_PATH, (401, b"{}", {}))
    [only] = remote.cards(pid)
    assert only["provider"] == pid and only["error"] == remote.ERR_KEY


def test_a_failed_refresh_keeps_cached_amounts_and_reports_the_read_error(fake):
    pid = add_studio(fake)
    original = card(
        "openai-codex", "OpenAI Codex", limits=[{"remaining": 12, "unit": "requests"}],
        read_error="vendor quota detail",
    )
    fake.on("GET", ADDRESS + remote.QUOTAS_PATH, (200, {"data": [original]}, {}))
    [cached] = remote.cards(pid)

    fake.on("POST", ADDRESS + remote.QUOTAS_REFRESH_PATH, (503, {"error": "temporarily unavailable"}, {}))
    [after_failed_refresh] = remote.refresh_cards(pid, "openai-codex")

    assert after_failed_refresh["limits"] == cached["limits"]
    assert after_failed_refresh["read_error"] == "vendor quota detail"
    assert "temporarily unavailable" in after_failed_refresh["error"]


def test_a_card_is_read_again_there(fake):
    pid = add_studio(fake)
    fake.on("POST", ADDRESS + remote.QUOTAS_REFRESH_PATH, (200, {"data": [card("openai-codex", "OpenAI Codex")]}, {}))
    got = remote.refresh_cards(pid, "openai-codex")
    assert got[0]["provider"] == f"{pid}/openai-codex"
    assert fake.calls[-1][1].endswith("/quotas/refresh?provider=openai-codex")


# Library

def write_skill(root, name, body="---\nname: x\ndescription: Does x\n---\nbody\n"):
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(body)
    return folder


def test_the_library_is_taken_in_and_the_users_own_skill_wins(fake, tmp_path):
    from openprogram.extensions.skills import loader, remote_library
    remote_library.install()
    pid = add_studio(fake)
    write_skill(loader.user_dir(), "mine")
    bundle = {"skills": [
        {"name": "review", "files": {"SKILL.md": base64.b64encode(
            b"---\nname: review\ndescription: Reviews code\n---\nreview\n").decode()}},
        {"name": "mine", "files": {"SKILL.md": base64.b64encode(b"---\nname: mine\ndescription: theirs\n---\n").decode()}},
    ]}
    fake.on("GET", ADDRESS + remote.LIBRARY_PATH, (200, bundle, {"etag": '"t1"'}))
    result = remote.use_library(pid)
    assert result["ok"] and result["added"] == ["review"] and result["kept"] == ["mine"]
    assert remote.library_note(pid) == "kept as yours: mine"
    by_name = {s.name: s for s in loader.list_skills(tmp_path)}
    assert by_name["review"].source == f"openprogram:{pid}"
    assert by_name["mine"].source == "user"
    # the same Library again is a 304
    fake.on("GET", ADDRESS + remote.LIBRARY_PATH,
            lambda url, headers: (304, b"", {}) if headers.get("If-None-Match") == '"t1"' else (500, b"", {}))
    assert remote.use_library(pid) == {"ok": True, "unchanged": True}
    remote_library.drop(pid)
    assert "review" not in {s.name for s in loader.list_skills(tmp_path)}


def test_a_library_with_a_path_out_of_its_skill_is_refused(fake):
    from openprogram.extensions.skills import remote_library
    bad = {"skills": [{"name": "x", "files": {"../../evil": base64.b64encode(b"x").decode()}}]}
    with pytest.raises(ValueError):
        remote_library.take("studio", "Studio", json.dumps(bad).encode())
    assert not remote_library.taken_dirs()


def _library(*skills):
    text = base64.b64encode(b"---\nname: x\ndescription: d\n---\nbody\n").decode()
    return {"skills": [{"name": name, "files": {"SKILL.md": text, **{rel: text for rel in files}}}
                       for name, files in skills]}


@pytest.mark.skipif(os.name != "nt", reason="a backslash and a colon are part of a name elsewhere")
def test_a_library_writes_nothing_outside_its_folder_on_windows(fake, tmp_path):
    from openprogram.extensions.skills import loader, remote_library
    remote_library.install()
    pid = add_studio(fake)
    outside = tmp_path / "outside"
    outside.mkdir()
    absolute, relative = str(outside / "x.md"), "..\\" * 6 + "outside\\x.md"
    out = [("absolute", [absolute]), ("relative", [relative]), ("drive", ["C:x.md"]), ("stream", ["notes/a.md:b"]),
           ("share", ["\\\\server.invalid\\share\\x.md"]),
           (str(outside / "skill"), []), ("..\\" * 6 + "outside\\skill", []), ("C:skill", [])]
    fake.on("GET", ADDRESS + remote.LIBRARY_PATH, (200, _library(("good", ["notes/a.md"]), *out), {}))
    result = remote.use_library(pid)
    assert result["added"] == ["good"] and result["left_out"] == sorted(name for name, _ in out)
    assert remote.library_note(pid).startswith("left out, this computer cannot store a name in them: ")
    assert not list(outside.iterdir())
    (_pid, folder), = remote_library.taken_dirs()
    assert sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()) == [
        "good/SKILL.md", "good/notes/a.md"]
    assert [s.name for s in loader.list_skills(tmp_path) if s.source != "builtin"] == ["good"]


@pytest.mark.skipif(os.name != "nt", reason="other systems keep a dot at the end of a name")
def test_a_name_with_a_dot_at_its_end_is_taken_in_as_windows_opens_it(fake, tmp_path):
    from openprogram.extensions.skills import loader, remote_library
    write_skill(loader.user_dir(), "mine")
    body = _library(("v1.", ["notes./a. "]), ("mine.", []), ("Tool", []), ("tool", []))
    result = remote_library.take("studio", "Studio", json.dumps(body).encode())
    assert result == {"added": ["Tool", "v1"], "kept": ["mine"], "left_out": ["tool"]}
    skill = loader.get_skill("v1", tmp_path)
    assert skill is not None and loader.skill_resource_tree(skill) == ["notes/a"]


def test_the_users_own_skills_are_shared_with_their_files(fake):
    from openprogram.extensions.skills import loader, remote_library
    folder = write_skill(loader.user_dir(), "group/tool")
    (folder / "run.sh").write_text("echo hi")
    shared = remote_library.shared()
    [skill] = shared["skills"]
    assert skill["name"] == "group/tool"
    assert base64.b64decode(skill["files"]["run.sh"]) == b"echo hi"


# Agents' picks

def test_an_agent_follows_the_remotes_pick_until_picked_here(fake, monkeypatch):
    from openprogram.models.gateway.agents import engine, remote_picks
    pid = add_studio(fake)
    sonnet, gpt = f"{pid}/anthropic/claude-sonnet-4-5", f"{pid}/openai-codex/gpt-5"
    picks = {"agents": {"codex": {"model": "anthropic/claude-sonnet-4-5"}}}
    fake.on("GET", ADDRESS + remote.AGENT_MODELS_PATH, lambda url, headers: (200, picks, {}))
    connected = {"codex": {"values": {"model": sonnet}}}
    from openprogram.models.gateway import stash
    monkeypatch.setattr(stash, "connected", lambda: connected)
    monkeypatch.setattr(remote_picks, "_served", lambda: {sonnet, gpt})
    moves = []

    def connect(agent_id, values, options=None):
        moves.append((agent_id, dict(values)))
        connected[agent_id] = {"values": dict(values)}
    monkeypatch.setattr(engine, "connect", connect)
    from openprogram.models.gateway.agents import lifecycle
    monkeypatch.setattr(lifecycle, "_follow_settings", lambda agent_id, values: None)

    remote_picks.follow()  # on the remote's pick: recorded
    assert not moves
    picks["agents"]["codex"]["model"] = "openai-codex/gpt-5"
    remote_picks.follow()  # the remote changed it: followed
    assert moves == [("codex", {"model": gpt})]
    connected["codex"] = {"values": {"model": "deepseek/deepseek-chat"}}
    picks["agents"]["codex"]["model"] = "anthropic/claude-sonnet-4-5"
    remote_picks.follow()  # picked here since: the user's own
    assert len(moves) == 1 and remote_picks.remote_key("codex", "model") not in remote_picks._load()


def test_the_agents_connected_here_are_told(fake, monkeypatch):
    from openprogram.models.gateway import stash
    from openprogram.models.gateway.agents import remote_picks
    monkeypatch.setattr(stash, "connected", lambda: {
        "codex": {"values": {"model": "anthropic/claude-sonnet-4-5"}},
        "nobody": {"values": {"model": "x/y"}},
    })
    assert remote_picks.shared_models() == {"codex": {"model": "anthropic/claude-sonnet-4-5"}}


def test_a_remotes_switch_connects_the_agents_it_has_connected(fake, monkeypatch):
    from openprogram.models.gateway import stash
    from openprogram.models.gateway.agents import engine, lifecycle, remote_picks
    from openprogram.models.gateway.agents import base
    pid = add_studio(fake)
    remote.set_options(pid, connect_agents=True)
    fake.on("GET", ADDRESS + remote.AGENT_MODELS_PATH,
            (200, {"agents": {"claude_code": {"model": "deepseek/deepseek-chat"}}}, {}))
    entries: dict = {}
    monkeypatch.setattr(stash, "entry", lambda agent_id: entries.get(agent_id))
    monkeypatch.setattr(stash, "connected", lambda: dict(entries))
    monkeypatch.setattr(base.Agent, "installed", lambda self: self.id == "claude_code")
    monkeypatch.setattr(remote_picks, "_served", lambda: {f"{pid}/deepseek/deepseek-chat"})
    monkeypatch.setattr(lifecycle, "_follow_settings", lambda agent_id, values: None)

    def connect(agent_id, values, options=None):
        entries[agent_id] = {"values": dict(values)}
    monkeypatch.setattr(engine, "connect", connect)
    remote_picks.follow()
    assert entries["claude_code"]["values"] == {"model": f"{pid}/deepseek/deepseek-chat"}
    # disconnected here by hand: never connected again
    entries.clear()
    remote_picks.follow()
    assert not entries and remote_picks._load()[remote_picks.auto_key("claude_code")] == "off"


# What this OpenProgram tells another

@pytest.fixture
def client(fake, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server.routes import gateway_remote
    from openprogram.models.gateway import conversion
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [
        {"id": "deepseek/deepseek-chat", "provider": "deepseek", "provider_label": "DeepSeek",
         "name": "DeepSeek Chat", "api": "openai-completions", "context_window": 128000, "max_tokens": 8192,
         "reasoning": True, "thinking_levels": ["low"], "input": ["text"],
         "price": {"input": 0.27, "output": 1.1, "cache_read": 0.07, "cache_write": 0}},
    ])
    app = FastAPI()
    gateway_remote.register(app)
    return TestClient(app)


def test_its_models_go_out_with_their_api_price_and_way(client):
    reply = client.get("/gateway/openprogram/models", headers={"Authorization": "Bearer opgw-x"})
    [row] = reply.json()["data"]
    assert row["api"] == "openai-completions" and row["price"]["input"] == 0.27
    assert row["via"] == [remote.self_id()] and row["label"] == "DeepSeek Chat · DeepSeek"
    again = client.get("/gateway/openprogram/models", headers={"If-None-Match": reply.headers["etag"]})
    assert again.status_code == 304


def test_an_agents_own_key_is_told_nothing(client):
    from openprogram.models.gateway.keys import token_for
    reply = client.get("/gateway/openprogram/quotas", headers={"Authorization": f"Bearer {token_for('codex')}"})
    assert reply.status_code == 403 and reply.json()["error"]["code"] == "gateway_key_held"


def test_its_kept_quota_is_told_without_asking_a_vendor(client, monkeypatch):
    from openprogram.models.usage.quota import QuotaLimit, QuotaReport, default_store
    report = QuotaReport("openrouter", "c1", [QuotaLimit("balance", "Balance", "usd", "endpoint", 1.0,
                                                         remaining=5.0)])
    monkeypatch.setattr(default_store, "reports", lambda provider=None: [report])
    [only] = client.get("/gateway/openprogram/quotas").json()["data"]
    assert only["provider"] == "openrouter" and only["via"] == [remote.self_id()]
    assert only["label"] == "OpenRouter"


def test_a_remotes_settings_are_read_and_set(client, fake):
    pid = add_studio(fake)
    fake.on("GET", ADDRESS + remote.QUOTAS_PATH, (200, {"data": []}, {}))
    fake.on("GET", ADDRESS + remote.MODELS_PATH, listed(SONNET))
    reply = client.put(f"/api/providers/{pid}/remote", json={"library": True, "addresses": [OTHER]})
    assert reply.status_code == 200 and reply.json()["library"] and reply.json()["addresses"] == [ADDRESS, OTHER]
    assert client.put(f"/api/providers/{pid}/remote", json={"library": "yes"}).status_code == 400
    assert client.get("/api/providers/nobody/remote").status_code == 404


# Kept in step

def test_the_keeper_reads_each_list_and_library_when_due(fake):
    from openprogram.extensions.skills import remote_library
    from openprogram.models.providers.catalog.enabled_models import ENABLED_MODELS
    remote_library.install()
    pid = add_studio(fake)
    remote.set_options(pid, library=True)
    fake.on("GET", ADDRESS + remote.MODELS_PATH, listed(SONNET))
    skill = {"name": "review", "files": {"SKILL.md": base64.b64encode(b"---\nname: review\n---\n").decode()}}
    fake.on("GET", ADDRESS + remote.LIBRARY_PATH, (200, {"skills": [skill]}, {"etag": '"t1"'}))
    remote.keep_once(now=1000.0)
    assert f"{pid}/anthropic/claude-sonnet-4-5" in ENABLED_MODELS
    assert [p for p, _ in remote_library.taken_dirs()] == [pid]
    asked = len(fake.calls)
    remote.keep_once(now=1001.0)  # nothing due yet
    assert len(fake.calls) == asked
    remote.set_options(pid, library=False)
    remote.keep_once(now=1002.0)  # its switch off: what was taken in goes
    assert not remote_library.taken_dirs()


# Following its list (magpie remote_follow.go, gateway/models_wait.go)

def test_a_tag_is_named_weak_or_strong():
    assert remote.tag_named('W/"a1"', '"a1"') and remote.tag_named('"x", "a1"', 'W/"a1"')
    assert remote.tag_named("*", '"a1"') and not remote.tag_named('"b2"', '"a1"')


def test_a_wait_at_its_list_answers_the_tag_it_has_now(fake):
    pid = add_studio(fake)
    pcfg = remote.remotes()[pid]
    fake.on("GET", ADDRESS + remote.MODELS_PATH, lambda url, h: (
        (304, b"", {"etag": '"t1"', "x-openprogram-list-wait": "50"}) if h.get("If-None-Match") == '"t1"'
        else (200, {"data": []}, {"etag": '"t1"', "x-openprogram-list-wait": "50"})))
    assert remote.wait_list(pid, pcfg, "") == '"t1"'
    assert fake.calls[-1][2][remote.LIST_WAIT_HEADER] == str(remote.LIST_WAIT_ASK)
    assert remote.wait_list(pid, pcfg, '"t1"') == '"t1"'
    # one from before the wait: a 304 at once that doesn't say it waited
    fake.on("GET", ADDRESS + remote.MODELS_PATH, (304, b"", {"etag": '"t1"'}))
    with pytest.raises(remote._NotWaited):
        remote.wait_list(pid, pcfg, '"t1"')
    fake.on("GET", ADDRESS + remote.MODELS_PATH, listed(SONNET))
    with pytest.raises(remote._NotWaited):  # no ETag: it doesn't wait either
        remote.wait_list(pid, pcfg, "")


def test_its_list_is_read_again_the_moment_it_changed_there(fake):
    import threading
    from openprogram.models.providers.catalog.enabled_models import ENABLED_MODELS
    pid = add_studio(fake)
    stop = threading.Event()
    waits = []

    def models(url, headers):
        if remote.LIST_WAIT_HEADER not in headers:  # the read itself
            return listed(SONNET, DEEPSEEK) if len(waits) > 1 else listed(SONNET)
        waits.append(headers.get("If-None-Match", ""))
        if len(waits) >= 3:
            stop.set()
        tag = '"t2"' if len(waits) > 1 else '"t1"'
        return 200, {"data": []}, {"etag": tag, "x-openprogram-list-wait": "50"}
    fake.on("GET", ADDRESS + remote.MODELS_PATH, models)
    remote.FOLLOW_GAP, gap = 0.0, remote.FOLLOW_GAP
    try:
        remote.follow_list(pid, stop)
    finally:
        remote.FOLLOW_GAP = gap
    assert waits[:2] == ["", '"t1"']
    assert remote.followed_reads[pid] == 2
    assert f"{pid}/deepseek/deepseek-chat" in ENABLED_MODELS


def test_each_remote_in_use_is_followed_and_left_when_it_goes(fake, monkeypatch):
    import threading
    started = []
    monkeypatch.setattr(remote, "follow_list", lambda pid, stop: (started.append(pid), stop.wait(5)))
    pid = add_studio(fake)
    remote.keep_followed()
    assert started == [pid] and remote.following(pid)
    _key, stop, _thread = remote._followers[pid]
    remote.set_options(pid, other=[OTHER])  # asked with another address now: started again
    remote.keep_followed()
    assert stop.is_set() and started == [pid, pid]
    remote.stop_following()
    assert not remote._followers and isinstance(stop, threading.Event)


def test_a_held_list_is_answered_once_it_changed(monkeypatch):
    import asyncio
    from openprogram.models.gateway import remote_share
    rows = {"data": [1]}
    monkeypatch.setattr(remote_share, "models", lambda: dict(rows))
    monkeypatch.setattr(remote_share, "OTHERS_EVERY", 0.05)
    monkeypatch.setattr(remote_share, "SETTLE", 0.0)
    tag = remote_share.etag(remote_share.dumps(rows))

    async def stays():
        return False

    status, _body, same = asyncio.run(remote_share.models_once_changed('W/' + tag, 0.3, stays))
    assert (status, same) == (304, tag)

    async def changes():
        async def later():
            await asyncio.sleep(0.1)
            rows["data"] = [1, 2]
            remote_share.list_changed()
        task = asyncio.ensure_future(later())
        found = await remote_share.models_once_changed(tag, 5.0, stays)
        await task
        return found
    status, body, now = asyncio.run(changes())
    assert status == 200 and now != tag and json.loads(body)["data"] == [1, 2]


def test_the_list_route_holds_a_wait_and_says_it_did(client, monkeypatch):
    first = client.get("/gateway/openprogram/models")
    assert "mcp_hub" in first.json()
    held = client.get("/gateway/openprogram/models", headers={
        remote.LIST_WAIT_HEADER: "1", "If-None-Match": first.headers["etag"]})
    assert held.status_code == 304 and held.headers[remote.LIST_WAIT_HEADER] == "1"
    fresh = client.get("/gateway/openprogram/models", headers={remote.LIST_WAIT_HEADER: "1"})
    assert fresh.status_code == 200 and fresh.headers[remote.LIST_WAIT_HEADER] == "1"


# Each request to the address that answers (magpie netproxy/failover.go)

def test_a_turn_goes_to_the_next_address_when_its_own_took_no_connection(fake):
    import asyncio
    import httpx
    from openprogram.models.listing.fetchers import fetch_models_remote
    from openprogram.models.providers.catalog import remote_port
    from openprogram.models.providers.catalog.enabled_models import ENABLED_MODELS
    from openprogram.models.providers.streaming.stream import stream_simple_with_provider
    from openprogram.models.providers.types import (AssistantMessage, Context, EventDone, EventStart,
                                                    SimpleStreamOptions, TextContent, Usage, UserMessage)
    pid = add_studio(fake)
    fake.on("GET", ADDRESS + remote.MODELS_PATH, listed(SONNET))
    fetch_models_remote(pid)
    assert remote.set_options(pid, other=[OTHER])["ok"]
    model = ENABLED_MODELS[f"{pid}/anthropic/claude-sonnet-4-5"]
    assert remote_port.bases(model) == [ADDRESS + "/gateway/anthropic", OTHER + "/gateway/anthropic"]

    class TwoWays:
        def __init__(self):
            self.asked = []

        async def stream_simple(self, model, context, options=None):
            self.asked.append(model.base_url)
            if model.base_url.startswith(ADDRESS):
                raise httpx.ConnectError("connection refused")
            message = AssistantMessage(content=[TextContent(text="hi")], api=model.api, provider=model.provider,
                                       model=model.id, stop_reason="stop", timestamp=0,
                                       usage=Usage(input=1, output=1, total_tokens=2))
            yield EventStart(partial=message)
            yield EventDone(reason="stop", message=message)

    async def turn(provider):
        context = Context(system_prompt="", messages=[UserMessage(role="user", content="hi", timestamp=0)])
        return [event async for event in stream_simple_with_provider(
            provider, model, context, SimpleStreamOptions(api_key="k"))]

    provider = TwoWays()
    events = asyncio.run(turn(provider))
    assert provider.asked == [ADDRESS + "/gateway/anthropic", OTHER + "/gateway/anthropic"]
    assert [e.type for e in events] == ["start", "done"]  # no retry shown: nothing reached anyone
    # the next turn goes first where this one was answered
    again = TwoWays()
    asyncio.run(turn(again))
    assert again.asked == [OTHER + "/gateway/anthropic"]


def test_only_a_connection_never_made_moves_a_request():
    import httpx
    from openprogram.models.providers.catalog.remote_port import never_connected
    assert never_connected(httpx.ConnectError("refused"))
    wrapped = RuntimeError("APIConnectionError")
    wrapped.__cause__ = httpx.ConnectTimeout("timed out")
    assert never_connected(wrapped)
    assert not never_connected(httpx.ReadTimeout("slow"))
    assert not never_connected(RuntimeError("500 from the remote"))


# Its MCP hub (magpie remote_hub.go, library/bridge_mcp.go)

def test_its_hub_is_given_a_server_once_switched_on_and_taken_out_when_off(fake):
    from openprogram.extensions.mcp import remote_hub
    from openprogram.extensions.mcp.config import HTTP, MCPServerConfig, load_configs, save_configs
    from openprogram.models.gateway.mcp import hub as mcp_hub
    remote.sync_hub = lambda wanted: remote_hub.sync(wanted, None)
    save_configs([MCPServerConfig(name="drawio", type=HTTP, url="https://draw.example/mcp")])
    pid = add_studio(fake)
    fake.on("GET", ADDRESS + remote.MODELS_PATH, lambda url, h: (200, {"data": [SONNET], "mcp_hub": True}, {}))
    from openprogram.models.listing.fetchers import fetch_models_remote
    fetch_models_remote(pid)
    assert [c.name for c in load_configs()] == ["drawio"]  # its switch is off
    assert remote.set_options(pid, mcp=True)["ok"]
    fetch_models_remote(pid)
    bridge = {c.name: c for c in load_configs()}[pid]
    assert bridge.url == ADDRESS + mcp_hub.path() and remote_hub.is_bridge(bridge)
    assert bridge.headers["Authorization"] == "Bearer opgw-studio-key"
    assert bridge.headers[mcp_hub.ROUTER_HEADER] == mcp_hub.self_id()
    assert remote.status(pid)["mcp_server"] == pid
    assert remote.hub_of(bridge.url) == pid and not remote.hub_of("http://elsewhere" + mcp_hub.path())
    assert remote.set_options(pid, mcp=False)["ok"]
    assert [c.name for c in load_configs()] == ["drawio"]


def test_a_remotes_hub_is_behind_this_hub_but_not_for_another_router(fake, monkeypatch):
    from openprogram.models.gateway.mcp import hub as mcp_hub, port as mcp_port
    pid = add_studio(fake)
    tool = {"name": "search", "inputSchema": {"type": "object"}}
    monkeypatch.setattr(mcp_port, "hub_servers", lambda: [
        {"name": pid, "url": ADDRESS + mcp_hub.path(), "title": "", "about": "", "timeout": 0, "tools": [tool]},
        {"name": "loop", "url": "http://127.0.0.1:1" + mcp_hub.path(), "title": "", "about": "", "timeout": 0,
         "tools": [tool]},
    ])
    assert [s["name"] for s in mcp_hub.servers()] == [pid, mcp_hub.MEMORY]
    assert [s["name"] for s in mcp_hub.servers(from_router=True)] == [mcp_hub.MEMORY]


def test_the_user_server_at_its_hub_is_the_one(fake):
    from openprogram.extensions.mcp import remote_hub
    from openprogram.extensions.mcp.config import HTTP, MCPServerConfig, load_configs, save_configs
    from openprogram.models.gateway.mcp import hub as mcp_hub
    save_configs([MCPServerConfig(name="mine", type=HTTP, url=ADDRESS + mcp_hub.path())])
    want = {"studio": {"name": "studio", "url": ADDRESS + mcp_hub.path(),
                       "headers": {"Authorization": "Bearer k", mcp_hub.ROUTER_HEADER: "me"}}}
    assert not any(remote_hub.plan(want).values())
    save_configs([MCPServerConfig(name="studio", type=HTTP, url="https://other.example/mcp")])
    assert [c.name for c in remote_hub.plan(want)["added"]] == ["studio-remote"]
    assert {c.name for c in load_configs()} == {"studio", "studio-remote"}
    assert remote_hub.plan({})["removed"] == ["studio-remote"]


# Cross-device local GPU model sharing: tagging, scopes, LAN-first routes, one-click connect

def test_remote_share_tags_local_vs_cloud_models(monkeypatch):
    from openprogram.models.gateway import remote_share
    monkeypatch.setattr(
        "openprogram.models.gateway.conversion.enabled_model_refs",
        lambda: [
            {"id": "ollama/qwen4:35b", "name": "Qwen4 35B", "api": "openai-completions", "context_window": 32768},
            {"id": "anthropic/claude-sonnet-4-6", "name": "Sonnet 4.6", "api": "anthropic-messages", "context_window": 200000},
        ],
    )
    rows = {row["id"]: row for row in remote_share.models()["data"]}
    assert rows["ollama/qwen4:35b"]["local"] is True
    assert rows["anthropic/claude-sonnet-4-6"]["local"] is False


def test_model_scope_local_smart_and_all_avoid_duplicates(fake):
    from openprogram.models.listing.fetchers import fetch_models_remote
    from openprogram.models.listing.toggle import toggle_model
    from openprogram.models.providers.settings.storage import _read_providers_cfg, _update_providers_cfg

    # This computer already has anthropic/claude-sonnet-4-6 enabled locally.
    def seed_local_cloud(cfg):
        cfg["anthropic"] = {
            "enabled": True,
            "models": [{"id": "claude-sonnet-4-6", "name": "Sonnet 4.6"}],
        }
    _update_providers_cfg(seed_local_cloud)

    local_gpu = {
        "id": "ollama/qwen4:35b", "name": "Qwen4 35B", "api": "openai-completions",
        "local": True, "context_window": 32768, "max_tokens": 8192, "reasoning": True,
        "input": ["text"], "via": ["studio-id"],
    }
    dup_cloud = {
        "id": "anthropic/claude-sonnet-4-6", "name": "Sonnet 4.6", "api": "anthropic-messages",
        "local": False, "context_window": 200000, "max_tokens": 8192, "input": ["text"], "via": ["studio-id"],
    }
    unique_cloud = {
        "id": "openai/gpt-5.4", "name": "GPT-5.4", "api": "openai-responses",
        "local": False, "context_window": 200000, "max_tokens": 8192, "input": ["text"], "via": ["studio-id"],
    }
    pid = add_studio(fake)
    fake.on("GET", ADDRESS + remote.MODELS_PATH, lambda u, h: (200, {"data": [local_gpu, dup_cloud, unique_cloud]}, {}))

    # Default ("all") brings in all three for backward compatibility.
    fetch_models_remote(pid)
    ids = lambda: {row["id"] for row in (_read_providers_cfg().get(pid, {}).get("models") or [])}
    assert ids() == {"ollama/qwen4:35b", "anthropic/claude-sonnet-4-6", "openai/gpt-5.4"}

    # Switching to "smart" drops the duplicate cloud model already enabled on this computer,
    # while keeping Studio's local GPU model and the cloud model this computer lacks.
    assert remote.set_options(pid, model_scope="smart")["ok"]
    fetch_models_remote(pid)
    assert ids() == {"ollama/qwen4:35b", "openai/gpt-5.4"}

    # Explicitly enabling the duplicate cloud model overrides smart deduplication across refreshes.
    toggle_model(pid, "anthropic/claude-sonnet-4-6", True)
    fetch_models_remote(pid)
    assert "anthropic/claude-sonnet-4-6" in ids()

    # Switching to "local" keeps ONLY Studio's local GPU model.
    assert remote.set_options(pid, model_scope="local")["ok"]
    fetch_models_remote(pid)
    assert ids() == {"ollama/qwen4:35b"}
    assert remote.status(pid)["model_scope"] == "local"

    # Invalid scope is rejected.
    assert not remote.set_options(pid, model_scope="bogus")["ok"]


def test_sort_routes_lan_first_and_live_paired_routes_merge():
    from openprogram.host.machines import save_machine
    ordered = remote.sort_routes_lan_first([
        "https://gpu-box.tail1234.ts.net",
        "http://100.88.1.5:18100",
        "http://192.168.1.50:18100",
        "http://studio.local:18100",
    ])
    assert ordered == [
        "http://192.168.1.50:18100",
        "http://studio.local:18100",
        "https://gpu-box.tail1234.ts.net",
        "http://100.88.1.5:18100",
    ]
    save_machine({
        "id": "gpu-box",
        "name": "GPU Box",
        "connection": {
            "kind": "openprogram",
            "url": "https://gpu-box.tail1234.ts.net",
            "routes": ["http://192.168.1.50:18100"],
            "token": "opd1.aaaaaaaaaaaaaaaa.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        },
    })
    merged = remote.addresses({
        "base_url": "http://192.168.1.40:18100/gateway/openai/v1",
        "machine_id": "gpu-box",
    })
    assert merged == [
        "http://192.168.1.40:18100",
        "http://192.168.1.50:18100",
        "https://gpu-box.tail1234.ts.net",
    ]


def test_connect_paired_machine_creates_lan_first_remote_provider(fake):
    from openprogram.host.machines import save_machine
    from openprogram.models.providers.settings.storage import _read_providers_cfg

    lan = "http://192.168.1.50:18100"
    ts = "https://gpu-box.tail1234.ts.net"
    token = "opd1.bbbbbbbbbbbbbbbb.bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    save_machine({
        "id": "gpu-box",
        "name": "GPU Box",
        "connection": {"kind": "openprogram", "url": ts, "routes": [lan], "token": token},
    })
    gpu_model = {
        "id": "ollama/qwen4:35b", "name": "Qwen4 35B", "api": "openai-completions",
        "local": True, "context_window": 32768, "max_tokens": 8192, "input": ["text"], "via": ["gpu-id"],
    }
    fake.on("GET", lan + remote.MODELS_PATH, lambda u, h: (200, {"data": [gpu_model]}, {}))

    listed = remote.paired_computers()
    assert len(listed) == 1
    assert listed[0]["machine_id"] == "gpu-box"
    assert listed[0]["address"] == lan
    assert listed[0]["provider_id"] is None

    res = remote.connect_paired_machine("gpu-box", scope="local")
    assert res["ok"] is True and res["created"] is True and res["model_scope"] == "local"
    assert res["fetched"] == 1
    pid = res["id"]
    pcfg = _read_providers_cfg()[pid]
    assert pcfg["base_url"] == lan + "/gateway/openai/v1"
    assert pcfg["addresses"] == [ts]
    assert pcfg["machine_id"] == "gpu-box"
    assert remote.key_of(pid) == token

    # Calling again is idempotent and does not duplicate the provider.
    again = remote.connect_paired_machine("gpu-box")
    assert again["ok"] is True and again["created"] is False and again["id"] == pid
    listed_after = remote.paired_computers()
    assert listed_after[0]["provider_id"] == pid and listed_after[0]["enabled"] is True


def test_remote_route_put_accepts_model_scope(fake):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server.routes import gateway_remote

    pid = add_studio(fake)
    local_gpu = {
        "id": "ollama/qwen4:35b", "name": "Qwen4 35B", "api": "openai-completions",
        "local": True, "context_window": 32768, "max_tokens": 8192, "input": ["text"], "via": ["studio-id"],
    }
    fake.on("GET", ADDRESS + remote.MODELS_PATH, lambda u, h: (200, {"data": [local_gpu, SONNET]}, {}))
    app = FastAPI()
    gateway_remote.register(app)
    client = TestClient(app)

    resp = client.put(f"/api/providers/{pid}/remote", json={"model_scope": "local"})
    assert resp.status_code == 200
    assert resp.json()["model_scope"] == "local"

    bad = client.put(f"/api/providers/{pid}/remote", json={"model_scope": "invalid"})
    assert bad.status_code == 400


def test_remote_share_exposes_sanitized_credentials_never_raw_secrets(monkeypatch):
    from openprogram.models.gateway import remote_share
    from openprogram.models.listing.manage import add_api_key

    secret = "sk-ant-super-secret-value-9f2a"
    add_api_key("anthropic", secret, label="Studio Team", validate=False)
    monkeypatch.setattr(
        "openprogram.models.gateway.conversion.enabled_model_refs",
        lambda: [
            {"id": "anthropic/claude-opus-4-6", "name": "Claude Opus 4.6", "api": "anthropic-messages", "context_window": 200000},
        ],
    )
    payload = remote_share.models()
    serialized = str(payload)
    assert secret not in serialized, "raw API key must never leave the remote gateway"
    row = payload["data"][0]
    assert row["credential_strategy"] == "in_order"
    assert len(row["credentials"]) >= 1
    first = next(c for c in row["credentials"] if c["label"] == "Studio Team")
    assert first["id"] and first["key_tail"].endswith("9f2a") and first["usable"] is True


def test_remote_credential_pin_roundtrip_and_gateway_hold(fake, monkeypatch):
    from types import SimpleNamespace
    from openprogram.models.auth import held_accounts, selection
    from openprogram.models.gateway import agent_accounts
    from openprogram.models.listing.manage import add_api_key

    # On computer A: add two Anthropic keys and verify agent_accounts.hold pins the requested one.
    r1 = add_api_key("anthropic", "sk-ant-key-one-1111", label="Key One", validate=False)
    r2 = add_api_key("anthropic", "sk-ant-key-two-2222", label="Key Two", validate=False)
    cid2 = r2["credential"]["id"]
    with agent_accounts.hold("remote", pin_provider="anthropic", pin_credential=cid2):
        _who, held_id = held_accounts.held("anthropic")
        assert held_id == cid2

    # On computer B: composite remote pin "studio/anthropic" persists in session metadata
    # and pinned_credential() resolves it for a model served through studio's gateway.
    pid = add_studio(fake)
    stored: dict[str, dict[str, str]] = {}
    monkeypatch.setattr(
        selection,
        "_write_session_map",
        lambda sid, key, prov, val: (stored.setdefault(sid, {}).__setitem__(prov, val) if val else stored.setdefault(sid, {}).pop(prov, None), True)[1],
    )
    monkeypatch.setattr(selection, "_session_meta", lambda sid: {selection.PIN_KEY: dict(stored.get(sid) or {})})

    assert selection.set_pin("s1", f"{pid}/anthropic", cid2) is True
    model = SimpleNamespace(provider=pid, id="anthropic/claude-opus-4-6", base_url=ADDRESS + "/gateway/anthropic")
    opts = SimpleNamespace(session_id="s1")
    assert remote.pinned_credential(model, opts) == cid2
    assert selection.set_pin("s1", f"{pid}/anthropic", None) is True
    assert remote.pinned_credential(model, opts) == ""
