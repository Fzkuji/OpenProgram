"""The signed pointer clients read, and the transport that fetches packs.

Everything lives on one rolling GitHub release, tag ``updates`` (prerelease,
never latest), read only through its download address (:data:`UPDATES_URL`),
never the REST API:

* ``channel.json``: the newest announced release, what installs take;
* ``latest.json``: every publish, daily syncs included, what an App on the
  Preview channel takes (``OPENPROGRAM_UPDATE_POINTER=latest``);
* ``pack-<12 hex>.pack``: the objects, fetched as byte ranges;
* ``runtime-<platform>-<base>.json``: a runtime layer the Release workflow
  built and uploaded, waiting for the publish that names it;
* ``shell-<platform>-<version>.json``: the same for the App shell layer of a
  feature release (macOS and Windows), uploaded by its Release workflow.

A pointer file carries its own signature, so one upload replaces it whole and
a reader never sees a pointer from one publish with another's signature::

    {"signed": "<the pointer's JSON text>", "signature": "<hex Ed25519 of that text>"}

The signed text names which pointer it is, so a ``latest.json`` cannot be
served as ``channel.json``, and ``channel.json`` must be announced::

    {"schema": 2, "pointer": "channel", "sequence": 42, "published_at": "...Z",
     "version": "1.5.1", "announce": true, "build": "<commit12>", "notes": "...",
     "commit": "<40 hex>", "shell_compat": 3,
     "layers": {"code": {"manifest": "<sha256>", "pack": "...", "offset": 0, "length": 9},
                "runtime-macos-arm64": {...}, "shell-macos-arm64": {..., "version": "1.5.0"}},
     "packs": {"pack-....pack": {"bytes": 123, "sha256": "<hex>"}}}

``sequence`` only grows, across both pointers. A client remembers the highest
it has verified (``<runtime>/channel-seen.json``) and refuses a lower one, so a
replayed old pointer cannot take it back to old code. A pointer that is
missing (between the delete and the upload that replace it) reads as nothing
published: the next check finds it.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlparse

from openprogram.host._platform.filesystem import retry_sharing_violation, write_json_atomic
from openprogram.host._platform.runtime_layout import Layout

from . import signing
from .objects import LAYER_NAME, PACK, SHA256, Location, Span
from .repository import ReleaseError

#: Where the update files are. The one place that names it.
UPDATES_URL = "https://github.com/Fzkuji/OpenProgram/releases/download/updates"
UPDATES_TAG = "updates"
ANNOUNCED = "channel.json"
LATEST = "latest.json"
POINTER_VARIABLE = "OPENPROGRAM_UPDATE_POINTER"
BRIDGE_URL_VARIABLE = "OPENPROGRAM_UPDATE_BRIDGE_URL"
BRIDGE_TOKEN_VARIABLE = "OPENPROGRAM_UPDATE_BRIDGE_TOKEN"
SCHEMA = 2
MAX_POINTER_BYTES = 1024 * 1024
SEEN_FILE = "channel-seen.json"
VERSION = re.compile(r"\d+\.\d+\.\d+(\.\d+)?")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_BUILD = re.compile(r"[0-9a-f]{12}")
_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


#: The word each pointer's signed text names itself by.
POINTER_WORDS = {ANNOUNCED: "channel", LATEST: "latest"}


def pointer_name() -> str:
    """``channel.json``, or ``latest.json`` when the environment asks for every publish."""
    return LATEST if os.environ.get(POINTER_VARIABLE, "").strip().lower() in ("latest", LATEST) else ANNOUNCED


def _proxy_status(status: str) -> bool:
    """A code past 599 is no server's answer: a local proxy invents it when its upstream connection fails."""
    return status.isdigit() and int(status) >= 600


_REFRESH_URL_STATUSES = frozenset({"301", "302", "303", "307", "308", "403", "410"})


def _is_retryable_status(status: str, *, allow_partial: bool = False) -> bool:
    return (
        status in ("", "000", "408", "429")
        or (allow_partial and status == "206")
        or status.startswith("5")
        or _proxy_status(status)
    )


@dataclass(frozen=True)
class LayerRef:
    manifest: str
    where: Location


