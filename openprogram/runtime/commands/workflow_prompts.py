"""Built-ins that become a model turn: ``/security-review``, ``/commit-push-pr`` and ``/translate``.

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
5. Open a pull request with `gh pr create` whose title and description say what changed and why, and give me its link. On a GitLab server the push itself opens the merge request: push with the options `-o merge_request.create`, `-o merge_request.title=…` and `-o merge_request.description=…`, and give me the link git prints.

Do not add any AI attribution: no Co-Authored-By line and no "generated with" note in the commit or the pull request. Stop and tell me if a step fails instead of working around it."""


TRANSLATE = """\
Translate a document with the translate_document tool{target}.

- What stands in the parentheses names the file and the language. Without a file, take the document I attached or named last; ask only when there is none. Without a language, translate into {language}.
- Do not read the document first and do not translate it yourself. If you have no translate_document tool, run `openprogram translate FILE --to LANGUAGE` in the shell.
- When it is done, give me the new file, and say what the tool names as not translated or to be looked at. Nothing else."""


def _target(raw_args: str) -> str:
    text = " ".join(str(raw_args or "").split())
    return f" ({text})" if text else ""


def security_review_handler(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    del session_ctx
    return {"send_text": SECURITY_REVIEW.format(target=_target(raw_args))}


def translate_handler(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    from openprogram.state.settings import setting_value

    del session_ctx
    language = str(setting_value("documents.language") or "") or "the language I write in"
    return {"send_text": TRANSLATE.format(target=_target(raw_args), language=language)}


def commit_push_pr_handler(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    del session_ctx
    return {"send_text": COMMIT_PUSH_PR.format(target=_target(raw_args))}
