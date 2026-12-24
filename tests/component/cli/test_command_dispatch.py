"""Subcommands that end with their result or one line, never with a traceback."""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from openprogram.interfaces.cli.parser import build_parser


# ---- mesh exec ----------------------------------------------------------

def _actions(parser):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in dict.fromkeys(action.choices.values()):
                yield from ((child.prog, each) for each in child._actions)
                yield from _actions(child)


def test_no_argument_replaces_the_name_of_the_top_level_command() -> None:
    assert [prog for prog, action in _actions(build_parser()) if action.dest == "command"] == []


def test_mesh_exec_hands_over_the_command(monkeypatch) -> None:
    from openprogram.interfaces.cli import application
    from openprogram.interfaces.cli.commands.capabilities import mesh

    seen = []
    monkeypatch.setattr(mesh, "_cmd_exec", lambda **given: seen.append(given) or 0)
    monkeypatch.setattr("sys.argv", ["openprogram", "mesh", "exec", "--timeout", "5", "git", "log", "-1"])
    _parser, args = application._parse_arguments()
    application._expand_short_ids(args)
    assert args.command == "mesh"
    with pytest.raises(SystemExit) as ended:
        application._COMMAND_DISPATCH[args.command](args)
    assert ended.value.code == 0
    assert (seen[0]["command"], seen[0]["timeout_s"]) == (["git", "log", "-1"], 5.0)


# ---- programs run, status, install --------------------------------------

@pytest.fixture
def worker_refuses(monkeypatch):
    """A worker that answers every request with an error."""
    import httpx

    from openprogram.host.security import backend_endpoint

    def refuse(message: str) -> None:
        response = httpx.Response(400, json={"error": message})
        client = SimpleNamespace(request=lambda *_args, **_kwargs: response)

        class Client:
            def __init__(self, **_options) -> None: ...
            def __enter__(self): return client
            def __exit__(self, *_exc) -> None: ...

        monkeypatch.setattr(httpx, "Client", Client)

    monkeypatch.setattr(backend_endpoint, "resolve_backend_endpoint", lambda: SimpleNamespace(
        base_url="http://127.0.0.1:1", authorization_header="x", origin="x"))
    return refuse


def test_a_refused_request_is_one_line(worker_refuses) -> None:
    from openprogram.interfaces.cli.commands.capabilities import programs

    worker_refuses("application operation not found")
    for command in (lambda: programs._cmd_run_status("nosuch"),
                    lambda: programs._cmd_run_operation("nosuch", "start", "{}")):
        with pytest.raises(SystemExit) as ended:
            command()
        assert ended.value.code == "error: application operation not found"


def test_an_install_without_trust_names_the_option(worker_refuses, tmp_path) -> None:
    from openprogram.interfaces.cli.commands.capabilities import programs
    from openprogram.programs._host.ui.catalog import trust_prompt

    worker_refuses(trust_prompt({"backend": {}}))
    (tmp_path / "application.json").write_text("{}", encoding="utf-8")
    with pytest.raises(SystemExit) as ended:
        programs._cmd_install(str(tmp_path))
    assert "--trust" in ended.value.code and "trust=true" not in ended.value.code


def test_a_missing_worker_is_one_line(monkeypatch) -> None:
    from openprogram.host.security import backend_endpoint
    from openprogram.interfaces.cli.commands.capabilities import programs

    def missing():
        raise backend_endpoint.OwnerAuthError("no active Web state")

    monkeypatch.setattr(backend_endpoint, "resolve_backend_endpoint", missing)
    with pytest.raises(SystemExit) as ended:
        programs._cmd_run_status("nosuch")
    assert "openprogram worker start" in ended.value.code


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_a_cloned_application_without_a_worker_says_how_to_record_it(monkeypatch, tmp_path, capfd) -> None:
    from openprogram.host.security import backend_endpoint
    from openprogram.interfaces.cli.commands.capabilities import programs

    # The guard of the real checkout reads the source's address as a path below the working folder.
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "app"
    source.mkdir()
    (source / "application.json").write_text("{}", encoding="utf-8")
    for arguments in (["init", "-q"], ["add", "."],
                      ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "app"]):
        subprocess.run(["git", *arguments], cwd=source, check=True)
    root = tmp_path / "programs"
    monkeypatch.setattr("openprogram.state.program_directory.programs_root", lambda: root)

    def missing():
        raise backend_endpoint.OwnerAuthError("no active Web access snapshot")

    monkeypatch.setattr(backend_endpoint, "resolve_backend_endpoint", missing)
    for _again in range(2):  # the checkout of the first time does not stop the second
        with pytest.raises(SystemExit) as ended:
            programs._cmd_install(source.as_uri())
        assert ended.value.code == 1
        out = capfd.readouterr().out
        assert "app: application not recorded" in out and "openprogram worker start" in out
        assert (root / "app" / "application.json").is_file()


# ---- PowerShell completion ----------------------------------------------

@pytest.mark.skipif(shutil.which("powershell.exe") is None, reason="needs Windows PowerShell")
def test_powershell_completes_the_word_at_the_cursor(tmp_path) -> None:
    from openprogram.interfaces.cli.commands.completion import _emit_powershell

    verbs = [("programs", ["list", "run"]), ("sessions", ["branches", "list"]), ("logs", [])]
    script = _emit_powershell(verbs, ["--help"], {("sessions", "branches"): ["merge", "show"]})
    # The cursor stands at the bar.
    lines = ["openprogram |", "openprogram pro|", "openprogram --h|", "openprogram programs |", "openprogram programs l|",
             "openprogram programs | --json", "openprogram sessions branches |", "openprogram sessions br|",
             "openprogram logs |"]
    asked = "\n".join(
        f"$found['{line}'] = @((TabExpansion2 '{line.replace('|', '')}' {line.index('|')}).CompletionMatches "
        "| ForEach-Object { $_.CompletionText })" for line in lines)
    done = subprocess.run(
        ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "-"],
        input=f"& {{\n{script}\n$found = @{{}}\n{asked}\n$found | ConvertTo-Json -Compress\n}}\n\n".encode("ascii", "replace"),
        capture_output=True, cwd=tmp_path, timeout=120)
    assert done.stdout.strip(), done.stderr.decode("oem", "replace")
    found = json.loads(done.stdout)
    assert found == {
        "openprogram |": ["programs", "sessions", "logs"], "openprogram pro|": ["programs"],
        "openprogram --h|": ["--help"], "openprogram programs |": ["list", "run"],
        "openprogram programs l|": ["list"], "openprogram programs | --json": ["list", "run"],
        "openprogram sessions branches |": ["merge", "show"], "openprogram sessions br|": ["branches"],
        "openprogram logs |": [],
    }
