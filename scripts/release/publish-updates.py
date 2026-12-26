#!/usr/bin/env python3
"""Publish in-app updates to the rolling ``updates`` release.

    plan                 say what publishing a commit would do; exit 3 when it is refused
    run                  build the code layer, upload its pack, then the signed pointers
                         (latest.json always; channel.json too with --release vX.Y.Z)
    announce vX.Y.Z      after the Release workflow finished: publish the tag's commit
                         as an installer release (its installers, runtime and shell layers exist)
    release-page         create the GitHub Release page of a code-only release (one API call)
    build-runtime-layer  turn a base directory into a runtime layer, to publish with the next run
    upload-runtime-layer the Release workflow's step: build a runtime layer from a base and
                         upload its pack and runtime-<platform>-<base>.json (no pointer, no key)
    upload-shell-layer   the Release workflow's step after building an App: build its shell layer
                         and upload its pack and shell-<platform>-<version>.json (no pointer, no key)
    gc                   delete packs nothing may still read; repack when the live packs are mostly dead
    public-key | generate-key | sign-file
                         the release signing key

``scripts/publishing/publish-github.sh`` runs ``plan`` before it pushes and
``run`` after; for an installer release it only pushes and starts the Release
workflow, and ``announce`` follows once that finished. The code layer's
frontend is built in a version store of the
publisher's own (``$OPENPROGRAM_UPDATES_HOME/store``, default
``~/.openprogram-release/updates``), so a frontend nobody changed is cloned, not
rebuilt. Pointers are signed with ``$OPENPROGRAM_RELEASE_SIGNING_KEY`` (default
``~/.openprogram-release/update-signing-key.pem``).

GitHub is reached only with gh as the publishing account (the workflow's own
token in CI): one call reads the release and its assets, then one upload per
new pack, a delete and an upload for each pointer (packs first; a pointer
carries its signature, so a reader sees the old one, none, or the new one,
never a mix), then a delete per pack nothing may still read. A daily run makes
about 5 calls. See docs/reference/design/distribution/automatic-updates.html.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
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

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from openprogram.host._platform import locking  # noqa: E402
from openprogram.host._platform.runtime_layout import Layout  # noqa: E402
from openprogram.host.security import http_proxy  # noqa: E402
from openprogram.operations.self_update.official import channel as channels  # noqa: E402
from openprogram.operations.self_update.official import publish, signing  # noqa: E402
from openprogram.operations.self_update.official import shell as shells  # noqa: E402
from openprogram.operations.self_update.official.repository import ReleaseError, current_platform  # noqa: E402
from openprogram.operations.self_update.versions import build as builder  # noqa: E402
from openprogram.operations.self_update.versions import retention, store  # noqa: E402
from openprogram.operations.self_update.versions.removal import remove_tree  # noqa: E402
from openprogram.host._platform import runtime_layout as paths  # noqa: E402

OWNER, REPO = "Fzkuji", "OpenProgram"
PUBLISH_ACCOUNT = "FuzzyKuji"
RELEASE_TITLE = "In-app updates"
RELEASE_BODY = (
    "What installed OpenProgram apps update from: signed pointers (channel.json, latest.json) and content "
    "packs, read by the apps themselves. This is not a release to download; installers are on the installer releases."
)
EXIT_REFUSED = 3
_RELEASE_HOME = Path.home() / ".openprogram-release"
#: Without a write for this long, a folder in ``out/`` belongs to no running publisher.
CUT_OFF_SECONDS = 86400


class Failed(RuntimeError):
    pass


def _state() -> Path:
    path = Path(os.environ.get("OPENPROGRAM_UPDATES_HOME") or _RELEASE_HOME / "updates").expanduser().resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def _publishing() -> Iterator[None]:
    """Hold the publisher's folder: one publisher works at a time, the next one waits.

    Both would write the same store, and publish the same sequence number.
    """
    state = _state()
    with open(state / "publishing.lock", "a+b") as lock:
        try:
            locking.flock(lock.fileno(), locking.LOCK_EX | locking.LOCK_NB)
        except BlockingIOError:
            print("updates: another publisher is at work; waiting until it ends", file=sys.stderr, flush=True)
            locking.flock(lock.fileno(), locking.LOCK_EX)
        _clear(state)
        yield


def _clear(state: Path) -> None:
    """Remove what publishers that were cut off left in ``out/``, up to 3 GB each, and idle toolchains.

    A publisher from an older checkout takes no lock, so a folder goes only when
    nothing was written in it for longer than any upload lasts.
    """
    layout = Layout(state / "store" / "runtime")
    left = [path for path in (state / "out").glob("*") if time.time() - _last_written(path) > CUT_OFF_SECONDS]
    for path in (*left, *(layout.toolchain / name for name in retention.idle_toolchain(layout))):
        _remove(path)


def _last_written(path: Path) -> float:
    times = [0.0]
    for entry in (path, *path.rglob("*")):
        with suppress(OSError):  # its publisher just removed it
            times.append(entry.lstat().st_mtime)
    return max(times)


def _remove(path: Path) -> None:
    for left in remove_tree(path):
        print(f"updates: {left} could not be removed; a later run tries it again", file=sys.stderr)


@contextmanager
def _out(name: str) -> Iterator[Path]:
    """The folder of one publication under ``out/``: it begins without one, and leaves none behind."""
    path = _state() / "out" / name
    _remove(path)
    try:
        yield path
    finally:
        _remove(path)


def _signing_key(path: str | None = None) -> bytes:
    key = Path(path or os.environ.get("OPENPROGRAM_RELEASE_SIGNING_KEY") or _RELEASE_HOME / "update-signing-key.pem")
    try:
        return key.expanduser().read_bytes()
    except OSError as exc:
        raise Failed(f"the release signing key could not be read at {key}: {exc}") from exc


def _commit(ref: str) -> str:
    result = subprocess.run(["git", "rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=ROOT, capture_output=True, text=True)
    if result.returncode != 0:
        raise Failed(f"{ref} is not a commit here")
    return result.stdout.strip()


def _notes(release: str) -> str:
    path = ROOT / ".github" / "release-notes" / f"{release}.md"
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise Failed(f"a release needs its notes at {path.relative_to(ROOT)}") from exc


APP_POINTS = 8
APP_POINT_CHARS = 120


def app_notes(notes: str) -> str:
    """What the App shows: the numbered points between the title and the first section.

    The App's update panel is a short list ("1. …", "2. …"), never the page's
    prose; the GitHub release page keeps the whole file.
    """
    points = []
    for line in notes.splitlines()[1:]:
        if line.startswith("## "):
            break
        stripped = line.strip()
        head, dot, rest = stripped.partition(". ")
        if dot and head.isdigit() and rest:
            points.append(f"{len(points) + 1}. {rest.replace('**', '')}")
    if not points:
        raise Failed("release notes need numbered points (1. …) under the title; the App shows only those")
    if len(points) > APP_POINTS or any(len(point) > APP_POINT_CHARS for point in points):
        raise Failed(f"release notes' numbered points: at most {APP_POINTS}, each under {APP_POINT_CHARS} characters")
    return "\n".join(points)


def _summary(commit: str) -> str:
    text = subprocess.run(["git", "log", "-1", "--format=%B", commit], cwd=ROOT, capture_output=True, text=True).stdout
    return text.strip()[:20_000]


# --- The frontend, built here -------------------------------------------------------


def _frontend(commit: str) -> Path:
    """The frontend bundle of ``commit``, from a version built on the last one built here."""
    layout = Layout((_state() / "store" / "runtime").resolve())
    layout.root.mkdir(parents=True, exist_ok=True)
    built = store.list_versions(layout)
    found = next((manifest for manifest in built if manifest.get("commit") == commit
                  and not store.changed_files(layout.version(str(manifest["id"])), str(manifest["base"]))), None)
    if found is None:
        parent = str(built[0]["id"]) if built else None
        result = builder.build_version(layout, builder.BuildRequest(
            f"publish-{commit[:12]}", commit, repository=ROOT, parent=parent, built_by="update publisher",
        ))
        found = store.read_manifest(layout, result.version)
        for entry in layout.versions.iterdir():
            if entry.name != found["id"]:
                shutil.rmtree(entry, ignore_errors=True)
        for entry in layout.bases.iterdir():
            if entry.name != found["base"]:
                shutil.rmtree(entry, ignore_errors=True)
        for entry in layout.frontends.iterdir():
            if entry.name != f"{found['frontend_sha']}.zip":
                entry.unlink(missing_ok=True)
    site = paths.site_packages(layout.version(str(found["id"])), str(found["base"]))
    return paths.frontend_bundle(site)


# --- GitHub -------------------------------------------------------------------------------


class GitHub:
    """gh as the publishing account (or ``GH_TOKEN`` in CI); ``calls`` counts every request made."""

    def __init__(self) -> None:
        self.calls = 0
        self._token = os.environ.get("GH_TOKEN", "")
        if not self._token:
            token = subprocess.run(
                ["gh", "auth", "token", "--hostname", "github.com", "--user", PUBLISH_ACCOUNT],
                capture_output=True, text=True, env=http_proxy.subprocess_proxy_env(),
            )
            if token.returncode != 0 or not token.stdout.strip():
                raise Failed(f"gh has no token for {PUBLISH_ACCOUNT}; run gh auth login and sign in as {PUBLISH_ACCOUNT}")
            self._token = token.stdout.strip()

    def _env(self) -> dict[str, str]:
        return {**http_proxy.subprocess_proxy_env(), "GH_TOKEN": self._token}

    def api(self, *arguments: str, missing_ok: bool = False) -> dict | list | None:
        detail = ""
        for attempt in range(3):
            self.calls += 1
            result = subprocess.run(["gh", "api", *arguments], capture_output=True, text=True, env=self._env(),
                                    timeout=3600)
            if result.returncode == 0:
                return json.loads(result.stdout) if result.stdout.strip() else None
            detail = (result.stderr or result.stdout).strip()
            if missing_ok and "404" in detail:
                return None
            if "already_exists" in detail or "HTTP 404" in detail or "HTTP 422" in detail or "HTTP 403" in detail:
                break
            if attempt < 2:
                time.sleep(attempt + 1)
        raise Failed(f"gh api {arguments[-1] if arguments else ''} failed: {detail}")

    def release(self) -> dict:
        """The ``updates`` release with all of its assets, made the first time."""
        found = self.api(f"repos/{OWNER}/{REPO}/releases/tags/{channels.UPDATES_TAG}", missing_ok=True)
        if found is None:
            found = self.api("-X", "POST", f"repos/{OWNER}/{REPO}/releases", "-f", f"tag_name={channels.UPDATES_TAG}",
                             "-f", "target_commitish=main", "-f", f"name={RELEASE_TITLE}", "-f", f"body={RELEASE_BODY}",
                             "-F", "prerelease=true", "-f", "make_latest=false")
            assets = found.get("assets") or []  # type: ignore[union-attr]
        else:
            paged = self.api("--paginate", "--slurp", f"repos/{OWNER}/{REPO}/releases/{found['id']}/assets?per_page=100")  # type: ignore[index]
            assets = [
                asset
                for page in (paged if isinstance(paged, list) else [])
                for asset in (page if isinstance(page, list) else [page])
            ]
        return {"id": found["id"], "assets": {asset["name"]: asset["id"] for asset in assets}}  # type: ignore[index]

    def upload(self, release: dict, path: Path) -> None:
        if not path.is_file():  # Said before the one online is deleted for it.
            raise Failed(f"{path} is gone; {path.name} was not uploaded")
        if path.name in release["assets"]:
            self.delete(release, path.name)
        url = f"https://uploads.github.com/repos/{OWNER}/{REPO}/releases/{release['id']}/assets?name={path.name}"
        made = self.api("-X", "POST", "-H", "Content-Type: application/octet-stream", "--input", str(path), url)
        release["assets"][path.name] = made["id"]  # type: ignore[index]

    def add(self, release: dict, path: Path) -> None:
        """Upload a content-named file unless it is there; another job uploading it at once is fine."""
        if path.name in release["assets"]:
            return
        try:
            self.upload(release, path)
        except Failed as exc:
            if "already_exists" not in str(exc):
                raise

    def published_release(self, tag: str) -> dict | None:
        found = self.api(f"repos/{OWNER}/{REPO}/releases/tags/{tag}", missing_ok=True)
        if not found or found.get("draft"):  # type: ignore[union-attr]
            return None
        return found  # type: ignore[return-value]

    def _classify_release_run(self, run: dict, tag: str) -> str:
        """Return ``'match'`` for ``tag``, ``'other'`` for non-tag/other-tag runs, or ``'unknown'``."""
        title = str(run.get("display_title") or "")
        if title == f"Release {tag}":
            return "match"
        if title == "Release (runtime layers)" or title.startswith(("Release rehearsal", "Release v")):
            return "other"
        run_id = run.get("id")
        if run_id is not None:
            jobs_resp = self.api(
                f"repos/{OWNER}/{REPO}/actions/runs/{run_id}/jobs?per_page=100",
                missing_ok=True,
            )
            jobs = jobs_resp.get("jobs") if isinstance(jobs_resp, dict) else None
            if isinstance(jobs, list) and jobs:
                by_name = {str(job.get("name") or ""): job for job in jobs if isinstance(job, dict)}
                office_job = by_name.get("office")
                if office_job is not None and office_job.get("conclusion") == "skipped":
                    return "other"
                if "office" not in by_name and "publish" not in by_name and any(
                    name.startswith("runtime-layer") for name in by_name
                ):
                    return "other"
                publish_job = by_name.get("publish")
                if publish_job is not None:
                    steps = {
                        str(step.get("name") or ""): step
                        for step in (publish_job.get("steps") or [])
                        if isinstance(step, dict)
                    }
                    rehearsal_step = steps.get("List what a release of this commit would carry")
                    if rehearsal_step is not None and rehearsal_step.get("conclusion") == "success":
                        return "other"
                    pub_step = steps.get("Publish GitHub Release")
                    if (
                        pub_step is not None
                        and pub_step.get("conclusion") == "skipped"
                        and publish_job.get("status") == "completed"
                    ):
                        return "other"
        return "unknown"

    def _release_runs(self, path: str) -> list[dict]:
        found = self.api(path, missing_ok=True)
        runs = found.get("workflow_runs") if isinstance(found, dict) else None
        return [run for run in runs or [] if isinstance(run, dict)]

    def installer_release_problem(self, commit: str, tag: str) -> str | None:
        """Return why an installer release must not be announced yet, or ``None``."""
        found = self.published_release(tag)
        if found is None:
            return (f"{tag} is announced only after the Release workflow published its installers; "
                    "run this again when it finished")
        body = str(found.get("body") or "")
        for marker in (
            ": its build failed.",
            ": its build left no archive.",
            ": it did not pass the install check.",
            ": its build left no installer.",
            ": its build failed; the deb package is available.",
        ):
            if marker in body:
                return f"{tag} is a partial release ({marker.lstrip(': ')}); refusing to announce it"
        # The run that built this release: the newest one named after its tag. It may have been
        # started from a later commit of main than the tag's (a check mended after the tag was made).
        listed = f"repos/{OWNER}/{REPO}/actions/workflows/release.yml/runs"
        recent = self._release_runs(f"{listed}?per_page=50")
        target_run = next((run for run in recent if run.get("display_title") == f"Release {tag}"), None)
        if target_run is None:
            of_commit = [(self._classify_release_run(run, tag), run)
                         for run in self._release_runs(f"{listed}?head_sha={commit}&per_page=20")]
            target_run = next((run for kind, run in of_commit if kind == "match"), None) or next(
                (run for kind, run in of_commit if kind == "unknown"), None)
        if target_run is not None:
            status = target_run.get("status")
            conclusion = target_run.get("conclusion")
            if status != "completed" or conclusion != "success":
                return (f"{tag} Release workflow run {target_run.get('id')} ended with "
                        f"status={status}, conclusion={conclusion}; waiting for a passing run")
        return None

    def delete(self, release: dict, name: str) -> None:
        self.api("-X", "DELETE", f"repos/{OWNER}/{REPO}/releases/assets/{release['assets'].pop(name)}")


def _history(state: Path) -> list[channels.Channel]:
    """Every pointer published from here: ``history/<sequence>-<channel.json|latest.json>``."""
    found = []
    for path in sorted((state / "history").glob("*-*.json")):
        name = path.name.split("-", 1)[1]
        try:
            found.append(channels.open_pointer(path.read_bytes(), name=name))
        except (OSError, ReleaseError):
            continue
    return found


def _live(transport: channels.Transport) -> publish.Live:
    return publish.read_live(transport, history=_history(_state()))


def _pending(release: dict, transport: channels.Transport) -> set[str]:
    """Packs of layers built but not yet published: runtime layers here, runtime and shell layers uploaded by CI."""
    pending = {pack for layer in publish.waiting_runtime_layers(_state()).values() for pack in layer.packs}
    for name in release["assets"]:
        if publish.LAYER_RECORD.fullmatch(name):
            data = transport.small(name)
            if data is not None:
                pending |= set(publish.LayerRecord.decode(data).packs)
    return pending


def _drop_dead_packs(github: GitHub, release: dict, live: list, transport: channels.Transport, keep: int) -> None:
    for pack in publish.unreferenced(release["assets"], _history(_state()), live,
                                     pending=_pending(release, transport), keep=keep):
        github.delete(release, pack)
        if isinstance(transport, CachedTransport) and transport.span_cache_dir.is_dir():
            for cached in transport.span_cache_dir.glob(f"{pack}.*"):
                cached.unlink(missing_ok=True)


def upload(publication: publish.Publication, github: GitHub, release: dict, live: publish.Live,
           transport: channels.Transport, *, keep: int = publish.KEEP_POINTERS) -> None:
    """New packs, then each pointer, then packs nothing may still read."""
    state = _state()
    (state / "packs").mkdir(exist_ok=True)
    for pack in publication.new_packs:
        source = publication.directory / pack
        if not source.is_file():
            source = state / "packs" / pack
        if pack not in release["assets"]:
            github.upload(release, source)
        if source.is_file() and source.parent != state / "packs":
            shutil.copy2(source, state / "packs" / pack)
    (state / "history").mkdir(exist_ok=True)
    pointers = {}
    for name in publication.pointers:
        github.upload(release, publication.directory / name)
        shutil.copy2(publication.directory / name, state / "history" / f"{publication.sequence:08d}-{name}")
        pointers[name] = channels.open_pointer((publication.directory / name).read_bytes(), name=name)
    try:
        _drop_dead_packs(github, release, [pointers.get(channels.LATEST, live.latest),
                                           pointers.get(channels.ANNOUNCED, live.announced)], transport, keep)
    except Exception as exc:  # noqa: BLE001 - the pointer upload already succeeded.
        print(f"updates: warning: could not clean up unreferenced packs: {exc}", file=sys.stderr)


def _repair(github: GitHub, release: dict, live: publish.Live) -> None:
    """Put back a pointer the release lost (an upload that failed after its delete), from history."""
    for name in live.repair:
        pointer = live.latest if name == channels.LATEST else live.announced
        if pointer is None:
            continue
        path = _state() / "history" / f"{pointer.sequence:08d}-{name}"
        if path.is_file():
            github.upload(release, path)
            print(f"updates: put back {name} (sequence {pointer.sequence}), which the release had lost")


class CachedTransport(channels.HttpTransport):
    """Read local cached packs first, cache immutable pack spans, and skip probes absent from release assets."""

    MAX_CACHED_SPAN_BYTES = 4 * 1024 * 1024
    MAX_SPAN_CACHE_BYTES = 512 * 1024 * 1024

    def __init__(self, cache_dir: Path, known_assets: set[str] | None = None,
                 base_url: str = channels.UPDATES_URL) -> None:
        super().__init__(base_url)
        self.cache_dir = cache_dir
        self.span_cache_dir = cache_dir.parent / "span-cache"
        self.known_assets = known_assets

    def small(self, name: str) -> bytes | None:
        if self.known_assets is not None and name not in self.known_assets:
            return None
        return super().small(name)

    def _span_cache_path(self, pack: str, span: channels.Span) -> Path:
        if "/" in pack or "\\" in pack or pack in ("", ".", ".."):
            raise ValueError(f"invalid pack name: {pack!r}")
        return self.span_cache_dir / f"{pack}.{span.start}-{span.end}"

    def _save_cached_span(self, pack: str, span: channels.Span, source: Path) -> None:
        expected = span.end - span.start
        if expected <= 0 or expected > self.MAX_CACHED_SPAN_BYTES:
            return
        try:
            if not source.is_file() or source.stat().st_size != expected:
                return
            cached = self._span_cache_path(pack, span)
            if cached.is_file() and cached.stat().st_size == expected:
                return
            self.span_cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            return
        temporary = self.span_cache_dir / f".{cached.name}.{os.getpid()}.{threading.get_ident()}"
        try:
            shutil.copy2(source, temporary)
            if temporary.stat().st_size != expected:
                temporary.unlink(missing_ok=True)
                return
            temporary.replace(cached)
        except OSError:
            temporary.unlink(missing_ok=True)

    def prune_span_cache(self, live_packs: set[str], *, max_bytes: int | None = None) -> int:
        """Delete dead, corrupted, temporary, or excess cached spans; return the number removed."""
        if not self.span_cache_dir.is_dir():
            return 0
        cap = self.MAX_SPAN_CACHE_BYTES if max_bytes is None else max_bytes
        pruned = 0
        kept: list[tuple[int, int, Path]] = []
        for entry in list(self.span_cache_dir.iterdir()):
            if entry.is_symlink() or not entry.is_file():
                continue
            if entry.name.startswith("."):
                entry.unlink(missing_ok=True)
                pruned += 1
                continue
            pack_name, sep, span_range = entry.name.rpartition(".")
            start_str, dash, end_str = span_range.partition("-")
            valid = (
                sep == "."
                and dash == "-"
                and start_str.isdigit()
                and end_str.isdigit()
            )
            if not valid:
                entry.unlink(missing_ok=True)
                pruned += 1
                continue
            expected = int(end_str) - int(start_str)
            try:
                stat = entry.stat()
            except OSError:
                continue
            if (
                expected <= 0
                or expected > self.MAX_CACHED_SPAN_BYTES
                or stat.st_size != expected
                or pack_name not in live_packs
            ):
                entry.unlink(missing_ok=True)
                pruned += 1
                continue
            kept.append((stat.st_mtime_ns, stat.st_size, entry))
        total = sum(size for _mtime, size, _entry in kept)
        if total > cap:
            for _mtime, size, entry in sorted(kept, key=lambda item: (item[0], item[2].name)):
                if total <= cap:
                    break
                entry.unlink(missing_ok=True)
                total -= size
                pruned += 1
        return pruned

    def spans(
        self, pack: str, spans: list[channels.Span], directory: Path,
        *, on_span: Callable[[channels.Span, Path], None] | None = None,
    ) -> list[Path]:
        local_pack = self.cache_dir / pack
        if local_pack.is_file():
            try:
                local_size = local_pack.stat().st_size
            except OSError:
                local_size = -1
            if all(0 <= span.start <= span.end <= local_size for span in spans):
                files: list[Path] = []
                with open(local_pack, "rb") as stream:
                    for index, span in enumerate(spans):
                        stream.seek(span.start)
                        chunk = stream.read(span.end - span.start)
                        if len(chunk) != span.end - span.start:
                            break
                        target = directory / f"{pack}.{index}"
                        target.write_bytes(chunk)
                        files.append(target)
                    else:
                        if on_span is not None:
                            for span, target in zip(spans, files, strict=True):
                                on_span(span, target)
                        return files
                for partial in files:
                    partial.unlink(missing_ok=True)
        results: list[Path | None] = [None] * len(spans)
        uncached: list[tuple[int, channels.Span]] = []
        for index, span in enumerate(spans):
            cached = self._span_cache_path(pack, span)
            expected = span.end - span.start
            try:
                if expected > 0 and cached.is_file():
                    if cached.stat().st_size == expected:
                        target = directory / f"{pack}.cached.{index}"
                        shutil.copy2(cached, target)
                        if target.stat().st_size == expected:
                            results[index] = target
                            if on_span is not None:
                                on_span(span, target)
                            continue
                        target.unlink(missing_ok=True)
                    else:
                        cached.unlink(missing_ok=True)
            except OSError:
                pass
            uncached.append((index, span))
        if uncached:
            self.span_cache_dir.mkdir(parents=True, exist_ok=True)

            def handle_fetched(span: channels.Span, path: Path) -> None:
                self._save_cached_span(pack, span, path)
                if on_span is not None:
                    on_span(span, path)

            fetched_paths = super().spans(
                pack,
                [span for _index, span in uncached],
                directory,
                on_span=handle_fetched if on_span is not None else None,
            )
            for (orig_index, span), path in zip(uncached, fetched_paths, strict=True):
                if on_span is None:
                    self._save_cached_span(pack, span, path)
                results[orig_index] = path
        return [path for path in results if path is not None]


# --- Commands -----------------------------------------------------------------------------


def _transport(known_assets: set[str] | None = None) -> CachedTransport:
    if known_assets is None:
        try:
            known_assets = set(GitHub().release()["assets"])
        except Failed:
            known_assets = None
    return CachedTransport(_state() / "packs", known_assets=known_assets)


def _decision(
    options: argparse.Namespace, *, transport: channels.Transport | None = None,
) -> tuple[str, publish.Live, publish.Decision, channels.Transport]:
    commit = _commit(options.commit)
    active_transport = transport or _transport()
    live = _live(active_transport)
    return commit, live, publish.decide(ROOT, commit, live, _state(), release=options.release, transport=active_transport,
                                          shell_platforms=_released_shell_platforms(commit, options.release)), active_transport


def _released_shell_platforms(commit: str, release: str | None) -> set[str] | None:
    """For an installer release: the platforms it published an App for that replaces itself, from its own manifest."""
    if not release or not publish.installer_release(ROOT, commit, release):
        return None
    data = channels.HttpTransport(f"https://github.com/{OWNER}/{REPO}/releases/download/{release}").small(
        "release-manifest.json")
    if data is None:
        return None  # Not published yet: announcing it is refused for that anyway.
    return publish.released_shell_platforms(json.loads(data))


def _plan(options: argparse.Namespace) -> int:
    commit, live, decision, _transport = _decision(options)
    what = f"release {options.release}" if options.release else "latest.json only (no one is notified)"
    if options.release:
        what += " (installer release: announced once the Release workflow built installers and runtime layers)" \
            if publish.installer_release(ROOT, commit, options.release) else " (code-only: no workflow runs)"
    if options.release:
        app_notes(_notes(options.release))
    print(f"updates: would publish {what}, sequence {live.sequence + 1}\n  {decision.describe()}")
    if decision.refused:
        print(f"refused: {decision.refused}", file=sys.stderr)
        return EXIT_REFUSED
    return 0


def _run(options: argparse.Namespace) -> int:
    github = GitHub()
    commit = _commit(options.commit)
    if options.release and publish.installer_release(ROOT, commit, options.release):
        if getattr(options, "allow_partial", False):
            problem = None if github.published_release(options.release) else (
                f"{options.release} is announced only after the Release workflow published its installers; "
                "run this again when it finished"
            )
        else:
            problem = github.installer_release_problem(commit, options.release)
        if problem is not None:
            print(f"refused: {problem}", file=sys.stderr)
            return EXIT_REFUSED
    release = github.release()
    transport = _transport(set(release["assets"]))
    commit, live, decision, _transport_used = _decision(options, transport=transport)
    if decision.refused:
        print(f"refused: {decision.refused}", file=sys.stderr)
        return EXIT_REFUSED
    _repair(github, release, live)
    has_new_layer = any(
        isinstance(layer, publish.LayerRecord)
        for layer in (*decision.runtime.values(), *decision.shell.values())
    )
    if not has_new_layer and live.latest is not None and live.latest.commit == commit and (
            not options.release or (live.announced is not None and live.announced.commit == commit)):
        print(f"updates: {commit[:12]} is already published")
        return 0
    notes = app_notes(_notes(options.release)) if options.release else ""
    with _out(commit[:12]) as out:
        publication = publish.compose(
            ROOT, commit, _frontend(commit), live, decision, out, key_pem=_signing_key(),
            release=options.release, notes=notes, summary=_summary(commit),
        )
        upload(publication, github, release, live, transport)
    for layer in [*decision.runtime.values(), *decision.shell.values()]:
        if isinstance(layer, publish.LayerRecord):
            (_state() / "runtime" / f"{layer.name}.json").unlink(missing_ok=True)
            if layer.record in release["assets"]:
                try:
                    github.delete(release, layer.record)
                except Exception as exc:  # noqa: BLE001 - the pointer upload already succeeded.
                    print(f"updates: warning: could not delete {layer.record}: {exc}", file=sys.stderr)
    print(f"updates: published {commit[:12]} as sequence {publication.sequence} "
          f"({', '.join(publication.pointers)}; {len(publication.new_packs)} new pack) with {github.calls} GitHub calls")
    return 0


def _announce(options: argparse.Namespace) -> int:
    commit = _commit(f"refs/tags/{options.tag}")
    if not publish.installer_release(ROOT, commit, options.tag):
        raise Failed(f"{options.tag} is code-only; publish-github.sh --tag {options.tag} publishes it")
    options.commit, options.release = f"refs/tags/{options.tag}", options.tag
    return _run(options)


def _release_page(options: argparse.Namespace) -> int:
    tag = options.tag
    commit = _commit(f"refs/tags/{tag}")
    if publish.installer_release(ROOT, commit, tag):
        raise Failed(f"{tag} is an installer release; the Release workflow makes its page with the installers")
    parts = tag[1:].split(".")
    installer_ver = publish.desktop_version(ROOT, commit) or f"{parts[0]}.{parts[1]}.0"
    installers = f"https://github.com/{OWNER}/{REPO}/releases/tag/v{installer_ver}"
    body = (f"{_notes(tag)}\n\n---\nInstalled apps offer this release as an update. "
            f"New installs: the installers are on [v{installer_ver}]({installers}), which then updates in the app.")
    github = GitHub()
    github.api("-X", "POST", f"repos/{OWNER}/{REPO}/releases", "-f", f"tag_name={tag}",
               "-f", f"name=OpenProgram {tag[1:]} Release", "-f", f"body={body}", "-f", "make_latest=false")
    print(f"updates: created the release page for {tag} ({github.calls} GitHub call)")
    return 0


def _build_runtime_layer(options: argparse.Namespace) -> int:
    state = _state()
    live = _live(channels.HttpTransport())
    built = publish.build_runtime_layer(
        options.base.resolve(), platform=options.platform or current_platform(), packs=state / "packs",
        state=state, live=live, base_name=options.base_id, tailnet=options.tailnet,
    )
    print(f"updates: {built.name} for base {built.key} is ready; the next run publishes it "
          f"(new packs: {', '.join(pack for pack in built.packs if pack not in live.packs()) or 'none'})")
    return 0


def _upload_runtime_layer(options: argparse.Namespace) -> int:
    """In the Release workflow: a runtime layer for one platform, uploaded beside the packs; no pointer moves."""
    transport = channels.HttpTransport()
    live = publish.read_live(transport)
    with tempfile.TemporaryDirectory(prefix="runtime-layer-") as scratch:
        state = Path(scratch)
        built = publish.build_runtime_layer(
            options.base.resolve(), platform=options.platform, packs=state / "packs", state=state, live=live,
            base_name=options.base_id, tailnet=options.tailnet,
        )
        _upload_record(built, state)
    return 0


def _upload_record(built: publish.LayerRecord, state: Path) -> None:
    """A built layer's new packs, then its record: the record names only packs that are there."""
    github = GitHub()
    release = github.release()
    for pack in built.packs:
        if (state / "packs" / pack).is_file():
            github.add(release, state / "packs" / pack)
    record = state / built.record
    record.write_text(built.encode(), encoding="utf-8")
    github.upload(release, record)
    print(f"updates: uploaded {built.name} for {built.key} ({github.calls} GitHub calls)")


