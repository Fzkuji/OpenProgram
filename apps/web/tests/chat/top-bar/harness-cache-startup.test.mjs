import assert from "node:assert/strict";
import { test } from "node:test";
import { installDom, render } from "../../_support/dom.mjs";
import { installLoader, STUBS } from "../../_support/load.mjs";

const listCalls = [];
let cachedHarnesses;

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
  },
  replace: {
    "/lib/models/harness-listing.ts": `
      export { harnessQueryKey } from "./harnesses.ts";
      export async function listHarnesses(sessionId) {
        globalThis.__harnessListCalls.push(sessionId);
        return [{ id: "codex", provider: "codex-harness", label: "Codex", installed: true, models: [{ id: "gpt-5.4", label: "GPT-5.4", efforts: [] }], agents: [] }];
      }
    `,
    "/lib/session-store/session-ui-snapshot.ts": `
      export function readCachedLocalHarnesses() { return globalThis.__cachedHarnesses; }
      export function writeCachedLocalHarnesses(rows) { globalThis.__cachedHarnesses = rows; }
    `,
    "/components/chat/top-bar/bound-chat.tsx": "export const useBoundChat = () => ({ sessionId: 's1', chatKey: 's1' });",
    "/components/chat/composer/state/use-session-agent-settings.ts": "export const useSessionAgentSettings = () => ({ chat: { harness: 'codex', provider: 'codex-harness', model: 'gpt-5.4' } });",
    "/lib/session-store/index.ts": "export const useSessionStore = (select) => select({ conversations: { s1: {} } });",
    "/lib/runtime-bridge/ui.ts": "export const closeAllPopovers = () => {};",
    "/lib/format-utils/toast.ts": "export const showToast = () => {};",
    "/lib/agents/session-harness.ts": "export const chooseHarnessAgent = async () => {}; export const ensureChatSession = async () => {}; export const switchSessionHarness = async () => {};",
  },
});

installDom();
globalThis.__harnessListCalls = listCalls;

const { createElement: h } = await import("react");
const { QueryClient, QueryClientProvider } = await import("@tanstack/react-query");
const { useHarness } = await import("../../../components/chat/top-bar/menus/harness-menu.tsx");

function Probe({ read = false, onState }) {
  onState(useHarness(read));
  return null;
}

test("useHarness skips startup list_harnesses when cached local harnesses exist and refreshes once on menu open", async () => {
  cachedHarnesses = [
    { id: "codex", provider: "codex-harness", label: "Codex", installed: true, models: [{ id: "gpt-5.4", label: "GPT-5.4", efforts: [] }], agents: [] },
  ];
  globalThis.__cachedHarnesses = cachedHarnesses;
  listCalls.length = 0;

  const client = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity, gcTime: 0, retry: false } },
  });
  let state;
  const view = await render(
    h(QueryClientProvider, { client }, h(Probe, { read: false, onState: (s) => { state = s; } })),
  );
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(listCalls.length, 0, "cold start with cached local harnesses must not call list_harnesses");
  assert.equal(state.entry?.label, "Codex");

  // Opening the menu (`read = true`) triggers one background refresh.
  await view.rerender(
    h(QueryClientProvider, { client }, h(Probe, { read: true, onState: (s) => { state = s; } })),
  );
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(listCalls.length, 1, "opening the menu refreshes once in background");

  // Re-opening later in the same session does not re-probe.
  await view.rerender(
    h(QueryClientProvider, { client }, h(Probe, { read: false, onState: (s) => { state = s; } })),
  );
  await view.rerender(
    h(QueryClientProvider, { client }, h(Probe, { read: true, onState: (s) => { state = s; } })),
  );
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(listCalls.length, 1);
  await view.unmount();
  client.clear();
});

test("useHarness fetches once when no cached local harnesses exist", async () => {
  globalThis.__cachedHarnesses = undefined;
  listCalls.length = 0;

  const client = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity, gcTime: 0, retry: false } },
  });
  let state;
  const view = await render(
    h(QueryClientProvider, { client }, h(Probe, { read: false, onState: (s) => { state = s; } })),
  );
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(listCalls.length, 1, "uncached cold start fetches harnesses once");
  assert.equal(state.entry?.label, "Codex");
  assert.ok(Array.isArray(globalThis.__cachedHarnesses));
  await view.unmount();
  client.clear();
});
