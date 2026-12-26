"""``openprogram channels setup`` end-to-end wizard.

The wizard chains together account creation, channel-specific login,
agent binding, and (optionally) worker spawn. We test the
orchestration with the channel-specific login functions monkey-
patched, since the real flow needs a phone (WeChat), a BotFather
token (Telegram), etc.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from openprogram.host._platform.language import speaking
from openprogram.interfaces.cli.commands.background_processes import channels_setup as ch_setup


@pytest.fixture
def state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect ``get_state_dir`` so accounts/bindings persist under tmp."""
    monkeypatch.setattr("openprogram.state.paths.get_state_dir",
                        lambda: tmp_path)
    monkeypatch.setattr(ch_setup._worker, "current_worker_pid", lambda: None)
    monkeypatch.setattr(ch_setup._worker, "spawn_detached", lambda: pytest.fail("Unexpected worker launch"))
    return tmp_path


@pytest.fixture
def stub_agents(monkeypatch: pytest.MonkeyPatch):
    """Pretend there's a 'main' and a 'research' agent registered."""
    class _Spec:
        def __init__(self, _id: str) -> None:
            self.id = _id

    monkeypatch.setattr(
        "openprogram.runtime.agent_registry.manager.list_all",
        lambda: [_Spec("main"), _Spec("research")],
        raising=False,
    )


def _stub_prompts(monkeypatch: pytest.MonkeyPatch, *,
                  channel="wechat", account="default",
                  agent="main", routing_label=None,
                  start_worker=False):
    """Enter the account either in a text field or in the existing-account picker."""
    answers = iter((channel, account, agent))
    confirms = iter((start_worker,))

    def _choose_stub(prompt, choices, default=None):
        try:
            answer = next(answers)
        except StopIteration:
            if routing_label is None:
                return default
            matches = [choice for choice in choices if choice.startswith(routing_label)]
            assert len(matches) == 1, (routing_label, choices)
            return matches[0]
        for choice in choices:
            if choice in (answer, f"{answer} (existing)", f"{answer}（已有）"):
                return choice
        pytest.fail(f"Missing choice {answer!r} for {prompt!r}: {choices!r}")

    def _text_stub(prompt, default=""):
        return next(answers, default)

    def _confirm_stub(prompt, default=True):
        return next(confirms, default)

    monkeypatch.setattr(ch_setup, "_choose_one", _choose_stub)
    monkeypatch.setattr(ch_setup, "_text", _text_stub)
    monkeypatch.setattr(ch_setup, "_password", lambda prompt: "")
    monkeypatch.setattr(ch_setup, "_confirm", _confirm_stub)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("language, placeholder", [("en", "<code>"), ("zh", "<配对码>")])
def test_setup_wechat_full_flow(state_dir, stub_agents, language, placeholder,
                                 monkeypatch: pytest.MonkeyPatch,
                                 capsys: pytest.CaptureFixture[str]) -> None:
    """First-time wechat setup: no existing account, login fakes the
    QR scan, catch-all binding, don't start the worker."""
    _stub_prompts(monkeypatch,
                   channel="wechat", account="default",
                   agent="main", start_worker=False)

    # Stub the wechat login to skip the actual QR network call
    def _fake_login(account_id):
        from openprogram.interfaces.channels import accounts as a
        a.save_credentials("wechat", account_id, {
            "bot_token": "fake-token",
            "ilink_bot_id": "bot-1234",
            "baseurl": "https://x",
            "ilink_user_id": "user-1234",
        })
        return {"bot_token": "fake-token", "ilink_bot_id": "bot-1234"}
    monkeypatch.setattr("openprogram.interfaces.channels.implementations.wechat.login_account",
                        _fake_login)

    with speaking(language):
        rc = ch_setup.run()
    assert rc == 0

    # Account file landed
    from openprogram.interfaces.channels import accounts
    assert accounts.is_configured("wechat", "default")

    # Catch-all binding added
    from openprogram.interfaces.channels import bindings
    rules = bindings.list_all()
    assert len(rules) == 1
    assert rules[0]["agent_id"] == "main"
    assert rules[0]["match"] == {"channel": "wechat", "account_id": "default"}
    output = capsys.readouterr().out
    assert f"openprogram channels access approve wechat {placeholder}" in output
    assert "channels access policy" not in output


