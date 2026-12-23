"""Reload a real page while a send waits for its answer.

The production socket hook, submit hook, attachment hook, send queue and their
browser stores run in Chromium; only the WebSocket is a test double. The
page is then loaded again over the same localStorage and IndexedDB.
"""

import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

ROOT = Path(__file__).resolve().parents[4]
pytestmark = pytest.mark.browser

ENTRY = r'''
import React from 'react';
import {createRoot} from 'react-dom/client';
import {useWS} from './lib/net/ws/use-ws';
import {useChatSubmit} from './components/chat/composer/submit/use-chat-submit';
import {useComposerAttachments} from './components/chat/composer/attach/use-composer-attachments';
import {applyReadToView} from './lib/chat/transcript/apply-read';
import {enqueueMessage, queueFor, useSendQueue} from './lib/chat/send/send-queue';
import {useSessionStore} from './lib/session-store';
import {runtimeState} from './lib/runtime-bridge/state';

const SID = 'chat-1';
window.frames_ = [];
window.WebSocket = class extends EventTarget {
  static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
  readyState = 1;
  constructor() { super(); window.socket_ = this; setTimeout(() => this.onopen?.()); }
  send(wire) { if (wire !== 'ping') window.frames_.push(JSON.parse(wire)); }
  close() {}
};
window.fetch = async () => Response.json({});
useSessionStore.getState().upsertConversation({id: SID, title: 'chat'});
useSessionStore.getState().setCurrentConv(SID);
runtimeState.currentSessionId = SID;
const slash = {runCommand: () => null, close() {}};
window.sent = () => window.frames_.filter(frame => frame.action === 'chat');
window.queue = () => queueFor(SID).map(row => ({text: row.text, id: row.request?.requestId,
  outcome: row.request?.outcome, parked: !!row.deliveryError, files: (row.docs ?? []).map(doc => doc.filename)}));
window.queueWithFile = () => {
  enqueueMessage(SID, {text: 'queued', thinking: 'medium', webSearchEnabled: false, background: false,
    docs: [{id: 'q1', filename: 'queued.txt', ext: 'txt', content: 'q', dataB64: 'cQ==', sizeBytes: 1, order: 0}]});
};
window.drain = () => useSendQueue.getState().drain(SID);
window.serverHas = (id, content) => applyReadToView(SID, [{id: `m-${id}`, role: 'user', content,
  status: 'done', timestamp: 1, clientRequestId: id}]);

function App() {
  useWS();
  const input = useSessionStore(s => s.composerDrafts[SID] ?? '');
  const isRunning = useSessionStore(s => !!s.runningTasks[SID]);
  const files = useComposerAttachments();
  const {submit} = useChatSubmit({
    bound: null, activeChatKey: SID, currentSessionId: SID, input, isRunning, noEnabledModels: false,
    promptNeedModel() {}, send: () => true, setComposerInputFor: useSessionStore.getState().setComposerInputFor,
    setHistoryIndex() {}, slash, pendingImages: files.pendingImages, pendingDocs: files.pendingDocs,
    clearAttachmentsAfterSubmit: files.clearAfterSubmit, detachAttachmentsForSubmit: files.detachForSubmit,
    attachmentIds: files.attachmentIds, thinking: 'medium', webSearchEnabled: false, fastEnabled: false,
    fastSupported: false, dispatchFunction: () => false,
  });
  return <><input aria-label="Message" value={input}
      onChange={event => useSessionStore.getState().setComposerInputFor(SID, event.target.value)} />
    <input type="file" aria-label="File" onChange={files.onFileInputChange} />
    <ul>{files.pendingDocs.map(doc => <li key={doc.id} data-loading={!!doc.loading}>{doc.filename}</li>)}</ul>
    <button onClick={() => void submit()}>Send</button></>;
}
createRoot(document.getElementById('mount')).render(<App />);
'''


@pytest.fixture(scope="module")
def address(tmp_path_factory):
    bundle = tmp_path_factory.mktemp("send-page-close") / "page.js"
    subprocess.run(
        ["node", "-e",
         "require('esbuild').buildSync({stdin:{contents:process.argv[3],resolveDir:process.argv[1],loader:'tsx'},"
         "bundle:true,format:'iife',platform:'browser',jsx:'automatic',loader:{'.css':'empty'},"
         "outfile:process.argv[2],tsconfig:process.argv[1]+'/tsconfig.json'});",
         str(ROOT / "apps/web"), str(bundle), ENTRY],
        cwd=ROOT, check=True, capture_output=True,
    )
    script = bundle.read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            is_script = self.path == "/page.js"
            self.send_response(200)
            self.send_header("Content-Type", "text/javascript" if is_script else "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(script if is_script else b"<!doctype html><div id='mount'></div><script src='/page.js'></script>")

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/s/chat-1"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def page(address):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.goto(address)
            yield page
        finally:
            browser.close()


def test_composer_text_and_file_survive_a_reload_before_the_answer(page):
    from playwright.sync_api import expect

    message, files = page.get_by_label("Message"), page.locator("li[data-loading=false]")
    page.get_by_label("File").set_input_files({"name": "note.txt", "mimeType": "text/plain", "buffer": b"x" * 2_000_000})
    expect(files).to_have_text(["note.txt"])
    message.fill("hello")
    page.get_by_role("button", name="Send").click()
    page.wait_for_function("window.sent().length === 1")
    expect(message).to_have_value("")
    expect(files).to_have_count(0)
    request_id = page.evaluate("window.sent()[0].client_request_id")

    page.reload()
    expect(message).to_have_value("hello")
    expect(files).to_have_text(["note.txt"])
    assert page.evaluate("window.sent().length") == 0
    page.evaluate("id => window.serverHas(id, 'hello')", request_id)
    expect(message).to_have_value("")
    expect(files).to_have_count(0)


def test_queued_text_and_file_survive_a_reload_before_the_answer(page):
    page.evaluate("window.queueWithFile()")
    # Its file is stored before it is sent, as for a message that waited.
    page.wait_for_function("""async () => (await new Promise(done => {
      const open = indexedDB.open('openprogram-composer', 1);
      open.onsuccess = () => {
        const get = open.result.transaction('attachments').objectStore('attachments').getAllKeys();
        get.onsuccess = () => { open.result.close(); done(get.result); };
      };
    })).length === 1""")
    page.evaluate("window.drain()")
    page.wait_for_function("window.sent().length === 1")
    request_id = page.evaluate("window.sent()[0].client_request_id")

    page.reload()
    page.wait_for_function("window.queue()[0]?.files.length === 1")
    assert page.evaluate("window.queue()") == [
        {"text": "queued", "id": request_id, "outcome": "unanswered", "parked": True, "files": ["queued.txt"]},
    ]
    assert page.evaluate("window.sent().length") == 0
    page.evaluate("id => window.serverHas(id, 'queued')", request_id)
    page.wait_for_function("window.queue().length === 0")
