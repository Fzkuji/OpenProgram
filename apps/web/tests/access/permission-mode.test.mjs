import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test from "node:test";
import { parseHTML } from "linkedom";

// Mount the production hook; replace only its session, transport and locale ports.
registerHooks({
  resolve(specifier, context, nextResolve) {
    const sources = {
      "../../state/use-composer-settings": `export const useBoundComposerSettings = () => globalThis.permissionHarness.settings;
        export const useBoundSetComposerSettings = () => globalThis.permissionHarness.apply;`,
      "@/lib/session-store/session-scope": "export const useSessionScope = f => f({sid: globalThis.permissionHarness.sid});",
      "@/lib/session-store": `
        const listeners = new Set();
        const getState = () => ({
          transcriptReadStatus: globalThis.permissionHarness.readStatus ?? {},
          composerSettingsBySession: { [globalThis.permissionHarness.sid]: globalThis.permissionHarness.settings ?? {} },
        });
        export const useSessionStore = Object.assign(
          f => f(getState()),
          {
            getState,
            subscribe: fn => { listeners.add(fn); return () => listeners.delete(fn); },
            notify: () => { const s = getState(); for (const fn of [...listeners]) fn(s); },
          },
        );
      `,
      "@/lib/net/ws/ws-request": "export const wsRequest = (...args) => globalThis.permissionHarness.request(...args);",
      "@/lib/i18n": "export const useTranslation = () => ({text: en => en});",
      "../../state/use-session-agent-settings": "export const useSessionAgentSettings = () => globalThis.permissionHarness.agentSettings ?? {};",
      "@/lib/models/harnesses": "export const harnessOf = p => p === 'codex-harness' ? 'codex' : p === 'antigravity-harness' ? 'antigravity' : null;",
    };
    if (specifier in sources) return { url: `data:text/javascript,${encodeURIComponent(sources[specifier])}`, shortCircuit: true };
    if (specifier === "@/lib/agents/branch-target") return {
      url: new URL("../../lib/agents/branch-target.ts", import.meta.url).href, shortCircuit: true,
    };
    if (specifier === "@/lib/session-store/permission-state") return {
      url: new URL("../../lib/session-store/permission-state.ts", import.meta.url).href, shortCircuit: true,
    };
    if (specifier === "@/lib/session-store/session-ui-snapshot") return {
      url: new URL("../../lib/session-store/session-ui-snapshot.ts", import.meta.url).href, shortCircuit: true,
    };
    return nextResolve(specifier, context);
  },
});
const { window } = parseHTML("<html><body></body></html>");
globalThis.window = window;
globalThis.document = window.document;
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
const { act, createElement } = await import("react");
const { createRoot } = await import("react-dom/client");
const {
  clearSeededPermissionLoaded,
  seedAntigravityPreset,
  seedSessionPermissionLoaded,
  usePermissionMode,
} = await import("../../components/chat/composer/controls/toggles/use-permission-mode.ts");

async function mounted(check, initial = { mode: "ask", version: 4 }) {
  const requests = [];
  let hook;
  const h = globalThis.permissionHarness = {
    sid: "session-one", settings: {},
    apply(patch) { Object.assign(h.settings, patch); },
    request(action, payload) {
      return new Promise(resolve => requests.push({ action, payload, resolve }));
    },
  };
  function Probe() { hook = usePermissionMode(); return null; }
  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(Probe)));
    if (initial) await act(async () => requests.shift().resolve(initial));
    await check({ h, requests, hook: () => hook, root, Probe });
  } finally {
    await act(async () => root.unmount());
    delete globalThis.permissionHarness;
  }
}

test("confirmed selector sends bypass immediately and waits for write confirmation", async () => {
  await mounted(async ({ h, requests, hook }) => {
    await act(async () => hook().set("bypass"));
    assert.equal(requests.length, 1);
    assert.deepEqual(requests[0].payload, { session_id: "session-one", expected_branch_id: null, mode: "bypass", expected_version: 4 });
    assert.equal(hook().pending, true);
    assert.equal(hook().mode, "ask");
    await act(async () => requests.shift().resolve({ mode: "bypass", version: 5 }));
    assert.equal(hook().mode, "bypass");
    assert.equal(hook().pending, false);
    assert.equal(h.settings.permission_version, 5);
  });
});

