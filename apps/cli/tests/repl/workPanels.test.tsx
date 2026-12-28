/** The panels in the input's place: background work, web previews, import, backups, pull requests, services. */
import { describe, expect, it, vi } from 'vitest';
import { KEYS } from '../keyHarness.js';
import { checksText } from '../../src/screens/repl/panels/PullRequestsPanel.js';
import { importOptions, outcomeText } from '../../src/screens/repl/panels/ImportPanel.js';
import { restoreText, sizeText } from '../../src/screens/repl/panels/BackupPanel.js';
import { workerRoutes } from '../workerRoutes.js';
import { interactive, output, screen, temporaryState } from './interactiveClient.js';

vi.mock('../../src/utils/backend.js', async (actual) => ({
  ...await actual<typeof import('../../src/utils/backend.js')>(), openInBrowser: vi.fn(() => true),
}));
temporaryState();

const command = { id: 'p1', display: 'npm test', status: 'running', started_at: 100, can_stop: true, last_line: '3 passed' };
const call = { id: 'p2', title: 'Search (github)', status: 'running', started_at: 60, backend_id: 'mcp', can_stop: true };

describe('/running', () => {
  it('counts and lists commands and MCP calls, shows output and stops one', async () => {
    let items: object[] = [command, call];
    const worker = workerRoutes({
      'GET /api/session/selected/processes': () => ({ items, calls: [{ id: 'c', name: 'bash', command: 'sleep 9', started_at: 119 }], now: 120 }),
      'GET /api/process/p1': { process: command, output: 'one\n\x1b[31mtwo\x1b[0m\n' },
      'POST /api/process/p1/stop': () => { items = [call]; return { process: command }; },
    });
    const { view, sendText, emit } = interactive();
    try {
      await view.settle();
      expect(screen(view)).toContain('2 running');
      await sendText('/running');
      await view.settle();
      expect(screen(view)).toMatch(/npm test.*20s · 3 passed.*Search \(github\).*MCP · 1m 0s.*Part of the running turn.*bash/);
      await view.type(KEYS.enter);
      await view.type(KEYS.enter);
      await view.settle();
      expect(output(view)).toMatch(/Output of npm test:/);
      await view.type(KEYS.enter);
      await view.type(KEYS.down);
      await view.type(KEYS.enter);
      await view.settle();
      expect(worker.of('POST /api/process/p1/stop')[0]?.query).toEqual({ session_id: 'selected' });
      emit({ type: 'changed', topic: 'processes', keys: null });
      await vi.waitFor(() => expect(screen(view)).toContain('1 running'), { timeout: 3000, interval: 10 });
    } finally { view.unmount(); }
  });

  it('says so when nothing runs, and closes when another conversation is opened', async () => {
    workerRoutes({ 'GET /api/session/selected/processes': { items: [], calls: [], now: 1 } });
    const { view, sendText } = interactive();
    try {
      await sendText('/running');
      await view.settle();
      expect(screen(view)).toContain('Nothing runs in the background');
      await view.type(KEYS.enter);
      expect(screen(view)).not.toContain('Nothing runs');
    } finally { view.unmount(); }
    const fresh = interactive(null);
    try {
      await fresh.sendText('/running');
      expect(output(fresh.view)).toContain('belongs to a conversation');
    } finally { fresh.view.unmount(); }
  });
});

it('/preview starts a command and says when its server answers, also after the panel closed', async () => {
  const preview = { id: 'p', name: 'dev', folder: '/p', url: 'http://localhost:5173/', exit_code: null, last_line: '' };
  let status = 'starting';
  const worker = workerRoutes({
    'GET /api/session/selected/web-preview': (_body: unknown, url: URL) => ({
      previews: worker?.of('POST /api/session/selected/web-preview').length ? [{ ...preview, status }] : [],
      ...(url.searchParams.get('find') === 'false' ? {} : { found: [{ name: 'dev', command: 'npm run dev', folder: '/p', install: 'npm install' }] }),
    }),
    'POST /api/session/selected/web-preview': () => ({ preview: { ...preview, status } }),
  });
  const { view, sendText } = interactive();
  try {
    await sendText('/preview');
    await view.settle();
    expect(screen(view)).toMatch(/Install and start dev.*npm install in \/p, then npm run dev.*Start dev without installing/);
    await view.type(KEYS.enter);
    expect(worker.of('POST /api/session/selected/web-preview')[0]?.body).toEqual({ name: 'dev', install: true });
    await view.type(KEYS.escape);
    await view.settle();
    status = 'ready';
    await vi.waitFor(() => expect(output(view)).toContain('dev is ready: http://localhost:5173/'), { timeout: 4000, interval: 10 });
  } finally { view.unmount(); }
});

