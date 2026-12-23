// Single deletion through the real menu, tab/history stores and WebSocket owner.
import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({ transpileTs: true });
installDom({ pathname: "/chat" });
// Radix walks the focus scope and checks for exit animations.
globalThis.NodeFilter ??= (await import("linkedom")).NodeFilter;
globalThis.getComputedStyle = window.getComputedStyle = () => ({
  display: "block", animationName: "none", getPropertyValue: () => "",
});
class Socket extends window.EventTarget {
  static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
  static all = [];
  frames = [];
  readyState = 0;
  constructor() { super(); Socket.all.push(this); }
  send(raw) { this.frames.push(JSON.parse(raw)); }
  close() {
    this.readyState = Socket.CLOSED;
    const event = new Event("close");
    this.onclose?.(event);
    this.dispatchEvent(event);
  }
  receive(frame) {
    const e = Object.assign(new Event("message"), { data: JSON.stringify(frame) });
    this.onmessage?.(e);
    this.dispatchEvent(e);
  }
  result(cmd, status) { this.receive({ type: "session_delete_result", data: { ...cmd, status } }); }
  deletions() { return this.frames.filter((f) => f.action === "delete_session"); }
}
globalThis.WebSocket = Socket;
globalThis.fetch = async () => new Response(null, { status: 204 });

const { createElement: h } = await import("react");
const { runtimeState, setSocket } = await import("../../../lib/runtime-bridge/state.ts");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const { useCenterTabs } = await import("../../../lib/tabs/center-tabs-store.ts");
const { setPendingFirstAck, clearPendingFirstAck } = await import("../../../lib/chat/send/pending-user-text.ts");
const { readSessionDraftState } = await import("../../../lib/chat/send/session-draft-persistence.ts");
const { deleteSessionAndRefocus: remove } = await import("../../../lib/tabs/navigation/open-session.ts");
const { disposeWsRequests, isWsRequestPending, wsDispatcherAttached } = await import("../../../lib/net/ws/ws-request.ts");
const { useSessionActions } = await import("../../../components/chat/pane/session-actions-menu.tsx");

const store = () => useSessionStore.getState();
const tabs = () => useCenterTabs.getState();
const active = () => tabs().tabs.find((t) => t.id === tabs().activeId)?.sessionId;
const notices = [];
window.addEventListener("op:toast", (e) => notices.push(e.detail));
const settle = async () => { for (let i = 0; i < 8; i++) await new Promise((resolve) => setTimeout(resolve, 0)); };
function open(id) {
  runtimeState.conversations[id] = { id, title: id, messages: [] };
  store().upsertConversation({ id, title: id });
  tabs().openSessionTab(id, id, { newTab: true });
  store().setCurrentConv(id);
  runtimeState.currentSessionId = id;
  store().setComposerInputFor(id, "draft-" + id);
}
function setup(id) {
  const socket = new Socket();
  socket.readyState = 1;
  setSocket(socket);
  useCenterTabs.setState({ tabs: [], activeId: null, closedTabs: [], groups: [], splitWebTabId: null });
  open("other");
  open(id);
  notices.length = 0;
  return socket;
}
function retained(id, draft = "draft-" + id) {
  assert.equal(store().conversations[id]?.id, id, "saved conversation remains");
  assert.equal(runtimeState.conversations[id]?.id, id);
  assert.ok(tabs().tabs.some((t) => t.sessionId === id));
  assert.equal(store().composerDrafts[id], draft);
}
function forgotten(id) {
  assert.equal(store().conversations[id], undefined);
  assert.equal(runtimeState.conversations[id], undefined);
  assert.ok(!tabs().tabs.some((t) => t.sessionId === id));
  assert.equal(store().composerDrafts[id], undefined);
}
afterEach(() => {
  for (const s of Socket.all) disposeWsRequests(s);
  setSocket(null);
});

test("one delete waits for its own terminal receipt, preserving a newly focused chat", async () => {
  const id = "local_to-delete";
  const s = setup(id);
  const pending = remove(id);
  retained(id);
  void remove(id);
  assert.equal(s.deletions().length, 1);
  const [cmd] = s.deletions();
  assert.ok(cmd.request_id);
  for (const wrong of [{ request_id: "other" }, { action: "rename_session" }, { session_id: "other" }]) {
    s.result({ ...cmd, ...wrong }, "deleted");
    s.receive({ type: "operation_error", data: { ...cmd, ...wrong, code: "handler_error" } });
  }
  s.result(cmd, "pending");
  await Promise.resolve();
  retained(id);
  open("new");
  s.result(cmd, "deleted");
  await pending;
  forgotten(id);
  retained("new");
  assert.equal(active(), "new");
  assert.equal(store().activeChatKey, "new");
  assert.equal(runtimeState.currentSessionId, "new");
  assert.equal(s.deletions().length, 1);
  assert.equal(wsDispatcherAttached(s), false);
});

