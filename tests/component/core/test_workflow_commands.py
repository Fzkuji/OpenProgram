"""/security-review, /commit-push-pr and /usage are built-ins every host shares."""
from __future__ import annotations

import time

import pytest

from openprogram.models.usage.ledger import UsageLedger
from openprogram.runtime.commands import registry
from openprogram.runtime.commands.dispatch import invoke
from openprogram.runtime.commands.usage_report import report, usage_builtin_handler
from openprogram.runtime.conversation.turn_admission import local_commands


@pytest.fixture()
def isolated_commands(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(registry, "_buckets", {source: {} for source in registry.SOURCE_ORDER})
    monkeypatch.setattr(registry, "_aliases", {source: {} for source in registry.SOURCE_ORDER})
    monkeypatch.setattr(registry, "_loaded", False)
    monkeypatch.setattr(registry, "load_user", lambda: [])
    monkeypatch.setattr(registry, "load_project", lambda cwd=None: [])
    import openprogram.extensions.plugins.commands as plugin_adapter
    import openprogram.extensions.skills.commands as skill_adapter

    monkeypatch.setattr(plugin_adapter, "sync_into_registry", lambda: None)
    monkeypatch.setattr(skill_adapter, "sync_into_registry", lambda: None)
    registry.reload()
    yield


@pytest.mark.parametrize("name", ["review", "security-review", "commit-push-pr", "translate", "usage"])
def test_the_commands_are_local_built_ins(isolated_commands, name):
    result = invoke(f"/{name}")
    assert (result.ok, result.kind, result.command_name) == (True, "local", name)


def test_review_command_supports_working_tree_staged_unstaged_and_target(isolated_commands):
    spec = registry.get("review")
    assert spec is not None
    view = spec.to_view()
    assert view["source"] == "builtin"
    assert view["type"] == "local"
    assert view["argument_hint"] == "[target|branch|staged]"

    default_out = local_commands.run(local_commands.resolve("/review", "s1"), "s1")
    assert default_out.send_text
    assert "working-tree code changes" in default_out.send_text
    assert "git diff --cached" in default_out.send_text
    assert "Do not modify files." in default_out.send_text

    for flag in ("staged", "--staged", "--cached"):
        staged_out = local_commands.run(local_commands.resolve(f"/review {flag}", "s1"), "s1")
        assert staged_out.send_text
        assert "currently staged code changes" in staged_out.send_text
        assert "git diff --cached" in staged_out.send_text
        assert "Do not modify files." in staged_out.send_text

    unstaged_out = local_commands.run(local_commands.resolve("/review unstaged", "s1"), "s1")
    assert unstaged_out.send_text
    assert "currently unstaged working-tree code changes" in unstaged_out.send_text
    assert "Do not modify files." in unstaged_out.send_text

    branch_out = local_commands.run(local_commands.resolve("/review main", "s1"), "s1")
    assert branch_out.send_text
    assert "against main" in branch_out.send_text
    assert "git diff main...HEAD" in branch_out.send_text
    assert "file and line references" in branch_out.send_text
    assert "Do not modify files." in branch_out.send_text


def test_security_review_becomes_a_read_only_model_turn(isolated_commands):
    outcome = local_commands.run(local_commands.resolve("/security-review auth module", "s1"), "s1")
    assert outcome.send_text and "security review" in outcome.send_text
    assert "(auth module)" in outcome.send_text and "Do not modify files" in outcome.send_text


def test_commit_push_pr_forbids_ai_attribution(isolated_commands):
    outcome = local_commands.run(local_commands.resolve("/commit-push-pr", "s1"), "s1")
    assert "gh pr create" in outcome.send_text
    assert "Do not add any AI attribution" in outcome.send_text


def test_translate_hands_the_document_to_its_tool(isolated_commands, monkeypatch):
    outcome = local_commands.run(local_commands.resolve("/translate report.docx German", "s1"), "s1")
    assert "translate_document" in outcome.send_text and "(report.docx German)" in outcome.send_text
    assert "the language I write in" in outcome.send_text and "openprogram translate FILE --to LANGUAGE" in outcome.send_text
    monkeypatch.setattr("openprogram.state.settings.setting_value", lambda key: "French" if key == "documents.language" else "")
    assert "translate into French" in local_commands.run(local_commands.resolve("/translate", "s1"), "s1").send_text


def _ledger(tmp_path, now):
    from openprogram.models.usage.event import UsageEvent
    ledger = UsageLedger(tmp_path / "usage.sqlite")
    for i, (model, tokens) in enumerate([("big", 9000), ("big", 3000), ("small", 1000)]):
        ledger.append(UsageEvent(ts=now - i * 86400, session_id=f"s{i % 2}", provider="openai",
                                 model_id=model, input_tokens=tokens // 2, output_tokens=tokens // 4,
                                 cache_read_tokens=tokens // 4, call_kind="chat"))
    return ledger


def test_usage_reports_totals_models_and_days(tmp_path):
    now = time.time()
    text = report(30, ledger=_ledger(tmp_path, now), now=now)
    assert "3 model calls in 2 conversations" in text
    assert "openai/big" in text.split("Models", 1)[1].splitlines()[1]
    assert "Busiest days" in text and "Active on 3 of 30 days." in text


def test_usage_with_nothing_or_bad_days(tmp_path):
    assert report(7, ledger=UsageLedger(tmp_path / "empty.sqlite")) == "No model calls in the last 7 days."
    assert usage_builtin_handler({}, "abc")["text"].startswith("Usage: /usage [DAYS]")
