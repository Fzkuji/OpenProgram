// A computer on a version without `changes_since` answers the first open's
// question with an unknown-action error: the page reads everything again at
// once and shows no error (the phone app talks to whatever version it paired).
import assert from "node:assert/strict";
import { test } from "node:test";
import { parseHTML } from "linkedom";

import { installLoader } from "../_support/load.mjs";

installLoader();

const { onMissedEverything } = await import("../../lib/net/ws/change-bus.ts");
const { socketOpened } = await import("../../lib/net/ws/missed-since-load.ts");
const { consumeCommandErrorFrame } = await import("../../lib/net/action-error.ts");

test("an unknown changes_since reads everything again without a toast", () => {
  const { window } = parseHTML("<!doctype html><html><body></body></html>");
  globalThis.window = window;
  globalThis.CustomEvent = window.CustomEvent;
  const toasts = [];
  window.addEventListener("op:toast", (event) => toasts.push(event.detail));
  let everything = 0;
  const off = onMissedEverything(() => { everything += 1; });
  const originalWarn = console.warn;
  console.warn = () => {};
  try {
    socketOpened(() => {});
    const handled = consumeCommandErrorFrame(
      { type: "action_error", data: { action: "changes_since", code: "unknown_action" } },
      (en) => en,
    );
    assert.equal(handled, true);
    assert.equal(everything, 1, "everything is read again at once, not after the wait");
    assert.deepEqual(toasts, []);
  } finally {
    console.warn = originalWarn;
    off();
  }
});
