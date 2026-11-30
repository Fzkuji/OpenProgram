"""A writer turn's staged edits share atomic uncited-prose validation.

A writer's every new paragraph must cite its batch; a person's need not.
"""
from __future__ import annotations

import asyncio
import subprocess
from contextlib import closing

import pytest


def test_writer_commit_rejects_uncited_prose_without_committed_mutation(tmp_path):
    from openprogram.state.memory.management import MemoryWorkspace
    from openprogram.state.memory.management.tools import management_tools
    from openprogram.state.memory.management.transaction import TransactionError, workspace_revision
    from openprogram.state.memory.store import _ensure_git_history

    root = tmp_path / "memory"
    root.mkdir()
    _ensure_git_history(root)
    before = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file() and ".git" not in p.relative_to(root).parts}
    revision = workspace_revision(root)
    head = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"])
    # A writer's workspace carries its batch's messages.
    with closing(MemoryWorkspace(root, allowed_new_source_refs={"s1#d1-1"})) as workspace:
        stage = workspace.stage_dir
        baseline = workspace.baseline()
        write = next(t.handler for t in management_tools(workspace, []) if t.name == "Write")
        asyncio.run(write({
            "file_path": "topics/plain.md",
            "content": "# Unsupported\n\nUncited substantive prose.\n",
        }))
        with pytest.raises(TransactionError) as caught:
            workspace.commit_edits(*baseline)
        assert caught.value.code == "MISSING_SOURCE"
    assert not stage.exists()
    assert {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file() and ".git" not in p.relative_to(root).parts} == before
    assert workspace_revision(root) == revision
    assert subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"]) == head
