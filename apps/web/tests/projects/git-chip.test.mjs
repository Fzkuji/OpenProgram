import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync, existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { registerHooks } from 'node:module';
import ts from 'typescript';
import { parseHTML } from 'linkedom';

const webRoot = new URL('../../', import.meta.url);
registerHooks({
  resolve(specifier, context, next) {
    const base = specifier.startsWith('@/') ? new URL(specifier.slice(2), webRoot).href
      : specifier.startsWith('.') && !/\.[a-z]+$/i.test(specifier) ? new URL(specifier, context.parentURL).href : null;
    if (base) for (const suffix of ['.ts', '.tsx', '/index.ts', '/index.tsx']) {
      if (existsSync(fileURLToPath(base + suffix))) return { url: base + suffix, shortCircuit: true };
    }
    return next(specifier, context);
  },
  load(url, context, next) {
    let source;
    if (url.endsWith('/lib/i18n/index.ts')) source = 'export const useTranslation=()=>({text:(en)=>en});';
    if (url.endsWith('/components/ui/button.tsx')) source = 'import {createElement} from "react";export const buttonVariants=()=>"";export const Button=({variant,size,...props})=>createElement("button",props);';
    if (url.endsWith('/components/ui/copy-button.tsx')) source = 'import {createElement} from "react";export const CopyButton=({value})=>createElement("button",{"data-copy":value});';
    if (url.endsWith('/lib/machines/store.ts')) source = 'export const findMachine=(items,id)=>items.find((each)=>each.id===id);export const useMachines=(sel)=>sel({items:[{id:"nas",name:"The NAS"}]});';
    if (url.endsWith('/components/solar-icons/index.ts')) source = 'export const SolarIcon=()=>null;';
    if (url.endsWith('/lib/session-store/session-scope.tsx')) source = 'export const useOptionalScopedSessionId=()=>"s1";';
    if (url.endsWith('/lib/desktop/bridge/bridge-api.ts')) source = 'export const desktopBridge=()=>({openExternal:u=>globalThis.gitOpened.push(u)});';
    if (url.endsWith('/lib/tabs/center-tabs-store.ts')) source = 'export const useCenterTabs=sel=>sel({openReviewTab:(...a)=>globalThis.gitReviews.push(a)});';
    if (url.endsWith('/components/ui/popover.tsx')) source = 'export const Popover=({children})=>children;export const PopoverTrigger=Popover;export const PopoverContent=Popover;';
    if (url.endsWith('/components/ui/tooltip.tsx')) source = 'export const HoverTip=({children})=>children; export const TipBody=()=>null;';
    if (url.endsWith('/lib/session-store/index.ts')) source = 'export const COMPOSER_NEW_KEY="__new__";export const useSessionStore=sel=>sel(globalThis.gitStore);useSessionStore.getState=()=>globalThis.gitStore;';
    if (url.endsWith('/lib/net/ws/ws-request.ts')) source = 'export const wsRequest=(...args)=>globalThis.gitRequest(...args);';
    if (url.endsWith('/pull-requests/pull-requests-dialog.tsx')) source = 'export const PullRequestsDialog=(p)=>{(globalThis.gitPulls??=[]).push(p);return null;};';
    if (source) return { format: 'module', source, shortCircuit: true };
    if (url.endsWith('.tsx')) {
      return { format: 'module', shortCircuit: true, source: ts.transpileModule(readFileSync(fileURLToPath(url), 'utf8'), { compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } }).outputText };
    }
    return next(url, context);
  },
});

const { window } = parseHTML('<html><body></body></html>');
globalThis.window = window; globalThis.document = window.document;
document.oninput = null; // React then hears input events
globalThis.Event = window.Event; globalThis.CustomEvent = window.CustomEvent; globalThis.IS_REACT_ACT_ENVIRONMENT = true;
const { createElement: h, act } = await import('react');
const { createRoot } = await import('react-dom/client');
const { GitChip } = await import('../../components/chat/top-bar/chips/git-chip.tsx');

