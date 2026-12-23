import chalk from 'chalk';
import React from 'react';
import { Stream } from 'stream';
import { describe, expect, it, vi } from 'vitest';
import { render, renderWithUpdates } from '../renderToFrame.js';
import { renderWithKeys } from '../keyHarness.js';
import { renderSync, Box, Text } from '../../src/runtime/index';
import instances from '../../src/runtime/ink/instances.js';
import { SettingsPanel } from '../../src/components/SettingsPanel.js';
import { QuestionPicker } from '../../src/screens/repl/pickers/question.js';
import { MultiAskPicker } from '../../src/screens/repl/pickers/multi-ask.js';
import { FormPicker } from '../../src/screens/repl/pickers/form.js';
import { LineInput } from '../../src/components/LineInput.js';
import { KeyRecorder } from '../../src/components/KeyRecorder.js';
import { Picker } from '../../src/components/Picker.js';
import { ChannelActivityFeed } from '../../src/components/ChannelActivityFeed.js';
import { ThemePicker } from '../../src/components/ThemePicker.js';
import { TranscriptViewport } from '../../src/components/TranscriptViewport.js';
import { BottomBar } from '../../src/components/BottomBar.js';
import { defaultBindings } from '../../src/keybindings/resolve.js';
import { MultiSelect } from '../../src/ui/MultiSelect.js';
import { ToastProvider, ToastHost, useToast } from '../../src/ui/ToastProvider.js';
import { stringWidth } from '../../src/runtime/ink/stringWidth.js';
import type { BackendClient } from '../../src/ws/client.js';

