"""Real components and IndexedDB on a private routed origin, without a worker."""
import hashlib
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import pytest

pytestmark = pytest.mark.browser


@pytest.fixture(scope="module")
def bundles(tmp_path_factory):
    root = tmp_path_factory.mktemp("document-browser")
    result = {}
    for name, entry in (("window", "./document-window-browser-entry.tsx"),
                        ("controller", "./document-controller-browser-entry.ts")):
        path = root / f"{name}.js"
        subprocess.run(["node", "apps/web/tests/files/build-document-window-browser.mjs", str(path), entry], check=True)
        result[name] = path.read_text()
    return result


@pytest.fixture
def browser_page(bundles):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_default_timeout(5000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        state = {"body": b"old", "revision": "a" * 64, "writes": [], "requests": []}

        def route(request):
            path = urlsplit(request.request.url).path
            text = {"x-document-encoding": "utf-8"} if "text=true" in request.request.url else {}
            state["requests"].append(path)
            if path in ("/", "/controller"):
                script = "controller" if path == "/controller" else "window"
                request.fulfill(content_type="text/html; charset=utf-8", body=f'<meta charset="utf-8"><div id="root"></div><script src="/{script}.js"></script>')
            elif path in ("/window.js", "/controller.js"):
                request.fulfill(content_type="text/javascript; charset=utf-8", body=bundles[path[1:-3]])
            elif path == "/api/documents/content":
                if request.request.method == "GET":
                    request.fulfill(body=state["body"], headers={"x-document-revision": state["revision"], "x-document-version": state["revision"], **text})
                else:
                    if state.get("put_status"):
                        request.fulfill(status=state["put_status"], json={"error":"injected publication failure"})
                        return
                    raw = request.request.post_data_buffer
                    if request.request.headers.get("x-baseline-revision") == "absent":
                        state.setdefault("copies", []).append(raw)
                        request.fulfill(json={"ok":True,"status":"committed","revision":hashlib.sha256(raw).hexdigest()})
                        return
                    state["writes"].append(raw)
                    state["body"] = raw
                    state["revision"] = hashlib.sha256(raw).hexdigest()
                    request.fulfill(json={"ok": True, "status": "committed", "revision": state["revision"]})
            elif path == "/api/documents/stat":
                request.fulfill(json={"version": state["revision"], "watch": "p:notes"})
            elif path == "/api/documents/history":
                request.fulfill(json={"entries": state.get("history_entries", [{"version_id": "version1", "actor": "user"}]), "next_cursor": None, "model_index": state.get("model_index", {"state":"complete"})})
            elif path == "/api/documents/history/content":
                request.fulfill(body=state.get("history_body", b"history"), headers=text)
            else:
                request.fulfill(status=404)

        page.route("https://document.test/**", route)
        try:
            yield page, state, errors
        finally:
            browser.close()


def _wait_until(page, condition, timeout=5000):
    waited = 0
    while not condition():
        assert waited < timeout, "the condition did not come true"
        page.wait_for_timeout(50)
        waited += 50


def _answer(page, question, value):
    """Fill in the window's question and send it."""
    field = page.get_by_role("dialog", name=question).get_by_role("textbox", name=question)
    field.fill(value)
    field.press("Enter")


def test_document_window_preview_edit_autosave_history(browser_page):
    from playwright.sync_api import expect

    page, state, errors = browser_page
    page.goto("https://document.test/")
    expect(page.get_by_role("button", name="Preview", exact=True)).to_have_attribute("aria-pressed", "true")
    expect(page.get_by_role("button", name="Edit", exact=True)).to_be_enabled()
    assert page.locator("textarea:visible").count() == 0
    assert page.get_by_role("button", name="Save", exact=True).count() == 0
    page.get_by_role("button", name="Edit", exact=True).click()
    editor = page.locator("textarea:visible")
    expect(editor).to_have_value("old")
    with page.expect_response(lambda response: response.request.method == "PUT"):
        editor.fill("new")
    assert state["writes"] == [b"new"]
    editor.evaluate("element => window.originalEditor = element")
    page.get_by_role("button", name="Preview", exact=True).click()
    expect(page.locator("p").filter(has_text="new")).to_be_visible()
    page.get_by_role("button", name="Edit", exact=True).click()
    assert editor.evaluate("element => element === window.originalEditor")
    with page.expect_response(lambda response: response.request.method == "PUT"):
        editor.press("End")
        editor.press_sequentially("X")
    page.get_by_role("button", name="Preview", exact=True).click()
    page.get_by_role("button", name="Edit", exact=True).click()
    editor.press("ControlOrMeta+z")
    expect(editor).to_have_value("new")
    page.get_by_role("button", name="History", exact=True).click()
    page.get_by_role("button", name="After", exact=True).click()
    expect(page.get_by_text("history", exact=True)).to_be_visible()
    page.get_by_role("button", name="Back to current file", exact=True).click()
    assert errors == []


def test_document_pending_retry_after_browser_reload_preserves_newer_draft(browser_page):
    page, _state, errors = browser_page
    page.goto("https://document.test/controller")
    page.evaluate("""async () => {
      const a = 'a'.repeat(64);
      let release;
      window.firstRequest = false;
      window.releaseRequest = () => release();
      const hold = new Promise(resolve => release = resolve);
      const c = new DocumentController({projectId:'recovery',path:'notes.txt',debounceMs:60000,maxDebounceMs:60000,
        fetchImpl: async () => { window.firstRequest = true; await hold; throw new Error('reply lost'); }});
      await c.hydrate({bytes:'old',revision:a});
      window.controller = c;
      c.update('A');
      window.firstFlush = c.flush().catch(error => error.message);
    }""")
    page.wait_for_function("window.firstRequest")
    page.evaluate("controller.update('A+B'); releaseRequest()")
    assert page.evaluate("firstFlush") == "reply lost"
    record = page.evaluate("""async () => {
      const r = await new IndexedDbDocumentDraftStore().get('project:recovery:notes.txt');
      return {latest:await r.latestDraft.text(), pending:await r.pending.bytes.text(), key:r.pending.key};
    }""")
    assert record["latest"] == "A+B"
    assert record["pending"] == "A"
    page.reload()
    result = page.evaluate("""async expectedKey => {
      const calls=[];
      const c=new DocumentController({projectId:'recovery',path:'notes.txt',fetchImpl:async(_url, init)=>{
        calls.push({key:init.headers['idempotency-key'],baseline:init.headers['x-baseline-revision'],body:await init.body.text()});
        return new Response(JSON.stringify({ok:true,status:'committed',revision:(calls.length===1?'b':'c').repeat(64)}));
      }});
      await c.hydrate({bytes:'A',revision:'b'.repeat(64)});
      const recovered=await c.currentDraft().text();
      await c.flush();
      const remaining=await new IndexedDbDocumentDraftStore().get('project:recovery:notes.txt');
      return {recovered,calls,remaining,same: calls[0].key===expectedKey};
    }""", record["key"])
    assert result["recovered"] == "A+B"
    assert result["same"]
    assert [call["body"] for call in result["calls"]] == ["A", "A+B"]
    assert [call["baseline"] for call in result["calls"]] == ["a" * 64, "b" * 64]
    assert result["remaining"] is None
    assert errors == []


def test_document_concurrent_flush_and_invalid_response_preserve_draft(browser_page):
    page, _state, errors = browser_page
    page.goto("https://document.test/controller")
    result = page.evaluate("""async () => {
      let calls=0, release;
      const hold=new Promise(resolve=>release=resolve);
      const c=new DocumentController({projectId:'serial',path:'a.txt',fetchImpl:async()=>{
        calls++;await hold;return new Response('{}');
      }});
      await c.hydrate({bytes:'old',revision:'a'.repeat(64)});c.update('new');
      const one=c.flush().catch(()=>{}),two=c.flush().catch(()=>{});
      while(calls===0) await new Promise(resolve=>setTimeout(resolve,0));
      release();await Promise.all([one,two]);
      return {calls,status:c.getState().status,draft:await c.currentDraft().text()};
    }""")
    assert result == {"calls": 1, "status": "error", "draft": "new"}
    assert errors == []


def test_document_blob_store_keeps_binary_bytes_and_enforces_its_limit(browser_page):
    page, _state, errors = browser_page
    page.goto("https://document.test/controller")
    result = page.evaluate("""async () => {
      const store=new IndexedDbDocumentDraftStore();
      const record={key:'project:quota:a.bin',projectId:'quota',path:'a.bin',
        latestDraft:new Blob([new Uint8Array([0,255,128,1])]),baselineRevision:'a'.repeat(64),
        generation:1,editorId:'editor',updatedAt:Date.now(),storageVersion:0};
      const version=await store.put(record);
      const bytes=Array.from(new Uint8Array(await (await store.get(record.key)).latestDraft.arrayBuffer()));
      let rejected=false;
      try {await store.put({...record,storageVersion:version,
        latestDraft:new Blob([new Uint8Array(64*1024*1024+1)],{type:'text/plain'})});}
      catch(error){rejected=error.name==='QuotaExceededError';}
      const retained=Array.from(new Uint8Array(await (await store.get(record.key)).latestDraft.arrayBuffer()));
      await store.delete(record.key,version);
      return {bytes,rejected,retained,remaining:await store.list('quota','a.bin')};
    }""")
    assert result == {"bytes": [0, 255, 128, 1], "rejected": True,
                      "retained": [0, 255, 128, 1], "remaining": []}
    assert errors == []


def test_unmounted_blob_draft_blocks_rename_and_flushes_before_close(browser_page):
    page, state, errors = browser_page
    page.goto("https://document.test/controller")
    result = page.evaluate("""async () => {
      const store=new IndexedDbDocumentDraftStore();
      const record={key:'project:inactive:a.bin',projectId:'inactive',path:'a.bin',
        latestDraft:new Blob([new Uint8Array([0,255,128,1])]),baselineRevision:'a'.repeat(64),
        generation:1,editorId:'editor',updatedAt:Date.now(),storageVersion:0};
      await store.put(record);
      const dirty=await documentDraftLifecycle.hasDocumentDraftsForPath('inactive','a.bin');
      let calls=0;
      const renamed=await documentDraftLifecycle.renameWithoutDrafts('inactive','a.bin','b.bin',
        async()=>{calls++;return {status:'ready'}});
      const closed=await documentDraftLifecycle.flushFileDocumentsBeforeClose([{projectId:'inactive',path:'a.bin'}]);
      return {dirty,calls,renamed:renamed.ok,closed,remaining:await store.list('inactive','a.bin')};
    }""")
    assert result == {"dirty": True, "calls": 0, "renamed": False, "closed": True, "remaining": []}
    assert state["writes"] == [bytes([0, 255, 128, 1])]
    assert errors == []


def test_typing_does_not_redecode_the_entire_text_blob(browser_page):
    from playwright.sync_api import expect

    page, state, errors = browser_page
    state["body"] = b"a" * (256 * 1024)
    page.goto("https://document.test/")
    page.get_by_role("button", name="Edit", exact=True).click()
    editor = page.locator("textarea:visible")
    expect(editor).to_have_value(state["body"].decode())
    page.evaluate("""() => {
      window.blobTextReads=0;
      const original=Blob.prototype.text;
      Blob.prototype.text=function(){window.blobTextReads++;return original.call(this)};
    }""")
    with page.expect_response(lambda response: response.request.method == "PUT"):
        editor.evaluate("element => { element.focus(); element.setSelectionRange(element.value.length, element.value.length); }")
        editor.press_sequentially("12345678")
    assert page.evaluate("window.blobTextReads") == 0
    assert state["writes"][-1] == b"a" * (256 * 1024) + b"12345678"
    assert errors == []


def test_rename_temporarily_disables_editor_and_failure_reenables_it(browser_page):
    from playwright.sync_api import expect

    page, state, errors = browser_page
    page.goto("https://document.test/")
    page.get_by_role("button", name="Edit", exact=True).click()
    editor = page.locator("textarea:visible")
    expect(editor).to_have_value("old")
    page.evaluate("""() => {
      window.pendingRename=documentDraftLifecycle.renameWithoutDrafts('p','notes.md','renamed.md',
        () => new Promise(resolve => {window.finishRename=()=>resolve({status:'error',error:'denied'})}));
    }""")
    expect(editor).to_be_disabled()
    page.wait_for_function("typeof window.finishRename === 'function'")
    page.evaluate("() => window.finishRename()")
    assert page.evaluate("async () => (await window.pendingRename).ok") is False
    expect(editor).to_be_enabled()
    expect(editor).to_have_value("old")
    assert state["writes"] == []
    assert errors == []

def test_real_raster_edit_loads_rotates_and_persists_pixels(browser_page):
    from playwright.sync_api import expect
    page, state, errors = browser_page
    state["body"] = (Path(__file__).parent / "fixtures" / "raster" / "quadrants.png").read_bytes()
    page.goto("https://document.test/?file=quadrants.png")
    page.get_by_role("button", name="Edit", exact=True).click()
    expect(page.locator('[data-raster-editor="true"]')).to_be_visible(timeout=15000)
    with page.expect_response(lambda response: response.request.method == "PUT", timeout=15000):
        page.get_by_role("button", name="Rotate", exact=True).click()
    assert state["writes"]
    pixels = page.evaluate("""async bytes => { const blob = new Blob([new Uint8Array(bytes)], {type:'image/png'}); const image = await createImageBitmap(blob); const c=document.createElement('canvas'); c.width=image.width;c.height=image.height; const x=c.getContext('2d');x.drawImage(image,0,0); const p=x.getImageData(0,0,image.width,image.height).data; return {width:image.width,height:image.height,tl:[p[0],p[1],p[2]]}; }""", list(state["writes"][-1]))
    assert pixels["width"] == 240 and pixels["height"] == 320
    assert pixels["tl"][2] > pixels["tl"][0]
    assert errors == []


def test_raster_history_keeps_native_undo_after_autosave_and_visibility(browser_page):
    from playwright.sync_api import expect
    page, state, errors = browser_page
    original = (Path(__file__).parent / "fixtures/raster/quadrants.png").read_bytes()
    state["body"] = state["history_body"] = original
    page.goto("https://document.test/?file=quadrants.png")
    page.get_by_role("button", name="Edit", exact=True).click()
    host = page.locator('[data-raster-editor]')
    expect(host).to_be_visible(timeout=15000)
    base_canvas = host.locator('canvas[role="img"]').first.element_handle()
    with page.expect_response(lambda response: response.request.method == "PUT"):
        page.get_by_role("button", name="Rotate", exact=True).click()
    page.get_by_role("button", name="Other tab", exact=True).click()
    page.get_by_role("button", name="Return to file", exact=True).click()
    page.get_by_role("button", name="Open settings route", exact=True).click()
    page.get_by_role("button", name="Back to file route", exact=True).click()
    page.get_by_role("button", name="History", exact=True).click()
    page.get_by_role("button", name="After", exact=True).click()
    expect(host.locator('canvas[role="img"]')).to_have_count(1)
    expect(host.locator('[data-fabric="wrapper"]')).to_have_count(1)
    expect(host.locator('canvas[data-fabric="main"]')).to_have_count(1)
    expect(host.locator('canvas[data-fabric="top"]')).to_have_count(1)
    page.get_by_role("button", name="Back to current file", exact=True).click()
    page.get_by_role("button", name="Edit", exact=True).click()
    expect(host).to_be_visible()
    assert host.locator('canvas[role="img"]').first.evaluate("(current,previous)=>current===previous",base_canvas)
    with page.expect_response(lambda response: response.request.method == "PUT"):
        page.get_by_role("button", name="Undo", exact=True).click()
    result = page.evaluate("""async bytes=>{const b=await createImageBitmap(new Blob([new Uint8Array(bytes)]));const c=document.createElement('canvas');c.width=b.width;c.height=b.height;const x=c.getContext('2d');x.drawImage(b,0,0);const p=Array.from(x.getImageData(0,0,1,1).data);b.close();return {w:c.width,h:c.height,p};}""",list(state["writes"][-1]))
    assert result == {"w":320,"h":240,"p":[255,0,0,255]}
    assert errors == []


@pytest.mark.parametrize("extension", ["jpg", "webp"])
def test_raster_same_format_export_and_reopen(browser_page, extension):
    from playwright.sync_api import expect
    page, state, errors = browser_page
    state["body"] = (Path(__file__).parent / f"fixtures/raster/quadrants.{extension}").read_bytes()
    page.goto(f"https://document.test/?file=quadrants.{extension}")
    page.get_by_role("button", name="Edit", exact=True).click()
    expect(page.locator('[data-raster-editor]')).to_be_visible(timeout=15000)
    with page.expect_response(lambda response: response.request.method == "PUT"):
        page.get_by_role("button", name="Rotate", exact=True).click()
    raw = state["writes"][-1]
    assert raw.startswith(b"\xff\xd8\xff") if extension == "jpg" else raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    dimensions = page.evaluate("""async bytes=>{const b=await createImageBitmap(new Blob([new Uint8Array(bytes)]));const result=[b.width,b.height];b.close();return result;}""",list(raw))
    assert dimensions == [240,320]
    page.reload()
    page.get_by_role("button", name="Edit", exact=True).click()
    expect(page.locator('[data-raster-editor]')).to_be_visible(timeout=15000)
    assert errors == []


def test_raster_crop_annotations_and_close_persist_real_pixels(browser_page):
    from playwright.sync_api import expect
    page, state, errors = browser_page
    state["body"] = (Path(__file__).parent / "fixtures/raster/quadrants.png").read_bytes()
    page.goto("https://document.test/?file=quadrants.png")
    page.get_by_role("button", name="Edit", exact=True).click()
    host=page.locator('[data-raster-editor]')
    expect(host).to_be_visible(timeout=15000)
    page.get_by_role("button", name="Crop", exact=True).click()
    # A missing crop selection is a recoverable operation error, not an empty file.
    page.get_by_role("button", name="Apply crop", exact=True).click()
    expect(page.get_by_role("alert")).to_contain_text("crop")
    box=host.locator("canvas").last.bounding_box()
    page.mouse.move(box["x"]+20,box["y"]+20)
    page.mouse.down()
    page.mouse.move(box["x"]+140,box["y"]+100,steps=5)
    page.mouse.up()
    with page.expect_response(lambda response: response.request.method == "PUT"):
        page.get_by_role("button", name="Apply crop", exact=True).click()
    cropped=state["writes"][-1]
    size=page.evaluate("""async bytes=>{const b=await createImageBitmap(new Blob([new Uint8Array(bytes)]));const r=[b.width,b.height];b.close();return r;}""",list(cropped))
    assert size == [120,80]
    with page.expect_response(lambda response: response.request.method == "PUT"):
        page.get_by_role("button", name="Shape", exact=True).click()
    shaped=state["writes"][-1]
    def colors(data):
        return page.evaluate("""async bytes => {
            const b=await createImageBitmap(new Blob([new Uint8Array(bytes)]));
            const c=document.createElement('canvas');c.width=b.width;c.height=b.height;
            const ctx=c.getContext('2d');ctx.drawImage(b,0,0);b.close();
            const p=ctx.getImageData(0,0,c.width,c.height).data;
            let magenta=0,black=0;
            for(let i=0;i<p.length;i+=4){
                if(p[i]>200 && p[i+1]<60 && p[i+2]>200)magenta++;
                if(p[i]<60 && p[i+1]<60 && p[i+2]<60)black++;
            }
            return {magenta,black};
        }""",list(data))
    assert colors(shaped)["magenta"] > colors(cropped)["magenta"]
    page.get_by_role("button", name="Text", exact=True).click()
    with page.expect_response(lambda response: response.request.method == "PUT"):
        _answer(page, "Add text", "Hello")
    annotated=state["writes"][-1]
    assert colors(annotated)["black"] > colors(shaped)["black"]
    with page.expect_response(lambda response: response.request.method == "PUT"):
        page.get_by_role("button", name="Undo", exact=True).click()
    assert colors(state["writes"][-1])["black"] == colors(shaped)["black"]
    with page.expect_response(lambda response: response.request.method == "PUT"):
        page.get_by_role("button", name="Redo", exact=True).click()
    assert colors(state["writes"][-1])["black"] == colors(annotated)["black"]
    page.get_by_role("button", name="Draw", exact=True).click()
    box=host.locator("canvas").last.bounding_box()
    before_draw=colors(state["writes"][-1])["magenta"]
    with page.expect_response(lambda response: response.request.method == "PUT"):
        page.mouse.move(box["x"]+5,box["y"]+5)
        page.mouse.down()
        page.mouse.move(box["x"]+110,box["y"]+5,steps=8)
        page.mouse.up()
    assert colors(state["writes"][-1])["magenta"] > before_draw
    page.get_by_role("button", name="Close file", exact=True).click()
    expect(page.get_by_text("File closed",exact=True)).to_be_visible()
    assert errors == []


def test_raster_cancelled_partial_draw_closes_without_pixels_or_undo(browser_page):
    from playwright.sync_api import expect
    page, state, errors = browser_page
    original = (Path(__file__).parent / "fixtures/raster/quadrants.png").read_bytes()
    state["body"] = original
    page.goto("https://document.test/?file=quadrants.png")
    page.get_by_role("button", name="Edit", exact=True).click()
    host = page.locator('[data-raster-editor]')
    expect(host).to_be_visible(timeout=15000)
    # What the editor shows, every layer of it.
    shown = """host => {
        const layers = [...host.querySelectorAll('canvas')];
        const canvas = document.createElement('canvas'); canvas.width = layers[0].width; canvas.height = layers[0].height;
        const context = canvas.getContext('2d');
        for (const layer of layers) context.drawImage(layer, 0, 0, canvas.width, canvas.height);
        let hash = 2166136261;
        for (const value of context.getImageData(0, 0, canvas.width, canvas.height).data) { hash ^= value; hash = Math.imul(hash, 16777619); }
        return hash >>> 0;
    }"""
    baseline = host.evaluate(shown)
    page.get_by_role("button", name="Draw", exact=True).click()
    overlay = host.locator('canvas[aria-hidden="true"]').last
    box = overlay.bounding_box()
    page.mouse.move(box["x"] + 10, box["y"] + 10)
    page.mouse.down()
    page.mouse.move(box["x"] + 110, box["y"] + 10, steps=6)
    assert host.evaluate(shown) != baseline
    overlay.dispatch_event("pointercancel", {"pointerId": 1, "bubbles": True})
    _wait_until(page, lambda: host.evaluate(shown) == baseline)
    page.get_by_role("button", name="Close file", exact=True).click()
    expect(page.get_by_text("File closed", exact=True)).to_be_visible()
    # Nothing changed, so closing leaves the file as it is.
    assert state["writes"] == [] and state["body"] == original
    page.reload()
    page.get_by_role("button", name="Edit", exact=True).click()
    expect(page.locator('[data-raster-editor]')).to_be_visible(timeout=15000)
    page.get_by_role("button", name="Undo", exact=True).click()
    expect(page.get_by_role("alert")).to_contain_text("Nothing to undo")
    assert errors == []


def test_raster_cancelled_partial_crop_does_not_apply_selection(browser_page):
    from playwright.sync_api import expect
    page, state, errors = browser_page
    original = (Path(__file__).parent / "fixtures/raster/quadrants.png").read_bytes()
    state["body"] = original
    page.goto("https://document.test/?file=quadrants.png")
    page.get_by_role("button", name="Edit", exact=True).click()
    host = page.locator('[data-raster-editor]')
    expect(host).to_be_visible(timeout=15000)
    page.get_by_role("button", name="Crop", exact=True).click()
    overlay = host.locator('canvas[aria-hidden="true"]').last
    box = overlay.bounding_box()
    page.mouse.move(box["x"] + 20, box["y"] + 20)
    page.mouse.down()
    page.mouse.move(box["x"] + 140, box["y"] + 100, steps=5)
    overlay.dispatch_event("pointercancel", {"pointerId": 1, "bubbles": True})
    page.get_by_role("button", name="Apply crop", exact=True).click()
    expect(page.get_by_role("alert")).to_contain_text("Select a crop area")
    assert state["writes"] == [] and state["body"] == original
    assert errors == []


def test_raster_history_restore_serializes_input_during_delayed_decode(browser_page):
    from playwright.sync_api import expect
    page, state, errors = browser_page
    state["body"] = (Path(__file__).parent / "fixtures/raster/quadrants.png").read_bytes()
    page.goto("https://document.test/?file=quadrants.png")
    page.get_by_role("button", name="Edit", exact=True).click()
    host = page.locator('[data-raster-editor]')
    expect(host).to_be_visible(timeout=15000)
    with page.expect_response(lambda response: response.request.method == "PUT"):
        page.get_by_role("button", name="Shape", exact=True).click()
    page.evaluate("""() => {
        const original = window.createImageBitmap.bind(window);
        window.__rasterDelayNextDecode = true;
        window.__rasterDecodeStarted = false;
        window.__releaseRasterDecode = null;
        window.createImageBitmap = async (...args) => {
            if (!window.__rasterDelayNextDecode) return original(...args);
            window.__rasterDelayNextDecode = false;
            window.__rasterDecodeStarted = true;
            await new Promise(resolve => { window.__releaseRasterDecode = resolve; });
            return original(...args);
        };
    }""")
    page.get_by_role("button", name="Undo", exact=True).click()
    page.wait_for_function("() => window.__rasterDecodeStarted === true")
    overlay = host.locator('canvas[aria-hidden="true"]').last
    assert overlay.evaluate("element => getComputedStyle(element).pointerEvents") == "none"
    page.get_by_role("button", name="Draw", exact=True).click()
    # A pointer sequence delivered while restore is decoding must not be
    # applied after the restored snapshot replaces the canvas.
    overlay.dispatch_event("pointerdown", {"pointerId": 7, "clientX": 20, "clientY": 20, "bubbles": True})
    overlay.dispatch_event("pointermove", {"pointerId": 7, "clientX": 120, "clientY": 20, "bubbles": True})
    overlay.dispatch_event("pointerup", {"pointerId": 7, "clientX": 120, "clientY": 20, "bubbles": True})
    with page.expect_response(lambda response: response.request.method == "PUT"):
        page.evaluate("() => window.__releaseRasterDecode()")
    page.wait_for_function("""() => {
        const canvas = document.querySelector('[data-raster-editor] canvas[aria-hidden="true"]');
        return canvas && getComputedStyle(canvas).pointerEvents === 'auto';
    }""")
    box = overlay.bounding_box()
    with page.expect_response(lambda response: response.request.method == "PUT"):
        page.mouse.move(box["x"] + 10, box["y"] + 10)
        page.mouse.down()
        page.mouse.move(box["x"] + 110, box["y"] + 10, steps=6)
        page.mouse.up()
    magenta = page.evaluate("""async bytes => {
        const image = await createImageBitmap(new Blob([new Uint8Array(bytes)]));
        const canvas = document.createElement('canvas'); canvas.width = image.width; canvas.height = image.height;
        const context = canvas.getContext('2d'); context.drawImage(image, 0, 0); image.close();
        const pixels = context.getImageData(0, 0, canvas.width, canvas.height).data;
        let count = 0;
        for (let index = 0; index < pixels.length; index += 4)
            if (pixels[index] > 200 && pixels[index + 1] < 60 && pixels[index + 2] > 200) count++;
        return count;
    }""", list(state["writes"][-1]))
    assert magenta > 0
    assert errors == []


@pytest.mark.parametrize("status", [409,503])
def test_raster_failed_publication_keeps_editor_and_retryable_draft(browser_page,status):
    from playwright.sync_api import expect
    page, state, errors = browser_page
    state["body"] = (Path(__file__).parent / "fixtures/raster/quadrants.png").read_bytes()
    page.goto("https://document.test/?file=quadrants.png")
    page.get_by_role("button", name="Edit", exact=True).click()
    host=page.locator('[data-raster-editor]')
    expect(host).to_be_visible(timeout=15000)
    state["put_status"]=status
    page.get_by_role("button", name="Rotate", exact=True).click()
    expect(page.get_by_role("button",name="Retry",exact=True)).to_be_visible()
    with page.expect_response(lambda response: response.request.method == "PUT" and response.status == status):
        page.get_by_role("button", name="Close file", exact=True).click()
    expect(page.get_by_role("button",name="Retry",exact=True)).to_be_visible()
    expect(host).to_be_visible()
    expect(page.get_by_text("File closed",exact=True)).to_have_count(0)
    assert state["writes"] == []
    state.pop("put_status")
    with page.expect_response(lambda response: response.request.method == "PUT"):
        page.get_by_role("button", name="Retry", exact=True).click()
    page.get_by_role("button", name="Close file", exact=True).click()
    expect(page.get_by_text("File closed",exact=True)).to_be_visible()
    assert errors == []


@pytest.mark.parametrize("extension", ["png","webp"])
def test_raster_animation_is_readonly_and_original_download_remains(browser_page,extension):
    from playwright.sync_api import expect
    page, state, errors = browser_page
    original=(Path(__file__).parent / f"fixtures/raster/animated.{extension}").read_bytes()
    state["body"]=original
    page.goto(f"https://document.test/?file=animated.{extension}")
    page.get_by_role("button",name="Edit",exact=True).click()
    expect(page.get_by_role("alert")).to_contain_text("animated")
    expect(page.get_by_role("link",name="Download disk file",exact=True)).to_be_visible()
    expect(page.locator('[data-raster-editor] canvas')).to_have_count(0)
    assert state["writes"] == [] and state["body"] == original
    assert errors == []


def test_raster_explicit_png_copy_preserves_source_and_conflict(browser_page):
    from playwright.sync_api import expect
    page,state,errors=browser_page
    original=(Path(__file__).parent / "fixtures/raster/quadrants.webp").read_bytes()
    state["body"]=original
    page.goto("https://document.test/?file=quadrants.webp")
    button=page.get_by_role("button",name="Convert to PNG",exact=True)
    expect(button).to_be_enabled()
    state["put_status"]=409
    button.click()
    with page.expect_response(lambda r:r.request.method=="PUT" and r.status==409):
        _answer(page, "Save PNG copy as", "copy.png")
    expect(page.get_by_role("alert")).to_be_visible()
    assert state["body"]==original and not state.get("copies")
    state.pop("put_status")
    button.click()
    with page.expect_response(lambda r:r.request.method=="PUT" and r.status==200) as response:
        _answer(page, "Save PNG copy as", "copy.png")
    assert response.value.request.headers["x-baseline-revision"]=="absent"
    assert state["copies"][0].startswith(bytes([137,80,78,71,13,10,26,10]))
    assert state["body"]==original and state["writes"]==[]
    assert errors==[]


def test_partial_model_history_is_not_reported_as_no_versions(browser_page):
    from playwright.sync_api import expect
    page,state,errors=browser_page
    state["history_entries"]=[]
    state["model_index"]={"state":"partial"}
    page.goto("https://document.test/")
    page.get_by_role("button",name="History",exact=True).click()
    expect(page.get_by_text("No retained versions.",exact=True)).to_have_count(0)
    button=page.get_by_role("button",name="Continue loading history",exact=True)
    expect(button).to_be_visible()
    state["model_index"]={"state":"unavailable","unavailable_count":2}
    button.click()
    expect(page.get_by_text("Some older model versions are unavailable.",exact=True)).to_be_visible()
    assert errors==[]


def test_incomplete_model_history_cannot_restore_unconfirmed_after_version(browser_page):
    from playwright.sync_api import expect
    page,state,errors=browser_page
    state["history_entries"]=[{"version_id":"m-version","actor":"model","status":"recovery_required","before_revision":"a"*64,"after_revision":None}]
    page.goto("https://document.test/")
    page.get_by_role("button",name="History",exact=True).click()
    expect(page.get_by_text("After version unavailable",exact=True)).to_be_visible()
    expect(page.get_by_role("button",name="After",exact=True)).to_be_disabled()
    expect(page.get_by_role("button",name="Restore",exact=True)).to_be_disabled()
    expect(page.get_by_role("button",name="Before",exact=True)).to_be_enabled()
    assert state["writes"]==[] and errors==[]


def test_document_refresh_reads_current_disk_without_implicit_replacement(browser_page):
    from playwright.sync_api import expect
    page, state, errors = browser_page
    page.goto("https://document.test/")
    expect(page.get_by_text("old", exact=True)).to_be_visible()
    state["body"] = b"changed on disk"
    state["revision"] = "b" * 64
    expect(page.get_by_role("button", name="Refresh", exact=True)).to_be_visible()
    expect(page.get_by_text("old", exact=True)).to_be_visible()
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.get_by_text("changed on disk", exact=True)).to_be_visible()
    assert state["writes"] == []
    assert errors == []


