"""The dummy versions the candidate's updater is proved on."""
from __future__ import annotations

from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from openprogram.operations.self_update.trial import engine, sandbox
from openprogram.operations.self_update.types import UpdateRequest
from openprogram.host._platform.runtime_layout import Layout

BASE = "py3.12-216d6c812b107d3c"


def _dummy_root(tmp_path: Path) -> tuple[Layout, Layout]:
    live = Layout(tmp_path / "live")
    live.base(BASE).mkdir(parents=True)
    run = SimpleNamespace(workspace=SimpleNamespace(directory=tmp_path / "trial"), manifest={"base": BASE}, layout=live)
    (tmp_path / "trial").mkdir()
    root, _ = engine._Run._dummy_root(run)
    return live, root


def test_the_macos_launcher_gets_a_real_base_to_load_python_from(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine.sys, "platform", "darwin")

    live, root = _dummy_root(tmp_path)

    assert root.base(BASE).resolve() == live.base(BASE).resolve()
    configuration = (root.version("dummy-b") / "venv" / "pyvenv.cfg").read_text(encoding="utf-8")
    assert configuration.startswith("home = ")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows confines no trial")
@pytest.mark.parametrize(
    ("platform", "confined_by"),
    [("darwin", ["/usr/bin/sandbox-exec", "-f"]), ("linux", ["bwrap", "--die-with-parent"])],
)
def test_the_candidates_updater_runs_inside_the_trials_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, confined_by: list[str],
) -> None:
    """Only the processes are stood in for, so the engine and the sandbox must agree on the call between them."""
    monkeypatch.setattr(engine.sys, "platform", platform)
    monkeypatch.setattr(sandbox, "isolation_reason", lambda: None)
    live = Layout(tmp_path / "live")
    live.base(BASE).mkdir(parents=True)
    workspace = engine.Workspace(tmp_path / "trial").create()
    policy = sandbox.TrialPolicy(directory=workspace.directory, live_state=tmp_path / "state", readable=(),
                                 worker_port=1, model_port=2, home=tmp_path / "home")
    run = object.__new__(engine._Run)
    run.layout, run.workspace, run.manifest = live, workspace, {"base": BASE}
    run.request = SimpleNamespace(candidate="version-new")
    run.record = SimpleNamespace(request=UpdateRequest(
        update_id="su_test", session_id="s", origin_turn_id="t", origin_assistant_id="a", agent_id="main",
        repo=str(tmp_path), worktree_id="w", base_sha="1" * 40, candidate_sha="2" * 40, changed_paths=("a.py",),
        pre_update_evidence=("e",), goal="g", assertions=("x",), controller_version="version-old",
    ))
    run.candidate = SimpleNamespace(policy=policy, command=lambda *arguments: ["the candidate", *arguments])
    recorded, commands = [], []
    run._record = lambda name, **data: recorded.append((name, data))
    run._launcher_reads = lambda root, expected: None

    def answer(argv: list[str]) -> dict:
        commands.append(argv)
        return {"version": "dummy-b" if "switch" in argv else "dummy-a"}

    run._run_self_test = answer

    run.updater_self_test()

    switch, rollback, sweep = commands
    assert switch[:2] == confined_by and "switch" in switch
    assert rollback[:2] == confined_by and "rollback" in rollback
    assert sweep[-1] == "sweep"
    assert [name for name, _ in recorded] == ["updater_self_test"]


def test_the_self_test_drives_this_checkouts_own_controller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The stand-in for a worker must answer whatever the controller asks, or every update fails its trial."""
    from openprogram.operations.self_update.trial import self_test
    from openprogram.state import paths

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    _, root = _dummy_root(tmp_path)

    moved = self_test._switch(str(root.root), "dummy-b", BASE)
    assert (moved["version"], moved["phase"]) == ("dummy-b", "verifying")
    returned = self_test._rollback(str(root.root), "dummy-b")
    assert (returned["version"], returned["phase"]) == ("dummy-a", "rolled_back")
