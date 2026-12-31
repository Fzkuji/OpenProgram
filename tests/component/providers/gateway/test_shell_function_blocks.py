"""A function in the user's shell profiles: the block it is put in, links kept,
the program it calls, and the picks kept of an agent, after yetone/magpie's
``internal/update/shellfn_test.go``."""
from __future__ import annotations

import os

import pytest

from openprogram.models.gateway.agents import shellfn
from openprogram.models.gateway.agents.shellfn import Profile


@pytest.mark.parametrize("text,body,want", [
    ("", "x", "# >>> openprogram tool >>>\nx\n# <<< openprogram tool <<<\n"),
    ("a\n", "x", "a\n\n# >>> openprogram tool >>>\nx\n# <<< openprogram tool <<<\n"),
    ("a\n\n# >>> openprogram tool >>>\nx\n# <<< openprogram tool <<<\n", "", "a\n"),
    ("a\n\n# >>> openprogram tool >>>\nx\n# <<< openprogram tool <<<\nb\n", "", "a\nb\n"),
    ("a\n# >>> openprogram tool >>>\nb\n", "", "a\nb\n"),  # its close line cut
    ("# >>> conda initialize >>>\nc\n# <<< conda initialize <<<\n", "",
     "# >>> conda initialize >>>\nc\n# <<< conda initialize <<<\n"),
    ("a", "", "a"),
])
def test_with_block(text, body, want) -> None:
    assert shellfn.with_fn_block(text, "tool", body) == want


