// A command that cannot run says why and keeps the draft: `run` returns
// false, which the menu reports as "failed" and the box keeps its text.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader, STUBS } from "../../../_support/load.mjs";

const toasts = [];
installLoader({ stubs: {
  "@/lib/format-utils/toast": "export const showToast = (text, o) => globalThis.__toasts.push([text, o.tone]);",
  "@/lib/i18n": STUBS.i18n,
  "@/lib/interface-view/save": "export const setSimpleView = (on) => globalThis.__views.push(['simple', on]), setHidePersonal = (on) => globalThis.__views.push(['hide', on]);",
  "@/lib/interface-view/store": "export const interfaceView = () => ({ simple: true, hidePersonal: false });",
  "@/lib/chat/rewind/rewind-actions": "export const openRewindPicker = () => {};",
  "@/lib/nav/navigate": "export const navigate = () => {};",
} });
globalThis.__toasts = toasts;

const { SLASH_COMMANDS, taskPrompt } = await import("../../../../components/chat/composer/slash/slash-commands.ts");
const command = (name) => SLASH_COMMANDS.find((c) => c.name === name);

function run(name, rest, context = {}) {
  toasts.length = 0;
  const sent = [];
  const ok = command(name).run(rest, {
    sessionId: "s1", send: () => true, sendChat: (t) => { sent.push(t); return true; },
    newConversation() {}, ...context,
  });
  return { ok, sent, toasts: toasts.map(([, tone]) => tone) };
}

test("/skill without a name warns and keeps the draft", () => {
  assert.deepEqual(run("/skill", "  "), { ok: false, sent: [], toasts: ["warn"] });
  assert.deepEqual(run("/skill", " review ").sent, ["/skill review"]);
});

test("/simple-view and /hide-personal toggle, or set what is said, without a message", () => {
  const views = (globalThis.__views = []);
  for (const [name, rest] of [["/simple-view", ""], ["/simple-view", " On "], ["/hide-personal", ""], ["/hide-personal", "off"]]) {
    assert.deepEqual(run(name, rest).sent, []);
  }
  assert.deepEqual(views, [["simple", false], ["simple", true], ["hide", true], ["hide", false]]);
  assert.deepEqual(run("/hide-personal", "perhaps"), { ok: false, sent: [], toasts: ["warn"] });
  assert.equal(views.length, 4);
});

test("/task without a prompt warns and keeps the draft", () => {
  for (const rest of ["", "--async", "--clean --async alpha:", "label:  "]) {
    assert.deepEqual(run("/task", rest), { ok: false, sent: [], toasts: ["warn"] }, rest);
  }
  assert.deepEqual(run("/task", "--async alpha: write tests").sent, ["/task --async alpha: write tests"]);
  assert.deepEqual(run("/task", "write tests").sent, ["/task write tests"]);
});

test("taskPrompt reads flags, label and prompt as the server does", () => {
  assert.equal(taskPrompt("--clean --sync beta: do it"), "do it");
  assert.equal(taskPrompt("--async: go"), "go");
  assert.equal(taskPrompt("--asyncx"), "--asyncx");
  assert.equal(taskPrompt("just this"), "just this");
});

test("commands that need a conversation warn and keep the draft without one", () => {
  for (const name of ["/compact", "/branch", "/rewind"]) {
    assert.deepEqual(run(name, "", { sessionId: null }).ok, false, name);
    assert.deepEqual(toasts.map(([, tone]) => tone), ["warn"], name);
  }
});

test("/rewind with arguments warns and keeps the draft", () => {
  assert.deepEqual(run("/rewind", "3").ok, false);
});

test("/voice starts or ends the voice conversation and sends nothing", () => {
  let toggled = 0;
  assert.deepEqual(run("/voice", "", { toggleVoice: () => { toggled += 1; } }), { ok: true, sent: [], toasts: [] });
  assert.equal(toggled, 1);
});
