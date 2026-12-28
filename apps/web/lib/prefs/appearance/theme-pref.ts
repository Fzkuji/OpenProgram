/**
 * 主题偏好（客户端）。结构对照 font-pref.ts：
 * localStorage 持久化 + 模块级订阅者，SSR 安全。
 *
 * Appearance 是 Obsidian 式四层：明暗模式、命名主题包、强调色、
 * 可选 CSS overlay。这里负责往 <html> 上打 data-theme / data-custom-css
 * 以及强调色 token 覆盖。
 *
 * 字体用 cookie 是因为 SSR 要在首帧就把 font-family 内联进去；主题不需要，
 * 因为 :root 兜底取值就是默认外观（neutral 的深色），首帧不会白屏，
 * layout.tsx 的 pre-paint 脚本在 React 水合前就把属性打上了。
 */
"use client";

import { useEffect, useState } from "react";

import {
  accentOverrideTokens,
  coerceAccentColor,
  coerceThemeMode,
  coerceThemeStyle,
  CUSTOM_CSS_TEMPLATE,
  normalizeAccentHex,
  DEFAULT_THEME_MODE,
  DEFAULT_THEME_STYLE,
  isThemeId,
  migrateAppearancePreferences,
  rewriteCustomCssForOverlay,
  resolveThemePreference,
  THEME_DEFAULT_ACCENTS,
  type ThemeId,
  type ThemeMode,
  type ThemeStyle,
} from "./theme-config";

export {
  ACCENT_PRESETS,
  CUSTOM_CSS_TEMPLATE,
  DEFAULT_TABROW_COLOR,
  TABROW_COLOR_PRESETS,
  DEFAULT_THEME_MODE,
  DEFAULT_THEME_STYLE,
  isThemeId,
  THEME_DEFAULT_ACCENTS,
  THEME_IDS,
  THEME_MODES,
  THEME_STYLES,
  THEME_STYLE_PAIRS,
} from "./theme-config";
export type { ResolvedThemeMode, ThemeId, ThemeMode, ThemeStyle } from "./theme-config";

export const LEGACY_THEME_STORAGE_KEY = "agentic_theme";
export const THEME_STYLE_STORAGE_KEY = "agentic_theme_style";
export const THEME_MODE_STORAGE_KEY = "agentic_theme_mode";
export const ACCENT_STORAGE_KEY = "agentic_theme_accent";
export const TABROW_COLOR_STORAGE_KEY = "agentic_tabrow_color";
export const CUSTOM_CSS_STORAGE_KEY = "agentic_custom_css";
export const CUSTOM_CSS_ENABLED_STORAGE_KEY = "agentic_custom_css_enabled";

function storageGet(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

function storageSet(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // Theme changes still apply for this document when persistence is blocked.
  }
}

/**
 * 向后兼容：schema 2 及更早版本只保存组合后的 agentic_theme。
 * schema 3 将它一次性拆成颜色风格与明暗模式，随后分别持久化。
 * Custom 不再是第四套皮肤：存量 custom / custom-light 迁到默认风格，
 * 有保存的 CSS 则打开 overlay。
 * schema 4 把默认风格从 beige 换成 neutral：之前的首次启动会把默认值
 * beige 写进存储，分不出是不是用户自己选的，所以存量 beige 一次性改成 neutral。
 */
const SCHEMA_KEY = "agentic_theme_schema";
const SCHEMA_VERSION = "4";