const STATUS = {
  is_repo: true, root: '/repo', repo_name: 'repo', branch: 'feature', head: 'abc', upstream: null,
  ahead: 0, behind: 0, changes: { files: 2, untracked: 1, conflicts: 0, insertions: 3, deletions: 1 },
  is_worktree: false, default_branch: 'main', has_remote: true, gh_available: true,
  worktrees: [{ path: '/repo', folder: '/repo', branch: 'feature', is_main: true, is_current: true }],
  branches: ['feature', 'main'],
};

function setup(statusFor) {
  const calls = [];
  globalThis.gitStore = { composerDrafts: {}, runningTasks: {}, conversations: { s1: {} }, currentSessionId: 's1', setComposerInputFor: (k, v) => { globalThis.gitDraft = v; }, focusComposer() {}, activeChatKey: 's1' };
  globalThis.gitReviews = []; globalThis.gitOpened = [];
  globalThis.gitRequest = async (action, payload) => {
    calls.push([action, payload]);
    if (action === 'git_folder_status') return { path: payload.path, status: { path: payload.path, ...statusFor(payload.path) } };
    if (action === 'git_switch_branch') return { path: payload.path, ok: true, status: { ...STATUS, branch: payload.branch } };
    return { path: payload.path, ok: false, error: 'nope' };
  };
  return calls;
}

async function mount(elements) {
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  await act(async () => root.render(h('div', null, ...elements)));
  await act(async () => {});
  return { host, unmount: async () => { await act(async () => root.unmount()); host.remove(); } };
}

test('one pill per checkout: a second folder in the same repository hides', async () => {
  setup(() => STATUS);
  const { host, unmount } = await mount([
    h(GitChip, { key: 'a', path: '/repo', order: 0 }),
    h(GitChip, { key: 'b', path: '/repo/sub', order: 1 }),
  ]);
  const pills = host.querySelectorAll('button.git-seg');
  assert.equal(pills.length, 1);
  assert.equal(host.querySelectorAll('.folder-pill-divider').length, 1, 'only the visible git half draws a divider');
  assert.match(pills[0].textContent, /feature/);
  assert.match(pills[0].textContent, /\+3/);
  assert.match(pills[0].textContent, /−1/);
  await unmount();
});

test('two checkouts at the same path on different machines keep a pill each', async () => {
  setup(() => STATUS);
  const { host, unmount } = await mount([
    h(GitChip, { key: 'a', path: '/repo', order: 0 }),
    h(GitChip, { key: 'b', path: '/repo', machineId: 'nas', order: 0 }),
    h(GitChip, { key: 'c', path: '/repo', machineId: 'nas', order: 1 }),
  ]);
  assert.equal(host.querySelectorAll('button.git-seg').length, 2);
  await unmount();
});

test('folders outside git render nothing', async () => {
  setup(() => ({ is_repo: false }));
  const { host, unmount } = await mount([h(GitChip, { path: '/plain', order: 0 })]);
  assert.equal(host.querySelector('button.git-seg'), null);
  await unmount();
});

test('a dirty folder opens branches in a worktree; review and the agent hand-off still work', async () => {
  const calls = setup(() => STATUS);
  const { host, unmount } = await mount([h(GitChip, { path: '/repo', order: 0, onUseFolder: () => {} })]);
  const row = (label) => [...host.querySelectorAll('button')].find((el) => el.textContent.startsWith(label) && el.className.includes('cursor-pointer'));
  assert.match(host.textContent, /opens in a new worktree/, 'uncommitted changes send branches to a worktree');
  assert.deepEqual([...host.querySelectorAll('.git-menu-branches .menu-tag')].map((t) => t.textContent), ['current']);
  assert.doesNotMatch(host.textContent, /Work in/, 'no separate worktree section');
  await act(async () => row('main').dispatchEvent(new Event('click', { bubbles: true })));
  assert.deepEqual(calls.find(([a]) => a === 'git_create_worktree'), ['git_create_worktree', { path: '/repo', branch: 'main' }]);
  assert.equal(calls.find(([a]) => a === 'git_switch_branch'), undefined);
  await act(async () => row('2 uncommitted files').dispatchEvent(new Event('click', { bubbles: true })));
  assert.deepEqual(globalThis.gitReviews[0], ['s1', undefined, 'unstaged', undefined, undefined]);
  globalThis.gitStore.composerDrafts.s1 = 'A long message that is not sent.';
  await act(async () => row('Commit & open PR').dispatchEvent(new Event('click', { bubbles: true })));
  assert.match(globalThis.gitDraft, /^A long message that is not sent\.\n\nCommit .*pull request/s, 'what is typed there stays');
  await unmount();
});

