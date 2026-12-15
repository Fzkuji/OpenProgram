"""Draft an X (Twitter) release announcement post in the minimalist 3-paragraph style.

Paragraph 1 states the released version and real git velocity (plus external
contributors when present). Paragraph 2 provides a compact inline ``Highlights:``
summary drawn from ``.github/release-notes/<tag>.md``. Paragraph 3 ends with a
pointer CTA and the GitHub Release URL so X renders the release preview card.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.parse
from pathlib import Path

try:
    from scripts.publishing.retired_accounts import is_retired_login
except ModuleNotFoundError:  # allow running as a standalone script
    from retired_accounts import is_retired_login

REPO = os.environ.get("OPENPROGRAM_GITHUB_REPO", "Fzkuji/OpenProgram")
REPO_ROOT = Path(__file__).resolve().parents[2]
RELEASE_URL_TEMPLATE = "https://github.com/{repo}/releases/tag/{tag}"

_LEADING_VERBS = (
    "Added ",
    "Fixed ",
    "Upgraded ",
    "Improved ",
    "Hardened ",
    "Built ",
    "Rebuilt ",
    "Overhauled ",
)

# Proper nouns, product names, and acronyms whose initial uppercase must survive
# stripping a leading verb.
_PRESERVE_INITIAL_CASE = frozenset({
    "A2A",
    "Android",
    "Antigravity",
    "App",
    "Auto",
    "Azure",
    "CLI",
    "Claude",
    "Codex",
    "CommandPalette",
    "Cursor",
    "DMG",
    "DeepSeek",
    "Desktop",
    "Discord",
    "Entra",
    "FTS5",
    "GCP",
    "Gemini",
    "GenAI",
    "GitHub",
    "HTTP",
    "Hermes",
    "LSP",
    "Linux",
    "MCP",
    "Markdown",
    "OpenAI",
    "OpenProgram",
    "OpenTelemetry",
    "P2P",
    "Postgres",
    "PostgreSQL",
    "Python",
    "QUIC",
    "Redis",
    "Responses",
    "RunClient",
    "SDK",
    "SIEM",
    "Slack",
    "SQLite",
    "SSH",
    "TLS",
    "TUI",
    "TURN",
    "Tailscale",
    "Telegram",
    "Veo",
    "WeChat",
    "Windows",
    "iOS",
    "macOS",
})

_AI_AUTHOR_KEYWORDS = (
    "claude",
    "chatgpt",
    "openai",
    "copilot",
    "cursor",
    "devin",
    "noreply@anthropic.com",
    "noreply@openai.com",
)
_MAINTAINER_EMAILS = frozenset({
    "9404270+fuzzykuji@users.noreply.github.com",
})
_MAINTAINER_NAMES = frozenset({"fuzzykuji"})

_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
_HASHTAG_RE = re.compile(r"(?:^|\s)#\w+")
_BULLET_LINE_RE = re.compile(r"^\s*(?:[-*]|\u2022)\s+")
_NUMBERED_POINT_RE = re.compile(r"^\s*(\d+)\.\s+(.*)$")
_LOCAL_SOURCE_RE = re.compile(r"(?m)^Local-Source:\s*([0-9a-f]{7,40})\s*$")
_SQUASH_COUNT_RE = re.compile(r"(?m)^Squashes\s+(\d+)\s+local\s+commits?\.\s*$")


def parse_release_notes_points(markdown: str) -> list[str]:
    """Extract the 1..8 numbered summary points before the first ``## `` heading."""
    lines = markdown.splitlines()
    started = False
    points: list[str] = []
    for line in lines:
        if not started:
            if line.startswith("# "):
                started = True
            continue
        if line.startswith("## "):
            break
        match = _NUMBERED_POINT_RE.match(line)
        if match:
            text = match.group(2).strip()
            if text:
                points.append(text)
    return points


def _lowercase_leading_word(text: str) -> str:
    if not text:
        return text
    head = re.split(r"[\s/,:-]+", text, maxsplit=1)[0]
    if head in _PRESERVE_INITIAL_CASE:
        return text
    if len(head) >= 2 and head.isupper():
        return text
    if len(head) >= 2 and any(ch.isupper() for ch in head[1:]):
        return text
    return text[0].lower() + text[1:]


def condense_highlight(point: str) -> str:
    """Trim leading verbs and trailing period to produce a crisp inline clause."""
    cleaned = " ".join(point.strip().split()).rstrip(".")
    for verb in _LEADING_VERBS:
        if cleaned.startswith(verb):
            rest = cleaned[len(verb):].strip()
            if rest:
                cleaned = _lowercase_leading_word(rest)
            break
    return cleaned.rstrip(".")


