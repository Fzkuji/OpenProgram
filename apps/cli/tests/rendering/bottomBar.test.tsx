import { describe, it, expect } from 'vitest';
import React from 'react';
import { Stream } from 'stream';
import chalk from 'chalk';
import { render, renderWithUpdates } from '../renderToFrame.js';
import { renderSync } from '../../src/runtime/index';
import {
  applyStylesToWrappedText,
  buildCharToSegmentMap,
} from '../../src/runtime/ink/render-node-to-output.js';
import { BottomBar, contextMeter } from '../../src/components/BottomBar.js';
import { stringWidth } from '../../src/runtime/ink/stringWidth.js';

const stripAnsi = (s: string): string =>
  s.replace(/\x1b\[(\d*)C/g, (_m, n: string) => ' '.repeat(Number(n || '1'))).replace(/\x1b\[[0-9;?]*[A-Za-z]/g, '');

describe('BottomBar', () => {
  it('shows agent · model · session on the right', () => {
    const { lastFrame } = render(
      <BottomBar agent="main" model="gpt-5.4" conversationId="local_abc12345" />,
    );
    const out = stripAnsi(lastFrame() ?? '');
    expect(out).toContain('main');
    expect(out).toContain('gpt-5.4');
    expect(out).toContain('local_abc1234');
  });

  it('switches the left hint for busy and exit-pending', () => {
    // Idle hint is context-only; slash/file picker instructions live
    // beside those pickers, not in the persistent bottom bar.
    const idle = render(<BottomBar agent="main" />);
    expect(stripAnsi(idle.lastFrame() ?? '')).toContain('ctrl+r search context');

    const busy = render(<BottomBar agent="main" busy />);
    expect(stripAnsi(busy.lastFrame() ?? '')).toContain('esc to stop');

    const exiting = render(<BottomBar agent="main" exitPending />);
    expect(stripAnsi(exiting.lastFrame() ?? '')).toContain('press ctrl+c again to exit');
  });

  it('renders permission + thinking effort cycle indicators', () => {
    const ask = render(<BottomBar agent="main" permissionMode="ask" thinkingEffort="medium" />);
    expect(stripAnsi(ask.lastFrame() ?? '')).toContain('manual');
    const bypass = render(<BottomBar agent="main" permissionMode="bypass" thinkingEffort="high" />);
    expect(stripAnsi(bypass.lastFrame() ?? '')).toContain('bypass');
    expect(stripAnsi(bypass.lastFrame() ?? '')).toContain('high');

    for (const effort of ['max', 'ultra', 'persistent'] as const) {
      const view = render(<BottomBar agent="main" permissionMode="bypass" thinkingEffort={effort} />);
      expect(stripAnsi(view.lastFrame() ?? '')).toContain(`✦${effort}`);
    }
  });

  it('renders ⚡fast badge only when fastMode is enabled', () => {
    const on = render(<BottomBar agent="main" model="gpt-5.4" fastMode />);
    expect(stripAnsi(on.lastFrame() ?? '')).toContain('⚡fast');

    const off = render(<BottomBar agent="main" model="gpt-5.4" fastMode={false} />);
    expect(stripAnsi(off.lastFrame() ?? '')).not.toContain('⚡fast');
  });

  it('renders busy indicator on the right', () => {
    const { lastFrame } = render(<BottomBar agent="main" busy />);
    expect(stripAnsi(lastFrame() ?? '')).toContain('working');
  });

  it('renders token counts when provided', () => {
    const { lastFrame } = render(
      <BottomBar agent="main" tokens={{ input: 12500, output: 800 }} />,
    );
    const out = stripAnsi(lastFrame() ?? '');
    expect(out).toContain('12.5k');
    expect(out).toContain('800');
  });

  it('renders an inline context gauge on wide terminals and clamps meter cells', async () => {
    expect(contextMeter(0.5)).toBe('▰▰▰▱▱▱');
    expect(contextMeter(2)).toBe('▰▰▰▰▰▰');
    expect(contextMeter(-1)).toBe('▱▱▱▱▱▱');

    const view = renderWithUpdates(
      <BottomBar
        agent="main"
        model="gpt-5.4"
        tokens={{ input: 50_000, output: 1000 }}
        contextWindow={100_000}
      />,
    );
    try {
      await view.resize(130);
      const out = stripAnsi(view.lastFrame() ?? '');
      expect(out).toContain('▰▰▰▱▱▱ 50.0k/100.0k (50%)');
    } finally {
      view.unmount();
    }
  });

  it('truncates CJK agent names by cell width and shows exitPending on narrow terminals', () => {
    const renderAtWidth = (node: React.ReactElement, cols: number): string => {
      const frames: string[] = [];
      const stdout = new Stream.Writable({
        write(chunk, _enc, cb) {
          frames.push(String(chunk));
          cb();
        },
      }) as unknown as NodeJS.WriteStream;
      stdout.columns = cols;
      stdout.rows = 24;
      stdout.isTTY = true;
      const prevCols = process.stdout.columns;
      process.stdout.columns = cols;
      const inst = renderSync(node, {
        stdout,
        stdin: new Stream.Readable({ read() {} }) as unknown as NodeJS.ReadStream,
        exitOnCtrlC: false,
        patchConsole: false,
      });
      try {
        return frames.filter((f) => stripAnsi(f).trim()).at(-1) ?? '';
      } finally {
        inst.unmount();
        inst.cleanup();
        process.stdout.columns = prevCols;
      }
    };

    const narrowExit = stripAnsi(
      renderAtWidth(
        <BottomBar agent="超级无敌特别长的一个中文 Agent 名称" exitPending />,
        50,
      ),
    );
    expect(narrowExit).toContain('ctrl+c again to exit');
    expect(stringWidth(narrowExit.split('\n')[0] ?? '')).toBeLessThanOrEqual(50);

    const narrowAgent = stripAnsi(
      renderAtWidth(
        <BottomBar agent="超级无敌特别长的一个中文 Agent 名称" />,
        50,
      ),
    );
    expect(stringWidth(narrowAgent.split('\n')[0] ?? '')).toBeLessThanOrEqual(50);

    const exit34 = stripAnsi(
      renderAtWidth(<BottomBar agent="main" permissionMode="bypass" exitPending />, 34),
    );
    expect(exit34).toContain('ctrl+c again to exit');

    const compact40 = stripAnsi(
      renderAtWidth(<BottomBar agent="default-agent-name" permissionMode="bypass" />, 40),
    );
    expect(compact40).toContain('▸▸ bypass · ✦xhigh');
    expect(compact40).not.toMatch(/▸▸ bypass\s{2,}/);

    const offline54 = stripAnsi(
      renderAtWidth(
        <BottomBar agent="default-agent-name" model="gpt-5.4" connState="disconnected" permissionMode="bypass" />,
        54,
      ),
    );
    expect(offline54).toContain('○ offline');

    const busy140 = stripAnsi(
      renderAtWidth(
        <BottomBar
          agent="default-agent-name"
          model="claude-sonnet-4-6"
          conversationId="conv_1234567890"
          busy
          connState="disconnected"
          permissionMode="bypass"
          tokens={{ input: 45_000, output: 1200 }}
          contextWindow={100_000}
          cacheReadTotal={5000}
          cacheHitRate={0.5}
        />,
        140,
      ),
    );
    expect(busy140).toContain('esc to stop');
    expect(busy140).toContain('○ offline');

    const busyOffline34 = stripAnsi(
      renderAtWidth(
        <BottomBar agent="default-agent-name" busy connState="disconnected" permissionMode="bypass" thinkingEffort="xhigh" />,
        34,
      ),
    );
    expect(busyOffline34).toContain('▸▸ bypass · ✦xhigh');
    expect(busyOffline34).toContain('○ offline');

    const busyOffline40 = stripAnsi(
      renderAtWidth(
        <BottomBar agent="default-agent-name" busy connState="disconnected" permissionMode="bypass" thinkingEffort="xhigh" />,
        40,
      ),
    );
    expect(busyOffline40).toContain('▸▸ bypass · ✦xhigh');
    expect(busyOffline40).toContain('○ offline');

    const busyOffline80 = stripAnsi(
      renderAtWidth(
        <BottomBar agent="default-agent-name" busy connState="disconnected" permissionMode="bypass" thinkingEffort="xhigh" />,
        80,
      ),
    );
    expect(busyOffline80).toContain('esc stop');
    expect(busyOffline80).toContain('○ offline');
    expect(busyOffline80).toContain('working');

    const exitOffline80 = stripAnsi(
      renderAtWidth(
        <BottomBar agent="default-agent-name" exitPending connState="disconnected" permissionMode="bypass" thinkingEffort="xhigh" />,
        80,
      ),
    );
    expect(exitOffline80).toContain('ctrl+c again to exit');
    expect(exitOffline80).toContain('○ offline');
  });

  it('preserves segment colors across truncate-start truncation and middle truncation with existing ellipsis', () => {
    const prevLevel = chalk.level;
    chalk.level = 3;
    try {
      const segments = [
        { text: 'offline', styles: { color: '#f85149' } },
        { text: ' · ', styles: { color: '#484f58' } },
        { text: 'agent-name', styles: { color: '#8b949e' } },
      ];
      const orig = segments.map((s) => s.text).join('');
      const styled = applyStylesToWrappedText(
        '…agent-name',
        segments,
        buildCharToSegmentMap(segments),
        orig,
        false,
        'truncate-start',
      );
      expect(styled).not.toContain('248;81;73m');
      expect(styled).toContain('139;148;158m');

      const midSegs = [
        { text: 'left…prefix', styles: { color: '#f85149' } },
        { text: '-tail', styles: { color: '#56d364' } },
      ];
      const midOrig = midSegs.map((s) => s.text).join('');
      const midStyled = applyStylesToWrappedText(
        'left…-tail',
        midSegs,
        buildCharToSegmentMap(midSegs),
        midOrig,
        false,
        'truncate-middle',
      );
      expect(midStyled).toContain('86;211;100m');
    } finally {
      chalk.level = prevLevel;
    }
  });
});