/** 存量值迁移，幂等。模块加载和 pre-paint 脚本各跑一次都安全。 */
export function migrateLegacyThemePreferences(): void {
  if (typeof window === "undefined") return;
  if (storageGet(SCHEMA_KEY) !== SCHEMA_VERSION && storageGet(THEME_STYLE_STORAGE_KEY) === "beige") {
    storageSet(THEME_STYLE_STORAGE_KEY, "neutral");
  }
  const next = migrateAppearancePreferences({
    schema: storageGet(SCHEMA_KEY),
    style: storageGet(THEME_STYLE_STORAGE_KEY),
    mode: storageGet(THEME_MODE_STORAGE_KEY),
    legacy: storageGet(LEGACY_THEME_STORAGE_KEY),
    customCss: storageGet(CUSTOM_CSS_STORAGE_KEY),
    customCssEnabled: storageGet(CUSTOM_CSS_ENABLED_STORAGE_KEY),
    accent: storageGet(ACCENT_STORAGE_KEY),
  });
  const storedStyle = storageGet(THEME_STYLE_STORAGE_KEY);
  const storedMode = storageGet(THEME_MODE_STORAGE_KEY);
  if (storageGet(SCHEMA_KEY) !== SCHEMA_VERSION || !storedStyle || !storedMode) {
    if (!storedStyle || storedStyle === "custom") {
      storageSet(THEME_STYLE_STORAGE_KEY, next.style);
    }
    if (!storedMode) {
      storageSet(THEME_MODE_STORAGE_KEY, next.mode);
    }
    storageSet(SCHEMA_KEY, SCHEMA_VERSION);
  }
  if (storageGet(THEME_STYLE_STORAGE_KEY) === "custom") {
    storageSet(THEME_STYLE_STORAGE_KEY, next.style);
  }
  storageSet(CUSTOM_CSS_ENABLED_STORAGE_KEY, next.customCssEnabled ? "1" : "0");
  currentStyle = next.style;
  currentMode = next.mode;
  currentAccent = next.accent;
  currentCssEnabled = next.customCssEnabled;
  currentCustomCss = storageGet(CUSTOM_CSS_STORAGE_KEY) ?? "";
}

/** Resolved theme already stamped on <html>; desktop child surfaces forward it. */
export function activeThemeId(): ThemeId | undefined {
  if (typeof document === "undefined") return undefined;
  const value = document.documentElement.dataset.theme;
  return isThemeId(value) ? value : undefined;
}

/** The desktop App reports the OS appearance itself; see theme.systemDark in its preload. */
function currentSystemDark(): boolean {
  if (typeof window === "undefined") return false;
  try {
    const value = window.openprogramDesktop?.theme?.systemDark?.();
    if (typeof value === "boolean") return value;
  } catch { /* Fall back to the media query. */ }
  return window.matchMedia("(prefers-color-scheme: dark)").matches;
}

export function resolvedThemeId(
  style: ThemeStyle = currentStyle,
  mode: ThemeMode = currentMode,
  systemDark = currentSystemDark(),
): ThemeId {
  return resolveThemePreference(style, mode, systemDark).theme;
}

export function packageAccent(style?: ThemeStyle, mode?: ThemeMode): string {
  return THEME_DEFAULT_ACCENTS[resolvedThemeId(style, mode)];
}

function setRootAttr(el: HTMLElement, name: string, value: string): boolean {
  if (el.getAttribute(name) === value) return false;
  el.setAttribute(name, value);
  return true;
}

function removeRootAttr(el: HTMLElement, name: string): boolean {
  if (el.getAttribute(name) === null) return false;
  el.removeAttribute(name);
  return true;
}

function setRootProp(root: CSSStyleDeclaration, name: string, value: string): void {
  if (typeof root.getPropertyValue === "function" && root.getPropertyValue(name) === value) return;
  root.setProperty(name, value);
}

function removeRootProp(root: CSSStyleDeclaration, name: string): void {
  if (typeof root.getPropertyValue === "function" && !root.getPropertyValue(name)) return;
  root.removeProperty(name);
}

function suppressThemeTransitions(): void {
  if (typeof requestAnimationFrame !== "function" || typeof document === "undefined") return;
  const root = document.documentElement;
  if (root.getAttribute("data-theme-switching") === "") return;
  root.setAttribute("data-theme-switching", "");
  requestAnimationFrame(() => {
    requestAnimationFrame(() => {
      root.removeAttribute("data-theme-switching");
    });
  });
}

let lastNotifiedChromeKey = "";

/** 把偏好解析成实际要打在 <html> 上的主题 id。 */
export function applyTheme(style: ThemeStyle, mode: ThemeMode, source = "apply"): void {
  if (typeof document === "undefined") return;
  const root = document.documentElement;
  const previousTheme = root.getAttribute("data-theme");
  const resolved = resolveThemePreference(style, mode, currentSystemDark());
  const nextCustomCss = currentCssEnabled && getCustomCss().trim();
  const themeChanged = previousTheme !== resolved.theme
    || root.getAttribute("data-theme-style") !== style
    || root.getAttribute("data-theme-mode") !== resolved.resolvedMode;
  if (previousTheme !== null && previousTheme !== resolved.theme) {
    suppressThemeTransitions();
  }
  if (themeChanged) {
    setRootAttr(root, "data-theme", resolved.theme);
    setRootAttr(root, "data-theme-style", style);
    setRootAttr(root, "data-theme-mode", resolved.resolvedMode);
  }
  if (nextCustomCss) setRootAttr(root, "data-custom-css", "on");
  else removeRootAttr(root, "data-custom-css");
  if (storageGet(LEGACY_THEME_STORAGE_KEY) !== resolved.theme) {
    storageSet(LEGACY_THEME_STORAGE_KEY, resolved.theme);
  }
  applyAccentColor(currentAccent);
  applyTabrowColor(currentTabrowColor);
  notifyDesktopChrome(resolved.theme, style, mode);
  if (themeChanged || source !== "system") {
    traceThemeEvent(source, previousTheme);
  }
}

