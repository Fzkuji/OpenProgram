// What the next request carries is drawn in the graph alone, and working it out
// keeps a long conversation's computer busy: it is asked for while the graph shows.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom } from "../../_support/dom.mjs";

installLoader();
installDom({ pathname: "/chat" });
const { refreshHistoryContextRange } = await import("../../../lib/runtime-bridge/dag/index.ts");

test("the context range is read only while the graph is on screen", () => {
  const asked = [];
  globalThis.fetch = async (url) => { asked.push(String(url)); return { ok: false }; };
  refreshHistoryContextRange("s1");
  const panel = document.createElement("div");
  panel.id = "historyPanel";
  panel.setAttribute("aria-hidden", "true");
  document.body.appendChild(panel);
  refreshHistoryContextRange("s1");
  refreshHistoryContextRange("s1", { changed: true });
  assert.deepEqual(asked, []);
  panel.removeAttribute("aria-hidden");
  refreshHistoryContextRange("s1");
  assert.deepEqual(asked, ["/api/sessions/s1/context-range"]);
});
