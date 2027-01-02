"""Speech to text for the composer's voice input.

The browser records 16 kHz mono WAV, cuts it at pauses and posts each
phrase to ``POST /api/voice/transcribe``; this module turns one phrase
into text with the engine chosen in Settings → Voice. The Meetings
application transcribes its 30-second chunks through
:func:`transcribe_segments`, which keeps each phrase's time.

Engines (one function each, same signature):

* ``openai`` — ``/v1/audio/transcriptions`` with the OpenAI provider key.
* ``groq``   — Groq's OpenAI-compatible transcription endpoint (Whisper).
* ``local``  — whisper.cpp on this computer. Audio never leaves the
  machine. Its ``whisper-cli`` is used when installed; otherwise
  pywhispercpp (whisper.cpp as a Python extension, about 5 MB) is
  installed beside the runtime on first use and run in a process of its
  own (``whisper_runner``). The ggml model is downloaded into the state
  directory on first use as well.

``auto`` picks a local engine whose model is already downloaded, then
OpenAI, then Groq, then a local engine that still has to download.
"""
from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from openprogram.host._platform.language import tr
from openprogram.runtime.speech_link import TranscriptionError
from openprogram.host._platform.filesystem import replace_file
from openprogram.state.extra_packages import NUMPY, ExtraPackages

ENGINES = ("openai", "groq", "local")
CLOUD_ENGINES = frozenset({"openai", "groq"})
CLOUD_CONSENT_PROVIDERS = frozenset({"openai", "groq", "elevenlabs"})
CLOUD_POLICIES = ("local_only", "ask_before_cloud", "cloud_allowed")
LANGUAGES = ("auto", "zh", "en", "ja", "ko", "fr", "de", "es")

DEFAULT_MODELS = {
    "openai": "gpt-4o-mini-transcribe",
    "groq": "whisper-large-v3-turbo",
    "local": "large-v3-turbo-q5_0",
}

_API_BASES = {
    "openai": "https://api.openai.com/v1",
    "groq": "https://api.groq.com/openai/v1",
}

# One phrase is a few seconds; a 10-minute cap keeps a stuck recording
# from posting hundreds of megabytes.
MAX_AUDIO_BYTES = 20 * 1024 * 1024

# Whisper writes Chinese in traditional characters unless the context
# leans simplified; a short prompt in the target script fixes that.
_LANGUAGE_PROMPTS = {"zh": "以下是普通话的句子，使用简体中文。"}

#: whisper.cpp as a Python extension, for a computer without ``whisper-cli``.
#: PyPI has wheels for macOS arm64, Linux and Windows; none for Intel Macs.
LOCAL_PACKAGES = ExtraPackages(
    "whisper", ("pywhispercpp==1.5.1",), ("pywhispercpp",), timeout_s=600, needs=(NUMPY,))
_LOCAL_PACKAGES_LOCK = threading.Lock()

_LOCAL_CLI_NAMES = ("whisper-cli", "whisper-cpp")
_LOCAL_CLI_DIRS = ("/opt/homebrew/bin", "/usr/local/bin")
#: The model repository's commit: a later change there reaches no one until a version pins it.
_MODEL_REVISION = "5359861c739e955e79d9a303bcbc70fb988958b1"
_MODEL_URL = f"https://huggingface.co/ggerganov/whisper.cpp/resolve/{_MODEL_REVISION}/ggml-{{model}}.bin"


class VoiceError(TranscriptionError):
    """A phrase that was not transcribed. The message says why, and ``zh`` says it in Chinese; ``code`` lets a page
    say it in its own words.

    The codes are ``no_engine``, ``no_key``, ``key_refused``, ``limit``, ``unreachable``, ``too_long``,
    ``download``, ``slow`` and ``local``; ``service`` names the company asked, where there is one.
    """

    def __init__(self, message: str, code: str = "", service: str = "", *, zh: str = "") -> None:
        super().__init__(message, zh=zh)
        self.code = code
        self.service = service


@dataclass(frozen=True)
class VoiceSettings:
    engine: str = "auto"
    language: str = "auto"
    model: str = ""


def model_for(engine: str, settings: VoiceSettings) -> str:
    """The model override applies only to the engine it was chosen for."""
    if settings.engine == engine and settings.model:
        return settings.model
    return DEFAULT_MODELS[engine]


