import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { afterEach, describe, test } from "node:test";

import { installLoader } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

installLoader({
  replace: {
    "/lib/i18n/index.ts": `
      const EN = { locale: "en", t: (key) => key, text: (en) => en };
      const ZH = { locale: "zh", t: (key) => key, text: (_en, zh) => zh };
      export function useTranslation() {
        return globalThis.__r2w2Locale === "zh" ? ZH : EN;
      }
      export const translateText = (en, zh) => (globalThis.__r2w2Locale === "zh" ? zh : en);
      export const getLocale = () => globalThis.__r2w2Locale ?? "en";
    `,
    "/lib/desktop/bridge/bridge-api.ts": `
      export const desktopBridge = () => globalThis.__r2w2Bridge ?? window.openprogramDesktop ?? null;
    `,
    "/lib/net/fetch-client.ts": `
      export async function jsonFetch(url, init) {
        if (globalThis.__r2w2JsonFetch) return globalThis.__r2w2JsonFetch(url, init);
        return {};
      }
      export class HttpError extends Error {}
    `,
    "/lib/net/auth/owner-auth-bootstrap.ts": `
      export async function waitForOwnerAuthBootstrap() {}
    `,
    "/lib/net/auth/owner-auth-recovery.ts": `
      export async function recoverOwnerAuth() { return false; }
    `,
    "/lib/voice/recorder.ts": `
      export class VoiceRecorder {
        async start() {
          if (globalThis.__r2w2VoiceError) throw globalThis.__r2w2VoiceError;
        }
        stop() {}
        cancel() {}
      }
    `,
    "/lib/clipboard.ts": `
      export async function copyText(value) {
        globalThis.__r2w2Copied = value;
        return true;
      }
    `,
    "/components/ui/tooltip.tsx": `
      import { createElement as h } from "react";
      export function HoverTip({ label, children }) {
        return h("span", { "data-hover-tip": "true" }, children, h("span", { "data-hover-tip-label": "true" }, label));
      }
      export function TipBody({ title, detail }) {
        return h("span", null, title, detail ? " " + detail : "");
      }
    `,
    "/components/ui/select.tsx": `
      import { createElement as h } from "react";
      export function SimpleSelect({ value, "aria-label": ariaLabel }) {
        return h("button", { type: "button", role: "combobox", "aria-label": ariaLabel, "data-value": value }, value);
      }
    `,
    "/components/ui/disclosure-motion.tsx": `
      import { createElement as h } from "react";
      export function MotionDrawer({ open, children }) {
        return open ? h("div", { "data-motion-drawer": "open" }, children) : null;
      }
      export function MorphLabel({ text }) {
        return h("span", null, text);
      }
    `,
    "/components/animated-icons/index.ts": `
      import { forwardRef, createElement as h } from "react";
      const Icon = forwardRef((props, ref) => h("svg", { ref, "data-anim-icon": "true" }));
      export const CursorClickIcon = Icon;
      export const SearchIcon = Icon;
      export const XIcon = Icon;
    `,
    "/components/solar-icons/index.ts": `
      import { createElement as h } from "react";
      export const SOLAR_BODIES = {
        "add-square": "",
        settings: "",
        folder: "",
        stars: "",
        monitor: "",
        "chat-round-line": "",
        "chat-round-dots": "",
        "text-selection": "",
        pin: "",
        "download-minimalistic": "",
        copy: "",
        "close-circle": "",
      };
      export function SolarIcon({ name, className, size }) {
        return h("svg", { "data-solar-icon": name, "data-size": String(size ?? ""), className });
      }
    `,
    "/components/center-tabs/strip/tab-favicon.tsx": `
      import { createElement as h } from "react";
      export function TabFavicon({ url }) {
        return h("img", { src: url, alt: "" });
      }
    `,
    "/components/chat/composer/icons.tsx": `
      import { createElement as h } from "react";
      export function SendIcon() { return h("svg", { "data-send-icon": "true" }); }
    `,
    "/components/annotate/annotate-toolbar.tsx": `
      import { createElement as h } from "react";
      export const TOOL_KEYS = {};
      export function ActionButton({ label, onClick, disabled, active }) {
        return h("button", { type: "button", "aria-label": label, "aria-pressed": active, disabled, onClick }, label);
      }
      export function AnnotateToolbar({ actions }) {
        return h("div", { "data-annotate-toolbar": "true" }, actions);
      }
    `,
  },
});

