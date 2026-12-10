"""Wave 4B unit tests: async post-edit mechanical verification and pre-finish turn.stop gates."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from openprogram.models.providers.types import AgentToolResult, TextContent
from openprogram.runtime.events import make_event
from openprogram.runtime.verification import (
    PostEditVerifierRegistry,
    SessionDirtyFiles,
    VerificationIssue,
    VerificationReport,
    check_json_syntax,
    check_python_syntax,
    check_toml_syntax,
    extract_edited_paths,
    format_verification_attachment,
    make_pre_finish_verification_gate,
    run_post_edit_verifiers,
)


def test_builtin_syntax_verifiers_and_clean_edits(tmp_path):
    good_py = tmp_path / "ok.py"
    good_py.write_text("def add(x: int, y: int) -> int:\n    return x + y\n", encoding="utf-8")
    assert check_python_syntax(str(good_py)).passed

    bad_py = tmp_path / "bad.py"
    bad_py.write_text("def broken(:\n    pass\n", encoding="utf-8")
    py_rep = check_python_syntax(str(bad_py))
    assert not py_rep.passed
    assert py_rep.issues[0].line == 1
    assert "<mechanical-verification" in py_rep.format_attachment()

    bad_json = tmp_path / "bad.json"
    bad_json.write_text('{"a": 1,}', encoding="utf-8")
    assert not check_json_syntax(str(bad_json)).passed

    bad_toml = tmp_path / "bad.toml"
    bad_toml.write_text('[pkg\nname = "x"', encoding="utf-8")
    assert not check_toml_syntax(str(bad_toml)).passed


def test_registry_async_fail_open_remote_skip_and_path_extraction(tmp_path):
    py_file = tmp_path / "broken.py"
    py_file.write_text("def oops(:\n", encoding="utf-8")

    # Remote edits must be skipped
    remote_res = AgentToolResult(content=[TextContent(text="ok")], details={"remote": True})
    assert extract_edited_paths("edit", {"file_path": str(py_file)}, remote_res) == []
    assert asyncio.run(run_post_edit_verifiers("edit", {"file_path": str(py_file)}, remote_res)) == []

    # apply_patch extracts added/updated paths and ignores deletions
    patch_text = f"*** Begin Patch\n*** Update File: {py_file}\n*** Delete File: /tmp/gone.py\n*** End Patch"
    assert extract_edited_paths("apply_patch", {"patch": patch_text}) == [str(py_file)]

    # Registry runs built-in + custom verifiers and fails open on timeouts/exceptions
    reg = PostEditVerifierRegistry(register_builtin=True)

    async def _slow_verifier(_paths):
        await asyncio.Event().wait()
        return VerificationReport(passed=False, checker="slow")

    def _exploding_verifier(_paths):
        raise RuntimeError("boom")

    async def _lint_verifier(paths):
        return VerificationReport(
            passed=False,
            checker="lint",
            issues=(VerificationIssue(paths[0], 1, "warning", "lint", "unused import"),),
        )

    reg.register("slow", _slow_verifier, timeout_s=0.02, priority=20)
    reg.register("boom", _exploding_verifier, priority=30)
    reg.register("lint", _lint_verifier, priority=40)

    dirty = SessionDirtyFiles(max_sessions=8)
    ok_res = AgentToolResult(content=[TextContent(text="Edited")])
    reports = asyncio.run(
        run_post_edit_verifiers(
            "edit",
            {"file_path": str(py_file)},
            ok_res,
            session_id="sess-verify",
            registry=reg,
            dirty_files=dirty,
            timeout_s=0.05,
        )
    )
    assert dirty.get_dirty("sess-verify") == [str(py_file)]
    diag = format_verification_attachment(reports)
    assert "broken.py:1" in diag
    assert "unused import" in diag


def test_pre_finish_verification_gate_repair_cap_and_clear(tmp_path):
    f1 = tmp_path / "mod.py"
    f1.write_text("x = (\n", encoding="utf-8")
    dirty = SessionDirtyFiles(max_sessions=8)
    dirty.mark_edited("s1", [str(f1)])

    failing = {"value": True}

    def _check(paths):
        if failing["value"]:
            return VerificationReport(
                passed=False,
                checker="pytest",
                issues=(VerificationIssue(paths[0], 1, "error", "pytest", "SyntaxError"),),
            )
        return VerificationReport(passed=True, checker="pytest")

    gate = make_pre_finish_verification_gate(_check, max_repairs=2, dirty_files=dirty)
    ev0 = make_event("turn.stop", "system", {"session_id": "s1", "stop_hook_active": False})
    r0 = gate(ev0)
    assert r0 is not None and "SyntaxError" in r0

    ev1 = make_event("turn.stop", "system", {"session_id": "s1", "stop_hook_active": True})
    r1 = gate(ev1)
    assert r1 is not None

    # Reaches max_repairs=2 -> allows turn stop cleanly rather than looping forever
    assert gate(ev1) is None

    # New turn where edit succeeds -> clears dirty files and allows stop
    dirty.mark_edited("s2", [str(f1)])
    failing["value"] = False
    ev_s2 = SimpleNamespace(payload={"session_id": "s2", "stop_hook_active": False})
    assert gate(ev_s2) is None
    assert dirty.get_dirty("s2") == []


def test_post_edit_verifier_resolves_relative_worktree_path(tmp_path):
    from openprogram.state.worktree.context import reset_worktree, set_worktree

    wt = tmp_path / "wt"
    (wt / "src").mkdir(parents=True)
    target = wt / "src" / "broken.py"
    target.write_text("def bad(:\n", encoding="utf-8")

    tok = set_worktree(str(wt))
    try:
        ok_res = AgentToolResult(content=[TextContent(text="Edited")])
        reports = asyncio.run(
            run_post_edit_verifiers(
                "edit",
                {"file_path": "src/broken.py"},
                ok_res,
                session_id="sess-wt",
            )
        )
        assert any(not r.passed for r in reports)
    finally:
        reset_worktree(tok)
