"""Regression checks for Milestone 3 CLI, TTS cleanup, and JobRunner polish."""
from __future__ import annotations

import os
import re
import types
from pathlib import Path
from unittest.mock import MagicMock

from openprogram.interfaces.cli.parser import build_parser
from openprogram.interfaces.speech import text_to_speech as tts
from openprogram.runtime.jobs.runner.projection import ProjectionOperations
from openprogram.runtime.jobs.runner.recovery import RecoveryOperations


def test_cli_root_epilog_lists_only_registered_commands():
    root = build_parser()
    subparsers = next(
        a for a in root._subparsers._group_actions if a.dest == "command"
    )
    registered = set(subparsers.choices.keys())
    epilog = root.epilog or ""

    # Every "    <verb>  <desc>" row in the commands epilog should name a real
    # subcommand (excluding usage forms like (none), --print, --resume, and
    # sub-verbs like "worker install" where the top-level command is "worker").
    listed = set()
    for line in epilog.splitlines():
        m = re.match(r"^    ([a-z][a-z0-9-]+)(?:\s+[a-z0-9-]+)?\s{2,}", line)
        if m:
            listed.add(m.group(1))

    assert "update" not in listed
    assert listed - registered == set()
    for expected in ("permissions", "subagent", "execution", "jobs", "transcript", "versions"):
        assert expected in listed


def test_tts_play_file_unlinks_temp_audio_when_cleanup_enabled(tmp_path: Path, monkeypatch):
    audio = tmp_path / "clip.mp3"
    audio.write_bytes(b"fake-mp3")

    waited = []
    proc = MagicMock()
    proc.wait.side_effect = lambda: waited.append(True) or 0

    monkeypatch.setattr(tts, "_player_argv", lambda p: ["fake-player", p])
    monkeypatch.setattr(tts.subprocess, "Popen", lambda *args, **kwargs: proc)

    tts._play_file(str(audio), cleanup=False)
    assert waited == []
    assert audio.exists()

    tts._play_file(str(audio), cleanup=True)
    assert waited == [True]
    assert not audio.exists()


def test_tts_play_file_cleanup_even_if_popen_fails(tmp_path: Path, monkeypatch):
    audio = tmp_path / "clip-fail.mp3"
    audio.write_bytes(b"fake-mp3")

    monkeypatch.setattr(tts, "_player_argv", lambda p: ["fake-player", p])

    def boom(*_args, **_kwargs):
        raise OSError("player vanished")

    monkeypatch.setattr(tts.subprocess, "Popen", boom)

    tts._play_file(str(audio), cleanup=True)
    assert not audio.exists()


def test_job_runner_projection_and_recovery_without_dunder_dict_hacks():
    class DummyRunner(ProjectionOperations, RecoveryOperations):
        def __init__(self):
            self._pass_jobs = None
            self._closed_terminals = {}
            self._governor = types.SimpleNamespace(pending_finalizations=lambda: [])
            self._execution_store = types.SimpleNamespace(
                get_execution=lambda _id: None,
                tables=types.SimpleNamespace(changes={"executions": 0}, changed_since=lambda _name, _seen: None))

        def list_jobs(self):
            return []

    runner = DummyRunner()
    assert runner._project_existing_canonical_terminals() == []
    assert runner._pass_jobs == []

    runner._recover_pending_notices()
    assert runner._pass_jobs is None
