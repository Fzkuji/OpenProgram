// Regression tests for Wave B1 UI design polish (WP-UI-1, WP-UI-2, WP-UI-3):
// collapsed sidebar footer clipping/focus/hover geometry, visible semantic
// tokens on drag/focus/skeletons, RailBadge truncation, UserMenuFooter width,
// Settings quota rings / paired senders / token usage / permissions / memory,
// Resources empty card alignment, and <HoverTip> replacing native title=.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { describe, test } from "node:test";
import { fileURLToPath } from "node:url";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";
import { UI_STUBS, settle } from "../_support/provider-fixtures.mjs";

installLoader({
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "next/link": "import { createElement as h } from 'react'; export default function Link({ href, children, ...props }) { return h('a', { href, ...props }, children); }",
  },
  replace: {
    "/components/ui/tooltip.tsx": UI_STUBS["/components/ui/tooltip.tsx"],
  },
});
installDom();

const root = join(dirname(fileURLToPath(import.meta.url)), "../..");
const read = (rel) => readFileSync(join(root, rel), "utf8");

const { createElement: h } = await import("react");
const { AccessList } = await import("../../components/settings/channels/access-list.tsx");
const { catColor, TokenUsageSection } = await import("../../components/settings/token-usage/index.tsx");
const { invalidateAllSettings } = await import("../../lib/prefs/settings-cache.ts");
const { SkeletonBlock, SkeletonLine } = await import("../../components/ui/delayed-skeleton.tsx");
const { RailBadge } = await import("../../components/ui/secondary-rail.tsx");

describe("WP-UI-1: shell, collapsed footer, rails, skeletons, and tokens", () => {
  test("Sidebar shell clips without creating a horizontal scroll container", () => {
    const src = read("components/ui/sidebar.tsx");
    assert.match(src, /data-slot="sidebar-inner"[\s\S]*?\boverflow-clip\b/);
    assert.doesNotMatch(src, /data-slot="sidebar-inner"[\s\S]*?\boverflow-hidden\b/);
  });

  test("Collapsed desktop footer shrinks account trigger to 30x30 and keeps menu capped cleanly", () => {
    const css = read("app/styles/base/sidebar.css");
    assert.match(
      css,
      /\.sidebar\.collapsed \.user-menu-footer-trigger,\s*html\[data-sidebar-closed\] #sidebar \.user-menu-footer-trigger\s*\{[^}]*flex:\s*0 0 var\(--ui-list-h\);[^}]*width:\s*var\(--ui-list-h\);[^}]*padding-right:\s*3px;/,
    );
    const footer = read("components/user-menu-footer.tsx");
    assert.doesNotMatch(footer, /user-menu-footer-actions/);
    assert.match(footer, /min-w-\[272px\] w-max max-w-\[min\(320px,calc\(100vw-16px\)\)\]/);
  });

  test("Message editor drag outline and recording card focus ring use visible --accent-blue (not 9%-ink --accent)", () => {
    const editorCss = read("components/chat/messages/editing/message-editor.module.css");
    assert.match(editorCss, /outline:\s*2px solid var\(--accent-blue\);/);
    assert.doesNotMatch(editorCss, /var\(--accent\)/);

    const recCss = read("components/chat/recording/recording.module.css");
    assert.match(recCss, /outline:\s*2px solid var\(--accent-blue\);/);
    assert.doesNotMatch(recCss, /var\(--accent\)/);
  });

  test("RailBadge caps width and truncates long path disambiguators so project names stay visible", async () => {
    const view = await render(h(RailBadge, null, "fzkuji/Projects/LLM Agent Harness"));
    const badge = view.container.querySelector('[data-slot="badge"]');
    assert.ok(badge);
    assert.match(badge.className, /\bmin-w-0\b/);
    assert.match(badge.className, /\bmax-w-\[45%\]/);
    assert.match(badge.className, /\bshrink\b/);
    const inner = badge.querySelector("span.truncate");
    assert.ok(inner, "inner span carries truncate for ellipsis inside flex badge");
    assert.equal(inner.textContent, "fzkuji/Projects/LLM Agent Harness");
    await view.unmount();
  });

  test("DelayedLoading skeletons use bg-foreground/10 for dark/light contrast on raised sidebar surfaces", async () => {
    const view = await render(h("div", null, h(SkeletonBlock), h(SkeletonLine)));
    const block = view.container.querySelector('[data-slot="skeleton-block"]');
    const line = view.container.querySelector('[data-slot="skeleton-line"]');
    assert.match(block.className, /\bbg-foreground\/10\b/);
    assert.doesNotMatch(block.className, /\bbg-muted\b/);
    assert.match(line.className, /\bbg-foreground\/10\b/);
    assert.doesNotMatch(line.className, /\bbg-muted\b/);
    await view.unmount();
  });

  test("Resources empty card wraps option descriptions, aligns 8px padding, uses concentric radius and --focus-ring", () => {
    const css = read("components/session-resources/add-resource-menu.module.css");
    assert.match(css, /\.empty\s*\{[^}]*padding:\s*12px 8px 8px;[^}]*border-radius:\s*var\(--radius-2xl\);/);
    assert.match(css, /\.empty \.option small\s*\{[^}]*white-space:\s*normal;/);
    assert.match(css, /\.emptyTitle\s*\{[^}]*padding:\s*0 8px;/);
    assert.match(css, /\.emptyText\s*\{[^}]*padding:\s*0 8px;/);
    assert.match(css, /\.option:focus-visible\s*\{[^}]*outline:\s*1\.5px solid var\(--focus-ring\);/);
    assert.match(css, /\.result:focus-visible\s*\{[^}]*outline:\s*1\.5px solid var\(--focus-ring\);/);
  });
});

