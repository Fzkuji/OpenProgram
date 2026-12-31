// A backend-run command from /api/commands (type "local": /goal, /rename …)
// leaves through the submitting composer's own send, never as a bare
// `{action:"chat", text}` frame. In a "New chat" draft the menu has no
// session id, and that bare frame made the server open a conversation of
// its own while the draft tab stayed empty.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../../../_support/load.mjs";
import { installDom, render } from "../../../_support/dom.mjs";

installLoader({ stubs: {
  "@/lib/tabs/navigation/open-session": "export const openNewPrivateChat = () => {};",
  "@/lib/chat/transcript/apply-read": "export const appendLocalNotice = () => {};",
  // A draft tab: no conversation id yet.
  "@/lib/session-store": [
    "const state = { currentSessionId: null, setComposerInputFor() {}, setComposerInput() {} };",
    "export const useSessionStore = (select) => select(state);",
    "useSessionStore.getState = () => state;",
  ].join("\n"),
  "@/lib/abilities/skills-store": [
    "const state = globalThis.__skillsState = { changes: 0 };",
    "export const useSkills = (select) => select(state);",
    "export const skillHref = (name) => `/skills/${name}`;",
  ].join("\n"),
  "@/lib/tabs/center-tabs-store": "export const useCenterTabs = { getState: () => ({ openDraftSessionTab: () => 'local_x' }) };",
  "@/lib/runtime-bridge/session/conversations": "export const newSession = () => {};",
  "@/lib/format-utils/toast": "export const showToast = () => {};",
  "@/lib/i18n": "export const translateText = (en) => en; export const useTranslation = () => ({ text: (en) => en });",
  "@/components/solar-icons": "export const SolarIcon = () => null;",
  "@/lib/nav/navigate": "export const navigate = (path) => (globalThis.__navigated ??= []).push(path);",
  "@/lib/chat/rewind/rewind-actions": "export const openRewindPicker = () => {};",
} });
installDom();
const read = [];
let down = false;
let refused = false;
globalThis.fetch = async (url) => {
  read.push(String(url));
  if (down) throw new TypeError("the Worker is starting");
  if (refused) return new Response(JSON.stringify({ error: "project not found" }), { status: 404 });
  return new Response(JSON.stringify(String(url).startsWith("/api/commands?")
    ? {
        commands: [{ name: `of-${new URL(url, "http://x").searchParams.get("session_id")}`, source: "project",
          source_label: "(project)", description: "", argument_hint: "", user_invocable: true, hidden: false, type: "prompt" }],
        untrusted_skills: [{ name: "deploy", description: "Ships it", source: "project", project_id: "p1" }],
      }
    : String(url) === "/api/commands"
    ? {
        commands: [
          { name: "goal", source: "builtin", source_label: "Built-in", description: "Goal",
            argument_hint: "", user_invocable: true, hidden: false, type: "local" },
          { name: "sandbox", source: "builtin", source_label: "Built-in", description: "Sandbox",
            argument_hint: "", user_invocable: true, hidden: false, type: "local" },
        ],
      }
    : {}));
};

const { createElement, useRef } = await import("react");
const { useSlashMenu, filterSlashCommands } = await import("../../../../components/chat/composer/slash/use-slash-menu.ts");
// The page has its first screen: the commands are read from then on.
(await import("../../../../lib/net/startup-ready.ts")).markListArrived(null);

