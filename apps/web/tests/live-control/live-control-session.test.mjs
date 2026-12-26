/** The Live Control session in the page: starting, losing the Worker, the voice, and what the user is told. */
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({ replace: {
  "/lib/net/auth/owner-auth-bootstrap.ts": `
    export const waitForOwnerAuthBootstrap = () => globalThis.__signedIn ?? Promise.resolve();
    export const adoptOwnerAuthToken = async () => {};
    export const ownerAuthJustBootstrapped = () => false;`,
}, stubs: {
  "@/components/chat/composer": "export const Composer = () => null;",
  "@/lib/voice/recorder": `export class VoiceRecorder {
    constructor(callbacks) { if (globalThis.__microphone) globalThis.__microphone.unplug = callbacks.onEnded; }
    async start() {
      if (!globalThis.__microphone) throw new DOMException("no device", "NotFoundError");
      globalThis.__microphone.opened += 1;
      await globalThis.__microphone.opening;
    }
    stop() {} restart() {}
    cancel() { if (globalThis.__microphone) globalThis.__microphone.closed += 1; }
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
const { isLiveControlClosing, useLiveControlStore } = await import("../../lib/live-control/live-control-store.ts");
const { LiveControlStrip } = await import("../../components/chat/composer/live-control/live-control-strip.tsx");
const { LiveControlTalk } = await import("../../components/chat/composer/live-control/live-control-talk.tsx");
const { liveControlStepText, liveControlNoticeText, liveControlPauseText, liveControlPlaceholder, liveControlRefusal, liveVoiceErrorText } = await import("../../lib/live-control/live-control-text.ts");

/** What the strip writes out under itself, or "". */
const problem = (view) => view.container.querySelector('[role="alert"]')?.textContent ?? "";
const live = () => useLiveControlStore.getState();
const snapshot = (over = {}) => ({
  id: "lc_1", state: "idle", mode: "background", drive_consent: false, planner_model: "p/m", decider_model: "local",
  talk: [], conversation: "", job: null, ...over,
});
const job = (over = {}) => ({ id: "j1", status: "running", doing: "", conversation: "chat_1", ...over });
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
  useLiveControlStore.setState({ seenNotice: 0 });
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

test("an error of the session is written out, and is over when the session goes on", async () => {
  answer = serve();
  await live().start();
  await settle(() => Events.all.length === 1);
  const view = await render(createElement(LiveControlStrip));
  await view.act(() => Events.all[0].receive({ type: "snapshot", snapshot: snapshot({ state: "error", error: "The model refused." }) }));
  assert.match(problem(view), /^The model refused\.$/);
  await view.act(() => Events.all[0].receive({ type: "snapshot", snapshot: snapshot({ state: "thinking" }) }));
  assert.equal(problem(view), "");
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

test("each reason of the voice has its own sentence", () => {
  assert.match(liveVoiceErrorText("Requested device not found"), /microphone was disconnected/);
  assert.equal(liveVoiceErrorText("quota"), "quota");
});

test("a late reply does not undo what the session has said since", async () => {
  answer = serve();
  await live().start();
  await settle(() => Events.all.length === 1);
  let reply;
  answer = serve({ post: () => new Promise((resolve) => { reply = () => resolve([200, snapshot({ state: "idle" })]); }) });
  const pausing = live().pause();
  await settle(() => reply);
  Events.all[0].receive({ type: "snapshot", snapshot: snapshot({ state: "working" }) });
  reply();
  await pausing;
  assert.equal(live().snapshot.state, "working");
});

test("what paused it is said, with how to go on", async () => {
  answer = serve();
  await live().start();
  const view = await render(createElement(LiveControlStrip));
  for (const [by, said] of [["user", /You pressed Pause\. Press Resume or type/], ["voice_command", /You said stop\. Say or type/],
    ["escape", /You pressed Esc\. Press Resume or type/], [undefined, /^.*Paused\. Press Resume or type/]]) {
    await view.act(() => useLiveControlStore.setState({ snapshot: snapshot({ state: "paused", paused_by: by }) }));
    assert.match(view.container.textContent, said);
    assert.match(liveControlPauseText(by), said);
  }
  await view.unmount();
});

test("a step that was not sent is explained, and the explanation goes away by itself", async (t) => {
  answer = serve();
  await live().start();
  const view = await render(createElement(LiveControlStrip));
  t.mock.timers.enable({ apis: ["setTimeout"] });
  await view.act(() => useLiveControlStore.setState({ snapshot: snapshot({ notice: { code: "elevated", app: "Task Manager", at: 5 } }) }));
  assert.match(view.container.textContent, /Task Manager runs as administrator/);
  const receive = (over) => view.act(() => useLiveControlStore.setState({ snapshot: snapshot({ notice: { code: "elevated", app: "Task Manager", at: 5 }, ...over }) }));
  await receive({ notice: { code: "elevated", app: "Task Manager", at: 5 } });
  await view.act(() => t.mock.timers.tick(5000));
  await receive({ state: "working" });
  assert.match(view.container.textContent, /Task Manager/);
  await view.act(() => t.mock.timers.tick(3000));
  assert.equal(live().seenNotice, 5);
  assert.equal(problem(view), "", "a later snapshot neither prolongs it nor brings it back");
  await view.act(() => useLiveControlStore.setState({ snapshot: snapshot({ notice: { code: "covered", app: "", at: 6 } }) }));
  assert.match(view.container.textContent, /Drag it aside/);
  for (const code of ["elevated", "protected", "password", "covered", "held", "no_input_monitor", "not_allowed", "of-a-later-version"]) {
    assert.ok(liveControlNoticeText({ code, app: "X", at: 1 }).length > 10);
  }
  assert.match(liveControlNoticeText({ code: "hold_ended", app: "mouse, shift", at: 1 }), /^Released: the mouse button and Shift\. /);
  await view.unmount();
});

test("an instruction puts away the error of the one before, and one the session did not take is kept", async () => {
  answer = serve();
  await live().start();
  await settle(() => Events.all.length === 1);
  const view = await render(createElement(LiveControlStrip));
  await view.act(() => Events.all[0].receive({ type: "snapshot", snapshot: snapshot({ state: "error", error: "1006 abnormal closure" }) }));
  assert.match(problem(view), /1006/);
  let taken;
  answer = serve({ post: () => new Promise((resolve) => { taken = (accepted) => resolve([200, { accepted }]); }) });
  let sent;
  const send = () => view.act(async () => { taken = null; sent = live().sendUtterance("open the menu"); await settle(() => taken); });
  await send();
  assert.equal(problem(view), "", "the error of before is not shown while it is sent");
  await view.act(async () => { taken(true); assert.equal(await sent, true); });
  assert.equal(problem(view), "");
  await send();
  await view.act(async () => { taken(false); assert.equal(await sent, false); });
  assert.match(problem(view), /not taken/);
  await view.unmount();
});

test("what is typed into the floating window before the sign-in is done is for Live Control", async () => {
  const { default: Page } = await import("../../app/menu-overlay/live-composer/page.tsx");
  let signedIn;
  globalThis.__signedIn = new Promise((resolve) => { signedIn = resolve; });
  answer = serve();
  const view = await render(createElement(Page));
  try {
    await settle(() => live().active);
    const sent = live().sendUtterance("open the menu");
    assert.deepEqual([live().floatingSurface, live().starting, requests.length], [true, true, 0]);
    await view.act(async () => { signedIn(); assert.equal(await sent, true); });
  } finally {
    delete globalThis.__signedIn;
    await view.unmount();
    live().syncFloatingClosed();
  }
});

/** The microphone of this page, allowed by the system or not. */
async function withMicrophone(granted, run) {
  const media = globalThis.navigator.mediaDevices;
  Object.defineProperty(globalThis.navigator, "mediaDevices", { configurable: true, value: {
    enumerateDevices: async () => [{ kind: "audiooutput" }, ...(granted === "none there" ? [] : [{ kind: "audioinput" }])],
  } });
  window.openprogramDesktop.liveControl = { getHandoff: async () => ({ microphoneGranted: Boolean(granted) }) };
  globalThis.__microphone = { opened: 0, closed: 0 };
  try {
    await run(globalThis.__microphone);
  } finally {
    await live().stop();
    delete globalThis.__microphone;
    delete window.openprogramDesktop.liveControl;
    Object.defineProperty(globalThis.navigator, "mediaDevices", { configurable: true, value: media });
  }
}
const pause = () => new Promise((resolve) => setTimeout(resolve, 30));

test("it listens from the start where the microphone is allowed already, and asks for nothing where it is not", async () => {
  answer = serve();
  await withMicrophone(true, async (microphone) => {
    await live().start();
    await settle(() => live().micOn);
    assert.equal(microphone.opened, 1);
  });
  for (const state of [false, "none there"]) {
    await withMicrophone(state, async (microphone) => {
      await live().start();
      await pause();
      assert.equal(microphone.opened, 0);
      assert.equal(live().micOn, false);
      assert.equal(live().errorMsg, "");
    });
  }
});

test("a second press while the microphone opens opens no second one, and an end meanwhile closes it", async () => {
  answer = serve();
  await live().start();
  await withMicrophone(false, async (microphone) => {
    let open;
    microphone.opening = new Promise((resolve) => { open = resolve; });
    const first = live().toggleMic();
    await live().toggleMic();
    await settle(() => microphone.opened === 1);
    assert.equal(live().micConnecting, true);
    await live().stop();
    open();
    await first;
    assert.equal(microphone.opened, 1);
    assert.ok(microphone.closed > 0);
    assert.deepEqual([live().micOn, live().micConnecting], [false, false]);
  });
});

test("a microphone that is unplugged is not shown as listening", async () => {
  answer = serve();
  await live().start();
  await withMicrophone(false, async (microphone) => {
    await live().toggleMic();
    assert.equal(live().micOn, true);
    microphone.unplug();
    assert.equal(live().micOn, false);
    assert.match(live().errorMsg, /microphone was disconnected/);
  });
});

test("a live voice conversation goes on after the Worker restarted, and stays off when only its connection closed", async () => {
  const sockets = [];
  class Socket {
    readyState = 1;
    constructor() { sockets.push(this); queueMicrotask(() => this.onopen?.()); }
    send() {} close() {}
  }
  class Context {
    state = "running";
    audioWorklet = { addModule: async () => {} };
    createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
    async close() {}
  }
  class Worklet { port = {}; disconnect() {} }
  const prior = { WebSocket: globalThis.WebSocket, AudioContext: globalThis.AudioContext, AudioWorkletNode: globalThis.AudioWorkletNode };
  Object.assign(globalThis, { WebSocket: Socket, AudioContext: Context, AudioWorkletNode: Worklet });
  const voice = (id) => snapshot({ id, state: "listening", transport: "realtime", realtime_model: "openai/voice" });
  const restart = async (id) => {
    answer = serve({ status: REALTIME, get: () => [404, {}], start: () => [200, voice(id)] });
    Events.all.at(-1).onerror();
    await settle(() => live().snapshot?.id === id && live().errorMsg);
  };
  try {
    await withMicrophone(true, async () => {
      globalThis.navigator.mediaDevices.getUserMedia = async () => ({ getTracks: () => [], getAudioTracks: () => [] });
      answer = serve({ status: REALTIME, start: () => [200, voice("lc_1")] });
      await live().start();
      await settle(() => live().micOn && Events.all.length === 1);
      // The service's connection is lost for good: the same session is connected anew, with no press and no message.
      Events.all[0].receive({ type: "realtime.failed", snapshot: { ...voice("lc_1"), reconnectable: true },
        event: { type: "realtime.failed", session_id: "lc_1", data: {} } });
      await settle(() => live().micOn && sockets.length === 2);
      assert.deepEqual([live().errorMsg, live().snapshot.id], ["", "lc_1"]);
      assert.ok(!requests.some(([, path]) => path.endsWith("/stop")));
      Events.all[0].receive({ type: "snapshot", snapshot: { ...voice("lc_1"), state: "connecting" } });
      assert.equal(live().micOn, true, "the microphone stays on while the voice is connected again");
      sockets.at(-1).onclose();
      assert.equal(live().micOn, false);
      await restart("lc_2");
      await settle(() => live().micOn && Events.all.length === 2);
      sockets.at(-1).onclose();
      Events.all.at(-1).receive({ type: "snapshot", snapshot: voice("lc_2") });
      await restart("lc_3");
      await pause();
      assert.equal(live().micOn, false);
    });
  } finally {
    Object.assign(globalThis, prior);
  }
});

test("an instruction given while it starts goes out once the session is there", async () => {
  let created;
  answer = serve({ start: () => new Promise((resolve) => { created = () => resolve([200, snapshot()]); }) });
  const starting = live().start();
  await settle(() => created);
  const view = await render(createElement(LiveControlStrip));
  let sent;
  await view.act(() => { sent = live().sendUtterance("open the menu"); });
  assert.match(view.container.textContent, /Connecting… “open the menu” is sent then/);
  await view.act(async () => {
    created();
    assert.equal(await sent, true);
    await starting;
  });
  assert.deepEqual(requests.filter(([, path]) => path.endsWith("/utterance")).map(([, , body]) => body), [{ text: "open the menu" }]);
  assert.equal(live().sending, "");
  await view.unmount();
});

test("without a session an instruction starts one, and a start that fails again is explained", async () => {
  answer = serve({ start: () => [500, { error: "raw" }] });
  await live().start("chat_1");
  const view = await render(createElement(LiveControlStrip));
  assert.match(problem(view), /raw/);
  const send = () => view.act(async () => { reached = await live().sendUtterance("open the menu"); });
  let reached;
  await send();
  assert.equal(reached, false);
  assert.match(live().errorMsg, /raw/);
  answer = serve();
  await send();
  assert.equal(reached, true);
  assert.equal(starts().at(-1).origin_session_id, "chat_1");
  await view.unmount();
});

test("the window goes back before the server has answered the end, and an end it did not ask for is explained", async () => {
  const exits = [];
  const toasts = [];
  const heard = (event) => toasts.push(event.detail.message);
  window.addEventListener("op:toast", heard);
  window.openprogramDesktop.liveControl = { exitFloating: async (payload) => { exits.push(payload); return true; } };
  try {
    answer = serve();
    await live().start("chat_1", { inFloatingSurface: true });
    let stopped;
    answer = serve({ post: () => new Promise((resolve) => { stopped = () => resolve([200, {}]); }) });
    const ending = live().stop();
    assert.equal(exits.length, 1);
    assert.equal(exits[0].reason, undefined);
    assert.equal(isLiveControlClosing(live()), true, "what is typed now is not a message to the chat");
    await settle(() => stopped);
    stopped();
    await ending;

    answer = serve();
    await live().start("chat_1", { inFloatingSurface: true });
    await settle(() => Events.all.length > 0 && !Events.all.at(-1).closed);
    Events.all.at(-1).receive({ type: "session.stopped", snapshot: snapshot({ state: "stopped", error: "double_escape" }) });
    assert.equal(exits.at(-1).reason, "double_escape");
    assert.deepEqual(toasts, [], "the main window says it");
    live().syncFloatingClosed(exits.at(-1));
    assert.equal(isLiveControlClosing(live()), false);
    live().syncFloatingClosed({ reason: "stopped" });
    assert.deepEqual(toasts, ["Live Control ended: Esc was pressed twice."]);
  } finally {
    window.removeEventListener("op:toast", heard);
    delete window.openprogramDesktop.liveControl;
  }
});

test("a voice connection lost for good says so, in place of the service's own words", async () => {
  answer = serve();
  await live().start();
  await settle(() => Events.all.length === 1);
  const lost = snapshot({ state: "error", transport: "realtime", reconnectable: true, error: "1006 abnormal closure" });
  Events.all[0].receive({ type: "realtime.failed", snapshot: lost, event: { type: "realtime.failed", session_id: "lc_1", data: {} } });
  const view = await render(createElement(LiveControlStrip));
  assert.match(problem(view), /Press the microphone to connect again/);
  assert.doesNotMatch(view.container.textContent, /1006/);
  await view.unmount();
});

test("what was heard and answered stands in the bar, and a refused step is not shown as done", async () => {
  answer = serve();
  await live().start();
  await settle(() => Events.all.length === 1);
  const view = await render(createElement(LiveControlStrip));
  const receive = (over) => view.act(() => Events.all[0].receive({ type: "snapshot", snapshot: snapshot(over) }));
  const step = { id: 1, role: "step", text: "scroll down", ok: false };
  const asked = { id: 2, role: "user", text: "open WeChat" };
  await receive({ state: "working", talk: [step] });
  assert.match(view.container.textContent, /Not done: Scroll/);
  await view.act(() => useLiveControlStore.setState({ micOn: true }));
  await receive({ state: "listening", talk: [step, asked] });
  assert.match(view.container.textContent, /“open WeChat” · Listening…/);
  await receive({ state: "listening", talk: [step, asked, { id: 3, role: "assistant", text: "I cannot do that." }] });
  assert.match(view.container.textContent, /“open WeChat” · I cannot do that\./);
  await receive({ state: "connecting" });
  assert.match(view.container.textContent, /Connecting the voice/);
  await view.act(() => useLiveControlStore.setState({ micOn: false }));
  await view.unmount();
  assert.match(liveControlRefusal("not_finished"), /before it was done/);
  assert.notEqual(liveControlNoticeText({ code: "busy", app: "", at: 1 }), liveControlNoticeText({ code: "covered", app: "", at: 1 }));
});

test("while the floating bar listens it shows the conversation, and one line for what is being done", async () => {
  answer = serve();
  await live().start(undefined, { inFloatingSurface: true });
  await settle(() => Events.all.length === 1);
  const view = await render(createElement(LiveControlTalk));
  const receive = (over) => view.act(() => Events.all[0].receive({ type: "snapshot", snapshot: snapshot(over) }));
  const talk = () => view.container.querySelector("[data-live-control-talk]");
  const lines = () => [...talk().querySelectorAll("[data-role]")].map((line) => [line.dataset.role, line.textContent]);
  const doing = () => talk().querySelector("[data-live-control-doing]").textContent;
  assert.equal(talk().hasAttribute("data-shown"), false, "without the microphone the input box stays");
  await view.act(() => useLiveControlStore.setState({ micOn: true, floatingRevealed: true }));
  assert.equal(talk().hasAttribute("data-shown"), true);
  assert.match(talk().textContent, /Say what you want done/);
  const said = [{ id: 1, role: "user", text: "Save it" }, { id: 2, role: "assistant", text: "One moment" }];
  await receive({ state: "listening", talk: [...said, { id: 3, role: "step", text: "click #12", ok: true, count: 3, label: "Save" }] });
  assert.deepEqual(lines(), [["user", "Save it"], ["assistant", "One moment"]]);
  assert.equal(doing(), "Click “Save” · 3 steps");
  await receive({ state: "listening", talk: said, job: job({ status: "queued" }) });
  assert.match(doing(), /^Starting/);
  await view.act(() => useLiveControlStore.setState({ micOn: false }));
  assert.equal(talk().hasAttribute("data-shown"), false);
  assert.deepEqual(lines().length, 2, "it keeps its lines while it fades");
  await view.unmount();
});

test("a step is told in plain words", () => {
  for (const [command, words, over] of [
    ["click 5 5", "Click"], ['type "hi there"', "Type “hi there”"], ["press cmd+l", /^Press (the Windows key|The Windows key|Command)\+L$/],
    ['open "Notes"', "Open Notes"], ['page open "https://example.com/a?b=1"', "Open example.com"], ["page press return", "Press Return"],
    ["page click e3", "Click “Send”", { label: "Send" }], ["anything else", "Operate the screen"],
  ]) {
    const got = liveControlStepText({ command, ok: true, ...over });
    if (words instanceof RegExp) assert.match(got, words); else assert.equal(got, words);
  }
});

test("the bar names the model only where another one than the picked does the task", async () => {
  answer = serve();
  await live().start();
  const view = await render(createElement(LiveControlStrip));
  for (const [stand_in, said] of [["", false], ["Other", true]]) {
    await view.act(() => useLiveControlStore.setState({ snapshot: snapshot({ job: job({ stand_in }) }) }));
    assert.equal(view.container.textContent.includes("Using Other"), said);
  }
  await view.unmount();
});

test("the line says how the task stands and opens its conversation; a finished one goes away by itself, one that is not stays", async (t) => {
  const opened = [];
  window.openprogramDesktop.liveControl = { openSession: async (id) => { opened.push(id); return true; } };
  answer = serve();
  await live().start("chat_1");
  await settle(() => Events.all.length === 1);
  const view = await render(createElement(LiveControlStrip));
  try {
    t.mock.timers.enable({ apis: ["setTimeout"] });
    const show = (over, talk = []) => view.act(() => Events.all[0].receive({ type: "snapshot", snapshot: snapshot({ talk, job: job(over) }) }));
    const line = () => [...view.container.querySelectorAll("button[data-tip]")].find((node) => /Open the conversation/.test(node.dataset.tip))?.textContent;
    for (const [over, said] of [[{ status: "queued" }, /^Starting/], [{ doing: 'click "New"' }, /^Click “New”$/],
      [{ doing: 'bash "ls"' }, /^Working on it/]]) {
      await show(over);
      assert.match(line(), said);
    }
    await view.act(() => [...view.container.querySelectorAll("button")].find((node) => node.textContent === line()).click());
    assert.deepEqual(opened, ["chat_1"]);
    await show({ status: "done" });
    assert.equal(line(), "Answered");
    await view.act(() => t.mock.timers.tick(5000));
    assert.equal(line(), undefined);
    await show({ id: "j2", status: "failed" });
    await view.act(() => t.mock.timers.tick(60000));
    assert.equal(line(), "Not finished");
    await show({ id: "j2", status: "failed" }, [{ id: 9, role: "user", text: "Thanks" }]);
    assert.equal(line(), undefined, "until the user goes on");
  } finally {
    t.mock.timers.reset();
    await view.unmount();
    delete window.openprogramDesktop.liveControl;
  }
});

test("an open New chat becomes the conversation that is made for what is said in it", async () => {
  const { useCenterTabs, isDraftSession } = await import("../../lib/tabs/center-tabs-store.ts");
  const { useSessionStore } = await import("../../lib/session-store/index.ts");
  const draft = useCenterTabs.getState().openDraftSessionTab();
  useSessionStore.setState({ currentSessionId: null, activeChatKey: draft });
  useSessionStore.getState().setPendingProject(draft, "p_1");
  answer = serve();
  await live().start();
  await settle(() => Events.all.length === 1);
  assert.deepEqual([starts()[0].draft_id, starts()[0].project_id, starts()[0].origin_session_id], [draft, "p_1", undefined]);
  Events.all[0].receive({ type: "snapshot", snapshot: snapshot() });
  assert.equal(isDraftSession(draft), true, "silence makes no chat");
  Events.all[0].receive({ type: "snapshot", snapshot: snapshot({ conversation: draft }) });
  assert.equal(isDraftSession(draft), false);
  assert.equal(useSessionStore.getState().currentSessionId, draft);
  answer = serve({ get: () => [404, {}], start: () => [200, snapshot({ id: "lc_2" })] });
  Events.all[0].onerror();
  await settle(() => live().snapshot?.id === "lc_2");
  assert.deepEqual([starts()[1].draft_id, starts()[1].origin_session_id], [undefined, draft], "a new session goes on in it");
});

test("a New chat whose conversation is made after the bar has closed becomes it once it is listed", async () => {
  const { useCenterTabs, isDraftSession } = await import("../../lib/tabs/center-tabs-store.ts");
  const { useSessionStore } = await import("../../lib/session-store/index.ts");
  const { handleSessionUpdated } = await import("../../lib/net/ws/frames/session-list.ts");
  const draft = useCenterTabs.getState().openDraftSessionTab();
  const untouched = useCenterTabs.getState().openDraftSessionTab();
  useSessionStore.setState({ currentSessionId: null, activeChatKey: draft });
  answer = serve();
  await live().start();
  await live().stop();
  assert.equal(isDraftSession(draft), true);
  handleSessionUpdated({ id: draft, title: "Open notes" });
  handleSessionUpdated({ id: untouched, title: "Other" });
  assert.deepEqual([isDraftSession(draft), isDraftSession(untouched)], [false, true]);
});

test("a private New chat is started as one", async () => {
  const { useCenterTabs } = await import("../../lib/tabs/center-tabs-store.ts");
  const { useSessionStore } = await import("../../lib/session-store/index.ts");
  const { setPrivateChat } = await import("../../lib/chat/private-chats.ts");
  const draft = useCenterTabs.getState().openDraftSessionTab();
  useSessionStore.setState({ currentSessionId: null, activeChatKey: draft });
  answer = serve();
  await live().start();
  await live().stop();
  setPrivateChat(draft, true);
  await live().start();
  setPrivateChat(draft, false);
  assert.deepEqual(starts().map((body) => body.private), [undefined, true]);
});

test("the question or the reason a task ended with is written out", async () => {
  answer = serve();
  await live().start("chat_1");
  await settle(() => Events.all.length === 1);
  const view = await render(createElement(LiveControlStrip));
  try {
    const show = (over) => view.act(() => Events.all[0].receive({ type: "snapshot", snapshot: snapshot({ job: job(over) }) }));
    for (const [over, said] of [[{ status: "asking", text: "Which account?" }, "Which account?"],
      [{ status: "failed", text: "No model that reads pictures" }, "Not finished: No model that reads pictures"]]) {
      await show(over);
      assert.equal(problem(view), said);
    }
  } finally {
    await view.unmount();
  }
});

test("the input box says whether the microphone is on", () => {
  assert.match(liveControlPlaceholder({ paused: false, micOn: true }), /^Speak or type/);
  assert.match(liveControlPlaceholder({ paused: false, micOn: false }), /click the mic to speak/);
  assert.match(liveControlPlaceholder({ paused: true, micOn: true }), /^Paused/);
});
