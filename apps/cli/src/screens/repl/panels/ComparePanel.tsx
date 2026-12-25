/**
 * /compare: one message to two to four models. The first panel chooses the
 * models, their thinking effort and the tools for the next message; the second
 * shows the replies beside their time, tokens and cost, and goes on from one of them.
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  columnFacts, estimateComparison, estimateText, formatUsd, MIN_COLUMNS, nextColumn, onlyOneModel, withoutReply,
  type CompareColumn, type CompareModel, type CompareOptions, type CompareRequest, type Comparison,
} from '../../../../../web/lib/chat/compare/comparison-facts.ts';
import { askWorker } from '../../../commands/controlRequests.js';
import { Picker, type PickerItem } from '../../../components/Picker.js';
import { Box, RawAnsi, Text, useInput } from '../../../runtime/index';
import { stringWidth } from '../../../runtime/ink/stringWidth.js';
import { wrapAnsi } from '../../../runtime/ink/wrapAnsi.js';
import { useColors } from '../../../theme/ThemeProvider.js';
import { fitCells, paint, paintBold } from '../../../theme/paint.js';
import { copyToClipboard } from '../../../utils/clipboard.js';
import { renderMarkdown } from '../../../utils/markdown.js';
import { usePanelWidth, useTerminalHeight } from '../../../utils/useTerminalWidth.js';
import type { BackendClient, WsRequest } from '../../../ws/client.js';
import { PanelNote, type PanelProps } from './panel.js';
import { tr } from '../../../i18n.js';

const POLL_MS = 1000;
const TITLE = () => tr('Compare models', '比较模型');

type Answer<T> = { ok: true; data: T } | { ok: false; code?: string; error: string };

async function ask<T>(client: BackendClient, command: WsRequest, reply: string): Promise<Answer<T>> {
  const answer = await askWorker<T & { ok?: boolean; code?: string; error?: string }>(client, command, reply, 15_000);
  if (!answer.ok) return { ok: false, error: answer.reason };
  return answer.data.ok ? { ok: true, data: answer.data } : { ok: false, code: answer.data.code, error: answer.data.error || tr('request refused', '请求被拒绝') };
}

export type CompareView = 'auto' | 'choose' | 'replies';

export interface CompareChoice {
  chosen: CompareRequest | null;
  choose: (request: CompareRequest | null) => void;
  /** The conversation goes on from this reply: read it again, with its effort. */
  onTaken: (notice: string, effort: string | null | undefined) => void;
}

/** `auto` shows the replies while the last comparison waits for a choice, else the models to choose. */
export function ComparePanel({ view, messageId, ...props }: PanelProps & CompareChoice & { view: CompareView; messageId?: string }) {
  const { client, sessionId, close } = props;
  const [found, setFound] = useState<Comparison | null | undefined>(view === 'choose' ? null : undefined);
  const [error, setError] = useState<string>();
  const read = useCallback(async () => {
    if (!sessionId) { setFound((now) => now ?? null); return; }
    const answer = await ask<{ comparison: Comparison }>(
      client, { action: 'compare_state', session_id: sessionId, ...(messageId ? { message_id: messageId } : {}), texts: true }, 'compare_state');
    if (answer.ok) { setError(undefined); setFound(answer.data.comparison); }
    else if (answer.code === 'compare_none' || answer.code === 'compare_gone') setFound(null);
    else setError(answer.error);
  }, [client, sessionId, messageId]);
  useEffect(() => { if (view !== 'choose') void read(); }, [read, view]);

  if (found === undefined) {
    return <PanelNote title={TITLE()} tone={error ? 'error' : 'muted'} lines={[error ? tr(`Not read: ${error}`, `未能读取：${error}`) : tr('Loading…', '正在加载…')]} onClose={close} onRetry={error ? () => void read() : undefined} />;
  }
  if (found && (view === 'replies' || found.taken == null)) return <Replies {...props} sessionId={sessionId!} comparison={found} read={read} />;
  if (view === 'replies') return <PanelNote title={TITLE()} lines={[tr('No message of this conversation was sent to several models.', '此对话中没有发送给多个模型的消息。'), tr('/compare chooses them for the next one.', '用 /compare 为下一条消息选择模型。')]} onClose={close} />;
  return <Choose {...props} />;
}

// ── the models of the next message ─────────────────────────────────────

type Step = { kind: 'list' } | { kind: 'column'; index: number } | { kind: 'model'; index: number } | { kind: 'effort'; column: CompareColumn; index: number };

