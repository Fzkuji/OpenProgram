"""Telling apart the speakers of one recording.

:func:`run` diarizes a track given as its chunks in order, each a WAV
with its offset on the recording's clock, with sherpa-onnx's offline
speaker diarization (pyannote segmentation-3.0 plus 3D-Speaker's CAM++
embedding model, both ONNX) and answers speaker turns on that clock:
``(start_ms, end_ms, speaker)``, the speakers numbered as the clustering
found them. Matching turns to transcribed text is the caller's.

The number of speakers is not known, so clustering uses a distance
threshold rather than a fixed count. ``sherpa-onnx`` is not in the
packaged runtime: it is installed on demand into ``<state>/extras/speakers``
(:mod:`openprogram.state.extra_packages`; a development install may carry it
through the ``meetings`` extra) and imported only here, only when a recording
is diarized. The two models are downloaded into
``<state>/models/diarization/`` from sherpa-onnx's GitHub releases. Both come
on first use, or ahead of it from Settings > Features. When either cannot be
had, :func:`run` raises :class:`Unavailable` (``not_installed`` / ``no_model``).
"""
from __future__ import annotations

import hashlib
import io
import os
import shutil
import tarfile
import tempfile
import threading
import wave
from pathlib import Path
from typing import Callable, Iterable
from openprogram.host._platform.language import explained
from openprogram.host._platform.filesystem import replace_file
from openprogram.state.extra_packages import NUMPY, ExtraPackages

RATE = 16000
#: Clustering distance: smaller finds more speakers, larger fewer. With the CAM++ embeddings
#: 0.6 to 0.75 finds the right speakers on every recording tried: pyannote's AMI meeting
#: excerpt (two people talking over each other, 91% of speech labelled right), sherpa-onnx's
#: four-speaker test recording, a two-voice recording and four synthesized voices; 0.8 merges
#: two of the four Chinese speakers. The top of that range splits one person into two numbers
#: least often on a four-person AMI meeting heard through a conference call (Opus, noise
#: suppression) and through plain playback: seven numbered voices at 0.65, five at 0.75.
#: The model is 3D-Speaker's bilingual (zh/en) CAM++; the ERes2Net zh-cn model sherpa-onnx's
#: example uses merged the AMI pair into one speaker at every threshold above 0.7.
CLUSTER_THRESHOLD = 0.75
#: ONNX threads for segmentation and embeddings (four are about three times faster than one).
THREADS = max(1, min(4, os.cpu_count() or 1))

_RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download"
SEGMENTATION_URL = f"{_RELEASES}/speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2"
SEGMENTATION_FILE = "pyannote-segmentation-3-0.onnx"
EMBEDDING_FILE = "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx"
EMBEDDING_URL = f"{_RELEASES}/speaker-recongition-models/{EMBEDDING_FILE}"
#: What each download must hash to: sherpa-onnx replaces these release files in
#: place (the CAM++ model changed by a byte in November 2026), so a file that
#: differs from the one this version was checked with is refused.
SEGMENTATION_SHA256 = "24615ee884c897d9d2ba09bb4d30da6bb1b15e685065962db5b02e76e4996488"
EMBEDDING_SHA256 = "53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b"

#: A speaker turn on the recording's clock: ``(start_ms, end_ms, speaker)``.
Turn = tuple[int, int, int]


class Unavailable(RuntimeError):
    """Diarization cannot run; ``reason`` is ``not_installed`` or ``no_model``."""

    def __init__(self, reason: str, message: str = "", *, zh: str = ""):
        super().__init__(message or reason)
        self.reason = reason
        self.zh = zh


def models_dir() -> Path:
    from openprogram.state.paths import get_state_dir
    return Path(get_state_dir()) / "models" / "diarization"


#: sherpa-onnx and its native core, about 12 MB to download. Pinned to the
#: version uv.lock names, the one the models and this code were checked with.
PACKAGES = ExtraPackages(
    "speakers", ("sherpa-onnx==2.0.1",), ("sherpa_onnx",), timeout_s=900, needs=(NUMPY,))


def installed() -> bool:
    """Whether sherpa-onnx imports, from the runtime or from its on-demand folder."""
    return PACKAGES.available()


def install_package() -> None:
    """Install sherpa-onnx beside the runtime, once, unless it is already there."""
    with _package_lock:
        if installed():
            return
        _announce_download()
        try:
            PACKAGES.install()
        finally:
            _announce_download()
        if not installed():
            raise explained(RuntimeError("sherpa-onnx was installed but cannot be imported"), "已安装 sherpa-onnx，但无法导入")