it('/import says why the other apps were not read and tries again', async () => {
  let failing = true;
  workerRoutes({ 'GET /api/app-import': () => {
    return failing ? { status: 500, error: 'PermissionError: config.toml' } : { items: [], unreadable: [] };
  } });
  const { view, sendText } = interactive();
  try {
    await sendText('/import');
    await view.settle();
    expect(screen(view)).toMatch(/Not read: .*PermissionError: config\.toml.*enter try again · esc close/);
    failing = false;
    await view.type(KEYS.enter);
    await view.settle();
    expect(screen(view)).toContain('None of these apps has anything to bring over');
  } finally { view.unmount(); }
});

it('/import ticks what is new and copies secrets only when told to', async () => {
  const item = (id: string, fields: object) => ({
    id, app: 'codex', app_label: 'Codex', kind: 'mcp', name: id, source: '', detail: '', secrets: [], missing: [], notes: [],
    state: 'new', target: id, same_as: '', suggested: true, ...fields,
  });
  const worker = workerRoutes({
    'GET /api/app-import': { items: [item('docs', { secrets: ['API_KEY'] }), item('here', { state: 'present', suggested: false })], unreadable: [],
      left_out: [{ app: 'claude-code', app_label: 'Claude Code', kind: 'hook', count: 2, reason: 'hook_kind' }] },
    'POST /api/app-import/preview': ({ id }) => ({ id, parts: [{ name: 'docs', text: '{"command": "npx"}', cut: false, diff: '' }], more: 0 }),
    'POST /api/app-import': { results: [{ id: 'docs', status: 'added', target: 'docs', error: null, kind: 'mcp' }], servers: [] },
  });
  const { view, sendText } = interactive(null);
  try {
    await sendText('/import');
    await view.settle();
    expect(screen(view)).toMatch(/Codex · MCP servers · docs.*secrets: API_KEY/);
    expect(screen(view)).not.toMatch(/· here/);
    expect(screen(view)).toContain('Not listed, Claude Code: 2 hooks for events or of types');
    // What it would bring, with the ticks kept.
    await view.type('\x1b[C');
    await view.settle();
    expect(screen(view)).toMatch(/── docs.*"command": "npx".*1\/1 checked/);
    await view.type(KEYS.enter);
    expect(screen(view)).toContain('They use secrets: API_KEY');
    await view.type(KEYS.enter);
    await view.settle();
    expect(worker.of('POST /api/app-import')[0]?.body).toEqual({ items: ['docs'], with_secrets: [] });
    expect(output(view)).toContain('/mcp edit docs env API_KEY=VALUE');
  } finally { view.unmount(); }
});

it('/import that ends after its panel was closed leaves the panel opened since', async () => {
  let ended!: () => void;
  const late = new Promise<void>((resolve) => { ended = resolve; });
  workerRoutes({
    'GET /api/app-import': { items: [{ id: 'docs', app: 'codex', app_label: 'Codex', kind: 'skill', name: 'docs', source: '', detail: '',
      secrets: [], missing: [], notes: [], state: 'new', target: 'docs', same_as: '', suggested: true }], unreadable: [] },
    'POST /api/app-import': { results: [], servers: [] },
    'GET /api/backups': { backups: [], directory: '/b', automatic: 'daily', last_restore: null, running: null, last_backup: null },
  });
  const quick = fetch;
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (init?.method === 'POST') await late;
    return quick(url, init);
  });
  const { view, sendText } = interactive(null);
  try {
    await sendText('/import');
    await view.settle();
    await view.type(KEYS.enter);
    expect(screen(view)).toContain('It goes on when you close this');
    await view.type(KEYS.escape);
    await sendText('/backup');
    await view.settle();
    expect(screen(view)).toContain('automatic: daily');
    ended();
    await view.settle();
    expect(output(view)).toContain('Imported 0.');
    expect(screen(view)).toContain('automatic: daily');
  } finally { view.unmount(); }
});

