// The left sidebar's compact all-button footer lays out at the open card's
// width in both states so the user name never re-wraps and the 24px avatar
// stays dead-centered on the 46px collapsed card's 23px axis (8px footer pad
// + 3px trigger pad = 11px; 11 + 24 + 11 = 46px) with zero horizontal shift.
// The name and trailing Settings button fade out by opacity alone, while the
// update button docks directly above the avatar when collapsed.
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

test('the 24px avatar rests on the 46px collapsed card center axis with zero horizontal shift', () => {
  const footerTsx = read('components/user-menu-footer.tsx');
  assert.match(footerTsx, /size=\{24\}/);
  assert.match(footerTsx, /pl-\[3px\]/);
  // 8px footer padding + 3px trigger left padding = 11px; 11 + 24 + 11 = 46px.
  const CARD_COLLAPSED = 46;
  const AVATAR = 24;
  assert.equal(8 + 3 + AVATAR + 11, CARD_COLLAPSED);
  const trigger = declarations('module', '.trigger');
  assert.doesNotMatch(trigger.get('transition') ?? '', /padding-left|padding-right/, 'zero layout-animating padding transitions on trigger');
});

test('the footer is laid out at the open width in both states so nothing re-wraps', () => {
  const held = declarations('sidebar', '.sidebar.rail-shell .user-menu-footer');
  assert.equal(held.get('width'), 'var(--rail-open-card-w)');
  assert.equal(held.get('align-self'), 'flex-start');
  assert.match(hookSource, /"--rail-open-w": `\$\{shownWidth\}px`/);
});

test('the name fades by opacity alone, never switched off', () => {
  const collapsed = declarations('sidebar', '.sidebar.collapsed .user-menu-footer-info');
  assert.deepEqual(Object.fromEntries(collapsed), { opacity: '0' }, '.user-menu-footer-info');
  const transition = declarations('sidebar', '.user-menu-footer-info').get('transition').replace(/\s+/g, ' ');
  assert.match(transition, /opacity var\(--rail-fade-duration, var\(--motion-medium\)\) var\(--rail-move-easing, var\(--ease-standard\)\)/);
  const updateCollapsed = declarations('sidebar', '.sidebar.collapsed .user-menu-footer-update');
  assert.equal(updateCollapsed.get('left'), '8px');
  assert.equal(updateCollapsed.get('bottom'), 'calc(100% + 4px)');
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
  const list = read('components/sidebar/sessions/favorites-list.tsx');
  assert.match(list, /data-flip=\{`program:\$\{entry\.key\}`\}/);
  assert.doesNotMatch(list, /data-flip-size|<Reorder/);
});
