import assert from "node:assert/strict";
import test from "node:test";
import vm from "node:vm";
import { buildSync } from "esbuild";
import { fileURLToPath } from "node:url";
import { installLoader } from "../../_support/load.mjs";
import { installDom, render } from "../../_support/dom.mjs";

installLoader({
  replace: {
    "/components/ui/radio-group.tsx":
      "import { createElement as h } from 'react'; export const RadioGroup = ({ children }) => h('div', null, children); export const RadioGroupItem = () => null;",
    "/components/ui/switch.tsx": "export const Switch = () => null;",
    "/components/ui/slider.tsx": "export const Slider = () => null;",
    "/components/ui/select.tsx": "export const SimpleSelect = () => null;",
    "/components/avatar/index.tsx": "export const Avatar = () => null; export const AvatarPicker = () => null;",
    "/components/settings/sections/desktop-attention-section.tsx": "export const DesktopAttentionSection = () => null;",
    "/lib/desktop/desktop-bridge.ts": "export const desktopBridge = () => null;",
    "/lib/desktop/bridge/bridge-api.ts": "export const desktopBridge = () => null;",
  },
});
installDom();

const { createElement: h } = await import("react");
const fontPref = await import("../../../lib/prefs/appearance/font-pref.ts");
const themePref = await import("../../../lib/prefs/appearance/theme-pref.ts");

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

function makeCookieJar() {
  const jar = new Map();
  return {
    get value() {
      return [...jar.entries()].map(([k, v]) => `${k}=${v}`).join("; ");
    },
    set value(raw) {
      const [pair] = String(raw).split(";");
      const idx = pair.indexOf("=");
      if (idx > 0) jar.set(pair.slice(0, idx).trim(), pair.slice(idx + 1).trim());
    },
    map: jar,
  };
}

test("font, tabular-nums, and chat-width mirror to localStorage and sync on cross-window storage events", async () => {
  const origDesc = Object.getOwnPropertyDescriptor(document, "cookie");
  const jar = makeCookieJar();
  Object.defineProperty(document, "cookie", {
    configurable: true,
    get: () => jar.value,
    set: (v) => { jar.value = v; },
  });

  try {
    let latest;
    function Probe() {
      const f = fontPref.useFontPref();
      const t = fontPref.useTabularNumsPref();
      const w = fontPref.useChatWidthPref();
      latest = { font: f.font, tabularNums: t.tabularNums, chatWidth: w.chatWidth };
      return null;
    }

    const view = await render(h(Probe));
    await view.act(settle);

    await view.act(async () => {
      fontPref.setFont("serif");
      fontPref.setTabularNums(true);
      fontPref.setChatWidth("full");
      await settle();
    });

    assert.equal(jar.map.get("agentic_font"), "serif");
    assert.equal(localStorage.getItem("agentic_font"), "serif");
    assert.equal(jar.map.get("agentic_tabular_nums"), "on");
    assert.equal(localStorage.getItem("agentic_tabular_nums"), "on");
    assert.equal(jar.map.get("agentic_chat_width"), "full");
    assert.equal(localStorage.getItem("agentic_chat_width"), "full");
    assert.deepEqual(latest, { font: "serif", tabularNums: true, chatWidth: "full" });
    assert.equal(document.documentElement.dataset.tabularNums, "on");
    assert.equal(document.documentElement.dataset.chatWidth, "full");
    assert.equal(document.documentElement.getAttribute("data-font"), "serif");

    const fireStorage = (key, newValue = null) =>
      window.dispatchEvent(Object.assign(new window.Event("storage"), { key, newValue }));

    // Simulate updates arriving from another window.
    await view.act(async () => {
      localStorage.setItem("agentic_font", "system");
      fireStorage("agentic_font", "system");
      localStorage.setItem("agentic_tabular_nums", "off");
      fireStorage("agentic_tabular_nums", "off");
      localStorage.setItem("agentic_chat_width", "narrow");
      fireStorage("agentic_chat_width", "narrow");
      await settle();
    });

    assert.deepEqual(latest, { font: "system", tabularNums: false, chatWidth: "narrow" });
    assert.equal(jar.map.get("agentic_font"), "system");
    assert.equal(document.documentElement.getAttribute("data-font"), "system");
    assert.equal(document.documentElement.dataset.tabularNums, undefined);
    assert.equal(document.documentElement.dataset.chatWidth, undefined);

    // Simulate storage.clear() (key === null).
    await view.act(async () => {
      localStorage.clear();
      fireStorage(null);
      await settle();
    });
    assert.deepEqual(latest, { font: "system", tabularNums: false, chatWidth: "narrow" });
    assert.equal(document.documentElement.getAttribute("data-font"), "system");
    await view.unmount();
  } finally {
    if (origDesc) Object.defineProperty(document, "cookie", origDesc);
  }
});

