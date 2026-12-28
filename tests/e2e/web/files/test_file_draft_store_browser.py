from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import tempfile
from threading import Thread

import pytest


ROOT = Path(__file__).resolve().parents[4]
pytestmark = pytest.mark.browser


def _bundle_production_store(output: Path) -> None:
    entry = ROOT / "apps/web/lib/files/drafts/file-draft-store.ts"
    script = """
const esbuild = require("esbuild");
esbuild.buildSync({
  entryPoints: [process.argv[1]],
  bundle: true,
  format: "iife",
  globalName: "DraftStoreBundle",
  platform: "browser",
  target: "es2022",
  outfile: process.argv[2],
});
"""
    subprocess.run(
        ["node", "-e", script, str(entry), str(output)],
        cwd=ROOT,
        check=True,
    )


def test_drafts_of_the_earlier_text_editor_move_once_across_connections() -> None:
    from playwright.sync_api import sync_playwright

    with tempfile.TemporaryDirectory(prefix="openprogram-draft-browser-") as directory:
        bundle = Path(directory) / "file-draft-store.js"
        _bundle_production_store(bundle)
        with sync_playwright() as runtime:
            browser = runtime.chromium.launch(headless=True)
            class Handler(BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.end_headers()
                    self.wfile.write(b"<title>draft-store</title>")

                def log_message(self, format: str, *args: object) -> None:
                    return

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                context = browser.new_context()
                page = context.new_page()
                page.goto(f"http://127.0.0.1:{server.server_port}/")
                page.add_script_tag(path=str(bundle))
                page.evaluate(
                    """
                    () => new Promise((resolve, reject) => {
                      const request = indexedDB.open("openprogram-file-drafts", 1);
                      request.onupgradeneeded = () => {
                        request.result.createObjectStore("drafts", { keyPath: "key" });
                        request.result.createObjectStore("project_index", { keyPath: "projectId" });
                      };
                      request.onerror = reject;
                      request.onsuccess = () => {
                        const tx = request.result.transaction("drafts", "readwrite");
                        for (const path of ["a.txt", "dir/b.txt"]) tx.objectStore("drafts").put({
                          key: `p:${path}`, projectId: "p", path, draft: `typed ${path}`,
                          baselineContent: "disk", baselineMtime: 1, bytes: 1, updatedAt: 1,
                        });
                        tx.oncomplete = () => { request.result.close(); resolve(); };
                      };
                    })
                    """
                )
                other = context.new_page()
                other.goto(page.url)
                other.add_script_tag(path=str(bundle))
                read = """
                    async (path) => {
                      const store = new DraftStoreBundle.IndexedDbDocumentDraftStore();
                      const record = await store.get(`project:p:${path}`);
                      return record && [await record.latestDraft.text(), record.latestDraft.type, record.baselineRevision];
                    }
                """
                digest = hashlib.sha256(b"disk").hexdigest()
                for window, path in ((page, "a.txt"), (other, "dir/b.txt")):
                    assert window.evaluate(read, path) == [f"typed {path}", "text/plain;charset=utf-8", digest]
                page.evaluate("async () => new DraftStoreBundle.IndexedDbDocumentDraftStore().delete('project:p:a.txt')")
                other.reload()
                other.add_script_tag(path=str(bundle))
                assert other.evaluate(read, "a.txt") is None
            finally:
                browser.close()
                server.shutdown()
                thread.join()