installDom({
  html: '<!doctype html><html data-theme="light" data-theme-mode="light"><head></head><body><div id="root"></div></body></html>',
});

Object.defineProperty(window, "innerWidth", { value: 1280, configurable: true, writable: true });
Object.defineProperty(window, "innerHeight", { value: 800, configurable: true, writable: true });
globalThis.getComputedStyle ??= () => ({ animationName: "none", getPropertyValue: () => "" });
window.getComputedStyle ??= globalThis.getComputedStyle;
globalThis.HTMLFormElement ??= window.HTMLFormElement ?? window.HTMLElement;

class FakeEventSource {
  static CLOSED = 2;
  constructor(url) {
    this.url = url;
    this.readyState = 1;
    globalThis.__r2w2EventSources?.push(this);
  }
  close() {
    this.readyState = 2;
  }
}
globalThis.EventSource = FakeEventSource;
window.EventSource = FakeEventSource;

const { createElement: h } = await import("react");
const { renderToStaticMarkup } = await import("react-dom/server");
const { default: BrowserControlPage } = await import("@/app/menu-overlay/browser-control/page");
const { default: MainMenuPage } = await import("@/app/menu-overlay/main-menu/page");
const { default: ContextMenuPage } = await import("@/app/menu-overlay/context-menu/page");
const { default: RecordingBarPage } = await import("@/app/menu-overlay/recording-bar/page");
const { default: QuickEntryPage } = await import("@/app/menu-overlay/quick-entry/page");
const { default: AgentControlPage } = await import("@/app/menu-overlay/agent-control/page");
const { default: LiveControlPage } = await import("@/app/menu-overlay/live-control/page");
const { ScreenshotOverlay } = await import("@/components/screenshot/screenshot-overlay");
const { ScreenshotPin } = await import("@/components/screenshot/screenshot-pin");
const { themeModeForId } = await import("@/app/menu-overlay/_lib/theme-mode");
const { computeLiveComposerTargetHeight, clampLiveComposerBoxWidth } = await import(
  "@/app/menu-overlay/_lib/live-composer-layout"
);
const { clampSizePill } = await import("@/components/screenshot/screenshot-overlay-helpers");
const { coveredRect, clampAnnotationLabel } = await import("@/components/agent-cursor/covered-point");

const read = (rel) => readFileSync(new URL(`../../${rel}`, import.meta.url), "utf8");
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function keyEvent(key, extra = {}) {
  const ev = new window.Event("keydown", { bubbles: true, cancelable: true });
  Object.defineProperty(ev, "key", { value: key });
  for (const [k, v] of Object.entries(extra)) {
    Object.defineProperty(ev, k, { value: v });
  }
  return ev;
}

afterEach(() => {
  globalThis.__r2w2Locale = "en";
  globalThis.__r2w2Bridge = null;
  globalThis.__r2w2JsonFetch = null;
  globalThis.__r2w2VoiceError = null;
  globalThis.__r2w2Copied = null;
  globalThis.__r2w2EventSources = [];
  delete window.openprogramDesktop;
  window.location.search = "";
  document.documentElement.dataset.theme = "light";
  document.documentElement.dataset.themeMode = "light";
});

