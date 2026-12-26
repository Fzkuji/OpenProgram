import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { installLoader, STUBS } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";
import { UI_STUBS, fakeFetch, settle } from "../../_support/provider-fixtures.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@/lib/net/ws/changes": "export const useChanged = () => {};",
    "@/lib/tabs/navigation/open-session": "export const openSession = () => {};",
    "@/lib/session-store": "export const useSessionStore = (sel) => sel({ runningTasks: {} });",
    "@/lib/clock/use-now": "export const useNow = () => Date.now(); export const AGO = () => Infinity; export const whenChanges = () => null;",
    "framer-motion":
      "import { createElement as h } from 'react'; export const motion = new Proxy({}, { get: (_, tag) => ({ children, layoutId, ...rest }) => h(tag, rest, children) });",
  },
  replace: {
    ...UI_STUBS,
    "/components/settings/providers/icons/provider-icon.tsx":
      "import { createElement as h } from 'react'; export const ProviderIcon = ({ id, size }) => h('span', { 'data-provider-icon': id, 'data-size': String(size) }); export const providerLogo = () => null;",
  },
});
installDom();

const { createElement: h } = await import("react");
const { RoutingOverview } = await import("../../../components/settings/providers/routing-overview.tsx");
console.warn = () => {};

afterEach(() => {
  document.body.innerHTML = "";
});

test("harness providers render separate brand cards with agent names and logos instead of Unknown", async () => {
  const now = Math.floor(Date.now() / 1000);
  fakeFetch({
    "GET /api/routing/overview": {
      now,
      window: 1800,
      idle_sessions: 210,
      partial: false,
      recheck_in: null,
      accounts: {
        "antigravity-harness": [],
        "codex-harness": [],
        "claude-code-harness": [],
        deepseek: [{ label: "k1", status: "ready", until_ms: 0 }],
      },
      events: [],
      stats: { requests: 3, reroutes: 0 },
      sessions: [
        {
          id: "s1",
          title: "Search Bar UI Position Adjustment",
          source: "antigravity",
          channel: "",
          running: false,
          updated_at: now - 60,
          hidden_branches: 0,
          lanes: [{ kind: "branch", id: "b1", name: "", trunk: true, provider: "antigravity-harness", model: "gemini-4-neon", updated_at: now - 60, active: true, live: false }],
        },
        {
          id: "s2",
          title: "PMLR Guide",
          source: "codex",
          channel: "",
          running: false,
          updated_at: now - 120,
          hidden_branches: 0,
          lanes: [{ kind: "branch", id: "b2", name: "", trunk: true, provider: "codex-harness", model: "gpt-6.3-astra", updated_at: now - 120, active: true, live: false }],
        },
        {
          id: "s3",
          title: "Full Opt",
          source: "claude-code",
          channel: "",
          running: false,
          updated_at: now - 180,
          hidden_branches: 0,
          lanes: [{ kind: "branch", id: "b3", name: "", trunk: true, provider: "claude-code-harness", model: "claude-opus-5-6", updated_at: now - 180, active: true, live: false }],
        },
        {
          id: "background",
          kind: "background",
          title: "",
          source: "",
          channel: "",
          running: false,
          updated_at: now - 240,
          hidden_branches: 0,
          lanes: [{ kind: "background", id: "bg1", name: "", trunk: false, provider: "deepseek", model: "deepseek-flash", events: 3, updated_at: now - 240, active: false, live: false }],
        },
      ],
    },
  });

  const selected = [];
  const view = await render(
    h(RoutingOverview, {
      providers: [{ id: "deepseek", label: "DeepSeek" }],
      onSelectProvider: (id) => selected.push(id),
    }),
  );
  await settle(view);

  try {
    const text = view.container.textContent;
    assert.doesNotMatch(text, /Unknown/, "harness sessions must not collapse under Unknown");
    assert.match(text, /Antigravity/);
    assert.match(text, /Codex/);
    assert.match(text, /Claude Code/);
    assert.match(text, /DeepSeek/);

    const icons = [...view.container.querySelectorAll("[data-provider-icon]")].map((el) => el.dataset.providerIcon);
    assert.deepEqual(icons.sort(), ["anthropic", "deepseek", "google", "openai"]);

    // Only the real configured provider (DeepSeek) is clickable; harness headers are non-button rows.
    const deepseekBtn = [...view.container.querySelectorAll("button")].find((b) => b.textContent?.includes("DeepSeek"));
    assert.ok(deepseekBtn, "DeepSeek header should remain a clickable button");
    deepseekBtn.click();
    assert.deepEqual(selected, ["deepseek"]);

    const harnessBtns = [...view.container.querySelectorAll("button")].filter((b) =>
      /Antigravity|Codex|Claude Code/.test(b.textContent || ""),
    );
    assert.equal(harnessBtns.length, 0, "harness headers must not invoke onSelectProvider");
  } finally {
    await view.unmount();
  }
});
