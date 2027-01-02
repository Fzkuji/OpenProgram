// Settings → Browser: the clear-data switches need the desktop bridge and
// say so without it; clearing sends only the kinds of data chosen; the
// user's browsers found on the computer are listed with what each still needs.
import assert from "node:assert/strict";
import { afterEach, describe, test } from "node:test";
import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render } from "../_support/dom.mjs";

const SWITCH = "import { createElement as h } from 'react'; export const Switch = ({ checked, onCheckedChange, disabled, size, className, title, ...rest }) => h('button', { type: 'button', role: 'switch', 'aria-checked': String(Boolean(checked)), disabled, onClick: () => onCheckedChange?.(!checked), ...rest });";

installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
  replace: {
    // Radix Switch needs HTMLFormElement, which linkedom lacks; this keeps its role and ARIA contract.
    "/components/ui/switch.tsx": SWITCH,
    "/components/ui/checkbox.tsx": "export const Checkbox = () => null;",
    "/components/ui/confirm-dialog.tsx": "export const confirmAction = async () => true;",
    "/lib/desktop/desktop-bridge.ts": "export const desktopBridge = () => globalThis.browserBridge ?? null;",
    "/lib/desktop/bridge/bridge-api.ts": "export const desktopBridge = () => globalThis.browserBridge ?? null;",
    // The Websites section has its own test (site-rules.test.mjs).
    "/components/settings/sections/site-rules-section.tsx": "export const SiteRulesSection = () => null;",
    "/components/center-tabs/browser/browser-home-page.tsx": "export const BrowserImportDialog = () => null;",
  },
});
installDom();

const { createElement: h } = await import("react");
const { BrowserSettings } = await import("../../components/settings/sections/browser-settings.tsx");

const { invalidateAllSettings } = await import("../../lib/prefs/settings-cache.ts");

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

const TOKEN = { key: "computer_use.chrome_extension_token", group: "Computer use", label: "Playwright Extension token", widget: "text", apply: "live", set: false };

function serveBrowsers(browsers) {
  globalThis.fetch = async (url) => {
    if (url === "/api/features") return new Response(JSON.stringify({ schema: 3, groups: [], features: [], browsers }), { status: 200 });
    if (url.startsWith("/api/settings")) return new Response(JSON.stringify({ settings: [TOKEN] }), { status: 200 });
    throw new Error(`unexpected fetch ${url}`);
  };
}

afterEach(() => { document.body.innerHTML = ""; invalidateAllSettings(); });

describe("browser settings", () => {
  test("without the desktop bridge the clear-data switches are off limits and say why", async () => {
    globalThis.browserBridge = null;
    const view = await render(h(BrowserSettings));
    for (const label of ["Browsing history", "Cookies"]) {
      const control = view.container.querySelector(`[aria-label="${label}"]`);
      assert.equal(control.getAttribute("role"), "switch");
      assert.equal(control.disabled, true);
    }
    assert.match(view.container.textContent, /available in the desktop app/);
    assert.match(view.container.textContent, /Bookmarks are not removed\./);
    await view.unmount();
  });

  test("clearing sends only the selected kinds of data and reports the result", async () => {
    const cleared = [];
    globalThis.browserBridge = { browserData: { clear: async (what) => { cleared.push(what); return { ok: true }; } } };
    const view = await render(h(BrowserSettings));
    await view.act(() => view.container.querySelector('[aria-label="Cookies"]').click());
    const clear = [...view.container.querySelectorAll("button")].find((b) => b.textContent === "Clear data");
    await view.act(async () => { clear.click(); await settle(); });
    assert.deepEqual(cleared, [{ history: true, cookies: false }]);
    assert.equal(view.container.querySelector('[role="status"]').textContent, "Selected browsing data was cleared.");
    globalThis.browserBridge = null;
    await view.unmount();
  });

  test("the user's browsers are listed with the extension each has or where to get it", async () => {
    globalThis.browserBridge = null;
    serveBrowsers([
      { name: "chrome", label: "Google Chrome", engine: "chromium", ready: true, store_url: "" },
      { name: "edge", label: "Microsoft Edge", engine: "chromium", ready: false, store_url: "https://chromewebstore.google.com/detail/x" },
      { name: "safari", label: "Safari", engine: "safari", ready: true, store_url: "" },
    ]);
    const view = await render(h(BrowserSettings));
    await view.act(settle);
    const text = view.container.textContent;
    assert.match(text, /Your browsers/);
    assert.match(text, /Google ChromeExtension installed/);
    assert.match(text, /Microsoft EdgeExtension not installed/);
    assert.match(text, /SafariReady/);
    const link = view.container.querySelector('a[href="https://chromewebstore.google.com/detail/x"]');
    assert.equal(link.textContent, "Get the extension");
    assert.equal(link.getAttribute("target"), "_blank");
    assert.equal(view.container.querySelector('[aria-label="Playwright Extension token"]').getAttribute("type"), "password");
    await view.unmount();
  });

  test("with no browser found the section is left out", async () => {
    globalThis.browserBridge = null;
    serveBrowsers([]);
    const view = await render(h(BrowserSettings));
    await view.act(settle);
    assert.doesNotMatch(view.container.textContent, /Your browsers/);
    await view.unmount();
  });
});