describe("OVLY-02: /menu-overlay/browser-control shared Button, opaque surface, truncation, i18n, Escape & safe click", () => {
  test("uses shared ghost icon-sm Buttons, opaque POPOVER_SURFACE, min-w-0 truncation, zh fallback labels, Escape fold, and ignores status clicks", async () => {
    globalThis.__r2w2Locale = "zh";
    const events = [];
    let pushUpdate = null;
    window.openprogramDesktop = {
      browserControlOverlay: {
        ready() {},
        event(payload) { events.push(payload); },
        onUpdate(cb) { pushUpdate = cb; return () => {}; },
      },
    };

    const view = await render(h(BrowserControlPage));
    try {
      await view.act(() => {
        pushUpdate({
          resourceId: "page-1",
          generation: 3,
          conversationSessionId: "s-1",
          controlState: "active",
          showActions: true,
          connected: true,
          status: "Agent controlling a very long browser tab title",
          notice: "Waiting for user approval on checkout page with long status notice",
          pauseLabel: "Pause",
          showLabel: "Show actions",
          historyLabel: "History",
          pauseDisabled: false,
          resumeDisabled: true,
          showTakeover: true,
          collapsed: false,
          theme: "light",
        });
      });

      const root = view.container.querySelector('[data-browser-control="float"]');
      assert.ok(root);
      assert.match(root.className, /\bbg-popover\b/, "uses solid opaque POPOVER_SURFACE");
      assert.match(root.className, /\brounded-xl\b/, "concentric outer radius (8px + 4px = 12px)");
      assert.equal(document.documentElement.dataset.theme, "light");
      assert.equal(document.documentElement.dataset.themeMode, "light");

      // All 5 action buttons are shared <Button variant="ghost" size="icon-sm">
      const buttons = [...root.querySelectorAll("button")];
      assert.equal(buttons.length, 5);
      for (const btn of buttons) {
        assert.equal(btn.getAttribute("data-slot"), "button");
        assert.equal(btn.getAttribute("data-variant"), "ghost");
        assert.equal(btn.getAttribute("data-size"), "icon-sm");
        assert.match(btn.className, /\bshrink-0\b/);
      }

      // Status & notice truncate cleanly so right actions never clip off-screen
      const statusEl = root.querySelector("[data-browser-control-status]");
      const noticeEl = root.querySelector("[data-browser-control-notice]");
      assert.match(statusEl.className, /\bmin-w-0\b/);
      assert.match(statusEl.className, /\btruncate\b/);
      assert.match(noticeEl.className, /\bmin-w-0\b/);

      // Eye toggle carries aria-pressed and visual pressed tint
      const eyeBtn = buttons.find((b) => b.getAttribute("aria-label") === "Show actions");
      assert.equal(eyeBtn.getAttribute("aria-pressed"), "true");
      assert.match(eyeBtn.className, /aria-pressed:bg-primary\/15/);

      // Fallback dismiss & fold labels are localized in zh
      assert.ok(buttons.some((b) => b.getAttribute("aria-label") === "关闭提示"));
      assert.ok(buttons.some((b) => b.getAttribute("aria-label") === "收起"));

      // Clicking status text does NOT accidentally fold the expanded bar
      const beforeClicks = events.filter((e) => e.type === "layout" && e.collapsed === true).length;
      await view.act(() => {
        const down = new window.Event("pointerdown", { bubbles: true });
        Object.defineProperty(down, "button", { value: 0 });
        Object.defineProperty(down, "pointerId", { value: 1 });
        Object.defineProperty(down, "screenX", { value: 10 });
        Object.defineProperty(down, "screenY", { value: 10 });
        statusEl.dispatchEvent(down);
        const up = new window.Event("pointerup", { bubbles: true });
        Object.defineProperty(up, "pointerId", { value: 1 });
        Object.defineProperty(up, "screenX", { value: 10 });
        Object.defineProperty(up, "screenY", { value: 10 });
        statusEl.dispatchEvent(up);
      });
      assert.equal(
        events.filter((e) => e.type === "layout" && e.collapsed === true).length,
        beforeClicks,
        "clicking status text must not fold expanded bar",
      );

      // Pressing Escape folds the bar
      await view.act(() => {
        window.dispatchEvent(keyEvent("Escape"));
      });
      assert.equal(
        events.filter((e) => e.type === "layout" && e.collapsed === true).length,
        beforeClicks + 1,
        "Escape folds expanded bar",
      );
    } finally {
      await view.unmount();
    }
  });
});