for (const failure of ["failed", "denied", "unknown", "close", "replaced", "offline", "send", "timeout"]) {
  test(`delete leaves the original tab, row and draft intact on ${failure}`, async (t) => {
    const id = "local_" + failure;
    const s = setup(id);
    if (failure === "offline") setSocket(null);
    if (failure === "send") s.send = () => { throw new Error("closed"); };
    if (failure === "timeout") t.mock.timers.enable({ apis: ["setTimeout"] });
    const pending = remove(id);
    retained(id);
    const [cmd] = s.deletions();
    if (failure === "failed") s.result(cmd, "failed");
    if (failure === "unknown") s.receive({ type: "operation_error", data: { ...cmd, code: "handler_error" } });
    if (failure === "denied") {
      s.receive({ type: "error", error: "forbidden", ...cmd, session_id: "other" });
      s.receive({ type: "error", error: "forbidden", action: "delete_session" });
      await Promise.resolve();
      assert.equal(notices.length, 0);
      s.receive({ type: "error", error: "forbidden", ...cmd });
    }
    if (failure === "close") s.close();
    if (failure === "replaced") {
      setSocket(new Socket());
      s.result(cmd, "deleted");
    }
    if (failure === "timeout") t.mock.timers.tick(30_000);
    await pending;
    s.result(cmd, "deleted");
    retained(id);
    assert.equal(active(), id);
    assert.equal(s.deletions().length, ["offline", "send"].includes(failure) ? 0 : 1);
    assert.equal(wsDispatcherAttached(s), false);
    assert.equal(notices.length, 1);
    assert.equal(notices[0].sessionId, id);
    assert.equal(notices[0].tone, ["failed", "denied", "offline"].includes(failure) ? "error" : "warn");
    if (notices[0].tone === "warn") assert.match(notices[0].message, /not confirmed/i);
  });
}

test("only a new user action retries an unconfirmed delete and a late reply does not confirm it", async (t) => {
  const id = "local_retry-delete";
  const s = setup(id);
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const first = remove(id);
  t.mock.timers.tick(21_000);
  await first;
  retained(id);
  assert.equal(s.deletions().length, 1);
  const second = remove(id);
  const [original, retry] = s.deletions();
  assert.notEqual(retry.request_id, original.request_id);
  s.result(original, "deleted");
  await Promise.resolve();
  retained(id);
  assert.equal(isWsRequestPending(retry.request_id, retry.action), true);
  s.result(retry, "deleted");
  await second;
  forgotten(id);
  assert.equal(s.deletions().length, 2);
});

test("two pending deletions settle independently in reverse order", async () => {
  const s = setup("local_first");
  const first = remove("local_first");
  open("local_second");
  const second = remove("local_second");
  const [a, b] = s.deletions();
  s.result(b, "failed");
  await second;
  retained("local_first");
  retained("local_second");
  s.result(a, "deleted");
  await first;
  forgotten("local_first");
  retained("local_second");
  assert.equal(active(), "local_second");
});

test("an empty local draft closes locally but an in-flight first send cannot be removed", async () => {
  const s = setup("saved");
  const draft = tabs().openDraftSessionTab();
  setPendingFirstAck(draft);
  try {
    await remove(draft);
    assert.equal(active(), draft);
    assert.equal(s.deletions().length, 0);
  } finally { clearPendingFirstAck(draft); }
  await remove(draft);
  assert.equal(active(), "saved");
  assert.equal(s.deletions().length, 0);
});

test("a confirmation opened for one chat cannot target the next chat", async () => {
  const socket = setup("confirm-origin");
  let menu;
  function Menu() {
    menu = useSessionActions();
    return null;
  }
  const view = await render(h(Menu));
  try {
    await view.act(() => menu.actions.d());
    assert.ok(menu.dialogs.props.children.some(Boolean));
    await view.act(() => open("changed-before-confirm"));
    assert.equal(menu.dialogs.props.children.some(Boolean), false);
    await view.act(() => tabs().setActive(tabs().tabs.find((t) => t.sessionId === "confirm-origin").id));
    assert.equal(menu.dialogs.props.children.some(Boolean), false);
    assert.equal(socket.deletions().length, 0);
  } finally { await view.unmount(); }
});