def test_setup_skips_login_when_already_configured(
    state_dir, stub_agents, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Re-running setup on an account that already has credentials
    should NOT prompt for QR again — just walk the user through
    routing + worker steps."""
    from openprogram.interfaces.channels import accounts
    accounts.create("wechat", "default")
    accounts.save_credentials("wechat", "default", {
        "bot_token": "preexisting", "ilink_bot_id": "bot-9",
    })

    _stub_prompts(monkeypatch, channel="wechat", account="default",
                   agent="main", start_worker=False)

    login_calls = []
    monkeypatch.setattr(
        "openprogram.interfaces.channels.implementations.wechat.login_account",
        lambda account_id: login_calls.append(account_id) or {"bot_token": "x"},
    )

    rc = ch_setup.run()
    assert rc == 0
    assert login_calls == [], "login should be skipped when configured"


def test_setup_telegram_token_path(state_dir, stub_agents,
                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """Telegram setup: paste a BotFather token instead of QR.
    No existing telegram account → wizard asks for an account name
    (_text, we accept the default), then for the bot token (_password)."""
    _stub_prompts(monkeypatch, channel="telegram", account="default",
                   agent="main", start_worker=False)
    monkeypatch.setattr(ch_setup, "_password",
                        lambda prompt: "1234:abcde-token")

    rc = ch_setup.run()
    assert rc == 0

    from openprogram.interfaces.channels import accounts
    creds = accounts.load_credentials("telegram", "default")
    assert creds["bot_token"] == "1234:abcde-token"


def test_setup_slack_stores_both_tokens(state_dir, stub_agents,
                                          monkeypatch: pytest.MonkeyPatch) -> None:
    """Slack setup must persist bot_token AND app_token — Socket Mode
    needs both, and accounts.is_configured refuses a bot-token-only
    account (the wizard used to store only bot_token, leaving the
    channel permanently unstartable)."""
    _stub_prompts(monkeypatch, channel="slack", account="default",
                   agent="main", start_worker=False)
    answers = iter(["xoxb-bot-token", "xapp-app-token"])
    monkeypatch.setattr(ch_setup, "_password", lambda prompt: next(answers))

    rc = ch_setup.run()
    assert rc == 0

    from openprogram.interfaces.channels import accounts
    creds = accounts.load_credentials("slack", "default")
    assert creds["bot_token"] == "xoxb-bot-token"
    assert creds["app_token"] == "xapp-app-token"
    assert accounts.is_configured("slack", "default")


def test_setup_slack_aborts_without_app_token(
    state_dir, stub_agents, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refusing the app-level token aborts the login instead of writing
    a half-configured account."""
    _stub_prompts(monkeypatch, channel="slack", account="default",
                   agent="main", start_worker=False)
    answers = iter(["xoxb-bot-token", ""])
    monkeypatch.setattr(ch_setup, "_password", lambda prompt: next(answers))

    rc = ch_setup.run()
    assert rc == 1

    from openprogram.interfaces.channels import accounts
    assert not accounts.is_configured("slack", "default")


def test_setup_aborts_when_no_agents(state_dir,
                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """If the user has no agents configured, the wizard should print
    a helpful message and exit non-zero rather than attempt to bind
    to a phantom agent."""
    monkeypatch.setattr("openprogram.runtime.agent_registry.manager.list_all",
                        lambda: [], raising=False)
    _stub_prompts(monkeypatch, channel="wechat", account="default",
                   agent=None)

    monkeypatch.setattr(
        "openprogram.interfaces.channels.implementations.wechat.login_account",
        lambda account_id: {"bot_token": "fake", "ilink_bot_id": "bot"},
    )

    rc = ch_setup.run()
    assert rc == 1


@pytest.mark.parametrize("language, skip", [("en", "Skip"), ("zh", "跳过")])
def test_setup_skip_binding_keeps_clean_state(
    state_dir, stub_agents, language, skip, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Choosing 'skip' on the routing prompt should still finish setup
    successfully and leave bindings empty so the user can /attach
    later from the TUI."""
    _stub_prompts(monkeypatch, channel="wechat", account="default",
                   agent="main", routing_label=skip,
                   start_worker=False)

    monkeypatch.setattr(
        "openprogram.interfaces.channels.implementations.wechat.login_account",
        lambda account_id: {"bot_token": "fake", "ilink_bot_id": "bot"},
    )

    with speaking(language):
        rc = ch_setup.run()
    assert rc == 0

    from openprogram.interfaces.channels import bindings
    assert bindings.list_all() == []


def test_setup_keyboard_interrupt_returns_aborted(
    state_dir, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ctrl-C anywhere in the wizard should land at the top-level
    handler and exit cleanly with code 1."""
    def _raises(*a, **kw):
        raise KeyboardInterrupt()
    monkeypatch.setattr(ch_setup, "_choose_one", _raises)

    rc = ch_setup.run()
    assert rc == 1