describe("OVLY-04 & OVLY-15: ScreenshotOverlay hydration safety, clamped size pill, clipped OCR boxes & OCR states", () => {
  test("SSR renders null even when preload screenshot bridge already exists on window, avoiding React #418 and preserving light theme", async () => {
    window.openprogramDesktop = {
      screenshot: {
        frame: async () => null,
        windows: async () => [],
        painted() {},
        selecting() {},
        finish: async () => true,
        onBegin: () => () => {},
        onEnd: () => () => {},
        onRelease: () => () => {},
      },
    };
    document.documentElement.dataset.theme = "light";
    document.documentElement.dataset.themeMode = "light";

    // Server render must match client initial hydration pass (both empty)
    const ssrMarkup = renderToStaticMarkup(h(ScreenshotOverlay));
    assert.equal(ssrMarkup, "", "SSR outputs null even with bridge present on global window");

    // Client mount succeeds and leaves light theme attributes untouched
    const view = await render(h(ScreenshotOverlay));
    try {
      assert.equal(document.documentElement.dataset.theme, "light");
      assert.equal(document.documentElement.dataset.themeMode, "light");
      assert.ok(view.container.querySelector(".root"), "mounts overlay after hydration");
    } finally {
      await view.unmount();
    }
  });

  test("clampSizePill keeps dimension label inside viewport at top, left, and right edges", () => {
    const screen = { x: 0, y: 0, width: 1280, height: 800 };
    const pill = { width: 110, height: 22 };
    // Right-edge narrow selection (x=1220, w=55) must not overflow 1280
    const rightEdge = clampSizePill({ x: 1220, y: 200, width: 55, height: 140 }, pill, screen);
    assert.ok(rightEdge.x + pill.width <= screen.width - 6);
    assert.equal(rightEdge.y, 200 - 6 - 22);
    // Top-left edge (0, 0) flips inside with >= 6px clearance
    const topLeft = clampSizePill({ x: 0, y: 0, width: 80, height: 80 }, pill, screen);
    assert.equal(topLeft.inside, true);
    assert.ok(topLeft.x >= 6 && topLeft.y >= 6);
  });

  test("ScreenshotOverlay uses clean separator (no ideographic space) and exposes OCR loading/error/close/copied states", () => {
    const src = read("components/screenshot/screenshot-overlay.tsx");
    assert.doesNotMatch(src, /\u3000/, "no CJK ideographic space in English dimension pill");
    assert.match(src, /data-screenshot-ocr-boxes/);
    assert.match(src, /overflow-hidden/);
    assert.match(src, /Recognizing text/);
    assert.match(src, /Could not reach the OCR service/);
    assert.match(src, /data-copied/);
  });
});

describe("OVLY-05, OVLY-14 & OVLY-21: main-menu and context-menu themeMode sync, keyboard navigation & IME guard", () => {
  test("themeModeForId maps all dark and light theme IDs accurately", () => {
    assert.equal(themeModeForId("light"), "light");
    assert.equal(themeModeForId("beige-light"), "light");
    assert.equal(themeModeForId("aurora-light"), "light");
    assert.equal(themeModeForId("vivid-light"), "light");
    assert.equal(themeModeForId("custom-light"), "light");
    assert.equal(themeModeForId("dark"), "dark");
    assert.equal(themeModeForId("beige-dark"), "dark");
    assert.equal(themeModeForId("aurora"), "dark");
    assert.equal(themeModeForId("vivid"), "dark");
    assert.equal(themeModeForId("custom"), "dark");
  });

  test("MainMenuOverlayPage syncs data-theme + data-theme-mode, starts unhighlighted, and supports Arrow/Home/End/Space/Escape", async () => {
    const chosen = [];
    let closed = 0;
    window.location.search = "?theme=dark";
    window.openprogramDesktop = {
      mainMenu: {
        choose: (id) => chosen.push(id),
        close: () => { closed += 1; },
      },
    };

    const view = await render(h(MainMenuPage));
    try {
      assert.equal(document.documentElement.dataset.theme, "dark");
      assert.equal(document.documentElement.dataset.themeMode, "dark");

      const menu = view.container.querySelector('[role="menu"]');
      assert.equal(menu.getAttribute("aria-activedescendant"), null, "row 0 is not pre-highlighted on mouse open");

      await view.act(() => { window.dispatchEvent(keyEvent("End")); });
      assert.equal(menu.getAttribute("aria-activedescendant"), "main-menu-item-settings");

      await view.act(() => { window.dispatchEvent(keyEvent("Home")); });
      assert.equal(menu.getAttribute("aria-activedescendant"), "main-menu-item-new-tab");

      await view.act(() => { window.dispatchEvent(keyEvent(" ")); });
      assert.deepEqual(chosen, ["new-tab"]);

      await view.act(() => { window.dispatchEvent(keyEvent("Escape")); });
      assert.equal(closed, 1);
    } finally {
      await view.unmount();
    }
  });

  test("ContextMenuOverlayPage syncs themeMode, guards IME Enter, localizes empty/close labels, and aligns iconless rows", async () => {
    globalThis.__r2w2Locale = "zh";
    const chosen = [];
    const items = [
      { id: "tab:1", label: "Docs", glyph: "settings", searchPlaceholder: "搜索标签页", closeId: "close:1" },
      { id: "tab:2", label: "Mute audio" },
      { id: "tab:3", label: "Delete", danger: true },
    ];
    window.location.search = `?theme=aurora&items=${encodeURIComponent(JSON.stringify(items))}`;
    window.openprogramDesktop = {
      mainMenu: {
        choose: (id) => chosen.push(id),
        close() {},
      },
    };

    const view = await render(h(ContextMenuPage));
    try {
      assert.equal(document.documentElement.dataset.theme, "aurora");
      assert.equal(document.documentElement.dataset.themeMode, "dark");

      // IME composing Enter must NOT trigger row selection
      await view.act(() => {
        window.dispatchEvent(keyEvent("Enter", { isComposing: true }));
      });
      assert.deepEqual(chosen, [], "IME Enter must be ignored while composing");

      // Non-composing Enter selects active row
      await view.act(() => {
        window.dispatchEvent(keyEvent("Enter", { isComposing: false }));
      });
      assert.deepEqual(chosen, ["tab:1"]);

      // Localized close button in zh using inline control tier
      const closeBtn = view.container.querySelector('button[aria-label="关闭"]');
      assert.ok(closeBtn, "fallback close label localized to zh");
      assert.match(closeBtn.className, /size-\(--ui-control-inline\)/);

      // Iconless sibling row keeps a 16px spacer so labels stay aligned
      const rows = [...view.container.querySelectorAll('[role="menuitem"]')];
      assert.equal(rows.length, 3);
      assert.ok(rows[1].querySelector('span[aria-hidden="true"].w-\\[16px\\]'), "iconless row keeps 16px alignment spacer");

      // Keyboard-highlighted danger row keeps red accent tint & text
      await view.act(() => {
        window.dispatchEvent(keyEvent("ArrowDown"));
        window.dispatchEvent(keyEvent("ArrowDown"));
      });
      assert.equal(rows[2].hasAttribute("data-highlighted"), true);
      assert.match(rows[2].className, /var\(--accent-red\)/);
      assert.match(rows[2].className, /bg-\[color-mix\(in_srgb,var\(--accent-red\)_15%,transparent\)\]/);
      assert.doesNotMatch(rows[2].className, /\bbg-accent\b/);
    } finally {
      await view.unmount();
    }

    const contextSrc = read("app/menu-overlay/context-menu/page.tsx");
    assert.match(
      contextSrc,
      /data-\[highlighted\]:bg-\[color-mix\(in_srgb,var\(--accent-red\)_15%,transparent\)\] data-\[highlighted\]:text-\[var\(--accent-red\)\]/,
      "nested danger rows use danger-aware highlight classes instead of neutral bg-accent/text-text-bright",
    );
  });
});