test("the changed files of a working folder open that folder's changes", async () => {
  setup(() => STATUS);
  const { host, unmount } = await mount([h(GitChip, { path: '/library', order: 1 })]);
  const row = [...host.querySelectorAll('button')].find((el) => el.textContent.startsWith('2 uncommitted files') && el.className.includes('cursor-pointer'));
  await act(async () => row.dispatchEvent(new Event('click', { bubbles: true })));
  assert.deepEqual(globalThis.gitReviews, [['s1', undefined, 'unstaged', undefined, '/library']]);
  await unmount();
});

test('the menu is used with the keyboard: rows are buttons, and the arrow keys go through them', async () => {
  setup(() => ({ ...STATUS, branch: 'main', branches: ['main', 'feature'] }));
  const { host, unmount } = await mount([h(GitChip, { key: 'a', path: '/repo', order: 0 })]);
  const stops = [...host.querySelectorAll('.git-menu button, .git-menu input')];
  assert.ok(stops.length >= 5 && host.querySelectorAll('.git-menu div.menu-row').length === 0);
  let focused = null;
  for (const stop of stops) stop.focus = () => { focused = stop; };
  const press = (from, key) => act(async () => { from.dispatchEvent(Object.assign(new Event('keydown', { bubbles: true, cancelable: true }), { key })); });
  await press(host.querySelector('.git-menu-input'), 'ArrowDown');
  assert.equal(focused.textContent.startsWith('main'), true);
  await press(focused, 'ArrowDown');
  assert.equal(focused.textContent, 'feature');
  await press(focused, 'ArrowUp');
  assert.equal(focused.getAttribute('aria-current'), 'true');
  const create = stops.find((el) => el.textContent.startsWith('Create pull request'));
  assert.equal(create.getAttribute('aria-disabled'), 'true', 'on the default branch, and still reachable');
  await unmount();
});

test('a clean folder switches in place', async () => {
  const calls = setup(() => ({ ...STATUS, changes: { files: 0, untracked: 0, conflicts: 0, insertions: 0, deletions: 0 } }));
  const { host, unmount } = await mount([h(GitChip, { path: '/repo', order: 0, onUseFolder: () => {} })]);
  const row = (label) => [...host.querySelectorAll('button')].find((el) => el.textContent.startsWith(label) && el.className.includes('cursor-pointer'));
  assert.doesNotMatch(host.textContent, /opens in a new worktree/);
  assert.deepEqual([...host.querySelectorAll('.git-menu-branches .menu-tag')].map((t) => t.textContent), ['current']);
  await act(async () => row('main').dispatchEvent(new Event('click', { bubbles: true })));
  assert.deepEqual(calls.find(([a]) => a === 'git_switch_branch'), ['git_switch_branch', { path: '/repo', branch: 'main', create: false, carry: false }]);
  assert.equal(calls.find(([a]) => a === 'git_create_worktree'), undefined);
  await unmount();
});

test('a branch checked out in another worktree opens this same folder there', async () => {
  const used = [];
  setup(() => ({ ...STATUS, worktrees: [
    { path: '/repo', folder: '/repo/pkg', branch: 'feature', is_main: true, is_current: true },
    { path: '/repo-worktrees/main', folder: '/repo-worktrees/main/pkg', branch: 'main', is_main: false, is_current: false },
  ] }));
  const { host, unmount } = await mount([h(GitChip, { path: '/repo/pkg', order: 0, onUseFolder: (path) => { used.push(path); } })]);
  const row = (label) => [...host.querySelectorAll('button')].find((el) => el.textContent.startsWith(label) && el.className.includes('cursor-pointer'));
  assert.match(row('main').getAttribute('data-tip'), /opens \/repo-worktrees\/main\/pkg$/, 'the tip names the folder that opens');
  await act(async () => row('main').dispatchEvent(new Event('click', { bubbles: true })));
  const input = host.querySelector('.git-menu-input');
  input.type ||= 'text'; // linkedom leaves a browser's default out, and React listens by it
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(input), 'value').set.call(input, 'main');
  await act(async () => input.dispatchEvent(new Event('input', { bubbles: true })));
  await act(async () => input.dispatchEvent(Object.assign(new Event('keydown', { bubbles: true }), { key: 'Enter' })));
  assert.deepEqual(used, ['/repo-worktrees/main/pkg', '/repo-worktrees/main/pkg'], 'a click and Enter in the filter go to the same folder');
  await unmount();
});

