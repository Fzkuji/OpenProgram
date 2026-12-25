/** The interface in Chinese: the choice of the language, and the width of its characters in lists and tables. */
import { mkdtempSync, readFileSync, writeFileSync } from 'fs';
import { tmpdir } from 'os';
import { join } from 'path';
import React from 'react';
import stripAnsi from 'strip-ansi';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { dateText } from '../../../web/lib/i18n/format.ts';
import { handleDomainSlash } from '../../src/commands/domainCommands.js';
import { contextBreakdownText, handleSlash, type SlashContext } from '../../src/commands/handler.js';
import { SLASH_COMMANDS } from '../../src/commands/registry.js';
import { eventStateText } from '../../src/commands/eventTasks.js';
import { Picker } from '../../src/components/Picker.js';
import { SettingsPanel, type SettingRow } from '../../src/components/SettingsPanel.js';
import { language, languageSetting, setLanguage, systemLanguage, tr, useLanguage } from '../../src/i18n.js';
import { stringWidth } from '../../src/runtime/ink/stringWidth.js';
import { Text } from '../../src/runtime/index';
import { ThemeProvider } from '../../src/theme/ThemeProvider.js';
import { padCells } from '../../src/theme/paint.js';
import { loadThemeSetting, saveThemeSetting } from '../../src/theme/persistence.js';
import { renderWithKeys } from '../keyHarness.js';
import { renderWithUpdates } from '../renderToFrame.js';

