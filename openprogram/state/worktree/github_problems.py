"""What a refusal of ``gh`` or of a push to GitHub means.

``gh`` and git say in English prose why they refuse, with the same exit code
for most reasons. :func:`problem_of` names the ones a person can do something
about, so that every client says it in its own language and offers the next
step; the prose itself stays the detail. ``None`` is any other refusal.
"""
from __future__ import annotations

import re

#: ``gh`` ends with this code when no account is signed in.
_SIGNED_OUT = 4

# The first that matches decides: a refusal can name more than one, such as a
# missing permission followed by the command that would sign in again.
_SIGNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple((code, re.compile(text, re.I)) for code, text in (
    ("gh_sso", r"\bSAML\b"),
    ("gh_rate_limited", r"rate limit"),
    ("gh_no_default", r"no default remote repository|gh repo set-default"),
    ("push_protected", r"\bGH006\b|\bGH013\b|protected branch hook declined"),
    ("push_rejected", r"\[rejected\]|\(fetch first\)|non-fast-forward"),
    ("git_signed_out", r"could not read (?:Username|Password)|Authentication failed for|"
                       r"Permission denied \(publickey|terminal prompts disabled|Host key verification failed"),
    ("gh_forbidden", r"HTTP 403|returned error: 403|Resource not accessible|must have .*(?:rights|permission|access)|"
                     r"does not have (?:the correct )?permission|Permission to \S+ denied|must be a collaborator|"
                     r"This API operation needs the|not authorized"),
    ("gh_signed_out", r"gh auth login|HTTP 401|Bad credentials"),
    ("gh_offline", r"error connecting to|dial tcp|no such host|proxyconnect|i/o timeout|TLS handshake|"
                   r"connection (?:was )?(?:refused|reset)|network is unreachable|Client\.Timeout|unexpected EOF|"
                   r"HTTP 50[0234]|Could not resolve host|Failed to connect to|Connection timed out"),
    ("gh_no_repository", r"no git remotes|none of the git remotes|known GitHub host|Could not resolve to a Repository"),
    ("pull_not_found", r"Could not resolve to a PullRequest|no pull requests? found"),
    ("head_moved", r"Head branch was modified|expected head|head sha"),
    ("conflicts", r"merge commit cannot be cleanly created|merge conflict"),
    ("behind", r"not up to date with the base branch"),
    ("rules_unmet", r"base branch policy prohibits|protected branch|required status check|"
                    r"approving review is required|repository rule|changes must be made through"),
    ("auto_merge_off", r"auto[- ]merge is not allowed"),
))


def problem_of(output: str, returncode: int = 1) -> str | None:
    """The reason ``output``, what the command wrote as it failed, gives."""
    for code, sign in _SIGNS:
        if sign.search(output or ""):
            return code
    return "gh_signed_out" if returncode == _SIGNED_OUT else None


def refusal_text(output: str) -> str:
    """``output`` without the hints ``gh`` prints after its message."""
    kept: list[str] = []
    in_hint = False
    for line in (output or "").splitlines():
        in_hint = line.startswith("hint:") or (in_hint and line.startswith((" ", "\t")))
        if not in_hint:
            kept.append(line)
    return "\n".join(kept).strip()[:2000]


__all__ = ["problem_of", "refusal_text"]