test('changes elsewhere in the checkout are named apart, and still send a branch to a worktree', async () => {
  const calls = setup(() => ({ ...STATUS, changes: { files: 0, untracked: 0, conflicts: 0, insertions: 0, deletions: 0, outside: 2 } }));
  const { host, unmount } = await mount([h(GitChip, { path: '/repo/pkg', order: 0, onUseFolder: () => {} })]);
  const row = (label) => [...host.querySelectorAll('button')].find((el) => el.textContent.startsWith(label) && el.className.includes('cursor-pointer'));
  assert.equal(host.querySelector('.git-seg-badge'), null, 'the pill counts its own folder');
  assert.match(host.textContent, /2 uncommitted files outside this folder/);
  assert.doesNotMatch(host.textContent, /No uncommitted changes/);
  assert.match(host.textContent, /opens in a new worktree/);
  await act(async () => row('main').dispatchEvent(new Event('click', { bubbles: true })));
  assert.deepEqual(calls.find(([a]) => a === 'git_create_worktree'), ['git_create_worktree', { path: '/repo/pkg', branch: 'main' }]);
  assert.equal(calls.find(([a]) => a === 'git_switch_branch'), undefined);
  assert.ok(row('Commit & open PR'), 'the agent commits what the repository has');
  await unmount();

  setup(() => ({ ...STATUS, changes: { ...STATUS.changes, outside: 1 } }));
  const both = await mount([h(GitChip, { path: '/repo/pkg', order: 0 })]);
  assert.match(both.host.textContent, /2 uncommitted files\+3−1/);
  assert.match(both.host.textContent, /1 uncommitted file outside this folder/);
  await both.unmount();
});

