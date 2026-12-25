"""What request redaction keeps: the user's own entries, what the model may
see, and what was hidden where. No file holds a value but the encrypted ones
kept for sealed reasoning and the entries the user typed in."""
from __future__ import annotations

import pytest

from openprogram.state.facts import execution as facts
from openprogram.state.secrets import choices, hidden
from openprogram.state.secrets.removal import remove_secret_values, remove_secrets

VALUE = "kX83hHs73hsQz"


@pytest.fixture(autouse=True)
def profile(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    for name, empty in (("_state", None), ("_compiled", None), ("_key", None)):
        monkeypatch.setattr(choices, name, empty)
    monkeypatch.setattr(hidden, "_swept", None)
    for held in (hidden._private, hidden._once, hidden._missed):
        held.clear()
    yield tmp_path
    hidden.flush()
    for held in (hidden._private, hidden._once, hidden._missed):
        held.clear()


def _found(value: str = VALUE, name: str = "DB_PASSWORD") -> dict:
    digest = choices.digest(value)
    return {f"[[SECRET_{digest[:8]}]]": {"value": value, "digest": digest, "kind": "password", "name": name,
                                         "place": "tool_result"}}


def _bytes(folder) -> bytes:
    return b"".join(path.read_bytes() for path in folder.rglob("*") if path.is_file())


def test_an_entry_of_ones_own_is_found_and_never_shown() -> None:
    entry = choices.add_own("Moon", "value", "the moon is blue")
    assert entry["length"] == 16 and "the moon" not in str(choices.own())
    pattern = choices.add_own("Acme", "pattern", "acme_live_*")
    assert choices.own_values("say the moon is blue to acme_live_9x, not to xacme_live_9x") == [
        ("the moon is blue", "Moon"), ("acme_live_9x", "Acme")]
    assert choices.add_own("Moon again", "value", "the moon is blue")["id"] == entry["id"]
    # Exports, imports and diagnostics leave it out as well.
    assert "moon is" not in remove_secrets("say the moon is blue") + remove_secret_values("say the moon is blue")
    assert choices.remove_own(entry["id"]) and not choices.remove_own(entry["id"])
    assert choices.own_values("say the moon is blue") == []
    assert [row["id"] for row in choices.own()] == [pattern["id"]]


@pytest.mark.parametrize(("kind", "text", "code"), [
    ("value", "12345", "too_short"), ("value", "x" * 9000, "too_long"), ("pattern", "*", "too_wide"),
    ("pattern", "ab*", "too_wide"), ("pattern", "abc *", "pattern"), ("pattern", "abc*d*e*f", "pattern"), ("regex", "abcdef", "kind"),
])
def test_an_entry_that_would_match_ordinary_text_is_refused(kind, text, code) -> None:
    with pytest.raises(choices.NotAccepted) as refused:
        choices.add_own("x", kind, text)
    assert refused.value.code == code


def test_a_name_must_not_hold_the_value() -> None:
    with pytest.raises(choices.NotAccepted):
        choices.add_own("my hunter22 password", "value", "hunter22")


def test_a_pattern_reads_a_long_text_quickly() -> None:
    import time

    choices.add_own("wide", "pattern", "aaa*b*c")
    started = time.monotonic()
    choices.own_values("a" * 200_000)
    assert time.monotonic() - started < 5


def test_an_allowed_value_is_kept_as_a_digest(profile) -> None:
    digest = choices.digest(VALUE)
    entry = choices.allow(digest, kind="password", project_id="p1", project_name="Shop")
    assert choices.allowed_digests(lambda: "p1") == {digest} and not choices.allowed_digests(lambda: "p2")
    choices.allow(digest, kind="password")
    assert choices.allowed_digests(lambda: "p2") == {digest}
    assert [row["scope"] for row in choices.allowed()] == ["always"], "it covers the project's entry"
    assert not choices.revoke(entry["id"]) and choices.revoke(choices.allowed()[0]["id"])
    assert not choices.allowed_digests(lambda: "p1")
    assert VALUE.encode() not in _bytes(profile)


def test_what_was_hidden_is_listed_without_the_value(profile, caplog) -> None:
    for _ in range(2):
        hidden.note("chat", _found())
    hidden.note("chat", _found("other-Value-99x", "TOKEN"))
    hidden.flush()
    rows = hidden.session_rows("chat")
    assert {(row["name"], row["requests"], row["place"]) for row in rows} == {
        ("DB_PASSWORD", 2, "tool_result"), ("TOKEN", 1, "tool_result")}
    summary = hidden.summary()
    assert (summary["requests"], summary["values"], summary["kinds"], summary["kept"]) == (3, 3, {"password": 3}, 0)
    assert not [record for record in caplog.records if record.levelname == "WARNING"]
    assert VALUE.encode() not in _bytes(profile) and b"other-Value" not in _bytes(profile)
    hidden.forget_session("chat")
    hidden.flush()
    assert hidden.session_rows("chat") == [] and hidden.summary()["values"] == 3


def test_sealed_reasoning_gets_its_value_back_after_a_restart(profile) -> None:
    (placeholder,) = _found()
    hidden.note("chat", _found(), keep=True)
    hidden.flush()
    assert hidden.kept(placeholder) == VALUE and hidden.kept("[[SECRET_00000000]]") is None
    assert VALUE.encode() not in _bytes(profile), "it is kept encrypted"
    hidden.forget_session("chat")
    hidden.flush()
    assert hidden.kept(placeholder) is None


def test_a_kept_value_is_given_only_to_whom_it_was_hidden_for(profile) -> None:
    (placeholder,), (other,) = _found(), _found("other-Value9k2")
    hidden.note("chat", _found(), keep=True)
    hidden.note(f"{hidden.AGENT}codex", _found("other-Value9k2"), keep=True)
    hidden.flush()
    assert hidden.kept(placeholder) == VALUE and hidden.kept(placeholder, "codex") is None
    assert hidden.kept(other, "codex") == "other-Value9k2"
    assert hidden.kept(other) is None and hidden.kept(other, "pi") is None


def test_the_requests_of_every_conversation_are_counted(profile) -> None:
    for session, times in (("a", 5), ("b", 3)):
        for _ in range(times):
            hidden.note(session, _found())
    hidden.flush()
    (row,) = hidden.recent()
    assert (row["requests"], row["sessions"], row["name"]) == (8, 2, "DB_PASSWORD")
    assert row.keys() == hidden.session_rows("a")[0].keys() | {"sessions"}


def test_two_conversations_keep_the_same_value_each_for_itself(profile) -> None:
    (placeholder,) = _found()
    for session in ("one", "two"):
        hidden.note(session, _found(), keep=True)
    hidden.flush()
    assert hidden.summary()["kept"] == 1 and hidden.summary()["different"] == 1
    hidden.forget_session("one")
    hidden.flush()
    assert hidden.kept_values("two") == {placeholder: VALUE}
    assert hidden.forget_kept() == 1 and hidden.kept_values("two") == {}


def test_a_conversation_that_goes_on_keeps_what_only_its_sealed_text_names(profile, monkeypatch) -> None:
    import time as clock

    hidden.note("chat", _found(), keep=True)
    hidden.flush()
    now = clock.time()
    monkeypatch.setattr(hidden.time, "time", lambda: now + 20 * 86400)
    hidden.still_used("chat")
    hidden.flush()
    monkeypatch.setattr(hidden.time, "time", lambda: now + 40 * 86400)
    monkeypatch.setattr(hidden, "_swept", None)
    hidden.still_used("chat")
    hidden.flush()
    assert len(hidden.kept_values("chat")) == 1


def test_a_damaged_file_is_said_and_costs_no_request(profile, capsys) -> None:
    from types import SimpleNamespace

    from openprogram.interfaces.cli.commands.maintenance.redaction import cmd_redaction
    from openprogram.operations import request_redaction

    for path in (profile / "secrets" / "request-redaction.sqlite", profile / "run-state" / "hidden-secrets.sqlite"):
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"no database" * 500)
    assert choices.own_values("some text") == [] and "not a database" in request_redaction.overview()["problem"]
    with pytest.raises(choices.NotStored):
        choices.add_own("x", "value", "abcdefgh")
    assert cmd_redaction(SimpleNamespace(redaction_verb="status")) == 0
    assert "have no effect" in capsys.readouterr().out
    assert cmd_redaction(SimpleNamespace(redaction_verb="add", name="x", pattern="acme_*", json=False)) == 1
    hidden.note("chat", _found())  # what only records starts a new file
    hidden.flush()
    assert hidden.summary()["values"] == 1 and (profile / "run-state" / "hidden-secrets.damaged").exists()


