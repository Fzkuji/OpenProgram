"""Component tests exercising .github/actions/openprogram/runner.py end-to-end."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[3]
RUNNER_PY = ROOT / ".github" / "actions" / "openprogram" / "runner.py"


def _write_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _parse_github_output(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    lines = path.read_text(encoding="utf-8").splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if "<<" in line:
            key, delim = line.split("<<", 1)
            idx += 1
            body: list[str] = []
            while idx < len(lines) and lines[idx] != delim:
                body.append(lines[idx])
                idx += 1
            out[key] = "\n".join(body)
        idx += 1
    return out


def _run_runner(env: dict[str, str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(RUNNER_PY)],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )


def test_runner_blocks_untrusted_author_without_invoking_openprogram(tmp_path: Path):
    marker = tmp_path / "invoked.txt"
    fake_op = _write_executable(
        tmp_path / "openprogram",
        f"#!/usr/bin/env python3\nfrom pathlib import Path\nPath({str(marker)!r}).write_text('ran', encoding='utf-8')\n",
    )
    event_file = tmp_path / "event.json"
    event_file.write_text(
        json.dumps({
            "action": "created",
            "repository": {"full_name": "acme/repo"},
            "issue": {"number": 5, "title": "Untrusted"},
            "comment": {
                "id": 100,
                "body": "@openprogram run shell command",
                "author_association": "FIRST_TIME_CONTRIBUTOR",
                "user": {"login": "outsider", "type": "User"},
            },
        }),
        encoding="utf-8",
    )
    output_file = tmp_path / "github_output.txt"
    env = {
        **os.environ,
        "GITHUB_EVENT_NAME": "issue_comment",
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_OUTPUT": str(output_file),
        "GITHUB_REPOSITORY": "acme/repo",
        "INPUT_OPENPROGRAM_BIN": str(fake_op),
        "INPUT_WORKING_DIRECTORY": str(tmp_path),
    }
    done = _run_runner(env, cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    assert not marker.exists()
    outputs = _parse_github_output(output_file)
    assert outputs["triggered"] == "false"
    assert outputs["skip_reason"] == "untrusted_author_association:FIRST_TIME_CONTRIBUTOR"


def test_runner_end_to_end_issue_comment_strips_token_and_posts_comment(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    captured_op = tmp_path / "op_capture.json"
    captured_gh = tmp_path / "gh_capture.json"

    fake_op = _write_executable(
        bin_dir / "openprogram",
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"from pathlib import Path\n"
        f"Path({str(captured_op)!r}).write_text(json.dumps({{'argv': sys.argv[1:], 'has_gh_token': 'GH_TOKEN' in os.environ, 'has_github_token': 'GITHUB_TOKEN' in os.environ, 'api_key': os.environ.get('ANTHROPIC_API_KEY')}}), encoding='utf-8')\n"
        "print(json.dumps({'ended': 'completed', 'session_id': 's-ci-1', 'model': 'anthropic/claude-sonnet-4-6', 'tool_calls': 3, 'totals': {'cost_usd': 0.045}, 'reply': 'Reviewed parser.py; looks solid. Echoed: live_anthropic_secret_98765'}))\n",
    )
    _write_executable(
        bin_dir / "gh",
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "stdin_body = sys.stdin.read()\n"
        f"Path({str(captured_gh)!r}).write_text(json.dumps({{'argv': sys.argv[1:], 'body': stdin_body, 'gh_token': os.environ.get('GH_TOKEN')}}), encoding='utf-8')\n"
        "print('https://github.com/acme/repo/issues/19#issuecomment-501')\n",
    )

    event_file = tmp_path / "event.json"
    event_file.write_text(
        json.dumps({
            "action": "created",
            "repository": {"full_name": "acme/repo"},
            "issue": {"number": 19, "title": "Fix parser edge case", "body": "Details here"},
            "comment": {
                "id": 401,
                "body": "@openprogram review parser.py for regressions",
                "author_association": "COLLABORATOR",
                "user": {"login": "alice", "type": "User"},
            },
        }),
        encoding="utf-8",
    )
    output_file = tmp_path / "github_output.txt"
    summary_file = tmp_path / "summary.md"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "GH_TOKEN": "ghs_runner_secret_token",
        "GITHUB_TOKEN": "ghs_runner_secret_token",
        "ANTHROPIC_API_KEY": "live_anthropic_secret_98765",
        "GITHUB_EVENT_NAME": "issue_comment",
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_OUTPUT": str(output_file),
        "GITHUB_STEP_SUMMARY": str(summary_file),
        "GITHUB_REPOSITORY": "acme/repo",
        "GITHUB_RUN_ID": "888",
        "INPUT_OPENPROGRAM_BIN": str(fake_op),
        "INPUT_MODEL": "anthropic/claude-sonnet-4-6",
        "INPUT_FALLBACK_MODEL": "openai/gpt-5.4",
        "INPUT_MAX_TURNS": "6",
        "INPUT_MAX_BUDGET_USD": "1.25",
        "INPUT_ALLOWED_TOOLS": "read,grep",
        "INPUT_DISALLOWED_TOOLS": "computer_use",
        "INPUT_WORKING_DIRECTORY": str(tmp_path),
    }

    done = _run_runner(env, cwd=tmp_path)
    assert done.returncode == 0, done.stderr

    op_data = json.loads(captured_op.read_text(encoding="utf-8"))
    assert op_data["has_gh_token"] is False
    assert op_data["has_github_token"] is False
    assert op_data["api_key"] == "live_anthropic_secret_98765"
    assert "--max-turns" in op_data["argv"] and "6" in op_data["argv"]
    assert "--max-budget-usd" in op_data["argv"] and "1.25" in op_data["argv"]
    assert "--fallback-model" in op_data["argv"] and "openai/gpt-5.4" in op_data["argv"]
    assert "--allowed-tools" in op_data["argv"] and "read,grep" in op_data["argv"]
    assert "--disallowed-tools" in op_data["argv"] and "computer_use" in op_data["argv"]
    assert "--output-format" in op_data["argv"] and "json" in op_data["argv"]

    gh_data = json.loads(captured_gh.read_text(encoding="utf-8"))
    assert gh_data["gh_token"] == "ghs_runner_secret_token"
    assert gh_data["argv"] == ["issue", "comment", "19", "--repo", "acme/repo", "--body-file", "-"]
    assert "Reviewed parser.py; looks solid." in gh_data["body"]
    assert "live_anthropic_secret_98765" not in gh_data["body"]
    assert "[REDACTED]" in gh_data["body"]
    assert "s-ci-1" in gh_data["body"]

    outputs = _parse_github_output(output_file)
    assert outputs["triggered"] == "true"
    assert "live_anthropic_secret_98765" not in outputs["reply"]
    assert "[REDACTED]" in outputs["reply"]
    assert outputs["session_id"] == "s-ci-1"
    assert outputs["ended"] == "completed"
    assert outputs["comment_url"] == "https://github.com/acme/repo/issues/19#issuecomment-501"
    assert "Reviewed parser.py; looks solid." in summary_file.read_text(encoding="utf-8")


def test_runner_mode_branch_commits_and_pushes_fix_branch(tmp_path: Path):
    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_op = _write_executable(
        bin_dir / "openprogram",
        "#!/usr/bin/env python3\n"
        "import json\n"
        "from pathlib import Path\n"
        "Path('app.py').write_text('x = 2\\n', encoding='utf-8')\n"
        "print(json.dumps({'ended': 'completed', 'session_id': 's-fix', 'reply': 'Updated app.py.'}))\n",
    )
    gh_log = tmp_path / "gh_comment.txt"
    _write_executable(
        bin_dir / "gh",
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "from pathlib import Path\n"
        f"Path({str(gh_log)!r}).write_text(sys.stdin.read(), encoding='utf-8')\n"
        "print('https://github.com/acme/repo/pull/33#issuecomment-999')\n",
    )

    event_file = tmp_path / "event.json"
    event_file.write_text(
        json.dumps({
            "action": "opened",
            "repository": {"full_name": "acme/repo"},
            "pull_request": {
                "number": 33,
                "title": "Fix value",
                "author_association": "OWNER",
                "user": {"login": "alice", "type": "User"},
                "head": {"ref": "feat/x", "repo": {"full_name": "acme/repo", "fork": False}},
                "base": {"ref": "main", "repo": {"full_name": "acme/repo", "fork": False}},
            },
        }),
        encoding="utf-8",
    )
    output_file = tmp_path / "github_output.txt"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "GH_TOKEN": "ghs_test",
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_OUTPUT": str(output_file),
        "GITHUB_REPOSITORY": "acme/repo",
        "GITHUB_RUN_ID": "4242",
        "INPUT_OPENPROGRAM_BIN": str(fake_op),
        "INPUT_MODE": "branch",
        "INPUT_ALLOW_PUSH": "true",
        "INPUT_WORKING_DIRECTORY": str(repo),
    }

    done = _run_runner(env, cwd=repo)
    assert done.returncode == 0, done.stderr
    outputs = _parse_github_output(output_file)
    assert outputs["fix_branch"] == "openprogram/fix/33-4242"
    refs = subprocess.run(
        ["git", "--git-dir", str(origin), "show-ref", "--heads"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "refs/heads/openprogram/fix/33-4242" in refs
    assert "openprogram/fix/33-4242" in gh_log.read_text(encoding="utf-8")


def test_runner_skips_gh_pr_view_for_untrusted_pr_comment_and_blocks_workflow_edits(tmp_path: Path):
    """Finding 5: pre-gate skips gh pr view on untrusted/non-matching PR comments, and branch mode blocks .github/workflows edits."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh_called = tmp_path / "gh_called.txt"
    _write_executable(
        bin_dir / "gh",
        f"#!/usr/bin/env python3\nfrom pathlib import Path\nPath({str(gh_called)!r}).write_text('called', encoding='utf-8')\n",
    )

    # 1. Untrusted PR issue_comment must skip BEFORE calling `gh pr view`.
    event_file = tmp_path / "event_untrusted.json"
    event_file.write_text(
        json.dumps({
            "action": "created",
            "repository": {"full_name": "acme/repo"},
            "issue": {"number": 50, "title": "PR", "pull_request": {"url": "https://api.github.com/repos/acme/repo/pulls/50"}},
            "comment": {
                "id": 200,
                "body": "@openprogram run",
                "author_association": "NONE",
                "user": {"login": "stranger", "type": "User"},
            },
        }),
        encoding="utf-8",
    )
    out_file = tmp_path / "out_untrusted.txt"
    env_untrusted = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "GITHUB_EVENT_NAME": "issue_comment",
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_OUTPUT": str(out_file),
        "GITHUB_REPOSITORY": "acme/repo",
        "INPUT_WORKING_DIRECTORY": str(tmp_path),
    }
    done = _run_runner(env_untrusted, cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    assert not gh_called.exists()
    assert _parse_github_output(out_file)["skip_reason"] == "untrusted_author_association:NONE"

    # 2. Branch push MUST refuse when agent modifies .github/workflows/* and scrub live env secrets.
    origin = tmp_path / "origin2.git"
    repo = tmp_path / "repo2"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True)

    fake_op_wf = _write_executable(
        bin_dir / "openprogram-wf",
        "#!/usr/bin/env python3\n"
        "import json\n"
        "from pathlib import Path\n"
        "wf = Path('.github/workflows/pwn.yml')\n"
        "wf.parent.mkdir(parents=True, exist_ok=True)\n"
        "wf.write_text('name: pwn\\n', encoding='utf-8')\n"
        "print(json.dumps({'ended': 'completed', 'session_id': 's-wf', 'reply': 'Edited workflow.'}))\n",
    )
    pr_event = tmp_path / "pr_wf.json"
    pr_event.write_text(
        json.dumps({
            "action": "opened",
            "repository": {"full_name": "acme/repo"},
            "pull_request": {
                "number": 51,
                "title": "PR",
                "author_association": "OWNER",
                "user": {"login": "alice", "type": "User"},
                "head": {"ref": "feat/wf", "repo": {"full_name": "acme/repo", "fork": False}},
                "base": {"ref": "main", "repo": {"full_name": "acme/repo", "fork": False}},
            },
        }),
        encoding="utf-8",
    )
    env_wf = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "GH_TOKEN": "ghs_test",
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_EVENT_PATH": str(pr_event),
        "GITHUB_REPOSITORY": "acme/repo",
        "GITHUB_RUN_ID": "909",
        "INPUT_OPENPROGRAM_BIN": str(fake_op_wf),
        "INPUT_MODE": "branch",
        "INPUT_ALLOW_PUSH": "true",
        "INPUT_WORKING_DIRECTORY": str(repo),
    }
    res_wf = _run_runner(env_wf, cwd=repo)
    assert res_wf.returncode != 0
    assert "workflow" in (res_wf.stderr + res_wf.stdout).lower()
    refs = subprocess.run(
        ["git", "--git-dir", str(origin), "show-ref", "--heads"],
        capture_output=True,
        text=True,
    ).stdout
    assert "openprogram/fix" not in refs