test('a refused switch names the files and offers the worktree or carry routes', async () => {
  const calls = setup(() => ({ ...STATUS, changes: { files: 0, untracked: 0, conflicts: 0, insertions: 0, deletions: 0 } }));
  globalThis.gitRequest = (inner => async (action, payload) => {
    if (action === 'git_switch_branch' && !payload.carry) {
      calls.push([action, payload]);
      return { path: payload.path, ok: false, error: 'would overwrite', code: 'overwrite', files: ['deck.pptx'], detail: 'error: Your local changes...' };
    }
    return inner(action, payload);
  })(globalThis.gitRequest);
  const { host, unmount } = await mount([h(GitChip, { path: '/repo', order: 0, onUseFolder: () => {} })]);
  const row = (label) => [...host.querySelectorAll('button')].find((el) => el.textContent.startsWith(label) && el.className.includes('cursor-pointer'));
  await act(async () => row('main').dispatchEvent(new Event('click', { bubbles: true })));
  const card = host.querySelector('.git-menu-error');
  assert.match(card.querySelector('.git-menu-error-title').textContent, /Can't switch to main: 1 file/);
  assert.equal(card.querySelector('.git-menu-error-files').textContent, 'deck.pptx');
  assert.equal(card.querySelector('details'), null, 'no native disclosure widget');
  assert.equal(card.querySelector('.git-menu-error-detail'), null);
  await act(async () => card.querySelector('.git-menu-error-more').dispatchEvent(new Event('click', { bubbles: true })));
  assert.match(card.querySelector('.git-menu-error-detail').textContent, /Your local changes/);
  const buttons = [...card.querySelectorAll('.git-menu-error-btn')].map((b) => b.textContent);
  assert.deepEqual(buttons, ['Open in a worktree', 'Carry the changes over']);
  await act(async () => card.querySelectorAll('.git-menu-error-btn')[1].dispatchEvent(new Event('click', { bubbles: true })));
  assert.deepEqual(calls.find(([a, p]) => a === 'git_switch_branch' && p.carry), ['git_switch_branch', { path: '/repo', branch: 'main', create: false, carry: true }]);
  assert.equal(host.querySelector('.git-menu-error'), null, 'the carry succeeded and cleared the card');
  await unmount();
});

test('binary-only changes show a file count instead of +0 −0', async () => {
  setup(() => ({ ...STATUS, changes: { files: 2, untracked: 1, conflicts: 0, insertions: 0, deletions: 0 } }));
  const { host, unmount } = await mount([h(GitChip, { path: '/repo', order: 0 })]);
  const pill = host.querySelector('button.git-seg');
  assert.match(pill.textContent, /2 files/);
  assert.doesNotMatch(pill.textContent, /\+0/);
  assert.ok(pill.querySelector('.git-seg-dot.is-files'));
  await unmount();
});

test('an open pull request shows its checks and hands failing ones to the agent', async () => {
  // Shape as folder_git._open_pr returned it for a real pull request.
  const run = 'https://github.com/o/r/actions/runs/1/job/';
  const pr = {
    number: 14, url: 'https://github.com/o/r/pull/14', state: 'OPEN', title: 'build(deps): bump katex', isDraft: false,
    checks: {
      total: 20, passed: 13, pending: 0, failed_count: 7,
      failed: ['integration', 'windows-core (windows-2025, x64)', 'windows-core (windows-11-vs2026-arm, arm64)',
        'windows-desktop (windows-2025, x64)', 'windows-desktop (windows-11-vs2026-arm, arm64)', 'web', 'browser']
        .map((name, i) => ({ name, url: `${run}${i}` })),
    },
  };
  setup(() => ({ ...STATUS, pr }));
  const { host, unmount } = await mount([h(GitChip, { path: '/repo', order: 0, onUseFolder: () => {} })]);
  const row = (label) => [...host.querySelectorAll('button')].find((el) => el.textContent.startsWith(label) && el.className.includes('cursor-pointer'));
  assert.ok(row('View pull request #14'));
  assert.equal(host.querySelector('.git-menu-note[aria-live="polite"]')?.textContent, 'Checks: 7 failing · 13 passed');
  await act(async () => row('Fix failing checks with the agent').dispatchEvent(new Event('click', { bubbles: true })));
  assert.match(globalThis.gitDraft, /^Pull request #14 \(https:\/\/github\.com\/o\/r\/pull\/14\) has failing CI checks: integration, windows-core/);
  assert.match(globalThis.gitDraft, /browser\. Read their logs with gh/);
  await unmount();
});

test('the pull request rows open the window where they say, also without gh', async () => {
  let opened = 0;
  const at = async (status, label) => {
    globalThis.gitPulls = [];
    const path = `/window-${opened += 1}`; // the chip keeps what it read of a folder
    setup(() => ({ ...STATUS, root: path, changes: { files: 0, untracked: 0, conflicts: 0, insertions: 0, deletions: 0 }, ...status }));
    const { host, unmount } = await mount([h(GitChip, { path, order: 0 })]);
    const row = [...host.querySelectorAll('button')].find((el) => el.textContent.startsWith(label) && el.className.includes('cursor-pointer'));
    assert.ok(row, label);
    await act(async () => row.dispatchEvent(new Event('click', { bubbles: true })));
    await act(async () => new Promise((resolve) => setTimeout(resolve, 20)));
    await unmount();
    return globalThis.gitPulls.at(-1)?.start;
  };
  assert.equal(await at({}, 'All pull requests'), 'list');
  assert.equal(await at({ gh_available: false }, 'All pull requests'), 'list', 'the window says that gh is missing');
  assert.equal(await at({ gh_available: false }, 'Create pull request'), 'new');
  assert.equal(await at({ pr: { number: 14, url: 'u', state: 'OPEN' } }, 'View pull request #14'), 14);
});

test("the menu uses GitLab's words, and says that Bitbucket is not supported", async () => {
  const host = (kind, name) => ({ kind, name, host: 'h', url: 'https://bitbucket.org/t/r/branch/feature' });
  setup(() => ({ ...STATUS, root: '/gitlab', host: host('gitlab', 'GitLab') }));
  let shown = await mount([h(GitChip, { path: '/gitlab', order: 0 })]);
  assert.match(shown.host.textContent, /Create merge request….*All merge requests….*Commit & open merge request with the agent/);
  assert.doesNotMatch(shown.host.textContent, /[Pp]ull request|PR/);
  await shown.unmount();
  setup(() => ({ ...STATUS, root: '/bitbucket', host: host('bitbucket', 'Bitbucket') }));
  shown = await mount([h(GitChip, { path: '/bitbucket', order: 0 })]);
  assert.match(shown.host.textContent, /Open the branch on BitbucketPull requests on Bitbucket are not supported here/);
  assert.doesNotMatch(shown.host.textContent, /Create pull request|All pull requests|with the agent/);
  await shown.unmount();
});

test('the command palette opens the pull requests of the active chat', async () => {
  const { pullRequestsOpener } = await import('../../components/chat/top-bar/chips/git-chip-registry.ts');
  assert.equal(pullRequestsOpener('s1'), null, 'no folder with a repository is shown');
  setup(() => ({ ...STATUS, root: '/palette' }));
  globalThis.gitPulls = [];
  const { unmount } = await mount([h(GitChip, { path: '/palette', order: 0 })]);
  await act(async () => pullRequestsOpener('s1')());
  await act(async () => new Promise((resolve) => setTimeout(resolve, 20)));
  assert.equal(globalThis.gitPulls.at(-1).start, 'list');
  await unmount();
  assert.equal(pullRequestsOpener('s1'), null);
});

test('the menu says when GitHub could not be asked, and how the repair stands', async () => {
  setup(() => ({ ...STATUS, root: '/repair', pr: { number: 3, url: 'u', state: 'OPEN', repair: { on: true, attempts: 1, max_attempts: 3 } } }));
  let { host, unmount } = await mount([h(GitChip, { path: '/repair', order: 0 })]);
  assert.match(host.textContent, /Automatic repair is on · 1 of 3 attempts/);
  await unmount();
  setup(() => STATUS);
  globalThis.gitRequest = async (action, payload) => {
    if (action === 'git_folder_pull_request') return { ...payload, pr: null, problem: { error: 'x', code: 'gh_offline' } };
    const status = { ...STATUS, root: '/offline', path: '/offline' };
    return { path: '/offline', status: payload.include_branches ? status : summary(status) };
  };
  ({ host, unmount } = await mount([h(GitChip, { path: '/offline', order: 0 })]));
  const seg = host.querySelector('button.git-seg');
  const props = Object.keys(seg).find((key) => key.startsWith('__reactProps'));
  await act(async () => seg[props].onPointerEnter()); await act(async () => {});
  assert.match(host.textContent, /Pull request not looked up: GitHub did not answer/);
  await unmount();
});

test('a pull request without failures offers no fix', async () => {
  setup(() => ({ ...STATUS, pr: { number: 3, url: 'https://github.com/o/r/pull/3', state: 'OPEN',
    checks: { total: 3, passed: 1, pending: 2, failed_count: 0, failed: [] } } }));
  const { host, unmount } = await mount([h(GitChip, { path: '/repo', order: 0, onUseFolder: () => {} })]);
  assert.equal(host.querySelector('.git-menu-note[aria-live="polite"]')?.textContent, 'Checks: 2 running · 1 passed');
  assert.doesNotMatch(host.textContent, /Fix failing checks/);
  await unmount();
});

/** A menu's own facts, which the pill's read leaves out. */
const summary = ({ branches, worktrees, default_branch, has_remote, gh_available, ...rest }) => rest;

test("the menu's facts and the pull request are read apart from the pill's", async () => {
  const PR = { number: 9, url: 'https://github.com/o/r/pull/9', state: 'OPEN' };
  let branch = 'feature'; let failing = false; let answerPr;
  setup(() => STATUS);
  const calls = [];
  globalThis.gitRequest = (action, payload) => {
    calls.push([action, payload]);
    if (action === 'git_folder_pull_request') return new Promise((resolve) => { answerPr = () => resolve({ ...payload, pr: PR }); });
    if (failing) return Promise.resolve({ path: '/apart', status: { path: '/apart', is_repo: true, root: '/apart', error: 'timed out' } });
    const status = { ...STATUS, root: '/apart', branch, path: '/apart', changes: { files: 0, untracked: 0, conflicts: 0, insertions: 0, deletions: 0 } };
    return Promise.resolve({ path: '/apart', status: payload.include_branches ? status : summary(status) });
  };
  const { host, unmount } = await mount([h(GitChip, { path: '/apart', order: 0 })]);
  const seg = () => host.querySelector('button.git-seg');
  const focus = async () => { await act(async () => window.dispatchEvent(new Event('focus'))); await act(async () => {}); };

  assert.deepEqual(calls, [['git_folder_status', { path: '/apart', include_branches: false }]], 'the pill asks for no branch list and no pull request');
  assert.match(host.textContent, /Reading the repository/, 'a remote that was not read is not "none"');
  assert.doesNotMatch(host.textContent, /no origin remote|Install and sign in/);

  const read = Object.keys(seg()).find((key) => key.startsWith('__reactProps'));
  await act(async () => seg()[read].onPointerEnter()); await act(async () => {});
  assert.deepEqual(calls[2], ['git_folder_pull_request', { path: '/apart', branch: 'feature' }]);
  assert.equal(host.querySelectorAll('.git-menu-branches > button').length, 2, 'the branches show before GitHub answers');
  assert.match(host.textContent, /Create pull request/);
  await focus(); // a read of the pill while GitHub is still asked
  await act(async () => answerPr());
  assert.match(host.textContent, /View pull request #9/);

  failing = true; await focus();
  assert.match(seg().textContent, /feature/, 'a read git could not finish leaves what was shown');
  failing = false; await focus();
  assert.match(host.textContent, /View pull request #9/, "the pill's read keeps the menu's facts");
  assert.equal(host.querySelectorAll('.git-menu-branches > button').length, 2);

  branch = 'main'; await focus();
  assert.match(seg().textContent, /main/);
  assert.doesNotMatch(host.textContent, /View pull request/, "another branch does not show this one's pull request");
  await unmount();
});

test("a switch shows the branch the checkout is on, whatever its reply says", async () => {
  const CLEAN = { files: 0, untracked: 0, conflicts: 0, insertions: 0, deletions: 0 };
  let branch = 'feature'; let reply;
  setup(() => ({ ...STATUS, root: '/moved', branch, changes: CLEAN }));
  const read = globalThis.gitRequest;
  globalThis.gitRequest = async (action, payload) => {
    if (action !== 'git_switch_branch') return read(action, payload);
    branch = payload.branch;
    return { path: payload.path, ...reply };
  };
  const { host, unmount } = await mount([h(GitChip, { path: '/moved', order: 0 })]);
  const row = (label) => [...host.querySelectorAll('button')].find((el) => el.textContent.startsWith(label) && el.className.includes('cursor-pointer'));
  const go = async (name) => { await act(async () => row(name).dispatchEvent(new Event('click', { bubbles: true }))); await act(async () => {}); };
  const label = () => host.querySelector('.git-seg-label').textContent;

  // The switch happened; only putting the changes back did not.
  reply = { ok: false, error: 'kept in the stash', code: 'stash_conflict' };
  await go('main');
  assert.equal(label(), 'main');
  assert.match(host.textContent, /latest stash/);

  // The switch happened; the read after it did not finish.
  reply = { ok: true, status: { path: '/moved', is_repo: true, error: 'git did not answer in time' } };
  await go('feature');
  assert.equal(label(), 'feature');
  await unmount();
});

test("gh runs only as the person asks where it would read the macOS keychain", async () => {
  const calls = [];
  setup(() => STATUS);
  globalThis.gitRequest = async (action, payload) => {
    calls.push([action, payload]);
    if (action === 'git_folder_pull_request') return { ...payload, pr: { number: 9, url: 'https://github.com/o/r/pull/9', state: 'OPEN' } };
    const status = { ...STATUS, root: '/kept', path: '/kept', gh_asks_keychain: true };
    return { path: '/kept', status: payload.include_branches ? status : summary(status) };
  };
  const { host, unmount } = await mount([h(GitChip, { path: '/kept', order: 0 })]);
  const seg = host.querySelector('button.git-seg');
  const props = Object.keys(seg).find((key) => key.startsWith('__reactProps'));
  await act(async () => seg[props].onPointerEnter()); await act(async () => {});
  await act(async () => window.dispatchEvent(new Event('focus'))); await act(async () => {});
  assert.deepEqual([...new Set(calls.map(([action]) => action))], ['git_folder_status']);
  assert.match(host.textContent, /reads its sign-in from the macOS keychain/);
  const row = [...host.querySelectorAll('button')].find((el) => el.textContent.startsWith('Look up this branch') && el.className.includes('cursor-pointer'));
  await act(async () => row.dispatchEvent(new Event('click', { bubbles: true }))); await act(async () => {});
  assert.deepEqual(calls.at(-1), ['git_folder_pull_request', { path: '/kept', branch: 'feature', asked: true }]);
  assert.match(host.textContent, /View pull request #9/);
  await unmount();
});

test('a folder on another machine is read and changed there: branches, worktrees and pull requests', async () => {
  for (const files of [0, 2]) {
    const there = { path: `/home/me/app${files}`, machine_id: 'ubuntu' };
    const status = { ...STATUS, remote: true, has_remote: true, gh_available: true, default_branch: 'main', changes: { ...STATUS.changes, files } };
    const calls = setup(() => status);
    const { host, unmount } = await mount([
      h(GitChip, { key: 'a', path: there.path, machineId: 'ubuntu', order: 0, onUseFolder: () => {} }),
    ]);
    assert.deepEqual(calls[0], ['git_folder_status', { ...there, include_branches: false }]);
    assert.match(host.textContent, /pull request/);
    if (files) {
      const row = [...host.querySelectorAll('.git-menu button')].find((el) => el.textContent.startsWith('2 uncommitted files'));
      assert.equal(row.getAttribute('aria-disabled'), null);
      await act(async () => row.dispatchEvent(new Event('click', { bubbles: true })));
      assert.deepEqual(globalThis.gitReviews, [['s1', undefined, 'unstaged', undefined, undefined]], 'Review reads the folder there');
    }
    const main = [...host.querySelectorAll('.git-menu-branches > button')].find((row) => row.textContent === 'main');
    await act(async () => { main.dispatchEvent(new window.Event('click', { bubbles: true })); });
    // Uncommitted changes there stay where they are, as they do here.
    const [, request] = calls.find(([action]) => action === (files ? 'git_create_worktree' : 'git_switch_branch'));
    assert.deepEqual(request, files ? { ...there, branch: 'main' } : { ...there, branch: 'main', create: false, carry: false });
    assert.ok(calls.every(([, payload]) => payload.machine_id === 'ubuntu'));
    await unmount();
  }
});

test('a repository that git refuses says why and how to allow it', async () => {
  const refused = {
    is_repo: true, code: 'dubious_ownership', error: 'Git does not open this repository',
    detail: "fatal: detected dubious ownership in repository at '//nas/work/app'",
    command: 'git config --global --add safe.directory "%(prefix)///nas/work/app"',
  };
  let allowed = false;
  const calls = setup(() => (allowed ? { ...STATUS, root: '//nas/work/app' } : refused));
  const { host, unmount } = await mount([h(GitChip, { path: '/refused', machineId: 'nas', order: 0 })]);
  const pill = host.querySelector('button.git-seg-blocked');
  assert.equal(pill.textContent, 'Git blocked');
  const card = host.querySelector('[role="alert"]');
  assert.match(card.textContent, /belongs to another user.*does not change Git's settings.*Run this on The NAS.*dubious ownership/s);
  assert.equal(card.querySelector('[data-copy]').getAttribute('data-copy'), refused.command);
  assert.equal(host.querySelector('.git-menu-branches'), null, 'nothing that git would refuse is offered');
  allowed = true;
  const again = [...card.querySelectorAll('button')].find((button) => button.textContent === 'Try again');
  await act(async () => again.dispatchEvent(new Event('click', { bubbles: true })));
  assert.equal(host.querySelector('.git-seg-blocked'), null);
  assert.equal(host.querySelector('.git-seg-label').textContent, 'feature');
  assert.ok(calls.every(([action]) => action.startsWith('git_folder_')), 'the pill runs no command that changes git');
  await unmount();
});
