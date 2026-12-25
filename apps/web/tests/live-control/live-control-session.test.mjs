/** The Live Control session in the page: starting, losing the Worker, the question about a program, and notices. */
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({ stubs: {
  "@/lib/voice/recorder": `export class VoiceRecorder {
    async start() { throw new DOMException("no device", "NotFoundError"); }
    stop() {} cancel() {} restart() {}
  }`,
} });
installDom({ pathname: "/chat" });
const native = [];
window.openprogramDesktop = { platform: "win32", nativeControl: (data) => native.push(data), nativeActionCue() {} };

class Events {
  constructor(url) { this.url = url; Events.all.push(this); }
  close() { this.closed = true; }
  receive(payload) { this.onmessage({ data: JSON.stringify(payload) }); }
}
Events.all = [];
globalThis.EventSource = Events;

const requests = [];
let answer;
globalThis.fetch = async (url, init = {}) => {
  const path = String(url).replace("http://localhost", "");
  requests.push([init.method ?? "GET", path, init.body ? JSON.parse(init.body) : null]);
  const [status, body] = await answer(path, init);
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
};

const { createElement } = await import("react");
const { useLiveControlStore } = await import("../../lib/live-control/live-control-store.ts");
const { LiveControlDecision } = await import("../../components/chat/composer/live-control/live-control-decision.tsx");
const { LiveControlStrip } = await import("../../components/chat/composer/live-control/live-control-strip.tsx");
const { liveControlNoticeText, liveControlQuestion, liveVoiceErrorText } = await import("../../lib/live-control/live-control-text.ts");

const live = () => useLiveControlStore.getState();
const snapshot = (over = {}) => ({
  id: "lc_1", state: "idle", mode: "background", drive_consent: false, planner_model: "p/m", decider_model: "local",
  task: "", steps: [], pending_confirmations: [], ...over,
});
const serve = (over = {}) => async (path, init) => {
  if (path === "/api/live-control/status") return [200, over.status ?? { available: true, active: null }];
  if (path === "/api/live-control/sessions") return over.start ? over.start() : [200, snapshot()];
  if (init.method === "POST") return over.post?.(path) ?? [200, snapshot()];
  return over.get?.(path) ?? [200, snapshot()];
};
const settle = async (until) => {
  for (let i = 0; i < 400 && !until(); i += 1) await new Promise((resolve) => setTimeout(resolve, 10));
  assert.ok(until(), "timed out");
};

afterEach(async () => {
  answer = serve();
  await live().stop();
  useLiveControlStore.setState({ seenNotice: 0, plannerModels: [] });
  requests.length = 0;
  native.length = 0;
  Events.all.length = 0;
});

test("a session starts in the mode of Settings, for the conversation it was opened in", async () => {
  answer = serve();
  await live().start("chat_1");
  const [, , body] = requests.find(([method, path]) => method === "POST" && path === "/api/live-control/sessions");
  assert.equal("mode" in body, false);
  assert.equal(body.origin_session_id, "chat_1");
  await settle(() => Events.all.length === 1);
  Events.all[0].receive({ type: "overlay.control", event: { type: "overlay.control", session_id: "lc_1",
    data: { control: { session_id: "lc_1", window_id: 0, active: true, border: true } } } });
  assert.equal(native.at(-1).border, true);
  Events.all[0].receive({ type: "mode.needs_drive", event: { type: "mode.needs_drive", session_id: "lc_1", data: { command: "click 1 1" } } });
  assert.equal(live().needsDrive.command, "click 1 1");
  Events.all[0].receive({ type: "x", event: { type: "mode.needs_drive_dismissed", session_id: "lc_1" } });
  assert.equal(live().needsDrive, null);
});

test("ending it while it starts leaves no session on the computer", async () => {
  let created;
  answer = serve({ start: () => new Promise((resolve) => { created = () => resolve([200, snapshot({ id: "lc_late" })]); }) });
  const starting = live().start();
  await settle(() => created);
  await live().stop();
  created();
  await starting;
  assert.ok(requests.some(([method, path]) => method === "POST" && path === "/api/live-control/sessions/lc_late/stop"));
  assert.equal(live().active, false);
  assert.equal(live().snapshot, null);
});

