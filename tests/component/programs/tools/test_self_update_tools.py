from __future__ import annotations

from dataclasses import replace
import asyncio
import json
import os
from pathlib import Path
import subprocess

import pytest

from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.operations.self_update import SelfUpdateStore, UpdatePhase
from openprogram.state.worktree.types import Worktree, WorktreeStatus

from openprogram.programs.tools.system.self_update import (
    SelfUpdateToolError,
    _cancel_iteration,
    _prepare_version_update,
    _status_update,
)
from openprogram.programs.tools.system import self_update as self_update_module
from tests.support.copies import copy_checkouts, prepared


@pytest.fixture(autouse=True)
def _isolated_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from openprogram.state import paths
    from openprogram.runtime.permissions import authority

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "profile")
    authority._reset_owner_cache_for_tests()
    from openprogram.host._platform import runtime_layout
    from openprogram.operations.self_update.control import backend
    running = runtime_layout.CurrentRuntime(runtime_layout.Layout(tmp_path / "profile" / "runtime"), "running-version")
    monkeypatch.setattr(runtime_layout, "current_runtime", lambda *_: running)
    monkeypatch.setattr(backend, "select", lambda *_: "versions")
    monkeypatch.setattr(backend, "launch", lambda *_: None)
    from types import SimpleNamespace
    monkeypatch.setattr("openprogram.runtime.conversation.model_tools.load_agent_profile", lambda _: {"id": "main"})
    monkeypatch.setattr("openprogram.runtime.conversation.model_tools.resolve_model", lambda *a: SimpleNamespace(provider="fake", id="fixed"))


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, text=True, capture_output=True, check=True
    )
    return result.stdout.strip()


def _build_candidate(folder: Path) -> tuple[str, str]:
    source = folder / "repo"
    worktree = folder / "work" / "candidate"
    source.mkdir()
    _git(source, "init", "-b", "local")
    # The verifier intentionally ignores user Git configuration. Keep fixture
    # checkout normalization identical with and without the host's autocrlf.
    _git(source, "config", "core.autocrlf", "false")
    _git(source, "config", "user.email", "tests@example.com")
    _git(source, "config", "user.name", "Tests")
    (source / "pyproject.toml").write_text(
        "[project]\nname = \"openprogram\"\nversion = \"0.1.0\"\n",
        encoding="utf-8",
    )
    (source / "base.txt").write_text("base\n", encoding="utf-8")
    _git(source, "add", "base.txt", "pyproject.toml")
    _git(source, "commit", "-m", "base")
    base_sha = _git(source, "rev-parse", "HEAD")
    _git(source, "worktree", "add", "-b", "candidate", str(worktree), "HEAD")
    (worktree / "feature.txt").write_text("candidate\n", encoding="utf-8")
    _git(worktree, "add", "feature.txt")
    _git(worktree, "commit", "-m", "candidate")
    return base_sha, _git(worktree, "rev-parse", "HEAD")


def _candidate(tmp_path: Path) -> tuple[Worktree, str, str]:
    """The version store's repository and a task's worktree with one commit on top, as copies of the ones built first."""
    built, (base_sha, candidate_sha) = prepared(_build_candidate)
    runtime = tmp_path / "profile" / "runtime"
    copy_checkouts(built, runtime)
    return (
        Worktree(
            id="wt_candidate",
            source_repo=str(runtime / "repo"),
            worktree_path=str(runtime / "work" / "candidate"),
            branch_name="candidate",
            base_ref=base_sha,
            status=WorktreeStatus.ACTIVE,
            parent_session="session-1",
        ),
        base_sha,
        candidate_sha,
    )


class _Manager:
    def __init__(self, worktree: Worktree | None) -> None:
        self.worktree = worktree

    def get_worktree(self, worktree_id: str) -> Worktree | None:
        return self.worktree if self.worktree and self.worktree.id == worktree_id else None

    def list_worktrees(self) -> list[Worktree]:
        return [self.worktree] if self.worktree else []


def _request(source: str = "web", **overrides: object) -> TurnRequest:
    from openprogram.runtime.permissions.authority import local_owner_authority

    values = {
        "session_id": "session-1",
        "user_text": "update OpenProgram",
        "agent_id": "main",
        "source": source,
        **local_owner_authority(),
        **overrides,
    }
    return TurnRequest(**values)