def _upload_shell_layer(options: argparse.Namespace) -> int:
    """In the Release workflow, after an App is signed and checked: its shell layer, uploaded; no pointer moves."""
    desktop = json.loads((ROOT / "apps" / "desktop" / "package.json").read_text(encoding="utf-8"))
    compat = json.loads((ROOT / "apps" / "desktop" / "shell" / "compat.json").read_text(encoding="utf-8"))
    transport = channels.HttpTransport()
    live = publish.read_live(transport)
    with tempfile.TemporaryDirectory(prefix="shell-layer-") as scratch:
        state = Path(scratch)
        built = publish.build_shell_layer(
            options.app.resolve(), platform=options.platform, version=str(desktop["version"]), compat=compat,
            packs=state / "packs", live=live,
            python_minor=shells.seed_python_minor(options.seed) if options.seed else None,
        )
        if options.no_upload:
            size = sum((state / "packs" / pack).stat().st_size for pack in built.packs
                       if (state / "packs" / pack).is_file())
            print(f"updates: built {built.name} for {built.key}, {size / 1024 ** 2:.1f} MB of new packs; not uploaded")
        else:
            _upload_record(built, state)
    return 0


def _gc(options: argparse.Namespace) -> int:
    state = _state()
    github = GitHub()
    release = github.release()
    transport = _transport(set(release["assets"]))
    live = _live(transport)
    _repair(github, release, live)
    dead = publish.dead_fraction(live)
    if dead > options.dead:
        with _out("repack") as out:
            publication = publish.repack(transport, live, out, key_pem=_signing_key(), local=state / "packs")
            upload(publication, github, release, live, transport, keep=options.keep)
        print(f"updates: {dead:.0%} of the live packs was dead; repacked as sequence {publication.sequence}")
    else:
        _drop_dead_packs(github, release, [live.latest, live.announced], transport, options.keep)
        print(f"updates: {dead:.0%} of the live packs is dead; nothing repacked")
    live_packs = {name for name in release["assets"] if name.endswith(".pack")}
    pruned_spans = transport.prune_span_cache(live_packs)
    if pruned_spans:
        print(f"updates: pruned {pruned_spans} dead or invalid cached span(s)")
    print(f"updates: gc made {github.calls} GitHub calls")
    return 0