it('/backup asks before a restore and says how it ended', async () => {
  let last: object | null = null;
  const worker = workerRoutes({
    'GET /api/backups': () => ({ backups: [{ name: 'a.zip', size: 2048, created_at: 1_700_000_000, kind: 'auto' }], directory: '/b', automatic: 'daily', last_restore: last }),
    'POST /api/backups/a.zip/restore': () => { last = { id: 'r1', ok: true, safety: 'pre.zip' }; return { status: 202, id: 'r1' }; },
  });
  const { view, sendText } = interactive(null);
  try {
    await sendText('/backup');
    await view.settle();
    expect(screen(view)).toMatch(/automatic: daily.*2\.0 KB.*automatic · a\.zip/);
    for (const key of [KEYS.down, KEYS.down, KEYS.enter, KEYS.enter]) await view.type(key);
    expect(screen(view)).toContain('OpenProgram restarts and what runs now is stopped');
    // The first answer is the one that changes nothing.
    await view.type(KEYS.enter);
    expect(worker.of('POST /api/backups/a.zip/restore')).toHaveLength(0);
    for (const key of [KEYS.enter, KEYS.down, KEYS.enter]) await view.type(key);
    expect(worker.of('POST /api/backups/a.zip/restore')).toHaveLength(1);
    await vi.waitFor(() => expect(output(view)).toMatch(/Restored a\.zip/), { timeout: 4000, interval: 10 });
  } finally { view.unmount(); }
});

it('/backup shows how far one is, cancels it, and says why the last one failed', async () => {
  const page = (over: object) => ({ backups: [], directory: '/b', automatic: 'daily', last_restore: null, running: null, last_backup: null, ...over });
  let now = page({ running: { kind: 'auto', started_at: 1, phase: 'writing', done: 3, total: 4 } });
  const worker = workerRoutes({
    'GET /api/backups': () => now,
    'POST /api/backups/cancel': () => {
      now = page({ last_backup: { kind: 'auto', started_at: 1, finished_at: 2, ok: false, code: 'disk_full', error: 'The disk is full: /b' } });
      return { cancelled: true };
    },
  });
  const { view, sendText } = interactive(null);
  try {
    await sendText('/backup');
    await view.settle();
    expect(screen(view)).toContain('The automatic backup is being made: writing, 75%.');
    for (const key of [KEYS.down, KEYS.enter]) await view.type(key);
    expect(worker.of('POST /api/backups/cancel')).toHaveLength(1);
    await view.settle();
    // The line ends where the window does; the note below has all of it.
    expect(screen(view)).toMatch(/The last backup was not made.*automatic: The disk/);
    for (const key of [KEYS.down, KEYS.down, KEYS.enter]) await view.type(key);
    expect(screen(view)).toContain('esc close');
    expect(screen(view)).toContain('The disk is full: /b');
  } finally { view.unmount(); }
});