test("the menu lists the four modes with Bypass first and marked default", async () => {
  await mounted(async ({ hook }) => {
    assert.deepEqual(hook().options.map(o => o.value), ["bypass", "auto", "ask", "plan"]);
    assert.deepEqual(hook().options.map(o => o.label), ["Bypass permissions", "Auto", "Manual", "Plan"]);
    assert.deepEqual(hook().options.filter(o => o.isDefault).map(o => o.value), ["bypass"]);
  });
});

test("the default badge follows the Worker for a new conversation", async () => {
  const { writeSessionUiSnapshot } = await import("../../lib/session-store/session-ui-snapshot.ts");
  writeSessionUiSnapshot("session-one", { permission_mode: "ask" });
  await mounted(async ({ h, hook, root, Probe }) => {
    assert.equal(hook().mode, "auto");
    assert.deepEqual(hook().options.filter(o => o.isDefault).map(o => o.value), ["auto"]);
    assert.match(hook().options.find(o => o.value === "bypass").description, /rules.*sandbox/i);
    h.sid = "different-session";
    await act(async () => root.render(createElement(Probe)));
    assert.equal(hook().mode, "bypass");
    assert.deepEqual(hook().options.filter(o => o.isDefault).map(o => o.value), ["bypass"]);
  }, { error: "session_not_found", default_mode: "auto" });
});

test("Accept edits appears as the last row only while it is the current mode", async () => {
  await mounted(async ({ hook, root, Probe }) => {
    // The harness store does not notify subscribers, so render the confirmed mode explicitly.
    await act(async () => root.render(createElement(Probe)));
    assert.deepEqual(hook().options.map(o => o.value), ["bypass", "auto", "ask", "plan", "acceptEdits"]);
  }, { mode: "acceptEdits", version: 4 });
});

test("a stale selector preserves the authoritative conflict without retrying", async () => {
  await mounted(async ({ requests, hook }) => {
    await act(async () => hook().set("bypass"));
    await act(async () => requests.shift().resolve({ mode: "plan", version: 5, error: "permission_version_conflict" }));
    assert.equal(hook().mode, "plan");
    assert.match(hook().error, /Another window/);
    assert.equal(requests.length, 0);
  });
});

test("unconfirmed sessions read before writing and ignore stale completion after switching sessions", async () => {
  await mounted(async ({ h, requests, hook, root, Probe }) => {
    await act(async () => hook().set("bypass"));
    assert.deepEqual(requests[1].payload, { session_id: "session-one", expected_branch_id: null });
    await act(async () => requests.splice(1, 1)[0].resolve({ mode: "ask", version: 2 }));
    assert.equal(requests[1].payload.expected_version, 2);
    h.sid = "session-two";
    h.settings = {};
    await act(async () => root.render(createElement(Probe)));
    await act(async () => requests[1].resolve({ mode: "plan", version: 3 }));
    assert.equal(hook().mode, "bypass");
    assert.deepEqual(h.settings, {});
  }, null);
});

test("an unsent draft keeps its selection local", async () => {
  await mounted(async ({ requests, hook }) => {
    await act(async () => hook().set("bypass"));
    await act(async () => requests.shift().resolve({ error: "session_not_found" }));
    assert.equal(hook().mode, "bypass");
    assert.equal(hook().pending, false);
    assert.equal(requests.length, 0);
  }, { error: "session_not_found" });
});

test("a missing acknowledgement leaves the previous mode effective", async () => {
  await mounted(async ({ requests, hook }) => {
    await act(async () => hook().set("bypass"));
    await act(async () => requests.shift().resolve(null));
    assert.equal(hook().mode, "ask");
    assert.equal(hook().pending, false);
    assert.ok(hook().error);
  });
});


test("a branch switch invalidates an in-flight permission write in the same session", async () => {
  await mounted(async ({ h, requests, hook, root, Probe }) => {
    h.settings.active_branch_id = "a";
    await act(async () => root.render(createElement(Probe)));
    await act(async () => requests.shift().resolve({mode: "ask", version: 4}));
    await act(async () => hook().set("bypass"));
    const old = requests.shift();
    assert.equal(old.payload.branch_id, "a");
    h.settings = {active_branch_id: "b", permission_mode: "plan", effective_permission: "plan", permission_version: 1};
    await act(async () => root.render(createElement(Probe)));
    await act(async () => old.resolve({mode: "bypass", version: 5}));
    assert.equal(hook().mode, "plan");
    assert.equal(h.settings.permission_version, 1);
  });
});