def test_an_entry_that_cannot_be_decrypted_is_named_and_the_others_still_hide(profile, monkeypatch) -> None:
    from openprogram.state.secrets import envelope

    monkeypatch.setattr(envelope, "encrypt_secrets_enabled", lambda: True)
    monkeypatch.setattr(envelope, "encrypt_bytes", lambda *_, **__: {envelope.ENVELOPE_MARKER: True, "kid": "gone",
                                                                     "alg": "x", "nonce": "", "ct": "", "tag": ""})
    choices.add_own("Lost", "value", "abcdefgh")
    monkeypatch.setattr(envelope, "encrypt_secrets_enabled", lambda: False)
    choices.add_own("Moon", "value", "the moon is blue")
    assert [(row["name"], row["unreadable"]) for row in choices.own()] == [("Lost", True), ("Moon", False)]
    assert choices.own_values("the moon is blue") == [("the moon is blue", "Moon")] and not choices.problem()


def test_an_entry_is_found_as_json_holds_it() -> None:
    import json

    choices.add_own("Moon", "value", 'the "moon"')
    assert [value for value, _ in choices.own_values(json.dumps({"p": 'the "moon"'}))] == ['the \\"moon\\"']


def test_a_private_conversation_leaves_only_its_count(profile) -> None:
    hidden.note("secret-chat", _found(), private=True, keep=True)
    hidden.flush()
    assert len(hidden.session_rows("secret-chat")) == 1
    assert hidden.summary()["values"] == 1 and hidden.summary()["kept"] == 0
    assert b"secret-chat" not in _bytes(profile)
    hidden.forget_session("secret-chat")
    assert hidden.session_rows("secret-chat") == []


