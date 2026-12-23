"""The suite must never resolve to the developer's real ``~/.openprogram``.

``get_state_dir()`` reads ``Path.home()``, so an unisolated test that builds a
SessionStore writes into live data — and ``SessionStore._startup_cleanup``
rewrites ``index.json`` and quarantines directories it judges shells on every
index load. A missing redirect is therefore not a tidiness issue, it alters
real conversations.

``tests/conftest.py`` redirects HOME at import time. This asserts the redirect
actually reaches the path layer, so the guard can't rot into a no-op.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from openprogram.state.paths import get_state_dir

pytestmark = pytest.mark.skipif(
    os.environ.get("OPENPROGRAM_TEST_REAL_HOME") == "1",
    reason="explicitly opted out of the HOME redirect",
)


def test_state_dir_is_a_throwaway():
    state = get_state_dir()
    assert "openprogram-test-home" in str(state), (
        f"tests resolve state to {state} — the conftest HOME redirect is not "
        "in effect, and a SessionStore built here would clean up REAL sessions"
    )


def test_state_dir_follows_home_rather_than_the_passwd_entry():
    """The redirect works by setting HOME, so ``Path.home()`` must honour it.

    On some platforms ``Path.home()`` can fall back to the passwd database,
    which env vars don't affect — that would silently defeat the isolation
    while the marker check above still passed for the wrong reason.
    """
    assert Path.home() == Path(os.environ["HOME"]), (
        "Path.home() ignores $HOME here, so redirecting HOME does not isolate "
        "state — the conftest guard needs a different mechanism on this platform"
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows names these folders")
@pytest.mark.parametrize("name", ["APPDATA", "LOCALAPPDATA"])
def test_the_folders_of_other_programs_settings_are_throwaways(name):
    assert Path(os.environ[name]).is_dir()
    assert Path(os.environ[name]).is_relative_to(Path.home())


def test_session_store_root_is_a_throwaway():
    from openprogram.runtime.context.session_database import default_db

    root = str(getattr(default_db(), "root_path", ""))
    assert "openprogram-test-home" in root, (
        f"the default SessionStore points at {root} — its startup cleanup "
        "would delete real sessions"
    )


def _as_the_account_home(monkeypatch, folder):
    from openprogram.state import paths

    monkeypatch.setenv("HOME", str(folder))
    monkeypatch.setenv("USERPROFILE", str(folder))
    monkeypatch.setattr(paths, "_account_home_cache", [os.path.realpath(str(folder))])
    return paths


def test_a_test_that_resolves_the_accounts_own_state_is_refused(monkeypatch, tmp_path):
    """A test file run without this tree's conftest (a scratch copy,
    ``--noconftest``) keeps the real HOME; the path layer itself refuses."""
    paths = _as_the_account_home(monkeypatch, tmp_path)
    monkeypatch.delenv("OPENPROGRAM_TEST_REAL_HOME", raising=False)

    with pytest.raises(paths.RealStateUnderTest):
        paths.get_state_dir()
    monkeypatch.setenv("OPENPROGRAM_PROFILE", "dev")
    with pytest.raises(paths.RealStateUnderTest):
        paths.get_state_dir()
    assert not (tmp_path / ".openprogram").exists()
    assert not (tmp_path / ".openprogram-dev").exists()


def test_the_refusal_is_for_tests_only_and_can_be_opted_out_of(monkeypatch, tmp_path):
    paths = _as_the_account_home(monkeypatch, tmp_path)

    monkeypatch.setenv("OPENPROGRAM_TEST_REAL_HOME", "1")
    assert paths.get_state_dir() == tmp_path / ".openprogram"

    monkeypatch.delenv("OPENPROGRAM_TEST_REAL_HOME")
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    assert paths.get_state_dir() == tmp_path / ".openprogram"


def test_external_project_pytest_is_not_refused(monkeypatch, tmp_path):
    """External SDK projects running pytest against real HOME are not blocked."""
    paths = _as_the_account_home(monkeypatch, tmp_path)
    monkeypatch.delenv("OPENPROGRAM_TEST_REAL_HOME", raising=False)

    ext_root_test = tmp_path / "test_my_app.py"
    ext_root_test.write_text("def test_app(): pass\n", encoding="utf-8")
    ext_nested_test = tmp_path / "tests" / "test_nested_app.py"
    ext_nested_test.parent.mkdir(parents=True, exist_ok=True)
    ext_nested_test.write_text("def test_nested(): pass\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)

    # External pytest nodeids (both absolute and relative to an external tests/ dir)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", f"{ext_root_test}::test_app (call)")
    assert paths.get_state_dir() == tmp_path / ".openprogram"

    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_nested_app.py::test_nested (call)")
    assert paths.get_state_dir() == tmp_path / ".openprogram"

    # An OpenProgram repository test stays guarded even if cwd changed to tmp_path.
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/unit/core/test_state_isolation.py::test_x (call)")
    with pytest.raises(paths.RealStateUnderTest):
        paths.get_state_dir()


def test_the_account_home_is_read_from_the_account_not_from_home():
    from openprogram.state import paths

    account = paths._account_home()
    assert account is not None
    assert "openprogram-test-home" not in account


@pytest.mark.skipif(sys.platform == "win32", reason="the account is read from the shell there")
def test_a_failed_account_lookup_is_not_remembered(monkeypatch):
    import pwd

    from openprogram.state import paths

    monkeypatch.setattr(paths, "_account_home_cache", [])
    lookup = pwd.getpwuid

    def unreadable(_uid):
        raise KeyError("no such account")

    monkeypatch.setattr(pwd, "getpwuid", unreadable)
    assert paths._account_home() is None
    monkeypatch.setattr(pwd, "getpwuid", lookup)
    assert paths._account_home() is not None, "the next call asks the account again"


def test_the_running_test_file_is_resolved_once(monkeypatch):
    """Every path getter asks under a test, thousands of times in a run."""
    from openprogram.state import paths

    first = paths.get_state_dir()

    def resolved_again(self, *_args, **_kwargs):
        raise AssertionError(f"resolved again: {self}")

    monkeypatch.setattr(Path, "resolve", resolved_again)
    assert paths.get_state_dir() == first