def join_highlights(items: list[str]) -> str:
    """Join highlight clauses with commas and ``, and `` before the final item."""
    cleaned = [item.strip().rstrip(".") for item in items if item.strip()]
    if not cleaned:
        raise ValueError("at least one highlight is required")
    if len(cleaned) == 1:
        return cleaned[0]
    if len(cleaned) == 2:
        return f"{cleaned[0]} and {cleaned[1]}"
    return ", ".join(cleaned[:-1]) + f", and {cleaned[-1]}"


def format_velocity(
    commits: int,
    days: int,
    external_commits: int = 0,
    external_contributors: int = 0,
) -> str:
    """Format real commit/day velocity and optional external contributor counts."""
    commit_word = "commit" if commits == 1 else "commits"
    day_word = "day" if days == 1 else "days"
    base = f"{commits} {commit_word} in {days} {day_word}"
    if external_contributors > 0 and external_commits > 0:
        contrib_word = "contributor" if external_contributors == 1 else "contributors"
        return f"{base}, including {external_commits} from {external_contributors} other {contrib_word}"
    return base


def render_post(tag: str, velocity: str, highlights: list[str], *, repo: str = REPO) -> str:
    """Render the 3-paragraph X release announcement post."""
    url = RELEASE_URL_TEMPLATE.format(repo=repo, tag=tag)
    p1 = f"OpenProgram {tag} is out: {velocity.rstrip('.')}."
    p2 = f"Highlights: {join_highlights(highlights)}."
    p3 = f"Full changelog and downloads for OpenProgram {tag}:\n{url}"
    return f"{p1}\n\n{p2}\n\n{p3}"


def validate_post(text: str, tag: str, *, repo: str = REPO) -> list[str]:
    """Return style violations for a drafted X release post, or an empty list."""
    issues: list[str] = []
    blocks = [block for block in text.strip().split("\n\n") if block.strip()]
    if len(blocks) != 3:
        issues.append(f"expected 3 paragraphs separated by blank lines, got {len(blocks)}")
    if _EMOJI_RE.search(text):
        issues.append("post must not contain emojis")
    if _HASHTAG_RE.search(text):
        issues.append("post must not contain hashtags")
    for line in text.splitlines():
        if _BULLET_LINE_RE.match(line):
            issues.append(f"post must not contain vertical bullet lines ({line.strip()!r})")
            break
    expected_url = RELEASE_URL_TEMPLATE.format(repo=repo, tag=tag)
    lines = text.strip().splitlines()
    if not lines or lines[-1].strip() != expected_url:
        issues.append(f"last line must be {expected_url}")
    return issues


def build_intent_url(text: str) -> str:
    """Build a one-click X composer URL prefilled with ``text``."""
    return "https://x.com/intent/tweet?text=" + urllib.parse.quote(text, safe="")


def _run_git(repo_root: Path, *args: str) -> str | None:
    done = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        return None
    return done.stdout.strip()


def _ref_exists(repo_root: Path, ref: str) -> bool:
    return _run_git(repo_root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}") is not None


def default_tag(repo_root: Path = REPO_ROOT) -> str:
    """Read ``project.version`` from ``pyproject.toml`` and return ``vX.Y.Z``."""
    data = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    version = str(data["project"]["version"]).strip()
    return f"v{version}"


def previous_tag(repo_root: Path, tag: str) -> str | None:
    """Return the version tag immediately preceding ``tag`` (or newest if untagged)."""
    raw = _run_git(repo_root, "tag", "-l", "v*", "--sort=-v:refname")
    if not raw:
        return None
    tags = [line.strip() for line in raw.splitlines() if line.strip()]
    if tag in tags:
        idx = tags.index(tag)
        return tags[idx + 1] if idx + 1 < len(tags) else None
    return tags[0]


def local_source_commit(repo_root: Path, ref: str) -> str | None:
    """Extract and verify the ``Local-Source: <sha>`` trailer from a ``main`` commit."""
    body = _run_git(repo_root, "show", "-s", "--format=%B", ref)
    if not body:
        return None
    match = _LOCAL_SOURCE_RE.search(body)
    if not match:
        return None
    sha = match.group(1)
    return sha if _ref_exists(repo_root, sha) else None


def _is_external_human_author(name: str, email: str) -> bool:
    lower_name = name.strip().lower()
    lower_email = email.strip().lower()
    if not lower_name and not lower_email:
        return False
    if lower_email in _MAINTAINER_EMAILS or lower_name in _MAINTAINER_NAMES:
        return False
    if "[bot]" in lower_name or "[bot]" in lower_email:
        return False
    if any(kw in lower_name or kw in lower_email for kw in _AI_AUTHOR_KEYWORDS):
        return False
    if is_retired_login(lower_name):
        return False
    return True