def read_settings() -> VoiceSettings:
    try:
        from openprogram.state.user.config import read_config
        cfg = (read_config().get("voice") or {})
    except Exception:
        cfg = {}
    engine = cfg.get("engine") if cfg.get("engine") in ("auto", *ENGINES) else "auto"
    language = cfg.get("language") if cfg.get("language") in LANGUAGES else "auto"
    model = cfg.get("model") if isinstance(cfg.get("model"), str) else ""
    return VoiceSettings(engine=engine, language=language, model=model.strip())


def read_cloud_policy(*, default_when_unset: str = "ask_before_cloud") -> tuple[str, frozenset[str]]:
    """Return ``(cloud_policy, approved_providers)`` from user config.

    Defaults to ``"ask_before_cloud"`` across STT, TTS, Meetings, and audio
    ingestion, matching ``voice.cloud_policy`` in ``state/settings.py``.
    """
    try:
        from openprogram.state.user.config import read_config
        cfg = (read_config().get("voice") or {})
    except Exception:
        cfg = {}
    raw_policy = cfg.get("cloud_policy")
    policy = raw_policy if raw_policy in CLOUD_POLICIES else default_when_unset
    raw_approved = cfg.get("cloud_approved_providers")
    approved = frozenset(
        str(item).strip().lower()
        for item in (raw_approved if isinstance(raw_approved, list) else ())
        if isinstance(item, str) and str(item).strip()
    )
    return policy, approved


def approve_cloud_provider(provider: str) -> list[str]:
    """Persist explicit user approval for a cloud speech/TTS provider under ``ask_before_cloud``."""
    norm = str(provider or "").strip().lower()
    if norm not in CLOUD_CONSENT_PROVIDERS:
        raise ValueError(f"unsupported cloud speech provider: {provider!r}")
    from openprogram.state.user.config import update_config

    updated: list[str] = []

    def _mutate(cfg: dict[str, Any]) -> None:
        voice_cfg = dict(cfg.get("voice") or {})
        existing = [
            str(x).strip().lower()
            for x in (voice_cfg.get("cloud_approved_providers") or [])
            if isinstance(x, str) and str(x).strip()
        ]
        if norm not in existing:
            existing.append(norm)
        voice_cfg["cloud_approved_providers"] = existing
        cfg["voice"] = voice_cfg
        updated[:] = existing

    update_config(_mutate)
    return updated


def _service_name(engine: str) -> str:
    return {"openai": "OpenAI", "groq": "Groq", "elevenlabs": "ElevenLabs"}.get(engine, engine)


def _check_cloud_allowed(
    engine: str,
    settings: VoiceSettings,
    *,
    cloud_policy: str | None,
    approved: frozenset[str],
    allow_cloud_once: bool = False,
) -> None:
    """Enforce ``voice.cloud_policy`` independently of engine selection."""
    del settings
    if engine not in CLOUD_ENGINES:
        return
    service = _service_name(engine)
    if cloud_policy == "local_only":
        raise VoiceError(
            f"Cloud speech recognition ({service}) is disabled by voice.cloud_policy=local_only. "
            "Use local whisper.cpp or change the privacy policy in Settings → Voice.",
            "cloud_blocked",
            service,
            zh=f"当前隐私策略为“仅本机处理”，已阻止将音频发送至 {service}。请使用本机 whisper.cpp，或在“设置 → 语音”中修改隐私策略。",
        )
    if cloud_policy == "ask_before_cloud":
        if allow_cloud_once or engine in approved:
            return
        raise VoiceError(
            f"{service} may not receive audio yet (voice.cloud_policy=ask_before_cloud). Voice input in a chat asks for "
            "the permission; or choose Allow cloud or the local engine in Settings → Voice.",
            "cloud_consent_required",
            service,
            zh=f"还没有允许把音频发送给 {service}（当前策略：云端前询问）。在聊天里使用语音输入时会询问；也可以在“设置 → 语音”中选择“允许云端”或本机引擎。",
        )


# ---------------------------------------------------------------- engines


def _provider_key(provider_id: str) -> str | None:
    try:
        from openprogram.models.auth.env_api_keys import resolve_provider_key
        return resolve_provider_key(provider_id)
    except Exception:
        return None