test("a conversation Codex runs names Codex's modes, and Plan reads as Read only", async () => {
  await mounted(async ({ h, hook, root, Probe }) => {
    h.agentSettings = { chat: { provider: "codex-harness", model: "gpt-x", harness: "codex" } };
    h.settings.effective_permission = "plan";
    await act(async () => root.render(createElement(Probe)));
    assert.deepEqual(hook().options.map((o) => o.label), ["Full access", "Auto", "Ask for approval", "Read only"]);
    assert.equal(hook().mode, "ask");
  });
});

test("Antigravity displays live preset with Plan option, tag, and refresh()", async () => {
  await mounted(async ({ h, requests, hook, root, Probe }) => {
    h.agentSettings = { chat: { provider: "antigravity-harness", model: "flash", harness: "antigravity" } };
    await act(async () => root.render(createElement(Probe)));
    const read = requests.shift();
    assert.equal(read.payload.harness, "antigravity");
    await act(async () => read.resolve({ mode: "bypass", version: 5, external_permission_preset: "turbo" }));
    assert.deepEqual(hook().options.map((o) => o.label), ["Turbo", "Plan"]);
    assert.equal(hook().options[0].tag, "Antigravity");
    assert.equal(hook().options[0].description, "Change in Antigravity");
    assert.equal(hook().mode, "bypass");

    await act(async () => hook().set("plan"));
    const writePlan = requests.shift();
    assert.equal(writePlan.payload.mode, "plan");
    await act(async () => writePlan.resolve({ mode: "plan", version: 6, external_permission_preset: "turbo" }));
    assert.equal(hook().mode, "plan");

    await act(async () => hook().set("bypass"));
    const writeBypass = requests.shift();
    assert.equal(writeBypass.payload.mode, "bypass");
    await act(async () => writeBypass.resolve({ mode: "bypass", version: 7, external_permission_preset: "turbo" }));
    assert.equal(hook().mode, "bypass");

    await act(async () => hook().refresh());
    const refreshed = requests.shift();
    assert.equal(refreshed.payload.harness, "antigravity");
    assert.equal(refreshed.payload.refresh, true);
    await act(async () => refreshed.resolve({ mode: "bypass", version: 7, external_permission_preset: "auto" }));
    assert.deepEqual(hook().options.map((o) => o.label), ["Auto", "Plan"]);
    assert.equal(hook().options[0].tag, "Antigravity");

    // Switching away from Antigravity and back preserves the cached preset immediately before WS replies.
    h.agentSettings = {};
    await act(async () => root.render(createElement(Probe)));
    await act(async () => requests.shift().resolve({ mode: "ask", version: 7 }));
    h.agentSettings = { chat: { provider: "antigravity-harness", model: "flash", harness: "antigravity" } };
    await act(async () => root.render(createElement(Probe)));
    assert.deepEqual(hook().options.map((o) => o.label), ["Auto", "Plan"]);
    await act(async () => requests.shift().resolve({ mode: "bypass", version: 7, external_permission_preset: "auto" }));

    await act(async () => hook().refresh());
    const clear = requests.shift();
    assert.equal(clear.payload.refresh, true);
    await act(async () => clear.resolve({ mode: "bypass", version: 7, external_permission_preset: null }));
    assert.deepEqual(hook().options.map((o) => o.label), ["As set in Antigravity", "Plan"]);
    assert.equal(hook().options[0].tag, undefined);
  });
});

test("Antigravity unsent draft reads external preset and non-Antigravity refresh() is a no-op", async () => {
  await mounted(async ({ h, requests, hook, root, Probe }) => {
    await act(async () => hook().refresh());
    assert.equal(requests.length, 0);

    h.agentSettings = { chat: { provider: "antigravity-harness", model: "flash", harness: "antigravity" } };
    await act(async () => root.render(createElement(Probe)));
    const read = requests.shift();
    assert.equal(read.payload.harness, "antigravity");
    await act(async () => read.resolve({ error: "session_not_found", default_mode: "auto", external_permission_preset: "default" }));
    assert.deepEqual(hook().options.map((o) => o.label), ["Default", "Plan"]);
    assert.equal(hook().options[0].tag, "Antigravity");

    // Seeding preset from session_loaded immediately updates mounted hook without waiting for set_permission.
    await act(async () => seedAntigravityPreset("turbo"));
    assert.deepEqual(hook().options.map((o) => o.label), ["Turbo", "Plan"]);
  });
});

