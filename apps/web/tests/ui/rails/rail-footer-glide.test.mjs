// The left sidebar's avatar glides between its two resting places while the
// rail opens or closes: the trigger keeps fixed 16px horizontal padding
// (zero per-frame padding layout), while its avatar, info and chevron glide
// -11px (16px -> 5px from the card's left edge) via GPU-composited
// `translate3d(-11px, 0, 0)` on the rail's own duration and curve, so the
// name keeps one width. The footer sits beside .rail-content in the card and
// is laid out at the open width in both states, so nothing clips the avatar
// on its way and nothing in it re-wraps; the name and the chevron fade.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { dirname, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { build } from 'esbuild';
import { parseHTML } from 'linkedom';
import postcss from 'postcss';

import { scratchDir } from '../../scratch-dir.mjs';

const read = (path) => readFileSync(new URL(`../../../${path}`, import.meta.url), 'utf8');
const sheets = {
  module: postcss.parse(read('components/user-menu-footer.module.css')),
  sidebar: postcss.parse(read('app/styles/base/sidebar.css')),
};
function declarations(sheet, selector) {
  const found = new Map();
  sheets[sheet].walkRules((rule) => {
    if (rule.selectors?.includes(selector)) rule.walkDecls((d) => { found.set(d.prop, d.value); });
  });
  return found;
}
const hookSource = read('components/layout/use-resizable-rail.ts');
const RAIL_MOVE_MS = Number(hookSource.match(/const RAIL_MOVE_MS = (\d+);/)[1]);
const RAIL_FLOATING_EASING = hookSource.match(/const RAIL_FLOATING_EASING = "([^"]+)";/)[1];
const RAIL_EASING = hookSource.match(/const RAIL_EASING = "([^"]+)";/)[1];

test('the trigger rests at 16px open and 5px collapsed via GPU translate3d(-11px, 0, 0)', () => {
  const trigger = declarations('module', '.trigger');
  assert.equal(trigger.get('padding-left'), '16px');
  assert.equal(trigger.get('padding-right'), '16px');
  assert.doesNotMatch(trigger.get('transition') ?? '', /padding-left|padding-right/, 'zero layout-animating padding transitions on trigger');
  const collapsed = declarations('sidebar', '.sidebar.collapsed :is(.user-menu-footer-avatar, .user-menu-footer-info, .user-menu-footer-chevron)');
  assert.equal(collapsed.get('transform'), 'translate3d(-11px, 0, 0)');
  // 16px fixed padding + (-11px) GPU translation = 5px collapsed resting place
  // (matching max(5px, min(16px, w - 46)) at 46px card and 164..464px open cards).
  const clamp = (w) => Math.max(5, Math.min(16, w - 46));
  assert.equal(16 - 11, clamp(46));
  for (let w = 164; w <= 464; w += 1) assert.equal(clamp(w), 16);
  // Before hydration the forced-collapsed sidebar shows the collapsed place
  // at once and does not animate into it.
  const early = declarations('sidebar', 'html[data-sidebar-closed] #sidebar :is(.user-menu-footer-avatar, .user-menu-footer-info, .user-menu-footer-chevron)');
  assert.equal(early.get('transform'), 'translate3d(-11px, 0, 0)');
  assert.equal(early.get('transition'), 'none');
});

test('the GPU transform moves on the rail\'s own duration and curve, read from the rail', () => {
  const triggerTransition = declarations('module', '.trigger').get('transition').replace(/\s+/g, ' ');
  assert.match(triggerTransition, /^background /, 'the hover fill keeps its own transition');
  const avatarTransition = declarations('module', '.avatar').get('transition').replace(/\s+/g, ' ');
  assert.match(avatarTransition, /transform var\(--rail-move-duration, 0s\) var\(--rail-move-easing, linear\)/);
  // One pace for the width and for what moves with it, whichever of the two holds.
  assert.match(hookSource, /const move = `\$\{pace\.duration\}ms \$\{pace\.easing\}`;/);
  assert.match(hookSource, /`width \$\{move\}, min-width \$\{move\}`/);
  assert.match(hookSource, /"--rail-move-duration": `\$\{pace\.duration\}ms`/);
  assert.match(hookSource, /"--rail-move-easing": pace\.easing/);
});

