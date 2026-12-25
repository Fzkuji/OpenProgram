/** Opening a link: a new chat with its text unsent, its project and model, and what is said when one is not here. */
import assert from "node:assert/strict";
import test from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

const log = (globalThis.__log = []);
globalThis.__projects = [{ id: "p1", name: "Site" }];
globalThis.__tabs = [{ id: "t1", sessionId: "draft-1" }];
installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/abilities/functions-store": "export const useFunctions = { getState: () => ({ functions: [] }) };",
    "@/lib/agents/model-pick": "export const pickBranchModel = async (...args) => globalThis.__log.push(['model', ...args]);",
    "@/lib/agents/start-conversation": "export const updatePendingAgentModel = async () => false;",
    "@/lib/chat/composer-inbox": "export const queueComposerPrompt = (chat, prompt) => globalThis.__log.push(['prompt', chat, prompt]);",
    "@/lib/desktop/bridge/bridge-events": "export const showCenterSurface = () => true;",
    "@/lib/desktop/bridge/bridge-open-path": "export const connected = async () => {};",
    "@/lib/format-utils/toast": "export const showToast = (message, options) => globalThis.__log.push(['toast', message, options?.tone]);",
    "@/lib/net/api": "export const api = { listEnabledModels: async () => { if (globalThis.__offline) throw new Error('offline'); return [{ provider: 'openai', id: 'gpt-5', name: 'GPT-5' }]; } };",
    "@/lib/projects/list-projects": "export const listSessionProjects = async () => { if (globalThis.__offline) throw new Error('offline'); globalThis.__meanwhile?.(); return { projects: globalThis.__projects }; };",
    "@/lib/tabs/center-tabs-store": "export const useCenterTabs = { getState: () => ({ tabs: globalThis.__tabs }) };",
    "@/lib/session-store": `import { create } from "zustand";
      export const useSessionStore = create(() => ({ messageOrder: {}, pendingProjectsByChat: {}, setPendingProject: (...args) => globalThis.__log.push(["project", ...args]) }));`,
    "@/lib/tabs/navigation/open-session": "export const openNewChat = (options) => { globalThis.__log.push(['new', options]); return 'draft-1'; };",
  },
});
installDom({ pathname: "/chat" });
const { createElement } = await import("react");
const { openChatLink } = await import("../../../lib/chat/chat-link/open-chat-link.ts");
const { useLinkNotices } = await import("../../../lib/chat/chat-link/link-notice.ts");
const { useSessionStore } = await import("@/lib/session-store");
const { LinkNotice } = await import("../../../components/chat/composer/state/link-notice.tsx");
const props = (node) => node[Object.keys(node).find((key) => key.startsWith("__reactProps"))];

test("the text waits in a new chat with its project and model, and is not sent", async () => {
  log.length = 0;
  await openChatLink("openprogram://new?message=Fix%20it&project=site&model=openai/gpt-5&send=1");
  assert.deepEqual(log, [
    ["new", { fresh: true }], ["prompt", "draft-1", { text: "Fix it", autoSend: false }],
    ["project", "draft-1", "p1"], ["model", "draft-1", "openai", "gpt-5"],
  ]);
  assert.deepEqual(useLinkNotices.getState().byChat, { "draft-1": {} });
});

test("a project or model that is not here is named above the message, which stays", async () => {
  log.length = 0;
  await openChatLink("openprogram://new?message=Hi&project=Other&model=nope");
  assert.deepEqual(log.map(([what]) => what), ["new", "prompt"]);
  const view = await render(createElement(LinkNotice, { chat: "draft-1" }));
  assert.match(view.container.textContent, /A link prepared this message\. Read it before you send it\./);
  assert.match(view.container.textContent, /“Other”.*“nope” is not enabled/);
  assert.ok(localStorage.getItem("openprogram.linkedDrafts").includes("draft-1"), "kept for a restart, as the draft is");
  await view.act(async () => { useSessionStore.setState({ messageOrder: { "draft-1": ["m1"] } }); });
  assert.equal(view.container.textContent, "", "gone once the message is sent");
  assert.deepEqual(useLinkNotices.getState().byChat, {});
  useSessionStore.setState({ messageOrder: {} });
  await view.unmount();
});

test("the notice can be dismissed, and a Worker that does not answer costs only the project and the model", async () => {
  globalThis.__offline = true;
  await openChatLink("openprogram://new?message=Hi&project=Site&model=openai/gpt-5");
  globalThis.__offline = false;
  assert.deepEqual(useLinkNotices.getState().byChat, { "draft-1": { unset: ["Site", "openai/gpt-5"] } });
  const view = await render(createElement(LinkNotice, { chat: "draft-1" }));
  assert.match(view.container.textContent, /“Site” could not be set\..*“openai\/gpt-5” could not be set\./);
  await view.act(async () => { props(view.container.querySelector("button")).onClick(); });
  assert.equal(view.container.textContent, "");
  await view.unmount();
});

test("what the person did meanwhile stays", async () => {
  const link = "openprogram://new?message=Hi&project=Site&model=openai/gpt-5";
  const done = async (change) => {
    log.length = 0;
    globalThis.__meanwhile = change;
    await openChatLink(link);
    globalThis.__meanwhile = undefined;
    globalThis.__tabs = [{ id: "t1", sessionId: "draft-1" }];
    useSessionStore.setState({ messageOrder: {}, pendingProjectsByChat: {} });
    return log.map(([what]) => what).slice(2);
  };
  assert.deepEqual(await done(() => useSessionStore.setState({ pendingProjectsByChat: { "draft-1": "p2" } })), ["model"], "another project");
  assert.deepEqual(await done(() => useSessionStore.setState({ messageOrder: { "draft-1": ["m1"] } })), [], "the message was sent");
  assert.deepEqual(await done(() => { globalThis.__tabs = []; }), [], "the chat was closed");
});

test("the notice follows a chat moved to another window", () => {
  localStorage.setItem("openprogram.linkedDrafts", JSON.stringify({ "draft-9": { noModel: "x" } }));
  const event = new Event("storage");
  Object.defineProperty(event, "key", { value: "openprogram.linkedDrafts" });
  window.dispatchEvent(event);
  assert.deepEqual(useLinkNotices.getState().byChat, { "draft-9": { noModel: "x" } });
});

test("a text over the limit prepares nothing and says why", async () => {
  log.length = 0;
  await openChatLink(`openprogram://new?message=${"x".repeat(10_001)}`);
  assert.equal(log.length, 1);
  assert.match(log[0][1], /longer than 10,000 characters/);
  await openChatLink("https://example.com/new?message=x");
  assert.equal(log.length, 1);
});