let folder = '';
beforeEach(() => {
  folder = mkdtempSync(join(tmpdir(), 'op-language-'));
  vi.stubEnv('OPENPROGRAM_STATE_DIR', folder);
});
afterEach(() => {
  setLanguage('en');
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

const stored = () => JSON.parse(readFileSync(join(folder, 'cli-config.json'), 'utf8')) as Record<string, unknown>;
/** The Worker's settings route; what was sent to it. */
const settingsRoute = (answer: () => Response = () => Response.json({ applied: 'live' })) => {
  const sent: Array<{ body: unknown; language: string | null }> = [];
  vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://worker.invalid');
  vi.stubEnv('OPENPROGRAM_BACKEND_TOKEN', 'token');
  vi.stubGlobal('fetch', vi.fn(async (_url: string, init: RequestInit) => {
    sent.push({ body: JSON.parse(String(init.body)), language: new Headers(init.headers).get('Accept-Language') });
    return answer();
  }));
  return sent;
};
const context = (): SlashContext & { pushSystem: ReturnType<typeof vi.fn>; openPicker: ReturnType<typeof vi.fn> } => ({
  client: { send: vi.fn() } as never, pushSystem: vi.fn(), openPicker: vi.fn(),
} as never);
const plain = (frame: string) => stripAnsi(frame.replace(/\x1b\[(\d*)C/g, (_, n: string) => ' '.repeat(Number(n || '1'))));
/** The whole screen as it is now: a frame holds only the cells that changed. */
const screen = async (view: ReturnType<typeof renderWithKeys>) => {
  view.frames.length = 0;
  view.repaint();
  await view.settle();
  return plain(view.frames.join(''));
};
/** The terminal cell at which `text` begins in its line. */
const cellOf = (frame: string, text: string) => {
  const line = frame.split('\n').find((row) => row.includes(text));
  return line === undefined ? -1 : stringWidth(line.slice(0, line.indexOf(text)));
};

describe('the language of the terminal interface', () => {
  it('follows the computer until one is chosen', () => {
    expect(systemLanguage({ LC_ALL: 'zh_CN.UTF-8', LANG: 'en_US.UTF-8' })).toBe('zh');
    expect(systemLanguage({ LANG: 'zh_TW' })).toBe('zh');
    expect(systemLanguage({ LANG: 'de_DE.UTF-8' })).toBe('en');
    vi.spyOn(Intl.DateTimeFormat.prototype, 'resolvedOptions').mockReturnValue({ locale: 'zh-Hans-CN' } as never);
    expect(systemLanguage({})).toBe('zh');
    expect(systemLanguage({ LANG: 'C.UTF-8' })).toBe('zh');
    vi.restoreAllMocks();
  });

  it('changes at once with /language, is saved as the setting and leaves the theme alone', async () => {
    saveThemeSetting('light');
    writeFileSync(join(folder, 'cli-config.json'), '{"theme":"light","language":"en"}');
    const sent = settingsRoute();
    const ctx = context();
    expect(handleSlash('/language zh', ctx)).toBe(true);
    expect(language()).toBe('zh');
    expect(ctx.pushSystem).toHaveBeenLastCalledWith('终端界面和命令行的语言：中文。');
    await vi.waitFor(() => expect(stored(), 'the setting has the place of what an earlier version kept').toEqual({ theme: 'light' }));
    expect(sent).toEqual([{ body: { key: 'interface.language', value: 'zh' }, language: 'zh' }]);
    expect(loadThemeSetting()).toBe('light');
    handleSlash('/language klingon', ctx);
    expect(ctx.pushSystem.mock.lastCall![0]).toContain('未知语言“klingon”');
    expect(language()).toBe('zh');
    handleSlash('/language auto', ctx);
    expect(languageSetting()).toBe('auto');
    await vi.waitFor(() => expect(sent.at(-1)!.body).toEqual({ key: 'interface.language', value: 'auto' }));
    handleSlash('/language', ctx);
    expect(ctx.openPicker).toHaveBeenLastCalledWith('language');
  });

  it('holds until the end when it cannot be saved, and says so', async () => {
    settingsRoute(() => Response.json({ error: 'the disk is full' }, { status: 400 }));
    const ctx = context();
    handleSlash('/language zh', ctx);
    await vi.waitFor(() => expect(ctx.pushSystem).toHaveBeenLastCalledWith('未能保存，只在关闭此界面之前有效：the disk is full'));
    expect(language()).toBe('zh');
  });

  it('is read from the setting, else from what an earlier version kept, unless it is given for this start', async () => {
    const said = async () => {
      vi.resetModules();
      return (await import('../../src/i18n.js')).tr('Yes', '是');
    };
    vi.stubEnv('LC_ALL', 'en_US.UTF-8');
    vi.stubEnv('OPENPROGRAM_LANGUAGE', '');
    writeFileSync(join(folder, 'cli-config.json'), '{"language":"zh"}');
    expect(await said()).toBe('是');
    writeFileSync(join(folder, 'config.json'), '{"interface":{"language":"auto"}}');
    expect(await said()).toBe('Yes');
    writeFileSync(join(folder, 'config.json'), '{"interface":{"language":"zh"}}');
    expect(await said()).toBe('是');
    vi.stubEnv('OPENPROGRAM_LANG', 'en');
    expect(await said()).toBe('Yes');
  });

  it('follows the setting that another window changed, but not in a start with its own language', async () => {
    const opened = async () => {
      vi.resetModules();
      return import('../../src/i18n.js');
    };
    vi.stubEnv('LC_ALL', 'en_US.UTF-8');
    vi.stubEnv('OPENPROGRAM_LANGUAGE', '');
    const free = await opened();
    free.followLanguage('zh');
    expect(free.language()).toBe('zh');
    free.followLanguage('auto');
    expect(free.languageSetting()).toBe('auto');
    vi.stubEnv('OPENPROGRAM_LANG', 'en');
    const fixed = await opened();
    fixed.followLanguage('zh');
    expect(fixed.language()).toBe('en');
    fixed.setLanguage('zh');
    fixed.followLanguage('en');
    expect(fixed.language(), 'chosen here, so the setting counts from then on').toBe('en');
  });

  it('draws what is on the screen again', async () => {
    const Shown = () => { useLanguage(); return <Text>{tr('Stopped', '已停止')}</Text>; };
    const view = renderWithUpdates(<Shown />);
    expect(plain(view.lastFrame()!)).toContain('Stopped');
    setLanguage('zh');
    await vi.waitFor(() => { view.repaint(); expect(plain(view.lastFrame()!)).toContain('已停止'); });
    view.unmount();
  });

  it('names every command in both languages', () => {
    const english = SLASH_COMMANDS.map((command) => command.description);
    setLanguage('zh');
    SLASH_COMMANDS.forEach((command, at) => {
      expect(command.description, command.name).toMatch(/\p{Script=Han}/u);
      expect(command.description).not.toBe(english[at]);
    });
  });
});

describe('Chinese characters take two cells', () => {
  it('in the columns of a table', async () => {
    setLanguage('zh');
    expect(stringWidth(padCells('会话', 8))).toBe(8);
    expect(padCells('longer than it', 4)).toBe('longer than it');
    vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://worker.invalid');
    vi.stubGlobal('fetch', vi.fn(async () => Response.json([
      { id: 'a', enabled: true, type: 'event', title: '整理附件', event: { kind: 'mail', from: 'anna' } },
      { id: 'b', enabled: false, type: 'recurring', cron: '0 9 * * *', title: 'Morning' },
    ])));
    const said: string[] = [];
    handleDomainSlash('/scheduler', { client: {} as never, pushSystem: (text) => { said.push(text); }, openPicker: vi.fn(), submitGoal: vi.fn() });
    await vi.waitFor(() => expect(said).toHaveLength(1));
    expect(said[0]).toContain('收到新邮件时 · anna');
    expect(cellOf(said[0]!, '整理附件')).toBe(cellOf(said[0]!, 'Morning'));
    const context = contextBreakdownText({ window: 1000, total_used: 300, memory: 100, messages: 200 } as never);
    const ends = context.split('\n').filter((line) => /^ {2}\p{Script=Han}/u.test(line)).map((line) => cellOf(line, '%'));
    expect(ends.length).toBeGreaterThan(1);
    expect(new Set(ends).size).toBe(1);
  });

  it('in a list, whose descriptions begin in one column', async () => {
    setLanguage('zh');
    const view = renderWithKeys(<ThemeProvider><Picker title="标题" onSelect={() => {}} onCancel={() => {}}
      items={[{ label: '会话记录', description: 'one', value: 1 }, { label: 'abc', description: 'two', value: 2 }]} /></ThemeProvider>);
    const frame = await screen(view);
    expect(cellOf(frame, 'one')).toBeGreaterThan(8);
    expect(cellOf(frame, 'one')).toBe(cellOf(frame, 'two'));
    expect(frame).toContain('输入以筛选');
    // An input method enters several characters at once.
    await view.type('记录');
    expect(await screen(view)).toContain('筛选： 记录 · 1/1');
    view.unmount();
  });

  it('in the settings, which show and find the words of the Worker in Chinese', async () => {
    setLanguage('zh');
    const row = (change: Partial<SettingRow>): SettingRow => ({
      key: 'a', group: 'Memory', group_zh: '记忆', label: 'Automatic writing', label_zh: '自动写入', help: 'Help.', help_zh: '说明。', widget: 'toggle', apply: 'live', value: true, ...change,
    });
    const rows = [row({}), row({ key: 'b', label: 'Recall depth', label_zh: '检索条数', widget: 'number', value: 7 }),
      row({ key: 'c', group: 'Elsewhere', group_zh: undefined, label: 'Untranslated', label_zh: undefined, widget: 'text', value: 'x' })];
    const view = renderWithKeys(<ThemeProvider><SettingsPanel rows={rows} onSet={() => {}} onClose={() => {}} /></ThemeProvider>);
    const frame = await screen(view);
    for (const text of ['── 记忆', '自动写入', '说明。', 'Untranslated', 'Elsewhere']) expect(frame).toContain(text);
    expect(cellOf(frame, '● 开')).toBe(cellOf(frame, '7'));
    await view.type('检索');
    const found = await screen(view);
    view.unmount();
    expect(found).toContain('检索条数');
    expect(found).not.toContain('自动写入');
  });
});

it('/scheduler events tells what started a task, in the language of the interface', async () => {
  const now = new Date(2026, 5, 1, 12, 0).getTime();
  const at = now / 1000;
  const state = {
    checked_at: at - 60, next_check: at + 240, error: null, waiting: 2, held_until: null, runs_last_hour: 1, most_runs: 12,
    activity: [
      { at: at - 60, what: 'started' as const, en: '', zh: '', count: 1, titles: ['Rent\u202e'] },
      { at: at - 90000, what: 'passed' as const, en: 'the sender is another', zh: '发件人不符', count: 1, title: 'Offer' },
    ],
  };
  const time = (seconds: number) => dateText(tr, seconds, 'time');
  expect(eventStateText('t1', state, now).split('\n')).toEqual([
    `Scheduled task t1: checked ${time(at - 60)} · next ${time(at + 240)} · 1 of 12 runs this hour · 2 waiting`,
    `  ${time(at - 60)}  Started a run — Rent`, `  ${dateText(tr, at - 90000, 'dayTime')}  Started nothing — Offer — the sender is another`,
  ]);
  setLanguage('zh');
  expect(eventStateText('t1', state, now)).toContain('5月31日 11:00  未启动运行 — Offer — 发件人不符');

  vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://worker.invalid');
  const fetch = vi.fn(async (_url: string, _init: RequestInit) => Response.json(state));
  vi.stubGlobal('fetch', fetch);
  const said: string[] = [];
  const run = (line: string) => handleDomainSlash(line, { client: {} as never, pushSystem: (text) => { said.push(text); }, openPicker: vi.fn(), submitGoal: vi.fn() });
  run('/scheduler check');
  expect(said).toEqual(['用法：/scheduler events|check|run <id>']);
  expect(fetch).not.toHaveBeenCalled();
  // A check may take longer than `fetch` waits, so it goes the long way; the list does not.
  run('/scheduler events t1');
  await vi.waitFor(() => expect(said).toHaveLength(2));
  expect(fetch.mock.calls[0]![0]).toBe('http://worker.invalid/api/scheduler/tasks/t1/events');
  fetch.mockResolvedValueOnce(Response.json({ error: { message: 'not found', message_zh: '未找到' } }, { status: 404 }));
  run('/scheduler events gone');
  await vi.waitFor(() => expect(said).toHaveLength(3));
  expect(said[2]).toBe('/scheduler events 失败：未找到');
});