/** Diagnostic snapshot only; never writes an appearance preference. */
export function traceThemeEvent(source: string, previousTheme?: string | null): void {
  try {
    window.openprogramDesktop?.theme?.trace?.({ source, previousTheme,
      theme: document.documentElement.getAttribute("data-theme"),
      style: coerceThemeStyle(storageGet(THEME_STYLE_STORAGE_KEY)),
      mode: coerceThemeMode(storageGet(THEME_MODE_STORAGE_KEY)),
      storedMode: storageGet(THEME_MODE_STORAGE_KEY), systemDark: currentSystemDark() });
  } catch { /* Diagnostics must not affect appearance or message submission. */ }
}

function applyAccentColor(hex: string | null): void {
  if (typeof document === "undefined") return;
  const tokens = hex ? accentOverrideTokens(hex) : null;
  const root = document.documentElement.style;
  if (!tokens) {
    removeRootProp(root, "--accent-orange");
    removeRootProp(root, "--accent-fill");
    removeRootProp(root, "--accent-orange-hover");
    removeRootProp(root, "--md-link");
    return;
  }
  setRootProp(root, "--accent-orange", tokens["--accent-orange"]);
  setRootProp(root, "--accent-fill", tokens["--accent-fill"]);
  setRootProp(root, "--accent-orange-hover", tokens["--accent-orange-hover"]);
  setRootProp(root, "--md-link", tokens["--accent-orange"]);
}

/** Vivid's tab-strip colour: an inline --tabrow-seed on <html>; none = base/desktop-chrome.css default. */
function applyTabrowColor(hex: string | null): void {
  if (typeof document === "undefined") return;
  const root = document.documentElement.style;
  if (hex) setRootProp(root, "--tabrow-seed", hex);
  else removeRootProp(root, "--tabrow-seed");
}

function notifyDesktopChrome(
  theme: ThemeId,
  style: ThemeStyle,
  mode: ThemeMode,
): void {
  const desktop = window.openprogramDesktop;
  if (!desktop?.theme?.setChrome) return;
  const chromeKey = [
    theme,
    style,
    mode,
    currentAccent ?? "",
    currentTabrowColor ?? "",
    currentCssEnabled ? "1" : "0",
    currentCustomCss,
  ].join("|");
  if (chromeKey === lastNotifiedChromeKey) return;
  lastNotifiedChromeKey = chromeKey;
  let backgroundColor: string | undefined;
  try {
    backgroundColor = getComputedStyle(document.documentElement)
      .getPropertyValue("--bg-primary")
      .trim() || undefined;
  } catch {
    backgroundColor = undefined;
  }
  desktop.theme.setChrome({
    theme,
    style,
    mode,
    backgroundColor,
    accentColor: currentAccent ?? undefined,
  });
}

type ThemePreferences = {
  style: ThemeStyle;
  mode: ThemeMode;
  accent: string | null;
  tabrowColor: string | null;
  customCss: string;
  customCssEnabled: boolean;
};
const subscribers = new Set<(preferences: ThemePreferences) => void>();
let currentStyle: ThemeStyle = DEFAULT_THEME_STYLE;
let currentMode: ThemeMode = DEFAULT_THEME_MODE;
let currentAccent: string | null = null;
let currentTabrowColor: string | null = null;
let currentCustomCss = "";
let currentCssEnabled = false;

function notify(): void {
  const preferences: ThemePreferences = {
    style: currentStyle,
    mode: currentMode,
    accent: currentAccent,
    tabrowColor: currentTabrowColor,
    customCss: currentCustomCss,
    customCssEnabled: currentCssEnabled,
  };
  subscribers.forEach((subscriber) => subscriber(preferences));
}

