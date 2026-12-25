import React, { useContext } from 'react';
import { Box, Text, useTerminalSize } from '../runtime/index';
import { useColors } from '../theme/ThemeProvider.js';
import { useKeybindings } from '../keybindings/KeybindingsContext.js';
import { wrapAnsi } from '../runtime/ink/wrapAnsi.js';
import {
  renderMarkdown,
  renderStreamingMarkdown,
  splitStreamingMarkdown,
} from '../utils/markdown.js';
import { useSimpleView } from '../utils/interfaceView.js';
import type { CallReason, CallState } from '../../../web/lib/chat/transcript/model/wire-types.generated.ts';
import { plainSteps } from './tools/plainSteps.js';
import { ToolExpansionContext, ToolRow } from './tools/ToolRow.js';
import { DiffRowView } from './tools/DiffRowView.js';
import { patchRows, type DiffRow, type LineDiff } from './tools/diff.js';
import {
  exploreGroupSummary,
  formatDuration,
  isReadOnlyTool,
  toolKind,
} from './tools/toolView.js';
import { tr } from '../i18n.js';

export type Role = 'user' | 'assistant' | 'system';

export interface ToolCall {
  id: string;
  tool: string;
  input?: string;
  result?: string;
  /** How it stands, in the words of call-state.ts. */
  state: CallState;
  reason?: CallReason;
  note?: string;
  /** The provider's call id; a result is matched to its call by it. */
  callId?: string;
  /** Wall clock at the call's start and its result. */
  startedAt?: number;
  endedAt?: number;
  /** Whole output length when `result` is a preview of it. */
  totalLines?: number;
  /** File line an edit's first line sits on, when the file could be read. */
  startLine?: number;
  /** The task's steps after this call (the `todos_update` frame). */
  board?: TodoItem[];
  /** The task the steps belong to. */
  boardTitle?: string;
}

export interface TodoItem {
  subject: string;
  /** pending | in_progress | completed | dropped */
  status: string;
}

/** A piece of an assistant turn — text, thinking/reasoning, or a tool call. */
export type TurnBlock =
  | { kind: 'text'; text: string }
  | { kind: 'thinking'; text: string; startedAt?: number; endedAt?: number }
  | { kind: 'tool'; call: ToolCall };

export interface Turn {
  id: string;
  /** Server canonical execution id. Distinct from the local row `id`. */
  executionId?: string;
  role: Role;
  text: string;
  /**
   * Ordered sequence of text, thinking, and tool blocks, matching the
   * order they arrived from the model. Optional for back-compat with
   * simple user / system rows that only carry plain text.
   */
  blocks?: TurnBlock[];
  /** Legacy: flat list of tools (rendered after text). Used only when
   * `blocks` is not provided. */
  tools?: ToolCall[];
  tag?: string;
  /** While streaming, render via monotonic splitStreamingMarkdown. */
  streaming?: boolean;
  /** One muted line under a finished reply: which model answered, and why. */
  footnote?: string;
  /** Why the reply failed, in one sentence, and the raw text of the failure. */
  failure?: { said: string; detail?: string };
}

const UserRow: React.FC<{ turn: Turn }> = ({ turn }) => {
  const colors = useColors();
  const lines = turn.text.split('\n');
  return (
    <Box
      marginBottom={1}
      flexDirection="column"
      backgroundColor={colors.user.bg}
      borderStyle="single"
      borderLeft
      borderTop={false}
      borderRight={false}
      borderBottom={false}
      borderLeftColor={colors.user.glyph}
      paddingX={1}
    >
      {lines.map((line, i) => (
        <Box key={i}>
          <Box flexShrink={0}>
            <Text backgroundColor={colors.user.bg} color={colors.user.glyph} bold>
              {i === 0 ? '> ' : '  '}
            </Text>
          </Box>
          <Box flexShrink={1}>
            <Text backgroundColor={colors.user.bg} color={colors.user.fg}>
              {line || ' '}
            </Text>
          </Box>
        </Box>
      ))}
    </Box>
  );
};