function modelDetail(row: CompareModel): string {
  const price = row.included ? tr('covered by your plan', '包含在你的套餐中') : row.price_in == null || row.price_out == null ? tr('price unknown', '价格未知')
    : !row.price_in && !row.price_out ? tr('free', '免费') : tr(`${formatUsd(row.price_in)} in, ${formatUsd(row.price_out)} out per 1M tokens`, `每 100 万 token：输入 ${formatUsd(row.price_in)}，输出 ${formatUsd(row.price_out)}`);
  return [price, row.vision ? '' : tr('reads no pictures', '不能读取图片'), row.ready ? '' : tr('not connected', '未连接')].filter(Boolean).join(' · ');
}

function Choose({ client, sessionId, say, close, chosen, choose }: PanelProps & CompareChoice) {
  const [options, setOptions] = useState<CompareOptions | null>(null);
  const [error, setError] = useState<string>();
  const [request, setRequest] = useState<CompareRequest | null>(chosen);
  const [step, setStep] = useState<Step>({ kind: 'list' });
  const read = useCallback(async () => {
    setError(undefined);
    const answer = await ask<CompareOptions & CompareRequest>(client, { action: 'compare_options', ...(sessionId ? { session_id: sessionId } : {}) }, 'compare_options');
    if (!answer.ok) { setError(answer.error); return; }
    setOptions(answer.data);
    setRequest((now) => now ?? { columns: answer.data.columns, tools: answer.data.tools });
  }, [client, sessionId]);
  useEffect(() => { void read(); }, [read]);

  if (!options || !request) {
    return <PanelNote title={TITLE()} tone={error ? 'error' : 'muted'} lines={[error ? tr(`Not read: ${error}`, `未能读取：${error}`) : tr('Loading…', '正在加载…')]} onClose={close} onRetry={error ? () => void read() : undefined} />;
  }
  if (!options.models.length) return <PanelNote title={TITLE()} lines={[tr('No model is enabled. /models and `openprogram providers` enable them.', '没有启用的模型。用 /models 或 `openprogram providers` 启用。')]} onClose={close} />;

  const { columns, tools } = request;
  const back = () => setStep({ kind: 'list' });
  const nameOf = (ref: string) => options.models.find((row) => row.model === ref)?.name ?? ref;
  const put = (index: number, column: CompareColumn) => {
    setRequest({ ...request, columns: index < columns.length ? columns.map((item, at) => (at === index ? column : item)) : [...columns, column] });
    back();
  };

  if (step.kind === 'column') {
    const column = columns[step.index]!;
    return (
      <Picker
        key={`column-${step.index}`}
        title={nameOf(column.model)}
        items={[
          { label: tr('Choose another model', '选择其他模型'), value: 'model' },
          ...(options.models.find((row) => row.model === column.model)?.thinking_levels.length ? [{ label: tr('Change its thinking effort', '更改思考强度'), value: 'effort' }] : []),
          ...(columns.length > MIN_COLUMNS ? [{ label: tr('Remove it', '移除'), value: 'remove' }] : []),
          { label: tr('Back', '返回'), value: 'back' },
        ]}
        onSelect={({ value }) => {
          if (value === 'model') setStep({ kind: 'model', index: step.index });
          else if (value === 'effort') setStep({ kind: 'effort', index: step.index, column });
          else if (value === 'remove') { setRequest({ ...request, columns: columns.filter((_item, at) => at !== step.index) }); back(); }
          else back();
        }}
        onCancel={back}
      />
    );
  }
  if (step.kind === 'model') {
    return (
      <Picker
        key="model"
        title={tr("Which model", '选择模型')}
        items={options.models.map((row) => ({ label: row.name, description: modelDetail(row), value: row, section: row.provider_label, keywords: row.model }))}
        labelShare={0.4}
        onSelect={({ value }) => {
          const column = { model: value.model, ...(value.default_effort ? { effort: value.default_effort } : {}) };
          if (value.thinking_levels.length > 1) setStep({ kind: 'effort', index: step.index, column });
          else put(step.index, column);
        }}
        onCancel={back}
      />
    );
  }
  if (step.kind === 'effort') {
    const levels = options.models.find((row) => row.model === step.column.model)?.thinking_levels ?? [];
    const own = step.column.effort;
    return (
      <Picker
        key="effort"
        title={tr(`Thinking effort of ${nameOf(step.column.model)}`, `${nameOf(step.column.model)} 的思考强度`)}
        items={[...levels].sort((a, b) => Number(b === own) - Number(a === own)).map((level) => ({ label: level, value: level }))}
        onSelect={({ value }) => put(step.index, { ...step.column, effort: value })}
        onCancel={back}
      />
    );
  }

  const twice = new Set(columns.map(({ model, effort }) => `${model}\n${effort ?? ''}`)).size < columns.length;
  const problem = onlyOneModel(options.models, columns) ? tr('only one model is enabled; /models enables another one', '只启用了一个模型；用 /models 再启用一个')
    : columns.some(({ model }) => !options.models.some((row) => row.model === model)) ? tr('one of the models is no longer enabled', '其中一个模型已不再启用')
    : columns.length < MIN_COLUMNS ? tr('choose at least two models', '请至少选择两个模型') : twice ? tr('one model with the same effort is there twice', '同一模型以相同强度出现了两次') : null;
  type Row = { kind: 'use' | 'add' | 'tools' | 'off' } | { kind: 'column'; index: number };
  const items: PickerItem<Row>[] = [
    { label: tr('Use for the next message', '用于下一条消息'), description: problem ?? estimateText(estimateComparison(options, columns, ''), tr), value: { kind: 'use' } },
    ...columns.map(({ model, effort }, index): PickerItem<Row> => {
      const row = options.models.find((item) => item.model === model);
      return { label: `${nameOf(model)}${effort ? ` · ${effort}` : ''}`, description: row ? modelDetail(row) : tr('no longer enabled', '已不再启用'), value: { kind: 'column', index }, section: tr('Models', '模型') };
    }),
    ...(nextColumn(options.models, columns) ? [{ label: tr('Add a model', '添加模型'), value: { kind: 'add' as const }, section: tr('Models', '模型') }] : []),
    {
      label: tools === 'none' ? tr('Tools: off', '工具：关') : tr('Tools: read only', '工具：只读'),
      description: tr('tools that change something are never offered: every model would make the same change', '不提供会更改内容的工具，否则每个模型都会做同样的更改'),
      value: { kind: 'tools' }, section: tr('Tools', '工具'),
    },
    ...(chosen ? [{ label: tr('Do not compare', '不比较'), value: { kind: 'off' as const }, section: tr('Tools', '工具') }] : []),
  ];
  return (
    <Picker
      key="list"
      title={tr(`${TITLE()} · the next message goes to each of them`, `${TITLE()} · 下一条消息会发给其中每一个`)}
      items={items}
      labelShare={0.4}
      onSelect={({ value }) => {
        if (value.kind === 'column') setStep({ kind: 'column', index: value.index });
        else if (value.kind === 'add') setStep({ kind: 'model', index: columns.length });
        else if (value.kind === 'tools') setRequest({ ...request, tools: tools === 'none' ? 'read_only' : 'none' });
        else if (value.kind === 'off') { choose(null); close(); }
        else if (problem) say(tr(`Not yet: ${problem}.`, `暂不可用：${problem}。`));
        else { choose(request); close(); }
      }}
      onCancel={close}
    />
  );
}

