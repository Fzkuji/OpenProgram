/**
 * SecureFormPicker — the protected form in the input slot (the TUI counterpart
 * of the web composer's secure-form.tsx). A page or a command asks for a
 * password, a PIN or a one-time code; what is typed goes to it in one request
 * (`POST /api/execution/wait/secure-input`) and is shown as dots. It is in no
 * frame, history, transcript or message of this client.
 */
import React, { useRef, useState } from 'react';
import { Box, RawAnsi, useInput } from '../../../runtime/index';
import { stringWidth } from '../../../runtime/ink/stringWidth.js';
import { wrapAnsi } from '../../../runtime/ink/wrapAnsi.js';
import { useColors } from '../../../theme/ThemeProvider.js';
import { fitCells, paint, paintBold, paintSelectionRow, tailCells } from '../../../theme/paint.js';
import { usePanelWidth, useTerminalHeight } from '../../../utils/useTerminalWidth.js';
import { WorkerRequestError, plainText, workerJson } from '../../../utils/workerApi.js';
import type { PendingDecision } from '../types.js';
import { rejectAction, type Answering } from '../questionDecision.js';
import { tr } from '../../../i18n.js';

/** Why the Worker did not take the form, and whether that closes it. */
function refusal(code: string): { over: boolean; message: string } {
  switch (code) {
    case 'secure_input_too_long': return { over: false, message: tr('One of the entries is longer than its field takes.', '有一项超出了该输入框的长度。') };
    case 'secure_input_not_text': return { over: false, message: tr('An entry is one line of text.', '每一项只能是一行文字。') };
    case 'secure_input_busy': return { over: false, message: tr('The agent is using this page right now. Try again in a moment.', 'Agent 正在使用此页面，请稍后重试。') };
    case 'secure_input_moved_on': return { over: true, message: tr('The page or the command has changed since the question, so nothing was filled in. The agent can ask again.', '提问之后页面或命令已发生变化，因此没有填入任何内容。Agent 可以重新询问。') };
    case 'secure_input_failed': return { over: true, message: tr('The page or the command did not take it. The agent can ask again.', '页面或命令没有接受输入。Agent 可以重新询问。') };
    case 'secure_input_unavailable': return { over: true, message: tr('The run that asked has ended. Nothing was filled in.', '发起询问的运行已结束，没有填入任何内容。') };
    case 'timeout': case 'disconnected': case 'unreadable':
      return { over: false, message: tr('It is not confirmed that this arrived. Check the page or the command before you send it again.', '未能确认是否已送达。重新发送前请查看页面或命令。') };
    default:
      return /^(wait_|not_found|stale_live_owner|terminal)/.test(code)
        ? { over: true, message: tr('The form is already closed.', '表单已关闭。') } : { over: false, message: tr(`Not accepted (${code}). Try again.`, `未被接受（${code}）。请重试。`) };
  }
}