describe("OVLY-07: /menu-overlay/recording-bar semantic colors, 340px cap, HoverTip tooltips, and localized errors", () => {
  test("uses semantic warning/error colors (never --accent-orange), caps bar at 340px, and wraps all 3 controls in HoverTip", async () => {
    const css = read("app/menu-overlay/recording-bar/recording-bar.module.css");
    assert.doesNotMatch(css, /--accent-orange/, "must not use primary-blue --accent-orange for warnings");
    assert.match(css, /--accent-yellow/);
    assert.match(css, /--destructive/);
    assert.match(css, /max-width:\s*min\(340px,\s*calc\(100vw - 48px\)\)/);
    assert.match(css, /text-overflow:\s*ellipsis/);

    globalThis.__r2w2Locale = "zh";
    globalThis.__r2w2VoiceError = Object.assign(new Error("denied"), { name: "NotAllowedError" });
    window.location.search = "?id=abcdef12&mic=1&max=600";

    const view = await render(h(RecordingBarPage));
    try {
      await view.act(async () => { await wait(10); });
      const tips = view.container.querySelectorAll('[data-hover-tip="true"]');
      assert.equal(tips.length, 3, "all 3 icon buttons wrapped in HoverTip");
      const label = view.container.querySelector(".label");
      assert.equal(label.getAttribute("data-state"), "error");
    } finally {
      await view.unmount();
    }
  });
});