def _prepare(
    worktree: Worktree,
    store: SelfUpdateStore,
    *,
    req: TurnRequest | None = None,
):
    return _prepare_version_update(
        task="candidate",
        goal="Add self-update chat handoff",
        assertions=["The request is durable"],
        iteration_policy=None,
        req=req or _request(),
        assistant_id="turn-1_reply",
        manager=_Manager(worktree),
        store=store,
    )


def test_public_status_does_not_create_an_absent_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SelfUpdateStore(tmp_path / "absent")
    request = _request()
    monkeypatch.setattr(self_update_module, "_turn_context", lambda: (request, "turn-1_reply"))
    monkeypatch.setattr(self_update_module, "SelfUpdateStore", lambda: store)

    result = asyncio.run(self_update_module.self_update.execute("status-empty", {"action": "status"}, None, None,
    ))

    assert result.is_error
    assert not store.root.exists(), "A status query must not create the update directory or lock"


def test_public_status_projects_verified_runtime_not_unbound_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from openprogram.operations.self_update.control.recovery import SYSTEM_CHECKS

    worktree, _base_sha, candidate_sha = _candidate(tmp_path)
    store = SelfUpdateStore(tmp_path / "state")
    prepared = _prepare(worktree, store)
    update_id = prepared["update_id"]
    for phase in (UpdatePhase.BUILDING, UpdatePhase.READY, UpdatePhase.ACTIVATING):
        store.transition(update_id, phase)
    gate = dict(schema=1, candidate_sha=candidate_sha, attempt=1,
                worker_pid=12345, verified_at=time.time(),
                checks={name: True for name in SYSTEM_CHECKS})
    state = store.transition(update_id, UpdatePhase.VERIFYING, detail={
        "system_gate": gate, "current_revision": "3" * 40,
    })
    request = _request()
    monkeypatch.setattr(self_update_module, "_turn_context", lambda: (request, "turn-1_reply"))
    monkeypatch.setattr(self_update_module, "SelfUpdateStore", lambda: store)

    result = asyncio.run(self_update_module.self_update.execute("status-verifying", {"action": "status", "update_id": update_id}, None, None,
    ))
    assert not result.is_error, result.content
    status = json.loads(result.content[0].text)

    assert status["candidate_revision"] == candidate_sha
    assert status["last_verified_runtime"]["candidate_sha"] == candidate_sha
    assert status["last_verified_runtime"]["verified_at"] == gate["verified_at"]
    assert status["state_revision"] == state.revision
    assert status["target_app"] == "/Applications/OpenProgram.app"
    assert status["progress"] == "Checking that the new version works on your real setup."
    assert list(status)[0] == "progress"


@pytest.mark.parametrize("mode", [0o600, 0o644])
def test_public_status_requires_private_verifier_config(tmp_path, monkeypatch, mode):
    worktree, _, candidate_sha = _candidate(tmp_path)
    store = SelfUpdateStore(tmp_path / "state")
    update_id = _prepare(worktree, store)["update_id"]
    request = _request()
    monkeypatch.setattr(self_update_module, "_turn_context", lambda: (request, "turn-1_reply"))
    monkeypatch.setattr(self_update_module, "SelfUpdateStore", lambda: store)
    path = store.root / update_id / "verifier-config.json"
    path.chmod(mode)
    before = path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_mode

    result = asyncio.run(self_update_module.self_update.execute("status-private-config", {"action": "status", "update_id": update_id}, None, None,
    ))

    # Windows keeps inherited ACLs; POSIX mode bits are not access authority.
    assert result.is_error == (os.name != "nt" and bool(mode & 0o077))
    if not result.is_error:
        assert json.loads(result.content[0].text)["update_id"] == update_id
    else:
        assert str(store.root) not in str(result.content)
    assert (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_mode) == before