# ---------------------------------------------------------------------- models
_download_lock = threading.Lock()
_package_lock = threading.Lock()
#: How far the models being downloaded now are, 0 to 1.
_fraction: list[float | None] = [None]


def _fetch(url: str, target: Path, progress: Callable[[float], None] | None = None,
           sha256: str = "") -> None:
    """``url`` into ``target`` through a temporary file and an atomic rename; refused unless it hashes to ``sha256``."""
    import httpx

    target.parent.mkdir(parents=True, exist_ok=True)
    fh = tempfile.NamedTemporaryFile(dir=target.parent, prefix=f"{target.name}.", suffix=".part", delete=False)
    partial = Path(fh.name)
    try:
        with fh:
            with httpx.stream("GET", url, follow_redirects=True, timeout=120) as response:
                if response.status_code != 200:
                    raise RuntimeError(f"HTTP {response.status_code}")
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
        if written == 0 or (expected and expected.isdigit() and written != int(expected)):
            raise explained(RuntimeError(f"incomplete download ({written} of {expected or '?'} bytes)"),
                            f"下载不完整（{written} / {expected or '?'} 字节）")
        if sha256 and digest.hexdigest() != sha256:
            raise explained(RuntimeError(f"{target.name} is not the file this version was checked with"),
                            f"{target.name} 不是这个版本检查过的文件")
        replace_file(partial, target)
    finally:
        partial.unlink(missing_ok=True)


def _fetch_segmentation(target: Path, progress: Callable[[float], None] | None = None) -> None:
    """The archive's ``model.onnx``, extracted alone into ``target``."""
    archive = target.with_name(target.name + ".tar.bz2")
    _fetch(SEGMENTATION_URL, archive, progress, SEGMENTATION_SHA256)
    try:
        with tarfile.open(archive, "r:bz2") as tar:
            member = next((m for m in tar.getmembers()
                           if m.isfile() and m.name.endswith("/model.onnx")), None)
            if member is None:
                raise explained(RuntimeError("the segmentation archive has no model.onnx"), "分段模型的压缩包中没有 model.onnx")
            source = tar.extractfile(member)
            assert source is not None
            partial = target.with_name(target.name + ".part")
            with source, open(partial, "wb") as out:
                while block := source.read(1 << 20):
                    out.write(block)
            replace_file(partial, target)
    finally:
        archive.unlink(missing_ok=True)


def earlier_models(directory: Path | None = None) -> list[Path]:
    """Files in the models folder this version does not use, such as a model an earlier one picked."""
    directory = directory or models_dir()
    try:
        return sorted(path for path in directory.iterdir()
                      if path.name not in (SEGMENTATION_FILE, EMBEDDING_FILE) and not path.name.endswith(".part"))
    except OSError:
        return []


def models_ready(directory: Path | None = None) -> bool:
    directory = directory or models_dir()
    return all((directory / name).is_file() and (directory / name).stat().st_size > 0
               for name in (SEGMENTATION_FILE, EMBEDDING_FILE))


def download(directory: Path | None = None,
             progress: Callable[[float], None] | None = None) -> tuple[Path, Path]:
    """The two model files, downloading whichever is missing (once, under a lock).

    ``progress`` gets the fraction of both downloads done: the segmentation
    archive is about a fifth of the bytes, the embedding model the rest.
    """
    directory = directory or models_dir()
    segmentation, embedding = directory / SEGMENTATION_FILE, directory / EMBEDDING_FILE
    ready = lambda path: path.is_file() and path.stat().st_size > 0  # noqa: E731
    if ready(segmentation) and ready(embedding) and not earlier_models(directory):
        return segmentation, embedding
    with _download_lock:
        _announce_download()
        shown = [0.0]

        def follow(done: float) -> None:
            # Kept for Settings > Features, which shows a download a meeting started.
            _fraction[0] = done
            if done - shown[0] >= 0.05:
                shown[0] = done
                _announce_download()
            if progress is not None:
                progress(done)
        try:
            if not ready(segmentation):
                _fetch_segmentation(segmentation, lambda done: follow(0.2 * done))
            if not ready(embedding):
                _fetch(EMBEDDING_URL, embedding, lambda done: follow(0.2 + 0.8 * done), EMBEDDING_SHA256)
            for earlier in earlier_models(directory):
                if earlier.is_dir() and not earlier.is_symlink():
                    shutil.rmtree(earlier, ignore_errors=True)
                else:
                    earlier.unlink(missing_ok=True)
        except Exception as exc:
            raise Unavailable("no_model", f"The speaker models could not be downloaded: {exc}",
                              zh=f"无法下载说话人模型：{getattr(exc, 'zh', '') or exc}") from exc
        finally:
            _fraction[0] = None
            _announce_download()
    return segmentation, embedding