def local_cli() -> str | None:
    """Path of whisper.cpp's command-line tool, or None."""
    for name in _LOCAL_CLI_NAMES:
        found = shutil.which(name)
        if found:
            return found
        for folder in _LOCAL_CLI_DIRS:
            candidate = Path(folder) / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return None


def local_package_offered() -> bool:
    """Whether pywhispercpp has a wheel for this computer."""
    return not (sys.platform == "darwin" and platform.machine() == "x86_64")


def local_package_installed() -> bool:
    return LOCAL_PACKAGES.available()


def local_runnable() -> bool:
    """Whether whisper.cpp is here, as ``whisper-cli`` or as the installed package."""
    return bool(local_cli()) or local_package_installed()


def local_offered() -> bool:
    """Whether the local engine can run here, once what it lacks is downloaded."""
    return local_runnable() or local_package_offered()


def install_local_package(progress: Callable[[float], None] | None = None) -> None:
    """Install pywhispercpp once, even when phrases arrive together."""
    if local_runnable():
        return
    if not local_package_offered():
        raise VoiceError("whisper.cpp is not installed. Install it with "
                         "`brew install whisper-cpp`, or pick another engine in Settings → Voice.", "no_engine",
                         zh="没有安装 whisper.cpp。请用 `brew install whisper-cpp` 安装，或在“设置 → 语音”中选择其他引擎。")
    with _LOCAL_PACKAGES_LOCK:
        if local_runnable():
            return
        _announce_download()
        try:
            LOCAL_PACKAGES.install()
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            raise VoiceError(f"Could not download whisper.cpp: {exc}", "download", zh=f"无法下载 whisper.cpp：{exc}") from exc
        finally:
            _announce_download()
    if progress is not None:
        progress(1.0)


def local_package_downloading() -> bool:
    return _LOCAL_PACKAGES_LOCK.locked()


def remove_local_package() -> None:
    """Delete pywhispercpp; a ``whisper-cli`` the user installed is not ours to touch."""
    with _LOCAL_PACKAGES_LOCK:
        LOCAL_PACKAGES.remove()


def local_models_dir() -> Path:
    """Where every downloaded Whisper model is kept."""
    from openprogram.state.paths import get_state_dir
    return get_state_dir() / "voice" / "models"


def local_model_path(model: str) -> Path:
    return local_models_dir() / f"ggml-{model}.bin"


#: Download sizes of whisper.cpp's published models, for Settings > Features.
#: What each model at :data:`_MODEL_REVISION` hashes to (its Git LFS object id).
LOCAL_MODEL_SHA256 = {
    "tiny": "be07e048e1e599ad46341c8d2a135645097a538221678b7acdd1b1919c6e1b21",
    "base": "60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe",
    "small": "1be3a9b2063867b937e64e2ec7483364a79917e157fa98c5d94b5c1fffea987b",
    "medium": "6c14d5adee5f86394037b4e4e8b59f1673b6cee10e3cf0b11bbdbee79c156208",
    "large-v3": "64d182b440b98d5203c4f9bd541544d84c605196c4f7b845dfa11fb23594d1e2",
    "large-v3-turbo": "1fc70f774d38eb169993ac391eea357ef47c88757ef72ee5943879b7e8e2bc69",
    "large-v3-turbo-q5_0": "394221709cd5ad1f40c46e6031ca61bce88931e6e088c188294c6d5a55ffa7e2",
    "large-v3-turbo-q8_0": "317eb69c11673c9de1e1f0d459b253999804ec71ac4c23c17ecf5fbe24e259a1",
}
LOCAL_MODEL_SIZES = {
    "tiny": 75, "base": 142, "small": 466, "medium": 1500,
    "large-v3": 2900, "large-v3-turbo": 1600,
    "large-v3-turbo-q5_0": 547, "large-v3-turbo-q8_0": 834,
}


def remove_local_models() -> None:
    """Delete every downloaded Whisper model, waiting for a download in progress."""
    with _DOWNLOAD_LOCKS_GUARD:
        locks = list(_DOWNLOAD_LOCKS.values())
    for lock in locks:
        lock.acquire()
    try:
        folder = local_models_dir()
        if folder.exists():
            shutil.rmtree(folder)
    finally:
        for lock in locks:
            lock.release()


