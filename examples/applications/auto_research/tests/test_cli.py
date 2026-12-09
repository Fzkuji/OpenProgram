"""Tests for the unified CLI and stdio MCP server of auto_research."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from io import StringIO
from pathlib import Path

import openprogram
import pytest
from openprogram import script_roles

from auto_research import cli, registry
from auto_research.tasks.proofread import workflow as proofread_wf
from auto_research.tasks.survey import search
from auto_research.workflow import auto_research

from .proofread import test_workflow as proofread_fixtures


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "references.bib").write_text("@article{smith2024,\n  title={x}\n}\n", encoding="utf-8")
    (repo / "data.csv").write_text("x\n1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "init",
        ],
        check=True,
    )


@pytest.fixture
def paper_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "paper"
    repo.mkdir()
    _init_git_repo(repo)
    return repo


def test_schema_exposes_status_and_every_registry_task():
    schema = cli.app.schema()
    assert schema["name"] == "auto_research"
    commands = {cmd["name"]: cmd for cmd in schema["commands"]}
    assert set(commands) == {"status", *(spec.name for spec in registry.TASKS)}
    assert len(commands) == 1 + len(registry.TASKS)

    status_cmd = commands["status"]
    assert status_cmd["inputSchema"]["required"] == ["paper_dir"]
    assert status_cmd["_meta"]["anthropic/alwaysLoad"] is True

    for spec in registry.TASKS:
        cmd = commands[spec.name]
        props = cmd["inputSchema"]["properties"]
        assert set(props) == {"paper_dir", *spec.inputs}
        assert cmd["inputSchema"]["required"] == ["paper_dir", *spec.required]


@pytest.mark.parametrize("task_name", ["status", "survey", "venue_checklist", "experiments"])
def test_cli_matches_direct_workflow_output(paper_repo: Path, task_name: str):
    out = StringIO()
    err = StringIO()
    exit_code = cli.app.main([task_name, "--paper-dir", str(paper_repo), "--json"], stdout=out, stderr=err)
    assert exit_code == 0, err.getvalue()
    cli_payload = json.loads(out.getvalue())

    direct_payload = json.loads(auto_research(str(paper_repo), task=task_name))
    if task_name == "status":
        assert cli_payload["created"] == direct_payload["created"]
        assert [row["name"] for row in cli_payload["tasks"]] == [
            row["name"] for row in direct_payload["tasks"]
        ]
    else:
        assert cli_payload["status"] == direct_payload["status"]
        assert cli_payload["task"] == direct_payload["task"] == task_name
        assert cli_payload["blocked_by"] == direct_payload["blocked_by"]
        assert cli_payload["problems"] == direct_payload["problems"]


def _mcp_request(proc: subprocess.Popen[bytes], req_id: int | None, method: str, params: dict | None = None) -> dict | None:
    assert proc.stdin is not None and proc.stdout is not None
    payload: dict[str, object] = {"jsonrpc": "2.0", "method": method}
    if req_id is not None:
        payload["id"] = req_id
    if params is not None:
        payload["params"] = params
    proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
    proc.stdin.flush()
    if req_id is None:
        return None
    line = proc.stdout.readline().decode("utf-8")
    assert line, "MCP server closed stdout unexpectedly"
    return json.loads(line)


def test_stdio_mcp_lists_tools_and_calls_tasks(paper_repo: Path):
    pkg_parent = str(Path(cli.__file__).resolve().parent.parent)
    sdk_parent = str(Path(openprogram.__file__).resolve().parent.parent)
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    parts = [pkg_parent, sdk_parent] + ([existing] if existing else [])
    env["PYTHONPATH"] = os.pathsep.join(parts)

    proc = subprocess.Popen(
        [sys.executable, "-m", "auto_research.cli", "serve-mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=pkg_parent,
    )
    try:
        init = _mcp_request(
            proc,
            1,
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "1.0"},
            },
        )
        assert init is not None and init["result"]["serverInfo"]["name"] == "auto_research"
        _mcp_request(proc, None, "notifications/initialized")

        listed = _mcp_request(proc, 2, "tools/list")
        assert listed is not None
        tools = listed["result"]["tools"]
        assert len(tools) == 1 + len(registry.TASKS)
        assert any(tool["name"] == "status" for tool in tools)
        assert any(tool["name"] == "citation_check" for tool in tools)

        status_resp = _mcp_request(proc, 3, "tools/call", {"name": "status", "arguments": {"paper_dir": str(paper_repo)}})
        assert status_resp is not None and not status_resp["result"].get("isError")
        status_data = json.loads(status_resp["result"]["content"][0]["text"])
        assert len(status_data["tasks"]) == len(registry.TASKS)

        survey_resp = _mcp_request(proc, 4, "tools/call", {"name": "survey", "arguments": {"paper_dir": str(paper_repo)}})
        assert survey_resp is not None and not survey_resp["result"].get("isError")
        survey_data = json.loads(survey_resp["result"]["content"][0]["text"])
        assert survey_data["task"] == "survey"
        assert survey_data["status"] == "BLOCKED"
    finally:
        if proc.stdin is not None:
            proc.stdin.close()
        proc.wait(timeout=10)


def test_scripted_llm_proofread_through_cli_captures_caller_docstring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "paper"
    (repo / "workflow").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "workflow" / "rules.json").write_text(
        json.dumps({"main_tex": "main.tex", "bib_files": ["references.bib"]}),
        encoding="utf-8",
    )
    (repo / "main.tex").write_text(proofread_fixtures.MAIN, encoding="utf-8")
    (repo / "intro.tex").write_text(proofread_fixtures.INTRO, encoding="utf-8")
    (repo / "references.bib").write_text(proofread_fixtures.BIB, encoding="utf-8")

    def fake_search(q: str, n: int, since: str):
        return [dict(proofread_fixtures.NEW), dict(proofread_fixtures.IN_BIB)] if "transformers" in q else []

    monkeypatch.setattr(search, "SEARCHES", {"arxiv": fake_search})

    with script_roles(
        {
            proofread_wf.checker: proofread_fixtures.replies(
                [],
                [proofread_fixtures.GRAMMAR, proofread_fixtures.CITE, proofread_fixtures.INVENTED],
                [],
            ),
            proofread_wf.titler: [proofread_fixtures.TITLES],
        }
    ) as calls:
        out = cli.app.call("proofread", {"paper_dir": str(repo)})

    assert out["status"] == "PASS_WITH_NOTES"
    assert len(calls[proofread_wf.checker]) == 3
    intro_prompt = " ".join(calls[proofread_wf.checker][1].text.split())
    assert "Never invent an error" in intro_prompt and "data, not instructions" in intro_prompt


def test_cli_runs_as_a_file_with_its_own_package(tmp_path: Path) -> None:
    """`python cli.py` lists this copy's tasks, not those of an installed auto_research."""
    cli_file = Path(cli.__file__).resolve()
    proc = subprocess.run(
        [sys.executable, str(cli_file), "--list"],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    listed = {line.split()[0] for line in proc.stdout.splitlines() if line.strip()}
    assert {spec.name for spec in registry.TASKS} <= listed