def test_prepare_pins_git_derived_candidate_and_never_executes_it(tmp_path: Path) -> None:
    worktree, base_sha, candidate_sha = _candidate(tmp_path)
    marker = Path(worktree.worktree_path) / "executed"
    (Path(worktree.worktree_path) / "setup.py").write_text(
        "from pathlib import Path\nPath('executed').write_text('bad')\n",
        encoding="utf-8",
    )
    _git(Path(worktree.worktree_path), "add", "setup.py")
    _git(Path(worktree.worktree_path), "commit", "-m", "metadata trap")
    candidate_sha = _git(Path(worktree.worktree_path), "rev-parse", "HEAD")
    store = SelfUpdateStore(tmp_path / "state")

    result = _prepare(worktree, store)
    record = store.load(result["update_id"])

    assert result["phase"] == UpdatePhase.PREPARING.value
    assert record.request.base_sha == base_sha
    assert record.request.candidate_sha == candidate_sha
    assert record.request.changed_paths == ("feature.txt", "setup.py")
    assert record.request.origin_turn_id == "turn-1_reply".removesuffix("_reply")
    assert marker.exists() is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"authority_tier": "paired", "speaker_kind": "human"},
        {"principal_id": "owner/install/ffffffffffffffff"},
    ],
)
def test_prepare_body_rejects_anyone_but_the_owner(
    tmp_path: Path, overrides: dict[str, object]
) -> None:
    from openprogram.runtime.permissions.refusal import Refused

    worktree, _base_sha, candidate_sha = _candidate(tmp_path)
    req = _request("web", **overrides)

    with pytest.raises(Refused, match="the owner"):
        _prepare(
            worktree,
            SelfUpdateStore(tmp_path / "state"),
            req=req,
        )


@pytest.mark.parametrize(
    ("source", "overrides"),
    [
        ("cron", {"interaction": "non-interactive"}),
        ("scheduler", {"interaction": "non-interactive"}),
        ("agent_spawn", {"interaction": "non-interactive", "speaker_kind": "runtime"}),
        ("mcp", {"interaction": "non-interactive", "speaker_kind": "client"}),
    ],
)
def test_prepare_body_accepts_the_owner_with_nobody_attending(
    tmp_path: Path, source: str, overrides: dict[str, object]
) -> None:
    worktree, _base_sha, candidate_sha = _candidate(tmp_path)
    store = SelfUpdateStore(tmp_path / "state")
    prepared = _prepare(worktree, store, req=_request(source, **overrides))
    assert store.load(prepared["update_id"]).state.phase is UpdatePhase.PREPARING


def test_prepare_rejects_a_worktree_that_is_not_active(tmp_path: Path) -> None:
    worktree, _base_sha, _candidate_sha = _candidate(tmp_path)

    with pytest.raises(SelfUpdateToolError, match="must be active"):
        _prepare(replace(worktree, status=WorktreeStatus.KEPT), SelfUpdateStore(tmp_path / "state"))


def test_prepare_disables_repository_fsmonitor_hook(tmp_path: Path) -> None:
    worktree, _base_sha, candidate_sha = _candidate(tmp_path)
    candidate = Path(worktree.worktree_path)
    marker = tmp_path / "fsmonitor-executed"
    hook = candidate / "fsmonitor.sh"
    hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n", encoding="utf-8")
    hook.chmod(0o755)
    _git(candidate, "add", "fsmonitor.sh")
    _git(candidate, "commit", "-m", "add fsmonitor probe")
    candidate_sha = _git(candidate, "rev-parse", "HEAD")
    _git(candidate, "config", "core.fsmonitor", str(hook))

    _prepare(worktree, SelfUpdateStore(tmp_path / "state"))

    assert marker.exists() is False


@pytest.mark.parametrize(
    ("goal", "assertions"),
    [("", ["one"]), ("goal", []), ("goal", "not-a-list")],
)
def test_prepare_rejects_malformed_acceptance_contract(
    tmp_path: Path, goal: str, assertions: object
) -> None:
    worktree, _base_sha, candidate_sha = _candidate(tmp_path)

    with pytest.raises(SelfUpdateToolError):
        _prepare_version_update(
            task="candidate",
            goal=goal,
            assertions=assertions,  # type: ignore[arg-type]
            iteration_policy=None,
            req=_request(),
            assistant_id="turn-1_reply",
            manager=_Manager(worktree),
            store=SelfUpdateStore(tmp_path / "state"),
        )


def test_prepare_aborts_request_when_the_controller_cannot_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree, _base_sha, candidate_sha = _candidate(tmp_path)
    store = SelfUpdateStore(tmp_path / "state")
    from openprogram.operations.self_update.control import backend
    monkeypatch.setattr(backend, "launch", lambda *_: (_ for _ in ()).throw(RuntimeError("launch denied")))

    with pytest.raises(SelfUpdateToolError, match="controller could not be started"):
        _prepare(worktree, store)

    assert store.load_active() is None
    update_dirs = list((tmp_path / "state").glob("su_*"))
    assert len(update_dirs) == 1
    assert store.load(update_dirs[0].name).state.phase is UpdatePhase.ABORTED


