/** /share: a link made from the choices shown, the links there are, and /export as another format. */
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { expect, it, vi } from 'vitest';

import { KEYS } from '../keyHarness.js';
import { workerRoutes } from '../workerRoutes.js';
import { interactive, output, screen, temporaryState } from './interactiveClient.js';

temporaryState();

const URL_OF = 'http://192.168.1.20:18190/share/token/';
const link = (over: object = {}) => ({
  id: 'one', kind: 'conversation', title: 'Trip plan', ways: ['lan'], links: [{ way: 'lan', url: URL_OF }], expires_at: null,
  password: false, views: 3, files: 0, secrets_removed: 2, left_out: 0, ...over,
});
const reach = (over: object = {}) => ({ lan: true, tailnet: false, tailnet_outdated: false, problem: '', warning: '', ...over });

it('makes a link from what the choices show', async () => {
  const worker = workerRoutes({
    'GET /api/shares': { shares: [], reach: reach() },
    'POST /api/shares': { share: link(), reach: reach() },
  });
  const { view, sendText } = interactive('s1');
  try {
    await sendText('/share');
    await view.settle();
    await view.type(KEYS.enter);
    expect(screen(view)).toMatch(/Files\s+no.*Who can open it\s+this local network.*How long\s+1 day.*Password\s+none/s);
    // Files on; a computer without a tailnet has one network to choose; seven days; a password.
    for (const key of [KEYS.enter, KEYS.down, KEYS.down, KEYS.down, KEYS.enter, KEYS.down, KEYS.enter, KEYS.down, KEYS.enter]) await view.type(key);
    for (const key of ['open sesame', KEYS.enter]) await view.type(key);
    expect(screen(view)).toMatch(/Files\s+yes.*this local network.*7 days.*Password\s+set/s);
    expect(output(view)).not.toContain('open sesame');
    for (const key of [KEYS.up, KEYS.enter]) await view.type(key);
    await vi.waitFor(() => expect(output(view)).toContain(URL_OF));
    expect(worker.of('POST /api/shares')[0]!.body).toMatchObject({
      kind: 'conversation', session_id: 's1', files: true, tools: false, thinking: false, ways: ['lan'], hours: 168, password: 'open sesame',
    });
    expect(output(view)).toMatch(/only while this computer is on/);
    expect(output(view)).toMatch(/2 values that look like secrets were removed/);
  } finally { view.unmount(); }
});

it('lists the links and ends one', async () => {
  let shares = [link(), link({ id: 'two', title: '', links: [{ way: 'lan', url: '' }] })];
  const worker = workerRoutes({
    'GET /api/shares': () => ({ shares, reach: reach() }),
    'DELETE /api/shares/one': () => { shares = shares.slice(1); return { shares, reach: reach() }; },
  });
  const { view, sendText } = interactive(null);
  try {
    await sendText('/share');
    await view.settle();
    expect(screen(view)).toMatch(/Trip plan\s+opened 3 times · until you end it.*Untitled\s+not reachable now.*End all links/s);
    expect(screen(view)).not.toContain('Share this conversation');
    await view.type(KEYS.enter);
    for (let step = 0; step < 4; step += 1) await view.type(KEYS.down);
    await view.type(KEYS.enter);
    await vi.waitFor(() => expect(output(view)).toContain('The link has ended.'));
    expect(worker.of('DELETE /api/shares/one')).toHaveLength(1);
    await view.settle();
    expect(screen(view)).not.toContain('Trip plan');
  } finally { view.unmount(); }
});

it('changes how long a link opens and takes its password away', async () => {
  const worker = workerRoutes({
    'GET /api/shares': { shares: [link({ password: true })], reach: reach({ lan: false }) },
    'PATCH /api/shares/one': { share: link({ expires_at: 4102444800 }), reach: reach() },
  });
  const { view, sendText } = interactive(null);
  try {
    await sendText('/share');
    await view.settle();
    for (const key of [KEYS.enter, KEYS.down, KEYS.down, KEYS.down, KEYS.enter]) await view.type(key);
    expect(screen(view)).toMatch(/Who can open it\s+this local network.*How long\s+until you end it.*Password\s+unchanged/s);
    for (const key of [KEYS.down, KEYS.enter, KEYS.down, KEYS.enter, KEYS.enter]) await view.type(key);
    expect(screen(view)).toMatch(/How long\s+1 hour.*Password\s+none/s);
    for (const key of [KEYS.up, KEYS.enter]) await view.type(key);
    await vi.waitFor(() => expect(worker.of('PATCH /api/shares/one')[0]?.body).toEqual({ ways: ['lan'], hours: 1, password: '' }));
    await vi.waitFor(() => expect(output(view)).toMatch(/It works until .*(2099|2100)/));
  } finally { view.unmount(); }
});

it('says why no link can be made, and keeps the choices after a refusal', async () => {
  let network = reach({ lan: false });
  workerRoutes({
    'GET /api/shares': () => ({ shares: [], reach: network }),
    'POST /api/shares': { status: 409, error: 'A private chat is not shared.', code: 'private' },
  });
  const { view, sendText } = interactive('s1');
  try {
    await sendText('/share');
    await view.settle();
    await view.type(KEYS.enter);
    expect(screen(view)).toContain('on no network a link could be opened from');
    network = reach({ lan: false, tailnet: true });
    await view.type(KEYS.enter);
    await view.settle();
    expect(screen(view)).toMatch(/Who can open it\s+my tailnet/);
    for (const key of [KEYS.up, KEYS.enter]) await view.type(key);
    await vi.waitFor(() => expect(output(view)).toContain('No link was made: A private chat is not shared.'));
    expect(screen(view)).toMatch(/Who can open it\s+my tailnet/);
  } finally { view.unmount(); }
});

it('exports HTML and PDF by the name of the file', async () => {
  const folder = mkdtempSync(join(tmpdir(), 'cli-export-'));
  const worker = workerRoutes({
    'GET /api/sessions/s1/export': (_body, url) => (url.searchParams.get('format') === 'pdf'
      ? { status: 409, error: 'A PDF is made with Chrome, Edge or Chromium, and none is installed here.' } : { page: true }),
  });
  const { view, sendText } = interactive('s1');
  try {
    const file = join(folder, 'plan.html');
    await sendText(`/export ${file}`);
    await vi.waitFor(() => expect(readFileSync(file, 'utf8')).toBe('{"page":true}'));
    await sendText('/export pdf');
    await vi.waitFor(() => expect(output(view)).toContain('Export failed: A PDF is made with Chrome'));
    expect(worker.of('GET /api/sessions/s1/export').map((asked) => asked.query.format)).toEqual(['html', 'pdf']);
  } finally { view.unmount(); rmSync(folder, { recursive: true, force: true }); }
});
