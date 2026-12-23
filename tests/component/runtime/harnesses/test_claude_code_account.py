"""How Claude Code is signed in comes from its own ``initialize`` answer: no keychain, one
process per answer, and a sign-in of its own is never overridden by a Model Services key."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.runtime.harnesses import models
from openprogram.runtime.harnesses.claude_code import account, client
from tests.component.runtime.harnesses.fake_program import install

FAKE = Path(__file__).with_name("fake_claude_code.py")
KEY = {"ANTHROPIC_API_KEY": "key-of-model-services"}
NONE = {"tokenSource": "none", "apiProvider": "firstParty"}
#: A claude.ai login: Claude Code names no token source for one.
LOGIN = {"email": "a@example.com", "organization": "Example", "subscriptionType": "Claude Max", "apiProvider": "firstParty"}


@pytest.fixture
def claude(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    binary = install(tmp_path / "claude", FAKE)
    log, accounts = tmp_path / "claude.log", tmp_path / "accounts.json"
    monkeypatch.setenv("OPENPROGRAM_CLAUDE_BINARY", str(binary))
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("FAKE_CLAUDE_ACCOUNT", str(accounts))
    monkeypatch.setattr(client, "settings_key", lambda: KEY["ANTHROPIC_API_KEY"])
    monkeypatch.setattr(client, "binary_version", lambda _binary: "2.1.0")
    models.forget()

    def asked(config=None):
        rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return len([row for row in rows if "argv" in row and row["config"] == config])

    def reports(said, config=""):
        now = json.loads(accounts.read_text()) if accounts.exists() else {}
        accounts.write_text(json.dumps({**now, config: said}))

    def signs_in(folder=None, who="a"):
        """What ``claude auth login`` leaves in the folder's files, the credential aside."""
        path = Path(folder) / ".claude.json" if folder else home / ".claude.json"
        path.write_text(json.dumps({"oauthAccount": {"accountUuid": who} if who else None}))

    yield SimpleNamespace(asked=asked, reports=reports, signs_in=signs_in, home=home, tmp=tmp_path)
    models.forget()


@pytest.mark.parametrize("said, own", [
    (NONE, False), ({}, False), (LOGIN, True), ({"subscriptionType": "Claude API"}, True),
    ({"tokenSource": "CLAUDE_CODE_OAUTH_TOKEN"}, True), ({"tokenSource": "none", "apiKeySource": "apiKeyHelper"}, True),
    ({"tokenSource": "none", "apiProvider": "bedrock"}, True),
])
def test_what_counts_as_a_sign_in_of_its_own(claude, said, own):
    assert account.says_own({"account": said}) is own


def test_a_claude_code_that_reports_no_account_is_taken_at_its_files_word(claude):
    assert account.says_own({"models": []}) is False
    claude.signs_in()
    assert account.says_own({"models": []}) is True


def test_turns_and_status_requests_share_one_process(claude):
    for _ in range(20):
        assert account.key_env() == KEY
        assert models.read_harness("claude-code")["usesSettingsKey"] is True
    assert claude.asked() == 1


def test_a_status_request_costs_no_process_and_little_cpu(claude):
    # The person's .claude.json holds every project and can be large: it is parsed once per change.
    (claude.home / ".claude.json").write_text(json.dumps({"projects": {str(n): "x" * 200 for n in range(20000)}}))
    models.read_harness("claude-code")
    began = time.process_time()
    for _ in range(200):
        models.read_harness("claude-code")
    assert time.process_time() - began < 0.5
    assert claude.asked() == 1


def test_a_login_in_a_terminal_takes_the_key_away_at_the_next_turn(claude):
    assert account.key_env() == KEY
    claude.reports(LOGIN)
    claude.signs_in()
    assert account.key_env() is None
    entry = models.read_harness("claude-code")
    assert (entry["signedIn"], entry["usesSettingsKey"]) == (True, False)
    claude.reports(NONE)
    claude.signs_in(who=None)
    assert account.key_env() == KEY
    assert claude.asked() == 3  # one answer per change


def test_a_settings_file_that_names_another_key_is_asked_about(claude):
    assert account.key_env() == KEY
    claude.reports({"tokenSource": "none", "apiKeySource": "apiKeyHelper"})
    (claude.home / ".claude" / "settings.json").write_text(json.dumps({"apiKeyHelper": "print-key"}))
    assert account.key_env() is None
    # Another setting is none of its business.
    (claude.home / ".claude" / "settings.json").write_text(json.dumps({"apiKeyHelper": "print-key", "model": "opus"}))
    assert account.key_env() is None
    assert claude.asked() == 2