const ThinkingBlock: React.FC<{
  text: string;
  startedAt?: number;
  endedAt?: number;
  streaming?: boolean;
}> = ({ text, startedAt, endedAt, streaming }) => {
  const colors = useColors();
  const { columns } = useTerminalSize();
  const expanded = useContext(ToolExpansionContext);
  const { label } = useKeybindings();
  const expandKey = label('app.toolsExpand');
  const duration =
    startedAt !== undefined && endedAt !== undefined && endedAt >= startedAt
      ? formatDuration(endedAt - startedAt)
      : undefined;
  const headerMeta = duration ? ` (${duration})` : '';

  if (!expanded) {
    const trimmed = text.trim();
    const tailLine = trimmed ? trimmed.split('\n').filter((l) => l.trim()).at(-1) ?? '' : '';
    const suffix = streaming && tailLine
      ? ` — ${tailLine}`
      : expandKey
        ? tr(` (${expandKey} to expand)`, ` （按 ${expandKey} 展开）`)
        : '';
    return (
      <Box paddingLeft={2} flexShrink={1}>
        <Text color={colors.thinking.glyph} italic wrap="truncate-end">
          {`∴ ${tr('Thinking', '思考')}${headerMeta}${suffix}`}
        </Text>
      </Box>
    );
  }

  const wrapW = Math.max(16, columns - 6);
  const wrappedLines = wrapAnsi(text.trim() || '…', wrapW, { hard: true, trim: false }).split('\n');
  return (
    <Box flexDirection="column" paddingLeft={2}>
      <Text color={colors.thinking.glyph} italic>
        {`∴ ${tr('Thinking', '思考')}${headerMeta}`}
      </Text>
      {wrappedLines.map((line, idx) => (
        <Box key={idx}>
          <Box flexShrink={0}>
            <Text color={colors.thinking.bar}>{'│ '}</Text>
          </Box>
          <Box flexShrink={1}>
            <Text color={colors.thinking.text} italic>
              {line || ' '}
            </Text>
          </Box>
        </Box>
      ))}
    </Box>
  );
};

const TextSegment: React.FC<{ text: string; streaming?: boolean; showGlyph: boolean }>
  = ({ text, streaming, showGlyph }) => {
  const colors = useColors();
  const { columns } = useTerminalSize();
  const contentWidth = Math.max(8, columns - 4);

  const { stable, tail } = React.useMemo(
    () => (streaming ? splitStreamingMarkdown(text) : { stable: '', tail: '' }),
    [streaming, text],
  );
  const stableRendered = React.useMemo(
    () => (streaming && stable ? renderStreamingMarkdown(stable, { width: contentWidth, colors }) : ''),
    [streaming, stable, contentWidth, colors],
  );
  const rendered = React.useMemo(() => {
    if (!streaming) return renderMarkdown(text, { width: contentWidth, colors });
    const tailRendered = tail ? renderStreamingMarkdown(tail, { width: contentWidth, colors }) : '';
    if (stableRendered && tailRendered) return `${stableRendered}\n\n${tailRendered}`;
    return stableRendered || tailRendered;
  }, [streaming, text, tail, stableRendered, contentWidth, colors]);

  const lines = rendered.split('\n');
  return (
    <Box paddingX={1} flexDirection="column">
      {lines.map((line, i) => {
        const isFirstLine = i === 0;
        return (
          <Box key={i}>
            <Box flexShrink={0}>
              {isFirstLine && showGlyph ? (
                <Text color={colors.assistant.glyph}>● </Text>
              ) : (
                <Text>  </Text>
              )}
            </Box>
            <Box flexShrink={1}>
              <Text>{line || ' '}</Text>
            </Box>
          </Box>
        );
      })}
    </Box>
  );
};

