import assert from "node:assert/strict";
import { beforeEach, describe, it } from "node:test";

function installMockLocalStorage() {
  const store = new Map();
  let setCalls = 0;
  globalThis.localStorage = {
    getItem(key) {
      return store.has(key) ? store.get(key) : null;
    },
    setItem(key, value) {
      setCalls += 1;
      store.set(key, String(value));
    },
    removeItem(key) {
      store.delete(key);
    },
    clear() {
      store.clear();
    },
    key(index) {
      return Array.from(store.keys())[index] ?? null;
    },
    get length() {
      return store.size;
    },
  };
  return { store, getSetCalls: () => setCalls };
}

const {
  clearSeededPermissionLoaded,
  clearSeededSandboxState,
  clearSessionUiSnapshots,
  flushSessionUiSnapshots,
  isSessionPermissionSeeded,
  readCachedAgentSummaries,
  readCachedLocalHarnesses,
  readCachedModelNames,
  readSeededSandboxState,
  readSessionUiSnapshot,
  seedSandboxState,
  seedSessionPermissionLoaded,
  writeCachedAgentSummaries,
  writeCachedLocalHarnesses,
  writeCachedModelNames,
  writeSessionUiSnapshot,
} = await import("../../lib/session-store/session-ui-snapshot.ts");

describe("session-ui-snapshot", () => {
  let tracker;

  beforeEach(() => {
    tracker = installMockLocalStorage();
    clearSessionUiSnapshots();
    clearSeededPermissionLoaded();
    clearSeededSandboxState();
  });

  it("coalesces multiple writes into zero immediate storage writes and one flushed key", () => {
    assert.equal(readSessionUiSnapshot("s1"), null);

    writeSessionUiSnapshot("s1", { harness: "antigravity", model: "flash" });
    writeSessionUiSnapshot("s1", { permission_mode: "plan", external_permission_preset: "turbo", sandbox: false });
    writeSessionUiSnapshot("s2", { provider: "openai", model: "gpt-5.4" });

    assert.equal(tracker.getSetCalls(), 0);

    const snap = readSessionUiSnapshot("s1");
    assert.equal(snap?.harness, "antigravity");
    assert.equal(snap?.model, "flash");
    assert.equal(snap?.permission_mode, "plan");
    assert.equal(snap?.external_permission_preset, "turbo");
    assert.equal(snap?.sandbox, false);
    assert.equal(typeof snap?.updatedAt, "number");

    flushSessionUiSnapshots();
    assert.equal(tracker.getSetCalls(), 1);
    assert.deepEqual(Array.from(tracker.store.keys()), ["op_ui_hydration_v1"]);

    // Subsequent identical flush is a no-op.
    flushSessionUiSnapshots();
    assert.equal(tracker.getSetCalls(), 1);
  });

  it("evicts oldest entries beyond 64 sessions while keeping touched ones fresh", () => {
    for (let i = 0; i < 64; i += 1) {
      writeSessionUiSnapshot(`sess-${i}`, { model: `m-${i}` });
    }
    writeSessionUiSnapshot("sess-0", { permission_mode: "bypass" });
    writeSessionUiSnapshot("sess-64", { model: "m-64" });

    assert.equal(readSessionUiSnapshot("sess-1"), null);
    assert.equal(readSessionUiSnapshot("sess-0")?.model, "m-0");
    assert.equal(readSessionUiSnapshot("sess-0")?.permission_mode, "bypass");
    assert.equal(readSessionUiSnapshot("sess-64")?.model, "m-64");
  });

  it("stores compact harnesses, Agent summaries without prompts, and model names", () => {
    assert.equal(readCachedLocalHarnesses(), undefined);
    writeCachedLocalHarnesses([
      {
        id: "antigravity",
        provider: "antigravity-harness",
        label: "Antigravity",
        installed: true,
        version: "1.0",
        signedIn: true,
        models: [
          {
            id: "gemini-pro-orchestrator",
            label: "Orchestrator",
            default: true,
            efforts: [],
            provider: "antigravity-color",
            variants: [
              { id: "gemini-pro-orchestrator", label: "Default", default: true },
              { id: "gemini-pro-orchestrator-neon", label: "Gemini Neon", provider: "google" },
            ],
          },
        ],
        agents: [],
      },
    ]);
    writeCachedAgentSummaries([
      {
        id: "main",
        name: "Assistant",
        default: true,
        avatar: { kind: "preset", shape: "orb" },
        always_on: { enabled: true },
        system_prompt: "VERY_LONG_PROMPT_THAT_MUST_BE_STRIPPED",
      },
    ]);
    writeCachedModelNames([
      { id: "gpt-5.4", provider: "openai", name: "GPT-5.4" },
      { id: "raw-id", provider: "local", name: "raw-id" },
    ]);

    flushSessionUiSnapshots();
    assert.equal(tracker.getSetCalls(), 1);
    const raw = tracker.store.get("op_ui_hydration_v1") ?? "";
    assert.equal(raw.includes("VERY_LONG_PROMPT_THAT_MUST_BE_STRIPPED"), false);

    const loaded = readCachedLocalHarnesses();
    assert.equal(loaded?.[0]?.id, "antigravity");
    assert.equal(loaded?.[0]?.models?.[0]?.label, "Orchestrator");
    assert.equal(loaded?.[0]?.models?.[0]?.provider, "antigravity-color");
    assert.equal(loaded?.[0]?.models?.[0]?.variants?.[1]?.id, "gemini-pro-orchestrator-neon");

    const agents = readCachedAgentSummaries();
    assert.deepEqual(agents, [
      { id: "main", name: "Assistant", default: true, avatar: { kind: "preset", shape: "orb" }, always_on: true },
    ]);

    const modelNames = readCachedModelNames();
    assert.deepEqual(modelNames, { "openai:gpt-5.4": "GPT-5.4" });
  });

  it("tracks session sandbox and permission seeds safely without localStorage", () => {
    delete globalThis.localStorage;
    writeSessionUiSnapshot("s-no-ls", { harness: "codex", sandbox: false });
    assert.equal(readSessionUiSnapshot("s-no-ls")?.harness, "codex");
    assert.equal(readSessionUiSnapshot("s-no-ls")?.sandbox, false);
    assert.equal(readCachedLocalHarnesses(), undefined);
    assert.equal(readCachedAgentSummaries(), undefined);
    assert.equal(readCachedModelNames(), undefined);

    seedSandboxState("s-sandbox", "b1", {
      sandbox: false,
      sandbox_available: false,
      sandbox_unavailable_reason: "Container missing",
    });
    assert.deepEqual(readSeededSandboxState("s-sandbox", "b1"), {
      available: false,
      reason: "Container missing",
    });
    seedSandboxState("s-sandbox", "b1", { sandbox: true, sandbox_available: true, sandbox_limits_writing_only: true });
    assert.deepEqual(readSeededSandboxState("s-sandbox", "b1"), { available: true, reason: null, writesOnly: true });

    assert.equal(isSessionPermissionSeeded("s-perm", "b1"), false);
    seedSessionPermissionLoaded("s-perm", "b1");
    assert.equal(isSessionPermissionSeeded("s-perm", "b1"), true);
    assert.equal(isSessionPermissionSeeded("s-perm", "b2"), false);
    flushSessionUiSnapshots();
  });
});