def test_each_config_folder_has_its_own_answer(claude):
    work = claude.tmp / "work"
    work.mkdir()
    claude.reports(LOGIN, str(work))
    for _ in range(5):
        assert account.key_env() == KEY
        assert account.key_env(str(work)) is None
    assert (claude.asked(), claude.asked(str(work))) == (1, 1)


def test_an_old_none_is_asked_about_before_the_key_is_handed_over(claude, monkeypatch):
    """A sign-in no file tells of (a managed settings file) is seen when the answer is old."""
    assert account.key_env() == KEY
    claude.reports(LOGIN)
    assert account.key_env() == KEY
    now = time.monotonic
    monkeypatch.setattr(account.time, "monotonic", lambda: now() + account.NONE_SECONDS + 1)
    assert account.key_env() is None


def test_an_unknown_sign_in_hands_nothing_over_and_is_not_asked_every_turn(claude, monkeypatch):
    asked = []

    def silent(_binary, _config_dir=None):
        asked.append(1)
        raise client.ClaudeError("Claude Code did not answer")
    monkeypatch.setattr(client, "read_listing", silent)
    for _ in range(5):
        assert account.key_env() is None
        assert models.read_harness("claude-code")["signedIn"] is False
    assert len(asked) == 1


def test_a_claude_code_that_does_not_answer_once_leaves_its_last_word_standing(claude, monkeypatch):
    """A person without a sign-in keeps the key, and one with it stays signed in, through a reading that failed."""
    work = claude.tmp / "work"
    work.mkdir()
    claude.reports(LOGIN, str(work))
    assert account.key_env() == KEY and account.own(str(work)) is True
    asked = []

    def silent(_binary, _config_dir=None):
        asked.append(1)
        raise client.ClaudeError("Claude Code did not answer")
    monkeypatch.setattr(client, "read_listing", silent)
    now = time.monotonic
    monkeypatch.setattr(account.time, "monotonic", lambda: now() + account.NONE_SECONDS + 1)
    for _ in range(5):
        assert account.key_env() == KEY
    assert len(asked) == 1  # asked again only after RETRY_SECONDS
    account.read(str(work))
    assert account.own(str(work)) is True
    # Its files naming another account, or a turn refused, end the last word.
    claude.signs_in()
    assert account.key_env() is None
    account.expire(str(work))
    assert account.own(str(work)) is None


@pytest.mark.parametrize("settings", [{"apiKeyHelper": "print-key"}, {"env": {"ANTHROPIC_AUTH_TOKEN": "t"}}])
def test_a_project_that_signs_claude_code_in_gets_no_key(claude, settings):
    project, other = claude.tmp / "project", claude.tmp / "other"
    for folder, said in ((project, settings), (other, {"model": "opus", "env": {"DEBUG": "1"}})):
        (folder / ".claude").mkdir(parents=True)
        (folder / ".claude" / "settings.local.json").write_text(json.dumps(said))
    assert account.key_env(None, str(project)) is None
    assert account.key_env(None, str(other)) == account.key_env() == KEY
    assert claude.asked() == 1


def test_a_file_caught_while_it_is_written_is_no_other_account(claude):
    claude.signs_in()
    claude.reports(LOGIN)
    assert account.key_env() is None
    (claude.home / ".claude.json").write_text('{"oauthAcc')
    assert account.key_env() is None
    assert claude.asked() == 1


def test_a_failed_sign_in_is_asked_about_once_and_the_next_turn_waits_for_it(claude):
    claude.reports(LOGIN)
    assert account.key_env() is None
    claude.reports(NONE)  # its login was withdrawn; no file changed
    assert account.key_env() is None
    account.read_again()
    assert account.key_env() == KEY
    assert claude.asked() == 2


def test_nothing_is_asked_with_no_key_to_hand_over(claude, monkeypatch):
    monkeypatch.setattr(client, "settings_key", lambda: None)
    assert account.key_env() is None
    assert claude.asked() == 0


def test_callers_at_once_share_one_answer(claude):
    work = claude.tmp / "work"
    work.mkdir()
    found = []
    threads = [threading.Thread(target=lambda: found.append(account.key_env(str(work)))) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert found == [KEY] * 8 and claude.asked(str(work)) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="a stand-in for macOS needs POSIX process groups")
def test_macos_keychain_program_is_never_run(claude, monkeypatch):
    ran = []
    popen = subprocess.Popen

    def watched(argv, *args, **kwargs):
        ran.append(Path(argv[0] if isinstance(argv, (list, tuple)) else argv).name)
        return popen(argv, *args, **kwargs)
    monkeypatch.setattr(subprocess, "Popen", watched)
    monkeypatch.setattr(sys, "platform", "darwin")
    account.key_env()
    models.read_harness("claude-code", refresh=True)
    assert ran and "security" not in ran