for (const [kind, key] of [["delete", "d"], ["rename", "r"]]) {
  test(`${kind} dialog cannot survive switching chats, including a batched round trip`, async () => {
    const id = kind + "-origin";
    const socket = setup(id);
    let menu;
    function Menu() {
      menu = useSessionActions();
      return menu.dialogs;
    }
    const view = await render(h(Menu));
    const dialog = () => menu.dialogs.props.children.find(Boolean)?.props;
    const modal = () => document.querySelector('[role="dialog"], [role="alertdialog"]');
    const submit = (props) => kind === "delete" ? props.onConfirm() : props.onSubmit("Changed");
    const focus = (target) => tabs().setActive(tabs().tabs.find((tab) => tab.sessionId === target).id);
    const commands = () => socket.frames.filter((f) => f.action === "delete_session" || f.action === "rename_session");
    try {
      await view.act(() => menu.actions[key]());
      const first = dialog();
      assert.ok(first);
      if (kind === "delete") assert.ok(modal().textContent.includes(id));
      else assert.equal(modal().querySelector("input").value, id);
      await view.act(() => focus("other"));
      assert.ok(!modal(), "no dialog is retargeted to the newly selected chat");
      await view.act(() => focus(id));
      assert.equal(dialog(), undefined);
      await view.act(() => menu.actions[key]());
      const second = dialog();
      assert.ok(second);
      await view.act(() => { focus("other"); focus(id); });
      assert.ok(!modal(), "switching back in the same React batch does not reopen the dialog");

      await view.act(() => menu.actions[key]());
      const current = dialog();
      assert.ok(current);
      await view.act(() => { submit(first); second.onCancel(); submit(second); });
      assert.equal(commands().length, 0, "stale events cannot commit an action");
      assert.ok(dialog(), "a stale event cannot dismiss the current dialog");
      for (const target of [id, "other"]) {
        retained(target);
        assert.equal(store().conversations[target].title, target);
      }
      if (kind === "rename") {
        await view.act(() => {
          const input = modal().querySelector("input");
          input.type = "text"; // linkedom has no default input type for React change events.
          Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, "Changed");
          input.dispatchEvent(new Event("input", { bubbles: true }));
        });
      }
      const confirm = modal().querySelector('[data-slot="alert-dialog-action"], [data-rename-action="save"]');
      await view.act(() => confirm.click());
      assert.equal(commands().length, 1);
      await view.act(() => submit(current));
      assert.equal(dialog(), undefined);
      assert.equal(commands().length, 1, "only the live dialog may commit and only once");
      const [command] = commands();
      assert.equal(command.session_id, id);
      assert.equal(command.action, kind + "_session");
      if (kind === "delete") {
        retained(id);
        await view.act(async () => { socket.result(command, "deleted"); await Promise.resolve(); });
        forgotten(id);
      } else {
        assert.equal(command.title, "Changed");
        assert.equal(store().conversations[id].title, "Changed");
        assert.equal(runtimeState.conversations[id].title, "Changed");
      }
      retained("other");
      assert.equal(store().conversations.other.title, "other");
    } finally { await view.unmount(); }
  });
}

test("a row dialog follows its explicit target and expires on replacement or unmount", async () => {
  const id = "row-target";
  const socket = setup(id);
  let menu;
  function Menu({ target }) {
    menu = useSessionActions(undefined, target);
    return menu.dialogs;
  }
  const view = await render(h(Menu, { target: id }));
  const confirm = () => menu.dialogs.props.children.find(Boolean)?.props.onConfirm;
  let afterUnmount;
  try {
    await view.act(() => menu.actions.d());
    const old = confirm();
    await view.act(() => open("unrelated"));
    assert.ok(confirm());
    assert.ok(document.querySelector('[role="alertdialog"]').textContent.includes(id));
    await view.rerender(h(Menu, { target: "other" }));
    await view.rerender(h(Menu, { target: id }));
    assert.equal(confirm(), undefined);
    await view.act(() => old());
    assert.equal(socket.deletions().length, 0);
    await view.act(() => menu.actions.d());
    afterUnmount = confirm();
  } finally { await view.unmount(); }
  afterUnmount();
  assert.equal(socket.deletions().length, 0);
  retained(id);
});