def test_once_lasts_for_one_turn(monkeypatch) -> None:
    running = [True]
    monkeypatch.setitem(facts._providers, "turn_running", lambda session: running[0])
    hidden.allow_once("chat", "d1")
    assert hidden.once_digests("chat", "") == frozenset(), "a title's request takes nothing"
    assert hidden.once_digests("chat", "turn-1") == {"d1"} == hidden.once_digests("chat", "turn-1")
    assert hidden.once_of("chat") == {"d1"}
    running[0] = False
    assert hidden.once_of("chat") == frozenset()
    hidden.allow_once("chat", "d2")
    hidden.once_digests("chat", "turn-2")
    assert hidden.once_digests("chat", "turn-3") == frozenset()


def test_the_command_line_and_the_app_see_the_same(profile, monkeypatch, capsys, tmp_path) -> None:
    from openprogram.operations import request_redaction

    hidden.note("chat", _found())
    hidden.flush()
    (row,) = request_redaction.conversation("chat")["secrets"]
    assert row["label"] == "Password" and "digest" not in row and row["allowed"] == ""
    request_redaction.allow(row["id"], "always", session_id="chat")
    assert request_redaction.conversation("chat")["secrets"][0]["allowed"] == "always"
    assert request_redaction.overview()["recent"] == []
    request_redaction.hide_again(row["id"], "chat")
    assert request_redaction.conversation("chat")["secrets"][0]["allowed"] == ""
    with pytest.raises(request_redaction.NotFound):
        request_redaction.allow("ffffffff", "always", session_id="chat")
    with pytest.raises(request_redaction.NotAccepted):
        request_redaction.allow(row["id"], "project", session_id="chat")

    from openprogram.interfaces.cli.commands.maintenance.redaction import cmd_redaction
    from openprogram.interfaces.cli.parser import build_parser

    parser = build_parser()

    def run(*words: str) -> tuple[int, str]:
        code = cmd_redaction(parser.parse_args(["redaction", *words]))
        out = capsys.readouterr()
        return code, out.out + out.err

    assert "DB_PASSWORD" in run()[1] and "DB_PASSWORD" in run("status", "--session", "chat")[1]
    code, said = run("allow", row["id"])
    assert code == 0 and "every conversation" in said
    entry = choices.allowed()[0]["id"]
    assert run("revoke", entry)[0] == 0 and run("revoke", entry)[0] == 1
    assert run("add", "Acme", "--pattern", "acme_*")[0] == 0
    file = tmp_path / "x.env"
    file.write_text(f"# x\nDB_PASSWORD={VALUE}\nacme_1234\n", encoding="utf-8")
    code, said = run("check", str(file))
    assert code == 0 and "Acme" in said and VALUE not in said
    assert run("check", str(tmp_path / "none"))[0] == 1
    assert "Removed 0" in run("forget")[1]
