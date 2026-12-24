"""The programs local speech runs: the whisper.cpp runner's output is UTF-8 whatever the
system code page, and Windows' ``MediaPlayer`` reply playback always ends."""
from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.interfaces.speech import speech_to_text as voice
from openprogram.interfaces.speech import text_to_speech as tts
from openprogram.interfaces.speech import whisper_runner

#: pywhispercpp as the runner uses it: it "hears" the language it is given. The runner's
#: WAV reader needs numpy, which this environment may not have.
_FAKE_MODEL = '''\
import sys
from types import SimpleNamespace

SAID = {"en": "hello world", "fr": "d\\u00e9j\\u00e0 vu", "zh": "\\u4f60\\u597d\\uff0c\\u4e16\\u754c"}
sys.modules["__main__"].read_wav = lambda path: b""


class Model:
    def __init__(self, path, **_):
        pass

    def transcribe(self, samples, language, **_):
        if language == "xx":
            raise ValueError(SAID["zh"])
        return [SimpleNamespace(t0=0, t1=150, text=SAID[language])]
'''
SAID = {"en": "hello world", "fr": "déjà vu", "zh": "你好，世界"}


@pytest.fixture
def packages(tmp_path):
    package = tmp_path / "packages" / "pywhispercpp"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "model.py").write_text(_FAKE_MODEL)
    return package.parent


@pytest.mark.parametrize("language", sorted(SAID))
def test_the_runner_writes_utf8(packages, language):
    # By its file: ``-I -m`` finds the installed openprogram, not the one under test.
    done = subprocess.run([sys.executable, "-I", str(Path(whisper_runner.__file__)), str(packages), "m", "w",
                           language, "0"], capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.decode("utf-8").strip() == SAID[language]


@pytest.mark.parametrize("language", sorted(SAID))
def test_local_transcription_keeps_every_language(packages, tmp_path, monkeypatch, language):
    monkeypatch.setattr(voice, "local_cli", lambda: None)
    monkeypatch.setattr(voice, "install_local_package", lambda: None)
    monkeypatch.setattr(voice, "download_local_model", lambda model: tmp_path / "m.bin")
    monkeypatch.setattr(voice, "LOCAL_PACKAGES", SimpleNamespace(paths=lambda: [packages]))
    assert voice._transcribe_local(b"RIFF", model="m", language=language) == SAID[language]


def test_a_failed_transcription_says_why_in_any_language(packages, tmp_path, monkeypatch):
    monkeypatch.setattr(voice, "local_cli", lambda: None)
    monkeypatch.setattr(voice, "install_local_package", lambda: None)
    monkeypatch.setattr(voice, "download_local_model", lambda model: tmp_path / "m.bin")
    monkeypatch.setattr(voice, "LOCAL_PACKAGES", SimpleNamespace(paths=lambda: [packages]))
    with pytest.raises(voice.VoiceError, match=SAID["zh"]):
        voice._transcribe_local(b"RIFF", model="m", language="xx")


def _media_player(monkeypatch, path: str) -> list[str]:
    """The argv that plays ``path`` on a Windows with none of the players on PATH."""
    # Asked before the system is "win32": off Windows, Python cannot look for a program as Windows does.
    powershell = tts.shutil.which("powershell") or "powershell.exe"
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(tts.shutil, "which", lambda name: powershell if name == "powershell" else None)
    return tts._player_argv(path)


def test_the_media_player_waits_for_all_of_the_audio(monkeypatch):
    # PowerShell 5.1 rounds ``Start-Sleep -Seconds`` to whole seconds.
    script = _media_player(monkeypatch, "reply.mp3")[-1]
    assert "Start-Sleep -Seconds" not in script and "TimeSpan.TotalMilliseconds" in script


@pytest.mark.skipif(sys.platform != "win32", reason="runs Windows PowerShell")
def test_audio_that_cannot_be_opened_ends_the_player_and_is_logged(tmp_path, monkeypatch, caplog):
    audio = tmp_path / "reply.mp3"
    audio.write_bytes(b"not audio" * 64)
    monkeypatch.setattr(tts, "_OPEN_SECONDS", 1, raising=False)
    argv = _media_player(monkeypatch, str(audio))
    monkeypatch.setattr(tts, "_player_argv", lambda path: argv)
    popen, started = subprocess.Popen, []

    class Player(popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            started.append(self)

        def wait(self, timeout=None):
            return super().wait(timeout or 40)

    monkeypatch.setattr(tts.subprocess, "Popen", Player)
    try:
        with caplog.at_level(logging.WARNING, logger=tts.__name__):
            tts._play_file(str(audio), cleanup=True)
        assert started[0].poll() == 1, "the player was still waiting for a duration"
    finally:
        for process in started:
            process.kill()
    assert "could not play the audio" in caplog.text
    assert not audio.exists()
