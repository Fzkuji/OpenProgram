// Tests for KV-cache hit rate persistence in Zustand + ContextBadge tooltip +
// CLM-Epoch telemetry & 65%/85% threshold ticks in ContextBreakdownPanel.
import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, test } from "node:test";

import { installLoader } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({
  stubs: {
    "@/components/ui/tooltip": `
      import { createElement as h } from "react";
      export const HoverTip = ({ label, children }) =>
        h("span", { "data-hover-tip": typeof label === "string" ? label : "" }, children);
    `,
  },
});
installDom({ pathname: "/chat" });
globalThis.getComputedStyle = window.getComputedStyle = () => new Proxy({}, {
  get: (_target, key) => (key === "getPropertyValue" ? () => "" : ""),
});
globalThis.WebSocket ??= { OPEN: 1 };
window.Element.prototype.getClientRects = function getClientRects() {
  return this.isConnected ? [this.getBoundingClientRect()] : [];
};

const { createElement: h } = await import("react");
const { handleContextStats } = await import("../../../lib/net/ws/frames/context.ts");
const { cacheHitSummaryOf, contextTip, occupancyOf } = await import("../../../lib/chat/context-occupancy.ts");
const cache = await import("../../../lib/chat/context-breakdown-cache.ts");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const { SessionScopeProvider } = await import("../../../lib/session-store/session-scope.tsx");
const { ContextBreakdownPanel } = await import("../../../components/chat/badges/context-breakdown-panel.tsx");
const { ContextBadge } = await import("../../../components/chat/badges/context-badge.tsx");

let view;
beforeEach(() => {
  globalThis.fetch = async () => ({ json: async () => ({ total_used: 50_000, window: 200_000 }) });
  useSessionStore.setState({ rowsByView: {}, messageOrder: {}, runningTasks: {}, tokens: {}, contextWindow: {}, heads: {} });
});
afterEach(async () => {
  await view?.unmount();
  view = undefined;
});

describe("KV-cache stats persistence & occupancy helpers", () => {
  test("handleContextStats persists cache_hit_rate, last_turn_hit_rate, cache_read, and cache_create in Zustand", () => {
    handleContextStats({
      chat: { input_tokens: 5_000, output_tokens: 500, cache_read: 40_000, cache_create: 5_000, context_tokens: 50_000 },
      total_used: 50_000,
      window: 200_000,
      basis: "measured",
      cache_hit_rate: 0.78,
      last_turn_hit_rate: 0.8,
      cache_read_total: 120_000,
      breakdown: { total_used: 50_000, window: 200_000, tools: [] },
    }, "kv-1");

    const stored = useSessionStore.getState().tokens["kv-1"];
    assert.equal(stored.cache_read, 40_000);
    assert.equal(stored.cache_create, 5_000);
    assert.equal(stored.cache_hit_rate, 0.78);
    assert.equal(stored.last_turn_hit_rate, 0.8);
    assert.equal(stored.cache_read_total, 120_000);

    // Subsequent graph-change occupancy-only refresh preserves previous cache telemetry.
    handleContextStats({
      total_used: 48_000,
      window: 200_000,
      basis: "estimated",
      breakdown: { total_used: 48_000, window: 200_000, tools: [] },
    }, "kv-1");
    const after = useSessionStore.getState().tokens["kv-1"];
    assert.equal(after.total_used, 48_000);
    assert.equal(after.cache_read, 40_000);
    assert.equal(after.last_turn_hit_rate, 0.8);
  });

  test("derives last_turn_hit_rate from chat usage when server omits explicit rate", () => {
    handleContextStats({
      chat: { input_tokens: 10_000, cache_read: 90_000, cache_create: 0 },
      total_used: 100_000,
      window: 200_000,
      basis: "measured",
      breakdown: { total_used: 100_000, window: 200_000, tools: [] },
    }, "kv-2");

    const stored = useSessionStore.getState().tokens["kv-2"];
    assert.equal(stored.last_turn_hit_rate, 0.9);
    assert.equal(stored.cache_hit_rate, 0.9);
    const summary = cacheHitSummaryOf(stored, null);
    assert.deepEqual(summary, { rate: 0.9, cached: 90_000, totalCached: 90_000 });
    assert.equal(
      contextTip(occupancyOf({ total_used: 100_000, window: 200_000, basis: "measured" }), "anthropic · claude-sonnet", summary),
      "Context 100.0k / 200.0k (50%) · 90% cached · anthropic · claude-sonnet",
    );
  });

  test("does not mix per-turn cache miss (0% hit) with cumulative cache_read_total", () => {
    const miss = cacheHitSummaryOf(
      { input: 10_000, cache_read: 0, cache_create: 0, last_turn_hit_rate: 0, cache_hit_rate: 0.6, cache_read_total: 40_000 },
      null,
    );
    assert.equal(miss, null);

    // When per-turn stats are absent (e.g. cold reload), cumulative branch stats pair cleanly.
    const cumulative = cacheHitSummaryOf(
      null,
      { cache_hit_rate: 0.72, cache_read_total: 85_000 },
    );
    assert.deepEqual(cumulative, { rate: 0.72, cached: 85_000, totalCached: 85_000 });
  });
});