_DOWNLOAD_LOCKS: dict[str, threading.Lock] = {}
_DOWNLOAD_LOCKS_GUARD = threading.Lock()
#: How far each model being downloaded now is, 0 to 1.
_FRACTIONS: dict[str, float] = {}


def _download_lock(model: str) -> threading.Lock:
    with _DOWNLOAD_LOCKS_GUARD:
        return _DOWNLOAD_LOCKS.setdefault(model, threading.Lock())


def download_local_model(model: str, progress: Callable[[float], None] | None = None) -> Path:
    """The model file, downloading it once even when phrases arrive together.

    One lock per model: the first caller downloads into its own temporary
    file and moves it into place; the others wait and find it there.
    """
    target = local_model_path(model)
    if target.is_file() and target.stat().st_size > 0:
        return target
    with _download_lock(model):
        if target.is_file() and target.stat().st_size > 0:
            return target
        _announce_download()
        shown = [0.0]

        def follow(done: float) -> None:
            # Kept for Settings > Features, which shows a download voice input started.
            _FRACTIONS[model] = done
            if done - shown[0] >= 0.05:
                shown[0] = done
                _announce_download()
            if progress is not None:
                progress(done)
        try:
            _fetch_model(model, target, follow)
        except VoiceError:
            raise
        except Exception as exc:
            raise VoiceError(f"Could not download the Whisper model {model}: {exc}", "download",
                             zh=f"无法下载 Whisper 模型 {model}：{exc}") from exc
        finally:
            _FRACTIONS.pop(model, None)
            _announce_download()
    return target


def download_fraction(model: str) -> float | None:
    """How far this process's download of ``model`` is, or ``None`` when none reported yet."""
    return _FRACTIONS.get(model)


def downloading(model: str) -> bool:
    """Whether this process is downloading ``model`` now, for whatever asked for it."""
    with _DOWNLOAD_LOCKS_GUARD:
        lock = _DOWNLOAD_LOCKS.get(model)
    return lock is not None and lock.locked()


def _announce_download() -> None:
    """Tell an open Settings > Features page that a download started or ended."""
    from openprogram.host._platform import changes
    changes.signal("settings")


def _fetch_model(model: str, target: Path, progress: Callable[[float], None] | None = None) -> None:
    import httpx

    target.parent.mkdir(parents=True, exist_ok=True)
    fh = tempfile.NamedTemporaryFile(dir=target.parent, prefix=f"{target.name}.",
                                     suffix=".part", delete=False)
    partial = Path(fh.name)
    try:
        with fh:
            try:
                with httpx.stream("GET", _MODEL_URL.format(model=model),
                                  follow_redirects=True, timeout=120) as response:
                    if response.status_code != 200:
                        raise VoiceError(f"Could not download the Whisper model {model} "
                                         f"(HTTP {response.status_code}).", "download",
                                         zh=f"无法下载 Whisper 模型 {model}（HTTP {response.status_code}）。")
                    # Content-Length counts encoded bytes; compare only unencoded bodies.
                    encoded = response.headers.get("content-encoding", "identity") != "identity"
                    expected = None if encoded else response.headers.get("content-length")
                    written = 0
                    digest = hashlib.sha256()
                    total = int(expected) if expected and expected.isdigit() else 0
                    for chunk in response.iter_bytes(1 << 20):
                        fh.write(chunk)
                        digest.update(chunk)
                        written += len(chunk)
                        if progress is not None and total:
                            progress(written / total)
            except httpx.HTTPError as exc:
                raise VoiceError(f"Could not download the Whisper model {model}: {exc}", "download",
                                 zh=f"无法下载 Whisper 模型 {model}：{exc}") from exc
        if expected and expected.isdigit() and written != int(expected):
            raise VoiceError(f"The Whisper model {model} download was incomplete "
                             f"({written} of {expected} bytes). Try again.", "download",
                             zh=f"Whisper 模型 {model} 的下载不完整（{written} / {expected} 字节）。请重试。")
        if written == 0:
            raise VoiceError(f"The Whisper model {model} download was empty. Try again.", "download",
                             zh=f"下载的 Whisper 模型 {model} 是空文件。请重试。")
        wanted = LOCAL_MODEL_SHA256.get(model)
        if wanted and digest.hexdigest() != wanted:
            raise VoiceError(f"The Whisper model {model} that was downloaded is not the one this "
                             "version was checked with. Try again.", "download",
                             zh=f"下载的 Whisper 模型 {model} 不是这个版本检查过的文件。请重试。")
        replace_file(partial, target)
    finally:
        partial.unlink(missing_ok=True)