export type DisplayBlock = TurnBlock | { kind: 'explore_group'; calls: ToolCall[] } | { kind: 'plain_steps'; calls: ToolCall[] };

/** The simple view: every run of tool calls is one sentence. The task list
 *  keeps its own block, which already says in words what is done and to do. */
export function groupPlainSteps(blocks: TurnBlock[]): DisplayBlock[] {
  const out: DisplayBlock[] = [];
  for (const block of blocks) {
    if (block.kind !== 'tool' || toolKind(block.call.tool) === 'todo') { out.push(block); continue; }
    const last = out[out.length - 1];
    if (last?.kind === 'plain_steps') last.calls.push(block.call);
    else out.push({ kind: 'plain_steps', calls: [block.call] });
  }
  return out;
}

const PlainSteps: React.FC<{ calls: ToolCall[] }> = ({ calls }) => {
  const colors = useColors();
  const { label } = useKeybindings();
  const { sentence, failed, running } = plainSteps(calls);
  const expandKey = label('app.toolsExpand');
  return (
    <Box paddingLeft={2}>
      <Box flexShrink={0}>
        <Text color={running ? colors.tool.running : colors.tool.done}>● </Text>
      </Box>
      <Box flexShrink={1}>
        <Text color={colors.text} wrap="truncate-end">
          {sentence}
          {failed ? <Text color={colors.muted}>{` · ${failed === 1 ? tr('1 step did not work', '1 个步骤未成功') : tr(`${failed} steps did not work`, `${failed} 个步骤未成功`)}`}</Text> : null}
          {expandKey ? <Text color={colors.muted}>{tr(` (${expandKey} for details)`, ` （按 ${expandKey} 查看详情）`)}</Text> : null}
        </Text>
      </Box>
    </Box>
  );
};

/** Collapse runs of 2+ completed read/search/list tool calls into one summary row when not expanded. */
export function groupAssistantBlocks(blocks: TurnBlock[], expanded: boolean): DisplayBlock[] {
  if (expanded) return blocks;
  const out: DisplayBlock[] = [];
  let i = 0;
  while (i < blocks.length) {
    const cur = blocks[i]!;
    if (cur.kind === 'tool' && cur.call.state === 'done' && isReadOnlyTool(cur.call.tool)) {
      const run: ToolCall[] = [cur.call];
      let j = i + 1;
      while (j < blocks.length) {
        const next = blocks[j]!;
        if (next.kind === 'tool' && next.call.state === 'done' && isReadOnlyTool(next.call.tool)) {
          run.push(next.call);
          j++;
        } else {
          break;
        }
      }
      if (run.length >= 2) {
        out.push({ kind: 'explore_group', calls: run });
      } else {
        out.push(cur);
      }
      i = j;
    } else {
      out.push(cur);
      i++;
    }
  }
  return out;
}