describe("ContextBreakdownPanel CLM-Epoch & KV-cache UI", () => {
  test("renders 65%/85% threshold ticks, KV-cache hit badge, and expandable CLM Epoch telemetry", async () => {
    cache.writeContextBreakdownCache("clm-panel", "h1", {
      total_used: 60_000,
      window: 200_000,
      basis: "measured",
      messages: 40_000,
      system_prompt: 10_000,
      tools_schema: 10_000,
      tools: [],
      cache_read: 42_100,
      last_turn_hit_rate: 0.87,
      clm: {
        mode: "clm_epoch",
        epoch_seq: 3,
        archived_epochs: 2,
        working_state_tokens: 2_400,
        working_state_cap: 8_000,
        pinned_tokens: 3_200,
        pinned_cap: 12_000,
        pinned_count: 4,
        directives_count: 2,
        staged_pins: 2,
        staged_notes: 1,
        staged_prunes: 1,
        soft_warn_pct: 65,
        soft_commit_pct: 85,
      },
    });

    view = await render(h(ContextBreakdownPanel, { sessionId: "clm-panel", headId: "h1" }));

    const warnTick = view.container.querySelector('[data-clm-threshold="warn"]');
    const commitTick = view.container.querySelector('[data-clm-threshold="commit"]');
    assert.ok(warnTick);
    assert.equal(warnTick.getAttribute("data-pct"), "65");
    assert.ok(commitTick);
    assert.equal(commitTick.getAttribute("data-pct"), "85");

    const kvRow = view.container.querySelector("[data-kv-cache]");
    assert.ok(kvRow);
    assert.match(kvRow.textContent, /87% hit/);
    assert.match(kvRow.textContent, /42\.1k cached/);

    const clmToggle = view.container.querySelector("[data-clm-toggle]");
    assert.ok(clmToggle);
    assert.equal(clmToggle.getAttribute("aria-expanded"), "false");
    assert.match(clmToggle.textContent, /Epoch #3/);
    assert.match(clmToggle.textContent, /4 staged/);

    await view.act(() => clmToggle.click());
    assert.equal(clmToggle.getAttribute("aria-expanded"), "true");
    const details = view.container.querySelector("[data-clm-details]");
    assert.ok(details);
    assert.match(details.textContent, /2\.4k \/ 8\.0k/);
    assert.match(details.textContent, /3\.2k \/ 12\.0k/);
    assert.match(details.textContent, /2p · 1n · 1x/);
    assert.match(details.textContent, /65% warn · 85% commit/);
  });

  test("ContextBadge reflects live KV-cache hit rate from Zustand without breaking ring geometry", async () => {
    cache.writeContextBreakdownCache("badge-kv", "h1", {
      total_used: 50_000,
      window: 200_000,
      basis: "measured",
      tools: [],
    });
    useSessionStore.setState({
      currentSessionId: "badge-kv",
      heads: { "badge-kv": "h1" },
      tokens: {
        "badge-kv": {
          total_used: 50_000,
          basis: "measured",
          cache_read: 43_500,
          last_turn_hit_rate: 0.87,
          provider: "anthropic",
          model: "claude-sonnet",
        },
      },
      contextWindow: { "badge-kv": 200_000 },
    });

    view = await render(h(SessionScopeProvider, { sid: "badge-kv" }, h(ContextBadge, { sessionId: "badge-kv" })));
    const tipHost = view.container.querySelector("[data-hover-tip]");
    assert.ok(tipHost);
    assert.match(tipHost.getAttribute("data-hover-tip") ?? "", /87% cached/);
  });
});
