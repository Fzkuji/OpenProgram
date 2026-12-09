import { describe, it, expect } from 'vitest';
import React from 'react';
import { Stream } from 'stream';
import { renderSync } from '../../src/runtime/index';
import { render } from '../renderToFrame.js';
import { Welcome } from '../../src/components/Welcome.js';

const stripAnsi = (s: string): string =>
  s.replace(/\x1b\[(\d*)C/g, (_m, n: string) => ' '.repeat(Number(n || '1'))).replace(/\x1b\[[0-9;?]*[A-Za-z]/g, '');

describe('Welcome', () => {
  it('shows agent / model line and tile labels', () => {
    const { lastFrame } = render(
      <Welcome
        stats={{
          agent: { id: 'main', name: 'Main', model: 'gpt-5.4' },
          agents_count: 1,
          programs_count: 21,
          skills_count: 8,
          conversations_count: 5,
          top_programs: [
            { name: 'create', category: 'builtin' },
            { name: 'edit', category: 'builtin' },
          ],
          top_skills: [{ name: 'write' }],
        }}
      />,
    );
    const out = stripAnsi(lastFrame() ?? '');
    expect(out).toContain('OpenProgram');
    expect(out).toContain('Main');
    expect(out).toContain('gpt-5.4');
    expect(out).toContain('skills');
    expect(out).toContain('agents');
    expect(out).toContain('functions');
    expect(out).toContain('applications');
  });

  it('renders em-dashes for missing counts', () => {
    const { lastFrame } = render(<Welcome stats={{}} />);
    const out = stripAnsi(lastFrame() ?? '');
    expect(out).toContain('—');
  });

  it('never drops digits or wraps tile headers at 54 columns', () => {
    const frames: string[] = [];
    const stdout = new Stream.Writable({
      write(chunk, _enc, cb) {
        frames.push(String(chunk));
        cb();
      },
    }) as unknown as NodeJS.WriteStream;
    stdout.columns = 54;
    stdout.rows = 30;
    stdout.isTTY = true;
    const prevCols = process.stdout.columns;
    const prevRows = process.stdout.rows;
    process.stdout.columns = 54;
    process.stdout.rows = 30;
    const inst = renderSync(
      <Welcome
        stats={{
          agent: { id: 'main', name: 'Main', model: 'gpt-5.4' },
          agents_count: 5,
          programs_count: 12,
          skills_count: 8,
          conversations_count: 15,
        }}
      />,
      {
        stdout,
        stdin: new Stream.Readable({ read() {} }) as unknown as NodeJS.ReadStream,
        exitOnCtrlC: false,
        patchConsole: false,
      },
    );
    try {
      const out = stripAnsi(frames.filter((f) => stripAnsi(f).trim()).at(-1) ?? '');
      expect(out).toContain('15 sess');
      expect(out).toContain('5 agents');
      expect(out).not.toContain(' ions');
    } finally {
      inst.unmount();
      inst.cleanup();
      process.stdout.columns = prevCols;
      process.stdout.rows = prevRows;
    }
  });
});