def downloading() -> bool:
    """Whether this process is installing sherpa-onnx or downloading the models now."""
    return _download_lock.locked() or _package_lock.locked()


def download_fraction() -> float | None:
    """How far this process's download of the models is, or ``None`` when none reported yet."""
    return _fraction[0]


def _announce_download() -> None:
    """Tell an open Settings > Features page that a download started or ended."""
    from openprogram.host._platform import changes
    changes.signal("settings")


def remove() -> None:
    """Delete the downloaded models and the on-demand sherpa-onnx, waiting for a download in progress."""
    with _package_lock, _download_lock:
        # First: they are refused while a file of theirs is open, and the models then stay too.
        PACKAGES.remove()
        folder = models_dir()
        if folder.exists():
            shutil.rmtree(folder)


# ---------------------------------------------------------------------- audio
def concatenate(chunks: Iterable[tuple[int, bytes]]) -> tuple[bytes, list[tuple[int, int, int]]]:
    """16 kHz mono 16-bit PCM of the chunks in order, and where each one sits.

    Returns the PCM and one ``(concat_ms, t_ms, duration_ms)`` span per
    chunk: where it starts in the concatenation, where on the track's clock.
    """
    pcm = bytearray()
    spans = []
    for t_ms, wav in chunks:
        try:
            with wave.open(io.BytesIO(wav)) as reader:
                if (reader.getframerate(), reader.getnchannels(), reader.getsampwidth()) != (RATE, 1, 2):
                    continue
                frames = reader.readframes(reader.getnframes())
        except (wave.Error, EOFError):
            continue
        if not frames:
            continue
        spans.append((len(pcm) // 2 * 1000 // RATE, int(t_ms), len(frames) // 2 * 1000 // RATE))
        pcm += frames
    return bytes(pcm), spans


def to_track_clock(turns: Iterable[tuple[float, float, int]], spans: list[tuple[int, int, int]]) -> list[Turn]:
    """Turns in seconds of the concatenation as turns in ms on the track's clock.

    A turn that crosses a chunk boundary is split there, so a gap between
    chunks never stretches a turn.
    """
    out = []
    for start_s, end_s, speaker in turns:
        start, end = int(start_s * 1000), int(end_s * 1000)
        for concat_ms, t_ms, duration in spans:
            low, high = max(start, concat_ms), min(end, concat_ms + duration)
            if high > low:
                out.append((t_ms + low - concat_ms, t_ms + high - concat_ms, int(speaker)))
    return sorted(out)


def _sherpa(segmentation: Path, embedding: Path):
    import sherpa_onnx

    config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(model=str(segmentation)),
            num_threads=THREADS,
        ),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(embedding), num_threads=THREADS),
        clustering=sherpa_onnx.FastClusteringConfig(num_clusters=-1, threshold=CLUSTER_THRESHOLD),
        min_duration_on=0.3,
        min_duration_off=0.5,
    )
    if not config.validate():
        raise Unavailable("no_model", "The speaker models are incomplete.", zh="说话人模型不完整。")
    return sherpa_onnx.OfflineSpeakerDiarization(config)


def run(chunks: Iterable[tuple[int, bytes]]) -> list[Turn]:
    """Speaker turns of one track: ``chunks`` are its ``(t_ms, wav)`` in order."""
    try:
        install_package()
    except Exception as exc:
        raise Unavailable("not_installed", f"sherpa-onnx could not be installed: {exc}",
                          zh=f"无法安装 sherpa-onnx：{getattr(exc, 'zh', '') or exc}") from exc
    segmentation, embedding = download()
    import numpy

    pcm, spans = concatenate(chunks)
    if not spans:
        return []
    samples = numpy.frombuffer(pcm, dtype="<i2").astype(numpy.float32) / 32768.0
    diarizer = _sherpa(segmentation, embedding)
    result = diarizer.process(samples).sort_by_start_time()
    return to_track_clock(((r.start, r.end, r.speaker) for r in result), spans)


__all__ = ["CLUSTER_THRESHOLD", "Turn", "Unavailable", "concatenate", "download", "installed", "models_dir",
           "downloading", "install_package", "models_ready", "remove", "run", "to_track_clock"]
