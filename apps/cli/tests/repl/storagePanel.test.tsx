/** /storage: sizes, clearing after a question, conversations by size, and the line about a full disk. */
import { expect, it, vi } from 'vitest';

import { setLanguage } from '../../src/i18n.js';
import { clearedText } from '../../src/screens/repl/panels/StoragePanel.js';
import { withoutSteps } from '../../src/screens/repl/transcriptRows.js';
import { lowDiskText } from '../../src/screens/repl/useLowDisk.js';
import { KEYS } from '../keyHarness.js';
import { workerRoutes } from '../workerRoutes.js';
import { interactive, output, screen, temporaryState } from './interactiveClient.js';

temporaryState();

const GB = 1024 ** 3;
const kind = (id: string, label: string, bytes: number, clearable = 0) => ({
  id, label, label_zh: `${label}（中）`, about: `About ${label}.`, about_zh: `${label}的说明。`,
  loses: clearable ? `What ${label} loses.` : '', loses_zh: clearable ? `${label}的损失。` : '', page: '', bytes, clearable,
});
const page = (over: object = {}) => ({
  directory: '/state', disk: { free: 40 * GB, total: 100 * GB, level: 'ok' }, measured_at: Date.now() / 1000 - 120, old: false, total: 3 * GB,
  categories: [kind('conversations', 'Conversations', 2 * GB), kind('caches', 'Caches', GB, GB)],
  conversations: 2, running: null, failed: null, clearing: null, ...over,
});

it('shows the kinds by size and clears one after a question that says what is lost', async () => {
  const worker = workerRoutes({
    'GET /api/storage': () => page(),
    'POST /api/storage/caches/clear': { category: 'caches', freed: GB, left: 1 },
  });
  const { view, sendText } = interactive(null);
  try {
    await sendText('/storage');
    await view.settle();
    expect(screen(view)).toMatch(/3\.0 GB in \/state.*40\.0 GB free of 100\.0 GB/);
    expect(screen(view)).toMatch(/2\.0 GB\s+Conversations.*1\.0 GB\s+Caches.*1\.0 GB can be cleared/);
    for (const key of [KEYS.down, KEYS.enter]) await view.type(key);
    expect(screen(view)).toContain('What Caches loses.');
    // The first answer is the one that changes nothing.
    await view.type(KEYS.enter);
    expect(worker.of('POST /api/storage/caches/clear')).toHaveLength(0);
    for (const key of [KEYS.down, KEYS.enter, KEYS.down, KEYS.enter]) await view.type(key);
    await view.settle();
    expect(worker.of('POST /api/storage/caches/clear')).toHaveLength(1);
    expect(output(view)).toContain('Caches: freed 1.0 GB. 1 part is in use and stayed.');
  } finally { view.unmount(); }
});

it('measures by itself the first time, and can be stopped', async () => {
  let now = page({ measured_at: null, old: true, categories: [], total: 0 });
  const worker = workerRoutes({
    'GET /api/storage': () => now,
    'POST /api/storage/measure': () => { now = page({ measured_at: null, old: true, categories: [], running: { files: 1200, bytes: GB } }); return { started: true }; },
    'POST /api/storage/measure/cancel': () => { now = page({ measured_at: null, old: true, categories: [] }); return { cancelled: true }; },
  });
  const { view, sendText } = interactive(null);
  try {
    await sendText('/storage');
    await vi.waitFor(() => expect(screen(view)).toContain('Measuring: 1,200 files, 1.0 GB'), 4000);
    for (const key of [KEYS.down, KEYS.enter]) await view.type(key);
    await vi.waitFor(() => expect(screen(view)).toContain('Nothing has been measured yet.'), 4000);
    expect(worker.of('POST /api/storage/measure')).toHaveLength(1);
  } finally { view.unmount(); }
});

it('stops a later measurement, and says why one gave no sizes', async () => {
  let now = page({ running: { files: 1200, bytes: GB } });
  const worker = workerRoutes({
    'GET /api/storage': () => now,
    'POST /api/storage/measure/cancel': () => { now = page({ failed: { code: 'crashed', message: 'said' }, unreadable: 2 }); return { cancelled: true }; },
  });
  const { view, sendText } = interactive(null);
  try {
    await sendText('/storage');
    await view.settle();
    expect(screen(view)).toMatch(/Stop measuring.*Measuring: 1,200 files, 1\.0 GB/);
    for (const key of [KEYS.up, KEYS.enter]) await view.type(key);
    await vi.waitFor(() => expect(screen(view)).toMatch(/Measure again.*Not measured: the process/), 4000);
    expect(worker.of('POST /api/storage/measure/cancel')).toHaveLength(1);
  } finally { view.unmount(); }
});

