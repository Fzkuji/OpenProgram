/**
 * The Live Control row in the composer's options menu: offered when the
 * built-in `live_control` application is enabled on a supported host,
 * toggles in-chat Live Control directly inside the existing Composer
 * (no separate floating window), and reflects active state live.
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { installLoader } from "../_support/load.mjs";
import { installDom, render, setRect } from "../_support/dom.mjs";

installLoader({
  stubs: {
    "@/lib/voice/recorder": "export class VoiceRecorder { constructor() { throw new Error('No microphone should be opened'); } }",
    "../../top-bar": "export const AgentBadge = () => null; export const AgentConfigBadge = () => null; export const HarnessBadge = () => null; export const PermissionBadge = () => null;",
    "../../badges/context-badge": "export const ContextBadge = () => null;",
    "./menu-pieces": `
      import { createElement } from "react";
      export const ToolChip = () => null;
      export const PlusMenuRow = ({ active, label, trailing, onSelect }) =>
        createElement("button", { "data-row": label, "data-active": String(active), onClick: onSelect }, label, trailing);`,
    "./knowledge-menu": "export const KnowledgeMenu = () => null;",
    "@/components/ui/dropdown-menu": `
      import { createElement } from "react";
      const Pass = ({ children }) => createElement("div", null, children);
      export const DropdownMenu = Pass, DropdownMenuContent = Pass, DropdownMenuTrigger = Pass;
      export const DropdownMenuSeparator = () => null;`,
  },
});
installDom({
  storage: {
    application_list: "[]",
    application_builtin_list: JSON.stringify([{ id: "live_control", enabled: true, loaded: true, entries: [] }]),
  },
});

const { createElement, createRef } = await import("react");

const bridge = { platform: "darwin" };
window.openprogramDesktop = bridge;
globalThis.fetch = async () => new Promise(() => {});

const { useLiveControlStore } = await import("../../lib/live-control/live-control-store.ts");
const { LiveControlDecision } = await import("../../components/chat/composer/live-control/live-control-decision.tsx");
const { ControlsCluster } = await import("../../components/chat/composer/controls/controls-cluster.tsx");

const cluster = (plusMenuOpen) => createElement(ControlsCluster, {
  bound: null, plusMenuOpen, setPlusMenuOpen() {}, onPickImages() {},
  pendingImagesCount: 0, pendingDocsCount: 0,
  webSearchEnabled: false, toggleWebSearch() {},
  fastEnabled: false, fastSupported: false, fastHint: "", toggleFast() {},
  unattended: false, toggleUnattended() {},
  sandboxEnabled: false, sandboxAvailable: false, sandboxReason: null, toggleSandbox() {},
  chatAgent: {}, chatModel: undefined, noEnabledModels: false,
  thinking: "", thinkingOptions: [], setThinking() {},
  thinkingMenuOpen: false, setThinkingMenuOpen() {}, thinkingTriggerRef: createRef(),
});
const row = (view) => view.container.querySelector('[data-row="Live Control"]');

test("the row toggles in-chat Live Control, carries no shortcut, and tracks store state", async () => {
  const toggles = [];
  const origToggle = useLiveControlStore.getState().toggle;
  useLiveControlStore.setState({
    active: false,
    toggle: async (sid) => {
      toggles.push(sid ?? null);
      useLiveControlStore.setState((s) => ({ active: !s.active }));
    },
  });
  try {
    const view = await render(cluster(true));
    assert.equal(row(view).getAttribute("data-active"), "false");
    assert.equal(row(view).textContent, "Live Control");
    await view.act(() => row(view).click());
    assert.equal(toggles.length, 1);
    assert.equal(row(view).getAttribute("data-active"), "true");
    await view.act(() => { useLiveControlStore.setState({ active: false }); });
    assert.equal(row(view).getAttribute("data-active"), "false");
    await view.unmount();
  } finally {
    useLiveControlStore.setState({ active: false, toggle: origToggle });
  }
});

test("the row is absent on unsupported platforms when server support is not reported", async () => {
  window.openprogramDesktop = { platform: "win32" };
  const view = await render(cluster(true));
  assert.equal(row(view), null);
  await view.unmount();
  window.openprogramDesktop = bridge;
});

test("the in-chat confirmation sends only the chosen decision for the displayed request", async () => {
  const prior = useLiveControlStore.getState();
  const originalFetch = globalThis.fetch;
  const sent = [];
  globalThis.fetch = async (url, init) => {
    sent.push([url, init.method, JSON.parse(init.body)]);
    return Response.json({ ok: true, approved: JSON.parse(init.body).approved });
  };
  try {
    for (const [label, approved] of [["Cancel", false], ["Allow", true]]) {
      const id = "request/" + label;
      useLiveControlStore.setState({
        active: true,
        snapshot: { id: "live/test", pending_confirmations: [{
          id, command: "submit", reason: "Review action", deadline_at: Date.now() / 1000 + 20, timeout_s: 20,
        }] },
      });
      const view = await render(createElement(LiveControlDecision));
      try {
        const button = [...view.container.querySelectorAll("button")].find(b => b.textContent === label);
        assert.ok(button);
        assert.deepEqual(sent, []);
        await view.act(() => button.click());
        assert.deepEqual(sent, [[
          "/api/live-control/sessions/live%2Ftest/confirm/" + encodeURIComponent(id), "POST", { approved },
        ]]);
        // POST resolves before the SSE snapshot and does not contain one.
        await view.act(() => button.click());
        assert.equal(sent.length, 1, "the accepted confirmation cannot be submitted a second time");
        assert.deepEqual(useLiveControlStore.getState().snapshot.pending_confirmations, []);
        assert.equal(view.container.querySelector("[data-live-control-decision]"), null);
        sent.length = 0;
      } finally {
        await view.unmount();
      }
    }
  } finally {
    globalThis.fetch = originalFetch;
    useLiveControlStore.setState(prior, true);
  }
});

test("a closing decision stays visible but inert and late replies cannot replace a new session", async () => {
  const previous = useLiveControlStore.getState();
  const originalFetch = globalThis.fetch;
  const requests = [];
  globalThis.fetch = (url) => new Promise(resolve => requests.push({ url, resolve }));
  const snapshot = id => ({
    id, state: "confirming",
    pending_confirmations: [{
      id: "same", command: id, reason: "Review " + id, deadline_at: Date.now() / 1000 + 20, timeout_s: 20,
    }],
  });
  let view;
  // A drawer stays mounted while it closes only where elements can be animated.
  window.HTMLElement.prototype.animate = () => Object.assign(new window.EventTarget(), { cancel() {} });
  try {
    useLiveControlStore.setState({ active: true, snapshot: snapshot("first") });
    view = await render(createElement(LiveControlDecision));
    const drawer = view.container.querySelector('[data-slot="motion-drawer"]');
    const animations = [];
    for (const element of [drawer, drawer.firstElementChild]) {
      setRect(element, { height: 80 });
      element.animate = () => {
        const animation = new window.EventTarget();
        animation.cancel = () => animation.dispatchEvent(new Event("cancel"));
        animations.push(animation);
        return animation;
      };
    }
    const allow = [...drawer.querySelectorAll("button")].find(b => b.textContent === "Allow");
    await view.act(() => allow.click());
    assert.equal(requests.length, 1);
    assert.equal(requests[0].url, "/api/live-control/sessions/first/confirm/same");
    await view.act(() => useLiveControlStore.setState({ active: false }));
    assert.equal(drawer.dataset.state, "closed");
    assert.match(drawer.textContent, /Review first/);
    await view.act(() => allow.click());
    assert.equal(requests.length, 1, "even a programmatic click during exit cannot submit another decision");
    assert.ok(drawer.querySelector("[data-live-control-decision][inert]"));
    const second = snapshot("second");
    await view.act(() => useLiveControlStore.setState({ active: true, snapshot: second }));
    await view.act(() => {
      animations[0].dispatchEvent(new Event("finish"));
      requests[0].resolve(Response.json({ ok: true, approved: true }));
    });
    assert.equal(useLiveControlStore.getState().snapshot, second);
    assert.equal(drawer.dataset.state, "open");
    assert.equal(drawer.querySelector("[inert]"), null);
    assert.match(drawer.textContent, /Review second/);
    await view.act(() => [...drawer.querySelectorAll("button")].find(b => b.textContent === "Cancel").click());
    assert.equal(requests[1].url, "/api/live-control/sessions/second/confirm/same");
    await view.act(() => useLiveControlStore.setState({ snapshot: null }));
    await view.act(() => requests[1].resolve(Response.json({ error: "late" }, { status: 409 })));
    assert.equal(useLiveControlStore.getState().confirmNotice, null);
    await view.act(() => animations.at(-2).dispatchEvent(new Event("finish")));
    assert.equal(view.container.querySelector("[data-live-control-decision]"), null);
  } finally {
    await view?.unmount();
    delete window.HTMLElement.prototype.animate;
    globalThis.fetch = originalFetch;
    useLiveControlStore.setState(previous, true);
  }
});

for (const [surface, approve] of [["chat", "Allow"], ["HUD", "Confirm"]]) {
  test(surface + " confirmation POST and SSE agree across retries, replay and a replaced session", async (t) => {
    const hud = surface === "HUD";
    const Hud = hud && (await import("../../app/menu-overlay/live-control/page.tsx")).default;
    const prior = useLiveControlStore.getState();
    const originalFetch = globalThis.fetch;
    const originalSource = Object.getOwnPropertyDescriptor(globalThis, "EventSource");
    const streams = [];
    const posts = [];
    const actionRequests = [];
    const prompt = id => ({
      id, command: "submit", reason: "Review " + id, deadline_at: Date.now() / 1000 + 20, timeout_s: 20,
    });
    const snapshot = (id, ...requests) => ({
      id, state: requests.length ? "confirming" : "working",
      mode: "background", task: "", steps: [], spoken: "", pending_confirmations: requests.map(prompt),
    });
    let current = snapshot("one");
    globalThis.EventSource = class {
      constructor(url) { this.url = url; streams.push(this); }
      send(snap, event) { this.onmessage({ data: JSON.stringify({ type: event?.type ?? "snapshot", snapshot: snap, event }) }); }
      close() { this.closed = true; }
    };
    globalThis.fetch = async (url, init) => {
      if (url === "/api/live-control/status") return Response.json({ available: true, active: current });
      if (url.endsWith("/model") || url.endsWith("/mode") || url.endsWith("/pause")) {
        return new Promise(resolve => actionRequests.push({ url, resolve }));
      }
      return new Promise(resolve => posts.push({ url, approved: JSON.parse(init.body).approved, resolve }));
    };
    let view;
    const state = () => useLiveControlStore.getState();
    const button = label => [...view.container.querySelectorAll("button")].find(b => b.textContent === label);
    try {
      if (!hud) await state().start();
      view = await render(createElement(hud ? Hud : LiveControlDecision));
      const first = streams[0];
      assert.equal(first.url, "/api/live-control/sessions/one/events");
      let stopping;
      if (hud) {
        current = { ...current, state: "working" };
        await view.act(() => first.send(current));
        const stop = view.container.querySelector('button[aria-label="Stop current run"]');
        assert.ok(stop);
        await view.act(() => stop.click());
        stopping = actionRequests.shift();
        assert.equal(stopping.url, "/api/live-control/sessions/one/pause");
      }
      const emptyBeforeRequest = current;
      let update;
      await view.act(() => {
        if (hud) button("Guide").click();
        else update = state().setPlannerModel("test/early");
      });
      assert.equal(actionRequests.length, 1);
      assert.equal(actionRequests[0].url, "/api/live-control/sessions/one/" + (hud ? "mode" : "model"));
      current = snapshot("one", "a");
      await view.act(() => first.send(current));
      assert.match(view.container.textContent, /Review a/);
      await view.act(async () => {
        actionRequests[0].resolve(Response.json(emptyBeforeRequest));
        await update;
      });
      assert.match(view.container.textContent, /Review a/, "an older empty action response cannot dismiss a newer SSE prompt");
      if (stopping) {
        await view.act(() => stopping.resolve(Response.json({ ...emptyBeforeRequest, state: "paused" })));
        assert.match(view.container.textContent, /Review a/, "an old stop response cannot hide a new confirmation");
      }
      assert.equal(button(approve)?.disabled, false);
      await view.act(() => first.send(current));
      assert.match(view.container.textContent, /Review a/, "the active prompt was not retired by the old response");
      assert.equal(button(approve)?.disabled, false);

      await view.act(() => {
        if (hud) button("Guide").click();
        else update = state().setPlannerModel("test/current");
      });
      assert.equal(actionRequests.length, 2);
      await view.act(async () => {
        actionRequests[1].resolve(Response.json({ ...current, mode: "dry-run", planner_model: "test/current" }));
        await update;
      });
      if (hud) assert.equal(button("Guide").getAttribute("data-state"), "on");
      else assert.equal(state().snapshot.planner_model, "test/current");
      assert.match(view.container.textContent, /Review a/);
      const allow = button(approve);
      const cancel = button("Cancel");
      await view.act(() => { allow.click(); cancel.click(); });
      assert.equal(posts.length, 1, "only one answer may be in flight");
      assert.equal(allow.disabled, true);
      await view.act(() => posts[0].resolve(Response.json({ error: "Click again" }, { status: 403 })));
      assert.match(view.container.textContent, /Click again/);
      assert.equal(button(approve).disabled, false);

      await view.act(() => button(approve).click());
      await view.act(() => posts[1].resolve(Response.json({ ok: true, approved: false })));
      assert.ok(button("Cancel"), "a mismatched receipt is not success");
      await view.act(() => button("Cancel").click());
      assert.equal(posts[2].approved, false);
      await view.act(() => posts[2].resolve(Response.json({ ok: true, approved: false })));
      assert.ok(button(approve) === undefined);
      await view.act(() => first.send(current));
      assert.ok(button(approve) === undefined, "an earlier snapshot cannot reopen a confirmed prompt");
      await view.act(() => first.send(snapshot("one", "a", "b")));
      assert.match(view.container.textContent, /Review b/);
      await view.act(() => first.send(current));
      assert.match(view.container.textContent, /Review b/, "an old snapshot cannot hide the next request");
      await view.act(() => first.send(snapshot("one"), {
        type: "confirmation.resolved", session_id: "one", data: { id: "a", approved: false },
      }));
      assert.match(view.container.textContent, /Review b/, "an old resolution does not dismiss the next request");
      if (!hud) assert.equal(state().snapshot.state, "confirming");
      await view.act(() => first.send(snapshot("different", "z")));
      assert.match(view.container.textContent, /Review b/);
      await view.act(() => button(approve).click());
      assert.equal(posts[3].url, "/api/live-control/sessions/one/confirm/b");
      await view.act(() => first.send(snapshot("one", "c")));
      await view.act(() => button(approve).click());
      assert.equal(posts[4].url, "/api/live-control/sessions/one/confirm/c");
      await view.act(() => posts[3].resolve(Response.json({ ok: true, approved: true })));
      assert.match(view.container.textContent, /Review c/);
      assert.equal(button(approve).disabled, true, "a late receipt cannot release another submission");

      current = snapshot("two", "a");
      if (hud) {
        await view.unmount();
        view = await render(createElement(Hud));
      } else {
        await view.act(() => state().start());
      }
      assert.ok(first.closed);
      await view.act(() => first.send(snapshot("one", "old")));
      await view.act(() => posts[4].resolve(Response.json({ error: "late" }, { status: 403 })));
      assert.match(view.container.textContent, /Review a/);
      assert.doesNotMatch(view.container.textContent, /late/);
      if (!hud) {
        assert.equal(state().snapshot.id, "two");
        assert.equal(state().confirmNotice, null);
      }
      await view.act(() => button("Cancel").click());
      assert.equal(posts[5].url, "/api/live-control/sessions/two/confirm/a");
      await view.act(() => posts[5].resolve(Response.json({ ok: true, approved: false })));
      assert.ok(button(approve) === undefined);
      const last = streams.at(-1);
      const expired = snapshot("two", "expired");
      expired.pending_confirmations[0].deadline_at = Date.now() / 1000 - 1;
      await view.act(() => last.send(expired));
      assert.ok(button(approve) === undefined);
      const physical = snapshot("two", "physical");
      await view.act(() => last.send(physical));
      for (const [code, message] of [
        ["physical_input_required", /click to confirm with your mouse/],
        ["physical_check_unavailable", /Grant Accessibility permission|cannot detect the mouse and keyboard/],
      ]) {
        await view.act(() => button(approve).click());
        await view.act(() => posts.at(-1).resolve(Response.json({ code, error: "rejected" }, { status: 403 })));
        assert.match(view.container.textContent, message);
        assert.equal(button(approve).disabled, false);
      }
      await view.act(() => button(approve).click());
      await view.act(() => posts.at(-1).resolve(Response.json({
        code: "confirmation_in_progress", error: "Approval is already in progress.",
      }, { status: 409 })));
      assert.match(view.container.textContent, /Approval is already in progress/);
      assert.equal(button("Cancel").disabled, false, "a refusal can still revoke an in-flight approval");

      const modelPending = !hud && state().setPlannerModel("test/model");
      await view.act(() => button("Cancel").click());
      await view.act(() => posts.at(-1).resolve(Response.json({ error: "Unknown or expired confirmation." }, { status: 404 })));
      assert.ok(button(approve) === undefined, "another client may already have answered");
      await view.act(() => last.send(physical));
      assert.ok(button(approve) === undefined);
      if (modelPending) {
        await view.act(async () => {
          actionRequests[2].resolve(Response.json(physical));
          await modelPending;
        });
        assert.ok(button(approve) === undefined, "another HTTP response must not reopen a retired confirmation");
      }

      t.mock.timers.enable({ apis: ["Date", "setTimeout"], now: 2_000_000_000_000 });
      const short = snapshot("two", "short");
      short.pending_confirmations[0].deadline_at = Date.now() / 1000 + 1;
      await view.act(() => last.send(short));
      assert.ok(button(approve));
      await view.act(() => t.mock.timers.tick(999));
      assert.ok(button(approve), "the prompt remains actionable until its absolute deadline");
      const beforeExpiry = posts.length;
      const expiredButton = button(approve);
      await view.act(() => {
        t.mock.timers.tick(1);
        expiredButton.click();
      });
      assert.equal(posts.length, beforeExpiry, "the deadline wins over a racing click");
      assert.ok(button(approve) === undefined, "no SSE event is required to hide an expired prompt");
      await view.act(() => last.send(short));
      assert.ok(button(approve) === undefined);
      const paused = snapshot("two", "pause");
      await view.act(() => last.send(paused));
      assert.ok(button(approve));
      await view.act(() => last.send({ ...paused, state: "paused" }));
      assert.ok(button(approve) === undefined);
      await view.act(() => last.send(paused));
      assert.ok(button(approve) === undefined, "a paused decision cannot be reactivated by an old frame");
    } finally {
      await view?.unmount();
      if (!hud) state().syncFloatingClosed();
      globalThis.fetch = originalFetch;
      if (originalSource) Object.defineProperty(globalThis, "EventSource", originalSource);
      else delete globalThis.EventSource;
      useLiveControlStore.setState(prior, true);
    }
  });
}