test('the footer is laid out at the open width in both states, and only its width is set', () => {
  const held = declarations('sidebar', '.sidebar.rail-shell .user-menu-footer');
  assert.deepEqual([...held.keys()].sort(), ['align-self', 'width']);
  assert.equal(held.get('width'), 'var(--rail-open-card-w)');
  assert.equal(held.get('align-self'), 'flex-start');
  assert.match(hookSource, /"--rail-open-w": `\$\{shownWidth\}px`/);
});

test('the name and the chevron fade by opacity alone and glide via GPU transform, never switched off', () => {
  // Clipped by the card beyond the collapsed card's edge, inside the
  // trigger, which stays reachable; no inherited property changes on a move.
  for (const part of ['.user-menu-footer-info', '.user-menu-footer-chevron']) {
    const collapsed = declarations('sidebar', `.sidebar.collapsed ${part}`);
    assert.deepEqual(Object.fromEntries(collapsed), { opacity: '0' }, part);
  }
  for (const part of ['.user-menu-footer-info', '.sidebar .user-menu-footer-chevron']) {
    const transition = declarations('sidebar', part).get('transition').replace(/\s+/g, ' ');
    assert.match(transition, /opacity var\(--rail-fade-duration, var\(--motion-medium\)\) var\(--rail-move-easing, var\(--ease-standard\)\)/, part);
    assert.match(transition, /transform var\(--rail-move-duration, 0s\) var\(--rail-move-easing, linear\)/, part);
  }
});

/** cubic-bezier(x1, y1, x2, y2) as progress over time, by bisection. */
function bezier(easing) {
  const [x1, y1, x2, y2] = easing.match(/[\d.]+/g).map(Number);
  const at = (a, b, t) => 3 * a * t * (1 - t) ** 2 + 3 * b * t ** 2 * (1 - t) + t ** 3;
  return (time) => {
    let lo = 0; let hi = 1;
    for (let i = 0; i < 40; i += 1) { const mid = (lo + hi) / 2; if (at(x1, x2, mid) < time) lo = mid; else hi = mid; }
    return at(y1, y2, (lo + hi) / 2);
  };
}

// 11px over 200ms at 60 Hz: about 2.2px in the steepest frame of the docked curve, and
// a little more in the first frame of the floating one, which sets out at full speed.
for (const [place, easing, most] of [['docked', RAIL_EASING, 2.5], ['floating', RAIL_FLOATING_EASING, 3.5]])
test(`${place}, the avatar never reaches the card's moving edge and never steps more than a frame of travel`, () => {
  const progress = bezier(easing);
  const AVATAR = 36;
  for (const open of [164, 272, 464]) {
    for (const [from, to] of [[[46, 5], [open, 16]], [[open, 16], [46, 5]]]) {
      let last = from[1];
      let largest = 0;
      for (let ms = 0; ms <= RAIL_MOVE_MS; ms += 1000 / 60) {
        const s = progress(Math.min(1, ms / RAIL_MOVE_MS));
        const card = from[0] + (to[0] - from[0]) * s;
        const pad = from[1] + (to[1] - from[1]) * s;
        assert.ok(pad + AVATAR <= card + 1e-9, `avatar leaves the ${card}px card at ${ms}ms`);
        largest = Math.max(largest, Math.abs(pad - last));
        last = pad;
      }
      assert.ok(largest < most, `largest step ${largest}px`);
    }
  }
});

