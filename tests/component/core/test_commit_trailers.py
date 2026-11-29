from __future__ import annotations

import pytest

from openprogram.runtime.commands.commit_message import apply_trailers
from openprogram.state.co_author import co_author_trailer


# co_author_trailer


def test_trailer_format_is_exact():
    assert co_author_trailer(enabled=True) == (
        "Co-Authored-By: OpenProgram <noreply@openprogram.dev>"
    )


def test_toggle_off_returns_none_and_leaves_message_untouched():
    assert co_author_trailer(enabled=False) is None
    assert apply_trailers("Fix the thing", co_author=None) == "Fix the thing"


def test_toggle_reads_git_co_author_config(monkeypatch: pytest.MonkeyPatch):
    from openprogram.state import config as user_config

    monkeypatch.setattr(user_config, "read_config", lambda: {"git": {"co_author": False}})
    assert co_author_trailer() is None
    monkeypatch.setattr(user_config, "read_config", lambda: {})
    assert co_author_trailer() is not None


# apply_trailers


TRAILER = "Co-Authored-By: OpenProgram <noreply@openprogram.dev>"


def test_blank_line_inserted_before_trailer_when_body_is_prose():
    out = apply_trailers("Add thing\n\nBecause reasons.", co_author=TRAILER)
    assert out == "Add thing\n\nBecause reasons.\n\n" + TRAILER


def test_no_blank_line_when_message_already_ends_in_a_trailer_block():
    msg = "Add thing\n\nBecause reasons.\n\nSigned-off-by: Ada <ada@example.com>"
    out = apply_trailers(msg, co_author=TRAILER)
    assert out == msg + "\n" + TRAILER


def test_apply_trailers_is_idempotent():
    once = apply_trailers("Add thing", co_author=TRAILER)
    assert apply_trailers(once, co_author=TRAILER) == once


def test_trailing_whitespace_is_normalised():
    out = apply_trailers("Add thing\n\n\n   \n", co_author=TRAILER)
    assert out == "Add thing\n\n" + TRAILER


def test_subject_only_message_gets_a_blank_line():
    assert apply_trailers("Add thing", co_author=TRAILER) == "Add thing\n\n" + TRAILER


def test_empty_message_becomes_the_trailer_alone():
    assert apply_trailers("", co_author=TRAILER) == TRAILER


# the environment block


def test_environment_block_asks_for_the_trailer_in_a_repository(monkeypatch, tmp_path):
    from openprogram.runtime.context.prompt_assembly import components
    from openprogram.state import config as user_config

    monkeypatch.setattr(components, "_git_root", lambda cwd: str(tmp_path))
    monkeypatch.setattr(user_config, "read_config", lambda: {})
    assert f"`{TRAILER}`" in components.environment_block()
    monkeypatch.setattr(user_config, "read_config", lambda: {"git": {"co_author": False}})
    assert "Co-Authored-By" not in components.environment_block()
