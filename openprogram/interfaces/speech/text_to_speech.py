"""Text-to-speech playback for CLI chat replies and the page.

Speaks with ``openai`` or ``elevenlabs``, chosen in Settings → Voice. ``edge-tts``
is not offered: the package opens connections the outbound policy
(``host/security/safe_http.py``) cannot check, to a service Microsoft runs for
its own browser only. A configuration that names it, or any other service,
gets the reason instead of silence.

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


class SpeechError(RuntimeError):
    """No audio was made. The message says why, and ``zh`` says it in Chinese; ``code`` lets a page say it in its
    own words."""

    def __init__(self, code: str, message: str, service: str = "", *, zh: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.service = service
        self.zh = zh


#: The services by the names they are known by.
_SERVICE_NAMES = {"openai": "OpenAI", "elevenlabs": "ElevenLabs"}


def _no_key(engine: str) -> SpeechError:
    service = _SERVICE_NAMES[engine]
    return SpeechError("no_key", f"There is no API key for {service}. Add one in Settings → Voice.", service,
                       zh=f"没有 {service} 的 API 密钥。请在“设置 → 语音”中添加。")


def _refused(engine: str, response: Any) -> SpeechError:
    """What the service's answer other than 200 means."""
    service, status = _SERVICE_NAMES[engine], response.status_code
    if status in (401, 403):
        return SpeechError("key_refused", f"{service} refused the API key (HTTP {status}).", service,
                           zh=f"{service} 拒绝了 API 密钥（HTTP {status}）。")
    if status in (402, 429):
        return SpeechError("limit", f"{service} reports a used-up quota or too many requests (HTTP {status}).", service,
                           zh=f"{service} 报告额度已用尽或请求过多（HTTP {status}）。")
    return SpeechError("http", f"{service} answered with HTTP {status}.", service, zh=f"{service} 返回 HTTP {status}。")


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


def _player_hint() -> tuple[str, str]:
    """What to install to play MP3, in English and in Chinese."""
    return (("install ffplay/mpv (or run in Windows PowerShell)", "请安装 ffplay 或 mpv（或在 Windows PowerShell 中运行）")
            if sys.platform == "win32" else ("install afplay/mpg123/ffplay", "请安装 afplay、mpg123 或 ffplay"))


def _play_file(path: str, *, cleanup: bool = False) -> None:
    argv = _player_argv(path)
    if argv is None:
        _log.warning("no mp3 player found (%s); audio written to %s", _player_hint()[0], path)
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


def _openai_tts(text: str, cfg: dict[str, Any]) -> str:
    """Hit openai/v1/audio/speech; return the .mp3's path, or raise :class:`SpeechError`.

    Uses `requests` which is already a transitive dep; avoids pulling
    in the full `openai` client just for this.
    """
    key = _api_key(_key_name("openai", cfg))
    if not key:
        raise _no_key("openai")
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
        raise SpeechError("unreachable", f"OpenAI could not be reached ({type(e).__name__}).", "OpenAI",
                          zh=f"无法连接 OpenAI（{type(e).__name__}）。") from e
    if r.status_code != 200:
        raise _refused("openai", r)
    fd, path = tempfile.mkstemp(prefix="op-tts-", suffix=".mp3")
    with os.fdopen(fd, "wb") as f:
        f.write(r.content)
    return path


def _elevenlabs_tts(text: str, cfg: dict[str, Any]) -> str:
    """ElevenLabs TTS via their v1 text-to-speech endpoint; the .mp3's path, or :class:`SpeechError`.

    Config slots honoured:
        voice       ElevenLabs voice id (default: 'Rachel' common id)
        model_id    ElevenLabs model id (default: 'eleven_flash_v2_5')
    """
    key = _api_key(_key_name("elevenlabs", cfg))
    if not key:
        raise _no_key("elevenlabs")
    # "Rachel" is ElevenLabs' classic default voice; users override via
    # config if they want a different one.
    voice_id = cfg.get("voice") or "21m00Tcm4TlvDq8ikWAM"
    # The v2 turbo and flash models speak English only; v2.5 speaks 32 languages, Chinese among them.
    model_id = cfg.get("model_id") or "eleven_flash_v2_5"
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
        raise SpeechError("unreachable", f"ElevenLabs could not be reached ({type(e).__name__}).", "ElevenLabs",
                          zh=f"无法连接 ElevenLabs（{type(e).__name__}）。") from e
    if r.status_code != 200:
        raise _refused("elevenlabs", r)
    fd, path = tempfile.mkstemp(prefix="op-tts-", suffix=".mp3")
    with os.fdopen(fd, "wb") as f:
        f.write(r.content)
    return path