it('lists the conversations by size and deletes one after a question', async () => {
  const worker = workerRoutes({
    'GET /api/storage': () => page(),
    'GET /api/storage/conversations': { total: 2, next: null, rows: [
      { id: 's1', title: 'The large one', bytes: GB, archived: false }, { id: 's2', title: '', bytes: 2048, archived: true }] },
    'POST /api/sessions/delete': { deleted: true },
  });
  const { view, sendText } = interactive(null);
  try {
    await sendText('/storage');
    await view.settle();
    for (const key of [KEYS.down, KEYS.down, KEYS.enter]) await view.type(key);
    await view.settle();
    expect(screen(view)).toMatch(/1\.0 GB\s+The large one.*2\.0 KB\s+Untitled.*archived/);
    for (const key of [KEYS.enter, KEYS.enter]) await view.type(key);
    expect(screen(view)).toContain('Delete "The large one" with its messages and files (1.0 GB)?');
    for (const key of [KEYS.down, KEYS.enter]) await view.type(key);
    await view.settle();
    expect(worker.of('POST /api/sessions/delete')[0]?.body).toEqual({ session_id: 's1' });
    expect(output(view)).toContain('Deleted "The large one" (1.0 GB).');
  } finally { view.unmount(); }
});

it('lists the recorded tasks, sends one with the next message and deletes one', async () => {
  const one = { id: '0123456789ab', purpose: 'routine', started_at: Date.now() / 1000 - 7200, steps: 4, bytes: 2 * 1024 ** 2, recording: false, shown: 0, conversations: [] };
  const worker = workerRoutes({
    'GET /api/storage': () => page(),
    'GET /api/storage/recordings': { usable: true, bytes: 0, rows: [one, { ...one, id: 'ba9876543210', shown: 2, conversations: [{ id: 's1', title: 'Expenses' }] }] },
    'POST /api/storage/recordings/ba9876543210/delete': { freed: 2 * 1024 ** 2, left: false },
  });
  const { view, sendText, chats } = interactive(null);
  const open = async () => {
    await sendText('/storage');
    await view.settle();
    for (const key of [KEYS.down, KEYS.down, KEYS.down, KEYS.enter]) await view.type(key);
    await view.settle();
  };
  try {
    await open();
    expect(screen(view)).toMatch(/2 h ago\s+for a routine · 4 steps.*not used yet.*shown in "Expenses" and 1 more/);
    for (const key of [KEYS.down, KEYS.enter, KEYS.down, KEYS.enter]) await view.type(key);
    expect(screen(view)).toContain('Delete for good, although 2 conversations show it (2.0 MB)?');
    for (const key of [KEYS.down, KEYS.enter]) await view.type(key);
    await view.settle();
    expect(worker.of('POST /api/storage/recordings/ba9876543210/delete')).toHaveLength(1);
    expect(output(view)).toContain('The recording is deleted. Freed 2.0 MB.');
    for (const key of [KEYS.enter, KEYS.enter]) await view.type(key);
    await view.settle();
    expect(output(view)).toContain('The recording (4 steps) goes with your next message.');
    await sendText('Make a routine of it');
    await view.settle();
    expect(chats()[0]).toMatchObject({ text: 'Make a routine of it', recording: '0123456789ab' });
    expect(withoutSteps('Make it\n\n<recorded-demonstration id="a" steps="4" images="1">\nfor the model\n</recorded-demonstration>'))
      .toBe('Make it\n\n[Recorded demonstration · 4 steps]');
  } finally { view.unmount(); }
});

it('says above the input that the disk is almost full', async () => {
  workerRoutes({ 'GET /api/storage/disk': { free: 700 * 1024 ** 2, total: 100 * GB, level: 'low' } });
  const { view } = interactive(null);
  try {
    await view.settle();
    expect(screen(view)).toContain('The disk is almost full (700 MB free) · /storage shows what uses it');
  } finally { view.unmount(); }
  expect(lowDiskText({ free: 0, total: 1, level: 'full' })).toContain('no message can be sent');
  expect(lowDiskText({ free: 9 * GB, total: 1, level: 'ok' })).toBe('');
  expect(lowDiskText({})).toBe('');
});

it('names the kinds and what is lost in Chinese', async () => {
  setLanguage('zh');
  workerRoutes({ 'GET /api/storage': () => page() });
  const { view, sendText } = interactive(null);
  try {
    await sendText('/storage');
    await view.settle();
    expect(screen(view)).toContain('Caches（中）');
    for (const key of [KEYS.down, KEYS.enter]) await view.type(key);
    expect(screen(view)).toContain('Caches的损失。');
    expect(clearedText('缓存', { freed: GB, left: 1 })).toBe('缓存：已释放 1.0 GB。有 1 项正在使用，未清除。');
  } finally { view.unmount(); setLanguage('en'); }
});
