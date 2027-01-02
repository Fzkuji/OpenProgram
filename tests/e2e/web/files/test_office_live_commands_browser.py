"""Real local ONLYOFFICE Chromium E2E acceptance for live AI commands + native Undo.

Run with OPENPROGRAM_TEST_OFFICE_PACK pointing to an explicitly prepared pack.
An omitted external pack is reported as a skip, never Office acceptance.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import threading
import time
import types

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, Response

pytestmark = pytest.mark.browser


@pytest.fixture(scope="module")
def office_live_bundle(tmp_path_factory):
    output = tmp_path_factory.mktemp("office-live-build") / "live-window.js"
    subprocess.run(["node", "apps/web/tests/files/build-office-live-commands-browser.mjs", str(output)], check=True)
    return output.read_bytes()


@pytest.fixture
def live_office_page(tmp_path, monkeypatch, office_live_bundle):
    import uvicorn
    from playwright.sync_api import sync_playwright
    from openprogram.programs.applications.office_editor.assets import validate_prepared_office_pack
    from openprogram.programs.applications.office_editor.service import OfficeEditorService
    from openprogram.state.store.project import project_store
    from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
    from openprogram.interfaces.server.routes.files.documents import register as register_documents
    from openprogram.interfaces.server.routes.files.office_assets import register as register_office
    from openprogram.interfaces.server.routes.files.file_search import register as register_files

    configured = os.environ.get("OPENPROGRAM_TEST_OFFICE_PACK")
    if not configured:
        pytest.skip("Explicit OPENPROGRAM_TEST_OFFICE_PACK is required for native Office live command acceptance")
    pack = validate_prepared_office_pack(Path(configured))
    project_root = tmp_path / "project"
    project_root.mkdir()
    for ext in ("docx", "xlsx", "pptx"):
        shutil.copy2(Path(__file__).parent / "fixtures" / f"office-baseline.{ext}", project_root / f"baseline.{ext}")
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    project = types.SimpleNamespace(id="p", path=str(project_root), is_default=True)
    monkeypatch.setattr(project_store, "get_project", lambda key: project if key == "p" else None)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    state = OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=port,
        allowed_origins=(),
    )
    app = FastAPI()
    app.state.owner_auth = state
    register_documents(app)
    service = OfficeEditorService(pack)
    register_office(app, office=lambda: service)
    register_files(app)
    monkeypatch.setattr("openprogram.state.attachments.readable_roots", lambda session=None: [project_root])

    @app.get("/")
    async def index():
        surfaces = Path("apps/web/components/files/surfaces")
        styles = "\n".join(
            (surfaces / name).read_text(encoding="utf-8")
            for name in ("office-surface.module.css", "document-window.module.css")
        )
        return HTMLResponse(
            "<!doctype html><style>"
            + styles
            + """
            :root{--bg-primary:#1e1e20;--text-secondary:#a1a1aa;--text-tertiary:#71717a;--border-light:#333}
            html,body,#root{height:100%;margin:0}
            .h-full{height:100%;min-height:0}
            .flex:not([hidden]){display:flex}
            .flex-col{flex-direction:column}
            .flex-1{flex:1}
            .min-h-0{min-height:0}
            .relative{position:relative}
            .overflow-hidden{overflow:hidden}
            </style><div id="root"></div><script src="/_next/static/office-live-window.js"></script>"""
        )

    @app.get("/_next/static/office-live-window.js")
    async def bundle():
        return Response(office_live_bundle, media_type="text/javascript")

    server = uvicorn.Server(uvicorn.Config(OwnerAuthMiddleware(app, state, office=lambda: service), log_level="error"))
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    try:
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        with sync_playwright() as runtime:
            browser = runtime.chromium.launch(headless=True, channel="chrome")
            page = browser.new_page(viewport={"width": 1280, "height": 960})
            response = page.request.post(
                f"http://127.0.0.1:{port}/api/auth/bootstrap",
                data={"token": state.token},
                headers={"Origin": f"http://127.0.0.1:{port}"},
            )
            assert response.status == 204
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            try:
                yield page, f"http://127.0.0.1:{port}", project_root, errors
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(10)
        state.close()
        sock.close()


def _open_live_editor(page, origin: str, file_name: str):
    from playwright.sync_api import expect

    page.goto(f"{origin}/?file={file_name}")
    expect(page.locator("[data-office-editor]")).to_be_visible(timeout=45000)
    expect(page.locator("[data-office-editor]:visible")).to_have_attribute("aria-busy", "false", timeout=45000)
    native = next(frame for frame in page.frames if "/web-apps/apps/" in frame.url and "/main/index.html" in frame.url)
    undo_button = native.get_by_role("button", name=re.compile(r"^Undo "))
    expect(undo_button).to_be_visible(timeout=20000)
    identity_key = f"project:p:{file_name}"
    # Wait for the active handle + system plugin to be registered and editable.
    page.wait_for_function(
        """(key) => {
            const list = window.__officeLive?.listEditors?.() || [];
            return list.some((e) => e.identityKey === key && e.editable === true);
        }""",
        arg=identity_key,
        timeout=15000,
    )
    # Give the system plugin a short beat to post READY if activation just finished.
    return identity_key, native, undo_button


def _run_cmd(page, identity_key: str, command: dict, *, save: bool = False):
    return page.evaluate(
        "async ([key, cmd, save]) => await window.__officeLive.runCommand(key, cmd, { save })",
        [identity_key, command, save],
    )


def _run_cmd_until_ready(page, identity_key: str, command: dict):
    """First plugin invoke right after editor ready may wait for plugin startup."""
    deadline = time.monotonic() + 10
    last = None
    while time.monotonic() < deadline:
        last = _run_cmd(page, identity_key, command, save=False)
        if last.get("ok"):
            return last
        time.sleep(0.25)
    return last


def test_real_word_live_commands_track_changes_comment_and_native_undo(live_office_page):
    page, origin, _, errors = live_office_page
    key, _native, undo_button = _open_live_editor(page, origin, "baseline.docx")

    before = _run_cmd_until_ready(page, key, {"op": "read_snapshot", "params": {}})
    assert before["ok"] is True, before
    initial_count = before["result"]["paragraph_count"]

    # Disallowed eval op must be rejected without touching the document.
    rejected = _run_cmd(page, key, {"op": "eval", "params": {"code": "1+1"}})
    assert rejected["ok"] is False
    assert rejected["reason_code"] == "invalid_command"

    # Toggle track changes on and verify.
    tc = _run_cmd(page, key, {"op": "set_track_changes", "params": {"enabled": True}})
    assert tc["ok"] is True, tc
    assert tc["result"]["enabled"] is True

    # Insert a new paragraph cleanly at the end of the Word document.
    marker = "OPENPROGRAM_AI_LIVE_WORD_MARKER_42"
    inserted = _run_cmd(
        page,
        key,
        {"op": "insert_paragraph", "params": {"text": marker, "position": "end", "bold": True}},
        save=False,
    )
    assert inserted["ok"] is True, inserted
    assert inserted["result"]["applied"] is True

    after_insert = _run_cmd(page, key, {"op": "read_snapshot", "params": {}})
    assert after_insert["ok"] is True
    assert after_insert["result"]["paragraph_count"] == initial_count + 1
    assert any(marker in p for p in after_insert["result"]["paragraphs"])

    # Attach a comment to the inserted paragraph and flush durable persistence (default save=True).
    commented = _run_cmd(
        page,
        key,
        {"op": "add_comment", "params": {"text": "Verified by OpenProgram AI", "match": marker}},
        save=True,
    )
    assert commented["ok"] is True, commented
    assert commented["result"]["applied"] is True
    assert commented["saved"] is True

    # Native Undo button cleanly reverts the comment and then the AI paragraph insertion!
    for _ in range(3):
        undo_button.click(timeout=10000)
        page.mouse.move(10, 10)
        time.sleep(0.35)
        snap = _run_cmd(page, key, {"op": "read_snapshot", "params": {}})
        if not any(marker in p for p in snap["result"]["paragraphs"]):
            break

    reverted = _run_cmd(page, key, {"op": "read_snapshot", "params": {}})
    assert reverted["ok"] is True
    assert not any(marker in p for p in reverted["result"]["paragraphs"]), reverted
    assert errors == []


def test_real_excel_live_commands_formula_recalculation_and_native_undo(live_office_page):
    page, origin, _, errors = live_office_page
    key, _native, undo_button = _open_live_editor(page, origin, "baseline.xlsx")

    initial = _run_cmd_until_ready(page, key, {"op": "read_range", "params": {"range": "E4"}})
    assert initial["ok"] is True, initial

    # Populate E1:E3 and insert a live =SUM(E1:E3) formula in E4.
    vals = _run_cmd(
        page,
        key,
        {"op": "set_range_values", "params": {"range": "E1:E3", "values": [[10], [20], [30]]}},
    )
    assert vals["ok"] is True, vals
    assert vals["result"]["applied"] is True

    formula = _run_cmd(
        page,
        key,
        {"op": "set_formula", "params": {"cell": "E4", "formula": "=SUM(E1:E3)"}},
    )
    assert formula["ok"] is True, formula
    assert formula["result"]["applied"] is True
    assert str(formula["result"].get("text", "")).strip() == "60" or formula["result"].get("value") == 60, formula

    # Format E4 and add a cell comment.
    formatted = _run_cmd(
        page,
        key,
        {"op": "format_range", "params": {"range": "E4", "bold": True, "number_format": "#,##0"}},
    )
    assert formatted["ok"] is True, formatted
    assert formatted["result"]["applied"] is True

    commented = _run_cmd(
        page,
        key,
        {"op": "add_comment", "params": {"cell": "E4", "text": "Live sum cell"}},
        save=True,
    )
    assert commented["ok"] is True, commented
    assert commented["result"]["applied"] is True
    assert commented["saved"] is True

    # Verify read_range reflects the live calculated result.
    read_back = _run_cmd(page, key, {"op": "read_range", "params": {"range": "E4"}})
    assert read_back["ok"] is True
    assert str(read_back["result"].get("text", "")).strip() == "60" or read_back["result"].get("value") == 60, read_back

    # Verify native Undo button reverts each AI command cleanly back to empty E4!
    for _ in range(4):
        undo_button.click(timeout=10000)
        page.mouse.move(10, 10)
        time.sleep(0.35)
        check = _run_cmd(page, key, {"op": "read_range", "params": {"range": "E4"}})
        if str(check["result"].get("text", "")).strip() == "":
            break

    reverted = _run_cmd(page, key, {"op": "read_range", "params": {"range": "E4"}})
    assert reverted["ok"] is True
    assert str(reverted["result"].get("text", "")).strip() == "", reverted
    assert errors == []


def test_real_powerpoint_live_commands_add_slide_update_text_and_native_undo(live_office_page):
    page, origin, _, errors = live_office_page
    key, _native, undo_button = _open_live_editor(page, origin, "baseline.pptx")

    before = _run_cmd_until_ready(page, key, {"op": "read_slides", "params": {}})
    assert before["ok"] is True, before
    initial_slides = before["result"]["slide_count"]

    added = _run_cmd(
        page,
        key,
        {
            "op": "add_slide",
            "params": {
                "title": "OPENPROGRAM AI LIVE SLIDE",
                "body": "Built via AscBuilder.Slide.Api",
            },
        },
    )
    assert added["ok"] is True, added
    assert added["result"]["applied"] is True
    assert added["result"]["slide_count"] == initial_slides + 1
    new_slide_num = added["result"]["slide_number"]

    box = _run_cmd(
        page,
        key,
        {"op": "add_text_box", "params": {"text": "Extra callout box", "slide": new_slide_num}},
    )
    assert box["ok"] is True, box
    assert box["result"]["applied"] is True

    updated = _run_cmd(
        page,
        key,
        {
            "op": "update_slide_text",
            "params": {"slide": new_slide_num, "shape_index": 0, "text": "UPDATED LIVE TITLE"},
        },
        save=True,
    )
    assert updated["ok"] is True, updated
    assert updated["result"]["applied"] is True
    assert updated["saved"] is True

    after = _run_cmd(page, key, {"op": "read_slides", "params": {"slide": new_slide_num}})
    assert after["ok"] is True, after
    slide_texts = [shape["text"] for shape in after["result"]["slides"][0]["shapes"]]
    assert any("UPDATED LIVE TITLE" in t for t in slide_texts), slide_texts
    assert any("Extra callout box" in t for t in slide_texts), slide_texts

    # Click native Undo button until the added slide is reverted back to initial_slides!
    for _ in range(5):
        undo_button.click(timeout=10000)
        page.mouse.move(10, 10)
        time.sleep(0.35)
        check = _run_cmd(page, key, {"op": "read_slides", "params": {}})
        if check["result"]["slide_count"] == initial_slides:
            break

    reverted = _run_cmd(page, key, {"op": "read_slides", "params": {}})
    assert reverted["ok"] is True
    assert reverted["result"]["slide_count"] == initial_slides, reverted
    assert errors == []