it('/pr reads the folder of the project, shows one pull request and starts its repair', async () => {
  workerRoutes({});
  const { view, sendText, messages, emit } = interactive();
  const answer = (action: string, data: object) => emit({ type: action, data: { ok: true, action, request_id: messages(action).at(-1)!.request_id, ...data } });
  try {
    await sendText('/pr 7');
    emit({ type: 'projects_list', data: {
      request_id: messages('list_projects').at(-1)!.request_id, projects: [{ id: 'p', path: '/work', machine_id: 'box' }], current_project_id: 'p',
    } });
    await view.settle();
    expect(messages('git_pull_request')[0]).toMatchObject({ path: '/work', machine_id: 'box', number: 7 });
    const pull = {
      number: 7, title: 'Fix it', url: 'https://github.com/a/b/pull/7', branch: 'fix', base: 'main', head: 'h', state: 'OPEN', is_draft: false, own: true,
      files: 1, additions: 2, deletions: 1, review_decision: null, checks: [{ name: 'test', outcome: 'failed', url: null }], threads: [],
      merge_methods: ['squash'], merge_state: 'BLOCKED', mergeable: 'MERGEABLE', auto_merge: false, can_merge: true, can_edit: true, can_close: true, queue: null,
    };
    answer('git_pull_request', { pull, repair: { on: false, status: 'off', attempts: 0, max_attempts: 3 } });
    await view.settle();
    expect(screen(view)).toMatch(/#7 Fix it.*1 failed.*Repair failed checks automatically/);
    for (const key of [KEYS.down, KEYS.enter]) await view.type(key);
    expect(messages('git_pull_request_changes')[0]).toMatchObject({ path: '/work', number: 7 });
    answer('git_pull_request_changes', { files: [{ path: 'a.py', old_path: null, op: 'modify', added: 1, removed: 0, diff: '@@ -1 +1 @@\n+\x1b[31mred' }], total: 1, next: null, head: 'h' });
    await view.settle();
    expect(output(view)).toMatch(/#7 changes 1 file[^]*\+red/);
    for (const key of [KEYS.down, KEYS.down, KEYS.down, KEYS.down, KEYS.enter]) await view.type(key);
    expect(messages('git_pull_request_repair')[0]).toMatchObject({ path: '/work', number: 7, on: true, session_id: 'selected' });
    answer('git_pull_request_repair', { repair: { on: true, status: 'on', attempts: 0, max_attempts: 3 } });
    await view.settle();
    expect(output(view)).toContain('a turn in this conversation repairs them, up to 3 times');
    answer('git_pull_request', { pull: { ...pull, state: 'CLOSED', can_reopen: true }, repair: { on: false, status: 'off', attempts: 0, max_attempts: 3 } });
    await view.settle();
    expect(screen(view)).toMatch(/Reopen/);
    expect(screen(view)).not.toMatch(/Repair failed checks|Close without merging/);
  } finally { view.unmount(); }
});

it('/pr on a GitLab server has its words, and says how to sign in there', async () => {
  workerRoutes({});
  const { view, sendText, messages, emit } = interactive();
  const host = { kind: 'gitlab', name: 'GitLab', host: 'git.example.com', address: 'https://git.example.com', url: '' };
  const answer = (action: string, data: object) => emit({ type: action, data: { ok: true, action, request_id: messages(action).at(-1)!.request_id, ...data } });
  try {
    await sendText('/pr !12');
    emit({ type: 'projects_list', data: {
      request_id: messages('list_projects').at(-1)!.request_id, projects: [{ id: 'p', path: '/work' }], current_project_id: 'p',
    } });
    await view.settle();
    expect(messages('git_pull_request')[0]).toMatchObject({ path: '/work', number: 12 });
    answer('git_pull_request', { repair: { on: false, status: 'off', attempts: 0, max_attempts: 3 }, pull: {
      number: 12, title: 'Fix it', url: 'https://git.example.com/a/b/-/merge_requests/12', branch: 'fix', base: 'main', head: 'h', state: 'OPEN', is_draft: false,
      files: 1, additions: null, deletions: null, review_decision: null, checks: [], threads: [], merge_methods: ['merge', 'squash'], merge_style: 'ff',
      merge_state: 'CLEAN', mergeable: 'MERGEABLE', blocker: 'mergeable', auto_merge: false, auto_merge_allowed: true, can_merge: true, can_edit: true,
      can_close: true, can_update_branch: true, queue: null, host,
    } });
    await view.settle();
    expect(screen(view)).toMatch(/!12 Fix it.*Open on GitLab/);
    expect(screen(view)).not.toMatch(/null/);
    // Approving asks first, and names the commit that is shown.
    for (const key of [KEYS.down, KEYS.down, KEYS.down]) await view.type(key);
    await view.type(KEYS.enter);
    expect(screen(view)).toMatch(/Approve !12 at the commit h\?/);
    expect(messages('git_pull_request_review')).toEqual([]);
    await view.type(KEYS.escape);
    await view.settle();
    for (const key of [KEYS.down, KEYS.down, KEYS.down, KEYS.down, KEYS.down, KEYS.down]) await view.type(key);
    expect(screen(view)).toMatch(/Rebase the branch onto main/);
    await view.type(KEYS.escape);
    await view.settle();
    await sendText('/pr');
    emit({ type: 'projects_list', data: { request_id: messages('list_projects').at(-1)!.request_id, projects: [], current_project_id: null } });
    await view.settle();
    answer('git_pull_requests', { ok: false, error: '401', code: 'gl_signed_out', host });
    await view.settle();
    expect(screen(view)).toMatch(/Sign in to git\.example\.com.*openprogram gitlab sign-in https:\/\/git\.example\.com/);
  } finally { view.unmount(); }
});

it('/pr lists, reads the next page, filters, and says what to do when gh is missing', async () => {
  workerRoutes({});
  const { view, sendText, messages, emit } = interactive(null);
  const answer = (data: object) => emit({ type: 'git_pull_requests', data: { action: 'git_pull_requests', request_id: messages('git_pull_requests').at(-1)!.request_id, ...data } });
  const row = (number: number) => ({ number, title: `Change ${number}`, is_draft: false, checks: null, review_decision: null, author: 'ann', url: '' });
  try {
    await sendText('/pr');
    emit({ type: 'projects_list', data: { request_id: messages('list_projects').at(-1)!.request_id, projects: [], current_project_id: null } });
    await view.settle();
    answer({ ok: true, pulls: [row(1)], total: 2, after: 'next', repository: 'a/b' });
    await view.settle();
    expect(screen(view)).toMatch(/a\/b.*#1 Change 1.*More….*1 of 2.*Opened by you/);
    for (const key of [KEYS.down, KEYS.enter]) await view.type(key);
    expect(messages('git_pull_requests').at(-1)).toMatchObject({ which: 'all', after: 'next' });
    answer({ ok: true, pulls: [row(2)], total: 2, after: null, repository: 'a/b' });
    await view.settle();
    expect(screen(view)).toMatch(/#1 Change 1.*#2 Change 2/);
    for (const key of [KEYS.down, KEYS.down, KEYS.enter]) await view.type(key);
    expect(messages('git_pull_requests').at(-1)).toMatchObject({ which: 'mine' });
    answer({ ok: false, error: 'no gh', code: 'gh_missing' });
    await view.settle();
    expect(screen(view)).toMatch(/GitHub CLI \(gh\) is not installed.*gh auth login.*cli\.github\.com/);
  } finally { view.unmount(); }
});

it('/mcp connect asks for a token without showing it, and /mcp finish hands an address over', async () => {
  const worker = workerRoutes({
    'GET /api/mcp/catalog/suggested': { connectors: [{
      name: 'github', title: 'GitHub', description: { en: 'Code.', zh: '' }, type: 'http', url: 'https://api.example/mcp', auth: { kind: 'bearer' },
      token_page: 'https://github.com/settings/tokens', token_help: { en: 'Make a token.', zh: '' },
    }] },
    'GET /api/mcp/servers': { servers: [] },
    'POST /api/mcp/servers': { name: 'github', enabled: true, ready: true, error: null, tool_count: 4 },
    'POST /api/mcp/servers/linear/auth/callback': { status: 400, detail: 'this address belongs to another sign-in' },
  });
  const { view, sendText } = interactive(null);
  try {
    await sendText('/mcp connect');
    await view.settle();
    await view.type(KEYS.enter);
    await view.type('tok-123');
    await view.type(KEYS.enter);
    await view.settle();
    expect(worker.of('POST /api/mcp/servers')[0]?.body).toMatchObject({ name: 'github', auth: { kind: 'bearer', token: 'tok-123' } });
    expect(output(view)).toContain('MCP server github connected: ready, 4 tools.');
    await sendText('/mcp finish linear');
    await view.type('http://127.0.0.1:1/callback?code=c0de');
    await view.type(KEYS.enter);
    await view.settle();
    expect(output(view)).toContain('was not finished: this address belongs to another sign-in');
    expect(output(view)).not.toMatch(/tok-123|c0de/);
  } finally { view.unmount(); }
});

it('words of the outcomes', () => {
  expect(sizeText(1536)).toBe('1.5 KB');
  expect(checksText({ total: 3, passed: 1, pending: 1, failed_count: 1, failed: [] })).toBe('1 failed, 1 running, 1 passed');
  expect(restoreText(null, 'a')).toContain('gave no result in time');
  expect(restoreText({ id: 'x', ok: false, error: 'bad archive' }, 'a')).toBe('The restore failed. Nothing was changed. bad archive');
  expect(restoreText({ id: 'x', ok: false, previous_state: false, safety: 's.zip' }, 'a')).toContain('s.zip');
  expect(outcomeText({ results: [{ id: 'a', status: 'failed', target: '', error: 'no folder', kind: 'skill' }], servers: [] } as never, [], false))
    .toBe('Imported 0.\nNot imported: a: no folder');
  const review = { id: 'c', status: 'added', target: 'review-codex.md', renamed: [{ from: '/review', to: '/review-codex' }] };
  expect(outcomeText({ results: [review], servers: [] } as never, [], false)).toBe('Imported 1.\n/review is /review-codex here.');
  const offered = { app_label: 'Codex', kind: 'command', name: 'review', detail: '', secrets: [], missing: [], state: 'new', same_as: '', suggested: true };
  expect(importOptions([
    { ...offered, id: 'c', notes: [{ code: 'own_name', name: '/review-codex' }], renamed: review.renamed },
    { ...offered, id: 'p', kind: 'plugin', notes: [], renamed: [{ from: '/btw', to: '/kit:btw' }] },
  ]).map((option) => option.description)).toEqual([
    'added as /review-codex, OpenProgram uses the name itself', '/btw is /kit:btw here',
  ]);
});
