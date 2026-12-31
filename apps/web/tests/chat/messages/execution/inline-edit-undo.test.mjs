// The undo of one file of a turn, at the diff of its last edit in a reply.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { installLoader } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": "const t = (key) => key; const text = (en) => en; const value = { t, text, locale: 'en' }; export const useTranslation = () => value; export const translateText = text;",
    "@/lib/clipboard": "export const copyText = async () => true;",
    "@/lib/format-utils/toast": "export const showToast = (message, options) => { (globalThis.__inlineRevertToasts ??= []).push({ message, ...options }); };",
  },
  replace: {
    "/lib/net/ws/ws-request.ts": [
      "export const REPLY_WAIT_MS = 120_000;",
      "export class MutationRegistryCapacityError extends Error {}",
      "export const idempotencyKeyFor = (scope, payload) => `${scope}:${JSON.stringify(payload)}`;",
      "export const wsMutationRequest = (_key, run) => run(new AbortController().signal);",
      "export const wsRequest = (action, payload, responseType, match, timeout = REPLY_WAIT_MS, options) =>",
      "  new Promise((resolve) => (globalThis.__inlineRevertWs ??= []).push({ action, payload, responseType, match, timeout, options, resolve }));",
      "export const wsFire = () => true;",
    ].join("\n"),
    "/components/ui/tooltip.tsx": "export const HoverTip = ({ children }) => children;",
  },
});
installDom({ pathname: "/chat" });

const { createElement: h } = await import("react");
const { InlineEditDiff } = await import("../../../../components/chat/messages/execution/inline-edit-diff.tsx");
const { useSessionStore } = await import("../../../../lib/session-store/index.ts");

const UNDO = "Undo this turn's changes to this file";
const RESTORE = "Restore this turn's changes to this file";
const edit = (id, path, extra = {}) => ({
  type: "tool", tool: "edit", tool_call_id: id, state: "done",
  input: JSON.stringify({ file_path: path, old_string: "a", new_string: "b" }), ...extra,
});
const blocks = [edit("c1", "/repo/src/a.ts"), edit("c2", "/repo/src/b.ts"), edit("c3", "/repo/src/a.ts"),
  edit("c4", "/repo/src/b.ts", { state: "waiting" }), edit("c5", "mesh://peer/src/c.ts")];
const files = [{ path: "/repo/src/a.ts", op: "modify", added: 1, removed: 1 }, { path: "/repo/src/b.ts", op: "create", added: 1, removed: 0 }];
const reply = (extra) => useSessionStore.setState({ rowsByView: { s1: { m1: {
  id: "m1", role: "assistant", content: "", status: "completed", blocks,
  turnFiles: { version: 1, files, file_count: 2, added: 2, removed: 1 }, ...extra,
} } }, messageOrder: { s1: ["m1"] } });

let views = [];
afterEach(async () => {
  for (const view of views) await view.unmount();
  views = [];
  globalThis.__inlineRevertWs = [];
  globalThis.__inlineRevertToasts = [];
});
const show = async (block) => {
  const view = await render(h(InlineEditDiff, { block, sessionId: "s1", assistantMsgId: "m1" }));
  views.push(view);
  return view;
};
const button = (view, label) => view.container.querySelector(`[aria-label="${label}"]`);

test("the undo of a file is offered once, at its last applied edit, when the turn is over", async () => {
  reply();
  const offered = [];
  for (const block of blocks) if (button(await show(block), UNDO)) offered.push(block.tool_call_id);
  assert.deepEqual(offered, ["c2", "c3"]);
  reply({ status: "streaming" });
  assert.equal(button(await show(blocks[2]), UNDO), null);
  reply({ reverted: true });
  const whole = await show(blocks[2]);
  assert.equal(button(whole, UNDO), null);
  assert.ok(whole.container.querySelector("[data-inline-undone]"));
});

test("it asks for that one file, shows it undone at every edit, and brings it back", async () => {
  reply();
  const [first, last] = [await show(blocks[0]), await show(blocks[2])];
  const press = async (label, data) => {
    await last.act(() => button(last, label).click());
    const asked = globalThis.__inlineRevertWs.at(-1);
    await last.act(async () => { asked.resolve({ session_id: "s1", msg_id: "m1", errors: [], ...data }); });
    return asked;
  };
  let asked = await press(UNDO, { status: "committed", reverted_paths: ["/repo/src/a.ts"] });
  assert.equal(asked.action, "revert_turn");
  assert.equal(asked.payload.path, "/repo/src/a.ts");
  assert.ok(first.container.querySelector("[data-inline-undone]"));
  asked = await press(RESTORE, { status: "committed", reapplied_paths: ["/repo/src/a.ts"] });
  assert.equal(asked.action, "reapply_turn");
  assert.equal(first.container.querySelector("[data-inline-undone]"), null);

  await press(UNDO, { status: "blocked", conflicts: ["/repo/src/a.ts"], errors: ["conflict"] });
  assert.match(globalThis.__inlineRevertToasts.at(-1).message, /changed afterwards/);
  assert.ok(button(last, UNDO), "what was not undone is not shown as undone");
});

test("a name from the project folder is not the file of the same name below it, and a file without history has no undo", async () => {
  const [below, own, unknown, observed] = [edit("d1", "docs/README.md"), edit("d2", "README.md"), edit("d3", "/repo/none.ts"), edit("d4", "/repo/seen.ts")];
  reply({ blocks: [own, below, unknown, observed], turnFiles: { version: 1, file_count: 3, added: 3, removed: 3, files: [
    { path: "/repo/docs/README.md", op: "modify", added: 1, removed: 1, reverted: true },
    { path: "/repo/README.md", op: "modify", added: 1, removed: 1 },
    { path: "/repo/seen.ts", op: "modify", added: 1, removed: 1, recoverability: "observed" },
  ] } });
  assert.ok(button(await show(own), UNDO));
  assert.ok(button(await show(below), RESTORE));
  assert.equal(button(await show(unknown), UNDO), null);
  assert.equal(button(await show(observed), UNDO), null);
});
