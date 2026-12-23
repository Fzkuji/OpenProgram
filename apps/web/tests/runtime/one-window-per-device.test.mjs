// A device loads its own window: the phone none of the desktop's code, the
// desktop none of the phone's. esbuild follows the same static imports as the
// production build.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const WEB = fileURLToPath(new URL("../../", import.meta.url));

/** Every module the entry needs before it can be drawn. */
async function loadedBy(entry) {
  const { metafile: { inputs } } = await build({
    absWorkingDir: WEB, entryPoints: [entry], outdir: "never-written", write: false, metafile: true, bundle: true,
    splitting: true, format: "esm", platform: "browser", jsx: "automatic", tsconfig: "tsconfig.json", logLevel: "error",
    loader: { ".css": "empty", ".module.css": "local-css", ".woff2": "empty", ".svg": "empty", ".png": "empty" },
  });
  const found = new Set([entry]);
  for (const module of found) {
    for (const { path, kind } of inputs[module]?.imports ?? []) if (kind !== "dynamic-import" && inputs[path]) found.add(path);
  }
  return [...found];
}

test("the phone's window needs none of the desktop's parts, nor what its details open", async () => {
  const phone = await loadedBy("components/phone/phone-root.tsx");
  const desktopOnly = /^components\/(?:app-shell|command-palette\/|sidebar\/sidebar\.tsx|sidebar\/sessions\/sessions-list|center-tabs\/(?:canvas|files|review|browser\/web-tab-pane|strip\/center-tab-strip)|right-sidebar\/(?:right-sidebar|running\/running-panel)\.tsx|files\/tree\/file-tree\.tsx)/;
  assert.deepEqual(phone.filter((module) => desktopOnly.test(module)), []);
  assert.ok(phone.some((module) => module.includes("node_modules/framework7/")), "the graph is followed into libraries");
});

test("the desktop's window needs none of the phone app", async () => {
  const desktop = await loadedBy("components/app-shell.tsx");
  assert.deepEqual(desktop.filter((module) => /^components\/phone\/|node_modules\/framework7/.test(module)), []);
});

test("the layout names both windows only in imports it makes on demand", () => {
  const layout = readFileSync(`${WEB}app/(shell)/layout.tsx`, "utf8");
  assert.doesNotMatch(layout, /from "@\/components\/(?:app-shell|app-core|phone\/)/);
  assert.match(layout, /import\("@\/components\/app-shell"\)/);
  assert.match(layout, /import\("@\/components\/phone\/phone-root"\)/);
});
