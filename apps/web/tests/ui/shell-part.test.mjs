/**
 * A shell part read ahead is drawn in the frame that opens it; opened before
 * its turn it shows its placeholder until read; mounted out of sight it waits
 * for its turn; a read that failed is tried again (components/shell-part.tsx).
 */
import assert from "node:assert/strict";
import { join, dirname } from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { build } from "esbuild";
import { parseHTML } from "linkedom";

import { scratchDir } from "../scratch-dir.mjs";

const web = dirname(fileURLToPath(new URL("../../package.json", import.meta.url)));
const dir = scratchDir(web, "shell-part");
await build({
  absWorkingDir: web, bundle: true, format: "esm", platform: "node", packages: "external", jsx: "automatic",
  tsconfig: join(web, "tsconfig.json"), outfile: join(dir, "part.mjs"),
  stdin: { contents: "export * from './components/shell-part';", resolveDir: web },
});
const { window } = parseHTML("<html><body></body></html>");
Object.assign(globalThis, { window, document: window.document, HTMLElement: window.HTMLElement, IS_REACT_ACT_ENVIRONMENT: true });
const { act, createElement } = await import("react");
const { createRoot } = await import("react-dom/client");
const { shellPart, shellParts } = await import(pathToFileURL(join(dir, "part.mjs")));

/** A part whose code arrives when the test says so. */
function controlled() {
  const reads = [];
  const Part = shellPart(() => new Promise((resolve, reject) => reads.push({ resolve, reject })),
    createElement("i", { "data-pending": "" }));
  const code = ({ label }) => createElement("b", null, label);
  return { Part, reads, arrive: () => reads.at(-1).resolve(code) };
}

async function mount(element) {
  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  const drawn = [];
  await act(async () => root.render(element));
  drawn.push(host.innerHTML);
  return { host, drawn, root, done: async () => { await act(async () => root.unmount()); host.remove(); } };
}

test("a part read ahead is drawn in the first frame, with no placeholder", async () => {
  const { Part, arrive } = controlled();
  const reading = Part.load();
  arrive();
  await reading;
  const view = await mount(createElement(Part, { label: "ready" }));
  try {
    assert.equal(view.drawn[0], "<b>ready</b>");
  } finally { await view.done(); }
});

test("opened before its turn, the placeholder stands in until the code arrives", async () => {
  const { Part, reads, arrive } = controlled();
  const view = await mount(createElement(Part, { label: "late" }));
  try {
    assert.equal(view.drawn[0], "<i data-pending=\"\"></i>");
    assert.equal(reads.length, 1, "read at once");
    await act(async () => { arrive(); await Part.load(); });
    assert.equal(view.host.innerHTML, "<b>late</b>");
  } finally { await view.done(); }
});

test("a part mounted out of sight waits for its turn, then is drawn", async () => {
  const { Part, reads, arrive } = controlled();
  const view = await mount(createElement(Part, { label: "hidden", active: false }));
  try {
    assert.equal(reads.length, 0, "not read for a part out of sight");
    assert.ok(shellParts().includes(Part.load), "read in its turn with the others");
    await act(async () => { const reading = Part.load(); arrive(); await reading; });
    assert.equal(view.host.innerHTML, "<b>hidden</b>");
  } finally { await view.done(); }
});

test("a read that failed is tried again; every caller shares one read", async () => {
  const { Part, reads, arrive } = controlled();
  const first = Part.load();
  assert.equal(Part.load(), first);
  reads[0].reject(Object.assign(new Error("gone"), { name: "ChunkLoadError" }));
  await assert.rejects(first, { name: "ChunkLoadError" });
  const second = Part.load();
  assert.notEqual(second, first);
  assert.equal(reads.length, 2);
  arrive();
  await second;
  const view = await mount(createElement(Part, { label: "again" }));
  try {
    assert.equal(view.drawn[0], "<b>again</b>");
  } finally { await view.done(); }
});
