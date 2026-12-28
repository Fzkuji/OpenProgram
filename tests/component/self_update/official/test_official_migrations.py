"""Official migrations with a local directory as transport and disposable Git histories."""
from __future__ import annotations

import json
import os

import pytest

from openprogram.operations.self_update.official import channel as channels
from openprogram.operations.self_update.official import objects, replay
from openprogram.operations.self_update.official.repository import ReleaseError
from openprogram.operations.self_update.versions import impact, store
from tests.component.self_update.versions.test_build import git, log  # noqa: F401
from tests.support.copies import copy_checkouts, prepared

from .test_updates import World

pytestmark = pytest.mark.skipif(os.name == "nt", reason="build stubs are POSIX shell")


@pytest.fixture
def line(tmp_path, log, monkeypatch):  # noqa: F811
    monkeypatch.setenv(channels.POINTER_VARIABLE, "latest")
    copy_checkouts(prepared(World.build_start)[0], tmp_path)
    served = tmp_path / "server"
    served.mkdir()
    return World(tmp_path, (served, "", []))


def test_official_boundary_survives_skipped_previews_and_replay(line, monkeypatch):
    line.publish(message="change\n\nDestructive-Migration: declared")
    boundary = git(line.source, "rev-parse", "HEAD")
    line.publish({"openprogram/module.py": "number = 3\n"})
    line.publish({"openprogram/module.py": "number = 4\n"}, release="v9.9.9")
    live = line.live()
    assert live.layers["code"][1].meta["migration_boundary"] == boundary
    assert live.announced_layers["code"][1].meta["migration_boundary"] == boundary
    seeds = store.list_versions(line.ci)
    assert len(seeds) == 3 and all(m["migration_boundary"] == boundary for m in seeds)
    assert all(store.destructive_migration(seeds[0], seed) is None for seed in seeds)
    line.give_base()
    line.own_commit("own.py", "mine = True\n", "mine")
    monkeypatch.delenv(channels.POINTER_VARIABLE)
    transport = channels.DirectoryTransport(line.served)
    result = line.run(transport=transport)
    assert result.outcome == replay.ACTIVATED, result.message
    [version] = line.activated
    manifest = store.read_manifest(line.layout, version)
    assert manifest["migration_boundary"] == boundary
    assert store.read_manifest(line.layout, manifest["parent"])["migration_boundary"] == boundary
    assert "migration" not in impact.between(line.layout, manifest["parent"], version).parts
    assert store.destructive_migration({}, manifest) == "declared"
    assert store.destructive_migration(manifest, {**manifest, "destructive_migration": "local"}) == "local"


@pytest.mark.parametrize("legacy", [True, False])
def test_official_boundary_reused_after_failed_trial_only_if_preserved(line, legacy):
    line.publish(message="change\n\nDestructive-Migration: declared")
    line.give_base()
    transport = channels.DirectoryTransport(line.served)
    line.fail_trial = lambda version: True
    assert line.run(transport=transport).outcome == replay.ABORTED
    if legacy:
        # Simulate a cached version of this same commit built by an older client.
        [attempt] = line.trials
        cached = store.read_manifest(line.layout, attempt)
        cached.pop("migration_boundary")
        cached["id"] = "legacy"
        folder = line.layout.version(attempt).rename(line.layout.version("legacy"))
        (folder / "version.json").write_text(json.dumps(cached))
    line.fail_trial = lambda version: False
    assert line.run(transport=transport).outcome == replay.ACTIVATED
    [version] = line.activated
    assert len(line.build_calls) == (2 if legacy else 1)
    assert line.trials[-1] == version
    assert store.read_manifest(line.layout, version)["migration_boundary"] == git(line.source, "rev-parse", "HEAD")


def test_official_boundary_is_not_inferred_from_notes_and_changes_at_the_next_declaration(line):
    transport = channels.DirectoryTransport(line.served)
    line.publish(message="Destructive-Migration: this is a subject")
    line.give_base()
    assert line.run(transport=transport).outcome == replay.ACTIVATED
    [old] = line.activated
    assert "migration_boundary" not in store.read_manifest(line.layout, old)
    line.publish({"openprogram/module.py": "number = 3\n"}, message="one\n\nDestructive-Migration: declared")
    line.publish({"openprogram/module.py": "number = 4\n"}, message="two\n\nDestructive-Migration: declared")
    assert line.run(transport=transport).outcome == replay.ACTIVATED
    new = line.activated[-1]
    assert store.read_manifest(line.layout, new)["migration_boundary"] == git(line.source, "rev-parse", "HEAD")
    assert "migration" in impact.between(line.layout, old, new).parts
    line.publish({"openprogram/module.py": "number = 5\n"})
    assert line.run(transport=transport).outcome == replay.ACTIVATED
    assert "migration" not in impact.between(line.layout, new, line.activated[-1]).parts


@pytest.mark.parametrize("value", [None, 1, "", "b" * 12, "B" * 40, "declared"])
def test_official_boundary_rejects_malformed_code_layers(value):
    data = json.dumps({"schema": objects.SCHEMA, "layer": "code", "entries": [],
                       "meta": {"migration_boundary": value}}).encode()
    with pytest.raises(ReleaseError, match="migration boundary"):
        objects.read_layer("code", "digest", objects.Location("pack", 0, len(data)), lambda _: {"digest": data})
