"""Unit tests for Wave 8D: pre-finish verification gate verifiers."""
from __future__ import annotations

import json
from types import SimpleNamespace

from openprogram.runtime.conversation.turn_runtime import install_pre_finish_verification_gate
from openprogram.runtime.events.bus import Event, EventBus
from openprogram.runtime.verification import gates
from openprogram.runtime.verification.gates import (
    SessionDirtyFiles,
    compose_verifiers,
    get_dirty_files,
    lsp_diagnostics_verifier,
    ruff_check_verifier,
    targeted_pytest_verifier,
)


def test_real_verifiers_and_install_pre_finish_verification_gate(tmp_path, monkeypatch):
    bad_py = tmp_path / "broken.py"
    bad_py.write_text("import os\n", encoding="utf-8")

    def _fake_ruff(cmd, **kwargs):
        return SimpleNamespace(
            returncode=1,
            stdout=json.dumps([
                {"filename": str(bad_py), "location": {"row": 1}, "code": "F401", "message": "unused import"}
            ]),
            stderr="",
        )

    def _fake_pytest(cmd, **kwargs):
        return SimpleNamespace(returncode=1, stdout="1 failed in 0.1s", stderr="")

    r_ruff = ruff_check_verifier([str(bad_py)], runner=_fake_ruff)
    assert not r_ruff.passed and r_ruff.issues[0].checker == "ruff"

    test_py = tmp_path / "test_sample.py"
    test_py.write_text("def test_x(): pass\n", encoding="utf-8")
    r_pt = targeted_pytest_verifier([str(bad_py)], test_paths=[str(test_py)], runner=_fake_pytest)
    assert not r_pt.passed and r_pt.issues[0].checker == "pytest"

    r_lsp = lsp_diagnostics_verifier(
        [str(bad_py)],
        diagnostics_fn=lambda _p: [{"severity": 1, "line": 1, "message": "undefined var"}],
    )
    assert not r_lsp.passed and r_lsp.issues[0].checker == "lsp"

    monkeypatch.setattr(gates, "_lines_changed_in", lambda *_a: {gates._file_key(str(bad_py)): {1}})
    dirty: SessionDirtyFiles = get_dirty_files()
    dirty.clear("sess-gate")
    dirty.mark_edited("sess-gate", [str(bad_py)])

    bus = EventBus()
    assert install_pre_finish_verification_gate(bus=bus, enabled=False) is None
    unsub = install_pre_finish_verification_gate(
        bus=bus,
        enabled=True,
        verifier_fn=compose_verifiers(
            lambda p: ruff_check_verifier(p, runner=_fake_ruff),
            lambda p: lsp_diagnostics_verifier(p, diagnostics_fn=lambda _x: [{"severity": 1, "line": 1, "message": "type error"}]),
        ),
    )
    assert unsub is not None
    try:
        verdict = bus.emit_gate(
            Event(id="ev-stop-1", ts=0.0, type="turn.stop", origin="test", payload={"session_id": "sess-gate"})
        )
        assert not verdict.allowed
        assert "F401" in (verdict.reasons[0] if verdict.reasons else "")
        assert "type error" in (verdict.reasons[0] if verdict.reasons else "")
    finally:
        unsub()
        dirty.clear("sess-gate")
