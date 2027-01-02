"""Component tests for safe, allowlisted live ONLYOFFICE AI commands."""
from __future__ import annotations

import asyncio
import json
import threading
import types

import pytest

from openprogram.programs.applications.office_editor.live_bridge import OfficeLiveBridge
from openprogram.programs.applications.office_editor.live_commands import (
    infer_editor_kind,
    is_mutating_command,
    validate_live_command,
)
from openprogram.programs.applications.office_editor.service import OfficeEditorService


def test_validate_live_command_accepts_allowlisted_word_cell_slide_ops() -> None:
    assert validate_live_command("word", "insert_paragraph", {"text": "Hello", "position": "end", "bold": True}) == {
        "op": "insert_paragraph",
        "params": {"text": "Hello", "position": "end", "bold": True},
    }
    assert validate_live_command("word", "set_track_changes", {"enabled": True}) == {
        "op": "set_track_changes",
        "params": {"enabled": True},
    }
    assert validate_live_command("cell", "set_formula", {"cell": " b4 ", "formula": "SUM(B1:B3)"}) == {
        "op": "set_formula",
        "params": {"cell": "B4", "formula": "=SUM(B1:B3)"},
    }
    assert validate_live_command("cell", "set_range_values", {"range": "a1:b2", "values": [[1, "x"], [True, None]]}) == {
        "op": "set_range_values",
        "params": {"range": "A1:B2", "values": [[1, "x"], [True, None]]},
    }
    assert validate_live_command("slide", "add_slide", {"title": "Overview", "body": "Points"}) == {
        "op": "add_slide",
        "params": {"title": "Overview", "body": "Points"},
    }
    assert infer_editor_kind("/tmp/report.docx") == "word"
    assert infer_editor_kind("/tmp/model.xlsx") == "cell"
    assert infer_editor_kind("/tmp/deck.pptx") == "slide"
    assert infer_editor_kind("/tmp/readme.md") is None
    assert not is_mutating_command("word", "read_snapshot")
    assert not is_mutating_command("cell", "read_range")
    assert not is_mutating_command("slide", "read_slides")
    assert is_mutating_command("word", "insert_paragraph")


@pytest.mark.parametrize(
    ("kind", "op", "params"),
    [
        ("word", "eval", {"code": "alert(1)"}),
        ("word", "callCommand", {"script": "Api.GetDocument()"}),
        ("word", "insert_text", {"text": "ok", "extra_field": "nope"}),
        ("word", "set_track_changes", {"enabled": "yes"}),
        ("cell", "set_formula", {"cell": "A1; DROP", "formula": "=1+1"}),
        ("cell", "set_range_values", {"range": "A1:B2", "values": [[1], [2, 3]]}),
        ("cell", "set_range_values", {"range": "A1", "values": [[float("nan")]]}),
        ("cell", "format_range", {"range": "A1:A3"}),
        ("slide", "add_text_box", {"text": "hi", "x": -1}),
        ("slide", "update_slide_text", {"text": "hi", "slide": 0}),
    ],
)
def test_validate_live_command_rejects_disallowed_ops_and_malformed_inputs(kind: str, op: str, params: dict) -> None:
    with pytest.raises(ValueError):
        validate_live_command(kind, op, params)


