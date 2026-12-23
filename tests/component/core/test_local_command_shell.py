"""The shell a local command really runs in on macOS and Linux."""
from __future__ import annotations

import sys

import pytest

from openprogram.host._platform import command_shell
from openprogram.host.backend import local

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell behaviour")


@pytest.fixture(autouse=True)
def unsandboxed_bash(monkeypatch):
    if command_shell.host_shell().kind != "bash":
        pytest.skip("host has no bash")
    monkeypatch.setattr(local._sandbox, "resolve_policy", lambda **kwargs: None)


def test_local_command_is_not_in_posix_sh_mode() -> None:
    result = local.LocalBackend().run(
        "shopt -qo posix && echo sh-mode || echo bash-mode; arr=(a b); echo ${#arr[@]}",
        timeout=20,
    )
    assert result.stdout.split() == ["bash-mode", "2"], result.stderr


def test_echo_keeps_backslash_escapes_as_a_sandboxed_command_does() -> None:
    # macOS /bin/sh expands them in echo; bash, which the sandbox also runs, does not.
    result = local.LocalBackend().run(r'echo "a\nb"; printf "c\nd\n"', timeout=20)

    assert result.stdout.splitlines() == [r"a\nb", "c", "d"], result.stderr