describe("OVLY-08: /menu-overlay/quick-entry 600px hint visibility, listbox arrow nav, folder tint & inline chip detach", () => {
  test("keeps Enter/Esc hint visible at 600px, navigates listbox via Arrow/Home/End/Enter, tints folders, and uses 20px inline detach button", async () => {
    globalThis.__r2w2JsonFetch = async () => ({
      projects: [
        { id: "p1", name: "Alpha", path: "/repo/alpha", is_default: true },
        { id: "p2", name: "Beta", path: "/repo/beta", is_default: false },
      ],
      recent_sessions: [
        { id: "s1", title: "Fix overlays", project_id: "p2", project_name: "Beta", updated_at: 10 },
      ],
    });
    window.openprogramDesktop = {
      quickEntry: {
        getContext: async () => ({ appName: "VS Code", windowTitle: "editor.tsx" }),
        onShow: () => () => {},
        submit: async () => true,
        close() {},
        resize() {},
      },
    };

    const view = await render(h(QuickEntryPage));
    try {
      await view.act(async () => { await wait(15); });

      // Hint must NOT carry `hidden sm:inline-flex` (which hid it permanently at 600px)
      const hint = view.container.querySelector("[data-quick-entry-kbd-hint]");
      assert.ok(hint);
      assert.doesNotMatch(hint.className, /\bhidden\b/);
      assert.doesNotMatch(hint.className, /\bsm:inline-flex\b/);
      assert.match(hint.className, /\binline-flex\b/);

      // Detach button inside 24px chip uses 20px --ui-control-inline + concentric rounded-sm
      const detachBtn = view.container.querySelector('button[aria-label="Detach active app context"]');
      assert.ok(detachBtn);
      assert.match(detachBtn.className, /size-\(--ui-control-inline\)/);
      assert.match(detachBtn.className, /\brounded-sm\b/);

      // Open destination listbox and verify folder tint + keyboard navigation
      const trigger = view.container.querySelector('button[aria-haspopup="listbox"]');
      await view.act(() => { trigger.click(); });

      const listbox = view.container.querySelector('[role="listbox"]');
      assert.ok(listbox);
      const folderIcons = [...listbox.querySelectorAll('svg[data-solar-icon="folder"]')];
      assert.equal(folderIcons.length, 2);
      for (const icon of folderIcons) {
        assert.match(icon.getAttribute("class") ?? "", /text-\[var\(--folder-color\)\]/);
      }

      // End -> last option (recent session s1), then Enter selects it and closes drawer
      await view.act(() => { listbox.dispatchEvent(keyEvent("End")); });
      assert.equal(listbox.getAttribute("aria-activedescendant"), "quick-entry-dest-option-2");

      await view.act(() => { listbox.dispatchEvent(keyEvent("Home")); });
      assert.equal(listbox.getAttribute("aria-activedescendant"), "quick-entry-dest-option-0");

      await view.act(() => { listbox.dispatchEvent(keyEvent("ArrowDown")); });
      assert.equal(listbox.getAttribute("aria-activedescendant"), "quick-entry-dest-option-1");

      await view.act(() => { listbox.dispatchEvent(keyEvent("Enter")); });
      assert.match(trigger.textContent, /Beta/, "Enter selects highlighted project option");
    } finally {
      await view.unmount();
    }
  });
});

