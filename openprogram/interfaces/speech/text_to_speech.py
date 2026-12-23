"""Text-to-speech playback for CLI chat replies and artifact pages.

Supports ``openai``, ``elevenlabs``, and ``edge-tts`` when selected in Settings;
any other provider name logs a clear warning instead of failing silently.

Usage:

    from openprogram.interfaces.speech.text_to_speech import speak
    speak("Hello world")          # no-op if tts.provider is unset / 'none'

Playback: writes the generated audio to a temp .mp3 and invokes a
platform-appropriate player (``afplay`` on macOS, ``mpg123`` / ``ffplay`` / ``mpv``
elsewhere, and a headless WPF ``MediaPlayer`` via PowerShell on Windows
when no CLI player is on PATH). Runs in a background thread so the REPL
doesn't block while audio plays, and removes temporary audio files after playback.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from typing import Any

_log = logging.getLogger(__name__)


#: How long the Windows ``MediaPlayer`` may take to open the audio.
_OPEN_SECONDS = 10

_WARNED_PROVIDERS: set[str] = set()


def _read_tts_cfg() -> dict[str, Any]:
    try:
        from openprogram.state.user.config import read_config
        cfg = read_config()
    except Exception:
        return {}
    return cfg.get("tts", {}) or {}


def _api_key(env_name: str) -> str | None:
    """The saved key for a speech service or provider."""
    from openprogram.models.auth.services import SPEECH_KEYS, key_for_env_var
    from openprogram.models.auth.store import get_store
    try:
        key = key_for_env_var(env_name)
        if key:
            return key
        for item in get_store().company_keys(SPEECH_KEYS):
            if item["id"] == f"env:{env_name}":
                return item["value"]
    except Exception:
        return None


#: The saved key each engine uses when ``tts.api_key_env`` names none.
_KEY_NAMES = {"openai": "OPENAI_API_KEY", "elevenlabs": "ELEVENLABS_API_KEY"}


def _key_name(engine: str, cfg: dict[str, Any]) -> str:
    """The name of the key to send to ``engine``.

    ``api_key_env`` stays in the settings when the engine is changed; the
    key it then names belongs to the other service and is not sent here.
    """
    named = str(cfg.get("api_key_env") or "")
    others = {name for other, name in _KEY_NAMES.items() if other != engine} | {"PLAYHT_API_KEY"}
    return _KEY_NAMES[engine] if not named or named in others else named


def _player_argv(path: str) -> list[str] | None:
    """Full argv for a non-blocking mp3 player given the file, or None.

    CLI players are tried first on every OS — they're present via
    brew / apt (afplay, mpg123, ffplay, mpv) or choco / scoop on
    Windows. When none are on PATH, Windows falls back to a headless
    WPF ``MediaPlayer`` driven by PowerShell (no extra install, plays
    mp3 with no visible window), so Windows isn't silently muted.
    """
    for cmd in ("afplay", "mpg123", "ffplay", "mpv"):
        p = shutil.which(cmd)
        if not p:
            continue
        if cmd == "ffplay":
            return [p, "-nodisp", "-autoexit", "-loglevel", "quiet", path]
        if cmd == "mpg123":
            return [p, "-q", path]
        if cmd == "mpv":
            return [p, "--no-terminal", path]
        return [p, path]  # afplay
    if sys.platform == "win32":
        ps = shutil.which("powershell") or shutil.which("pwsh")
        if ps:
            # WPF MediaPlayer plays mp3 headless. Double single-quotes so
            # an apostrophe in the temp path can't break out of the
            # PowerShell string literal. We block in this background
            # thread for the clip's natural duration so the process
            # isn't reaped mid-playback, in milliseconds: PowerShell 5.1
            # rounds ``-Seconds`` to whole ones. A file that cannot be
            # opened never gets a duration, so the wait for it ends too.
            uri = path.replace("'", "''")
            script = (
                "Add-Type -AssemblyName presentationCore;"
                "$mp=New-Object System.Windows.Media.MediaPlayer;"
                f"$mp.Open([uri]::new('{uri}'));$mp.Play();"
                f"for($i=0;$i -lt {_OPEN_SECONDS * 20} -and -not $mp.NaturalDuration.HasTimeSpan;$i++)"
                "{Start-Sleep -Milliseconds 50};"
                "if(-not $mp.NaturalDuration.HasTimeSpan){exit 1};"
                "Start-Sleep -Milliseconds ([int]($mp.NaturalDuration.TimeSpan.TotalMilliseconds+300))"
            )
            return [ps, "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-Command", script]
    return None


def _play_file(path: str, *, cleanup: bool = False) -> None:
    argv = _player_argv(path)
    if argv is None:
        hint = ("install ffplay/mpv (or run in Windows PowerShell)"
                if sys.platform == "win32"
                else "install afplay/mpg123/ffplay")
        _log.warning("no mp3 player found (%s); audio written to %s", hint, path)
        return
    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if cleanup and proc.wait() != 0:
            _log.warning("%s could not play the audio (exit %s)", os.path.basename(argv[0]), proc.returncode)
    except Exception as e:
        _log.warning("player failed: %s", e)
    finally:
        if cleanup:
            try:
                os.unlink(path)
            except OSError:
                pass


def _openai_tts(text: str, cfg: dict[str, Any]) -> str | None:
    """Hit openai/v1/audio/speech; return .mp3 path or None on failure.

    Uses `requests` which is already a transitive dep; avoids pulling
    in the full `openai` client just for this.
    """
    key = _api_key(_key_name("openai", cfg))
    if not key:
        _log.warning("OPENAI_API_KEY missing — run `openprogram setup tts`.")
        return None
    voice = cfg.get("voice") or "alloy"
    model = cfg.get("model") or "tts-1"
    url = cfg.get("base_url") or "https://api.openai.com/v1/audio/speech"
    try:
        from openprogram.host.security.safe_http import configured_safe_client, safe_client
        from openprogram.host.security.url_policy import OwnerURLException, normalize_origin

        origin = normalize_origin(url)
        if origin == "https://api.openai.com":
            context = safe_client("tts.fixed_api")
        else:
            context = configured_safe_client(
                "tts.configured_api",
                url,
                owner_exception=OwnerURLException(
                    consumer="tts.configured_api", origin=origin
                ),
            )
        with context as client:
            r = client.post(
                url,
                headers={"Authorization": f"Bearer {key}"},
                json={"model": model, "voice": voice, "input": text,
                      "response_format": "mp3"},
            )
    except Exception as e:
        _log.warning("request failed: %s", type(e).__name__)
        return None
    if r.status_code != 200:
        _log.warning("OpenAI returned %s", r.status_code)
        return None
    fd, path = tempfile.mkstemp(prefix="op-tts-", suffix=".mp3")
    with os.fdopen(fd, "wb") as f:
        f.write(r.content)
    return path


def _elevenlabs_tts(text: str, cfg: dict[str, Any]) -> str | None:
    """ElevenLabs TTS via their v1 text-to-speech endpoint.

    Config slots honoured:
        voice       ElevenLabs voice id (default: 'Rachel' common id)
        model_id    ElevenLabs model id (default: 'eleven_turbo_v2')
    """
    key = _api_key(_key_name("elevenlabs", cfg))
    if not key:
        _log.warning("ELEVENLABS_API_KEY missing — run `openprogram setup tts`.")
        return None
    # "Rachel" is ElevenLabs' classic default voice; users override via
    # config if they want a different one.
    voice_id = cfg.get("voice") or "21m00Tcm4TlvDq8ikWAM"
    model_id = cfg.get("model_id") or "eleven_turbo_v2"
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    try:
        from openprogram.host.security.safe_http import safe_client

        with safe_client("tts.fixed_api") as client:
            r = client.post(
                url,
                headers={"xi-api-key": key, "Accept": "audio/mpeg"},
                json={
                    "text": text,
                    "model_id": model_id,
                    "voice_settings": {
                        "stability": 0.5,
                        "similarity_boost": 0.75,
                    },
                },
            )
    except Exception as e:
        _log.warning("request failed: %s", type(e).__name__)
        return None
    if r.status_code != 200:
        _log.warning("ElevenLabs returned %s", r.status_code)
        return None
    fd, path = tempfile.mkstemp(prefix="op-tts-", suffix=".mp3")
    with os.fdopen(fd, "wb") as f:
        f.write(r.content)
    return path


def _edge_tts(text: str, cfg: dict[str, Any]) -> str | None:
    """Microsoft Edge online TTS via the ``edge-tts`` package.

    Free, no API key, uses MS's public voice WebSocket. Voices like
    ``en-US-AriaNeural`` / ``zh-CN-XiaoxiaoNeural``.
    """
    from openprogram.host.security.safe_http import require_active_sdk_transport

    require_active_sdk_transport("tts.edge_sdk", "https://speech.platform.bing.com")
    try:
        import edge_tts  # type: ignore
    except ImportError:
        _log.warning("the optional Edge TTS backend is unavailable in this runtime")
        return None
    import asyncio

    # An English voice gives no audio for Chinese text.
    chinese = any("\u4e00" <= ch <= "\u9fff" for ch in text)
    voice = cfg.get("voice") or ("zh-CN-XiaoxiaoNeural" if chinese else "en-US-AriaNeural")
    fd, path = tempfile.mkstemp(prefix="op-tts-", suffix=".mp3")
    os.close(fd)

    async def _gen() -> None:
        comm = edge_tts.Communicate(text, voice)
        await comm.save(path)

    try:
        try:
            asyncio.run(_gen())
        except RuntimeError:
            # Event loop already exists in this thread (rare — we're in
            # the daemon thread, but be defensive). Use a fresh loop.
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(_gen())
            finally:
                loop.close()
    except Exception as e:
        _log.warning("edge-tts failed: %s: %s", type(e).__name__, e)
        try:
            os.unlink(path)
        except OSError:
            pass
        return None
    return path


def speak(text: str) -> None:
    """Speak ``text`` if a TTS provider is configured; no-op otherwise.

    Non-blocking — audio generation + playback run in a background
    thread so the REPL stays responsive. Errors print a short
    ``[tts] ...`` line and move on.
    """
    if not text or not text.strip():
        return
    cfg = _read_tts_cfg()
    provider = (cfg.get("provider") or "none").lower()
    if provider in ("", "none"):
        return

    def _worker() -> None:
        if provider == "openai":
            path = _openai_tts(text, cfg)
        elif provider == "elevenlabs":
            path = _elevenlabs_tts(text, cfg)
        elif provider == "edge-tts":
            path = _edge_tts(text, cfg)
        else:
            if provider in _WARNED_PROVIDERS:
                return
            _WARNED_PROVIDERS.add(provider)
            _log.warning("provider %r is not yet implemented (config is stored). Pick "
                         "openai / elevenlabs / edge-tts / none with `openprogram setup tts`.",
                         provider)
            return
        if path:
            _play_file(path, cleanup=True)

    t = threading.Thread(target=_worker, daemon=True)
    t.start()


def status() -> dict[str, Any]:
    """The engine that reads aloud and which engines can be used here, without calling one."""
    from importlib.util import find_spec

    cfg = _read_tts_cfg()
    return {
        "provider": str(cfg.get("provider") or "none").lower(),
        "voice": str(cfg.get("voice") or ""),
        "engines": [
            {"id": "openai", "available": bool(_api_key(_key_name("openai", cfg)))},
            {"id": "elevenlabs", "available": bool(_api_key(_key_name("elevenlabs", cfg)))},
            {"id": "edge-tts", "available": find_spec("edge_tts") is not None},
        ],
    }


#: An artifact page's voices (yetone/magpie ``ttsVoices``, MIT License,
#: Copyright (c) yetone) as OpenAI's.
PAGE_VOICES = {"buttery": "nova", "airy": "shimmer", "glassy": "alloy", "rounded": "onyx"}


def synthesize(text: str, voice: str = "") -> bytes | None:
    """``text`` as MP3 with the provider chosen in Settings → Voice, or None
    when none is chosen or it failed. ``voice`` is an artifact page's
    (:data:`PAGE_VOICES`); OpenAI speaks it, the others use their own voice."""
    if not text or not text.strip():
        return None
    cfg = dict(_read_tts_cfg())
    provider = (cfg.get("provider") or "none").lower()
    if provider == "openai" and voice in PAGE_VOICES:
        cfg["voice"] = PAGE_VOICES[voice]
    made = {"openai": _openai_tts, "elevenlabs": _elevenlabs_tts, "edge-tts": _edge_tts}.get(provider)
    if made is None:
        return None
    path = made(text, cfg)
    if not path:
        return None
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