def _run_local(
    audio: bytes,
    *,
    model: str,
    language: str,
    timed: bool,
    timeout_s: float = 300.0,
    cancel_event: Any = None,
) -> str:
    """whisper.cpp's output for one WAV file: plain text, or ``[from --> to]`` lines."""
    import contextlib
    import time

    if cancel_event is not None and cancel_event.is_set():
        raise VoiceError("Local transcription was cancelled.", "cancelled", zh="本地语音识别已取消。")
    cli = local_cli()
    if not cli:
        install_local_package()
    model_file = download_local_model(model)
    if cancel_event is not None and cancel_event.is_set():
        raise VoiceError("Local transcription was cancelled.", "cancelled", zh="本地语音识别已取消。")
    prompt = _LANGUAGE_PROMPTS.get(language, "")
    with tempfile.TemporaryDirectory(prefix="openprogram-voice-") as tmp:
        wav = Path(tmp) / "phrase.wav"
        wav.write_bytes(audio)
        if cli:
            argv = [cli, "-m", str(model_file), "-f", str(wav), "-np", "-l", language]
            if not timed:
                argv.append("-nt")
            if prompt:
                argv += ["--prompt", prompt]
        else:
            argv = [sys.executable, "-I", "-m", "openprogram.interfaces.speech.whisper_runner",
                    os.pathsep.join(map(str, LOCAL_PACKAGES.paths())), str(model_file), str(wav), language, "1" if timed else "0"]
            if prompt:
                argv.append(prompt)
        if cancel_event is None and timeout_s == 300.0:
            try:
                done = subprocess.run(argv, capture_output=True, encoding="utf-8", errors="replace", timeout=300)
            except subprocess.TimeoutExpired as exc:
                raise VoiceError("Local transcription took longer than 5 minutes.", "slow", zh="本地语音识别的时间超过 5 分钟。") from exc
            returncode, stdout, stderr = done.returncode, done.stdout, done.stderr
        else:
            out_path = Path(tmp) / "stdout.txt"
            err_path = Path(tmp) / "stderr.txt"
            with out_path.open("wb") as out_f, err_path.open("wb") as err_f:
                proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out_f, stderr=err_f)
                deadline = time.monotonic() + max(1.0, float(timeout_s))
                try:
                    while proc.poll() is None:
                        if cancel_event is not None and cancel_event.is_set():
                            proc.terminate()
                            try:
                                proc.wait(timeout=3)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                with contextlib.suppress(subprocess.TimeoutExpired):
                                    proc.wait(timeout=3)
                            raise VoiceError("Local transcription was cancelled.", "cancelled", zh="本地语音识别已取消。")
                        if time.monotonic() >= deadline:
                            proc.terminate()
                            try:
                                proc.wait(timeout=3)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                with contextlib.suppress(subprocess.TimeoutExpired):
                                    proc.wait(timeout=3)
                            raise VoiceError(
                                f"Local transcription took longer than {int(timeout_s)} seconds.",
                                "slow",
                                zh=f"本地语音识别超过 {int(timeout_s)} 秒。",
                            )
                        time.sleep(0.05)
                    returncode = proc.returncode
                except BaseException:
                    if proc.poll() is None:
                        proc.kill()
                        with contextlib.suppress(subprocess.TimeoutExpired):
                            proc.wait(timeout=3)
                    raise
            stdout = out_path.read_text(encoding="utf-8", errors="replace")
            stderr = err_path.read_text(encoding="utf-8", errors="replace")
    if returncode != 0:
        tail = (stderr or stdout).strip().splitlines()[-1:] or ["no output"]
        raise VoiceError(f"whisper.cpp failed: {tail[0]}", "local", zh=f"whisper.cpp 运行失败：{tail[0]}")
    return stdout