def collect_git_stats(repo_root: Path, tag: str, since: str | None = None) -> tuple[int, int, int, int]:
    """Compute ``(commits, days, external_commits, external_contributors)`` for ``tag``."""
    prev = since or previous_tag(repo_root, tag)
    target_ref = tag if _ref_exists(repo_root, tag) else "HEAD"
    if not prev or not _ref_exists(repo_root, prev):
        return 1, 1, 0, 0

    prev_ts_str = _run_git(repo_root, "show", "-s", "--format=%ct", prev)
    target_ts_str = _run_git(repo_root, "show", "-s", "--format=%ct", target_ref)
    if prev_ts_str and target_ts_str:
        days = max(1, round((int(target_ts_str) - int(prev_ts_str)) / 86400))
    else:
        days = 1

    prev_src = local_source_commit(repo_root, prev)
    target_src = local_source_commit(repo_root, target_ref) if target_ref != "HEAD" else "HEAD"
    if prev_src and target_src:
        log_out = _run_git(repo_root, "log", "--format=%an\t%ae", f"{prev_src}..{target_src}")
        if log_out is not None:
            lines = [line for line in log_out.splitlines() if line.strip()]
            commits = max(1, len(lines))
            ext_authors: set[tuple[str, str]] = set()
            ext_commits = 0
            for line in lines:
                name, _, email = line.partition("\t")
                if _is_external_human_author(name, email):
                    ext_commits += 1
                    ext_authors.add((name.strip().lower(), email.strip().lower()))
            return commits, days, ext_commits, len(ext_authors)

    # Fallback: sum ``Squashes N local commits.`` across main commits if Local-Source is unavailable.
    bodies = _run_git(repo_root, "log", "--format=%B%x00", f"{prev}..{target_ref}") or ""
    squashed = sum(int(n) for n in _SQUASH_COUNT_RE.findall(bodies))
    if squashed > 0:
        return squashed, days, 0, 0
    rev_count = _run_git(repo_root, "rev-list", "--count", f"{prev}..{target_ref}")
    return max(1, int(rev_count or "1")), days, 0, 0


def draft_release_post(
    tag: str | None = None,
    *,
    since: str | None = None,
    summary: str | None = None,
    highlights: list[str] | None = None,
    max_highlights: int = 5,
    repo_root: Path = REPO_ROOT,
    repo: str = REPO,
) -> dict[str, object]:
    """Build and validate an X release announcement post payload for ``tag``."""
    resolved_tag = tag or default_tag(repo_root)
    commits, days, ext_commits, ext_contributors = collect_git_stats(repo_root, resolved_tag, since)
    velocity = summary.strip() if summary else format_velocity(commits, days, ext_commits, ext_contributors)

    if highlights is None:
        notes_path = repo_root / ".github" / "release-notes" / f"{resolved_tag}.md"
        if not notes_path.is_file():
            raise FileNotFoundError(f"missing release notes file: {notes_path}")
        raw_points = parse_release_notes_points(notes_path.read_text(encoding="utf-8"))
        if not raw_points:
            raise ValueError(f"no numbered summary points found in {notes_path}")
        chosen = [condense_highlight(point) for point in raw_points[:max(1, max_highlights)]]
    else:
        chosen = [item.strip() for item in highlights if item.strip()]

    text = render_post(resolved_tag, velocity, chosen, repo=repo)
    issues = validate_post(text, resolved_tag, repo=repo)
    if issues:
        raise ValueError("generated post failed style checks: " + "; ".join(issues))

    url = RELEASE_URL_TEMPLATE.format(repo=repo, tag=resolved_tag)
    return {
        "tag": resolved_tag,
        "url": url,
        "text": text,
        "chars": len(text),
        "commits": commits,
        "days": days,
        "external_commits": ext_commits,
        "external_contributors": ext_contributors,
        "highlights": chosen,
        "intent_url": build_intent_url(text),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", nargs="?", help="Release tag (e.g. v1.14.0). Defaults to pyproject.toml version.")
    parser.add_argument("--since", help="Baseline release tag for commit/day stats.")
    parser.add_argument("--summary", help="Override paragraph 1 suffix after 'OpenProgram <tag> is out: '.")
    parser.add_argument("--highlights", help="Comma-separated highlight overrides.")
    parser.add_argument("--max-highlights", type=int, default=5, help="Number of numbered notes to include (default: 5).")
    parser.add_argument("--intent-url", action="store_true", help="Print an x.com/intent/tweet URL below the post.")
    parser.add_argument("--json", action="store_true", help="Print structured JSON output.")
    args = parser.parse_args(argv)

    override_highlights = (
        [part.strip() for part in args.highlights.split(",") if part.strip()]
        if args.highlights is not None
        else None
    )
    payload = draft_release_post(
        args.tag,
        since=args.since,
        summary=args.summary,
        highlights=override_highlights,
        max_highlights=args.max_highlights,
    )
    if args.json:
        print(json.dumps(payload, indent=2))
        return 0

    print(payload["text"])
    if args.intent_url:
        print()
        print(f"Intent URL: {payload['intent_url']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
