import assert from "node:assert/strict";
import test from "node:test";
import { createRequire } from "node:module";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";
import { act, createElement as h } from "react";
import { parseHTML } from "linkedom";

const require = createRequire(import.meta.url);
const webRoot = fileURLToPath(new URL("../../", import.meta.url));
const FAKES = {
  "@/lib/i18n": 'export const useTranslation=()=>({text:(en)=>en});',
  "@/lib/format-utils/toast": "export const showToast=(message)=>globalThis.toasts.push(message);",
  "@/components/ui/confirm-dialog": "export const chooseAction=async(question)=>{globalThis.questions.push(question);return globalThis.choice;};",
  "@/components/ui/button": 'import {createElement} from "react";export const Button=({variant,size,...props})=>createElement("button",props);',
};
const bundle = await build({
  stdin: { resolveDir: webRoot, loader: "tsx", contents: `
    export * from "./lib/files/uploads";
    export { useUploads } from "./lib/files/uploads-state";
    export * from "./components/files/tree/upload-status";
    export * from "./components/files/tree/file-tree-drop";` },
  bundle: true, write: false, format: "cjs", platform: "node", jsx: "automatic",
  plugins: [{ name: "fakes", setup(builder) {
    builder.onLoad({ filter: /\.css$/ }, () => ({ contents: "export default {};", loader: "js" }));
    builder.onResolve({ filter: /^react(?:-dom)?(?:\/.*)?$/ }, ({ path }) => ({ path: require.resolve(path), external: true }));
    builder.onResolve({ filter: /^@\// }, ({ path }) => (FAKES[path] ? { path, namespace: "fake" } : undefined));
    builder.onLoad({ filter: /.*/, namespace: "fake" }, ({ path }) => ({ contents: FAKES[path], loader: "js", resolveDir: webRoot }));
  } }],
});
const folder = mkdtempSync(join(tmpdir(), "op-uploads-"));
let api;
try {
  const output = join(folder, "module.cjs");
  writeFileSync(output, bundle.outputFiles[0].text);
  api = require(output);  // Before there is a window: no page is signed in here.
} finally { rmSync(folder, { recursive: true, force: true }); }
const { window } = parseHTML("<html><body></body></html>");
globalThis.window = window; globalThis.document = window.document;
globalThis.Event = window.Event; globalThis.CustomEvent = window.CustomEvent; globalThis.IS_REACT_ACT_ENVIRONMENT = true;
const { createRoot } = await import("react-dom/client");

const text = (en) => en;
const named = (path, size = 10) => ({ path, file: new File([new Uint8Array(size)], path.split("/").pop()) });

/** The worker: `there` are the names that are taken, `answer` decides a request that arrived. */
function worker({ there = [], answer = () => null, hold = false } = {}) {
  const sent = [];
  const requests = [];
  globalThis.toasts = []; globalThis.questions = []; globalThis.choice = "cancel";
  globalThis.fetch = async (url, init) => {
    assert.equal(url, "/api/files/upload/check");
    if (init.signal?.aborted) throw new DOMException("aborted", "AbortError");
    const { paths } = JSON.parse(init.body);
    return new Response(JSON.stringify({ taken: paths.filter((path) => there.includes(path)) }));
  };
  globalThis.XMLHttpRequest = class {
    upload = {};
    open(method, url) { this.url = new URL(url, "http://localhost"); }
    setRequestHeader() {}
    abort() { this.ended = true; this.onabort(); this.onloadend(); }
    finish() {
      if (this.ended) return;
      const path = this.url.searchParams.get("path");
      const refused = answer(path);
      if (refused === "broken") { this.onerror(); this.onloadend(); return; }
      this.status = refused?.status ?? 200;
      this.responseText = JSON.stringify(refused ?? { ok: true });
      if (!refused) sent.push(this.url.searchParams.get("replace") ? `${path} replaced` : path);
      this.onload(); this.onloadend();
    }
    send(file) {
      requests.push(this);
      this.upload.onprogress({ loaded: file.size / 2 });
      if (!hold) setTimeout(() => this.finish(), 0);
    }
  };
  api.useUploads.setState({ items: [] });
  return { sent, requests };
}

test("files and folders arrive under the folder, and the tree is told", async () => {
  const { sent } = worker();
  const changed = [];
  const listen = (event) => changed.push(event.detail.project_id);
  window.addEventListener("project-files-changed", listen);
  await api.uploadFiles("p1", "src", [named("a.txt"), named("deep/er/b.txt"), ...Array.from({ length: 9 }, (_, i) => named(`n${i}`))], text);
  window.removeEventListener("project-files-changed", listen);
  assert.equal(sent.length, 11);
  assert.ok(sent.includes("src/deep/er/b.txt"));
  assert.deepEqual([changed, questions, toasts], [["p1"], [], ["Added 11 files to src"]]);
  assert.deepEqual(api.useUploads.getState().items, [], "nothing is left to look at");
});

test("the names that are taken are asked about once, before anything is sent", async () => {
  const files = () => [named("a.txt"), named("a 2.txt"), named("d/b.tar.gz"), named("new.txt")];
  const there = ["a.txt", "d/b.tar.gz", "d/b.tar 2.gz"];

  let run = worker({ there });
  await api.uploadFiles("p1", "", files(), text);
  assert.equal(questions.length, 1);
  assert.match(questions[0].title, /2 files with these names/);
  assert.match(questions[0].description, /a\.txt, d\/b\.tar\.gz.*recoverable trash/);
  assert.deepEqual(run.sent.sort(), ["a 2.txt", "new.txt"]);
  assert.match(toasts.join("|"), /2 already existed and were left unchanged/);

  run = worker({ there });
  globalThis.choice = "alternate";
  await api.uploadFiles("p1", "", files(), text);
  assert.deepEqual(run.sent.sort(), ["a 2.txt", "a.txt replaced", "d/b.tar.gz replaced", "new.txt"]);

  run = worker({ there });
  globalThis.choice = "confirm";
  await api.uploadFiles("p1", "", files(), text);
  assert.deepEqual(run.sent.sort(), ["a 2.txt", "a 3.txt", "d/b.tar 3.gz", "new.txt"], "a free name is free in the drop as well");
});

test("cancel ends every request and says what arrived", async () => {
  const { sent, requests } = worker({ hold: true });
  const over = api.uploadFiles("p1", "", Array.from({ length: 9 }, (_, i) => named(`f${i}`)), text);
  while (requests.length < 4) await new Promise((resolve) => setTimeout(resolve, 1));
  requests[0].finish();
  while (requests.length < 5) await new Promise((resolve) => setTimeout(resolve, 1));
  api.cancelUpload(api.useUploads.getState().items[0].id);
  await over;
  assert.deepEqual([sent, requests.length], [["f0"], 5]);
  assert.deepEqual(toasts, ["Stopped. 1 of 9 files were added to the project root."]);
  assert.deepEqual(api.useUploads.getState().items, []);
});

test("a machine that does not answer ends the upload; the files that failed can be sent again", async () => {
  let down = true;
  const { sent, requests } = worker({ answer: (path) => (path === "bad" ? { status: 500, code: "IO_ERROR", error: "No space left on device" }
    : down && path !== "f0" ? { status: 502, code: "MACHINE_UNREACHABLE", error: "connection refused" } : null) });
  await api.uploadFiles("p1", "", [named("f0"), named("bad"), ...Array.from({ length: 20 }, (_, i) => named(`g${i}`))], text);
  assert.ok(requests.length < 10, "no request for each file of a machine that is gone");
  const [left] = api.useUploads.getState().items;
  assert.equal(left.phase, "failed");
  assert.equal(left.failed.length, 21);
  assert.equal(left.failed.find(({ path }) => path === "bad").reason, "No space left on device");
  assert.match(left.failed.find(({ path }) => path === "g19").reason, /does not answer: connection refused/);

  const host = document.createElement("div"); document.body.append(host); const root = createRoot(host);
  await act(async () => root.render(h(api.UploadStatus, { projectId: "p1" })));
  assert.match(host.querySelector('[role="alert"]').textContent, /21 files could not be added to the project root.*bad · No space left/);
  down = false;
  await act(async () => {
    host.querySelector("button").dispatchEvent(new Event("click", { bubbles: true }));
    while (sent.length < 21) await new Promise((resolve) => setTimeout(resolve, 5));
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
  assert.match(host.textContent, /1 file could not be added/);
  await act(async () => host.querySelectorAll("button")[1].dispatchEvent(new Event("click", { bubbles: true })));
  assert.equal(host.textContent, "");
  await act(async () => root.unmount());
});

test("the progress shows bytes and files, for the project of the tree only", async () => {
  const { requests } = worker({ hold: true });
  const host = document.createElement("div"); document.body.append(host); const root = createRoot(host);
  await act(async () => root.render(h(api.UploadStatus, { projectId: "p1" })));
  let over;
  await act(async () => {
    over = api.uploadFiles("p1", "src", [named("big.bin", 4 * 1024 * 1024)], text);
    void api.uploadFiles("other", "", [named("x")], text);
    while (requests.length < 2) await new Promise((resolve) => setTimeout(resolve, 1));
  });
  assert.equal(host.querySelectorAll('[role="status"]').length, 1);
  assert.match(host.textContent, /Adding a file to src.*2\.0 MB \/ 4\.0 MB/);
  assert.equal(host.querySelector('[role="progressbar"]').getAttribute("aria-valuenow"), "50");
  await act(async () => { requests.forEach((request) => request.finish()); await over; });
  assert.equal(host.textContent, "");
  await act(async () => root.unmount());
});

test("a dropped folder gives its files; what cannot be read is named", async () => {
  const file = (name, broken) => ({ name, isFile: true, isDirectory: false, file: (ok, no) => (broken ? no(new Error("gone")) : ok(new File(["x"], name))) });
  const dir = (name, children) => ({ name, isFile: false, isDirectory: true, createReader: () => { const left = [children, []]; return { readEntries: (ok) => ok(left.shift()) }; } });
  const root = dir("top", [file("a.txt"), dir("sub", [file("b.txt"), file("c.txt", true)]), dir("empty", [])]);
  const found = await api.collectDroppedFiles({ items: [{ kind: "file", webkitGetAsEntry: () => root }], files: [] });
  assert.deepEqual(found.files.map(({ path }) => path), ["top/a.txt", "top/sub/b.txt"]);
  assert.deepEqual(found.unreadable, ["top/sub/c.txt"]);
});
