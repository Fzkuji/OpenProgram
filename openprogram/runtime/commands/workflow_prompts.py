"""Built-ins that become a model turn: ``/security-review``, ``/commit-push-pr``, and ``/deep-research``.

Each answers with ``send_text``, so the typed command is replaced by its
prompt and the agent does the work with its ordinary tools and approval.
"""
from __future__ import annotations

from typing import Any

SECURITY_REVIEW = """\
Do a security review of the current code changes{target}. Read the diff (staged and unstaged, plus untracked files; against the base branch when the working tree is clean), then the surrounding code each change depends on.

Look for vulnerabilities the change introduces or exposes: injection (SQL, shell, path, template), authentication and authorization gaps, secrets or tokens in code or logs, unsafe deserialization, server-side request forgery, cross-site scripting, missing input validation at a trust boundary, unsafe file permissions, insecure defaults, and dependencies added with known issues.

Report only findings you can tie to a concrete line and a realistic exploit, most severe first: file and line, what an attacker does, the impact, and the fix. Leave out style, hardening ideas with no exploit, and issues the change did not touch. Say plainly when you find nothing. Do not modify files."""

COMMIT_PUSH_PR = """\
Commit the current changes, push them and open a pull request{target}.

1. Run `git status` and `git diff` (staged and unstaged). If nothing changed, say so and stop.
2. If the current branch is the repository's default branch, create a new branch with a short descriptive name first.
3. Stage only the files that belong to this change and write a commit message in the repository's style (read `git log` for it): an imperative subject of at most 72 characters and a body only when needed.
4. Push the branch to its remote, setting the upstream.
5. Open a pull request with `gh pr create` whose title and description say what changed and why, and give me its link.

Do not add any AI attribution: no Co-Authored-By line and no "generated with" note in the commit or the pull request. Stop and tell me if a step fails instead of working around it."""

DEEP_RESEARCH = """\
Conduct a thorough, multi-source deep-research investigation{target}.

1. **Decompose**: Break the topic into 2–4 distinct questions or angles. When the topic touches this workspace, inspect relevant local files, dependencies, and memory first.
2. **Gather primary evidence**: Search and read primary sources (official documentation, specifications, papers, release notes, and repository code). Delegate independent angles in parallel to `explorer` or `docs-researcher` subagents when `agent` is available, or run targeted `web_search`, `web_fetch`, `pdf`, and `read` passes.
3. **Cross-verify**: Reconcile dates, version numbers, API signatures, benchmarks, and contradictions against the primary sources you actually read. Never extrapolate or invent unverified claims.
4. **Synthesize**: Deliver a structured report with:
   - **Executive Summary** (direct answer and scope)
   - **Key Findings** (organized by theme, with inline URLs or file paths/lines)
   - **Trade-offs, Caveats & Open Gaps** (what remains uncertain or unverified)
   - **Sources** (primary references checked)

Do not modify workspace files unless the request explicitly asks for edits."""


def _target(raw_args: str) -> str:
    text = " ".join(str(raw_args or "").split())
    return f" ({text})" if text else ""


def security_review_handler(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    del session_ctx
    return {"send_text": SECURITY_REVIEW.format(target=_target(raw_args))}


def commit_push_pr_handler(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    del session_ctx
    return {"send_text": COMMIT_PUSH_PR.format(target=_target(raw_args))}


def deep_research_handler(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    del session_ctx
    return {"send_text": DEEP_RESEARCH.format(target=_target(raw_args))}