def _transcribe_local(audio: bytes, *, model: str, language: str) -> str:
    out = _run_local(audio, model=model, language=language, timed=False)
    return " ".join(line.strip() for line in out.splitlines() if line.strip())


_TIMED_LINE = re.compile(
    r"^\[(\d+):(\d+):(\d+)[.,](\d+)\s*-->\s*(\d+):(\d+):(\d+)[.,](\d+)\]\s*(.*)$")


def _ms(h: str, m: str, s: str, frac: str) -> int:
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + int((frac + "000")[:3])


def parse_timed_lines(output: str) -> list[dict[str, Any]]:
    """whisper.cpp's ``[00:00:01.000 --> 00:00:04.200]  text`` lines as segments."""
    segments = []
    for line in output.splitlines():
        found = _TIMED_LINE.match(line.strip())
        if not found:
            continue
        text = found.group(9).strip()
        if text:
            segments.append({"start_ms": _ms(*found.group(1, 2, 3, 4)),
                             "end_ms": _ms(*found.group(5, 6, 7, 8)), "text": text})
    return segments


def _segments_local(
    audio: bytes,
    *,
    model: str,
    language: str,
    timeout_s: float = 300.0,
    cancel_event: Any = None,
) -> list[dict[str, Any]]:
    return parse_timed_lines(
        _run_local(audio, model=model, language=language, timed=True, timeout_s=timeout_s, cancel_event=cancel_event)
    )


def wav_duration_ms(audio: bytes) -> int:
    """Length of a WAV recording from actual PCM bytes, or 0 when not WAV.

    Computes duration from the actual PCM payload read rather than trusting
    ``reader.getnframes()``, because streamed WAVs from ``ffmpeg pipe:1`` write
    ``0xFFFFFFFF`` in the RIFF/data headers (which makes ``getnframes()`` report
    2^31-1 frames / ~37 hours).
    """
    import io
    import wave
    try:
        with wave.open(io.BytesIO(audio)) as reader:
            frames = reader.readframes(reader.getnframes())
            width = reader.getsampwidth()
            channels = reader.getnchannels() or 1
            rate = reader.getframerate() or 16000
            return int(len(frames) / max(1, width * channels) * 1000 / rate)
    except (wave.Error, EOFError):
        return 0


def _request_http(engine: str, audio: bytes, *, model: str, language: str, response_format: str) -> dict:
    import httpx

    key = _provider_key(engine)
    name = "OpenAI" if engine == "openai" else "Groq"
    if not key:
        raise VoiceError(f"No {name} API key. Add one in Settings → Model Services, "
                         "or pick another engine in Settings → Voice.", "no_key", name,
                         zh=f"没有 {name} API 密钥。请在“设置 → 模型服务”中添加，或在“设置 → 语音”中选择其他引擎。")
    data: dict[str, Any] = {"model": model, "response_format": response_format}
    if language != "auto":
        data["language"] = language
    if language in _LANGUAGE_PROMPTS:
        data["prompt"] = _LANGUAGE_PROMPTS[language]
    from openprogram.host.security.safe_http import safe_client
    from openprogram.host.security.url_policy import URLPolicyError

    try:
        with safe_client("tool.voice_api.fixed", timeout=120) as client:
            response = client.post(
                f"{_API_BASES[engine]}/audio/transcriptions",
                headers={"Authorization": f"Bearer {key}"},
                data=data,
                files={"file": ("phrase.wav", audio, "audio/wav")},
            )
    except (httpx.HTTPError, URLPolicyError) as exc:
        raise VoiceError(f"Transcription request failed: {exc}", "unreachable", name, zh=f"语音识别请求失败：{exc}") from exc
    if response.status_code != 200:
        try:
            detail = response.json().get("error", {}).get("message") or response.text
        except Exception:
            detail = response.text
        code = {401: "key_refused", 403: "key_refused", 402: "limit", 429: "limit"}.get(response.status_code, "")
        raise VoiceError(f"Transcription failed (HTTP {response.status_code}): {detail[:300]}", code, name,
                         zh=f"语音识别失败（HTTP {response.status_code}）：{detail[:300]}")
    return response.json()


def _transcribe_http(engine: str, audio: bytes, *, model: str, language: str) -> str:
    body = _request_http(engine, audio, model=model, language=language, response_format="json")
    return str(body.get("text") or "").strip()