@dataclass(frozen=True)
class Channel:
    """One verified pointer."""

    sequence: int
    published_at: str
    version: str
    announce: bool
    build: str
    notes: str
    commit: str
    shell_compat: int
    layers: dict[str, LayerRef]
    packs: dict[str, dict]
    data: bytes = b""
    signature: bytes = b""
    pointer: str = ""  # Which file it is: ANNOUNCED or LATEST.

    @property
    def name(self) -> str:
        """What it goes by in messages and on disk: the version, or the build for a quiet publish."""
        return self.version if self.announce else f"{self.version}-{self.build}"

    def runtime(self, platform: str) -> LayerRef | None:
        return self.layers.get(f"runtime-{platform}")

    def shell(self, platform: str) -> LayerRef | None:
        """The App shell of ``platform``, on the platforms whose App replaces itself from a layer."""
        return self.layers.get(f"shell-{platform}")


def encode(fields: dict, *, name: str) -> bytes:
    """The signed text of pointer ``name`` (:data:`ANNOUNCED` or :data:`LATEST`)."""
    value = {**fields, "schema": SCHEMA, "pointer": POINTER_WORDS[name]}
    return (json.dumps(value, indent=1, sort_keys=True) + "\n").encode("utf-8")


def seal(data: bytes, key_pem: bytes) -> bytes:
    """The pointer file: the signed text with its signature."""
    return (json.dumps({"signed": data.decode("utf-8"), "signature": signing.sign(data, key_pem).strip()},
                       indent=1) + "\n").encode("utf-8")


def unseal(blob: bytes) -> tuple[bytes, bytes]:
    """The signed text and the signature of a pointer file. Raises :class:`ReleaseError`."""
    if len(blob) > MAX_POINTER_BYTES:
        raise ReleaseError("the update pointer is too large")
    try:
        value = json.loads(blob)
    except ValueError as exc:
        raise ReleaseError(f"the update pointer is unreadable: {exc}") from exc
    if not isinstance(value, dict) or not isinstance(value.get("signed"), str) \
            or not isinstance(value.get("signature"), str):
        raise ReleaseError("this build does not read this update pointer", "这个版本不支持当前的更新指针格式")
    return value["signed"].encode("utf-8"), value["signature"].encode("ascii", "replace")


def open_pointer(blob: bytes, *, name: str, trusted_keys: Iterable[str] | None = None) -> Channel:
    """Check and read the pointer file ``name``. Raises :class:`ReleaseError`."""
    data, signature = unseal(blob)
    return parse(data, signature, name=name, trusted_keys=trusted_keys)


def parse(data: bytes, signature: bytes, *, name: str, trusted_keys: Iterable[str] | None = None) -> Channel:
    """Check the signature, then the fields, of pointer ``name``. Raises :class:`ReleaseError`."""
    if len(data) > MAX_POINTER_BYTES:
        raise ReleaseError("the update pointer is too large")
    signing.verify_signature(data, signature.decode("ascii", "replace"), trusted_keys)
    try:
        value = json.loads(data)
    except ValueError as exc:
        raise ReleaseError(f"the update pointer is unreadable: {exc}") from exc
    if not isinstance(value, dict) or value.get("schema") != SCHEMA:
        raise ReleaseError("this build does not read this update pointer", "这个版本不支持当前的更新指针格式")
    if value.get("pointer") != POINTER_WORDS.get(name):
        raise ReleaseError(f"the signed pointer is {value.get('pointer')!r}, not {name}")
    if name == ANNOUNCED and value.get("announce") is not True:
        raise ReleaseError(f"{ANNOUNCED} names a publish that was not announced")
    sequence, version, commit = value.get("sequence"), value.get("version"), value.get("commit")
    if type(sequence) is not int or sequence <= 0:
        raise ReleaseError("the update pointer has no sequence")
    if not isinstance(version, str) or VERSION.fullmatch(version) is None:
        raise ReleaseError(f"the update pointer names an invalid version: {version!r}")
    if not isinstance(commit, str) or _COMMIT.fullmatch(commit) is None:
        raise ReleaseError("the update pointer names an invalid commit")
    build = value.get("build")
    if not isinstance(build, str) or _BUILD.fullmatch(build) is None or not commit.startswith(build):
        raise ReleaseError("the update pointer names an invalid build")
    published_at, notes = value.get("published_at"), value.get("notes", "")
    if not isinstance(published_at, str) or _TIME.fullmatch(published_at) is None:
        raise ReleaseError("the update pointer has no publication time")
    if type(value.get("announce")) is not bool or not isinstance(notes, str) or len(notes) > 20_000:
        raise ReleaseError("the update pointer is malformed")
    if type(value.get("shell_compat")) is not int:
        raise ReleaseError("the update pointer names no shell contract")
    packs = value.get("packs")
    if not isinstance(packs, dict) or not all(
        PACK.fullmatch(name) and isinstance(info, dict) and type(info.get("bytes")) is int
        and isinstance(info.get("sha256"), str) and SHA256.fullmatch(info["sha256"])
        for name, info in packs.items()
    ):
        raise ReleaseError("the update pointer lists malformed packs")
    layers: dict[str, LayerRef] = {}
    for layer, ref in (value.get("layers") or {}).items():
        if LAYER_NAME.fullmatch(layer) is None or not isinstance(ref, dict):
            raise ReleaseError(f"the update pointer names an invalid layer {layer!r}")
        manifest, pack, offset, length = (ref.get(key) for key in ("manifest", "pack", "offset", "length"))
        if not isinstance(manifest, str) or SHA256.fullmatch(manifest) is None or pack not in packs \
                or type(offset) is not int or type(length) is not int or offset < 0 or length <= 0 \
                or offset + length > packs[pack]["bytes"]:
            raise ReleaseError(f"the update pointer gives layer {layer} a malformed location")
        if layer.startswith("shell-") and VERSION.fullmatch(str(ref.get("version") or "")) is None:
            raise ReleaseError(f"the update pointer gives shell layer {layer} no App version")
        layers[layer] = LayerRef(manifest, Location(pack, offset, length))
    if "code" not in layers:
        raise ReleaseError("the update pointer has no code layer")
    return Channel(
        sequence=sequence, published_at=published_at, version=version, announce=value["announce"],
        build=build, notes=notes, commit=commit, shell_compat=value["shell_compat"], layers=layers,
        packs=packs, data=data, signature=signature, pointer=name,
    )


