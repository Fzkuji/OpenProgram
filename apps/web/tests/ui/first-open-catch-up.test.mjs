// A page's first socket reads again only what the Worker says changed since
// the page loaded; a socket that comes back after a drop reads everything.
import assert from "node:assert/strict";
import { test } from "node:test";

import { installLoader } from "../_support/load.mjs";

installLoader();

const { onChanged, onMissedEverything, onReconnected } = await import("../../lib/net/ws/change-bus.ts");
const { missedSinceLoad, socketClosed, socketOpened } = await import("../../lib/net/ws/missed-since-load.ts");

function listen() {
  const heard = { settings: [], conversation: [], everything: 0, opened: 0 };
  const offs = [
    onChanged("settings", (keys) => heard.settings.push(keys)),
    onChanged("conversation", (keys) => heard.conversation.push(keys)),
    onMissedEverything(() => { heard.everything += 1; }),
    onReconnected(() => { heard.opened += 1; }),
  ];
  heard.stop = () => offs.forEach((off) => off());
  return heard;
}

test("the first open asks what changed since load and reads only that; a later open reads everything", () => {
  const heard = listen();
  const sent = [];
  socketOpened((frame) => sent.push(frame));
  assert.equal(sent.length, 1);
  assert.equal(sent[0].action, "changes_since");
  assert.ok(sent[0].seconds > 0);
  assert.equal(heard.opened, 1, "requests left unanswered are asked again at once");
  assert.deepEqual(heard.settings, []);

  missedSinceLoad({ complete: true, changes: [{ topic: "conversation", keys: ["s1"] }] });
  assert.deepEqual(heard.conversation, [["s1"]]);
  assert.deepEqual(heard.settings, []);
  assert.equal(heard.everything, 0);
  missedSinceLoad({ complete: true, changes: [{ topic: "settings", keys: null }] });
  assert.deepEqual(heard.settings, [], "an answer nobody waits for is ignored");

  socketClosed();
  socketOpened((frame) => sent.push(frame));
  assert.equal(sent.length, 1, "a reconnect does not ask");
  assert.deepEqual(heard.settings, [null]);
  assert.deepEqual(heard.conversation, [["s1"], null]);
  assert.equal(heard.everything, 1);
  assert.equal(heard.opened, 2);
  heard.stop();
});
