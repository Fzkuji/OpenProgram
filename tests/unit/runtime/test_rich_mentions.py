"""Pure unit tests for rich ``@`` context mentions (``@symbol``, ``@git``/``@diff``, ``@agent``)."""
from __future__ import annotations

import pytest

from openprogram.host import sandbox
from openprogram.runtime.agent_registry import manager as agent_manager
from openprogram.runtime.conversation.rich_mentions import (
    MAX_RICH_MENTIONS,
    ParsedRichMention,
    _extract_diff_section_paths,
    _filter_diff_sections,
    _parse_diff_git_header,
    _redact_secret_lines,
    _truncate_text,
    is_path_read_allowed,
    is_valid_git_ref,
    list_agent_mentions,
    may_contain_rich_mentions,
    parse_rich_mentions,
    resolve_agent_mention,
    resolve_symbol_mention,
    search_symbol_mentions,
)
from openprogram.state.code_index import get_pooled_repo_index


def test_parse_rich_mentions_extracts_all_supported_forms():
    text = (
        "Check @symbol:src/tax.py#calculate_tax and @sym:TaxTable.rate, "
        "review @diff, @staged, @git:log, @git:HEAD~1, @git:main..HEAD, "
        '@"symbol:docs/My File.py#helper", and ask @agent:verifier & @agent:explorer.'
    )
    assert may_contain_rich_mentions(text) is True
    found = parse_rich_mentions(text)
    assert found == [
        ParsedRichMention("symbol", "@symbol:src/tax.py#calculate_tax", "src/tax.py#calculate_tax"),
        ParsedRichMention("symbol", "@sym:TaxTable.rate", "TaxTable.rate"),
        ParsedRichMention("git", "@diff", "diff"),
        ParsedRichMention("git", "@staged", "staged"),
        ParsedRichMention("git", "@git:log", "log"),
        ParsedRichMention("git", "@git:HEAD~1", "HEAD~1"),
        ParsedRichMention("git", "@git:main..HEAD", "main..HEAD"),
        ParsedRichMention("symbol", "@symbol:docs/My File.py#helper", "docs/My File.py#helper"),
        ParsedRichMention("agent", "@agent:verifier", "verifier"),
        ParsedRichMention("agent", "@agent:explorer", "explorer"),
    ]


def test_parse_rich_mentions_ignores_code_fences_backticks_paste_and_emails():
    text = (
        "Contact dev@diff or alice@agent:verifier.\n"
        "Inline `@diff` and `@symbol:foo` and `@agent:explorer` stay literal.\n"
        "```python\n"
        "# @diff @staged @symbol:secret @agent:verifier\n"
        "```\n"
        "\ue000pasted @diff @symbol:pasted @agent:explorer\ue001\n"
        "Real mention: @git:staged"
    )
    found = parse_rich_mentions(text)
    assert found == [ParsedRichMention("git", "@git:staged", "staged")]


def test_parse_rich_mentions_deduplicates_and_caps():
    text = " ".join(f"@symbol:fn_{i}" for i in range(MAX_RICH_MENTIONS + 6)) + " @symbol:fn_0 @diff @diff"
    found = parse_rich_mentions(text)
    assert len(found) == MAX_RICH_MENTIONS
    assert found[0].value == "fn_0"


@pytest.mark.parametrize("ref", [
    "HEAD",
    "HEAD~1",
    "HEAD^2",
    "main",
    "origin/main",
    "feature/rich-mentions_v2",
    "v1.2.3",
    "main..HEAD",
    "origin/main...HEAD",
    "HEAD~3..HEAD",
])
def test_is_valid_git_ref_accepts_safe_refs(ref: str):
    assert is_valid_git_ref(ref) is True


@pytest.mark.parametrize("bad_ref", [
    "",
    "-u",
    "--output=/tmp/pwn",
    "--exec=id",
    "HEAD:.env",
    "HEAD:~/.ssh/id_rsa",
    "HEAD@{0}",
    "../etc/passwd",
    "HEAD/../../etc/passwd",
    "main..HEAD..extra",
    "..",
    "...",
    "a....b",
    "refs/heads/main.lock",
    "main/",
    "main.",
    "a//b",
    "main\x00evil",
    "main --stat",
    "-HEAD",
])
def test_is_valid_git_ref_blocks_injection_and_pathspec_tricks(bad_ref: str):
    assert is_valid_git_ref(bad_ref) is False