def _segments_http(engine: str, audio: bytes, *, model: str, language: str) -> list[dict[str, Any]]:
    """Whisper models answer ``verbose_json`` with timed segments; the
    ``gpt-4o-*-transcribe`` models only with text, which becomes one segment."""
    if model.startswith("whisper"):
        body = _request_http(engine, audio, model=model, language=language, response_format="verbose_json")
        segments = [{"start_ms": int(float(row.get("start") or 0) * 1000),
                     "end_ms": int(float(row.get("end") or 0) * 1000),
                     "text": str(row.get("text") or "").strip()}
                    for row in body.get("segments") or []]
        segments = [row for row in segments if row["text"]]
        text = str(body.get("text") or "").strip()
        if segments or not text:
            return segments
    else:
        text = _transcribe_http(engine, audio, model=model, language=language)
    return [{"start_ms": 0, "end_ms": wav_duration_ms(audio), "text": text}] if text else []


_RUNNERS: dict[str, Callable[..., str]] = {
    "openai": lambda audio, **kw: _transcribe_http("openai", audio, **kw),
    "groq": lambda audio, **kw: _transcribe_http("groq", audio, **kw),
    "local": _transcribe_local,
}

_SEGMENT_RUNNERS: dict[str, Callable[..., list[dict[str, Any]]]] = {
    "openai": lambda audio, **kw: _segments_http("openai", audio, **kw),
    "groq": lambda audio, **kw: _segments_http("groq", audio, **kw),
    "local": _segments_local,
}


# ---------------------------------------------------------------- selection


def engine_status(settings: VoiceSettings | None = None) -> list[dict[str, Any]]:
    """Per-engine availability, in the order ``auto`` tries them."""
    settings = settings or read_settings()
    offered = local_offered()
    local_model = model_for("local", settings)
    model_ready = local_model_path(local_model).is_file()
    return [
        {"id": "openai", "available": bool(_provider_key("openai")),
         "detail": tr("API key set", "已设置 API 密钥") if _provider_key("openai") else tr("no API key", "没有 API 密钥")},
        {"id": "groq", "available": bool(_provider_key("groq")),
         "detail": tr("API key set", "已设置 API 密钥") if _provider_key("groq") else tr("no API key", "没有 API 密钥")},
        {"id": "local", "available": offered,
         "detail": (tr("model ready", "模型已就绪") if model_ready and local_runnable()
                    else tr(f"downloads ggml-{local_model}.bin on first use",
                            f"第一次使用时下载 ggml-{local_model}.bin") if local_runnable()
                    else tr(f"downloads whisper.cpp and ggml-{local_model}.bin on first use",
                            f"第一次使用时下载 whisper.cpp 和 ggml-{local_model}.bin"))
         if offered else tr("whisper.cpp not installed", "没有安装 whisper.cpp"),
         "model_ready": model_ready and local_runnable(),
         # What the first phrase waits for: the size in MB, and how far a download in progress is (0 to 1).
         "download_mb": 0 if model_ready else LOCAL_MODEL_SIZES.get(local_model, 0),
         "progress": download_fraction(local_model)},
    ]


def resolve_engine(
    settings: VoiceSettings | None = None,
    *,
    cloud_policy: str | None = None,
) -> str | None:
    settings = settings or read_settings()
    policy = cloud_policy
    if policy is None:
        policy, _approved = read_cloud_policy()
    status = {row["id"]: row for row in engine_status(settings)}
    if settings.engine != "auto":
        if policy == "local_only" and settings.engine in CLOUD_ENGINES:
            return None
        return settings.engine
    if status["local"]["available"] and status["local"]["model_ready"]:
        return "local"
    order = ("local",) if policy == "local_only" else ("openai", "groq", "local")
    for engine in order:
        if status[engine]["available"]:
            return engine
    return None


def _read_audio_ingestion_settings() -> dict[str, Any]:
    try:
        from openprogram.state.user.config import read_config
        cfg = (read_config().get("voice") or {})
    except Exception:
        cfg = {}
    auto_voice = cfg.get("auto_transcribe_voice_messages")
    if not isinstance(auto_voice, bool):
        auto_voice = True
    max_mins = cfg.get("max_auto_transcribe_minutes")
    if type(max_mins) is not int or not 1 <= max_mins <= 240:
        max_mins = 30
    mode = cfg.get("audio_attachment_mode")
    if mode not in ("auto", "transcribe", "native", "path_only"):
        mode = "auto"
    return {
        "auto_transcribe_voice_messages": auto_voice,
        "max_auto_transcribe_minutes": max_mins,
        "audio_attachment_mode": mode,
    }


