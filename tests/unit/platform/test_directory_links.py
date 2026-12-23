"""One name for a folder kept elsewhere, also where a symbolic link needs a privilege."""
from __future__ import annotations

import os
from contextlib import contextmanager

import pytest

from openprogram.host._platform import filesystem


@pytest.fixture(params=["as this account may", "no privilege"])
def linking(request, monkeypatch):
    if request.param == "no privilege":
        if os.name != "nt":
            pytest.skip("only Windows asks for a privilege")

        def refuse(*_args, **_kwargs):
            raise OSError(22, "A required privilege is not held by the client", None, 1314)

        monkeypatch.setattr(os, "symlink", refuse)


@contextmanager
def without_a_privilege():
    """tests/conftest.py skips a test that calls ``Path.symlink_to`` without the privilege; here that is the failure."""
    try:
        yield
    except (OSError, pytest.skip.Exception) as exc:
        pytest.fail(f"asked for a privilege: {exc}")


def test_a_linked_folder_is_recognised_and_removed_without_its_contents(linking, tmp_path):
    folder, link = tmp_path / "a folder", tmp_path / "link"
    folder.mkdir()
    (folder / "file").write_text("kept", encoding="utf-8")
    filesystem.link_directory(folder, link)
    assert (link / "file").read_text(encoding="utf-8") == "kept"
    assert filesystem.is_directory_link(link) and not filesystem.is_directory_link(folder)
    assert not filesystem.is_directory_link(tmp_path / "missing")
    assert link.resolve() == folder.resolve()
    os.unlink(link)
    assert not os.path.lexists(link) and (folder / "file").is_file()


def test_a_name_in_use_is_refused_and_left_alone(linking, tmp_path):
    folder, taken = tmp_path / "folder", tmp_path / "taken"
    folder.mkdir()
    taken.mkdir()
    (taken / "file").write_text("kept", encoding="utf-8")
    with pytest.raises(OSError):
        filesystem.link_directory(folder, taken)
    assert (taken / "file").is_file()


def test_transcript_state_reads_the_named_folder_and_leaves_it(linking, tmp_path, monkeypatch):
    from openprogram.interfaces.cli.print_mode import print_turn
    from openprogram.state.paths import get_state_dir

    monkeypatch.delenv("OPENPROGRAM_DATA_DIR", raising=False)
    state = tmp_path / "copied state"
    state.mkdir()
    (state / "config.json").write_text("{}", encoding="utf-8")
    before = os.environ.get("HOME")
    with without_a_privilege(), print_turn.state_directory(state):
        assert get_state_dir().resolve() == state.resolve()
        assert (get_state_dir() / "config.json").is_file()
    assert os.environ.get("HOME") == before
    assert (state / "config.json").is_file()


@pytest.fixture
def unlinkable(monkeypatch):
    """A folder on a network share, for an account without the privilege."""
    def refuse(*_args, **_kwargs):
        raise OSError(22, "A required privilege is not held by the client")

    monkeypatch.setattr(os, "symlink", refuse)


def test_transcript_state_says_which_folder_it_cannot_link(unlinkable, tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace

    from openprogram.interfaces.cli import application

    monkeypatch.delenv("OPENPROGRAM_DATA_DIR", raising=False)
    state = tmp_path / "copied state"
    state.mkdir()
    before = os.environ.get("HOME")
    with pytest.raises(SystemExit) as stopped:
        application._dispatch_transcript_command(
            SimpleNamespace(state=str(state), session=None, output=None))
    assert stopped.value.code == 1
    assert str(state.resolve()) in capsys.readouterr().err
    assert os.environ.get("HOME") == before


def test_a_standalone_application_starts_without_speech_models_it_cannot_link(unlinkable, tmp_path):
    from openprogram.interfaces.standalone import settings

    source, data = tmp_path / "openprogram", tmp_path / "app"
    (source / "voice").mkdir(parents=True)
    (source / "config.json").write_text("{}", encoding="utf-8")
    assert settings.sync(source, data) == ["config.json"]
    assert (data / "config.json").is_file() and not os.path.lexists(data / "voice")


def test_a_standalone_application_links_the_speech_models(linking, tmp_path):
    from openprogram.interfaces.standalone import settings

    source, data = tmp_path / "openprogram", tmp_path / "app"
    (source / "voice").mkdir(parents=True)
    (source / "voice" / "model").write_text("m", encoding="utf-8")
    for _ in range(2):
        with without_a_privilege():
            assert settings.sync(source, data) == ["voice"]
        assert filesystem.is_directory_link(data / "voice") and (data / "voice" / "model").is_file()
