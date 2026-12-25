// Focused unit tests for Domain 06 (Settings UI) fixes:
// - SET-07: Routing overview `ago()` guards invalid / epoch-zero timestamps
// - SET-10: Settings SecondaryRail search filters all 17 subpages by EN/ZH title & keywords
// - SET-15: Token Usage zero-spend chart ticks render a single baseline tick (never 3× "<$0.01")
// - SET-17: Keyboard shortcuts search matches English modifier/key aliases on macOS
// - SET-22: Remote OpenProgram machines disambiguate duplicate names with host or short ID
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { describe, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";

installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
});

const { ago } = await import("../../components/settings/providers/routing-overview.tsx");
const { computeYAxisTicks } = await import("../../components/settings/token-usage/stacked-bar-chart.tsx");
const { fmtCost } = await import("../../components/settings/token-usage/index.tsx");
const { matchesShortcutQuery } = await import("../../components/settings/sections/keyboard-search.ts");
const { filterSettingsGroups, SETTINGS_TAB_KEYWORDS } = await import("../../components/settings/settings-nav-search.ts");
const { summary } = await import("../../components/settings/machines-settings.tsx");

const enText = (en) => en;
const zhText = (_en, zh) => zh;

describe("SET-07: routing overview ago() timestamp guard", () => {
  test("returns empty string for zero, negative, or non-finite timestamps (never 20809 d ago)", () => {
    const now = 1_797_900_000;
    assert.equal(ago(now, 0, enText), "");
    assert.equal(ago(now, -5, enText), "");
    assert.equal(ago(now, Number.NaN, enText), "");
    assert.equal(ago(now, Number.POSITIVE_INFINITY, enText), "");
    assert.equal(ago(Number.NaN, now - 10, enText), "");
  });

  test("formats valid recent and historical timestamps accurately", () => {
    const now = 1_797_900_000;
    assert.equal(ago(now, now - 15, enText), "just now");
    assert.equal(ago(now, now - 300, enText), "5 min ago");
    assert.equal(ago(now, now - 7_200, enText), "2 h ago");
    assert.equal(ago(now, now - 3 * 86_400, enText), "3 d ago");
  });
});

describe("SET-15 & SET-02: zero-spend stacked bar chart ticks & SVG font tokens", () => {
  test("all-zero spend produces a single $0.00 baseline tick instead of duplicate <$0.01 labels", () => {
    const { scaleMax, hasActivity, yTicks } = computeYAxisTicks(0, null, 160, 14, fmtCost);
    assert.equal(hasActivity, false);
    assert.equal(scaleMax, 1);
    assert.equal(yTicks.length, 1);
    assert.deepEqual(yTicks[0], { y: 174, val: 0, label: "$0.00" });
    assert.ok(yTicks.every((t) => !t.label.includes("<$0.01")));
  });

  test("positive spend or positive reference line produces 4 evenly spaced y-axis ticks", () => {
    const { scaleMax, hasActivity, yTicks } = computeYAxisTicks(9, null, 150, 14, fmtCost);
    assert.equal(hasActivity, true);
    assert.equal(scaleMax, 9);
    assert.equal(yTicks.length, 4);
    assert.deepEqual(yTicks.map((t) => t.label), ["$0.00", "$3.00", "$6.00", "$9.00"]);

    const withLine = computeYAxisTicks(0, 6, 150, 14, fmtCost);
    assert.equal(withLine.hasActivity, true);
    assert.deepEqual(withLine.yTicks.map((t) => t.label), ["$0.00", "$2.00", "$4.00", "$6.00"]);
  });

  test("StackedBarChart SVG labels use var(--fs-2xs) with zero literal fontSize=10/11", () => {
    const src = readFileSync(new URL("../../components/settings/token-usage/stacked-bar-chart.tsx", import.meta.url), "utf8");
    assert.doesNotMatch(src, /fontSize="1[01]"/);
    assert.match(src, /fontSize="var\(--fs-2xs\)"/);
  });
});

describe("SET-17: macOS keyboard shortcut search aliases", () => {
  const paletteAction = { id: "app.commandPalette", title: { en: "Command Palette", zh: "命令面板" } };
  const cmdK = [[{ key: "k", cmd: true }]];
  const optShiftTab = [[{ key: "tab", alt: true, shift: true }]];
  const ctrlEnter = [[{ key: "enter", ctrl: true }]];
  const escAction = [[{ key: "escape" }]];

  test("matches English modifier and key aliases on macOS", () => {
    for (const q of ["cmd", "command", "cmd+k", "⌘", "⌘k"]) {
      assert.equal(matchesShortcutQuery(paletteAction, cmdK, "mac", q), true, `expected "${q}" to match Cmd+K`);
    }
    for (const q of ["opt", "option", "alt", "shift", "tab", "opt+shift+tab"]) {
      assert.equal(matchesShortcutQuery(paletteAction, optShiftTab, "mac", q), true, `expected "${q}" to match Opt+Shift+Tab`);
    }
    for (const q of ["ctrl", "control", "enter", "return", "ctrl+enter"]) {
      assert.equal(matchesShortcutQuery(paletteAction, ctrlEnter, "mac", q), true, `expected "${q}" to match Ctrl+Enter`);
    }
    for (const q of ["esc", "escape"]) {
      assert.equal(matchesShortcutQuery(paletteAction, escAction, "mac", q), true, `expected "${q}" to match Escape`);
    }
    assert.equal(matchesShortcutQuery(paletteAction, cmdK, "mac", "opt+z"), false);
  });
});