def test_shell_function_in_and_out(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    rc = tmp_path / ".zshrc"
    fish = tmp_path / ".config" / "fish" / "config.fish"
    ps = tmp_path / "Documents" / "PowerShell" / "Microsoft.PowerShell_profile.ps1"
    broken = tmp_path / ".bashrc"
    outside = tmp_path.parent / f"{tmp_path.name}-outside" / ".zshrc"
    profiles = [Profile("posix", rc, False), Profile("fish", fish, False), Profile("powershell", ps, False),
                Profile("posix", broken, False), Profile("posix", outside, True)]
    monkeypatch.setattr(shellfn, "shell_profiles", lambda: profiles)
    mine = "export PATH=$HOME/bin:$PATH\nalias ll='ls -l'"  # no newline at the end
    rc.write_text(mine)
    ps.parent.mkdir(parents=True)
    ps.write_bytes(b"\xef\xbb\xbfSet-Alias ll Get-ChildItem\r\n")
    broken.mkdir()  # its read fails: what it holds is unknown, and it is left
    exe = str(tmp_path / "Applications" / "openprogram")
    monkeypatch.setattr(shellfn, "cli_program", lambda: [exe])
    body = lambda kind, prog: f"tool() {{ # {kind}\n  '{prog[0]}' tool run \"$@\"\n}}"  # noqa: E731

    assert shellfn.shell_function("tool", body) == [str(rc), str(ps)]
    want = mine + f"\n\n# >>> openprogram tool >>>\ntool() {{ # posix\n  '{exe}' tool run \"$@\"\n}}\n# <<< openprogram tool <<<\n"
    assert rc.read_text() == want
    raw = ps.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbfSet-Alias ll Get-ChildItem\r\n\r\n# >>> openprogram tool >>>\r\n")
    assert b"\n" not in raw.replace(b"\r\n", b"")
    assert not fish.exists() and not outside.exists()
    assert shellfn.shell_function_in("tool") == [str(rc), str(ps)]

    # again: the same block, the file not written
    old = rc.stat().st_mtime - 3600
    os.utime(rc, (old, old))
    shellfn.shell_function("tool", body)
    assert rc.read_text() == want and rc.stat().st_mtime == old

    # the user adds lines after it; the block is rewritten where it is
    rc.write_text(want + "export EDITOR=vim\n")
    moved = str(tmp_path / "moved" / "openprogram")
    monkeypatch.setattr(shellfn, "cli_program", lambda: [moved])
    shellfn.shell_function("tool", body)
    assert rc.read_text() == want.replace(exe, moved) + "export EDITOR=vim\n"

    # out: the user's lines as they were
    shellfn.drop_shell_function("tool")
    assert rc.read_text() == mine + "\nexport EDITOR=vim\n"
    assert ps.read_bytes() == b"\xef\xbb\xbfSet-Alias ll Get-ChildItem\r\n"
    assert shellfn.shell_function_in("tool") == []

    # the shell a terminal opens gets a profile made for it
    profiles[1] = Profile("fish", fish, True)
    shellfn.shell_function("tool", body)
    assert fish.read_text() == f"# >>> openprogram tool >>>\ntool() {{ # fish\n  '{moved}' tool run \"$@\"\n}}\n# <<< openprogram tool <<<\n"


def test_a_linked_profile_stays_a_link(tmp_path, monkeypatch) -> None:
    """magpie edit.Target, hardLinked: a profile linked into a dotfiles folder
    keeps its link, the file it names written; one with other hard links is
    written in place, every name getting the block."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    real = tmp_path / "dotfiles" / "zshrc"
    real.parent.mkdir()
    real.write_text("export A=1\n")
    link = tmp_path / ".zshrc"
    link.symlink_to(real)
    other = tmp_path / "dotfiles" / "bashrc"
    other.write_text("export B=1\n")
    hard = tmp_path / ".bashrc"
    os.link(other, hard)
    profiles = [Profile("posix", link, True), Profile("posix", hard, True)]
    shellfn.shell_function_at(profiles, "tool", lambda kind: "tool() { :; }")
    assert link.is_symlink() and "# >>> openprogram tool >>>" in real.read_text()
    assert os.path.samefile(hard, other) and "# >>> openprogram tool >>>" in other.read_text()
    shellfn.drop_shell_function_at(profiles, "tool")
    assert link.is_symlink() and real.read_text() == "export A=1\n"
    assert os.path.samefile(hard, other) and other.read_text() == "export B=1\n"
    assert sorted(p.name for p in real.parent.iterdir()) == ["bashrc", "zshrc"]  # no temp file left


def test_every_editor_keeps_links(tmp_path) -> None:
    """edit.write_atomic, which every agent's config goes through, writes a
    symlink's file and a hard-linked file in place too."""
    from openprogram.models.gateway import edit
    real = tmp_path / "real.json"
    real.write_text("{}")
    link = tmp_path / "link.json"
    link.symlink_to(real)
    edit.write_atomic(link, '{"a": 1}')
    assert link.is_symlink() and real.read_text() == '{"a": 1}'
    hard = tmp_path / "hard.json"
    os.link(real, hard)
    edit.write_atomic(hard, '{"b": 2}')
    assert os.path.samefile(hard, real) and real.read_text() == '{"b": 2}'


def test_the_program_never_runs_code_from_the_cwd(tmp_path, monkeypatch) -> None:
    """``python -m`` puts the cwd first on sys.path: typing codex in a cloned
    repo must not run its json.py or openprogram/ (``-I``, as the App starts)."""
    import subprocess
    import sys
    repo = tmp_path / "cloned"
    (repo / "openprogram").mkdir(parents=True)
    marker = tmp_path / "ran"
    plant = f"open({str(marker)!r}, 'w').write('x')\nraise SystemExit(7)\n"
    (repo / "json.py").write_text(plant)
    (repo / "openprogram" / "__init__.py").write_text(plant)
    (repo / "openprogram" / "__main__.py").write_text(plant)
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    prog = shellfn.cli_program()
    assert prog[:3] == [sys.executable, "-I", "-m"]
    env = dict(os.environ, HOME=str(tmp_path), OPENPROGRAM_DATA_DIR=str(tmp_path / "state"))
    done = subprocess.run([*prog, "--version"], cwd=repo, env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert not marker.exists()
    # the profile still goes with it: -I drops only Python's own variables
    monkeypatch.setenv("OPENPROGRAM_PROFILE", "dev")
    assert shellfn.cli_program()[-2:] == ["--profile", "dev"]


def test_kept_picks_outlive_and_clear(tmp_path, monkeypatch) -> None:
    from openprogram.models.gateway import kept_picks
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    assert kept_picks.kept("tool") == {}
    kept_picks.keep("tool", {"effort": "high", "speed": "on"})
    kept_picks.keep("TOOL", {"speed": ""})
    assert kept_picks.kept("tool") == {"effort": "high"}
    kept_picks.keep("tool", {"effort": ""})
    assert kept_picks.kept("tool") == {}