test("seeded session with permission_version skips initial set_permission read", async () => {
  const requests = [];
  let hook;
  seedSessionPermissionLoaded("session-seeded", "b1");
  globalThis.permissionHarness = {
    sid: "session-seeded",
    settings: { active_branch_id: "b1", permission_mode: "bypass", permission_version: 3 },
    apply() {},
    request(action, payload) {
      requests.push({ action, payload });
      return Promise.resolve({});
    },
  };
  function Probe() { hook = usePermissionMode(); return null; }
  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(Probe)));
    assert.equal(requests.length, 0);
    assert.equal(hook.mode, "bypass");
  } finally {
    clearSeededPermissionLoaded();
    await act(async () => root.unmount());
    delete globalThis.permissionHarness;
  }
});

test("defers initial set_permission read while session load is in flight", async () => {
  const requests = [];
  let hook;
  const h = globalThis.permissionHarness = {
    sid: "session-loading",
    readStatus: { "session-loading": "loading" },
    settings: {},
    apply() {},
    request(action, payload) {
      requests.push({ action, payload });
      return Promise.resolve({ mode: "auto", version: 2 });
    },
  };
  function Probe() { hook = usePermissionMode(); return null; }
  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(Probe)));
    assert.equal(requests.length, 0, "must not send set_permission while load_session is pending");

    // Once session_loaded seeds permission state and marks readStatus ready, still 0 reads.
    seedSessionPermissionLoaded("session-loading", null);
    h.settings = { permission_mode: "bypass", permission_version: 5 };
    h.readStatus = { "session-loading": "ready" };
    const { useSessionStore } = await import("@/lib/session-store");
    await act(async () => useSessionStore.notify());
    await act(async () => root.render(createElement(Probe)));
    assert.equal(requests.length, 0, "seeded session_loaded skips set_permission completely");
    assert.equal(hook.mode, "bypass");
  } finally {
    clearSeededPermissionLoaded();
    await act(async () => root.unmount());
    delete globalThis.permissionHarness;
  }
});

test("until the branch switched to is read, the menu sends nothing and drops the answers of the branch left", async () => {
  await mounted(async ({ h, requests, hook, root, Probe }) => {
    const render = () => act(async () => root.render(createElement(Probe)));
    h.settings = { active_branch_id: "a", permission_mode: "ask", effective_permission: "ask", permission_version: 9 };
    await render();
    await act(async () => requests.shift().resolve({ mode: "ask", version: 9 }));
    await act(async () => hook().set("plan"));
    const old = requests.shift();
    const change = hook().set;
    // The checkout's answer changes the store before this component draws it.
    h.settings = { active_branch_id: "b", branchSettingsPending: true, permission_mode: "" };
    await act(async () => old.resolve({ mode: "plan", version: 10 }));
    assert.deepEqual(h.settings, { active_branch_id: "b", branchSettingsPending: true, permission_mode: "" });
    await render();
    assert.equal(hook().pending, true);
    assert.equal(hook().mode, "bypass", "the mode of the branch left is not shown for this one");
    await act(async () => { change("bypass"); hook().set("bypass"); });
    assert.equal(requests.length, 0);
    seedSessionPermissionLoaded("session-one", "b");
    h.settings = { active_branch_id: "b", permission_mode: "bypass", effective_permission: "bypass", permission_version: 1 };
    await render();
    assert.deepEqual([hook().pending, hook().mode], [false, "bypass"]);
    await act(async () => hook().set("ask"));
    assert.deepEqual(requests.map((r) => r.payload), [{ session_id: "session-one", branch_id: "b", mode: "ask", expected_version: 1 }]);
    await act(async () => requests.shift().resolve({ mode: "ask", version: 2 }));
    clearSeededPermissionLoaded();
  });
});

test("a click before the switch is drawn is not sent for the branch left", async () => {
  await mounted(async ({ h, requests, hook, root, Probe }) => {
    h.settings = { active_branch_id: "a", permission_mode: "ask", permission_version: 9 };
    await act(async () => root.render(createElement(Probe)));
    await act(async () => requests.shift().resolve({ mode: "ask", version: 9 }));
    h.settings = { active_branch_id: "b", branchSettingsPending: true };
    await act(async () => hook().set("bypass"));
    assert.equal(requests.length, 0);
  });
});