// ── the replies ────────────────────────────────────────────────────────

const HINT = () => tr('←→ model · ↑↓ scroll · enter go on from it · s stop · a stop all · r ask again · y copy · esc close', '←→ 模型 · ↑↓ 滚动 · enter 由此继续 · s 停止 · a 全部停止 · r 重新提问 · y 复制 · esc 关闭');
const SHORT_HINT = () => tr('←→ ↑↓ · enter go on · s stop · a all · r again · y copy · esc', '←→ ↑↓ · enter 继续 · s 停止 · a 全部 · r 重问 · y 复制 · esc');

function Replies({ client, sessionId, say, close, comparison, read, onTaken }: PanelProps & CompareChoice & {
  sessionId: string; comparison: Comparison; read: () => Promise<void>;
}) {
  const colors = useColors();
  const width = usePanelWidth();
  const height = useTerminalHeight();
  const [at, setAt] = useState(() => comparison.taken ?? 0);
  /** Lines scrolled down from the start of the reply. */
  const [down, setDown] = useState(0);
  const [now, setNow] = useState(() => Date.now());
  const isBusy = useRef(false);
  const running = comparison.columns.some((column) => column.status === 'running');
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => { setNow(Date.now()); void read(); }, POLL_MS);
    return () => clearInterval(timer);
  }, [running, read]);
  useEffect(() => client.on((frame) => {
    if (frame.type === 'comparison_changed' && frame.data.id === comparison.id) void read();
  }), [client, comparison.id, read]);

  const column = comparison.columns[Math.min(at, comparison.columns.length - 1)]!;
  const text = 'text' in column && typeof column.text === 'string' ? column.text : '';
  const innerWidth = Math.max(12, width - 4);
  const lines = useMemo(() => (
    text.trim() ? wrapAnsi(renderMarkdown(text).trimEnd(), innerWidth, { hard: true, trim: false }).split('\n')
      : wrapAnsi(withoutReply(column, tr), innerWidth, { hard: true })
        .split('\n').map(paint(column.error ? colors.error : colors.muted))
  ), [text, column.error, column.status, innerWidth, colors]);
  const room = Math.max(3, Math.floor(height / 2) - 4 - comparison.columns.length);
  const most = Math.max(0, lines.length - room);
  const from = Math.min(down, most);

  const act = (command: 'compare_stop' | 'compare_retry' | 'compare_take', reply: string, which: number | undefined, failed: string, done?: (answer: { active_branch_id?: string; effort?: string | null }) => void) => {
    if (isBusy.current) return;
    isBusy.current = true;
    void ask<{ active_branch_id?: string; effort?: string | null }>(client, { action: command, session_id: sessionId, message_id: comparison.id, ...(which === undefined ? {} : { column: which }) } as WsRequest, reply)
      .then((answer) => {
        if (!answer.ok) say(`${failed}: ${answer.error}`);
        else if (done) done(answer.data);
        else void read();
      }).finally(() => { isBusy.current = false; });
  };

  useInput((input, key) => {
    if (key.escape) return close();
    if (key.leftArrow || key.rightArrow) {
      const count = comparison.columns.length;
      setAt((index) => (index + (key.rightArrow ? 1 : count - 1)) % count);
      setDown(0);
    } else if (key.upArrow) setDown(Math.max(0, from - 1));
    else if (key.downArrow) setDown(Math.min(most, from + 1));
    else if (key.pageUp) setDown(Math.max(0, from - room));
    else if (key.pageDown) setDown(Math.min(most, from + room));
    else if (key.return) {
      act('compare_take', 'compare_taken', at, tr('The reply was not taken over', '未采用该回复'), () => {
        close();
        onTaken(tr(`The conversation goes on from the reply of ${column.name}${column.effort ? ` (${column.effort})` : ''}. The others stay as branches; /compare replies shows them.`, `对话由 ${column.name}${column.effort ? ` (${column.effort})` : ''} 的回复继续。其他回复保留为分支，/compare replies 可显示。`), column.effort);
      });
    } else if (input === 's') act('compare_stop', 'compare_stopped', at, tr('Not stopped', '未停止'));
    else if (input === 'a') act('compare_stop', 'compare_stopped', undefined, tr('Not stopped', '未停止'));
    else if (input === 'r') act('compare_retry', 'compare_retried', at, tr('Not asked again', '未重新提问'), (answer) => {
      // The conversation stood at the reply that is asked for again: it goes on from the new one.
      if (answer.active_branch_id) onTaken(tr(`The conversation goes on from the new reply of ${column.name}.`, `对话由 ${column.name} 的新回复继续。`), answer.effort);
      void read();
    });
    else if (input === 'y' && text) void copyToClipboard(text).then((ok) => say(ok ? tr(`Copied the reply of ${column.name}.`, `已复制 ${column.name} 的回复。`) : tr('The clipboard is not available.', '剪贴板不可用。')));
  });

  const bg = colors.surface.subtle;
  const rows = comparison.columns.map((item, index) => {
    const label = `${index === at ? '›' : ' '} ${item.name}${item.effort ? ` · ${item.effort}` : ''}`;
    const facts = [item.status === 'running' ? tr('answering', '正在回答') : '', columnFacts(item, now, tr), comparison.taken === index ? tr('going on from here', '由此继续') : '']
      .filter(Boolean).join(' · ');
    const nameWidth = Math.min(Math.floor(innerWidth * 0.45), 34);
    return (index === at ? paintBold(colors.primary) : paint(colors.text))(fitCells(label, nameWidth, true))
      + paint(item.status === 'failed' ? colors.error : colors.muted)(` ${fitCells(facts, innerWidth - nameWidth - 1, false)}`);
  });
  return (
    <Box
      flexDirection="column" borderStyle="round" borderColor={colors.primary} backgroundColor={bg}
      paddingX={1} marginBottom={1} width={width} flexShrink={0}
    >
      <Text wrap="truncate-end" backgroundColor={bg}>
        <Text bold color={colors.primary} backgroundColor={bg}>{TITLE()}</Text>
        <Text color={colors.muted} backgroundColor={bg}>{comparison.tools === 'read_only' ? tr('  read-only tools', ' 只读工具') : tr('  no tools: each would make the same change', ' 不使用工具：否则每个模型都会做同样的更改')}</Text>
      </Text>
      <RawAnsi lines={rows} width={innerWidth} />
      <Text color={colors.border} backgroundColor={bg}>{'─'.repeat(innerWidth)}</Text>
      {from > 0 ? <Text color={colors.muted} backgroundColor={bg}>{tr(`↑ ${from} more`, `↑ 另有 ${from} 行`)}</Text> : null}
      <RawAnsi lines={lines.slice(from, from + room)} width={innerWidth} />
      {from < most ? <Text color={colors.muted} backgroundColor={bg}>{tr(`↓ ${most - from} more`, `↓ 另有 ${most - from} 行`)}</Text> : null}
      <Text color={colors.muted} backgroundColor={bg}>{fitCells(innerWidth >= stringWidth(HINT()) ? HINT() : SHORT_HINT(), innerWidth, false)}</Text>
    </Box>
  );
}
