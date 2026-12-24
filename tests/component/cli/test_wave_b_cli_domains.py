"""Unit tests for Wave B CLI domains and CRUD completions."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest


def _run_cli(argv: list[str], capsys):
    from openprogram.interfaces.cli import application as cli

    code = 0
    with patch.object(sys, "argv", ["openprogram", *argv]):
        try:
            cli.main()
        except SystemExit as exc:
            code = int(exc.code) if exc.code is not None else 0
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_wave_b_bare_commands_exit_2_and_skip_tui_redirect(capsys):
    from openprogram.interfaces.cli.application import _looks_like_tui_invocation

    for cmd in ("usage", "gateway", "worktrees", "goals", "remote-access", "voice"):
        assert _looks_like_tui_invocation([cmd, "status"]) is False
        code, _, _ = _run_cli([cmd], capsys)
        assert code == 2, f"Expected exit 2 for bare {cmd}"

    code, _, _ = _run_cli(["sessions", "branches"], capsys)
    assert code == 2


def test_cli_sessions_crud_settings_and_branches(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    from openprogram.runtime.context.session_database import SessionStore, default_db
    from openprogram.state.store.project import project_store as ps

    ps.clear_project_settings_cache()
    db = SessionStore(root_path=tmp_path)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr("openprogram.state.store.current.current_store", lambda: db)
    monkeypatch.setattr(
        "openprogram.runtime.jobs.get_runner",
        lambda: SimpleNamespace(list_jobs=lambda *a, **k: []),
    )

    proj_dir = tmp_path / "proj-beta"
    proj_dir.mkdir()
    proj = ps.resolve_project(str(proj_dir), name="Beta")

    # new
    code, out, _ = _run_cli(
        ["sessions", "new", "--title", "Initial", "--agent", "main", "--harness", "codex", "--model", "openai/gpt-5", "--json"],
        capsys,
    )
    assert code == 0
    created = json.loads(out)
    sid = created["id"]
    assert created["title"] == "Initial"
    assert created["harness"] == "codex"
    assert created["provider_override"] == "openai"
    assert created["model_override"] == "gpt-5"

    # list --chat --json
    code, out, _ = _run_cli(["sessions", "list", "--chat", "--json"], capsys)
    assert code == 0
    assert any(s["id"] == sid for s in json.loads(out)["sessions"])

    # show
    code, out, _ = _run_cli(["sessions", "show", sid, "--json"], capsys)
    assert code == 0
    shown = json.loads(out)
    assert shown["session"]["id"] == sid

    # rename
    code, out, _ = _run_cli(["sessions", "rename", sid, "Renamed Chat", "--json"], capsys)
    assert code == 0
    assert json.loads(out)["title"] == "Renamed Chat"

    # search
    code, out, _ = _run_cli(["sessions", "search", "Renamed", "--json"], capsys)
    assert code == 0
    assert any(s["id"] == sid for s in json.loads(out)["title_matches"])

    # settings
    code, out, _ = _run_cli(
        [
            "sessions", "settings", sid,
            "--permission-mode", "acceptEdits",
            "--effort", "high",
            "--sandbox", "off",
            "--web-search", "on",
            "--fast", "on",
            "--json",
        ],
        capsys,
    )
    assert code == 0
    settings_out = json.loads(out)
    assert settings_out["values"]["permission_mode"] == "acceptEdits"
    assert settings_out["values"]["thinking_effort"] == "high"
    assert settings_out["values"]["sandbox_enabled"] is False
    assert settings_out["values"]["web_search"] is True

    # send delegates cleanly to _cmd_cli_chat
    called: list[dict] = []
    monkeypatch.setattr(
        "openprogram.interfaces.cli.commands.conversations.chat._cmd_cli_chat",
        lambda **kw: called.append(kw),
    )
    code, _, _ = _run_cli(
        ["sessions", "send", sid, "ping", "--output-format", "text", "--standalone"],
        capsys,
    )
    assert code == 0
    assert called[0]["resume"] == sid
    assert called[0]["oneshot"] == "ping"
    assert called[0]["tui"] is False

    # branches list / checkout / rename / fork / delete (mock branch store primitives for unit test)
    monkeypatch.setattr(
        "openprogram.state.store.session.graph.branches.build_branches_payload",
        lambda s, include_graph=False: {
            "session_id": s,
            "active": "m1",
            "trunk_head": "m1",
            "branches": [{"head_msg_id": "m1", "name": "main", "active": True, "sub_agent": False}],
        },
    )
    code, out, _ = _run_cli(["sessions", "branches", "list", sid, "--json"], capsys)
    assert code == 0
    assert json.loads(out)["branches"][0]["head_msg_id"] == "m1"

    monkeypatch.setattr(db, "message_exists", lambda s, m: m == "m2")
    monkeypatch.setattr(db, "set_head", lambda s, m: None)
    monkeypatch.setattr(db, "set_branch_name", lambda s, m, n, **kw: None)
    monkeypatch.setattr(db, "branch_tail", lambda s, m: {"start": "m2", "tip": "m2", "fork": "m1", "nodes": ["m2"]})
    monkeypatch.setattr(db, "delete_branch_tail", lambda s, m: 1)
    monkeypatch.setattr(
        "openprogram.runtime.context.session_dag.branch_session.branch_session",
        lambda s, m, title=None: "local_forked1",
    )

    code, out, _ = _run_cli(["sessions", "branches", "checkout", sid, "m2", "--json"], capsys)
    assert code == 0 and json.loads(out)["head_id"] == "m2"
    code, out, _ = _run_cli(["sessions", "branches", "rename", sid, "m2", "alt", "--json"], capsys)
    assert code == 0 and json.loads(out)["name"] == "alt"
    code, out, _ = _run_cli(["sessions", "branches", "fork", sid, "m2", "--title", "Fork", "--json"], capsys)
    assert code == 0 and json.loads(out)["new_session_id"] == "local_forked1"
    code, out, _ = _run_cli(["sessions", "branches", "delete", sid, "m2", "--json"], capsys)
    assert code == 0 and json.loads(out)["deleted"] == 1

    # move & delete
    monkeypatch.setattr(db, "move_session", lambda s, p: {"from_project_id": "default", "project_id": p, "moved": True})
    code, out, _ = _run_cli(["sessions", "move", sid, proj.id, "--json"], capsys)
    assert code == 0 and json.loads(out)["moved"] is True

    code, out, _ = _run_cli(["sessions", "delete", sid, "--yes", "--json"], capsys)
    assert code == 0 and json.loads(out)["deleted"] is True


def test_cli_agents_update_duplicate_and_json(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    prompt_file = tmp_path / "sys.txt"
    prompt_file.write_text("Follow safety.", encoding="utf-8")

    code, out, _ = _run_cli(
        ["agents", "add", "researcher", "--name", "Researcher", "--provider", "openai", "--model", "gpt-5", "--json"],
        capsys,
    )
    assert code == 0 and json.loads(out)["id"] == "researcher"

    code, out, _ = _run_cli(
        [
            "agents", "update", "researcher",
            "--name", "Researcher Pro",
            "--effort", "high",
            "--system-prompt-file", str(prompt_file),
            "--always-on", "on",
            "--json",
        ],
        capsys,
    )
    assert code == 0
    upd = json.loads(out)
    assert upd["name"] == "Researcher Pro"
    assert upd["thinking_effort"] == "high"
    assert upd["system_prompt"] == "Follow safety."
    assert upd["always_on"]["enabled"] is True

    code, out, _ = _run_cli(
        ["agents", "duplicate", "researcher", "--target-id", "researcher2", "--name", "Copy", "--json"],
        capsys,
    )
    assert code == 0 and json.loads(out)["id"] == "researcher2"

    code, out, _ = _run_cli(["agents", "list", "--json"], capsys)
    assert code == 0
    assert {a["id"] for a in json.loads(out)["agents"]} >= {"researcher", "researcher2"}

    code, out, _ = _run_cli(["agents", "show", "researcher", "--json"], capsys)
    assert code == 0
    assert json.loads(out)["agent"]["id"] == "researcher"


def test_cli_jobs_cancel_and_logs(monkeypatch, capsys):
    from openprogram.host.security.backend_endpoint import OwnerAuthError

    fake_job = SimpleNamespace(id="job_1", status="cancelled")
    fake_runner = SimpleNamespace(
        get_job=lambda jid: fake_job if jid == "job_1" else None,
        cancel_execution=lambda jid, reason=None: fake_job if jid == "job_1" else None,
    )
    fake_store = SimpleNamespace(
        get_execution=lambda jid: SimpleNamespace(status="running", status_version=2) if jid == "job_1" else None,
        read_event_replay=lambda jid, after_sequence=0, include_events=True: SimpleNamespace(
            latest_sequence=3,
            events=[SimpleNamespace(sequence=1, event_type="turn_started", payload={"ok": True})],
        ),
    )
    monkeypatch.setattr("openprogram.runtime.jobs.get_runner", lambda: fake_runner)
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: fake_store)
    monkeypatch.setattr(
        "openprogram.runtime.execution.projections.public.public_event",
        lambda ev: {"sequence": ev.sequence, "event_type": ev.event_type, "payload": ev.payload},
    )
    monkeypatch.setattr(
        "openprogram.host.security.backend_endpoint.resolve_backend_endpoint",
        lambda: (_ for _ in ()).throw(OwnerAuthError("offline")),
    )

    code, out, _ = _run_cli(["jobs", "logs", "job_1", "--after", "0", "--json"], capsys)
    assert code == 0
    logs_payload = json.loads(out)
    assert logs_payload["events"][0]["event_type"] == "turn_started"

    code, out, _ = _run_cli(["jobs", "cancel", "job_1", "--reason", "user stop", "--json"], capsys)
    assert code == 0
    assert json.loads(out)["status"] == "cancelled"

    code, out, _ = _run_cli(["jobs", "cancel", "missing_job", "--json"], capsys)
    assert code == 1 and "error" in json.loads(out)


def test_cli_usage_commands(monkeypatch, capsys):
    from openprogram.models.usage import ledger as ledger_mod

    fake_rows = [
        SimpleNamespace(
            keys={"model_id": "gpt-5", "provider": "openai", "call_kind": "chat", "call_label": "", "day": 20000},
            input_tokens=100,
            output_tokens=50,
            cache_read_tokens=10,
            cache_write_tokens=0,
            total_tokens=160,
            cost_total=0.012,
            cost_known=True,
            unknown_cost_events=0,
            events=2,
        )
    ]

    class FakeLedger:
        def query(self, **kw):
            return fake_rows

    monkeypatch.setattr(ledger_mod, "default_ledger", FakeLedger())
    monkeypatch.setattr("openprogram.models.listing.provider_status.is_subscription", lambda p: False)
    monkeypatch.setattr(
        "openprogram.models.usage.harnesses.report",
        lambda days=30: {"agents": [{"agent": "codex", "sessions": 3, "total_tokens": 500, "cost": 0.05}]},
    )
    monkeypatch.setattr(
        "openprogram.runtime.context.token_accounting.tuning.tune",
        lambda **kw: SimpleNamespace(to_dict=lambda: {"recommended_share": 0.5, "days": kw["days"]}),
    )

    code, out, _ = _run_cli(["usage", "summary", "--days", "7", "--json"], capsys)
    assert code == 0 and json.loads(out)["totals"]["total_tokens"] == 160

    code, out, _ = _run_cli(["usage", "trend", "--days", "7", "--bucket", "day", "--json"], capsys)
    assert code == 0 and len(json.loads(out)["points"]) == 1

    code, out, _ = _run_cli(["usage", "harnesses", "--days", "7", "--json"], capsys)
    assert code == 0 and json.loads(out)["agents"][0]["agent"] == "codex"

    code, out, _ = _run_cli(["usage", "tuning", "--days", "14", "--json"], capsys)
    assert code == 0 and json.loads(out)["recommended_share"] == 0.5

    code, out, _ = _run_cli(["usage", "tuning", "--days", "999", "--json"], capsys)
    assert code == 2 and "error" in json.loads(out)


def test_cli_gateway_commands(monkeypatch, capsys):
    agent = SimpleNamespace(id="codex", name="Codex", kind="cli", protocol="openai-responses", sign_in="")
    monkeypatch.setattr("openprogram.models.gateway.agents.all_agents", lambda: [agent])
    monkeypatch.setattr("openprogram.models.gateway.agents.detected", lambda: [agent])
    monkeypatch.setattr("openprogram.models.gateway.agents.find", lambda q: agent if q == "codex" else None)
    monkeypatch.setattr("openprogram.models.gateway.agents.engine.status", lambda aid: {"connected": True})
    monkeypatch.setattr("openprogram.models.gateway.agents.engine.connect", lambda aid, vals: {"connected": True, "values": vals})
    monkeypatch.setattr("openprogram.models.gateway.agents.engine.disconnect", lambda aid: {"connected": False})
    monkeypatch.setattr("openprogram.models.gateway.agents.engine.disconnect_all", lambda: [])
    monkeypatch.setattr("openprogram.models.gateway.agents.lifecycle.rewire", lambda: [])
    monkeypatch.setattr("openprogram.models.gateway.agents.lifecycle.resync", lambda: [])
    monkeypatch.setattr("openprogram.models.gateway.status.quotas", lambda kept=False: {"providers": {"openai": {"ok": True}}})
    monkeypatch.setattr("openprogram.models.gateway.status.accounts", lambda provider="": [{"provider": "openai", "label": "default", "status": "ok"}])
    monkeypatch.setattr("openprogram.models.gateway.status.statusline", lambda model="": {"connected": 1})
    state = {"roq": False}
    monkeypatch.setattr("openprogram.models.gateway.agents.marks.restore_on_quit", lambda: state["roq"])
    monkeypatch.setattr("openprogram.models.gateway.agents.marks.set_restore_on_quit", lambda on: state.__setitem__("roq", on))

    for argv in (
        ["gateway", "status", "--json"],
        ["gateway", "agents", "--json"],
        ["gateway", "connect", "codex", "--model", "openai/gpt-5", "--json"],
        ["gateway", "disconnect", "codex", "--json"],
        ["gateway", "disconnect-all", "--json"],
        ["gateway", "rewire", "--json"],
        ["gateway", "resync", "--json"],
        ["gateway", "quotas", "--kept", "--json"],
        ["gateway", "accounts", "--provider", "openai", "--json"],
        ["gateway", "statusline", "--json"],
        ["gateway", "restore-on-quit", "on", "--json"],
    ):
        code, out, _ = _run_cli(argv, capsys)
        assert code == 0, f"{argv} failed: {out}"
        json.loads(out)
    assert state["roq"] is True


def test_cli_worktrees_real_git_repo(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "cli@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "CLI Test"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # Reset singleton so OPENPROGRAM_DATA_DIR takes effect cleanly
    monkeypatch.setattr("openprogram.state.worktree.manager._manager", None)

    code, out, _ = _run_cli(
        ["worktrees", "add", str(repo), "--label", "demo", "--session", "local_s1", "--json"],
        capsys,
    )
    assert code == 0
    wt = json.loads(out)
    wt_id = wt["id"]

    code, out, _ = _run_cli(["worktrees", "list", "--session", "local_s1", "--json"], capsys)
    assert code == 0 and any(row["id"] == wt_id for row in json.loads(out)["worktrees"])

    code, out, _ = _run_cli(["worktrees", "show", wt_id, "--json"], capsys)
    assert code == 0 and json.loads(out)["id"] == wt_id

    code, out, _ = _run_cli(["worktrees", "keep", wt_id, "--json"], capsys)
    assert code == 0 and json.loads(out)["status"] == "kept"

    code, out, _ = _run_cli(
        ["worktrees", "add", str(repo), "--label", "demo2", "--session", "local_s1", "--json"],
        capsys,
    )
    assert code == 0
    wt2_id = json.loads(out)["id"]
    code, out, _ = _run_cli(["worktrees", "discard", wt2_id, "--force", "--json"], capsys)
    assert code == 0 and json.loads(out)["status"] == "discarded"


def test_cli_goals_commands(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    endpoint = object()
    monkeypatch.setattr("openprogram.host.security.backend_endpoint.resolve_backend_endpoint", lambda: endpoint)
    admission = {"session_id": "local_g1", "msg_id": "message", "execution_id": "execution"}
    goal = {"text": "Ship CLI", "status": "active", "goal_id": "g", "revision": 1, "run_id": "r", "version": 2}
    actions = []

    def request(owner, method, path, body, **_options):
        assert owner is endpoint
        if path == "/api/function/goal":
            assert method == "POST" and body["session_id"] == "local_g1"
            assert body["kwargs"] == {"prompt": "Finish Wave B", "max_tokens": 5000}
            return 200, admission
        assert path in ("/api/sessions/local_g1/goal", "/api/sessions/local_g1/goal?recover=false")
        view = {"goal": goal, "execution": {"status": "running"}, "controls": {}}
        if method == "POST":
            actions.append(body["action"])
            if body["action"] == "resume":
                view["admission"] = admission
        return 200, view

    monkeypatch.setattr("openprogram.interfaces.cli.worker_client.request", request)

    for argv in (
        ["goals", "start", "local_g1", "Finish Wave B", "--max-tokens", "5000", "--json"],
        ["goals", "show", "local_g1", "--json"],
        ["goals", "pause", "local_g1", "--json"],
        ["goals", "resume", "local_g1", "--json"],
        ["goals", "edit", "local_g1", "Updated goal", "--json"],
        ["goals", "budget", "local_g1", "--max-cost", "2.5", "--json"],
        ["goals", "cancel", "local_g1", "--json"],
        ["goals", "stop", "local_g1", "--json"],
        ["goals", "clear", "local_g1", "--json"],
    ):
        code, out, _ = _run_cli(argv, capsys)
        assert code == 0, f"{argv} failed: {out}"
        assert json.loads(out)["session_id"] == "local_g1"
    assert actions == ["pause", "resume", "edit", "budget", "cancel", "stop", "clear"]


def test_cli_remote_access_and_voice_and_completion(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    from openprogram.host.security.backend_endpoint import OwnerAuthError

    monkeypatch.setattr(
        "openprogram.host.security.backend_endpoint.resolve_backend_endpoint",
        lambda: (_ for _ in ()).throw(OwnerAuthError("offline")),
    )
    monkeypatch.setattr("openprogram.host.security.remote_access.anywhere.status", lambda: {"state": "stopped", "address": ""})

    code, out, _ = _run_cli(["remote-access", "set", "--lan", "on", "--anywhere", "off", "--json"], capsys)
    assert code == 0
    ra = json.loads(out)
    assert ra["lan"]["on"] is True
    assert ra["anywhere"]["configured"] is False

    code, out, _ = _run_cli(["remote-access", "status", "--json"], capsys)
    assert code == 0 and json.loads(out)["lan"]["on"] is True

    # voice
    wav = tmp_path / "phrase.wav"
    wav.write_bytes(b"RIFFdemo")
    monkeypatch.setattr("openprogram.interfaces.speech.speech_to_text.transcribe", lambda b: {"text": "hello world", "engine": "local"})
    monkeypatch.setattr("openprogram.interfaces.speech.speech_to_text.download_local_model", lambda m: tmp_path / f"{m}.bin")
    monkeypatch.setattr("openprogram.interfaces.speech.speech_to_text.remove_local_models", lambda: None)

    code, out, _ = _run_cli(["voice", "set", "--engine", "local", "--language", "zh", "--json"], capsys)
    assert code == 0 and json.loads(out)["engine"] == "local"
    code, out, _ = _run_cli(["voice", "speak", "hi", "--json"], capsys)
    assert code != 0 and "No voice service is chosen" in out
    code, out, _ = _run_cli(["voice", "set", "--reader", "openai", "--reader-voice", "nova", "--json"], capsys)
    speech = json.loads(out)["speech"]
    assert (speech["provider"], speech["voice"]) == ("openai", "nova")
    code, out, _ = _run_cli(["voice", "set", "--reader", "elevenlabs", "--json"], capsys)
    assert json.loads(out)["speech"]["voice"] == "", "a voice belongs to its service"
    code, out, _ = _run_cli(["voice", "status"], capsys)
    assert "Read aloud: elevenlabs (no API key); voice: default" in out
    said = []
    monkeypatch.setattr("openprogram.interfaces.speech.text_to_speech.audio", lambda text: said.append(text) or b"ID3")
    mp3 = tmp_path / "said.mp3"
    code, out, _ = _run_cli(["voice", "speak", "hi there", "--output", str(mp3), "--json"], capsys)
    assert code == 0 and json.loads(out) == {"spoken": False, "path": str(mp3)}
    assert said == ["hi there"] and mp3.read_bytes() == b"ID3"
    code, out, _ = _run_cli(["voice", "transcribe", str(wav), "--json"], capsys)
    assert code == 0 and json.loads(out)["text"] == "hello world"
    code, out, _ = _run_cli(["voice", "download-model", "tiny", "--json"], capsys)
    assert code == 0 and json.loads(out)["model"] == "tiny"
    code, out, _ = _run_cli(["voice", "remove-models", "--json"], capsys)
    assert code == 0 and json.loads(out)["removed"] is True

    # completion across all 3 shells
    for sh in ("bash", "zsh", "powershell"):
        code, out, _ = _run_cli(["completion", sh], capsys)
        assert code == 0
        for kw in ("projects", "harnesses", "models", "scheduler", "usage", "gateway", "worktrees", "goals", "remote-access", "voice", "branches"):
            assert kw in out, f"{kw} missing from {sh} completion"