test("what keeps it from starting is said in the reader's terms", async () => {
  answer = serve({ status: { available: false, code: "screen_held", reason: "raw" } });
  await live().start();
  assert.match(live().errorMsg, /screen is locked/);
  await live().stop();
  answer = serve({ start: () => [409, { error: "raw", code: "no_model" }] });
  await live().start();
  assert.match(live().errorMsg, /model that reads pictures/);
  await live().stop();
  answer = async () => [404, { error: "Live Control is not enabled.", reason_code: "live_control_not_enabled" }];
  await live().start();
  assert.match(live().errorMsg, /Applications/);
});

test("without a microphone it goes on with typed instructions", async () => {
  answer = serve();
  await live().start();
  await live().toggleMic();
  assert.match(live().errorMsg, /No microphone was found/);
  assert.equal(live().micOn, false);
  assert.equal(live().snapshot.id, "lc_1");
  assert.equal(await live().sendUtterance("open the menu"), true);
});

test("a Worker that restarted gets a new session, and the lost task is named", async () => {
  answer = serve();
  await live().start("chat_1");
  await settle(() => Events.all.length === 1);
  answer = serve({ get: () => [404, { error: "Unknown Live Control session." }], start: () => [200, snapshot({ id: "lc_2" })] });
  Events.all[0].onerror();
  await settle(() => live().snapshot?.id === "lc_2" && live().errorMsg);
  assert.match(live().errorMsg, /Worker restarted/);
  assert.equal(requests.filter(([method, path]) => method === "POST" && path === "/api/live-control/sessions").at(-1)[2].origin_session_id, "chat_1");
  assert.ok(native.some((data) => data.session_id === "lc_1" && data.active === false), "the old border comes down");
});

const REALTIME = { available: true, active: null, voice_model: { transport: "realtime", resolved: "openai/voice" } };
const refusing = (rest = {}) => async (path, init) => {
  if (path === "/api/live-control/sessions" && JSON.parse(init.body).transport === "realtime") {
    return [502, { error: "no route to host", code: "realtime_connect_failed" }];
  }
  return serve({ status: REALTIME, ...rest })(path, init);
};
const starts = () => requests.filter(([method, path]) => method === "POST" && path === "/api/live-control/sessions").map(([, , body]) => body);

test("without the live voice connection it starts all the same, and says what became of the voice", async () => {
  answer = refusing();
  await live().start("chat_1");
  assert.deepEqual(starts().map((body) => body.transport), ["realtime", "cascaded"]);
  assert.equal(live().snapshot.id, "lc_1");
  assert.match(live().errorMsg, /no route to host.*transcribed/);
});

test("a voice connection that fails later leaves a session that still takes instructions", async () => {
  answer = serve();
  await live().start("chat_1");
  const media = globalThis.navigator.mediaDevices;
  Object.defineProperty(globalThis.navigator, "mediaDevices", { configurable: true, value: {
    getUserMedia: async () => ({ getTracks: () => [] }) } });
  try {
    answer = refusing({ start: () => [200, snapshot({ id: "lc_after" })] });
    await live().toggleMic();
  } finally {
    Object.defineProperty(globalThis.navigator, "mediaDevices", { configurable: true, value: media });
  }
  const [, voice, after] = starts();
  assert.equal(voice.continues, "lc_1");
  assert.equal(voice.origin_session_id, "chat_1", "the permission rules of the conversation go on");
  assert.deepEqual([after.transport, after.mode, after.continues], ["cascaded", "background", "lc_1"]);
  assert.equal(live().snapshot.id, "lc_after");
  assert.equal(await live().sendUtterance("open the menu"), true);
  assert.equal(requests.at(-1)[1], "/api/live-control/sessions/lc_after/utterance");
});

test("a Worker that does not answer is named until it is back", async () => {
  answer = serve();
  await live().start();
  await settle(() => Events.all.length === 1);
  answer = async () => { throw new TypeError("Failed to fetch"); };
  Events.all[0].onerror();
  await settle(() => /does not answer/.test(live().errorMsg));
  await settle(() => Events.all.length === 2);
  Events.all[1].receive({ type: "snapshot", snapshot: snapshot() });
  assert.equal(live().errorMsg, "");
});