describe("OVLY-10: /menu-overlay/agent-control occludes text/cards, fixes Light-theme text contrast & clamps edge labels", () => {
  test("occludes covered HTML text/card annotations, renders uncovered ones inside masked foreignObject, and clamps edge & pin labels", async () => {
    let push = null;
    window.openprogramDesktop = {
      agentControlOverlay: {
        ready() {},
        onUpdate(cb) { push = cb; return () => {}; },
      },
    };

    const view = await render(h(AgentControlPage));
    try {
      await view.act(() => {
        push({
          margin: 16,
          width: 800,
          height: 600,
          appName: "Terminal",
          buttons: null,
          occluders: [[100, 100, 260, 160]],
          cursor: null,
          annotations: [
            { id: "t-occ", kind: "text", x: 200, y: 180, width: 120, height: 40, label: "", text: "OCCLUDED TEXT" },
            { id: "c-occ", kind: "card", x: 110, y: 110, width: 200, height: 80, label: "", title: "Hidden", text: "Behind window" },
            { id: "t-vis", kind: "text", x: 600, y: 400, width: 120, height: 40, label: "", text: "VISIBLE TEXT" },
            { id: "p-edge", kind: "pin", x: 16, y: 200, width: 0, height: 0, label: "Very Left Edge Action Target Label" },
          ],
        });
      });

      assert.equal(view.container.querySelector('[data-overlay-id="t-occ"]'), null, "occluded text is hidden");
      assert.equal(view.container.querySelector('[data-overlay-id="c-occ"]'), null, "occluded card is hidden");

      const visibleText = view.container.querySelector('[data-overlay-id="t-vis"]');
      assert.ok(visibleText, "uncovered text renders");
      assert.ok(visibleText.closest("foreignObject"), "HTML annotations live inside SVG masked foreignObject");

      const edgeLabel = view.container.querySelector('[data-overlay-id="p-edge"]');
      assert.ok(edgeLabel);
      assert.equal(edgeLabel.getAttribute("data-label-align"), "left");
      assert.equal(edgeLabel.style.transform, "none", "left-edge label switches off translateX(-50%) so it never clips");
      assert.ok(parseFloat(edgeLabel.style.left) >= 12);
      // Pin label sits cleanly clear of pin ring (y=200, radius=14 -> label bottom <= 180)
      assert.ok(parseFloat(edgeLabel.style.top) <= 160);
    } finally {
      await view.unmount();
    }

    assert.equal(coveredRect([[0, 0, 200, 200]], { x: 20, y: 20, width: 100, height: 60 }), true);
    assert.equal(coveredRect([[0, 0, 200, 200]], { x: 260, y: 260, width: 100, height: 60 }), false);
    const rightPin = clampAnnotationLabel({ kind: "pin", x: 790, y: 200, width: 0, height: 0 }, 800, 600);
    assert.equal(rightPin.align, "right");
    assert.equal(rightPin.transform, "translateX(-100%)");

    const css = read("app/menu-overlay/agent-control/agent-control.module.css");
    assert.doesNotMatch(css, /backdrop-filter/, "no disallowed glass blur on overlay cards/pills");
    assert.match(css, /\.overlayText\s*\{[^}]*color:\s*var\(--ink-on-fill\)/s, "theme-independent light ink on unbacked text");
  });
});

