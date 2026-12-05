"""Real local functional tests for workspace file/shell tool coding loops."""
from __future__ import annotations

import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.agent_registry import manager
from openprogram.runtime.conversation.turn_runtime import process_user_turn

pytestmark = [pytest.mark.live, pytest.mark.slow]


def test_live_agent_fixes_bug_in_real_workspace_and_verifies_with_pytest(
    live_env, live_model, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    monkeypatch.chdir(ws)
    (ws / "calc.py").write_text(
        "def discounted_total(price: int, pct: int) -> int:\n"
        "    # Bug: adds the discount instead of subtracting it.\n"
        "    return price + (price * pct) // 100\n",
        encoding="utf-8",
    )
    original_test = (
        "from calc import discounted_total\n\n\n"
        "def test_discounted_total() -> None:\n"
        "    assert discounted_total(200, 15) == 170\n"
        "    assert discounted_total(100, 0) == 100\n"
    )
    (ws / "test_calc.py").write_text(original_test, encoding="utf-8")

    before = subprocess.run(
        [sys.executable, "-m", "pytest", "-q"],
        cwd=ws,
        text=True,
        capture_output=True,
        check=False,
    )
    assert before.returncode != 0, "expected initial buggy workspace tests to fail"

    agent_id = f"live-ws-{uuid.uuid4().hex[:6]}"
    manager.create(
        agent_id,
        provider=live_model.provider,
        model_id=live_model.id,
        system_prompt=(
            "You are a precise coding assistant. Inspect files before editing, "
            "fix bugs in implementation files rather than modifying tests, and verify with pytest."
        ),
    )

    session_id = f"ws-{uuid.uuid4().hex[:8]}"
    live_env.store.create_session(session_id, agent_id, work_dir=str(ws))
    res = process_user_turn(TurnRequest(
        session_id=session_id,
        user_text=(
            f"In {ws}, read calc.py and test_calc.py, fix the bug in calc.py "
            "(do not modify test_calc.py), and run pytest -q via bash to confirm tests pass."
        ),
        agent_id=agent_id,
        source="tui",
        authority_tier="owner",
        model_override=f"{live_model.provider}/{live_model.id}",
        permission_mode="bypass",
        tools_override=["read", "edit", "write", "bash"],
    ))
    assert not res.failed, res.error

    nodes = live_env.store.get_nodes(session_id)
    used_tools = {
        getattr(node, "name", "")
        for node in nodes
        if getattr(node, "role", "") == "code"
    }
    assert "read" in used_tools, f"expected agent to read workspace files, got tools={sorted(used_tools)}"
    assert used_tools & {"edit", "write"}, f"expected edit/write tool call, got tools={sorted(used_tools)}"
    assert (ws / "test_calc.py").read_text(encoding="utf-8") == original_test

    after = subprocess.run(
        [sys.executable, "-m", "pytest", "-q"],
        cwd=ws,
        text=True,
        capture_output=True,
        check=False,
    )
    assert after.returncode == 0, f"pytest still failing after live fix:\n{after.stdout}\n{after.stderr}"
    print(f"[live_workspace_tools] model={live_model.provider}/{live_model.id} tools={sorted(used_tools)}")
