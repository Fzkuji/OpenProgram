"""The files a speculative branch names are checked, and count in its result."""
from __future__ import annotations

import asyncio

import pytest

from openprogram.runtime.execution.speculative_agent_executor import SpeculativeAgentExecutor


@pytest.mark.parametrize("name, text, expected", [
    ("a.py", "a = 1\n", True), ("a.py", "a = (\n", False), ("a.unknown", "a\n", None),
])
def test_the_checks_of_edited_files_decide_the_branch(tmp_path, monkeypatch, name, text, expected):
    monkeypatch.setattr("openprogram.host.lsp.get_warm_diagnostics", lambda *_a, **_k: [])
    monkeypatch.setattr("openprogram.runtime.verification.gates._run_builtin_warm_lsp", lambda _paths: None)
    edited = tmp_path / name
    edited.write_text(text)
    executor = SpeculativeAgentExecutor(
        model_caller=lambda *_a: {"output_text": "done", "edited_files": [str(edited)]}, workspace_root=tmp_path)
    result = asyncio.run(executor({"model_id": "m1", "prompt": "p", "workspace_id": "ws-1"}))
    assert result.test_results.get("verifier::mechanical") is expected
    assert result.verifier_passed is (expected is not False)