def test_live_bridge_request_reply_owner_isolation_and_disconnect(tmp_path) -> None:
    bridge = OfficeLiveBridge()
    doc = tmp_path / "plan.docx"
    doc.write_bytes(b"placeholder")
    owner = object()
    other_owner = object()
    delivered_frames: list[dict] = []

    def send_frame(raw: str) -> bool:
        frame = json.loads(raw)
        delivered_frames.append(frame)
        req_id = frame["data"]["req_id"]
        # Spoofed reply from another socket must be ignored.
        assert bridge.receive_result(other_owner, req_id, {"ok": True, "result": {"applied": True, "spoof": True}}) is False
        # Real owner reply completes the call (claim-once).
        assert bridge.receive_result(owner, req_id, {"ok": True, "result": {"applied": True, "op": "insert_paragraph"}, "saved": True}) is True
        assert bridge.receive_result(owner, req_id, {"ok": False, "error": "duplicate"}) is False
        return True

    assert bridge.register_editors(owner, [{
        "identity_key": "project:p1:plan.docx",
        "kind": "word",
        "file_name": "plan.docx",
        "resolved_path": str(doc),
        "editable": True,
        "project_id": "p1",
        "path": "plan.docx",
    }], send_frame) == 1

    reply = bridge.execute_command(str(doc), "insert_paragraph", {"text": "Milestone 1"}, save=True, timeout=2.0)
    assert reply == {"ok": True, "result": {"applied": True, "op": "insert_paragraph"}, "saved": True}
    assert delivered_frames[0]["type"] == "office.live_command"
    assert delivered_frames[0]["data"]["save"] is True

    # Readonly tab blocks mutating commands but permits read_snapshot.
    bridge.register_editors(owner, [{
        "identity_key": "project:p1:plan.docx",
        "kind": "word",
        "file_name": "plan.docx",
        "resolved_path": str(doc),
        "editable": False,
    }], send_frame)
    ro_reply = bridge.execute_command(str(doc), "insert_paragraph", {"text": "Blocked"})
    assert ro_reply["ok"] is False
    assert ro_reply["reason_code"] == "document_readonly"

    # Disconnecting the owner immediately wakes an in-flight command.
    started = threading.Event()

    def stalled_send(_raw: str) -> bool:
        started.set()
        return True

    bridge.register_editors(owner, [{
        "identity_key": "project:p1:plan.docx",
        "kind": "word",
        "file_name": "plan.docx",
        "resolved_path": str(doc),
        "editable": True,
    }], stalled_send)
    outcome: dict = {}

    def worker() -> None:
        outcome["reply"] = bridge.execute_command(str(doc), "insert_paragraph", {"text": "Pending"}, timeout=5.0)

    thread = threading.Thread(target=worker)
    thread.start()
    assert started.wait(2.0)
    bridge.release_owner(owner)
    thread.join(2.0)
    assert outcome["reply"]["ok"] is False
    assert outcome["reply"]["reason_code"] == "editor_disconnected"
    assert bridge.list_editors() == []


def test_ws_handlers_enforce_owner_auth_and_resolve_project_paths(tmp_path, monkeypatch) -> None:
    from openprogram.interfaces.server.websocket_actions.files import office_live as ws_office
    from openprogram.state.store.project import project_store

    project_root = tmp_path / "proj"
    project_root.mkdir()
    target = project_root / "sheet.xlsx"
    target.write_bytes(b"placeholder")
    fake_project = types.SimpleNamespace(id="proj1", path=str(project_root), is_default=True)
    monkeypatch.setattr(project_store, "get_project", lambda pid: fake_project if pid == "proj1" else None)

    service = OfficeEditorService()
    monkeypatch.setattr(ws_office, "_office_service", lambda *, load_if_needed=False: service)

    owner_ws = types.SimpleNamespace(scope={"owner": True})
    scoped_ws = types.SimpleNamespace(scope={"owner": False})
    monkeypatch.setattr(ws_office, "_is_unrestricted_owner", lambda ws: ws is owner_ws)

    # Scoped/non-owner socket is ignored.
    asyncio.run(ws_office.handle_office_live_register(scoped_ws, {
        "editors": [{"identity_key": "project:proj1:sheet.xlsx", "identity_kind": "project", "project_id": "proj1", "path": "sheet.xlsx", "kind": "cell", "editable": True}],
    }))
    assert service.list_live_editors() == []

    # Unrestricted owner registers valid project file and traversal paths are dropped.
    asyncio.run(ws_office.handle_office_live_register(owner_ws, {
        "editors": [
            {"identity_key": "project:proj1:sheet.xlsx", "identity_kind": "project", "project_id": "proj1", "path": "sheet.xlsx", "kind": "cell", "editable": True},
            {"identity_key": "project:proj1:escape", "identity_kind": "project", "project_id": "proj1", "path": "../outside.xlsx", "kind": "cell", "editable": True},
            {"identity_key": "attachment:s1:ro", "identity_kind": "attachment", "path": str(target), "kind": "cell", "editable": True},
        ],
    }))
    listed = service.list_live_editors()
    assert len(listed) == 2
    by_key = {row["identity_key"]: row for row in listed}
    assert by_key["project:proj1:sheet.xlsx"]["editable"] is True
    assert by_key["attachment:s1:ro"]["editable"] is False
    assert "project:proj1:escape" not in by_key

    ws_office.release_connection(owner_ws)
    assert service.list_live_editors() == []