const AssistantRow: React.FC<{ turn: Turn }> = ({ turn }) => {
  const colors = useColors();
  const expanded = useContext(ToolExpansionContext);
  const { label } = useKeybindings();
  const expandKey = label('app.toolsExpand');
  const rawBlocks: TurnBlock[] =
    turn.blocks && turn.blocks.length > 0
      ? turn.blocks
      : [
          ...(turn.text ? [{ kind: 'text' as const, text: turn.text }] : []),
          ...((turn.tools ?? []).map((t) => ({ kind: 'tool' as const, call: t }))),
        ];

  // The key that opens tool output shows the details in the simple view too.
  const simple = useSimpleView() && !expanded;
  const displayBlocks = simple ? groupPlainSteps(rawBlocks) : groupAssistantBlocks(rawBlocks, expanded);
  const firstTextIndex = displayBlocks.findIndex((b) => b.kind === 'text');

  return (
    <Box marginBottom={1} flexDirection="column">
      {displayBlocks.map((block, i) => {
        if (block.kind === 'plain_steps') return <PlainSteps key={`steps-${i}`} calls={block.calls} />;
        if (block.kind === 'explore_group') {
          return (
            <Box key={`explore-${i}`} paddingLeft={2}>
              <Box flexShrink={0}>
                <Text color={colors.tool.done}>● </Text>
              </Box>
              <Box flexShrink={1}>
                <Text color={colors.text} bold wrap="truncate-end">
                  {exploreGroupSummary(block.calls)}
                </Text>
              </Box>
              {expandKey ? (
                <Box flexShrink={0}>
                  <Text color={colors.muted}>{tr(` (${expandKey} to expand)`, ` （按 ${expandKey} 展开）`)}</Text>
                </Box>
              ) : null}
            </Box>
          );
        }
        if (block.kind === 'tool') {
          return <ToolRow key={`tool-${block.call.id}`} call={block.call} />;
        }
        if (block.kind === 'thinking') {
          return (
            <ThinkingBlock
              key={`thinking-${i}`}
              text={block.text}
              startedAt={block.startedAt}
              endedAt={block.endedAt}
              streaming={turn.streaming}
            />
          );
        }
        return (
          <TextSegment
            key={`text-${i}`}
            text={block.text}
            streaming={turn.streaming}
            showGlyph={i === firstTextIndex}
          />
        );
      })}
      {turn.failure ? (
        <Box paddingLeft={2} flexDirection="column">
          <Text color={colors.error}>{`${tr('error:', '错误：')} ${turn.failure.said}`}</Text>
          {turn.failure.detail && !simple ? <Text color={colors.muted}>{turn.failure.detail}</Text> : null}
        </Box>
      ) : null}
      {turn.footnote && !simple ? (
        <Box paddingLeft={2}>
          <Text color={colors.muted}>{turn.footnote}</Text>
        </Box>
      ) : null}
    </Box>
  );
};

const DIFF_COLLAPSE_ROWS = 30;

export function parseGitDiffFiles(raw: string): {
  files: Array<{ file: string; diff: LineDiff }>;
  tailNote?: string;
} {
  const lines = raw.split('\n');
  let tailNote: string | undefined;
  if (lines.length > 0 && /^… \(\+\d+ more lines\)$/.test(lines[lines.length - 1]!.trim())) {
    tailNote = lines.pop()!.trim();
  }
  const files: Array<{ file: string; diff: LineDiff }> = [];
  let currentFile: string | null = null;
  let buf: string[] = [];

  const flush = () => {
    if (currentFile === null) return;
    files.push({ file: currentFile, diff: patchRows(buf.join('\n')) });
    buf = [];
  };

  for (const line of lines) {
    const m = /^diff --git a\/.+? b\/(.+)$/.exec(line);
    if (m) {
      flush();
      currentFile = m[1]!;
      continue;
    }
    if (currentFile !== null) {
      buf.push(line);
    }
  }
  flush();
  return { files, tailNote };
}