# --- Rollback protection ----------------------------------------------------------


def _read_seen(layout: Layout) -> dict:
    try:
        data = json.loads((layout.root / SEEN_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def seen_sequence(layout: Layout, pointer: str | None = None) -> int:
    data = _read_seen(layout)
    pointers = data.get("pointers")
    if isinstance(pointers, dict):
        value = pointers.get(pointer or pointer_name())
        return value if type(value) is int else 0
    value = data.get("sequence")
    return value if type(value) is int else 0


def note_seen(layout: Layout, channel: Channel) -> None:
    """Refuse a pointer older than one verified before; remember the newest per pointer."""
    pointer = channel.pointer or pointer_name()
    data = _read_seen(layout)
    raw_pointers = data.get("pointers")
    if isinstance(raw_pointers, dict):
        pointers = {k: v for k, v in raw_pointers.items() if isinstance(k, str) and type(v) is int}
        seen = pointers.get(pointer, 0)
    else:
        pointers = {}
        legacy = data.get("sequence")
        seen = legacy if type(legacy) is int else 0
    if channel.sequence < seen:
        raise ReleaseError(
            f"the published update {channel.sequence} is older than {seen}, which this installation has already "
            "seen; it is refused so old code cannot be pushed back",
            f"发布的更新 {channel.sequence} 早于这一份已经见过的 {seen}；已拒绝，以防止退回旧代码",
        )
    if channel.sequence > seen or pointer not in pointers:
        pointers[pointer] = max(seen, channel.sequence)
        write_json_atomic(layout.root / SEEN_FILE, {"pointers": pointers}, indent=None, trailing_newline=True)


# --- Transports --------------------------------------------------------------------


class Unreachable(ReleaseError):
    """An update file could not be read; unlike a missing one (``None``), nothing is known about it."""


class Transport:
    """Reads update files by name: whole small files, and byte ranges of packs."""

    def small(self, name: str) -> bytes | None:
        """The file, ``None`` when it is not there, or :class:`Unreachable`."""
        raise NotImplementedError

    def spans(
        self, pack: str, spans: list[Span], directory: Path,
        *, on_span: Callable[[Span, Path], None] | None = None,
    ) -> list[Path]:
        """Each span's bytes in a file of its own in ``directory``. Raises :class:`ReleaseError`."""
        raise NotImplementedError

    @property
    def fetched_bytes(self) -> int:
        return 0


class DirectoryTransport(Transport):
    """A local copy of the update files (``openprogram upgrade --from DIR``)."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def small(self, name: str) -> bytes | None:
        try:
            return (self.directory / name).read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise Unreachable(f"{name} could not be read: {exc}", f"无法读取 {name}：{exc}") from exc

    def spans(
        self, pack: str, spans: list[Span], directory: Path,
        *, on_span: Callable[[Span, Path], None] | None = None,
    ) -> list[Path]:
        files = []
        try:
            with open(self.directory / pack, "rb") as stream:
                for index, span in enumerate(spans):
                    stream.seek(span.start)
                    target = directory / f"{pack}.{index}"
                    target.write_bytes(stream.read(span.end - span.start))
                    files.append(target)
                    if on_span is not None:
                        on_span(span, target)
        except OSError as exc:
            raise ReleaseError(f"{pack} could not be read: {exc}", f"无法读取 {pack}：{exc}") from exc
        return files


def _loopback(url: str) -> bool:
    host = urlparse(url).hostname or ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


class HttpTransport(Transport):
    """The update files over HTTPS, with curl as every other download here.

    A pack's address is followed once through GitHub's redirect to the CDN,
    checking every hop, and its ranges are then read from there, several at a
    time. Plain HTTP is allowed only on this machine, for tests.
    """

    PARALLEL = 6
    ATTEMPTS = 5
    MAX_CHUNKS_PER_SPAN = 200

    def __init__(self, base_url: str = UPDATES_URL) -> None:
        self.base_url = base_url.rstrip("/")
        self.local = _loopback(self.base_url)
        if not self.base_url.startswith("https://") and not self.local:
            raise ReleaseError(f"updates are read over HTTPS, not {self.base_url}", f"更新只通过 HTTPS 读取，不能使用 {self.base_url}")
        bridge_url = (os.environ.get(BRIDGE_URL_VARIABLE) or "").strip().rstrip("/")
        bridge_token = (os.environ.get(BRIDGE_TOKEN_VARIABLE) or "").strip()
        if (
            self.base_url == UPDATES_URL
            and bridge_url
            and bridge_token
            and bridge_url.startswith("http://")
            and _loopback(bridge_url)
        ):
            self._bridge_url: str | None = bridge_url
            self._bridge_token: str | None = bridge_token
        else:
            self._bridge_url = None
            self._bridge_token = None
        self._final: dict[str, str] = {}
        self._fetched = 0
        self._lock = threading.Lock()
        self._resolve_lock = threading.Lock()

    @property
    def fetched_bytes(self) -> int:
        with self._lock:
            return self._fetched

    def _curl(self, *arguments: str, timeout: float) -> subprocess.CompletedProcess:
        from openprogram.operations.self_update.github_release import github

        protocols = "=http,https" if self.local else "=https"
        revoke_flag = ["--ssl-revoke-best-effort"] if sys.platform == "win32" else []
        try:
            return subprocess.run(
                ["curl", "--disable", "--proto", protocols, *revoke_flag, "--silent", "--show-error",
                 "--connect-timeout", "8", "--speed-limit", "1024", "--speed-time", "60", *arguments],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, env=github._curl_environment(),
            )
        except FileNotFoundError as exc:
            raise ReleaseError("updates need the curl command, and it is not installed", "更新需要 curl 命令，但没有安装它") from exc
        except subprocess.TimeoutExpired as exc:
            raise ReleaseError("an update download took too long", "下载更新超时") from exc

    def _bridge_request(
        self,
        path: str,
        *,
        byte_range: str | None = None,
        max_bytes: int | None = None,
        target: Path | None = None,
        timeout: float = 90.0,
    ) -> tuple[str, bytes, str]:
        """Read one update file or range through the Desktop's Chromium-backed loopback bridge."""
        assert self._bridge_url is not None and self._bridge_token is not None
        parsed = urlparse(self._bridge_url)
        if not parsed.hostname or parsed.port is None:
            return "", b"", "invalid update bridge address"
        headers = {"Authorization": f"Bearer {self._bridge_token}"}
        if byte_range is not None:
            headers["Range"] = f"bytes={byte_range}"
        request_path = f"{parsed.path.rstrip('/')}{path}"
        connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
        status_text = ""
        try:
            connection.request("GET", request_path, headers=headers)
            response = connection.getresponse()
            status_text = str(response.status)
            if target is not None and status_text == "206":
                written = 0
                exceeded = False
                with open(target, "wb") as stream:
                    while chunk := response.read(65536):
                        if max_bytes is not None and written + len(chunk) > max_bytes:
                            exceeded = True
                            break
                        stream.write(chunk)
                        written += len(chunk)
                if exceeded:
                    retry_sharing_violation(lambda: target.unlink(missing_ok=True))
                    return status_text, b"", "response exceeded requested byte range"
                return status_text, b"", ""
            collected = bytearray()
            while chunk := response.read(65536):
                if max_bytes is not None and len(collected) + len(chunk) > max_bytes:
                    return status_text, b"", "response exceeded size limit"
                collected.extend(chunk)
            if 200 <= response.status < 300 and response.length is not None and response.length > 0:
                return "", b"", "connection truncated"
            detail = bytes(collected).decode("utf-8", "replace").strip() if not 200 <= response.status < 300 else ""
            return status_text, bytes(collected), detail
        except (OSError, http.client.HTTPException, TimeoutError) as exc:
            if target is not None and status_text == "206" and target.is_file() and target.stat().st_size > 0:
                return status_text, b"", str(exc) or "connection interrupted"
            if target is not None:
                retry_sharing_violation(lambda: target.unlink(missing_ok=True))
            return status_text, b"", str(exc) or "bridge request failed"
        finally:
            connection.close()

    def small(self, name: str) -> bytes | None:
        if self._bridge_url is not None:
            data: bytes | None = None
            problem = ""
            for attempt in range(self.ATTEMPTS):
                status, body, detail = self._bridge_request(f"/{name}", max_bytes=MAX_POINTER_BYTES, timeout=60.0)
                if status == "404":
                    return None
                if status == "200":
                    data = body
                    break
                problem = detail or f"HTTP {status or 'error'}"
                if not _is_retryable_status(status):
                    break
                if attempt + 1 < self.ATTEMPTS:
                    time.sleep(min(attempt + 1, 2))
            if data is None:
                raise Unreachable(f"{name} could not be read ({problem})", f"无法读取 {name}（{problem}）")
            with self._lock:
                self._fetched += len(data)
            return data
        url = f"{self.base_url}/{name}"
        if not self.local:
            from openprogram.operations.self_update.github_release import github

            try:
                data = github.release_file(url)
            except github.DownloadFailed as exc:
                raise Unreachable(str(exc), f"无法读取 {name}：{exc}") from exc
        else:
            with tempfile.TemporaryDirectory(prefix="openprogram-small-") as scratch:
                target = Path(scratch) / "body"
                done = self._curl("--max-filesize", str(MAX_POINTER_BYTES), "--write-out", "%{http_code}",
                                  "--output", str(target), url, timeout=60)
                status = done.stdout.decode("ascii", "replace").strip()
                if done.returncode == 0 and status == "404":
                    return None
                if done.returncode != 0 or status != "200":
                    raise Unreachable(f"{name} could not be read: HTTP {status or done.returncode}",
                                      f"无法读取 {name}：HTTP {status or done.returncode}")
                data = target.read_bytes()
        if data is not None:
            with self._lock:
                self._fetched += len(data)
        return data

    def _where(self, pack: str) -> str:
        if self._bridge_url is not None:
            return f"{self._bridge_url}/{pack}"
        with self._lock:
            cached = self._final.get(pack)
        if cached is not None:
            return cached
        with self._resolve_lock:
            with self._lock:
                cached = self._final.get(pack)
            if cached is not None:
                return cached
            url = f"{self.base_url}/{pack}"
            if self.local:
                resolved = url
            else:
                from openprogram.operations.self_update.github_release import github

                try:
                    resolved = github._final_download_url(url, pack)
                except github.DownloadFailed as exc:
                    message = str(exc)
                    raise ReleaseError(
                        message if message.startswith(pack) else f"{pack} could not be reached: {exc}", f"无法访问 {pack}：{exc}"
                    ) from exc
            with self._lock:
                self._final[pack] = resolved
                return resolved

    def _one(self, pack: str, span: Span, target: Path) -> Path:
        """One range with byte-level HTTP Range resume across mid-stream drops."""
        size = span.end - span.start
        received = 0
        failures = 0
        chunks = 0
        problem = ""
        piece = target.with_name(f"{target.name}.part")
        while received < size and failures < self.ATTEMPTS and chunks < self.MAX_CHUNKS_PER_SPAN:
            chunks += 1
            remaining = size - received
            dest = target if received == 0 else piece
            retry_sharing_violation(lambda p=dest: p.unlink(missing_ok=True))
            byte_range = f"{span.start + received}-{span.end - 1}"
            target_url = ""
            if self._bridge_url is not None:
                status, _body, err_text = self._bridge_request(
                    f"/{pack}", byte_range=byte_range, max_bytes=remaining, target=dest, timeout=90.0,
                )
            else:
                target_url = self._where(pack)
                # --max-filesize stops a body larger than the range before it is written.
                done = self._curl(
                    "--range", byte_range, "--max-filesize", str(remaining),
                    "--write-out", "%{http_code}", "--output", str(dest), target_url, timeout=3600,
                )
                status = done.stdout.decode("ascii", "replace").strip()
                err_text = done.stderr.decode("utf-8", "replace").strip()
            got = dest.stat().st_size if dest.is_file() else 0
            full_entity_from_start = status == "200" and received == 0 and span.start == 0
            if (status == "206" or full_entity_from_start) and 0 < got <= remaining:
                if dest != target:
                    with open(target, "ab") as out, open(piece, "rb") as src:
                        shutil.copyfileobj(src, out, 1 << 20)
                    retry_sharing_violation(lambda: piece.unlink(missing_ok=True))
                received += got
                failures = 0
                if received == size:
                    with self._lock:
                        self._fetched += size
                    return target
                problem = err_text or "connection interrupted"
                time.sleep(0.5)
                continue
            retry_sharing_violation(lambda p=dest: p.unlink(missing_ok=True))
            problem = (f"HTTP {status}" if status not in ("206", "") else err_text) or "it did not finish"
            if status in _REFRESH_URL_STATUSES:
                # The CDN address expired or rotated behind a redirect: resolve GitHub's target again.
                with self._lock:
                    if self._final.get(pack) == target_url:
                        self._final.pop(pack, None)
            elif not _is_retryable_status(status, allow_partial=True):
                # Not a dropped connection or a server hiccup: asking again gets the same answer.
                break
            failures += 1
            if failures < self.ATTEMPTS:
                time.sleep(min(failures, 2))
        retry_sharing_violation(lambda: piece.unlink(missing_ok=True))
        retry_sharing_violation(lambda: target.unlink(missing_ok=True))
        raise ReleaseError(f"{pack} could not be downloaded: {problem}", f"无法下载 {pack}：{problem}")

    def spans(
        self, pack: str, spans: list[Span], directory: Path,
        *, on_span: Callable[[Span, Path], None] | None = None,
    ) -> list[Path]:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        self._where(pack)
        targets = [directory / f"{pack}.{index}" for index in range(len(spans))]
        if on_span is None:
            with ThreadPoolExecutor(max_workers=self.PARALLEL) as pool:
                return list(pool.map(lambda pair: self._one(pack, *pair), zip(spans, targets)))
        results: list[Path | None] = [None] * len(spans)
        first_error: Exception | None = None
        with ThreadPoolExecutor(max_workers=self.PARALLEL) as pool:
            futures = {
                pool.submit(self._one, pack, span, target): (index, span)
                for index, (span, target) in enumerate(zip(spans, targets))
            }
            for future in as_completed(futures):
                index, span = futures[future]
                try:
                    path = future.result()
                except Exception as exc:  # noqa: BLE001 - commit completed spans before re-raising
                    if first_error is None:
                        first_error = exc
                    continue
                results[index] = path
                on_span(span, path)
        if first_error is not None:
            raise first_error
        return [path for path in results if path is not None]


def read(transport: Transport, *, name: str | None = None, trusted_keys: Iterable[str] | None = None) -> Channel | None:
    """The verified pointer, or ``None`` when none is there now.

    ``None`` also covers the moment between the delete and the upload that
    replace a pointer: nothing is offered this time and the next check reads it.
    """
    pointer = name or pointer_name()
    blob = transport.small(pointer)
    if blob is None:
        return None
    return open_pointer(blob, name=pointer, trusted_keys=trusted_keys)


def scratch(layout: Layout) -> tempfile.TemporaryDirectory:
    """A temporary directory beside the object store, so finished files move in without a copy."""
    layout.root.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(prefix=".fetch-", dir=layout.root, ignore_cleanup_errors=True)