export function setThemeStyle(next: ThemeStyle): void {
  currentStyle = next;
  if (typeof window !== "undefined") {
    storageSet(THEME_STYLE_STORAGE_KEY, next);
    applyTheme(currentStyle, currentMode, "settings-style");
  }
  notify();
}

export function setThemeMode(next: ThemeMode): void {
  currentMode = next;
  if (typeof window !== "undefined") {
    storageSet(THEME_MODE_STORAGE_KEY, next);
    applyTheme(currentStyle, currentMode, "settings-mode");
  }
  notify();
}

export function setAccentColor(next: string | null): void {
  currentAccent = coerceAccentColor(next);
  if (typeof window !== "undefined") {
    storageSet(ACCENT_STORAGE_KEY, currentAccent ?? "");
    applyTheme(currentStyle, currentMode, "settings-accent");
  }
  notify();
}

export function setTabrowColor(next: string | null): void {
  currentTabrowColor = normalizeAccentHex(next);
  if (typeof window !== "undefined") {
    storageSet(TABROW_COLOR_STORAGE_KEY, currentTabrowColor ?? "");
    applyTabrowColor(currentTabrowColor);
    notifyDesktopChrome(resolvedThemeId(currentStyle, currentMode), currentStyle, currentMode);
  }
  notify();
}

export function resetAccentColor(): void {
  setAccentColor(null);
}

/* ---- 用户自定义 CSS overlay（Obsidian snippets）----------------- */

/** 注入/更新 <style id="user-custom-css">。未启用或空串则移除。 */
export function applyCustomCss(css: string, enabled = currentCssEnabled): void {
  if (typeof document === "undefined") return;
  const id = "user-custom-css";
  let el = document.getElementById(id) as HTMLStyleElement | null;
  if (!enabled || !css.trim()) {
    el?.remove();
    removeRootAttr(document.documentElement, "data-custom-css");
    return;
  }
  setRootAttr(document.documentElement, "data-custom-css", "on");
  if (!el) {
    el = document.createElement("style");
    el.id = id;
    // 挂在 </head> 末尾：排在所有主题 import 之后，同优先级下后来者胜。
    document.head.appendChild(el);
  }
  const rewritten = rewriteCustomCssForOverlay(css);
  if (el.textContent !== rewritten) el.textContent = rewritten;
}

export function getCustomCss(): string {
  if (typeof window === "undefined") return "";
  return storageGet(CUSTOM_CSS_STORAGE_KEY) ?? "";
}

export function setCustomCss(css: string): void {
  currentCustomCss = css;
  if (typeof window !== "undefined") {
    storageSet(CUSTOM_CSS_STORAGE_KEY, css);
    applyCustomCss(css, currentCssEnabled);
    notifyDesktopChrome(resolvedThemeId(currentStyle, currentMode), currentStyle, currentMode);
  }
  notify();
}

export function setCustomCssEnabled(enabled: boolean): void {
  currentCssEnabled = enabled;
  if (typeof window !== "undefined") {
    storageSet(CUSTOM_CSS_ENABLED_STORAGE_KEY, enabled ? "1" : "0");
    applyCustomCss(getCustomCss(), enabled);
    applyTheme(currentStyle, currentMode, "settings-css");
  }
  notify();
}

