"""Tests for scripts/release/publish-updates.py (CachedTransport span-cache, GC pruning, partial-release guard, repair)."""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from openprogram.operations.self_update.official import channel as channels
from openprogram.operations.self_update.official import publish
from openprogram.operations.self_update.official.objects import Span
from openprogram.operations.self_update.versions import store
from tests.support.sealed_versions import BASE, make_layout, make_version

from ._support import ROOT


def _load_publish_updates():
    spec = importlib.util.spec_from_file_location("publish_updates_mod", ROOT / "scripts/release/publish-updates.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _PackServer:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.requests: list[tuple[str, str | None]] = []
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:
                name = self.path.lstrip("/")
                data = server_ref.files.get(name)
                range_header = self.headers.get("Range")
                server_ref.requests.append((name, range_header))
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                if range_header and range_header.startswith("bytes="):
                    start_s, end_s = range_header[6:].split("-", 1)
                    start, end = int(start_s), int(end_s)
                    chunk = data[start:end + 1]
                    self.send_response(206)
                    self.send_header("Content-Length", str(len(chunk)))
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                    self.end_headers()
                    self.wfile.write(chunk)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_PackServer":
        self._thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def test_cached_transport_caches_and_reuses_pack_spans(tmp_path: Path) -> None:
    mod = _load_publish_updates()
    pack = "pack-0123456789ab.pack"
    payload = b"0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    s1 = Span(0, 10, ())
    s2 = Span(20, 36, ())
    s3 = Span(40, 52, ())
    cache_dir = tmp_path / "state" / "packs"
    cache_dir.mkdir(parents=True)

    with _PackServer({pack: payload}) as srv:
        transport = mod.CachedTransport(cache_dir, known_assets={pack}, base_url=f"http://127.0.0.1:{srv.port}")
        out1 = tmp_path / "out1"
        out1.mkdir()
        seen1: list[tuple[int, int, bytes]] = []
        files1 = transport.spans(
            pack, [s1, s2], out1, on_span=lambda span, path: seen1.append((span.start, span.end, path.read_bytes())),
        )
        assert [p.read_bytes() for p in files1] == [payload[0:10], payload[20:36]]
        assert sorted(seen1) == [(0, 10, payload[0:10]), (20, 36, payload[20:36])]
        assert len(srv.requests) == 2
        fetched_after_first = transport.fetched_bytes
        assert fetched_after_first == 26

        # Second read hits span-cache with zero network requests and preserves order + on_span.
        out2 = tmp_path / "out2"
        out2.mkdir()
        seen2: list[tuple[int, int, bytes]] = []
        files2 = transport.spans(
            pack, [s2, s1], out2, on_span=lambda span, path: seen2.append((span.start, span.end, path.read_bytes())),
        )
        assert [p.read_bytes() for p in files2] == [payload[20:36], payload[0:10]]
        assert [(s[0], s[1]) for s in seen2] == [(20, 36), (0, 10)]
        assert len(srv.requests) == 2
        assert transport.fetched_bytes == fetched_after_first

        # Partial hit: s1 comes from span-cache, only s3 is fetched remotely.
        out3 = tmp_path / "out3"
        out3.mkdir()
        files3 = transport.spans(pack, [s1, s3], out3)
        assert [p.read_bytes() for p in files3] == [payload[0:10], payload[40:52]]
        assert len(srv.requests) == 3
        assert transport.fetched_bytes == fetched_after_first + 12


def test_cached_transport_heals_corrupted_span_and_skips_oversized_spans(tmp_path: Path) -> None:
    mod = _load_publish_updates()
    pack = "pack-fedcba987654.pack"
    payload = b"A" * 64 + b"B" * 64
    s1 = Span(0, 16, ())
    cache_dir = tmp_path / "state" / "packs"
    cache_dir.mkdir(parents=True)
    span_cache = tmp_path / "state" / "span-cache"
    span_cache.mkdir(parents=True)
    corrupt = span_cache / f"{pack}.0-16"
    corrupt.write_bytes(b"short")

    with _PackServer({pack: payload}) as srv:
        transport = mod.CachedTransport(cache_dir, known_assets={pack}, base_url=f"http://127.0.0.1:{srv.port}")
        transport.MAX_CACHED_SPAN_BYTES = 32

        # Corrupted span is deleted, re-fetched from server, and overwritten in span-cache.
        out1 = tmp_path / "out1"
        out1.mkdir()
        files1 = transport.spans(pack, [s1], out1)
        assert [p.read_bytes() for p in files1] == [payload[0:16]]
        assert corrupt.read_bytes() == payload[0:16]
        assert len(srv.requests) == 1

        # Now that it's healed, the next read hits cache with zero extra requests.
        out2 = tmp_path / "out2"
        out2.mkdir()
        files2 = transport.spans(pack, [s1], out2)
        assert [p.read_bytes() for p in files2] == [payload[0:16]]
        assert len(srv.requests) == 1

        # Spans exceeding MAX_CACHED_SPAN_BYTES are fetched but not written to span-cache.
        big = Span(0, 48, ())
        out3 = tmp_path / "out3"
        out3.mkdir()
        files3 = transport.spans(pack, [big], out3)
        assert [p.read_bytes() for p in files3] == [payload[0:48]]
        assert not (span_cache / f"{pack}.0-48").exists()

        # A truncated local_pack in cache_dir falls back cleanly rather than returning short bytes.
        (cache_dir / pack).write_bytes(b"tiny")
        out4 = tmp_path / "out4"
        out4.mkdir()
        files4 = transport.spans(pack, [Span(32, 48, ())], out4)
        assert [p.read_bytes() for p in files4] == [payload[32:48]]


def test_prune_span_cache_removes_dead_corrupt_temp_and_excess_spans(tmp_path: Path) -> None:
    mod = _load_publish_updates()
    cache_dir = tmp_path / "state" / "packs"
    cache_dir.mkdir(parents=True)
    transport = mod.CachedTransport(cache_dir)
    span_dir = transport.span_cache_dir
    span_dir.mkdir(parents=True)

    live_pack = "pack-111111111111.pack"
    dead_pack = "pack-deaddeaddead.pack"

    keep_new = span_dir / f"{live_pack}.10-20"
    keep_new.write_bytes(b"0123456789")
    keep_old = span_dir / f"{live_pack}.0-10"
    keep_old.write_bytes(b"abcdefghij")
    now = time.time()
    os.utime(keep_old, (now - 100, now - 100))
    os.utime(keep_new, (now - 10, now - 10))

    dead_file = span_dir / f"{dead_pack}.0-10"
    dead_file.write_bytes(b"deaddead00")
    corrupt_size = span_dir / f"{live_pack}.20-30"
    corrupt_size.write_bytes(b"bad")
    stale_tmp = span_dir / f".{live_pack}.0-10.123.456"
    stale_tmp.write_bytes(b"partial")
    bad_name = span_dir / "garbage"
    bad_name.write_bytes(b"x")

    removed = transport.prune_span_cache({live_pack}, max_bytes=15)
    assert removed == 5
    assert keep_new.exists()
    assert not keep_old.exists()
    assert not dead_file.exists()
    assert not corrupt_size.exists()
    assert not stale_tmp.exists()
    assert not bad_name.exists()


def test_gc_prunes_dead_spans_from_span_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_publish_updates()
    state = tmp_path / "updates"
    (state / "packs").mkdir(parents=True)
    span_dir = state / "span-cache"
    span_dir.mkdir(parents=True)

    live_pack = "pack-aaaaaaaaaaaa.pack"
    dead_pack = "pack-bbbbbbbbbbbb.pack"
    (span_dir / f"{live_pack}.0-4").write_bytes(b"live")
    (span_dir / f"{dead_pack}.0-4").write_bytes(b"dead")

    class FakeGitHub:
        def __init__(self) -> None:
            self.calls = 0
            self.deleted: list[str] = []

        def release(self) -> dict:
            return {"id": 1, "assets": {live_pack: 10, dead_pack: 11}}

        def delete(self, release: dict, name: str) -> None:
            release["assets"].pop(name, None)
            self.deleted.append(name)

    fake_live = publish.Live(
        latest=channels.Channel(
            sequence=2, published_at="2026-12-15T00:00:00Z", version="1.15.2", announce=False,
            build="a" * 12, notes="", commit="a" * 40, shell_compat=1, layers={},
            packs={live_pack: {"bytes": 4, "sha256": "0" * 64}},
        ),
    )
    monkeypatch.setenv("OPENPROGRAM_UPDATES_HOME", str(state))
    monkeypatch.setattr(mod, "GitHub", FakeGitHub)
    monkeypatch.setattr(mod, "_live", lambda _transport: fake_live)
    monkeypatch.setattr(mod, "_repair", lambda *_args: None)
    monkeypatch.setattr(mod.publish, "dead_fraction", lambda _live: 0.0)
    monkeypatch.setattr(mod, "_pending", lambda *_args: set())

    rc = mod._gc(argparse.Namespace(keep=3, dead=0.5))
    assert rc == 0
    assert (span_dir / f"{live_pack}.0-4").exists()
    assert not (span_dir / f"{dead_pack}.0-4").exists()


def test_installer_release_problem_blocks_partial_or_failed_releases() -> None:
    mod = _load_publish_updates()

    class StubGitHub(mod.GitHub):
        def __init__(self, release_obj: dict | None, runs_obj: dict | None) -> None:
            self.calls = 0
            self._token = "t"
            self._release_obj = release_obj
            self._runs_obj = runs_obj

        def api(self, *arguments: str, missing_ok: bool = False) -> dict | list | None:
            path = arguments[-1]
            if "/releases/tags/" in path:
                return self._release_obj
            if "/actions/workflows/release.yml/runs" in path:
                return self._runs_obj
            return None

    commit = "a" * 40
    assert "only after" in (StubGitHub(None, None).installer_release_problem(commit, "v1.15.2") or "")
    assert "only after" in (StubGitHub({"draft": True, "body": ""}, None).installer_release_problem(commit, "v1.15.2") or "")
    assert "partial release" in (
        StubGitHub(
            {"draft": False, "body": "## Not in this release\n\n- macOS Apple Silicon App: its build failed.\n"},
            {"workflow_runs": [{"id": 1, "status": "completed", "conclusion": "success"}]},
        ).installer_release_problem(commit, "v1.15.2") or ""
    )
    assert "conclusion=failure" in (
        StubGitHub(
            {"draft": False, "body": ""},
            {"workflow_runs": [{"id": 42, "status": "completed", "conclusion": "failure"}]},
        ).installer_release_problem(commit, "v1.15.2") or ""
    )
    assert "status=in_progress" in (
        StubGitHub(
            {"draft": False, "body": ""},
            {"workflow_runs": [{"id": 43, "status": "in_progress", "conclusion": None}]},
        ).installer_release_problem(commit, "v1.15.2") or ""
    )
    # Intentional omitted note (Windows on Arm) + completed/success run is allowed.
    assert StubGitHub(
        {"draft": False, "body": "## Not in this release\n\n- Windows on Arm: not built yet; Windows x64 comes first.\n"},
        {"workflow_runs": [{"id": 44, "status": "completed", "conclusion": "success"}]},
    ).installer_release_problem(commit, "v1.15.2") is None


def test_run_repairs_lost_pointer_even_when_commit_is_already_in_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_publish_updates()
    commit = "b" * 40
    state = tmp_path / "updates"
    (state / "history").mkdir(parents=True)
    repaired_pointer = state / "history" / "00000007-latest.json"
    repaired_pointer.write_text('{"signed":"{}","signature":"00"}\n', encoding="utf-8")

    uploaded: list[str] = []

    class FakeGitHub:
        def __init__(self) -> None:
            self.calls = 0

        def release(self) -> dict:
            return {"id": 1, "assets": {}}

        def upload(self, _release: dict, path: Path) -> None:
            uploaded.append(path.name)

    live = publish.Live(
        latest=channels.Channel(
            sequence=7, published_at="2026-12-15T00:00:00Z", version="1.15.2", announce=False,
            build=commit[:12], notes="", commit=commit, shell_compat=1, layers={}, packs={},
        ),
        repair=[channels.LATEST],
    )
    decision = publish.Decision(
        commit=commit, version="1.15.2", base="py3.12-" + "0" * 16, shell_compat=1,
        runtime_changed=False, shell_changed=False, runtime={}, refused="",
    )
    monkeypatch.setenv("OPENPROGRAM_UPDATES_HOME", str(state))
    monkeypatch.setattr(mod, "GitHub", FakeGitHub)
    monkeypatch.setattr(mod, "_commit", lambda _ref: commit)
    monkeypatch.setattr(mod, "_decision", lambda _opts, *, transport=None: (commit, live, decision, transport))

    rc = mod._run(argparse.Namespace(commit="refs/heads/main", release=None, allow_partial=False))
    assert rc == 0
    assert uploaded == ["00000007-latest.json"]


def test_installer_release_problem_distinguishes_runs_on_same_head_sha() -> None:
    mod = _load_publish_updates()
    yaml = pytest.importorskip("yaml")
    workflow = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    assert "run-name" in workflow
    assert "runtime_layers_only" in workflow["run-name"]
    assert "rehearse" in workflow["run-name"]
    assert "inputs.tag" in workflow["run-name"]

    class MultiRunGitHub(mod.GitHub):
        def __init__(self, runs: list[dict], jobs_by_id: dict[int, list[dict]] | None = None) -> None:
            self.calls = 0
            self._token = "t"
            self._runs = runs
            self._jobs = jobs_by_id or {}

        def api(self, *arguments: str, missing_ok: bool = False) -> dict | list | None:
            path = arguments[-1]
            if "/releases/tags/" in path:
                return {"draft": False, "body": ""}
            if "/actions/workflows/release.yml/runs" in path:
                return {"workflow_runs": self._runs}
            for run_id, jobs in self._jobs.items():
                if f"/actions/runs/{run_id}/jobs" in path:
                    return {"jobs": jobs}
            return None

    commit = "c" * 40
    # (a) Subsequent failed/in-progress rehearsal & runtime-layers runs do not block passing v1.15.3 release.
    gh_a = MultiRunGitHub([
        {"id": 103, "display_title": "Release rehearsal v1.15.3", "status": "completed", "conclusion": "failure"},
        {"id": 102, "display_title": "Release (runtime layers)", "status": "in_progress", "conclusion": None},
        {"id": 101, "display_title": "Release v1.15.3", "status": "completed", "conclusion": "success"},
    ])
    assert gh_a.installer_release_problem(commit, "v1.15.3") is None

    # (b) Subsequent passing runtime-layers or other-tag run does not mask a failed v1.15.3 release.
    gh_b = MultiRunGitHub([
        {"id": 203, "display_title": "Release (runtime layers)", "status": "completed", "conclusion": "success"},
        {"id": 202, "display_title": "Release v1.15.4", "status": "completed", "conclusion": "success"},
        {"id": 201, "display_title": "Release v1.15.3", "status": "completed", "conclusion": "failure"},
    ])
    assert "run 201" in (gh_b.installer_release_problem(commit, "v1.15.3") or "")

    # A release started again from a later commit of main: that run built it, not the
    # cancelled one of the tag's own commit.
    gh_later = MultiRunGitHub([
        {"id": 212, "display_title": "Release v1.17.0", "status": "completed", "conclusion": "success", "head_sha": "d" * 40},
        {"id": 211, "display_title": "Release v1.17.0", "status": "completed", "conclusion": "cancelled", "head_sha": commit},
    ])
    listed = gh_later.api
    gh_later.api = lambda *arguments, **options: (
        {"workflow_runs": [run for run in gh_later._runs if run["head_sha"] == commit]}
        if f"head_sha={commit}" in arguments[-1] else listed(*arguments, **options))
    assert gh_later.installer_release_problem(commit, "v1.17.0") is None

    # (c) Legacy "Release" runs inspect /jobs to skip runtime-layers-only and rehearsals.
    gh_c = MultiRunGitHub(
        [
            {"id": 303, "display_title": "Release", "status": "completed", "conclusion": "failure"},
            {"id": 302, "display_title": "Release", "status": "completed", "conclusion": "failure"},
            {"id": 301, "display_title": "Release", "status": "completed", "conclusion": "success"},
        ],
        jobs_by_id={
            303: [{"name": "office", "conclusion": "skipped"}],
            302: [{"name": "office", "conclusion": "success"}, {
                "name": "publish", "status": "completed",
                "steps": [{"name": "List what a release of this commit would carry", "conclusion": "success"}],
            }],
            301: [{"name": "office", "conclusion": "success"}, {
                "name": "publish", "status": "completed",
                "steps": [{"name": "Publish GitHub Release", "conclusion": "success"}],
            }],
        },
    )
    assert gh_c.installer_release_problem(commit, "v1.15.2") is None


def test_cached_transport_does_not_duplicate_on_span_when_local_pack_truncates_mid_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_publish_updates()
    pack = "pack-999999999999.pack"
    payload = b"0123456789abcdefghij"
    s0 = Span(0, 10, ())
    s1 = Span(10, 20, ())
    cache_dir = tmp_path / "state" / "packs"
    cache_dir.mkdir(parents=True)
    local_pack = cache_dir / pack
    local_pack.write_bytes(payload[:15])  # shorter than s1.end, but trick stat().st_size once

    real_stat = Path.stat

    class FakeStat:
        def __init__(self, orig) -> None:
            self.st_size = 20
            self.st_mode = orig.st_mode
            self.st_mtime_ns = orig.st_mtime_ns

    stat_calls = {"n": 0}

    def fake_stat(self: Path, *args, **kwargs):
        orig = real_stat(self, *args, **kwargs)
        if self == local_pack and stat_calls["n"] == 0:
            stat_calls["n"] += 1
            return FakeStat(orig)
        return orig

    monkeypatch.setattr(Path, "stat", fake_stat)

    with _PackServer({pack: payload}) as srv:
        transport = mod.CachedTransport(cache_dir, known_assets={pack}, base_url=f"http://127.0.0.1:{srv.port}")
        out = tmp_path / "out"
        out.mkdir()
        seen: list[tuple[int, int, bytes]] = []
        files = transport.spans(
            pack, [s0, s1], out,
            on_span=lambda span, path: seen.append((span.start, span.end, path.read_bytes())),
        )
        assert [p.read_bytes() for p in files] == [payload[0:10], payload[10:20]]
        assert sorted(seen) == [(0, 10, payload[0:10]), (10, 20, payload[10:20])]
        assert len(srv.requests) == 2


def test_the_publishers_store_keeps_only_what_the_next_build_can_use(tmp_path, monkeypatch):
    """Every release builds in it, and no Worker runs from it to clean it."""
    mod = _load_publish_updates()
    monkeypatch.setenv("OPENPROGRAM_UPDATES_HOME", str(tmp_path))
    layout = make_layout(tmp_path / "store" / "runtime")
    last, commit = "20261201T000000Z-aaaaaaaaaaaa", "b" * 40
    make_version(layout, last, frontend="the last one")
    (layout.bases / "py3.12-ffffffffffffffff").mkdir()

    def build(_layout, request):
        assert (request.commit, request.parent) == (commit, last)
        new = make_version(layout, "20261202T000000Z-bbbbbbbbbbbb", commit=commit, frontend="this one")
        return SimpleNamespace(version=new.name)

    monkeypatch.setattr(mod.builder, "build_version", build)
    bundle = mod._frontend(commit)
    assert (bundle / "index.html").read_text() == "this one"
    [manifest] = store.list_versions(layout)
    assert manifest["commit"] == commit and store.changed_files(layout.version(manifest["id"]), BASE) == []
    assert [entry.name for entry in layout.bases.iterdir()] == [BASE]
    assert [entry.name for entry in layout.frontends.iterdir()] == [f"{manifest['frontend_sha']}.zip"]


def _written(path: Path, days: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"pack")
    for entry in (path, path.parent):
        os.utime(entry, (time.time() - days * 86400,) * 2)
    return path


def test_what_a_cut_off_publisher_left_is_removed_and_what_another_one_writes_is_not(tmp_path, monkeypatch):
    mod = _load_publish_updates()
    monkeypatch.setenv("OPENPROGRAM_UPDATES_HOME", str(tmp_path))
    layout = make_layout(tmp_path / "store" / "runtime")
    for name in ("old-lock", "new-lock"):
        (layout.toolchain / name).mkdir(parents=True)
    os.utime(layout.toolchain / "old-lock", (0, 0))
    left = _written(tmp_path / "out/repack/.pack-10351.tmp", days=2)
    # One from an older checkout, which knows no lock.
    beside = _written(tmp_path / "out/bbbbbbbbbbbb/latest.json", days=0)
    packs = _written(tmp_path / "packs/pack-aaaaaaaaaaaa.pack", days=9)

    with mod._publishing(), mod._out("cccccccccccc") as out:
        assert not left.parent.exists() and packs.exists()
        assert [entry.name for entry in layout.toolchain.iterdir()] == ["new-lock"]
        _written(out / "code.pack", days=0)
    assert [entry.name for entry in (tmp_path / "out").iterdir()] == ["bbbbbbbbbbbb"]
    assert beside.exists() and packs.exists()


def test_a_second_publisher_waits_until_the_first_one_ends(tmp_path, monkeypatch, capsys):
    mod = _load_publish_updates()
    monkeypatch.setenv("OPENPROGRAM_UPDATES_HOME", str(tmp_path))
    first_ended, order = threading.Event(), []

    def second() -> None:
        with mod._publishing():
            order.append(first_ended.is_set())

    waiting = threading.Thread(target=second, daemon=True)
    with mod._publishing():
        waiting.start()
        said, until = "", time.monotonic() + 20
        while "another publisher is at work" not in said and time.monotonic() < until:
            said += capsys.readouterr().err
            time.sleep(0.01)
        assert "another publisher is at work" in said and order == []
        first_ended.set()
    waiting.join(20)
    assert order == [True]


def test_a_file_that_is_gone_does_not_cost_the_one_online(tmp_path):
    mod = _load_publish_updates()
    calls = []

    class Offline(mod.GitHub):
        def __init__(self) -> None:
            self.calls = 0

        def api(self, *arguments: str, missing_ok: bool = False) -> dict:
            calls.append(arguments)
            return {"id": 2}

    release = {"id": 1, "assets": {"latest.json": 1}}
    with pytest.raises(mod.Failed, match="latest.json was not uploaded"):
        Offline().upload(release, tmp_path / "latest.json")
    assert calls == [] and release["assets"] == {"latest.json": 1}


def test_the_commands_that_write_packs_clear_the_publishers_folder(tmp_path, monkeypatch):
    mod = _load_publish_updates()
    monkeypatch.setenv("OPENPROGRAM_UPDATES_HOME", str(tmp_path))
    left = _written(tmp_path / "out/0123456789ab/code.pack", days=2)
    monkeypatch.setattr(mod, "_gc", lambda _options: 0 if not left.exists() else 1)
    monkeypatch.setattr(sys, "argv", ["publish-updates.py", "gc"])
    assert mod.main() == 0