export function SecureFormPicker({ client, decision: q, onResolve }: {
  client: Answering;
  decision: PendingDecision;
  onResolve: (id: string) => void;
}): React.ReactElement {
  const colors = useColors();
  const panelWidth = usePanelWidth();
  const termRows = useTerminalHeight();
  const form = q.secureForm;
  const fields = form?.fields ?? [];
  const command = form?.target === 'command';
  const [cursor, setCursor] = useState(0);
  const [values, setValues] = useState<Record<string, string>>({});
  const [sending, setSending] = useState(false);
  const [problem, setProblem] = useState('');
  // Keys of one paste arrive before the next render.
  const held = useRef(values);
  const change = (name: string, value: string): void => {
    held.current = { ...held.current, [name]: value };
    setValues(held.current);
  };

  const submit = async (): Promise<void> => {
    const missing = fields.findIndex((field) => !held.current[field.name]);
    if (missing >= 0) { setCursor(missing); setProblem(tr('Fill in every field.', '请填写所有项目。')); return; }
    setSending(true);
    setProblem('');
    try {
      await workerJson('/api/execution/wait/secure-input', { method: 'POST', timeoutMs: 60_000, body: {
        type: 'execution.command', action: 'execution.wait.answer',
        command_id: `tui-form-${Math.random().toString(36).slice(2)}`,
        execution_id: q.executionId, expected_version: q.expectedVersion,
        payload: { wait_id: q.id, generation: q.waitGeneration }, values: held.current,
      } });
      client.say?.(command ? tr('Entered into the command. It is not kept anywhere.', '已输入到命令中，不会保存在任何地方。') : tr(`Filled in on ${plainText(form?.site)}. It is not kept anywhere.`, `已填入 ${plainText(form?.site)}，不会保存在任何地方。`));
      onResolve(q.id);
    } catch (error) {
      const refused = error instanceof WorkerRequestError ? error : undefined;
      const receipt = refused?.body.command as { rejection_code?: string } | undefined;
      const { over, message } = refusal(receipt?.rejection_code || refused?.code || 'failed');
      if (over) { client.say?.(message); onResolve(q.id); return; }
      setSending(false);
      setProblem(message);
    }
  };

  useInput((input, key) => {
    if (sending) return;
    if (key.escape) {
      client.send(rejectAction(q));
      onResolve(q.id);
      return;
    }
    const count = Math.max(1, fields.length);
    if (key.upArrow || (key.tab && key.shift)) return setCursor((at) => (at - 1 + count) % count);
    if (key.downArrow || key.tab) return setCursor((at) => (at + 1) % count);
    if (key.return) {
      if (cursor < fields.length - 1 && !held.current[fields[cursor + 1]!.name]) return setCursor(cursor + 1);
      void submit();
      return;
    }
    const field = fields[cursor];
    if (!field) return;
    const now = held.current[field.name] ?? '';
    if (key.backspace || key.delete) return change(field.name, [...now].slice(0, -1).join(''));
    if (key.ctrl && input === 'u') return change(field.name, '');
    if (!input || key.ctrl || key.meta) return;
    const typed = input.replace(/[\x00-\x1f\x7f]/g, '');
    if (typed) change(field.name, now + typed);
  });

  const innerWidth = Math.max(12, panelWidth - 4);
  const cPB = paintBold(colors.primary);
  const cM = paint(colors.muted);
  const cT = paint(colors.text);
  const wrap = (text: string): string[] => wrapAnsi(text, innerWidth, { hard: true, trim: false }).split('\n');

  const lines: string[] = [];
  const site = plainText(form?.site, 200);
  lines.push(...wrap(command ? tr('Protected form for a command', '命令的受保护表单') : tr(`Protected form for ${site}`, `${site} 的受保护表单`)).map(cPB));
  lines.push(paint(colors.markdown.hr)('─'.repeat(innerWidth)));
  if (q.askedBy) lines.push(cM(fitCells(tr(`${plainText(q.askedBy)} asks`, `${plainText(q.askedBy)} 询问`), innerWidth, false)));
  const about = [
    ...(command ? [plainText(form?.command, 600), plainText(form?.asks)] : [
      tr(`Address: ${plainText(form?.address, 500)}`, `地址：${plainText(form?.address, 500)}`),
      form?.embedded_in ? tr(`In a frame of: ${plainText(form.embedded_in, 500)}`, `嵌入在此页面的框架中：${plainText(form.embedded_in, 500)}`) : '',
    ]),
    form?.reason ? tr(`The agent's reason: ${plainText(form.reason)}`, `Agent 给出的原因：${plainText(form.reason)}`) : '',
  ].filter(Boolean).flatMap(wrap);
  const room = Math.max(2, termRows - fields.length - 12);
  lines.push(...about.slice(0, room).map(cT));
  if (about.length > room) lines.push(cM(tr(`… ${about.length - room} more lines`, `… 另有 ${about.length - room} 行`)));
  if (form?.insecure) lines.push(...wrap(tr('This page is not encrypted (http). Others on the network can read what you enter.', '此页面未加密（http），网络中的其他人可以读取你输入的内容。')).map(paint(colors.warning)));
  if (form?.local) lines.push(...wrap(tr('A program on this computer serves this page, not a website. It gets what you enter, also if the agent started it.', '此页面由本机上的程序提供，不是网站。你输入的内容会交给该程序，即使它是 Agent 启动的。')).map(paint(colors.warning)));
  lines.push('');
  fields.forEach((field, at) => {
    const names: Record<string, string> = { password: tr('Password', '密码'), pin: tr('PIN', 'PIN 码'), code: tr('One-time code', '一次性验证码'), text: tr('Text', '文字') };
    const label = fitCells(plainText(field.label) || names[field.kind] || tr('Value', '值'), Math.max(6, Math.floor(innerWidth * 0.45)), false);
    const value = values[field.name] ?? '';
    const shown = field.kind === 'text' ? value : '•'.repeat([...value].length);
    if (at === cursor) {
      const clipped = tailCells(shown, Math.max(2, innerWidth - stringWidth(label) - 5));
      lines.push(paintSelectionRow(`${label}: ${clipped.prefix ? '…' : ''}${clipped.text}${sending ? '' : '█'}`, innerWidth, colors));
    } else lines.push(`  ${cT(fitCells(`${label}: ${shown}`, innerWidth - 2, false))}`);
  });
  lines.push('');
  lines.push(...wrap(command
    ? tr('Goes only into this command, followed by Enter. The agent and this conversation do not get it, and it is not saved.', '只会输入到此命令并按下 Enter。Agent 和此会话不会得到它，也不会保存。')
    : tr("Goes only into this page's fields. The agent and this conversation do not get it, and it is not saved.", '只会填入此页面的输入框。Agent 和此会话不会得到它，也不会保存。')).map(cM));
  if (sending) lines.push(cM(tr('Filling in…', '正在填入…')));
  else if (problem) lines.push(...wrap(problem).map(paint(colors.error)));
  const footer = fields.length > 1 ? tr('↑↓ field · ctrl+u clear · enter fill in · esc cancel', '↑↓ 切换项目 · ctrl+u 清空 · enter 填入 · esc 取消') : tr('ctrl+u clear · enter fill in · esc cancel', 'ctrl+u 清空 · enter 填入 · esc 取消');
  lines.push(cM(fitCells(stringWidth(footer) <= innerWidth ? footer : tr('enter · esc cancel', 'enter · esc 取消'), innerWidth, false)));

  return (
    <Box
      flexDirection="column"
      borderStyle="round"
      borderColor={colors.warning}
      backgroundColor={colors.surface.subtle}
      paddingX={1}
      marginBottom={1}
      width={panelWidth}
      flexShrink={0}
    >
      <RawAnsi lines={lines} width={innerWidth} />
    </Box>
  );
}