def test_status_and_cancel_work_from_any_conversation_of_the_owner(tmp_path: Path) -> None:
    worktree, _base_sha, candidate_sha = _candidate(tmp_path)
    store = SelfUpdateStore(tmp_path / "state")
    prepared = _prepare(worktree, store)

    status = _status_update(
        update_id=prepared["update_id"], req=_request(), store=store
    )
    assert status["phase"] == "preparing"
    assert status["candidate_revision"] == candidate_sha
    assert status["target_app"] == "/Applications/OpenProgram.app"
    assert status["rollback_available"] is False
    assert status["verifier_verdict"] is None

    foreign = _request(session_id="other")
    assert _status_update(update_id=prepared["update_id"], req=foreign, store=store)["phase"] == "preparing"

    cancelled = _cancel_iteration(update_id=prepared["update_id"], req=foreign, store=store)
    assert cancelled == {"root_id": prepared["update_id"], "status": "stopped"}
    assert store.load(prepared["update_id"]).state.phase is UpdatePhase.ABORTED


def test_prepare_publishes_bound_verifier_config_before_launch(tmp_path, monkeypatch):
    from openprogram.operations.self_update.verification.verifier_config import load_verifier_config
    from openprogram.operations.self_update.verification.verifier_config import config_evidence
    worktree, _, candidate_sha = _candidate(tmp_path)
    store = SelfUpdateStore(tmp_path / "state")
    seen = []
    def launch(_store, update_id):
        record = store.load(update_id)
        config = load_verifier_config(store, record)
        assert config_evidence(config) in record.request.pre_update_evidence
        assert config["model_override"] == "fake/fixed"
        assert config["tools_override"] == ["read", "glob", "grep", "list", "self_update_observe"]
        seen.append(update_id)
    monkeypatch.setattr("openprogram.operations.self_update.control.backend.launch", launch)
    result = _prepare(worktree, store)
    assert seen == [result["update_id"]]


def test_a_config_frozen_with_another_fallback_still_loads(tmp_path, monkeypatch):
    from openprogram.operations.self_update.verification import verifier_config
    worktree, _, candidate_sha = _candidate(tmp_path)
    store = SelfUpdateStore(tmp_path / "state")
    current = verifier_config._response_format
    monkeypatch.setattr(verifier_config, "_response_format",
                        lambda request, attempt: {**current(request, attempt), "fallback": "auto"})
    result = _prepare(worktree, store)
    monkeypatch.setattr(verifier_config, "_response_format", current)

    config = verifier_config.load_verifier_config(store, store.load(result["update_id"]))
    assert config["response_format"]["fallback"] == "auto"


def test_a_config_frozen_without_the_evidence_pattern_still_loads(tmp_path, monkeypatch):
    from copy import deepcopy
    from openprogram.operations.self_update.verification import verifier_config
    worktree, _, candidate_sha = _candidate(tmp_path)
    store = SelfUpdateStore(tmp_path / "state")
    current = verifier_config._response_format
    def unpatterned(request, attempt):
        frozen = deepcopy(current(request, attempt))
        assertion = frozen["schema"]["properties"]["assertions"]["items"]
        assertion["properties"]["evidence_refs"]["items"] = {"type": "string", "minLength": 1}
        return frozen
    monkeypatch.setattr(verifier_config, "_response_format", unpatterned)
    result = _prepare(worktree, store)
    monkeypatch.setattr(verifier_config, "_response_format", current)

    verifier_config.load_verifier_config(store, store.load(result["update_id"]))


def test_a_verdict_citing_a_file_instead_of_an_observation_fails_the_schema(tmp_path):
    from openprogram.models.providers.structured_output import normalize_response_format, parse_and_validate_json
    from openprogram.operations.self_update.verification import verifier_config
    worktree, _, candidate_sha = _candidate(tmp_path)
    store = SelfUpdateStore(tmp_path / "state")
    request = store.load(_prepare(worktree, store)["update_id"]).request
    output = normalize_response_format(verifier_config._response_format(request, 1))
    observed = "observation:" + "a" * 32 + ":" + "b" * 64
    def verdict(*refs):
        return json.dumps(dict(schema=1, update_id=request.update_id, candidate_sha=candidate_sha, attempt=1,
                               verdict="fail", assertions=[dict(id="acceptance-1", status="fail", entry="test:python",
                               observation="The marker is missing", evidence_refs=list(refs), observed_at=1.0)]))

    parse_and_validate_json(verdict(observed), output)
    with pytest.raises(Exception):
        parse_and_validate_json(verdict(observed, "/Applications/OpenProgram.app/page.html:80"), output)


