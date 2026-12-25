// The line on a failed reply's card that says whether the conversation goes on
// by itself after a usage limit resets (docs/models/providers.html#after-a-usage-limit).
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader, STUBS } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@tanstack/react-query": [
      "export const useQuery = ({ queryKey }) => ({",
      "  data: globalThis.__view,",
      "  refetch: async () => { (globalThis.__read ??= []).push(queryKey); },",
      "});",
    ].join("\n"),
  },
  replace: {
    "/lib/net/fetch-client.ts": "export const jsonFetch = async (url, init) => { (globalThis.__sent ??= []).push([url, init && JSON.parse(init.body)]); return {}; };",
    "/lib/format-utils/toast.ts": "export const showToast = () => {};",
  },
});
installDom();

const { createElement: h, act } = await import("react");
const { LimitContinuation } = await import("../../../../components/chat/messages/bubbles/limit-continuation.tsx");
const { limitContinuationText } = await import("../../../../lib/models/limit-continuation.ts");
const { dateText } = await import("../../../../lib/i18n/format.ts");

const en = (text) => text;
const zh = (_en, text) => text;
const noon = new Date(2026, 9, 8, 12, 0).getTime() / 1000;
const view = (fields = {}) => ({
  reply_id: "r1", state: "waiting", resets_at: noon + 3600, continues_at: noon + 3600, count: 0, max_in_a_row: 3, ...fields,
});

const one = dateText(en, noon + 3600, "time");

test("a waiting continuation says when, and which one in a row it is", () => {
  assert.deepEqual(limitContinuationText(view(), en, noon),
    { line: `Continues automatically at ${one}`, action: "cancel", label: "Cancel" });
  assert.equal(limitContinuationText(view({ count: 1 }), en, noon).line, `Continues automatically at ${one} (2/3)`);
  assert.equal(limitContinuationText(view(), zh, noon).line, "13:00 自动继续");
  assert.equal(limitContinuationText(view(), en, noon + 7200).line, "Continuing automatically");
});

test("one that does not wait offers to continue, after the reset or now", () => {
  for (const state of ["cancelled", "off", "stopped", "expired", "failed"]) {
    const before = limitContinuationText(view({ state }), en, noon);
    assert.ok(before.line);
    assert.deepEqual([before.action, before.label], ["continue", "Continue after the reset"]);
    assert.equal(limitContinuationText(view({ state }), en, noon + 7200).label, "Continue now");
  }
});

test("Cancel is sent for this reply and the state read again; no continuation draws nothing", async () => {
  globalThis.__view = view({ continues_at: Date.now() / 1000 + 3600, resets_at: Date.now() / 1000 + 3600 });
  const shown = await render(h(LimitContinuation, { sessionId: "s1", replyId: "r1" }));
  await act(async () => {
    shown.container.querySelector("[data-limit-action]").click();
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  assert.deepEqual(globalThis.__sent, [["/api/sessions/s1/limit-continuation", { reply_id: "r1", action: "cancel" }]]);
  assert.deepEqual(globalThis.__read, [["limit-continuation", "s1", "r1"]]);
  await shown.unmount();

  globalThis.__view = null;
  const none = await render(h(LimitContinuation, { sessionId: "s1", replyId: "r1" }));
  assert.equal(none.container.textContent, "");
  await none.unmount();
});

test("a turn something else goes on with says who, without a button", () => {
  for (const [why, words] of [["helper", /agent that started it/], ["check_in", /next check-in/], ["one_shot", /command line/]]) {
    const shown = limitContinuationText(view({ state: "not_continued", why }), en, noon);
    assert.match(shown.line, words);
    assert.equal(shown.action, undefined);
  }
});