/** 主题 + 强调色 + 自定义 CSS overlay 的读写 hook。挂载时从 localStorage 同步一次。 */
export function useThemePref() {
  const [style, setStyleState] = useState<ThemeStyle>(currentStyle);
  const [mode, setModeState] = useState<ThemeMode>(currentMode);
  const [resolvedMode, setResolvedMode] = useState(() =>
    resolveThemePreference(currentStyle, currentMode, currentSystemDark()).resolvedMode,
  );
  const [accent, setAccentState] = useState<string | null>(currentAccent);
  const [tabrowColor, setTabrowColorState] = useState<string | null>(currentTabrowColor);
  const [customCss, setCustomCssState] = useState(currentCustomCss);
  const [customCssEnabled, setCustomCssEnabledState] = useState(currentCssEnabled);

  useEffect(() => {
    migrateLegacyThemePreferences();
    currentStyle = coerceThemeStyle(storageGet(THEME_STYLE_STORAGE_KEY));
    currentMode = coerceThemeMode(storageGet(THEME_MODE_STORAGE_KEY));
    currentAccent = coerceAccentColor(storageGet(ACCENT_STORAGE_KEY));
    currentTabrowColor = normalizeAccentHex(storageGet(TABROW_COLOR_STORAGE_KEY));
    currentCustomCss = getCustomCss();
    currentCssEnabled = storageGet(CUSTOM_CSS_ENABLED_STORAGE_KEY) === "1";
    applyTheme(currentStyle, currentMode, "settings-mount");
    applyCustomCss(currentCustomCss, currentCssEnabled);
    setStyleState(currentStyle);
    setModeState(currentMode);
    setResolvedMode(resolveThemePreference(currentStyle, currentMode, currentSystemDark()).resolvedMode);
    setAccentState(currentAccent);
    setTabrowColorState(currentTabrowColor);
    setCustomCssState(currentCustomCss);
    setCustomCssEnabledState(currentCssEnabled);

    let lastResolvedMode = resolveThemePreference(currentStyle, currentMode, currentSystemDark()).resolvedMode;
    const sub = (preferences: ThemePreferences) => {
      const nextResolved = resolveThemePreference(preferences.style, preferences.mode, currentSystemDark()).resolvedMode;
      lastResolvedMode = nextResolved;
      setStyleState(preferences.style);
      setModeState(preferences.mode);
      setResolvedMode(nextResolved);
      setAccentState(preferences.accent);
      setTabrowColorState(preferences.tabrowColor);
      setCustomCssState(preferences.customCss);
      setCustomCssEnabledState(preferences.customCssEnabled);
    };
    subscribers.add(sub);

    // 'auto' 时跟随系统明暗切换。
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    const onSystemChange = () => {
      if (currentMode !== "auto") return;
      const resolved = currentSystemDark() ? "dark" : "light";
      const domMode = document.documentElement.getAttribute("data-theme-mode");
      // The pre-paint script hears the same change and may have applied it already.
      if (domMode !== resolved) {
        applyTheme(currentStyle, currentMode, "system");
      }
      if (lastResolvedMode === resolved) return;
      lastResolvedMode = resolved;
      setResolvedMode(resolved);
      notify();
    };
    mq.addEventListener("change", onSystemChange);
    const stopDesktopSystem = window.openprogramDesktop?.theme?.onSystemChange?.(onSystemChange);

    const onStorage = (event: StorageEvent) => {
      if (
        event.key === null
        || event.key === THEME_STYLE_STORAGE_KEY
        || event.key === THEME_MODE_STORAGE_KEY
        || event.key === ACCENT_STORAGE_KEY
        || event.key === TABROW_COLOR_STORAGE_KEY
        || event.key === CUSTOM_CSS_STORAGE_KEY
        || event.key === CUSTOM_CSS_ENABLED_STORAGE_KEY
      ) {
        currentStyle = coerceThemeStyle(storageGet(THEME_STYLE_STORAGE_KEY));
        currentMode = coerceThemeMode(storageGet(THEME_MODE_STORAGE_KEY));
        currentAccent = coerceAccentColor(storageGet(ACCENT_STORAGE_KEY));
        currentTabrowColor = normalizeAccentHex(storageGet(TABROW_COLOR_STORAGE_KEY));
        currentCustomCss = getCustomCss();
        currentCssEnabled = storageGet(CUSTOM_CSS_ENABLED_STORAGE_KEY) === "1";
        applyCustomCss(currentCustomCss, currentCssEnabled);
        applyTheme(currentStyle, currentMode, "storage");
        notify();
      }
    };
    window.addEventListener("storage", onStorage);

    return () => {
      subscribers.delete(sub);
      mq.removeEventListener("change", onSystemChange);
      stopDesktopSystem?.();
      window.removeEventListener("storage", onStorage);
    };
  }, []);

  return {
    style,
    mode,
    resolvedMode,
    setStyle: setThemeStyle,
    setMode: setThemeMode,
    accent,
    setAccent: setAccentColor,
    resetAccent: resetAccentColor,
    packageAccent: packageAccent(style, mode),
    tabrowColor,
    setTabrowColor,
    customCss,
    customCssEnabled,
    setCustomCssEnabled,
    setCustomCss: (css: string) => {
      setCustomCss(css);
      setCustomCssState(css);
    },
    insertCustomCssTemplate: () => {
      setCustomCss(CUSTOM_CSS_TEMPLATE);
      setCustomCssState(CUSTOM_CSS_TEMPLATE);
      if (!currentCssEnabled) setCustomCssEnabled(true);
    },
    clearCustomCss: () => {
      setCustomCss("");
      setCustomCssState("");
      if (currentCssEnabled) setCustomCssEnabled(false);
    },
  };
}