def test_snapshot_write_failure_does_not_publish_partial_update(tmp_path, monkeypatch):
    worktree, _, candidate_sha = _candidate(tmp_path)
    store = SelfUpdateStore(tmp_path / "state")
    original_write = store._write_json
    def fail_config(path, value):
        if path.name == "verifier-config.json":
            raise OSError("disk write failed")
        return original_write(path, value)
    monkeypatch.setattr(store, "_write_json", fail_config)
    monkeypatch.setattr("openprogram.operations.self_update.control.backend.launch",
                        lambda *_: pytest.fail("partial update launched"))
    with pytest.raises(OSError, match="disk write failed"):
        _prepare(worktree, store)
    assert store.load_active() is None
    assert not list(store.root.glob("su_*"))


def _undo(store: SelfUpdateStore, target: str, manager: object) -> dict:
    return self_update_module._undo_update(
        target=target, req=_request(), assistant_id="assistant-1", manager=manager, store=store,
    )


def test_undo_in_a_developer_checkout_activates_nothing(tmp_path, monkeypatch):
    from openprogram.operations.self_update.control import backend

    monkeypatch.setattr(backend, "select", lambda *_: backend.CHECKOUT)
    assert _undo(SelfUpdateStore(tmp_path / "state"), "abc1234", _Manager(None))["activated"] is False


def test_undo_outside_the_version_store_is_refused(tmp_path, monkeypatch):
    from openprogram.operations.self_update.control import backend

    monkeypatch.setattr(backend, "select", lambda *_: backend.PACKAGED)
    with pytest.raises(self_update_module.SelfUpdateToolError, match="does not run from the version store"):
        _undo(SelfUpdateStore(tmp_path / "state"), "abc1234", _Manager(None))


def test_undo_needs_a_target(tmp_path):
    with pytest.raises(self_update_module.SelfUpdateToolError, match="target is required"):
        _undo(SelfUpdateStore(tmp_path / "state"), "  ", _Manager(None))


def test_undo_under_the_version_store_resolves_the_target_before_handing_off(tmp_path, monkeypatch):
    from openprogram.operations.self_update.control import backend, undo

    monkeypatch.setattr(backend, "select", lambda *_: backend.VERSIONS)
    monkeypatch.setattr(backend, "require_host", lambda _name: None)
    seen: list[object] = []
    plan = undo.UndoPlan(undo.UNDO_TO, "v1", "a" * 40, "b" * 40, "subject", version="v1")
    monkeypatch.setattr(undo, "plan", lambda layout, target: seen.append((layout.root, target)) or plan)
    monkeypatch.setattr(self_update_module, "_submit_version_undo", lambda value, **_: {"plan": value})

    assert _undo(SelfUpdateStore(tmp_path / "state"), " v1 ", _Manager(None)) == {"plan": plan}
    assert seen == [(tmp_path / "profile" / "runtime", "v1")]


@pytest.mark.parametrize("name, answer", [("checkout", "activates nothing"), ("packaged", "No update request was created")])
def test_prepare_outside_the_version_store_creates_no_request(tmp_path, monkeypatch, name, answer):
    from openprogram.operations.self_update.control import backend

    monkeypatch.setattr(backend, "select", lambda *_: name)
    monkeypatch.setattr(self_update_module, "_turn_context", lambda: (_request(), "turn-1_reply"))
    store = SelfUpdateStore(tmp_path / "state")
    monkeypatch.setattr(self_update_module, "SelfUpdateStore", lambda: store)

    result = asyncio.run(self_update_module.self_update.execute("prepare", {
        "action": "prepare", "task": "candidate", "goal": "Add a feature", "assertions": ["It works"],
    }, None, None))

    assert result.is_error == (name == "packaged")
    assert answer in "\n".join(part.text for part in result.content)
    assert not store.root.exists()