test("a phone menu runs its post-delete navigation only on success and in the same view", async () => {
  for (const result of ["failed", "moved", "deleted"]) {
    const id = "phone-" + result;
    const s = setup(id);
    let action, returned = 0;
    function Menu() {
      action = useSessionActions(() => { returned++; }, id).remove;
      return null;
    }
    const view = await render(h(Menu));
    try {
      await view.act(() => { action(); });
      assert.equal(returned, 0);
      await view.act(async () => {
        if (result === "moved") open("next-phone");
        s.result(s.deletions()[0], result === "failed" ? "failed" : "deleted");
        await Promise.resolve();
      });
      assert.equal(returned, result === "deleted" ? 1 : 0);
      if (result === "failed") retained(id);
      if (result === "moved") retained("next-phone");
    } finally { await view.unmount(); }
  }
});

async function withSocket(run) {
  const { useWS } = await import("../../../lib/net/ws/use-ws.ts");
  function Probe() { useWS(); return null; }
  const view = await render(h(Probe));
  try {
    await settle();
    const s = Socket.all.at(-1);
    s.readyState = 1;
    s.onopen?.();
    await settle();
    await run(s);
  } finally { await view.unmount(); }
}

for (const confirmation of ["broadcast", "result"]) {
  test(`a list preceding the ${confirmation} cannot leave the deleted session's drafts or tasks`, () => withSocket(async (s) => {
    const id = "local_list-before-" + confirmation;
    const next = "local_next-" + confirmation;
    useCenterTabs.setState({ tabs: [], activeId: null, groups: [], splitWebTabId: null });
    open(id);
    store().setPendingProject(id, "project-origin");
    store().setComposerSettings({ fast: true }, id);
    useSessionStore.setState({ runningTasks: { [id]: { session_id: id, execution_id: "e1" } } });
    const pending = remove(id);
    const cmd = s.deletions().at(-1);
    open(next);
    store().setPendingProject(next, "project-next");
    store().setComposerSettings({ fast: false }, next);
    s.receive({
      type: "sessions_list", data: [{ id: next, title: next }],
      include_archived: confirmation === "result", has_more: false,
    });
    await settle();
    assert.equal(store().conversations[id], undefined);
    assert.equal(readSessionDraftState().composerDrafts[id], "draft-" + id);
    store().setComposerSettings({ fast: true }, next);
    store().setComposerInputFor(next, "still typing");
    if (confirmation === "broadcast") s.receive({ type: "session_deleted", session_id: id });
    else s.result(cmd, "deleted");
    await pending;
    await settle();
    forgotten(id);
    assert.equal(store().runningTasks[id], undefined);
    const saved = readSessionDraftState();
    for (const state of [store(), saved]) {
      assert.equal(state.composerDrafts[id], undefined);
      assert.equal(state.pendingProjectsByChat[id], undefined);
      assert.equal(state.composerSettingsBySession[id], undefined);
      assert.equal(state.composerDrafts[next], "still typing");
      assert.equal(state.pendingProjectsByChat[next], "project-next");
      assert.equal(state.composerSettingsBySession[next]?.fast, true);
    }
    retained(next, "still typing");
    assert.equal(active(), next);
  }));
}

test("a deletion broadcast and a direct reply converge in either order, once", () => withSocket(async (s) => {
  for (const first of ["broadcast", "result"]) {
    const id = "remove-" + first;
    useCenterTabs.setState({ tabs: [], activeId: null, groups: [], splitWebTabId: null });
    open(id);
    notices.length = 0;
    const pending = remove(id);
    const cmd = s.deletions().at(-1);
    retained(id);
    const broadcast = () => s.receive({ type: "session_deleted", session_id: id });
    if (first === "broadcast") broadcast();
    else s.result(cmd, "deleted");
    await settle();
    forgotten(id);
    assert.equal(isWsRequestPending(cmd.request_id, cmd.action), false);
    const draft = active();
    assert.ok(draft && draft !== id);
    store().setComposerInputFor(draft, "keep");
    broadcast();
    s.result(cmd, "deleted");
    await pending;
    await settle();
    assert.equal(active(), draft);
    assert.equal(store().composerDrafts[draft], "keep");
    assert.equal(notices.length, 0);
  }
  open("remote-delete");
  s.receive({ type: "session_deleted", session_id: "remote-delete" });
  await settle();
  forgotten("remote-delete");
}));
