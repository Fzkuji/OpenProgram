// Rules of the transcript model, checked against the source. No scan has an
// allowlist: code that breaks a rule fails the test. The server's rules live in
// tests/unit/webui/transcript/test_transcript_contracts.py.
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const WEB = fileURLToPath(new URL("../../../", import.meta.url));

/** The sources below a directory, as paths with "/" on every system. */
function sources(directory) {
  return readdirSync(join(WEB, directory), { withFileTypes: true }).flatMap((entry) => {
    const path = `${directory}/${entry.name}`;
    if (entry.isDirectory()) return sources(path);
    return /\.tsx?$/.test(entry.name) ? [path] : [];
  });
}

const STATUS = "(?:running|streaming|pending|cancelling|queued|paused|cancelled|interrupted|completed|errored)";
const STATUS_LIST = new RegExp(`[\\[(]\\s*['"]${STATUS}['"]\\s*,[^\\])]*['"]${STATUS}['"][^\\])]*[\\])]`, "g");
const STATUS_CHAIN = new RegExp(`status\\w*\\s*===\\s*['"]${STATUS}['"]\\s*\\|\\|\\s*[\\w.?!]*[sS]tatus\\w*\\s*===\\s*['"]${STATUS}['"]`, "g");

/** Other vocabularies that share some words with a row's status. */
const NOT_ROW_STATUS = new Set([
  "lib/chat/transcript/model/row-status.ts", // the table itself
  "components/chat/messages/execution/gui-tool-view.ts", // a GUI run's execution status
  "lib/chat/transcript/model/call-state.ts", // the words for the state of a tool call
]);

test("no transcript row status list lives outside the status table", () => {
  const found = ["components/chat", "lib/chat", "lib/session-store", "lib/runtime-bridge/session"]
    .flatMap(sources)
    .filter((path) => !NOT_ROW_STATUS.has(path))
    .flatMap((path) => {
      const source = readFileSync(join(WEB, path), "utf8");
      return [...source.matchAll(STATUS_LIST), ...source.matchAll(STATUS_CHAIN)].map((match) => `${path}: ${match[0]}`);
    });
  assert.deepEqual(found, []);
});

test("no message component pairs children to blocks by taking the next one", () => {
  const found = sources("components/chat/messages")
    .filter((path) => /\.shift\(\)|Fifo\b/.test(readFileSync(join(WEB, path), "utf8")));
  assert.deepEqual(found, []);
});

const ROW_CODE = ["components", "lib"];
const TYPED_ROW_CODE = ["components/chat", "lib/chat", "lib/session-store", "lib/runtime-bridge/session"];
/** Source text without comments, so a rule reads code only. */
const code = (path) => readFileSync(join(WEB, path), "utf8").replace(/\/\*[\s\S]*?\*\//g, "").replace(/(^|[^:])\/\/.*$/gm, "$1");
const matches = (directories, pattern, skip = new Set()) => directories.flatMap(sources)
  .filter((path) => !skip.has(path))
  .flatMap((path) => [...code(path).matchAll(pattern)].map((match) => `${path}: ${match[0]}`));

test("only the store, fed by the reducer, writes rows", () => {
  const writes = /\b(?:rowsByView|messageOrder)\s*:|\b(?:rowsByView|messageOrder)\[[^\]]*\]\s*=[^=]/g;
  assert.deepEqual(matches(ROW_CODE, writes, new Set(["lib/session-store/index.ts"])), []);
  const unfed = ROW_CODE.flatMap(sources).filter((path) => {
    const source = code(path);
    return /\.writeView\(/.test(source) && !/from "@\/lib\/chat\/transcript\/model\/apply-transcript-update"/.test(source);
  });
  assert.deepEqual(unfed, [], "writeView takes only what apply-transcript-update returned");
});

test("no client code builds a reply id from another id", () => {
  // The suffix alone or after a value; a longer word that ends so (`invalid_plugin_reply`) is no id.
  const built = /[`"'}]_reply[`"']|_user_reply/g;
  assert.deepEqual(['id + "_reply"', "`${id}_reply`", 'id.endsWith("_reply")', '"invalid_plugin_reply"'].map((line) => line.match(built)?.length ?? 0), [1, 1, 1, 0]);
  assert.deepEqual(matches(ROW_CODE, built), []);
});

test("nothing in the web client asks for a whole conversation again", () => {
  assert.deepEqual(matches(ROW_CODE, /session_reload/g), []);
});

test("no row's type is decided from its display, function or content", () => {
  const decisions = /\b(?:msg|row|message|m|r|card|held|reply|child|prev|next|last|first)\??\.(?:display|function)\s*[!=]==?|\b(?:msg|row|message|m|r)\??\.content\??\.(?:startsWith|match|includes)\(/g;
  assert.deepEqual(matches(TYPED_ROW_CODE, decisions), []);
});

test("rows are folded only in the transcript package", () => {
  // Passing a server field on as itself (`attachCards: msg.attachCards`) folds nothing.
  const folds = /\b(attachCards|runtimeChildren|steeringReplyId|continuedBy|continues|coveredBy)\s*:(?!\s*\w+\??\.\1\b)/g;
  // A live call also names the call it `continues`, which is no row.
  const transcript = (path) => path.startsWith("lib/chat/transcript/") || path.startsWith("lib/live-control/")
    || path === "lib/session-store/types.ts";
  const found = ROW_CODE.flatMap(sources).filter((path) => !transcript(path))
    .flatMap((path) => [...code(path).matchAll(folds)].map((match) => `${path}: ${match[0]}`));
  assert.deepEqual(found, []);
});
