import assert from 'node:assert/strict';
import test from 'node:test';
import vm from 'node:vm';
import { buildSync } from 'esbuild';
import { createRequire } from 'node:module';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const chrome = require('../../../../desktop/main/windows/theme-chrome.js');
const compiled = buildSync({ entryPoints: [fileURLToPath(new URL('../../../lib/prefs/appearance/theme-bootstrap.ts', import.meta.url))], bundle: true, platform: 'node', format: 'cjs', write: false });
const module = { exports: {} };
vm.runInNewContext(compiled.outputFiles[0].text, { module, exports: module.exports });

function bootstrap(mode = 'dark', desktopTheme = {}, stored = {}, options = {}) {
  const values = new Map(Object.entries({ agentic_theme_schema: '3', agentic_theme_style: 'neutral', agentic_theme_mode: mode, agentic_custom_css_enabled: '0', ...stored }));
  const attrs = new Map();
  const traces = [];
  const handlers = {};
  const counts = { setAttr: 0, removeAttr: 0, setProp: 0, removeProp: 0, setChrome: 0, setItem: 0 };
  const mq = { matches: false, addEventListener: (_, cb) => { handlers.system = cb; } };
  const root = {
    setAttribute: (k, v) => { counts.setAttr++; attrs.set(k, v); },
    getAttribute: k => attrs.get(k) ?? null,
    removeAttribute: k => { counts.removeAttr++; attrs.delete(k); },
    style: {
      setProperty() { counts.setProp++; },
      removeProperty() { counts.removeProp++; },
    },
  };
  let observer;
  const rafQueue = [];
  const globals = {
    window: {
      localStorage: {
        getItem: k => values.get(k) ?? null,
        setItem: (k, v) => { counts.setItem++; values.set(k, v); },
      },
      matchMedia: () => mq,
      addEventListener: (k, cb) => { handlers[k] = cb; },
      openprogramDesktop: {
        theme: {
          setChrome() { counts.setChrome++; },
          trace: p => traces.push(p),
          ...desktopTheme,
        },
      },
    },
    document: { documentElement: root, getElementById: () => null },
    MutationObserver: class { constructor(cb) { observer = cb; } observe() {} },
  };
  if (options.withRaf) {
    globals.requestAnimationFrame = (cb) => { rafQueue.push(cb); return rafQueue.length; };
  }
  vm.runInNewContext(module.exports.THEME_BOOTSTRAP_SCRIPT, globals);
  return { values, traces, attrs, handlers, mq, root, counts, rafQueue, get observer() { return observer; } };
}

test('real bootstrap reports initialization and cross-window changes without changing preference', () => {
  const b = bootstrap();
  assert.equal(b.traces[0]?.source, 'bootstrap');
  assert.equal(b.traces[0].theme, 'dark');
  b.values.set('agentic_theme_mode', 'light');
  b.handlers.storage({ key: 'agentic_theme_mode' });
  assert.equal(b.traces.at(-1).source, 'storage');
  assert.equal(b.traces.at(-1).previousTheme, 'dark');
  assert.equal(b.traces.at(-1).theme, 'light');
  assert.equal(b.values.get('agentic_theme_mode'), 'light');
});

test('the simple view and the covering of personal information hold from the first frame', () => {
  const marks = (saved) => {
    const { attrs } = bootstrap('dark', {}, saved === undefined ? {} : { 'openprogram.interface': saved });
    return ['data-simple-view', 'data-hide-personal'].map((name) => attrs.has(name));
  };
  assert.deepEqual(marks('{"simple":true,"hidePersonal":true}'), [true, true]);
  assert.deepEqual(marks('{"simple":false,"hidePersonal":true}'), [false, true]);
  assert.deepEqual(marks('{'), [false, false]);
  assert.deepEqual(marks(undefined), [false, false]);
});

test('auto follows system, fixed mode ignores system, unexpected DOM changes are observed', () => {
  const b = bootstrap('auto');
  b.mq.matches = true;
  b.handlers.system();
  assert.equal(b.traces.at(-1).source, 'system');
  assert.equal(b.traces.at(-1).theme, 'dark');
  b.root.setAttribute('data-theme', 'light');
  b.observer([{ attributeName: 'data-theme', oldValue: 'dark' }]);
  assert.equal(b.traces.at(-1).source, 'dom-change');
  assert.equal(b.traces.at(-1).previousTheme, 'dark');
  const fixed = bootstrap('dark');
  fixed.handlers.system();
  assert.equal(fixed.attrs.get('data-theme'), 'dark');
});

test('in the desktop App auto follows the OS, not a media query a debugger can override', () => {
  let osDark = true, announce;
  const b = bootstrap('auto', { systemDark: () => osDark, onSystemChange: cb => { announce = cb; } });
  b.handlers.system(); // an attached Playwright forces prefers-color-scheme: light
  assert.equal(b.attrs.get('data-theme'), 'dark');
  osDark = false; // the OS itself changes; the media query reports it too
  announce(false);
  b.handlers.system();
  assert.equal(b.attrs.get('data-theme'), 'light');
  assert.equal(b.traces.filter(t => t.source === 'system').length, 1);
});