// The footer is the card's last child, beside .rail-content, never in it.
const web = dirname(fileURLToPath(new URL('../../../package.json', import.meta.url)));
const dir = scratchDir(web, 'rail-footer');
const stubs = {
  'next/navigation': 'export const usePathname=()=>"/s/a";',
  '@/lib/i18n': 'const tr={t:x=>x,text:x=>x}; export const useTranslation=()=>tr;',
  '../animated-icons': 'import {forwardRef} from "react"; const Icon=forwardRef(()=>null); export const PanelLeftCloseIcon=Icon,PanelLeftOpenIcon=Icon,PlusIcon=Icon,SearchIcon=Icon;',
  '@/lib/command-palette': 'export const openCommandPalette=()=>{};',
  '@/lib/keybindings/use-keybindings': 'export const useShortcut=()=>{}; export const useShortcutCaps=()=>""; export const useModKeyHeld=()=>false;',
  'framer-motion': 'import React,{forwardRef} from "react"; export const useReducedMotion=()=>false; export const motion={div:forwardRef(({layoutScroll,...props},ref)=>React.createElement("div",{...props,ref})),span:forwardRef(({layoutId,transition,...props},ref)=>React.createElement("span",{...props,ref}))};',
  '../user-menu-footer': 'import React from "react"; export const UserMenuFooter=()=>React.createElement("div",{className:"user-menu-footer"});',
  './sessions/sessions-list': 'export const SessionsList=()=>null;',
  './sessions/favorites-list': 'export const FavoritesList=()=>null;',
  './sessions/section-header': 'export const SectionHeader=()=>null;',
  './sidebar-primary-nav': 'export const SidebarPrimaryNav=()=>null,NAV_LINKS=5;',
  './rail-summary': 'export const RailSummary=()=>null;',
  './sessions/session-detail': 'export const SessionDetail=()=>null;',
  './use-window-globals': 'export const useWindowGlobals=()=>({availableFunctions:[],programsMeta:{}});',
  '@/lib/tabs/navigation/open-session': 'export const openNewChat=()=>"draft";',
  './use-stable-scroll-end': 'export const useStableScrollEnd=()=>{};',
  './update-badge': 'export const UpdateBadge=()=>null;',
};

test('the footer is the card\'s last child, beside the held content, and the shell carries the rail\'s timing', async () => {
  await build({
    absWorkingDir: web,
    stdin: { contents: "export {Sidebar} from './components/sidebar/sidebar';", resolveDir: web },
    bundle: true, format: 'esm', platform: 'node', packages: 'external', jsx: 'automatic',
    outfile: join(dir, 'test.mjs'), tsconfig: join(web, 'tsconfig.json'), loader: { '.css': 'empty' },
    plugins: [{ name: 'fixtures', setup(b) {
      b.onResolve({ filter: /.*/ }, (a) => (a.path in stubs ? { path: a.path, namespace: 'fixture' } : null));
      b.onLoad({ filter: /.*/, namespace: 'fixture' }, (a) => ({ contents: stubs[a.path], resolveDir: web }));
    } }],
  });
  const { window } = parseHTML('<html><body></body></html>');
  Object.assign(globalThis, { window, document: window.document, HTMLElement: window.HTMLElement, IS_REACT_ACT_ENVIRONMENT: true });
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
  window.location = { pathname: '/s/a' };
  window.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
  // The rail marks its first drawn frame (use-resizable-rail.ts).
  window.requestAnimationFrame = () => 0;
  window.cancelAnimationFrame = () => {};
  const { act, createElement } = await import('react');
  const { createRoot } = await import('react-dom/client');
  const { Sidebar } = await import(pathToFileURL(join(dir, 'test.mjs')));
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(createElement(Sidebar)));
    const card = host.querySelector('[data-slot="sidebar-inner"]');
    // (The resize handle before them is absolutely positioned.)
    assert.deepEqual([...card.children].slice(-2).map((child) => child.className), ['rail-content', 'user-menu-footer']);
    assert.equal(host.querySelector('.rail-content .user-menu-footer'), null);
    const style = host.querySelector('#sidebar').getAttribute('style') ?? '';
    assert.match(style, new RegExp(`--rail-move-duration: ?${RAIL_MOVE_MS}ms`));
    assert.match(style, /--rail-open-w: ?288px/);
  } finally {
    await act(async () => root.unmount());
    host.remove();
  }
});

test('a pinned program\'s row is moved, never scaled, when the sidebar changes width', () => {
  // Its text would be stretched: it has a key to move by, and no size that moves.
  const list = read('components/sidebar/sessions/favorites-list.tsx');
  assert.match(list, /data-flip=\{`program:\$\{entry\.key\}`\}/);
  assert.doesNotMatch(list, /data-flip-size|<Reorder/);
});