def _public_key(options: argparse.Namespace) -> int:
    print(signing.public_key_hex(_signing_key(options.signing_key)))
    return 0


def _generate_key(options: argparse.Namespace) -> int:
    print(signing.generate_signing_key(options.path))
    return 0


def _sign_file(options: argparse.Namespace) -> int:
    print(signing.sign_file(options.file, _signing_key(options.signing_key)))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, run in (("plan", _plan), ("run", _run)):
        command = commands.add_parser(name)
        command.add_argument("--commit", default="refs/heads/main")
        command.add_argument("--release", metavar="vX.Y.Z", help="also announce it in channel.json")
        if name == "run":
            command.add_argument("--allow-partial", action="store_true",
                                 help="allow announcing an installer release even if some planned platform failed")
        command.set_defaults(run=run)
    announce = commands.add_parser("announce")
    announce.add_argument("tag", metavar="vX.Y.Z")
    announce.add_argument("--allow-partial", action="store_true",
                          help="allow announcing an installer release even if some planned platform failed")
    announce.set_defaults(run=_announce)
    page = commands.add_parser("release-page")
    page.add_argument("--tag", required=True)
    page.set_defaults(run=_release_page)
    runtime = commands.add_parser("build-runtime-layer")
    runtime.add_argument("--base", type=Path, required=True, help="a base directory, e.g. <runtime>/bases/<id>")
    runtime.add_argument("--base-id", help="its id, when the directory is not named by it")
    runtime.add_argument("--platform", help="<macos|linux|windows>-<arm64|x86_64>; default: this machine")
    runtime.add_argument("--tailnet", type=Path, help="the Tailscale sidecar binary, when the base lacks bin/openprogram-tailnet")
    runtime.set_defaults(run=_build_runtime_layer)
    uploaded = commands.add_parser("upload-runtime-layer")
    uploaded.add_argument("--base", type=Path, required=True)
    uploaded.add_argument("--base-id")
    uploaded.add_argument("--platform", required=True, help="<macos|linux|windows>-<arm64|x86_64>")
    uploaded.add_argument("--tailnet", type=Path)
    uploaded.set_defaults(run=_upload_runtime_layer)
    shell = commands.add_parser("upload-shell-layer")
    shell.add_argument("--app", type=Path, required=True,
                       help="the App: OpenProgram.app (unpacked from the notarized .zip), the Windows install "
                            "folder or the AppImage")
    shell.add_argument("--seed", type=Path,
                       help="the seed built into an AppImage, which says the Python line its launcher is built for")
    shell.add_argument("--platform", required=True, choices=publish.SHELL_PLATFORMS)
    shell.add_argument("--no-upload", action="store_true", help="build and check it only, as a rehearsal does")
    shell.set_defaults(run=_upload_shell_layer)
    gc = commands.add_parser("gc")
    gc.add_argument("--keep", type=int, default=publish.KEEP_POINTERS, help="pointers whose packs are kept")
    gc.add_argument("--dead", type=float, default=0.5, help="repack when more than this share of the live packs is dead")
    gc.set_defaults(run=_gc)
    key = commands.add_parser("public-key")
    key.add_argument("--signing-key")
    key.set_defaults(run=_public_key)
    generate = commands.add_parser("generate-key")
    generate.add_argument("path", type=Path)
    generate.set_defaults(run=_generate_key)
    sign = commands.add_parser("sign-file")
    sign.add_argument("file", type=Path)
    sign.add_argument("--signing-key")
    sign.set_defaults(run=_sign_file)
    options = parser.parse_args()
    try:
        # These write to the publisher's folder, or upload from it.
        with _publishing() if options.command in ("run", "announce", "gc") else nullcontext():
            return options.run(options)
    except publish.Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except (Failed, ReleaseError, builder.BuildError, store.SealError, OSError) as exc:
        print(f"updates failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