test("accent override updates --md-link and tabrow color notifies desktop chrome", () => {
  const chromeCalls = [];
  window.openprogramDesktop = {
    theme: {
      setChrome: (payload) => chromeCalls.push(payload),
    },
  };
  try {
    themePref.setAccentColor("#e11d48");
    assert.equal(document.documentElement.style.getPropertyValue("--accent-orange"), "#e11d48");
    assert.equal(document.documentElement.style.getPropertyValue("--md-link"), "#e11d48");

    themePref.resetAccentColor();
    assert.equal(document.documentElement.style.getPropertyValue("--accent-orange"), "");
    assert.equal(document.documentElement.style.getPropertyValue("--md-link"), "");

    chromeCalls.length = 0;
    themePref.setTabrowColor("#38bdf8");
    assert.equal(document.documentElement.style.getPropertyValue("--tabrow-seed"), "#38bdf8");
    assert.equal(chromeCalls.length, 1);
    themePref.setTabrowColor(null);
    assert.equal(document.documentElement.style.getPropertyValue("--tabrow-seed"), "");
    assert.equal(chromeCalls.length, 2);
  } finally {
    delete window.openprogramDesktop;
  }
});

test("THEME_BOOTSTRAP_SCRIPT applies backdrop attributes on boot and syncs font/width/backdrop on storage events", () => {
  const compiled = buildSync({
    entryPoints: [fileURLToPath(new URL("../../../lib/prefs/appearance/theme-bootstrap.ts", import.meta.url))],
    bundle: true,
    platform: "node",
    format: "cjs",
    write: false,
  });
  const mod = { exports: {} };
  vm.runInNewContext(compiled.outputFiles[0].text, { module: mod, exports: mod.exports });

  const values = new Map(Object.entries({
    agentic_theme_schema: "4",
    agentic_theme_style: "neutral",
    agentic_theme_mode: "light",
    "openprogram.theme.gradient": "on",
    "openprogram.welcome.codeRain": "off",
  }));
  const attrs = new Map();
  const styles = new Map();
  const handlers = {};
  const root = {
    setAttribute: (k, v) => attrs.set(k, String(v)),
    getAttribute: (k) => attrs.get(k) ?? null,
    removeAttribute: (k) => attrs.delete(k),
    style: {
      setProperty: (k, v) => styles.set(k, String(v)),
      removeProperty: (k) => styles.delete(k),
    },
  };
  const win = {
    localStorage: { getItem: (k) => values.get(k) ?? null, setItem: (k, v) => values.set(k, String(v)) },
    matchMedia: () => ({ matches: false, addEventListener: () => {} }),
    addEventListener: (k, cb) => { handlers[k] = cb; },
  };
  const doc = { documentElement: root, getElementById: () => null, cookie: "" };
  vm.runInNewContext(mod.exports.THEME_BOOTSTRAP_SCRIPT, {
    window: win,
    document: doc,
    MutationObserver: class { observe() {} },
  });

  assert.equal(attrs.get("data-backdrop"), "gradient");
  assert.equal(attrs.get("data-code-rain"), "off");

  values.set("openprogram.welcome.codeRain", "on");
  handlers.storage({ key: "openprogram.welcome.codeRain" });
  assert.equal(attrs.get("data-code-rain"), "on");
  assert.equal(attrs.get("data-backdrop"), "standard");

  values.set("agentic_font", "mono");
  handlers.storage({ key: "agentic_font" });
  assert.match(styles.get("--font-sans") ?? "", /JetBrains Mono/);
  assert.equal(attrs.get("data-font"), "mono");

  values.set("agentic_tabular_nums", "on");
  handlers.storage({ key: "agentic_tabular_nums" });
  assert.equal(attrs.get("data-tabular-nums"), "on");

  values.set("agentic_chat_width", "full");
  handlers.storage({ key: "agentic_chat_width" });
  assert.equal(attrs.get("data-chat-width"), "full");

  values.set("agentic_theme_accent", "#0ea5e9");
  handlers.storage({ key: "agentic_theme_accent" });
  assert.equal(styles.get("--md-link"), "#0ea5e9");

  values.clear();
  handlers.storage({ key: null });
  assert.equal(attrs.get("data-chat-width"), undefined);
  assert.equal(attrs.get("data-tabular-nums"), undefined);
  assert.equal(attrs.get("data-code-rain"), "off");
  assert.equal(styles.get("--md-link"), undefined);
});