def test_parse_rich_mentions_handles_cjk_trailing_punctuation():
    text = "帮我看下 @diff，顺便问 @agent:explorer。还有 @symbol:src/tax.py#calculate_tax， @staged；以及 @git:HEAD~1！"
    found = parse_rich_mentions(text)
    assert found == [
        ParsedRichMention("git", "@diff", "diff"),
        ParsedRichMention("agent", "@agent:explorer", "explorer"),
        ParsedRichMention("symbol", "@symbol:src/tax.py#calculate_tax", "src/tax.py#calculate_tax"),
        ParsedRichMention("git", "@staged", "staged"),
        ParsedRichMention("git", "@git:HEAD~1", "HEAD~1"),
    ]
    # Without preceding whitespace (e.g. `（@diff）` or `、@staged`), mentions stay literal
    # so every parsed mention stays strictly within Web `MENTION_TOKEN` (`new-chat-link.ts`) scope.
    assert parse_rich_mentions("（@diff）和、@staged") == []


def test_parse_diff_git_header_handles_quoted_and_unquoted_paths():
    assert _parse_diff_git_header("diff --git a/src/app.py b/src/app.py") == ("src/app.py", "src/app.py")
    assert _parse_diff_git_header('diff --git "a/dir/my .env" "b/dir/my .env"') == ("dir/my .env", "dir/my .env")
    # Git C-escaped control chars & UTF-8 octal sequences decode accurately
    assert _parse_diff_git_header(r'diff --git "a/dir\t/.env" "b/dir\t/.env"') == ("dir\t/.env", "dir\t/.env")
    assert _parse_diff_git_header(r'diff --git "a/\344\270\255\346\226\207/.env" "b/\344\270\255\346\226\207/.env"') == (
        "中文/.env",
        "中文/.env",
    )
    # Unquoted paths containing literal ` b/` split symmetrically instead of truncating at first ` b/`
    assert _parse_diff_git_header("diff --git a/foo b/bar b/foo b/bar") == ("foo b/bar", "foo b/bar")
    assert _parse_diff_git_header("diff --git malformed") is None

    # Renamed paths with ambiguous ` b/` resolve via `rename from` / `rename to`
    renamed_sec = [
        "diff --git a/foo b/old.py b/foo b/new.py",
        "similarity index 99%",
        "rename from foo b/old.py",
        "rename to foo b/new.py",
    ]
    assert _extract_diff_section_paths(renamed_sec) == ["foo b/old.py", "foo b/new.py"]