def _make(provider: str, text: str, cfg: dict[str, Any]) -> str:
    """``text`` as an .mp3 file by ``provider``, its keys and passwords left
    out; raises :class:`SpeechError`."""
    from openprogram.interfaces.speech import speech_to_text as stt
    from openprogram.models.providers.request_hygiene.raw_requests import without_secrets
    text = without_secrets(text)[0] or "…"
    policy, approved = stt.read_cloud_policy()
    if provider in ("openai", "elevenlabs"):
        service = _SERVICE_NAMES[provider]
        if policy == "local_only":
            raise SpeechError(
                "cloud_blocked",
                f"Cloud text-to-speech ({service}) is disabled by voice.cloud_policy=local_only.",
                service,
                zh=f"当前隐私策略为“仅本机处理”，已阻止使用 {service} 朗读服务。",
            )
        if policy == "ask_before_cloud" and provider not in approved:
            raise SpeechError(
                "cloud_consent_required",
                f"{service} may not receive text to read yet (voice.cloud_policy=ask_before_cloud). Reading a reply aloud "
                "in a chat asks for the permission; or choose Allow cloud or the system voice in Settings → Voice.",
                service,
                zh=f"还没有允许把要朗读的文字发送给 {service}（当前策略：云端前询问）。在聊天里朗读回复时会询问；也可以在“设置 → 语音”中选择“允许云端”或系统语音。",
            )
    if provider == "openai":
        return _openai_tts(text, cfg)
    if provider == "elevenlabs":
        return _elevenlabs_tts(text, cfg)
    if provider in ("", "none"):
        raise SpeechError("no_engine", "No voice service is chosen. Choose OpenAI or ElevenLabs in Settings → Voice.",
                          zh="没有选择朗读服务。请在“设置 → 语音”中选择 OpenAI 或 ElevenLabs。")
    raise SpeechError("no_engine", f"The voice service {provider!r} is not available in OpenProgram. "
                      "Choose another one in Settings → Voice.",
                      zh=f"OpenProgram 没有朗读服务 {provider}。请在“设置 → 语音”中选择其他服务。")


def play(text: str) -> None:
    """Read ``text`` aloud and return when it has been played; raises :class:`SpeechError`."""
    cfg = _read_tts_cfg()
    if _player_argv("") is None:
        hint, hint_zh = _player_hint()
        raise SpeechError("player", f"No program that plays MP3 was found: {hint}.", zh=f"没有找到可以播放 MP3 的程序：{hint_zh}。")
    _play_file(_make((cfg.get("provider") or "none").lower(), text, cfg), cleanup=True)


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
        try:
            path = _make(provider, text, cfg)
        except SpeechError as exc:
            if exc.code == "no_engine" and provider in _WARNED_PROVIDERS:
                return
            _WARNED_PROVIDERS.add(provider)
            _log.warning("the reply was not read aloud: %s", exc)
            return
        _play_file(path, cleanup=True)

    t = threading.Thread(target=_worker, daemon=True)
    t.start()


def status() -> dict[str, Any]:
    """The engine that reads aloud and which engines can be used here, without calling one."""
    cfg = _read_tts_cfg()
    return {
        "provider": str(cfg.get("provider") or "none").lower(),
        "voice": str(cfg.get("voice") or ""),
        "engines": [
            {"id": "openai", "available": bool(_api_key(_key_name("openai", cfg)))},
            {"id": "elevenlabs", "available": bool(_api_key(_key_name("elevenlabs", cfg)))},
        ],
    }


def audio(text: str) -> bytes:
    """``text`` as MP3 with the provider chosen in Settings → Voice; raises :class:`SpeechError` with the reason."""
    cfg = dict(_read_tts_cfg())
    provider = (cfg.get("provider") or "none").lower()
    path = _make(provider, text, cfg)
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError as exc:
        raise SpeechError("file", f"The audio could not be read back: {exc}", zh=f"无法读取生成的音频：{exc}") from exc
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