test("an error of the session can be closed, and the next one shows again", async () => {
  answer = serve();
  await live().start();
  await settle(() => Events.all.length === 1);
  const view = await render(createElement(LiveControlDecision));
  const failed = () => view.act(() => Events.all[0].receive({ type: "snapshot", snapshot: snapshot({ state: "error", error: "The model refused." }) }));
  await failed();
  assert.match(view.container.textContent, /The model refused/);
  await view.act(() => live().clearError());
  assert.equal(live().seenError, "The model refused.");
  await failed();
  assert.equal(live().seenError, "The model refused.", "the same error stays closed");
  await view.act(() => Events.all[0].receive({ type: "snapshot", snapshot: snapshot({ state: "thinking" }) }));
  assert.equal(live().seenError, "");
  await view.unmount();
});

test("the mouse and keyboard that were handed over can be taken back", async () => {
  answer = serve();
  await live().start();
  const view = await render(createElement(LiveControlStrip));
  const button = () => [...view.container.querySelectorAll("button")].find((node) => node.textContent === "Take back mouse");
  assert.equal(button(), undefined);
  await view.act(() => useLiveControlStore.setState({ snapshot: snapshot({ mode: "drive", drive_consent: true }) }));
  await view.act(async () => { button().click(); await new Promise((resolve) => setTimeout(resolve, 20)); });
  assert.deepEqual(requests.at(-1), ["POST", "/api/live-control/sessions/lc_1/mode", { mode: "background", drive_consent: false }]);
  assert.equal(button(), undefined);
  await view.unmount();
});

test("each reason for a question has its own sentence", () => {
  const texts = ["button", "keys", "clipboard", "drag", "held", "risk"].map((code) => liveControlQuestion({ code, detail: "alt+f4", reason: "raw" }));
  assert.equal(new Set(texts).size, 6);
  assert.ok(texts.every((text) => text !== "raw"));
  assert.equal(liveControlQuestion({ reason: "of another version" }), "of another version");
  assert.match(liveVoiceErrorText("Requested device not found"), /microphone was disconnected/);
  assert.equal(liveVoiceErrorText("quota"), "quota");
});

test("a program is asked about by name, once or always", async () => {
  answer = serve();
  await live().start();
  const view = await render(createElement(LiveControlDecision));
  const ask = (id, over = {}) => snapshot({ state: "confirming", pending_confirmations: [{
    id, command: "open", reason: "Let Live Control operate Notepad?", kind: "program", app: "Notepad", can_always: true,
    deadline_at: Date.now() / 1000 + 60, timeout_s: 60, ...over,
  }] });
  const button = (label) => [...view.container.querySelectorAll("button")].find((node) => node.textContent === label);
  await view.act(() => useLiveControlStore.setState({ snapshot: ask("c1") }));
  assert.match(view.container.textContent, /Let Live Control operate Notepad\?/);
  answer = serve({ post: () => [200, { ok: true, approved: true }] });
  await view.act(async () => { button("Always allow").click(); await new Promise((resolve) => setTimeout(resolve, 20)); });
  assert.deepEqual(requests.at(-1), ["POST", "/api/live-control/sessions/lc_1/confirm/c1", { approved: true, always: true }]);
  await view.act(() => useLiveControlStore.setState({ snapshot: ask("c2", { can_always: false }) }));
  assert.equal(button("Always allow"), undefined);
  await view.act(async () => { button("Allow").click(); await new Promise((resolve) => setTimeout(resolve, 20)); });
  assert.deepEqual(requests.at(-1)[2], { approved: true });
  await view.unmount();
});

test("a step that was not sent is explained until it is dismissed", async () => {
  answer = serve();
  await live().start();
  const view = await render(createElement(LiveControlDecision));
  await view.act(() => useLiveControlStore.setState({ snapshot: snapshot({ notice: { code: "elevated", app: "Task Manager", at: 5 } }) }));
  assert.match(view.container.textContent, /Task Manager runs as administrator/);
  await view.act(() => live().closeNotice());
  assert.equal(live().seenNotice, 5);
  await view.act(() => useLiveControlStore.setState({ snapshot: snapshot({ notice: { code: "covered", app: "", at: 6 } }) }));
  assert.match(view.container.textContent, /Drag it aside/);
  for (const code of ["elevated", "protected", "password", "covered", "held", "no_input_monitor", "not_allowed", "own_page", "of-a-later-version"]) {
    assert.ok(liveControlNoticeText({ code, app: "X", at: 1 }).length > 10);
  }
  assert.match(liveControlNoticeText({ code: "hold_ended", app: "mouse, shift", at: 1 }), /^Released: the mouse button and Shift\. /);
  await view.unmount();
});