describe("WP-UI-2: Settings visual defects and polish", () => {
  test("Model Services quota rings widen grid tracks and keep captions within column bounds", () => {
    const card = read("components/settings/providers/status/provider-card.tsx");
    assert.match(card, /grid-cols-\[repeat\(3,54px\)\] justify-end gap-1\.5/);
    const css = read("components/settings/providers/status/status.module.css");
    assert.match(css, /\.ringUnder\s*\{[^}]*max-width:\s*100%;/);
    assert.doesNotMatch(css, /\.ringUnder\s*\{[^}]*max-width:\s*52px;/);
  });

  test("Channels AccessList does not duplicate sender user_id when display is empty or identical", async () => {
    const view = await render(
      h(AccessList, {
        onChange: () => {},
        access: [
          {
            channel: "wechat",
            account_id: "bot-1",
            pending: [
              { user_id: "same@im.wechat", display: "same@im.wechat", code: "ABCD1234" },
              { user_id: "uid-2", display: "Alice", code: "EFGH5678" },
            ],
            paired: [
              { user_id: "blank@im.wechat", display: "" },
              { user_id: "dup@im.wechat", display: "dup@im.wechat" },
            ],
          },
        ],
      }),
    );
    const cells = [...view.container.querySelectorAll('td[data-label="Sender"]')].map((td) =>
      td.textContent.trim().replace(/\s+/g, " "),
    );
    assert.deepEqual(cells, [
      "same@im.wechat",
      "Alice · uid-2",
      "blank@im.wechat",
      "dup@im.wechat",
    ]);
    await view.unmount();
  });

  test("Token Usage fixes cyclic grid label width, names unknown source, and provides >=12 distinct palette colors", async () => {
    const css = read("components/settings/token-usage/usage.module.css");
    assert.match(css, /grid-template-columns:\s*minmax\(96px,\s*min\(220px,\s*28%\)\)\s*1fr auto;/);
    assert.match(css, /\.barLabel\s*\{[^}]*max-width:\s*100%;/);

    const first12 = new Set(Array.from({ length: 12 }, (_, i) => catColor(i)));
    assert.equal(first12.size, 12, "first 12 categories must have unique colors");

    globalThis.fetch = async (url) => ({
      ok: true,
      json: async () =>
        url.startsWith("/api/usage/summary")
          ? {
              totals: { input_tokens: 100, output_tokens: 50, cache_read_tokens: 0, cache_write_tokens: 0, total_tokens: 150, cost: 0, cost_known: true, unknown_cost_events: 0, events: 1, billed_cost: 0 },
              by_model: [],
              by_kind: [{ kind: "unknown", input_tokens: 100, output_tokens: 50, total_tokens: 150, cost: 0, events: 1 }],
              by_label: [],
            }
          : { series: { unknown: [{ ts: 1700000000, total_tokens: 150, cost: 0, events: 1 }] } },
    });
    invalidateAllSettings();
    const view = await render(h(TokenUsageSection));
    await settle(view);
    const legendLabels = [...view.container.querySelectorAll(".legend > span")].map((el) => el.textContent.trim());
    assert.deepEqual(legendLabels, ["Unknown"]);
    await view.unmount();
    invalidateAllSettings();
  });

  test("Permissions Refresh uses elevated button and Memory long-label selects lift the 168px cap", () => {
    const perms = read("components/settings/permissions-settings.tsx");
    assert.match(perms, /<Button\s+variant="elevated"\s+size="sm"\s+disabled=\{access\.isFetching\}/);

    const mem = read("components/settings/memory-settings.tsx");
    assert.match(mem, /aria-label=\{text\("Write trigger", "写入时机"\)\} className="w-auto min-w-48 max-w-64"/);
    assert.match(mem, /aria-label=\{text\("Recall method", "检索方法"\)\} className="w-auto min-w-48 max-w-64"/);
  });
});

describe("WP-UI-3: HoverTip and zero-fiber ControlTips data-tip replace native HTML title= tooltips", () => {
  for (const rel of [
    "components/center-tabs/pages/terminal-page.tsx",
    "components/center-tabs/browser/toolbar/page-navigation.tsx",
    "components/center-tabs/browser/toolbar/browser-control-bar.tsx",
    "components/center-tabs/strip/center-tab-strip.tsx",
    "components/settings/providers/status/provider-rows.tsx",
  ]) {
    test(`${rel} uses <HoverTip> and has no native title= attributes on interactive controls`, () => {
      const src = read(rel);
      assert.match(src, /<HoverTip\b/);
      assert.doesNotMatch(src, /\btitle=\{/);
    });
  }

  for (const rel of [
    "components/center-tabs/strip/tab-items.tsx",
    "components/center-tabs/strip/tab-list-menu.tsx",
  ]) {
    test(`${rel} uses zero-fiber ControlTips data-tip= instead of native title= on repeated tab close buttons`, () => {
      const src = read(rel);
      assert.match(src, /\bdata-tip=\{closeLabel\}/);
      assert.doesNotMatch(src, /\btitle=\{/);
    });
  }
});
