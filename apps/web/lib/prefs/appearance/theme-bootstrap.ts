import { DEFAULT_VISUAL_EFFECTS, VISUAL_EFFECTS_LIMITS, VISUAL_EFFECTS_STORAGE_KEY } from "./visual-effects-config";
import { HIDE_ATTRIBUTE, INTERFACE_KEY, SIMPLE_ATTRIBUTE } from "@/lib/interface-view/keys";
import {
  DEFAULT_FONT,
  FONT_COOKIE,
  TABULAR_NUMS_COOKIE,
  CHAT_WIDTH_COOKIE,
  FONT_STACKS,
} from "./font-stacks";
import {
  LEGACY_THEME_PREFERENCES,
  THEME_MODES,
  THEME_STYLES,
  THEME_STYLE_PAIRS,
} from "./theme-config";

/** Synchronous first-paint theme setup. Kept executable for behavior tests. */
export const THEME_BOOTSTRAP_SCRIPT = `
var STYLES = ${JSON.stringify(THEME_STYLES)};
var MODES = ${JSON.stringify(THEME_MODES)};
var PAIRS = ${JSON.stringify(THEME_STYLE_PAIRS)};
var LEGACY = ${JSON.stringify(LEGACY_THEME_PREFERENCES)};
function themeStorageGet(key) {
  try { return window.localStorage.getItem(key); } catch (_) { return null; }
}
function themeStorageSet(key, value) {
  try { window.localStorage.setItem(key, value); } catch (_) {}
}
var EFFECTS_KEY = ${JSON.stringify(VISUAL_EFFECTS_STORAGE_KEY)};
var EFFECTS_DEFAULTS = ${JSON.stringify(DEFAULT_VISUAL_EFFECTS)};
var EFFECTS_LIMITS = ${JSON.stringify(VISUAL_EFFECTS_LIMITS)};
function applyVisualEffectsPreference() {
  var saved = null;
  try { saved = JSON.parse(themeStorageGet(EFFECTS_KEY) || 'null'); } catch (_) {}
  var effects = Object.assign({}, EFFECTS_DEFAULTS);
  Object.keys(effects).forEach(function (key) {
    var value = saved && typeof saved === 'object' ? saved[key] : undefined;
    if (typeof value === 'number' && Number.isFinite(value)) {
      effects[key] = Math.round(Math.max(EFFECTS_LIMITS[key].min, Math.min(EFFECTS_LIMITS[key].max, value)));
    }
  });
  var root = document.documentElement.style;
  root.setProperty('--drag-surface-opacity', String(100 - effects.transparency) + '%');
  root.setProperty('--drag-backdrop-blur', String(effects.blur) + 'px');
  root.setProperty('--drag-shadow-scale', String(effects.shadow / 100));
}
function normalizeAccentHex(value) {
  if (typeof value !== 'string') return null;
  var match = value.trim().match(/^#([0-9a-f]{3}|[0-9a-f]{6})$/i);
  if (!match) return null;
  if (match[1].length === 3) {
    return '#' + match[1].split('').map(function (ch) { return ch + ch; }).join('').toLowerCase();
  }
  return '#' + match[1].toLowerCase();
}
function deriveAccentHover(hex) {
  var normalized = normalizeAccentHex(hex);
  if (!normalized) return hex;
  function to(n) {
    return Math.max(0, Math.min(255, Math.round(n * 0.86))).toString(16).padStart(2, '0');
  }
  return '#' + to(parseInt(normalized.slice(1, 3), 16))
    + to(parseInt(normalized.slice(3, 5), 16))
    + to(parseInt(normalized.slice(5, 7), 16));
}
function rewriteCustomCssForOverlay(css) {
  return String(css)
    .replace(/\\[data-theme\\s*=\\s*(["']?)custom-light\\1\\]/g, '[data-custom-css="on"][data-theme-mode="light"]')
    .replace(/\\[data-theme\\s*=\\s*(["']?)custom\\1\\]/g, '[data-custom-css="on"][data-theme-mode="dark"]');
}
var priorSchema = themeStorageGet('agentic_theme_schema') || '1';
var old = themeStorageGet('agentic_theme') || 'auto';
var storedStyle = themeStorageGet('agentic_theme_style');
var wasCustom = storedStyle === 'custom' || old === 'custom' || old === 'custom-light';
var migrated = LEGACY[old] || LEGACY.auto;
if (priorSchema !== '2' && (old === 'dark' || old === 'light')) {
  migrated = { style: 'neutral', mode: old };
}
if (wasCustom) migrated = { style: 'neutral', mode: migrated.mode || 'dark' };
// Schema 4: the default style is neutral, not beige; a beige the first
// run stored as the default cannot be told from a pick, so it moves once.
if (priorSchema !== '4' && storedStyle === 'beige') themeStorageSet('agentic_theme_style', 'neutral');
if (!STYLES.includes(themeStorageGet('agentic_theme_style'))) {
  themeStorageSet('agentic_theme_style', migrated.style);
}
if (!MODES.includes(themeStorageGet('agentic_theme_mode'))) {
  themeStorageSet('agentic_theme_mode', migrated.mode);
}
themeStorageSet('agentic_theme_schema', '4');
var savedCss = themeStorageGet('agentic_custom_css') || '';
var enabled = themeStorageGet('agentic_custom_css_enabled');
if (enabled !== '0' && enabled !== '1') {
  enabled = savedCss.trim() ? '1' : '0';
}
if (storedStyle === 'custom' && savedCss.trim()) enabled = '1';
themeStorageSet('agentic_custom_css_enabled', enabled);
function readStyle() {
  var value = themeStorageGet('agentic_theme_style');
  return STYLES.includes(value) ? value : 'neutral';
}
function readMode() {
  var value = themeStorageGet('agentic_theme_mode');
  return MODES.includes(value) ? value : 'auto';
}
function readAccent() {
  return normalizeAccentHex(themeStorageGet('agentic_theme_accent') || '');
}
var lastAccentKey = undefined;
var lastTabrowKey = undefined;
var lastOverlayKey = undefined;
var lastChromeKey = undefined;
function setRootAttr(name, value) {
  var root = document.documentElement;
  if (root.getAttribute(name) !== value) root.setAttribute(name, value);
}
function removeRootAttr(name) {
  var root = document.documentElement;
  if (root.getAttribute(name) !== null) root.removeAttribute(name);
}
function setRootProp(name, value) {
  var style = document.documentElement.style;
  if (typeof style.getPropertyValue === 'function' && style.getPropertyValue(name) === value) return;
  style.setProperty(name, value);
}
function removeRootProp(name) {
  var style = document.documentElement.style;
  if (typeof style.getPropertyValue === 'function' && !style.getPropertyValue(name)) return;
  style.removeProperty(name);
}
function suppressThemeTransitions() {
  if (typeof requestAnimationFrame !== 'function') return;
  var root = document.documentElement;
  if (root.getAttribute('data-theme-switching') === '') return;
  root.setAttribute('data-theme-switching', '');
  requestAnimationFrame(function () {
    requestAnimationFrame(function () {
      root.removeAttribute('data-theme-switching');
    });
  });
}
function applyAccentOverride() {
  var accent = readAccent();
  var key = accent || '';
  if (lastAccentKey === key) return accent;
  lastAccentKey = key;
  if (!accent) {
    removeRootProp('--accent-orange');
    removeRootProp('--accent-fill');
    removeRootProp('--accent-orange-hover');
    removeRootProp('--md-link');
    return accent;
  }
  setRootProp('--accent-orange', accent);
  setRootProp('--accent-fill', accent);
  setRootProp('--accent-orange-hover', deriveAccentHover(accent));
  setRootProp('--md-link', accent);
  return accent;
}
function applyTabrowColor() {
  var hex = normalizeAccentHex(themeStorageGet('agentic_tabrow_color') || '');
  var key = hex || '';
  if (lastTabrowKey === key) return;
  lastTabrowKey = key;
  if (hex) setRootProp('--tabrow-seed', hex);
  else removeRootProp('--tabrow-seed');
}
function applyOverlayCss() {
  var css = themeStorageGet('agentic_custom_css') || '';
  var on = themeStorageGet('agentic_custom_css_enabled') === '1' && css.trim();
  var key = on ? rewriteCustomCssForOverlay(css) : '';
  if (lastOverlayKey === key) return;
  lastOverlayKey = key;
  var el = document.getElementById('user-custom-css');
  if (!on) {
    if (el) el.remove();
    removeRootAttr('data-custom-css');
    return;
  }
  setRootAttr('data-custom-css', 'on');
  if (!el) {
    el = document.createElement('style');
    el.id = 'user-custom-css';
    document.head.appendChild(el);
  }
  if (el.textContent !== key) el.textContent = key;
}
// The desktop App reports the OS appearance itself; see theme.systemDark in its preload.
function systemDark() {
  try {
    var value = window.openprogramDesktop?.theme?.systemDark?.();
    if (typeof value === 'boolean') return value;
  } catch (_) {}
  return window.matchMedia('(prefers-color-scheme: dark)').matches;
}
function traceTheme(source, previousTheme) {
  try {
    window.openprogramDesktop?.theme?.trace?.({
      source: source,
      previousTheme: previousTheme,
      theme: document.documentElement.getAttribute('data-theme'),
      style: readStyle(), mode: readMode(), storedMode: themeStorageGet('agentic_theme_mode'),
      systemDark: systemDark()
    });
  } catch (_) {}
}
function applyThemePreference(source) {
  var previousTheme = document.documentElement.getAttribute('data-theme');
  var style = readStyle();
  var mode = readMode();
  var resolvedMode = mode === 'auto'
    ? (systemDark() ? 'dark' : 'light')
    : mode;
  var theme = PAIRS[style][resolvedMode];
  var themeChanged = previousTheme !== theme
    || document.documentElement.getAttribute('data-theme-style') !== style
    || document.documentElement.getAttribute('data-theme-mode') !== resolvedMode;
  if (previousTheme !== null && previousTheme !== theme) {
    suppressThemeTransitions();
  }
  if (themeChanged) {
    setRootAttr('data-theme', theme);
    setRootAttr('data-theme-style', style);
    setRootAttr('data-theme-mode', resolvedMode);
    if (themeStorageGet('agentic_theme') !== theme) themeStorageSet('agentic_theme', theme);
  }
  var accent = applyAccentOverride();
  applyTabrowColor();
  applyOverlayCss();
  var chromeKey = theme + '|' + style + '|' + mode + '|' + (accent || '');
  if (chromeKey !== lastChromeKey) {
    lastChromeKey = chromeKey;
    try {
      if (window.openprogramDesktop && window.openprogramDesktop.theme) {
        window.openprogramDesktop.theme.setChrome({
          theme: theme,
          style: style,
          mode: mode,
          accentColor: accent || undefined
        });
      }
    } catch (_) {}
  }
  if (themeChanged || source === 'bootstrap' || source === 'storage') {
    traceTheme(source, previousTheme);
  }
}
var CODE_RAIN_KEY = 'openprogram.welcome.codeRain';
var GRADIENT_KEY = 'openprogram.theme.gradient';
var BOOTSTRAP_FONTS = ${JSON.stringify(FONT_STACKS)};
var BOOTSTRAP_DEFAULT_FONT = ${JSON.stringify(DEFAULT_FONT)};
var BOOTSTRAP_FONT_KEY = ${JSON.stringify(FONT_COOKIE)};
var BOOTSTRAP_TABULAR_KEY = ${JSON.stringify(TABULAR_NUMS_COOKIE)};
var BOOTSTRAP_WIDTH_KEY = ${JSON.stringify(CHAT_WIDTH_COOKIE)};
function setPrefCookie(name, value) {
  try {
    if (typeof document.cookie === 'string') {
      document.cookie = name + '=' + value + '; path=/; max-age=31536000; samesite=lax';
    }
  } catch (_) {}
}
function applyBackdropPreference() {
  var enabled = themeStorageGet(CODE_RAIN_KEY) === 'on';
  var gradient = !enabled && themeStorageGet(GRADIENT_KEY) === 'on';
  document.documentElement.setAttribute('data-code-rain', enabled ? 'on' : 'off');
  document.documentElement.setAttribute('data-backdrop', gradient ? 'gradient' : 'standard');
}
function applyFontFromStorage() {
  var raw = themeStorageGet(BOOTSTRAP_FONT_KEY) || BOOTSTRAP_DEFAULT_FONT;
  var fontKey = Object.prototype.hasOwnProperty.call(BOOTSTRAP_FONTS, raw) ? raw : BOOTSTRAP_DEFAULT_FONT;
  document.documentElement.style.setProperty('--font-sans', BOOTSTRAP_FONTS[fontKey]);
  document.documentElement.setAttribute('data-font', fontKey);
  setPrefCookie(BOOTSTRAP_FONT_KEY, fontKey);
}
var ATTR_TABULAR = 'data-tabular' + '-nums';
function applyTabularFromStorage() {
  var on = themeStorageGet(BOOTSTRAP_TABULAR_KEY) === 'on';
  if (on) document.documentElement.setAttribute(ATTR_TABULAR, 'on');
  else document.documentElement.removeAttribute(ATTR_TABULAR);
  setPrefCookie(BOOTSTRAP_TABULAR_KEY, on ? 'on' : 'off');
}
function applyWidthFromStorage() {
  var width = themeStorageGet(BOOTSTRAP_WIDTH_KEY) === 'full' ? 'full' : 'narrow';
  if (width === 'full') document.documentElement.setAttribute('data-chat-width', 'full');
  else document.documentElement.removeAttribute('data-chat-width');
  setPrefCookie(BOOTSTRAP_WIDTH_KEY, width);
}
// The simple view and the covering of personal information hold from the first frame.
function applyInterfaceView() {
  var saved = null;
  try { saved = JSON.parse(themeStorageGet(${JSON.stringify(INTERFACE_KEY)}) || 'null'); } catch (_) {}
  var root = document.documentElement;
  if (saved && saved.simple === true) root.setAttribute(${JSON.stringify(SIMPLE_ATTRIBUTE)}, '');
  if (saved && saved.hidePersonal === true) root.setAttribute(${JSON.stringify(HIDE_ATTRIBUTE)}, '');
}
applyThemePreference('bootstrap');
applyInterfaceView();
applyVisualEffectsPreference();
applyBackdropPreference();
if (window.openprogramDesktop?.theme?.trace) {
  new MutationObserver(function (records) {
    var change = records.find(function (r) {
      return r.oldValue !== document.documentElement.getAttribute(r.attributeName);
    });
    if (change) traceTheme('dom-change', change.attributeName === 'data-theme' ? change.oldValue : undefined);
  }).observe(document.documentElement, { attributes: true, attributeOldValue: true, attributeFilter: ['data-theme', 'data-theme-mode'] });
}
function followSystem() {
  if (readMode() !== 'auto') return;
  var style = readStyle();
  var resolved = systemDark() ? 'dark' : 'light';
  var root = document.documentElement;
  if (
    root.getAttribute('data-theme-mode') === resolved
    && root.getAttribute('data-theme-style') === style
    && root.getAttribute('data-theme') === PAIRS[style][resolved]
  ) {
    return;
  }
  applyThemePreference('system');
}
window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', followSystem);
try { window.openprogramDesktop?.theme?.onSystemChange?.(followSystem); } catch (_) {}
window.addEventListener('storage', function (event) {
  if (event.key === EFFECTS_KEY || event.key === null) applyVisualEffectsPreference();
  if (event.key === CODE_RAIN_KEY || event.key === GRADIENT_KEY || event.key === null) applyBackdropPreference();
  if (event.key === BOOTSTRAP_FONT_KEY || event.key === null) applyFontFromStorage();
  if (event.key === BOOTSTRAP_TABULAR_KEY || event.key === null) applyTabularFromStorage();
  if (event.key === BOOTSTRAP_WIDTH_KEY || event.key === null) applyWidthFromStorage();
  if (
    event.key === null
    || event.key === 'agentic_theme_style'
    || event.key === 'agentic_theme_mode'
    || event.key === 'agentic_theme_accent'
    || event.key === 'agentic_tabrow_color'
    || event.key === 'agentic_custom_css'
    || event.key === 'agentic_custom_css_enabled'
  ) {
    applyThemePreference('storage');
  }
});
`;
