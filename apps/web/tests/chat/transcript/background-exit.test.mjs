import { test } from "node:test";
import assert from "node:assert/strict";
import { join, dirname } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { build } from "esbuild";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { readBackgroundExit } from "../../../lib/chat/transcript/background-exit.ts";
import { presentTool } from "../../../components/chat/messages/execution/tool-presentation.ts";
import { scratchDir } from "../../scratch-dir.mjs";

// The notice as runtime/conversation/process_notices.py ``notice_text`` writes it.
const FOOT = "Act on this if it matters for the user's request; otherwise reply briefly.";
const notice = (...lines) => ["A command you left running in the background has ended.", ...lines, FOOT].join("\n");
const OK = notice("session_id: p1", "command: npm test", "status: exited with code 0 after 48 s", "Last output:", "212 passing\n");

test("a command that exited gives its command, code, time and last output", () => {
  assert.deepEqual(readBackgroundExit(OK),
    { command: "npm test", exitCode: 0, seconds: 48, output: "212 passing\n", failed: false });
});

test("a command over several lines, a failing code and a cut output", () => {
  const exit = readBackgroundExit(notice("session_id: p2", "command: pytest -q\n  tests/unit",
    "status: exited with code 1 after 72 s", "Last output:", "…" + "x".repeat(2000)));
  assert.equal(exit.command, "pytest -q\n  tests/unit");
  assert.equal(exit.exitCode, 1);
  assert.equal(exit.failed, true);
  assert.equal(exit.output, "…" + "x".repeat(2000));
});

test("a supervisor failure that printed nothing", () => {
  assert.deepEqual(readBackgroundExit(notice("session_id: p3", "command: make build",
    "status: failed in its supervisor after 5 s", "It printed nothing.")),
    { command: "make build", exitCode: null, seconds: 5, output: "", failed: true });
});

test("any other text is not a background command's end", () => {
  assert.equal(readBackgroundExit("hello"), null);
  assert.equal(readBackgroundExit("A command you left running in the background has ended.\nno fields"), null);
});

test("the step reads as the command having ended", () => {
  const view = presentTool("background_exit", JSON.stringify({ command: "npm test\n--watch" }), (en) => en);
  assert.equal(view.title, "Ended");
  assert.equal(view.target, "npm test");
  assert.equal(view.tone, "shell");
});

// The component, with the store holding the notice and the strip as markers.
const web = dirname(fileURLToPath(new URL("../../../package.json", import.meta.url)));
const out = join(scratchDir(web, "background-exit"), "step.mjs");
await build({
  absWorkingDir: web, entryPoints: ["components/chat/messages/execution/background-exit-step.tsx"],
  external: ["react"], bundle: true, platform: "node", format: "esm", packages: "external", jsx: "automatic", outfile: out,
  plugins: [{ name: "stubs", setup(b) {
    b.onResolve({ filter: /session-store|i18n|execution-strip/ }, (a) => ({ path: a.path, namespace: "stub" }));
    b.onLoad({ filter: /.*/, namespace: "stub" }, (a) => ({ resolveDir: web, contents:
      a.path.includes("session-store")
        ? "export const selectRow = (view, id) => () => globalThis.bgRows?.[id]; export const useSessionStore = (selector) => selector({});"
        : a.path.includes("i18n")
          ? "export const useTranslation = () => ({ text: (en) => en });"
          : "import { createElement } from 'react';"
            + "export const ExecutionStrip = ({ label, children }) => createElement('div', { 'data-label': label.label, 'data-failed': label.failed }, children);"
            + "export const FunctionStep = ({ block }) => createElement('pre', { 'data-tool': block.tool, 'data-error': String(block.state === 'failed'), 'data-input': block.input }, block.result);",
    }));
  } }],
});
const { BackgroundExitStep } = await import(pathToFileURL(out).href);
const draw = (rows, reply) => { globalThis.bgRows = rows; return renderToStaticMarkup(createElement(BackgroundExitStep, { reply, viewKey: "s", sessionId: "s" })); };

test("a reply to a background command's end opens with that end as a function call", () => {
  const html = draw({ n_user: { id: "n_user", role: "user", source: "process_exit", content: OK } }, { id: "r", calledBy: "n_user" });
  assert.match(html, /data-label="Background command ended: npm test"/);
  assert.match(html, /data-failed="0"/);
  assert.match(html, /data-tool="background_exit"/);
  assert.match(html, /data-error="false"/);
  assert.match(html, />Exited with code 0 after 48 s\n\n212 passing\n</);
});

test("a failing command counts as a failed call", () => {
  const failing = notice("session_id: p4", "command: npm run build", "status: exited with code 2 after 9 s", "It printed nothing.");
  const html = draw({ n_user: { id: "n_user", role: "user", source: "process_exit", content: failing } }, { id: "r", calledBy: "n_user" });
  assert.match(html, /data-failed="1"/);
  assert.match(html, /data-error="true"/);
  assert.match(html, />Exited with code 2 after 9 s</);
});

test("a reply to anything else draws nothing extra", () => {
  assert.equal(draw({ u: { id: "u", role: "user", content: OK } }, { id: "r", calledBy: "u" }), "");
  assert.equal(draw({}, { id: "r", calledBy: "missing" }), "");
});

test("commands that ended during one turn fold under one header", () => {
  const second = notice("session_id: p5", "command: npm run build", "status: exited with code 2 after 9 s", "It printed nothing.");
  const content = [OK, second].join("\n\n");
  const html = draw({ n: { id: "n", role: "user", source: "process_exit", content } }, { id: "r", calledBy: "n" });
  assert.match(html, /data-label="2 background commands ended"/);
  assert.match(html, /data-failed="1"/);
  assert.equal(html.match(/data-tool="background_exit"/g).length, 2);
  assert.match(html, />Exited with code 0 after 48 s\n\n212 passing\n?</);
});