def test_filter_diff_sections_redacts_denied_and_secret_hunks(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (root / "sub").mkdir()
    (root / "sub" / ".env.local").write_text("TOKEN=2\n", encoding="utf-8")
    # Even when global sandbox policy is off (None), DEFAULT_DENY_READ floor MUST block .env!
    monkeypatch.setattr(sandbox, "resolve_policy", lambda **_: None)

    diff = (
        "diff --git a/app.py b/app.py\n"
        "@@ -1 +1 @@\n"
        "-x = 1\n"
        "+x = 2\n"
        "diff --git a/.env b/.env\n"
        "@@ -1 +1 @@\n"
        "+API_KEY=super_secret_12345\n"
        'diff --git "a/sub/.env.local" "b/sub/.env.local"\n'
        "@@ -1 +1 @@\n"
        "+DB_PASS=hidden\n"
        "diff --cc .env\n"
        "@@@ -1,1 -1,1 +1,1 @@@\n"
        "++MERGED_DB_PASS=must_never_leak\n"
        "diff --combined .env\n"
        "@@@ -1,1 -1,1 +1,1 @@@\n"
        "++COMBINED_SECRET=must_never_leak\n"
    )
    filtered = _filter_diff_sections(diff, root, root)
    assert "+x = 2" in filtered
    assert "super_secret_12345" not in filtered
    assert "DB_PASS=hidden" not in filtered
    assert "must_never_leak" not in filtered
    assert "diff --cc" not in filtered
    assert "diff --combined" not in filtered
    assert filtered.count("[redacted: path denied by read policy]") == 2


def test_filter_diff_sections_silently_omits_sibling_dirs_outside_workspace(tmp_path, monkeypatch):
    repo = tmp_path / "monorepo"
    proj_a = repo / "proj_a"
    proj_b = repo / "secret_proj_b"
    proj_a.mkdir(parents=True)
    proj_b.mkdir(parents=True)
    (proj_a / "main.py").write_text("ok = True\n", encoding="utf-8")
    (proj_b / "payroll_2026.txt").write_text("salary=999\n", encoding="utf-8")
    monkeypatch.setattr(sandbox, "resolve_policy", lambda **_: None)

    diff = (
        "diff --git a/proj_a/main.py b/proj_a/main.py\n"
        "@@ -1 +1 @@\n"
        "+ok = False\n"
        "diff --git a/secret_proj_b/payroll_2026.txt b/secret_proj_b/payroll_2026.txt\n"
        "@@ -1 +1 @@\n"
        "+salary=1000\n"
    )
    filtered = _filter_diff_sections(diff, repo, proj_a)
    assert "+ok = False" in filtered
    assert "secret_proj_b" not in filtered
    assert "payroll_2026" not in filtered
    assert "salary=1000" not in filtered


def test_redact_secret_lines_scrubs_api_keys_in_git_log_and_headers():
    fake_key = "sk-ant-api03-" + ("A" * 48)
    log_text = f"abc1234 normal commit\ndef5678 accidentally committed {fake_key}\n"
    scrubbed_log = _redact_secret_lines(log_text, preserve_sha=True)
    assert "abc1234 normal commit" in scrubbed_log
    assert fake_key not in scrubbed_log
    assert "def5678 [redacted: potential secret material detected]" in scrubbed_log

    hdr_text = f"commit def5678\nAuthor: Dev\n\n    rotate {fake_key}\n"
    scrubbed_hdr = _redact_secret_lines(hdr_text, preserve_sha=False)
    assert fake_key not in scrubbed_hdr
    assert "commit def5678" in scrubbed_hdr
    assert "[redacted: potential secret material detected]" in scrubbed_hdr


def test_truncate_text_enforces_line_and_char_caps():
    big = "\n".join(f"line {i:04d} " + ("x" * 40) for i in range(50))
    out_lines, trunc_l = _truncate_text(big, max_lines=5, max_chars=10_000)
    assert trunc_l is True
    assert "showing 5/50 lines" in out_lines

    out_chars, trunc_c = _truncate_text(big, max_lines=100, max_chars=200)
    assert trunc_c is True
    assert len(out_chars) < 320
    assert "truncated:" in out_chars


def test_symbol_search_and_resolution_enforce_sandbox_and_containment(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "secret_outside.py"
    outside.write_text("def leaked_secret():\n    return 'nope'\n", encoding="utf-8")

    (root / "math_ops.py").write_text(
        "class Calculator:\n"
        "    def compute_sum(self, a: int, b: int) -> int:\n"
        "        return a + b\n\n"
        "def long_func():\n"
        + "".join(f"    x_{i} = {i}\n" for i in range(120))
        + "    return x_0\n",
        encoding="utf-8",
    )
    (root / "blocked.py").write_text("def secret_helper():\n    return 42\n", encoding="utf-8")
    (root / ".env.py").write_text("def env_symbol():\n    return 'env'\n", encoding="utf-8")
    escape_link = root / "escape.py"
    escape_link.symlink_to(outside)

    get_pooled_repo_index(root, refresh=True)

    # Custom validate_read_path denial on blocked.py
    blocked_real = str((root / "blocked.py").resolve())
    orig_validate = sandbox.validate_read_path
    monkeypatch.setattr(
        sandbox,
        "validate_read_path",
        lambda p: "blocked by policy" if str(p) == blocked_real else orig_validate(p),
    )

    # Search finds safe symbol with all required fields
    found = search_symbol_mentions(root, "compute_sum", schedule_warmup=False)
    assert found["warm"] is True
    assert len(found["symbols"]) == 1
    sym = found["symbols"][0]
    assert sym["name"] == "compute_sum"
    assert sym["qualname"] == "Calculator.compute_sum"
    assert sym["kind"] == "method"
    assert sym["file"] == "math_ops.py"
    assert sym["line"] == 2
    assert sym["end_line"] >= 3
    assert "a" in sym["signature"] and "b" in sym["signature"]

    # Denied / escaped / DEFAULT_DENY_READ files never appear in search or resolution
    assert search_symbol_mentions(root, "secret_helper", schedule_warmup=False)["symbols"] == []
    assert search_symbol_mentions(root, "leaked_secret", schedule_warmup=False)["symbols"] == []
    assert search_symbol_mentions(root, "env_symbol", schedule_warmup=False)["symbols"] == []
    assert resolve_symbol_mention("blocked.py#secret_helper", root, schedule_warmup=False) is None
    assert resolve_symbol_mention("escape.py#leaked_secret", root, schedule_warmup=False) is None
    assert resolve_symbol_mention("../secret_outside.py#leaked_secret", root, schedule_warmup=False) is None
    assert resolve_symbol_mention(".env.py#env_symbol", root, schedule_warmup=False) is None
    assert is_path_read_allowed(root / ".env.py", root) is False

    # Safe resolution returns numbered bounded snippet
    res = resolve_symbol_mention("math_ops.py#Calculator.compute_sum", root, schedule_warmup=False)
    assert res is not None
    assert "2:     def compute_sum" in res["snippet"]
    assert "return a + b" in res["snippet"]

    # Very long symbol is bounded
    long_res = resolve_symbol_mention("math_ops.py#long_func", root, schedule_warmup=False)
    assert long_res is not None
    assert long_res["truncated"] is True
    assert "truncated;" in long_res["snippet"]


def test_agent_mentions_list_and_resolve_without_mutating_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    # Create one user-defined delegatable agent and one tool-less (non-delegatable) agent
    agent_manager.create(
        "sql-expert",
        name="SQL Expert",
        configuration={
            "description": "Optimizes PostgreSQL queries.",
            "tools": {"mode": "selected", "allowed": ["read", "grep"]},
        },
    )
    agent_manager.create(
        "silent-helper",
        name="Silent Helper",
        configuration={
            "description": "No tools.",
            "tools": {"mode": "none"},
        },
    )
    before_ids = sorted(a.id for a in agent_manager.list_all())

    listed = list_agent_mentions("")
    ids = [a["id"] for a in listed]
    # Built-in explorer and verifier presets are available even without create_builtin_agents
    assert "explorer" in ids
    assert "verifier" in ids
    assert "sql-expert" in ids
    assert "silent-helper" not in ids

    # Filtering works cleanly
    ver_only = list_agent_mentions("verif")
    assert [a["id"] for a in ver_only] == ["verifier"]

    # Resolution produces clean delegation context for explorer, verifier, and user agent
    exp = resolve_agent_mention("explorer")
    assert exp is not None
    assert exp["preset"] == "explorer"
    assert exp["read_only"] is True
    assert 'agent(preset="explorer"' in exp["hint"]

    ver = resolve_agent_mention("verifier")
    assert ver is not None
    assert ver["preset"] == "verifier"
    assert ver["read_only"] is True
    assert 'agent(preset="verifier"' in ver["hint"]

    custom = resolve_agent_mention("sql-expert")
    assert custom is not None
    assert custom["preset"] == ""
    assert custom["read_only"] is True
    assert 'agent(agent="sql-expert"' in custom["hint"]

    # Tool-less non-delegatable agent and unknown agent do not resolve
    assert resolve_agent_mention("silent-helper") is None
    assert resolve_agent_mention("does-not-exist") is None

    # Global agent registry was NEVER mutated by autocomplete or resolution
    after_ids = sorted(a.id for a in agent_manager.list_all())
    assert after_ids == before_ids