def test_office_live_edit_tool_is_deferred_and_handles_open_and_unopened_docs(tmp_path, monkeypatch) -> None:
    from openprogram.programs import DEFERRED_DEFAULT_TOOLS, RESIDENT_TOOLS
    from openprogram.programs._host import services
    from openprogram.programs.tools.files import office_live as tool_mod
    from openprogram.runtime.permissions import tool_profiles

    assert "office_live_edit" in DEFERRED_DEFAULT_TOOLS
    assert "office_live_edit" not in RESIDENT_TOOLS

    doc = tmp_path / "memo.docx"
    doc.write_bytes(b"placeholder")

    # tool_profiles marks mutating ops as writes and read ops as non-writes.
    profile = tool_profiles.profile("office_live_edit")
    assert profile is not None
    assert profile.written_paths({"file_path": str(doc), "op": "read_snapshot"}) == []
    assert len(profile.written_paths({"file_path": str(doc), "op": "insert_paragraph"})) == 1

    monkeypatch.setattr("openprogram.host.sandbox.validate_write_path", lambda _p: None)
    monkeypatch.setattr("openprogram.host.sandbox.validate_read_path", lambda _p: None)

    service = OfficeEditorService()
    monkeypatch.setattr(services, "lookup", lambda name: service if name == "office_editor" else None)

    def run_tool(args: dict):
        return asyncio.run(tool_mod.office_live_edit.execute("tc-live", args, None, None))

    def result_text(res) -> str:
        return "\n".join(getattr(block, "text", "") for block in res.content)

    # Not open in ONLYOFFICE -> actionable fallback error.
    unopened = run_tool({"file_path": str(doc), "op": "insert_paragraph", "params": {"text": "Hello"}})
    assert unopened.is_error is True
    assert "document_not_open" in result_text(unopened)
    assert "office-files" in result_text(unopened)

    # Open in ONLYOFFICE -> executes cleanly through live bridge.
    owner = object()

    def send_frame(raw: str) -> bool:
        frame = json.loads(raw)
        service.receive_live_result(owner, frame["data"]["req_id"], {
            "ok": True,
            "result": {"applied": True, "op": "insert_paragraph", "paragraph_count": 5},
            "saved": True,
        })
        return True

    service.register_live_editors(owner, [{
        "identity_key": "project:p1:memo.docx",
        "kind": "word",
        "resolved_path": str(doc),
        "editable": True,
    }], send_frame)

    res = run_tool({"file_path": str(doc), "op": "insert_paragraph", "params": {"text": "Live paragraph"}})
    assert res.is_error is False
    parsed = json.loads(result_text(res))
    assert parsed["ok"] is True
    assert parsed["saved"] is True
    assert parsed["result"]["paragraph_count"] == 5

    # Disabled ONLYOFFICE service -> clean error.
    monkeypatch.setattr(services, "lookup", lambda _name: None)
    disabled = run_tool({"file_path": str(doc), "op": "insert_paragraph", "params": {"text": "Hello"}})
    assert disabled.is_error is True
    assert "ONLYOFFICE" in result_text(disabled)