test('followSystem skips redundant DOM/style/IPC writes when resolved theme is unchanged and suppresses transitions on real flips', () => {
  let osDark = true;
  const b = bootstrap('auto', { systemDark: () => osDark }, {}, { withRaf: true });
  const before = { ...b.counts };
  b.handlers.system();
  b.handlers.system();
  assert.deepEqual(b.counts, before, 'unchanged followSystem performs zero DOM, style, storage, or IPC writes');
  assert.equal(b.attrs.has('data-theme-switching'), false);

  osDark = false;
  b.handlers.system();
  assert.equal(b.attrs.get('data-theme'), 'light');
  assert.equal(b.attrs.has('data-theme-switching'), true, 'real theme flip suppresses full-tree transitions for 2 frames');
  assert.equal(b.counts.setProp, before.setProp, 'unchanged accent/tabrow vars are not rewritten');
  assert.equal(b.counts.removeProp, before.removeProp, 'unchanged accent/tabrow vars are not removed');
  assert.equal(b.counts.setChrome, before.setChrome + 1);
  while (b.rafQueue.length) b.rafQueue.shift()();
  assert.equal(b.attrs.has('data-theme-switching'), false, 'transition suppression clears after 2 animation frames');
});

test('useThemePref keeps lastResolvedMode in sync across manual mode switches and OS flips', async () => {
  const { installLoader } = await import('../../_support/load.mjs');
  const { installDom, render } = await import('../../_support/dom.mjs');
  installLoader({});
  installDom();
  const React = await import('react');
  const { act } = React;

  let osDark = false;
  let announceDesktop = null;
  let onMqChange = null;
  const savedMatchMedia = window.matchMedia;
  const savedDesktop = window.openprogramDesktop;
  window.localStorage.setItem('agentic_theme_schema', '4');
  window.localStorage.setItem('agentic_theme_style', 'neutral');
  window.localStorage.setItem('agentic_theme_mode', 'auto');
  window.matchMedia = () => ({
    get matches() { return osDark; },
    addEventListener: (_, cb) => { onMqChange = cb; },
    removeEventListener: () => { onMqChange = null; },
  });
  window.openprogramDesktop = {
    theme: {
      systemDark: () => osDark,
      onSystemChange: (cb) => { announceDesktop = cb; return () => { announceDesktop = null; }; },
      setChrome: () => {},
      trace: () => {},
    },
  };

  const { useThemePref } = await import('../../../lib/prefs/appearance/theme-pref.ts');
  let latest = null;
  function Probe() {
    latest = useThemePref();
    return null;
  }
  const view = await render(React.createElement(Probe));
  try {
    assert.equal(latest.mode, 'auto');
    assert.equal(latest.resolvedMode, 'light');

    // Switch manually to dark, OS flips to dark while manual, then back to auto.
    await act(async () => { latest.setMode('dark'); });
    assert.equal(latest.resolvedMode, 'dark');
    osDark = true;
    await act(async () => { announceDesktop?.(true); onMqChange?.(); });
    await act(async () => { latest.setMode('auto'); });
    assert.equal(latest.mode, 'auto');
    assert.equal(latest.resolvedMode, 'dark');

    // OS flips back to light: React state must update from dark -> light (not get stuck on stale "light").
    osDark = false;
    await act(async () => { announceDesktop?.(false); onMqChange?.(); });
    assert.equal(document.documentElement.getAttribute('data-theme-mode'), 'light');
    assert.equal(latest.resolvedMode, 'light');
  } finally {
    await view.unmount();
    window.matchMedia = savedMatchMedia;
    window.openprogramDesktop = savedDesktop;
  }
});

test('desktop diagnostic log is bounded and excludes arbitrary data', () => {
  const dir = mkdtempSync(join(tmpdir(), 'theme-trace-'));
  try {
    for (let i = 0; i < 70; i++) chrome.recordThemeEvent(dir, { source: 'settings-mode', theme: i % 2 ? 'light' : 'dark', previousTheme: 'dark', mode: 'light', storedMode: 'light', systemDark: false, text: 'private message', url: 'https://private.test' });
    const records = JSON.parse(readFileSync(join(dir, 'theme-events.json'), 'utf8'));
    assert.equal(records.length, 64);
    assert.equal(records.at(-1).theme, 'light');
    assert.equal(records.at(-1).source, 'settings-mode');
    assert.doesNotMatch(JSON.stringify(records), /private/);
    chrome.recordThemeEvent(dir, { source: 'private text', theme: 'private text' });
    const last = JSON.parse(readFileSync(join(dir, 'theme-events.json'), 'utf8')).at(-1);
    assert.equal(last.source, 'unknown');
    assert.equal(last.theme, null);
    assert.doesNotThrow(() => chrome.recordThemeEvent(join(dir, 'missing', 'nested'), {}));
  } finally { rmSync(dir, { recursive: true, force: true }); }
});