def test_changed_file_banner_and_refresh_keep_unsaved_edits(browser_page):
    from playwright.sync_api import expect
    page, state, errors = browser_page
    page.goto("https://document.test/")
    expect(page.get_by_text("old", exact=True)).to_be_visible()
    # The window asked the Worker to follow the file and looked once more.
    _wait_until(page, lambda: state["requests"].count("/api/documents/stat") == 2)
    state["body"] = b"external"
    state["revision"] = hashlib.sha256(state["body"]).hexdigest()
    page.evaluate("dispatchChanged('files', ['another-file'])")
    page.evaluate("dispatchChanged('files', ['p:notes'])")
    notice = page.locator('[data-document-notice="changed"]')
    expect(notice).to_contain_text("Another program changed this file.")
    assert state["requests"].count("/api/documents/stat") == 3, "only this file's change is looked at"
    notice.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.get_by_text("external", exact=True)).to_be_visible()
    expect(notice).to_have_count(0)
    state["put_status"] = 503
    page.get_by_role("button", name="Edit", exact=True).click()
    editor = page.locator("textarea:visible")
    editor.fill("unsaved")
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(editor).to_have_value("unsaved")
    expect(page.get_by_text("Save or discard your local changes before refreshing. Your draft was retained.", exact=True)).to_be_visible()
    assert errors == []