const stripAnsi = (s: string): string =>
  s
    .replace(/\x1b\[(\d*)C/g, (_m, n: string) => ' '.repeat(Number(n || '1')))
    .replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g, '')
    .replace(/\x1b\[[0-9;?>=]*[A-Za-z]/g, '');

const mockClient = {
  send: vi.fn(),
  getState: () => 'connected',
  on: () => () => {},
  onState: () => () => {},
} as unknown as BackendClient;

function renderInteractive(node: React.ReactElement, cols = 100, rows = 40): string {
  if (cols === 100 && rows === 40) {
    const view = renderWithKeys(node);
    try {
      return stripAnsi(view.frames.join('\n'));
    } finally {
      view.unmount();
    }
  }
  const frames: string[] = [];
  const stdout = new Stream.Writable({
    write(chunk, _enc, cb) {
      frames.push(String(chunk));
      cb();
    },
  }) as unknown as NodeJS.WriteStream;
  stdout.columns = cols;
  stdout.rows = rows;
  stdout.isTTY = true;
  const stdin = new Stream.Readable({ read() {} }) as unknown as NodeJS.ReadStream & {
    setRawMode: (on: boolean) => void;
    ref: () => void;
    unref: () => void;
  };
  stdin.isTTY = true;
  stdin.setRawMode = () => {};
  stdin.ref = () => {};
  stdin.unref = () => {};
  stdin.setEncoding('utf8');
  const prevCols = process.stdout.columns;
  const prevRows = process.stdout.rows;
  process.stdout.columns = cols;
  process.stdout.rows = rows;
  const inst = renderSync(node, { stdout, stdin, exitOnCtrlC: false, patchConsole: false });
  try {
    return stripAnsi(frames.filter((f) => stripAnsi(f).trim()).at(-1) ?? '');
  } finally {
    inst.unmount();
    inst.cleanup();
    process.stdout.columns = prevCols;
    process.stdout.rows = prevRows;
  }
}

describe('unified secondary panels', () => {
  it('renders SettingsPanel with group divider, toggle indicator, and help rule', () => {
    const out = renderInteractive(
      <SettingsPanel
        rows={[
          {
            key: 'ui.sound',
            group: 'General',
            label: 'Bell sound',
            widget: 'toggle',
            apply: 'live',
            value: true,
            help: 'Ring terminal bell on long turns.',
          },
        ]}
        actions={[{ label: 'Theme', command: '/theme' }]}
        onSet={vi.fn()}
        onClose={vi.fn()}
      />,
    );
    expect(out).toContain('── General');
    expect(out).toContain('● on');
    expect(out).toContain('Ring terminal bell on long turns.');
  });

  it('renders QuestionPicker approval with structured key/value args', () => {
    const out = renderInteractive(
      <QuestionPicker
        client={mockClient}
        decision={{
          id: 'd1',
          kind: 'approval',
          prompt: 'Run shell command?',
          tool: 'bash',
          args: { command: 'rm -rf /tmp/test', timeout: 30 },
          options: ['Approve', 'Deny'],
          multi: false,
          allow_custom: false,
        }}
        onResolve={vi.fn()}
      />,
    );
    expect(out).toContain('⚠ Approve tool');
    expect(out).toContain('tool: bash');
    expect(out).toContain('command: rm -rf /tmp/test');
    expect(out).toContain('Approve');
  });

  it('renders MultiAskPicker and FormPicker with unified English headers and dividers', () => {
    const multiOut = renderInteractive(
      <MultiAskPicker
        client={mockClient}
        decision={{
          id: 'm1',
          kind: 'ask_many',
          prompt: 'Project setup',
          options: [],
          multi: false,
          allow_custom: false,
          questions: [
            { prompt: 'Framework?', options: ['Next', 'Vite'], multi: false, allow_custom: true },
            { prompt: 'Tests?', options: ['Vitest'], multi: true, allow_custom: false },
          ],
        }}
        onResolve={vi.fn()}
      />,
    );
    expect(multiOut).toContain('Input needed');
    expect(multiOut).toContain('1/2');
    expect(multiOut).toContain('Framework?');

    const formOut = renderInteractive(
      <FormPicker
        client={mockClient}
        decision={{
          id: 'f1',
          kind: 'form',
          prompt: 'Configure endpoint',
          options: [],
          multi: false,
          allow_custom: false,
          schema: {
            host: { type: 'string', title: 'Host', default: 'localhost' },
            tls: { type: 'boolean', title: 'Enable TLS', default: true },
          },
        }}
        onResolve={vi.fn()}
      />,
    );
    expect(formOut).toContain('Fill in the form');
    expect(formOut).toContain('Host: localhost');
    expect(formOut).toContain('Enable TLS: [x]');
  });

  it('renders LineInput, ChannelActivityFeed, and ThemePicker live swatch cleanly', () => {
    const lineOut = renderInteractive(
      <LineInput label="Account ID" hint="Short name" onSubmit={vi.fn()} onCancel={vi.fn()} />,
    );
    expect(lineOut).toContain('Account ID');

    const feedOut = stripAnsi(
      render(
        <ChannelActivityFeed
          currentConvId="main"
          activities={{
            c2: {
              convId: 'c2',
              source: 'wechat',
              peerDisplay: 'Alice',
              userText: '你好',
              streamingText: '正在处理中',
              streaming: true,
              lastUpdate: Date.now(),
            },
          }}
        />,
      ).lastFrame() ?? '',
    );
    expect(feedOut).toContain('wechat:Alice');
    expect(feedOut).toContain('正在处理中');

    const themeOut = renderInteractive(
      <ThemePicker onDone={vi.fn()} onCancel={vi.fn()} />,
    );
    expect(themeOut).toContain('refactor parser');
    expect(themeOut).toContain('3 tests pass');
  });

  it('never overflows narrow 40-column Picker, MultiSelect, QuestionPicker, FormPicker, or MultiAskPicker', () => {
    const cases: React.ReactElement[] = [
      <Picker
        title="Overwrite an existing channel binding with a very long title"
        items={[
          { label: 'very-long-account-identifier-name', description: 'some unusually long description string', value: '1' },
        ]}
        onSelect={vi.fn()}
        onCancel={vi.fn()}
      />,
      <MultiSelect
        title="Configure many tools across the workspace"
        options={[
          { label: 'very-long-tool-option-name-for-narrow-box', description: 'long description text', value: 'a' },
        ]}
        onSubmit={vi.fn()}
      />,
      <QuestionPicker
        client={mockClient}
        decision={{
          id: 'dq',
          kind: 'approval',
          askedBy: 'research-subagent-with-very-long-name',
          prompt: 'Should we execute this long command in the sandbox environment right now?',
          detail: 'Additional explanation detail that should wrap cleanly inside 40 columns.',
          tool: 'very_long_tool_name_that_would_overflow',
          options: ['Approve a super long option label that must clip', 'Deny'],
          multi: false,
          allow_custom: true,
        }}
        onResolve={vi.fn()}
      />,
      <FormPicker
        client={mockClient}
        decision={{
          id: 'df',
          kind: 'form',
          prompt: 'Long form title that needs wrapping at 40 columns',
          options: [],
          multi: false,
          allow_custom: false,
          schema: {
            endpoint: {
              type: 'string',
              title: 'Very Long Endpoint URL Field Name',
              default: 'https://example.internal/very/long/path',
              description: 'Helpful field description that wraps cleanly.',
            },
          },
        }}
        onResolve={vi.fn()}
      />,
      <MultiAskPicker
        client={mockClient}
        decision={{
          id: 'dm',
          kind: 'ask_many',
          prompt: 'Multiple setup choices for the CLI panel',
          options: [],
          multi: false,
          allow_custom: true,
          questions: Array.from({ length: 6 }, (_, i) => ({
            prompt: `Question ${i + 1}: Choose option for narrow terminal layout`,
            options: [`Long option label number ${i + 1} that exceeds forty columns`],
            multi: false,
            allow_custom: true,
          })),
        }}
        onResolve={vi.fn()}
      />,
    ];

    for (const element of cases) {
      const plain = renderInteractive(element, 40, 24);
      for (const line of plain.split('\n')) {
        expect(stringWidth(line.trimEnd())).toBeLessThanOrEqual(40);
      }
    }
  });

  it('inherits subtle background inside RawAnsi cards, keeps LineInput single-line, and rounds ToastHost', async () => {
    const prevLevel = chalk.level;
    chalk.level = 3;
    try {
      const view = renderWithKeys(
        <QuestionPicker
          client={mockClient}
          decision={{
            id: 'dbg',
            kind: 'confirm',
            prompt: 'Confirm action',
            options: ['Yes', 'No'],
            multi: false,
            allow_custom: false,
          }}
          onResolve={vi.fn()}
        />,
      );
      try {
        const raw = view.lastFrame() ?? '';
        expect(stripAnsi(raw)).toContain('Confirm action');
        // ink-raw-ansi inherits dark surface.subtle (#1c2028 -> 28;32;40)
        expect(raw).toContain('48;2;28;32;40m');
      } finally {
        view.unmount();
      }

      const lineLong = renderInteractive(
        <LineInput
          label="Token"
          initial={'tok_' + 'x'.repeat(120)}
          onSubmit={vi.fn()}
          onCancel={vi.fn()}
        />,
      );
      expect(lineLong).toContain('…');

      const ToastHarness: React.FC = () => {
        const { show } = useToast();
        React.useEffect(() => {
          show('Saved', { variant: 'success', durationMs: 0 });
        }, [show]);
        return <ToastHost />;
      };
      const toastView = renderWithUpdates(<ToastProvider><ToastHarness /></ToastProvider>);
      try {
        await new Promise((r) => setTimeout(r, 30));
        const toastOut = stripAnsi(toastView.lastFrame() ?? '');
        expect(toastOut).toContain('╭');
        expect(toastOut).toContain('✓ Saved');
      } finally {
        toastView.unmount();
      }
    } finally {
      chalk.level = prevLevel;
    }
  });

  it('keeps bottom chrome panels uncrushed below tall TranscriptViewport in 80x20 AltScreen', () => {
    const tallTranscript = (
      <TranscriptViewport stickyBottom>
        {Array.from({ length: 40 }, (_, i) => (
          <Text key={i}>{`Transcript line ${i + 1}`}</Text>
        ))}
      </TranscriptViewport>
    );

    const panels: Array<{ node: React.ReactElement; expectText: string }> = [
      {
        node: <LineInput label="Bot Token" hint="Paste token" onSubmit={vi.fn()} onCancel={vi.fn()} />,
        expectText: 'Bot Token',
      },
      {
        node: (
          <SettingsPanel
            rows={[{ key: 'ui.sound', group: 'General', label: 'Bell', widget: 'toggle', apply: 'live', value: true }]}
            onSet={vi.fn()}
            onClose={vi.fn()}
          />
        ),
        expectText: 'Bell',
      },
      {
        node: <ThemePicker onDone={vi.fn()} onCancel={vi.fn()} />,
        expectText: 'dark-dim',
      },
      {
        node: (
          <KeyRecorder
            actionId="app.commandPalette"
            bindings={defaultBindings()}
            onDone={vi.fn()}
            onCancel={vi.fn()}
          />
        ),
        expectText: 'esc cancel',
      },
    ];

    for (const { node, expectText } of panels) {
      const out = renderInteractive(
        <Box flexDirection="column" width={80} height={20}>
          {tallTranscript}
          {node}
        </Box>,
        80,
        20,
      );
      expect(out).toContain(expectText);
    }
  });

  it('windows long QuestionPicker/MultiAskPicker lists, keeps FormPicker cursor visible, and keeps ThemePicker swatch intact at 34 cols', () => {
    const q18 = renderInteractive(
      <QuestionPicker
        client={mockClient}
        decision={{
          id: 'q18',
          kind: 'confirm',
          prompt: 'Pick one of many options',
          options: Array.from({ length: 18 }, (_, i) => `Option ${i + 1}`),
          multi: false,
          allow_custom: false,
        }}
        onResolve={vi.fn()}
      />,
      80,
      20,
    );
    expect(q18).toContain('↓ ');
    expect(q18).toContain('more');
    expect(q18.trimEnd().split('\n').length).toBeLessThanOrEqual(20);

    const m18 = renderInteractive(
      <MultiAskPicker
        client={mockClient}
        decision={{
          id: 'm18',
          kind: 'ask_many',
          prompt: 'Select steps',
          options: [],
          multi: false,
          allow_custom: false,
          questions: [
            {
              prompt: 'Which target?',
              options: Array.from({ length: 18 }, (_, i) => `Target ${i + 1}`),
              multi: false,
              allow_custom: false,
            },
          ],
        }}
        onResolve={vi.fn()}
      />,
      80,
      20,
    );
    expect(m18).toContain('↓ ');
    expect(m18).toContain('more');
    expect(m18.trimEnd().split('\n').length).toBeLessThanOrEqual(20);

    const formNarrow = renderInteractive(
      <FormPicker
        client={mockClient}
        decision={{
          id: 'f-tail',
          kind: 'form',
          prompt: 'Configure',
          options: [],
          multi: false,
          allow_custom: false,
          schema: {
            endpoint: {
              type: 'string',
              title: 'Endpoint URL',
              default: 'https://api.example.internal/v2/tail-marker-visible',
            },
          },
        }}
        onResolve={vi.fn()}
      />,
      40,
      24,
    );
    expect(formNarrow).toContain('marker-visible█');

    const swatchNarrow = renderInteractive(
      <ThemePicker onDone={vi.fn()} onCancel={vi.fn()} />,
      34,
      30,
    );
    expect(swatchNarrow).toContain('● Updated');
    expect(swatchNarrow).not.toContain('Updateparse.');
  });

  it('keeps BottomBar visible and panel bottom borders unclipped across constrained AltScreen viewports', () => {
    const tallTranscript = (
      <TranscriptViewport stickyBottom>
        {Array.from({ length: 30 }, (_, i) => (
          <Text key={i}>{`Transcript line ${i + 1}`}</Text>
        ))}
      </TranscriptViewport>
    );

    const expectFitsWithBar = (panel: React.ReactElement, cols: number, rows: number) => {
      const out = renderInteractive(
        <Box flexDirection="column" width={cols} height={rows}>
          {tallTranscript}
          {panel}
          <BottomBar agent="main" permissionMode="bypass" />
        </Box>,
        cols,
        rows,
      );
      expect(out).toContain('╰');
      expect(out).toContain('bypass');
    };

    expectFitsWithBar(<ThemePicker onDone={vi.fn()} onCancel={vi.fn()} />, 80, 20);
    expectFitsWithBar(<ThemePicker onDone={vi.fn()} onCancel={vi.fn()} />, 54, 24);
    expectFitsWithBar(<ThemePicker onDone={vi.fn()} onCancel={vi.fn()} />, 60, 24);

    expectFitsWithBar(
      <SettingsPanel
        rows={Array.from({ length: 18 }, (_, i) => ({
          key: `s.${i}`,
          group: i < 9 ? 'General' : 'Model',
          label: `Setting ${i + 1}`,
          widget: 'toggle' as const,
          apply: 'live' as const,
          value: true,
          help: 'Detailed help line shown at the bottom of settings.',
        }))}
        onSet={vi.fn()}
        onClose={vi.fn()}
      />,
      80,
      20,
    );

    expectFitsWithBar(
      <FormPicker
        client={mockClient}
        decision={{
          id: 'f-tall',
          kind: 'form',
          prompt: 'Please configure these multi-line deployment parameters carefully before launching',
          detail: 'Required values are validated prior to execution.',
          options: [],
          multi: false,
          allow_custom: false,
          schema: Object.fromEntries(
            Array.from({ length: 12 }, (_, i) => [
              `field_${i + 1}`,
              {
                type: 'string',
                title: `Field ${i + 1}`,
                default: 'value',
                description: i === 0 ? 'First field detailed description explaining expected format and constraints.' : undefined,
              },
            ]),
          ),
        }}
        onResolve={vi.fn()}
      />,
      80,
      20,
    );

    expectFitsWithBar(
      <MultiSelect
        title="Configure many tools"
        options={Array.from({ length: 18 }, (_, i) => ({ label: `Tool ${i + 1}`, value: `t${i + 1}` }))}
        onSubmit={vi.fn()}
      />,
      80,
      20,
    );

    expectFitsWithBar(
      <QuestionPicker
        client={mockClient}
        decision={{
          id: 'q-heavy',
          kind: 'approval',
          prompt: 'Approve executing deployment script?',
          detail: 'Runs database migrations and restarts worker nodes.',
          tool: 'bash',
          args: { a: '1', b: '2', c: '3', d: '4', e: '5' },
          options: Array.from({ length: 15 }, (_, i) => `Option ${i + 1}`),
          multi: false,
          allow_custom: true,
        }}
        onResolve={vi.fn()}
      />,
      80,
      20,
    );
  });

  it('keeps scrolled heavy-approval QuestionPicker and BottomBar intact across 80x20..23 and avoids double ellipsis in ChannelActivityFeed', async () => {
    for (const rows of [20, 21, 22, 23]) {
      const frames: string[] = [];
      const stdout = new Stream.Writable({
        write(chunk, _enc, cb) {
          frames.push(String(chunk));
          cb();
        },
      }) as unknown as NodeJS.WriteStream;
      stdout.columns = 80;
      stdout.rows = rows;
      stdout.isTTY = true;
      const stdin = new Stream.Readable({ read() {} }) as unknown as NodeJS.ReadStream & {
        setRawMode: (on: boolean) => void;
        ref: () => void;
        unref: () => void;
      };
      stdin.isTTY = true;
      stdin.setRawMode = () => {};
      stdin.ref = () => {};
      stdin.unref = () => {};
      stdin.setEncoding('utf8');
      const prevCols = process.stdout.columns;
      const prevRows = process.stdout.rows;
      process.stdout.columns = 80;
      process.stdout.rows = rows;
      const inst = renderSync(
        <Box flexDirection="column" width={80} height={rows}>
          <TranscriptViewport stickyBottom>
            {Array.from({ length: 30 }, (_, i) => (
              <Text key={i}>{`Line ${i + 1}`}</Text>
            ))}
          </TranscriptViewport>
          <QuestionPicker
            client={mockClient}
            decision={{
              id: `q-scroll-${rows}`,
              kind: 'approval',
              prompt: 'Approve executing this unusually long deployment migration script across all production worker clusters right now?',
              detail: 'This operation applies pending SQL migrations, restarts worker daemons, and rotates session keys carefully.',
              tool: 'bash',
              args: { a: '1', b: '2', c: '3', d: '4', e: '5' },
              options: Array.from({ length: 15 }, (_, i) => `Option ${i + 1}`),
              multi: false,
              allow_custom: true,
            }}
            onResolve={vi.fn()}
          />
          <BottomBar agent="main" permissionMode="bypass" />
        </Box>,
        { stdout, stdin, exitOnCtrlC: false, patchConsole: false },
      );
      try {
        for (let k = 0; k < 8; k++) {
          (stdin as unknown as Stream.Readable).push('\x1b[B');
        }
        await new Promise((r) => setTimeout(r, 40));
        // Every cell again: a frame holds only the cells that changed.
        instances.get(stdout)?.forceRedraw();
        const out = stripAnsi(frames.filter((f) => stripAnsi(f).trim()).at(-1) ?? '');
        expect(out).toContain('↑ ');
        expect(out).toContain('↓ ');
        expect(out).toContain('Option 8');
        expect(out).toContain('╰');
        expect(out).toContain('bypass');
      } finally {
        inst.unmount();
        inst.cleanup();
        process.stdout.columns = prevCols;
        process.stdout.rows = prevRows;
      }
    }

    const narrowFeed = renderInteractive(
      <ChannelActivityFeed
        currentConvId="main"
        activities={{
          c1: {
            convId: 'c1',
            source: 'wechat',
            peerDisplay: 'VeryLongPeerDisplayNameHere',
            userText: 'hi',
            streamingText: 'Very long streaming reply text coming from the channel worker',
            streaming: true,
            lastUpdate: Date.now(),
          },
        }}
      />,
      34,
      10,
    );
    expect(narrowFeed).not.toContain('……');
  });
});