const DiffSystemBlock: React.FC<{ text: string }> = ({ text }) => {
  const colors = useColors();
  const expanded = useContext(ToolExpansionContext);
  const { label } = useKeybindings();
  const expandKey = label('app.toolsExpand');
  const { files, tailNote } = React.useMemo(() => parseGitDiffFiles(text), [text]);

  if (files.length === 0) {
    return (
      <Box
        marginBottom={1}
        paddingX={1}
        flexDirection="column"
        borderStyle="single"
        borderLeft
        borderTop={false}
        borderRight={false}
        borderBottom={false}
        borderLeftColor={colors.border}
      >
        {text.split('\n').map((l, i) => (
          <Text key={i} color={colors.muted}>{l || ' '}</Text>
        ))}
      </Box>
    );
  }

  const allNums = files.flatMap((f) =>
    f.diff.rows.flatMap((r) => (r.kind === 'gap' ? [] : [r.oldNo ?? 0, r.newNo ?? 0])),
  );
  const rawW = Math.max(0, ...allNums.map((n) => (n ? String(n).length : 0)));
  const numberWidth = rawW > 0 ? Math.max(3, rawW) : 0;
  const totalRows = files.reduce((sum, f) => sum + f.diff.rows.length, 0);

  let budget = expanded ? Infinity : DIFF_COLLAPSE_ROWS;
  const shownFiles: Array<{ file: string; added: number; removed: number; rows: DiffRow[] }> = [];
  let shownCount = 0;

  for (const f of files) {
    if (budget <= 0) break;
    const take = f.diff.rows.slice(0, budget);
    shownFiles.push({
      file: f.file,
      added: f.diff.added,
      removed: f.diff.removed,
      rows: take,
    });
    budget -= take.length;
    shownCount += take.length;
  }

  const hidden = totalRows - shownCount;

  return (
    <Box
      marginBottom={1}
      paddingX={1}
      flexDirection="column"
      borderStyle="single"
      borderLeft
      borderTop={false}
      borderRight={false}
      borderBottom={false}
      borderLeftColor={colors.border}
    >
      {shownFiles.map((f, fi) => (
        <Box key={f.file} flexDirection="column" marginTop={fi > 0 ? 1 : 0}>
          <Box>
            <Box flexShrink={0}>
              <Text color={colors.tool.done}>● </Text>
            </Box>
            <Box flexShrink={1}>
              <Text color={colors.text} bold wrap="truncate-end">{f.file}</Text>
            </Box>
            <Box flexShrink={0}>
              <Text color={colors.diff.addedFg}>{` +${f.added}`}</Text>
              <Text color={colors.diff.removedFg}>{` -${f.removed}`}</Text>
            </Box>
          </Box>
          {f.rows.map((row, ri) => (
            <DiffRowView key={ri} row={row} numberWidth={numberWidth} />
          ))}
        </Box>
      ))}
      {hidden > 0 ? (
        <Text color={colors.muted}>
          {tr(`… +${hidden} line${hidden === 1 ? '' : 's'}${expandKey ? tr(` (${expandKey} to expand)`, ` （按 ${expandKey} 展开）`) : ''}`, `… 另有 ${hidden} 行${expandKey ? tr(` (${expandKey} to expand)`, ` （按 ${expandKey} 展开）`) : ''}`)}
        </Text>
      ) : null}
      {tailNote ? <Text color={colors.muted}>{tailNote}</Text> : null}
    </Box>
  );
};

const SystemRow: React.FC<{ turn: Turn }> = ({ turn }) => {
  const colors = useColors();
  if (turn.tag === 'diff' || /^diff --git /m.test(turn.text)) {
    return <DiffSystemBlock text={turn.text} />;
  }
  const lines = turn.text.split('\n');
  const firstLine = lines[0] ?? '';
  const isError = /^error:/i.test(turn.text.trim()) || /failed:/i.test(firstLine);
  const isMultiline = lines.length > 1;
  return (
    <Box
      marginBottom={1}
      paddingX={1}
      flexDirection="column"
      borderStyle="single"
      borderLeft
      borderTop={false}
      borderRight={false}
      borderBottom={false}
      borderLeftColor={isError ? colors.error : colors.border}
    >
      {lines.map((l, i) => (
        <Text
          key={i}
          color={isError ? colors.error : colors.muted}
          italic={!isError && !isMultiline}
        >
          {l || ' '}
        </Text>
      ))}
    </Box>
  );
};

/** Rendered again only when its Turn object is another one, so a finished turn is not rendered while a reply streams. */
export const TurnRow = React.memo<{ turn: Turn }>(({ turn }) => {
  if (turn.role === 'user') return <UserRow turn={turn} />;
  if (turn.role === 'assistant') return <AssistantRow turn={turn} />;
  return <SystemRow turn={turn} />;
});
