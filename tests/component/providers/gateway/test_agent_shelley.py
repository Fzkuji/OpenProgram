"""Shelley's own models in its model field and the read-back of its default
profile, after yetone/magpie ``internal/agent/shelley_test.go`` (MIT License).
The fake Shelley and its fixtures are the ones ``test_agents_running_apps_2``
serves."""
from __future__ import annotations

from .test_agents_running_apps_2 import shelley, short_dir, state  # noqa: F401 - fixtures


def test_shelley_lists_its_own_ready_models(shelley) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.agents import shelley as module
    shelley.ready.add("gpt-5-own")
    engine.connect("shelley", {"model": "deepseek/deepseek-chat"})
    shelley.ready.add("custom-1")  # OpenProgram's own: not listed again
    assert sorted(module.own_options()) == [("claude-sonnet", "claude-sonnet"), ("gpt-5-own", "gpt-5-own")]
    field = next(f for f in engine.status("shelley")["fields"] if f["key"] == "model")
    assert field["withCatalog"] is True and {o["value"] for o in field["options"]} == {"claude-sonnet", "gpt-5-own"}


def test_shelley_own_pick_takes_openprogram_out(shelley) -> None:  # noqa: F811
    from openprogram.models.gateway import stash
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.agents import shelley as module
    shelley.ready.add("gpt-5-own")
    engine.connect("shelley", {"model": "deepseek/deepseek-chat"})
    assert shelley.profiles[0]["thinking_level"] == ""  # a model that doesn't reason
    assert module.pick_own("deepseek/deepseek-chat") is False  # one of OpenProgram's: wired as usual
    assert module.pick_own("gpt-5-own") is True
    # the profile on the pick, its thinking level as it was; OpenProgram's models out
    assert shelley.profiles[0]["model"] == "gpt-5-own" and shelley.profiles[0]["thinking_level"] == ""
    assert [m["model_id"] for m in shelley.custom] == ["by-hand"]
    assert stash.entry("shelley") is None


def test_shelley_own_pick_while_off(shelley) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import shelley as module
    shelley.ready.add("gpt-5-own")
    assert module.pick_own("gpt-5-own") is True
    assert shelley.profiles[0]["model"] == "gpt-5-own" and shelley.profiles[0]["thinking_level"] == "high"
    assert module.pick_own("not-ready") is False


def test_shelley_reads_back_its_default_and_notices_only_on_openprogram(shelley) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.agents import shelley as module
    engine.connect("shelley", {"model": "openai/gpt-5"})
    assert module.read_back() == {"model": "openai/gpt-5"}
    assert engine.status("shelley")["notice"].startswith("New Shelley conversations")

    shelley.profiles[0]["model"] = "claude-sonnet"  # picked in Shelley
    assert module.read_back() == {"model": "claude-sonnet"}
    assert engine.status("shelley")["notice"] == ""


def test_shelley_notice_stands_while_it_is_down(shelley, monkeypatch, short_dir) -> None:  # noqa: F811
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.agents import shelley as module
    engine.connect("shelley", {"model": "openai/gpt-5"})
    monkeypatch.setenv("SHELLEY_SOCKET", str(short_dir / "gone.sock"))
    assert module.read_back() == {}
    assert engine.status("shelley")["notice"].startswith("New Shelley conversations")