describe("OVLY-12: /menu-overlay/live-control neutral handoff card, responsive width, label no-drag & 340px cap", () => {
  test("renders handoff card with neutralCard (not red confirmCard), responsive max-w-[560px], label no-drag, and 340px height cap", async () => {
    const resizeCalls = [];
    window.openprogramDesktop = {
      liveControl: {
        resizeBar: (hVal) => resizeCalls.push(hVal),
        closeBar() {},
      },
    };
    globalThis.__r2w2JsonFetch = async (url, init) => {
      if (url.includes("/api/live-control/status")) {
        return {
          available: true,
          default_mode: "background",
          active: {
            id: "lc_1",
            state: "idle",
            mode: "background",
            drive_consent: false,
            planner_model: "m",
            decider_model: "m",
            task: "",
            steps: [],
            pending_confirmations: [],
          },
        };
      }
      if (url.includes("/handoffs") && init?.method === "POST") {
        return {
          handoff_id: "h_1",
          task: "Summarize this page",
          target_session_id: null,
          target_project_id: null,
          target_title: "Default",
          with_screenshot: true,
          has_screenshot: false,
          status: "draft",
          result_preview: "",
          error: null,
          fallback_notice: null,
        };
      }
      return { projects: [], recent_sessions: [] };
    };

    const view = await render(h(LiveControlPage));
    try {
      await view.act(async () => { await wait(15); });
      const hud = view.container.querySelector("[data-live-control-hud]");
      assert.ok(hud);
      assert.match(hud.className, /\bw-full\b/);
      assert.match(hud.className, /(?:^|\s)max-w-\[560px\](?:\s|$)/);
      assert.doesNotMatch(hud.className, /(?:^|\s)w-\[560px\](?:\s|$)/);

      // Open handoff card
      const handoffBtn = view.container.querySelector('button[aria-label="Hand off to Agent"]');
      await view.act(async () => {
        handoffBtn.click();
        await wait(15);
      });

      const card = view.container.querySelector("[data-handoff-card]");
      assert.ok(card, "handoff card opens");
      assert.equal(card.getAttribute("data-live-control-card"), "neutral");
      assert.match(card.className, /\bneutralCard\b/);
      assert.doesNotMatch(card.className, /\bconfirmCard\b/);

      // Every resizeBar call respects Electron's 340px MAX_HEIGHT cap
      assert.ok(resizeCalls.length > 0);
      for (const hVal of resizeCalls) {
        assert.ok(hVal <= 340, `resizeBar(${hVal}) must not exceed Electron 340px cap`);
      }

      // Pressing Escape dismisses local handoff card
      await view.act(async () => {
        window.dispatchEvent(keyEvent("Escape"));
        await wait(10);
      });
      assert.equal(view.container.querySelector("[data-handoff-card]"), null, "Escape dismisses local handoff drawer");
    } finally {
      await view.unmount();
    }

    const css = read("app/menu-overlay/live-control/live-control.module.css");
    assert.match(css, /\.hud :is\([^)]*\blabel\b[^)]*\)\s*\{\s*-webkit-app-region:\s*no-drag;/s, "checkbox label is no-drag");
    assert.match(css, /\.neutralCard\s*\{/);
    assert.match(css, /\.warnCard\s*\{/);
  });
});

describe("OVLY-18: /menu-overlay/live-composer headroom and horizontal edge clamping", () => {
  test("adds popup headroom on top of live content height (not post-settle floor) and clamps width to viewport", () => {
    // Multi-line prompt grew composer to 320px after floor settled to 184px:
    // headroom must be added to 320+12=332 -> 632px, NOT 184+300=484px!
    const height = computeLiveComposerTargetHeight({
      floor: 184,
      measuredContentHeight: 320,
      popupOpen: true,
    });
    assert.equal(height, 632);

    // Tall popup taller than 300px expands headroom further
    const tallHeight = computeLiveComposerTargetHeight({
      floor: 184,
      measuredContentHeight: 240,
      popupOpen: true,
      measuredPopupHeight: 340,
    });
    assert.equal(tallHeight, 252 + 352);

    // Horizontal width clamps inside viewport gutters
    assert.equal(clampLiveComposerBoxWidth(900, 780, 24), 732);
    assert.equal(clampLiveComposerBoxWidth(560, 900, 24), 560);
  });
});

describe("OVLY-19: /menu-overlay/screenshot-pin contain scaling, transparent backdrop, focusable toolbar & keyboard zoom", () => {
  test("uses object-fit: contain, sets transparent html/body, renders concentric close toolbar, and handles +/-/0/Esc", async () => {
    const wheelCalls = [];
    let closeCalls = 0;
    const origCreateUrl = URL.createObjectURL;
    const origRevokeUrl = URL.revokeObjectURL;
    URL.createObjectURL = () => "blob:mock-pin";
    URL.revokeObjectURL = () => {};

    window.openprogramDesktop = {
      screenshot: {
        pinImage: async () => ({ png: new Uint8Array([1, 2, 3]), width: 320, height: 200 }),
        pinDrag() {},
        pinWheel: (args) => wheelCalls.push(args),
        pinClose: () => { closeCalls += 1; },
        pinMenu() {},
      },
    };

    const view = await render(h(ScreenshotPin));
    try {
      await view.act(async () => { await wait(15); });
      assert.equal(document.documentElement.style.background, "transparent");
      assert.equal(document.body.style.background, "transparent");

      const frame = view.container.querySelector("[data-screenshot-pin]");
      assert.ok(frame);
      assert.equal(frame.getAttribute("tabindex"), "0");

      const toolbar = frame.querySelector("[data-screenshot-pin-toolbar]");
      assert.ok(toolbar);
      assert.match(toolbar.className, /\brounded-xl\b/);
      assert.match(toolbar.className, /\bp-1\b/);
      const closeBtn = toolbar.querySelector('button[data-slot="button"]');
      assert.equal(closeBtn.getAttribute("data-variant"), "ghost");
      assert.equal(closeBtn.getAttribute("data-size"), "icon-xs");

      await view.act(() => {
        window.dispatchEvent(keyEvent("+"));
        window.dispatchEvent(keyEvent("+"));
        window.dispatchEvent(keyEvent("-"));
        window.dispatchEvent(keyEvent("0"));
      });
      assert.equal(wheelCalls.length, 4);
      assert.equal(wheelCalls[0].deltaY < 0, true, "+ zooms in");
      assert.equal(wheelCalls[2].deltaY > 0, true, "- zooms out");
      assert.equal(wheelCalls[3].deltaY > 0, true, "0 resets remaining +1 zoom step");

      await view.act(() => { closeBtn.click(); });
      assert.equal(closeCalls, 1);
    } finally {
      URL.createObjectURL = origCreateUrl;
      URL.revokeObjectURL = origRevokeUrl;
      await view.unmount();
    }

    const css = read("components/screenshot/screenshot-pin.module.css");
    assert.match(css, /object-fit:\s*contain/);
    assert.doesNotMatch(css, /object-fit:\s*fill/);
  });
});