async function mountMenu(boundSessionId = null, opts = {}) {
  const frames = [];
  const hook = {};
  function Probe() {
    const textareaRef = useRef(null);
    hook.current = useSlashMenu({
      input: opts.input ?? "",
      textareaRef,
      boundSessionId,
      outsideHarness: opts.outsideHarness ?? false,
      chat: opts.chat,
      send: (frame) => { frames.push(frame); return true; },
    });
    return null;
  }
  const view = await render(createElement(Probe));
  await view.act(async () => {
    if (opts.focused) hook.current.setFocused(true);
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  const type = async (change) => {
    Object.assign(opts, change);
    await view.rerender(createElement(Probe));
    await view.act(() => new Promise((resolve) => setTimeout(resolve, 0)));
  };
  return { hook, frames, view, type };
}

test("a local command from a draft goes through the composer's send, not a bare frame", async () => {
  const { hook, frames, view } = await mountMenu();
  const sent = [];
  const outcome = hook.current.runCommand("/goal ship it", {
    busy: false,
    sendChat: () => assert.fail("not a chat-type command"),
    sendCommand: (text) => { sent.push(text); return true; },
  });
  assert.equal(outcome, "ran");
  assert.deepEqual(sent, ["/goal ship it"]);
  assert.deepEqual(frames, []);
  await view.unmount();
});

test("a send the socket refused keeps the command in the box", async () => {
  const { hook, view } = await mountMenu("B");
  const outcome = hook.current.runCommand("/goal status", {
    busy: false, sendChat: () => true, sendCommand: () => false,
  });
  assert.equal(outcome, "failed");
  await view.unmount();
});

test("/help writes the box itself, so the submit keeps that text and the menu opens", async () => {
  const { hook, view } = await mountMenu("B");
  const submitter = { busy: false, sendChat: () => true, sendCommand: () => true };
  assert.equal(hook.current.runCommand("/help", submitter), "filled");
  assert.equal(hook.current.runCommand("/context", submitter), "ran", "a command that leaves the box alone still ran");
  await view.unmount();
});

test("filterSlashCommands omits /sandbox when using an external harness", () => {
  const sample = [{ name: "/help" }, { name: "/sandbox" }, { name: "/compact" }];
  assert.deepEqual(
    filterSlashCommands(sample, { outsideHarness: false }).map((c) => c.name),
    ["/help", "/sandbox", "/compact"],
  );
  assert.deepEqual(
    filterSlashCommands(sample, { outsideHarness: true }).map((c) => c.name),
    ["/help", "/compact"],
  );
});

test("useSlashMenu hides and does not dispatch /sandbox on an external harness", async () => {
  const submitter = { busy: false, sendChat: () => true, sendCommand: () => true };

  const external = await mountMenu("B", { input: "/sand", focused: true, outsideHarness: true });
  assert.equal(external.hook.current.matches.some((c) => c.name === "/sandbox"), false);
  assert.equal(external.hook.current.runCommand("/sandbox", submitter), null);
  await external.view.unmount();

  const native = await mountMenu("B", { input: "/sand", focused: true, outsideHarness: false });
  assert.equal(native.hook.current.matches.some((c) => c.name === "/sandbox"), true);
  assert.equal(native.hook.current.runCommand("/sandbox", submitter), "ran");
  await native.view.unmount();
});

test("the commands are those of the chat's project, read again only when a / is typed", async () => {
  read.length = 0;
  const { hook, view, type } = await mountMenu("A", { chat: { sessionId: "A", projectId: null } });
  hook.current.setFocused(true);
  assert.deepEqual(read, ["/api/commands?session_id=A"]);
  await type({ input: "/" });
  assert.ok(hook.current.matches.some((c) => c.name === "/of-A"));

  // Going to a chat of another project reads nothing until the menu is wanted.
  await type({ input: "", chat: { sessionId: "B", projectId: null } });
  await type({ input: "hello" });
  assert.equal(read.length, 1);
  await type({ input: "/" });
  assert.deepEqual(read.slice(1), ["/api/commands?session_id=B"]);
  assert.ok(hook.current.matches.some((c) => c.name === "/of-B"));
  assert.ok(!hook.current.matches.some((c) => c.name === "/of-A"));
  await type({ input: "/of" });
  assert.equal(read.length, 2, "typing on reads nothing");

  // A skill changed: the next / asks again.
  globalThis.__skillsState.changes += 1;
  await type({ input: "" });
  assert.equal(read.length, 2);
  await type({ input: "/" });
  assert.equal(read.length, 3);
  await view.unmount();
});

test("a skill of the project that is not trusted opens its page instead of running", async () => {
  const { hook, view } = await mountMenu("A", { input: "/dep", focused: true, chat: { sessionId: "A", projectId: null } });
  assert.match(hook.current.matches[0].description, /Not trusted yet/);
  const submitter = { busy: false, sendChat: () => assert.fail("sent"), sendCommand: () => assert.fail("sent") };
  assert.equal(hook.current.runCommand("/deploy", submitter), "ran");
  assert.deepEqual(globalThis.__navigated, ["/skills/deploy"]);
  await view.unmount();
});

test("while the Worker starts the menu says that commands are missing, and shows them when it answers", async () => {
  const { SlashMenu } = await import("../../../../components/chat/composer/slash/slash-menu.tsx");
  const warn = console.warn;
  console.warn = () => {};
  down = true;
  read.length = 0;
  const { hook, view } = await mountMenu("C", { input: "/of", focused: true, chat: { sessionId: "C", projectId: null } });
  assert.equal(hook.current.visible, true);
  assert.equal(hook.current.loading, true);
  const props = () => ({ ...hook.current, onPick() {} });
  const menu = await render(createElement("div", null,
    createElement("div", null, createElement(SlashMenu, props())), createElement("div", { "data-composer-input": "" })));
  assert.match(document.body.textContent, /Loading skills and commands/);
  await menu.unmount();

  down = false;
  await view.act(() => new Promise((resolve) => setTimeout(resolve, 700)));
  console.warn = warn;
  assert.deepEqual(read, ["/api/commands?session_id=C", "/api/commands?session_id=C"]);
  assert.equal(hook.current.loading, false);
  assert.deepEqual(hook.current.matches.map((c) => c.name), ["/of-C"]);
  await view.unmount();
});

test("a refused read is asked again at the next slash, not in a loop", async () => {
  refused = true;
  read.length = 0;
  const chat = { sessionId: "D", projectId: null };
  const { hook, view, type } = await mountMenu("D", { input: "/of", focused: true, chat });
  await view.act(() => new Promise((resolve) => setTimeout(resolve, 0)));
  assert.deepEqual([read.length, hook.current.loading], [1, false]);
  refused = false;
  await type({ input: "" });
  await type({ input: "/of" });
  assert.deepEqual(hook.current.matches.map((c) => c.name), ["/of-D"]);
  await view.unmount();
});