def status() -> dict[str, Any]:
    settings = read_settings()
    policy, approved = read_cloud_policy()
    engine = resolve_engine(settings, cloud_policy=policy)
    return {
        "engine": settings.engine,
        "language": settings.language,
        "model": settings.model,
        "cloud_policy": policy,
        "cloud_approved_providers": sorted(approved),
        **_read_audio_ingestion_settings(),
        "resolved_engine": engine,
        "resolved_model": model_for(engine, settings) if engine else "",
        "engines": engine_status(settings),
        "default_models": DEFAULT_MODELS,
    }


def _engine_for(
    audio: bytes,
    *,
    cloud_policy: str | None = None,
    default_cloud_policy: str = "ask_before_cloud",
    allow_cloud_once: bool = False,
) -> tuple[str, str, VoiceSettings]:
    if len(audio) > MAX_AUDIO_BYTES:
        raise VoiceError("The recording is too long to transcribe in one piece.", "too_long", zh="录音太长，不能一次识别。")
    settings = read_settings()
    cfg_policy, approved = read_cloud_policy(default_when_unset=default_cloud_policy)
    policy = cloud_policy if cloud_policy in CLOUD_POLICIES else cfg_policy
    if policy == "local_only" and settings.engine in CLOUD_ENGINES:
        _check_cloud_allowed(settings.engine, settings, cloud_policy=policy, approved=approved, allow_cloud_once=False)
    engine = resolve_engine(settings, cloud_policy=policy)
    if engine is None:
        if policy == "local_only":
            raise VoiceError(
                "Local speech recognition is unavailable and cloud engines are blocked by voice.cloud_policy=local_only.",
                "cloud_blocked",
                "",
                zh="本机语音识别不可用，且当前隐私策略“仅本机处理”禁止使用云端服务。",
            )
        raise VoiceError("No speech engine is set up. Add an OpenAI or Groq key in "
                         "Settings → Model Services, or install whisper.cpp.", "no_engine",
                         zh="没有设置语音识别引擎。请在“设置 → 模型服务”中添加 OpenAI 或 Groq 密钥，或安装 whisper.cpp。")
    _check_cloud_allowed(
        engine,
        settings,
        cloud_policy=policy,
        approved=approved,
        allow_cloud_once=allow_cloud_once,
    )
    return engine, model_for(engine, settings), settings


def _normalize_language(language: str | None) -> str:
    """Normalize an explicit language code (e.g. ``EN`` or ``zh-CN``), else ``auto``."""
    code = (language or "").strip().lower().split("-", 1)[0].split("_", 1)[0]
    return code if re.fullmatch(r"[a-z]{2,3}", code) else "auto"


def transcribe(audio: bytes, *, language: str | None = None) -> dict[str, str]:
    """Text of one recorded phrase, with the engine and model that made it."""
    if not audio:
        return {"text": "", "engine": "", "model": ""}
    engine, model, settings = _engine_for(audio)
    resolved_language = settings.language if language is None else _normalize_language(language)
    text = _RUNNERS[engine](audio, model=model, language=resolved_language)
    return {"text": text, "engine": engine, "model": model}


def transcribe_segments(audio: bytes, language: str = "auto") -> dict[str, Any]:
    """Timed segments of one WAV recording (a meeting chunk), with the
    engine and model that made them: ``{"segments": [{"start_ms",
    "end_ms", "text"}], "engine", "model"}``.

    The language is the caller's, not Settings → Voice's: a meeting
    detects it (``auto``) unless one was given when it started, since a
    voice-input language forced onto a call in another language makes
    Whisper invent text in the wrong one.
    """
    if not audio:
        return {"segments": [], "engine": "", "model": ""}
    engine, model, _settings = _engine_for(audio)
    segments = _SEGMENT_RUNNERS[engine](audio, model=model, language=_normalize_language(language))
    return {"segments": segments, "engine": engine, "model": model}