describe("SET-10: Settings SecondaryRail search across all 17 subpages", () => {
  const GROUPS = [
    {
      label: "Personal",
      tabs: [
        { id: "general", href: "/settings/general", label: "General" },
        { id: "permissions", href: "/settings/permissions", label: "Permissions" },
        { id: "features", href: "/settings/features", label: "Features" },
        { id: "appearance", href: "/settings/appearance", label: "Appearance" },
        { id: "keyboard", href: "/settings/keyboard", label: "Keyboard" },
      ],
    },
    {
      label: "Models and abilities",
      tabs: [
        { id: "providers", href: "/settings/providers", label: "Providers" },
        { id: "usage", href: "/settings/usage", label: "Token Usage" },
        { id: "harnesses", href: "/settings/harnesses", label: "Third-Party Clients" },
        { id: "hooks", href: "/settings/hooks", label: "Hooks" },
        { id: "memory", href: "/settings/memory", label: "Memory" },
        { id: "search", href: "/settings/search", label: "Search" },
        { id: "voice", href: "/settings/voice", label: "Voice" },
      ],
    },
    {
      label: "Computers and connections",
      tabs: [
        { id: "machines", href: "/settings/machines", label: "Devices" },
        { id: "shares", href: "/settings/shares", label: "Shared links" },
        { id: "browser", href: "/settings/browser", label: "Browser" },
        { id: "channels", href: "/settings/channels", label: "Channels" },
      ],
    },
    {
      label: "Data",
      tabs: [
        { id: "import", href: "/settings/import", label: "Import" },
        { id: "backup", href: "/settings/backup", label: "Backup" },
        { id: "storage", href: "/settings/storage", label: "Storage" },
        { id: "versions", href: "/settings/versions", label: "Versions" },
      ],
    },
  ];

  const ids = (q) => filterSettingsGroups(GROUPS, q).flatMap((g) => g.tabs.map((t) => t.id));

  test("the page's tabs, this list and the keywords name the same subpages", () => {
    const layout = readFileSync(new URL("../../components/settings/settings-tabs-layout.tsx", import.meta.url), "utf8");
    const tabs = [...layout.matchAll(/id: "(\w+)" as const, href: "([^"]+)"/g)].map(([, id, href]) => [id, href]);
    assert.deepEqual(tabs, GROUPS.flatMap((g) => g.tabs.map((t) => [t.id, t.href])));
    assert.deepEqual(Object.keys(SETTINGS_TAB_KEYWORDS).sort(), ids("").sort());
  });

  test("returns all 20 subpages when query is blank and narrows by EN & ZH keywords", () => {
    assert.equal(ids("").length, 20);
    assert.deepEqual(ids("PreToolUse"), ["hooks"]);
    assert.deepEqual(ids("redact"), ["providers"]);
    assert.deepEqual(ids("usage limit"), ["providers"]);
    assert.deepEqual(ids("摘要"), ["providers"]);
    assert.deepEqual(ids("acp"), ["harnesses"]);
    assert.deepEqual(ids("restore"), ["backup"]);
    assert.deepEqual(ids("磁盘"), ["storage"]);
    assert.ok(ids("sandbox").includes("permissions"), "sandbox maps to Permissions");
    assert.ok(ids("沙箱").includes("permissions"), "Chinese 沙箱 maps to Permissions");
    assert.ok(ids("css").includes("appearance"), "css maps to Appearance");
    assert.ok(ids("proxy").includes("providers"), "proxy maps to Providers");
    assert.ok(ids("port").includes("general"), "port maps to General");
    assert.ok(ids("快捷键").includes("keyboard"), "Chinese 快捷键 maps to Keyboard");
    assert.deepEqual(ids("nonexistent-xyz-999"), []);
  });
});

describe("SET-22: remote device summary disambiguation", () => {
  test("includes endpoint host or short ID so two identically named remote machines stay distinct", () => {
    const omenLan = {
      id: "remote-a1b2c3d4e5",
      name: "Omen",
      connection: { kind: "openprogram", label: "OpenProgram", known: true, where: "https://192.168.1.42:18100" },
    };
    const omenTs = {
      id: "remote-f6g7h8i9j0",
      name: "Omen",
      connection: { kind: "openprogram", label: "OpenProgram", known: true, where: "https://omen.tail99.ts.net:18100" },
    };
    const omenNoWhere = {
      id: "remote-99887766",
      name: "Omen",
      connection: { kind: "openprogram", label: "OpenProgram", known: true, where: "" },
    };
    const s1 = summary(omenLan, [], "en", enText);
    const s2 = summary(omenTs, [], "en", enText);
    const s3 = summary(omenNoWhere, [], "zh", zhText);
    assert.notEqual(s1, s2);
    assert.match(s1, /Another OpenProgram · 192\.168\.1\.42:18100/);
    assert.match(s2, /Another OpenProgram · omen\.tail99\.ts\.net:18100/);
    assert.match(s3, /另一台 OpenProgram · remote-9/);
  });
});
