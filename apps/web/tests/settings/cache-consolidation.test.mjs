// Consolidation and invalidation contracts: direct JSX PageShell without
// legacy HTML injection, targeted kept-read invalidation on change-bus topics,
// coalesced application-list refreshes, and in-place provider quota sync into
// settings-cache.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { afterEach, test } from "node:test";

import { installLoader } from "../_support/load.mjs";

installLoader({});

const { forgetKey, forgetKept, keep, lastKept, retrySoon } = await import("../../lib/abilities/kept-read.ts");
const { MODELS_KEY, prefetchAgentModels } = await import("../../lib/agents/agent-models.ts");
const { dispatchChanged, dispatchReconnected } = await import("../../lib/net/ws/change-bus.ts");
const { getApplicationList, refreshApplications } = await import("../../lib/net/application-list.ts");
const { applyStatusQuotaFrame } = await import("../../lib/models/provider-state.ts");
const { cachedFetch, invalidateAllSettings, readCachedSettings, setCachedSettings } = await import("../../lib/prefs/settings-cache.ts");
const { PROVIDER_STATUS_URL } = await import("../../lib/settings/settings-urls.ts");

const realFetch = globalThis.fetch;
const realWarn = console.warn;

function jsonResponse(body, status = 200) {
  const payload = JSON.stringify(body);
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
    text: async () => payload,
  };
}

afterEach(() => {
  globalThis.fetch = realFetch;
  console.warn = realWarn;
  forgetKept();
  invalidateAllSettings();
});

test("PageShell renders mount targets directly without fetching legacy HTML or installing AppShell MutationObserver", () => {
  const pageShell = readFileSync(new URL("../../components/page-shell.tsx", import.meta.url), "utf8");
  const appShell = readFileSync(new URL("../../components/app-shell.tsx", import.meta.url), "utf8");

  assert.doesNotMatch(pageShell, /\/html\/index\.html/);
  for (const id of ["chatView", "chatArea", "chatMessages", "messages-mount", "welcome-mount", "composer-mount"]) {
    assert.match(pageShell, new RegExp(`id="${id}"`), `PageShell must render #${id}`);
  }

  assert.doesNotMatch(appShell, /MutationObserver/);
  assert.doesNotMatch(appShell, /detailResize/);
  assert.doesNotMatch(appShell, /["']navAbility["']/);
});

test("forgetKey clears only the targeted key and cancels pending retry timers", async () => {
  console.warn = () => {};
  keep("a", { ok: true });
  keep("b", { ok: true });
  let retried = false;
  retrySoon("a", () => { retried = true; }, new Error("temporary"));
  forgetKey("a");
  assert.equal(lastKept("a"), undefined);
  assert.deepEqual(lastKept("b"), { ok: true });
  await new Promise((resolve) => setTimeout(resolve, 600));
  assert.equal(retried, false);
});

test("agent-models forgets kept models on settings/routing changes and reconnects", async () => {
  let providerCalls = 0;
  globalThis.fetch = async (url) => {
    const u = String(url);
    if (u === "/api/providers/list") {
      providerCalls += 1;
      return jsonResponse({ providers: [] });
    }
    if (u.startsWith("/api/agent_settings")) {
      return jsonResponse({ chat: {} });
    }
    return jsonResponse({}, 404);
  };

  await prefetchAgentModels();
  assert.equal(providerCalls, 1);
  assert.ok(lastKept(MODELS_KEY));

  dispatchChanged("settings", null);
  assert.equal(lastKept(MODELS_KEY), undefined);

  await prefetchAgentModels();
  assert.equal(providerCalls, 2);
  dispatchChanged("routing", null);
  assert.equal(lastKept(MODELS_KEY), undefined);

  await prefetchAgentModels();
  assert.equal(providerCalls, 3);
  dispatchReconnected();
  assert.equal(lastKept(MODELS_KEY), undefined);
});

test("application-list refreshes once when applications change or reconnect fires", async () => {
  let calls = 0;
  globalThis.fetch = async (url) => {
    if (String(url) === "/api/applications") {
      calls += 1;
      return jsonResponse({ applications: [{ id: `app-${calls}`, title: `App ${calls}` }], builtin: [] });
    }
    return jsonResponse({}, 404);
  };

  await refreshApplications({ fresh: true });
  assert.equal(calls, 1);
  assert.equal(getApplicationList().applications[0]?.id, "app-1");

  dispatchReconnected();
  await new Promise((resolve) => setTimeout(resolve, 20));
  assert.equal(calls, 2, "reconnect coalesces topic + missed-everything into one refresh");
  assert.equal(getApplicationList().applications[0]?.id, "app-2");

  dispatchChanged("applications", null);
  await new Promise((resolve) => setTimeout(resolve, 20));
  assert.equal(calls, 3);
  assert.equal(getApplicationList().applications[0]?.id, "app-3");
});

test("applyStatusQuotaFrame folds quota updates directly into settings-cache", async () => {
  globalThis.fetch = async () => ({
    ok: true,
    json: async () => ({
      generated_at: 100,
      stale_after_s: 900,
      providers: [
        {
          id: "openai",
          label: "OpenAI",
          configured: true,
          enabled: true,
          state: "ready",
          until: null,
          fix: null,
          balance: null,
          stale: false,
          attention: false,
          keys: [],
          quota: {
            kind: "window",
            account: "acct-1",
            fetched_at: 100,
            stale: false,
            read_error: null,
            read_at: 100,
            limits: [{ limit_key: "rpm", label: "RPM", left_fraction: 0.9, used_fraction: 0.1, status: "ok", stale: false, unit: "percent", source: "headers", fetched_at: 100, used: null, limit: null, remaining: null, window_minutes: 60, resets_at: null }],
          },
        },
      ],
    }),
  });

  await cachedFetch(PROVIDER_STATUS_URL);
  setCachedSettings(PROVIDER_STATUS_URL, (prev) =>
    prev
      ? applyStatusQuotaFrame(prev, {
          provider: "openai",
          account: "acct-1",
          kind: "window",
          fetched_at: 250,
          stale: false,
          limits: [{ limit_key: "rpm", label: "RPM", left_fraction: 0.25, used_fraction: 0.75, status: "ok", stale: false, unit: "percent", source: "headers", fetched_at: 250, used: null, limit: null, remaining: null, window_minutes: 60, resets_at: null }],
        })
      : prev,
  );

  const updated = readCachedSettings(PROVIDER_STATUS_URL);
  assert.equal(updated.providers[0].quota.limits[0].left_fraction, 0.25);
  assert.equal(updated.providers[0].quota.fetched_at, 250);
});