def test_svg_preview_interactive_edit_and_source_sync(browser_page):
    from playwright.sync_api import expect
    page, state, errors = browser_page
    state["body"] = b'<svg xmlns="http://www.w3.org/2000/svg" width="240" height="160" viewBox="0 0 240 160"><rect x="10" y="10" width="80" height="40" fill="#3366e0"/></svg>'
    state["revision"] = hashlib.sha256(state["body"]).hexdigest()
    page.goto("https://document.test/?file=diagram.svg")
    expect(page.get_by_role("button", name="Preview", exact=True)).to_have_attribute("aria-pressed", "true")
    expect(page.get_by_role("button", name="Run its scripts", exact=True)).to_be_visible()
    page.get_by_role("button", name="Edit", exact=True).click()
    host = page.locator('[data-svg-editor="true"]')
    expect(host).to_be_visible(timeout=15000)
    expect(page.get_by_role("button", name="Circle", exact=True)).to_be_enabled(timeout=15000)
    host_box = host.bounding_box()
    assert host_box is not None and host_box["height"] >= 120
    lower_box = host.locator("canvas.lower-canvas").bounding_box()
    assert lower_box is not None and lower_box["width"] >= 100 and lower_box["height"] >= 100
    with page.expect_response(lambda response: response.request.method == "PUT"):
        page.get_by_role("button", name="Circle", exact=True).click()
    assert state["writes"]
    saved_svg = state["writes"][-1].decode("utf-8")
    assert 'xmlns="http://www.w3.org/2000/svg"' in saved_svg
    assert "<circle" in saved_svg
    page.get_by_role("button", name="Source", exact=True).click()
    editor = page.locator("textarea:visible")
    expect(editor).to_be_visible()
    editor_box = editor.bounding_box()
    assert editor_box is not None and editor_box["height"] > 0
    assert "<circle" in editor.input_value()
    assert errors == []


def test_csv_tabular_preview_and_inline_cell_edit(browser_page):
    from playwright.sync_api import expect
    page, state, errors = browser_page
    state["body"] = b"name,score\nAlice,10\nBob,20\n"
    state["revision"] = hashlib.sha256(state["body"]).hexdigest()
    page.goto("https://document.test/?file=metrics.csv")
    expect(page.get_by_text("Alice", exact=True)).to_be_visible()
    expect(page.get_by_text("2 rows × 2 cols", exact=True)).to_be_visible()
    page.get_by_text("Alice", exact=True).dblclick()
    cell_input = page.locator("table input")
    expect(cell_input).to_be_visible()
    with page.expect_response(lambda response: response.request.method == "PUT"):
        cell_input.fill("Carol")
        cell_input.press("Enter")
    assert b"Carol,10" in state["writes"][-1]
    assert errors == []
