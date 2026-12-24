/**
 * Messages typed while a turn runs.
 *
 * Enter on a busy branch puts the message here instead of refusing it;
 * the rows show above the input, and when the turn ends (finished or
 * stopped) the oldest one is sent as the next turn, then the next. ↑ on
 * an empty input selects a row, where it can be edited (taken back into
 * the input, attachments included) or removed — Grok Build's queue
 * pane, over Claude Code's and Codex's "pull the last one back". The web
 * composer's queued bubbles (apps/web/lib/chat/send/send-queue.ts) are
 * the same model: visible, individually editable, individually removable.
 */
import type { ChatCommand } from '../ws/wire.generated.js';
import { relabelled, type PendingAttachment } from './attachments.js';

export interface QueuedMessage {
  id: string;
  /** As typed, placeholders and all. */
  text: string;
  attachments: PendingAttachment[];
  /** A command owns this queue position until expansion settles or the row is removed. */
  rendering?: boolean;
  /** Once expanded, send the result as chat without interpreting it as another command. */
  command?: string;
  delivery?: 'conflict' | 'unconfirmed' | 'refused' | 'unassigned';
  /** Memory only. An unchanged explicit retry must keep the original ID. */
  retry?: ChatCommand;
  /** The models the message goes to, when it goes to several. */
  compare?: ChatCommand['compare'];
}

let counter = 0;

export function enqueue(queue: QueuedMessage[], text: string, attachments: PendingAttachment[] = []): QueuedMessage[] {
  counter += 1;
  return [...queue, { id: `q-${Date.now()}-${counter}`, text, attachments }];
}

export function removeAt(queue: QueuedMessage[], index: number): QueuedMessage[] {
  return queue.filter((_, i) => i !== index);
}

/** Take one row out (to edit it): the row and the queue without it. */
export function takeAt(queue: QueuedMessage[], index: number): [QueuedMessage | undefined, QueuedMessage[]] {
  return [queue[index], removeAt(queue, index)];
}

/** A message put back into the input before what is typed there now. */
export function beforeDraft(
  message: Pick<QueuedMessage, 'text' | 'attachments'>, text: string, attachments: PendingAttachment[],
): Pick<QueuedMessage, 'text' | 'attachments'> {
  if (!text.trim()) return { text: message.text, attachments: message.attachments };
  // Both can have an `[Image #1]`.
  const typed = relabelled(text, attachments, message.attachments);
  return { text: `${message.text}\n${typed.text}`, attachments: [...message.attachments, ...typed.attachments] };
}

/** The row to send when the branch is free, and the queue after it. */
export function nextToSend(queue: QueuedMessage[]): [QueuedMessage | undefined, QueuedMessage[]] {
  const ready = queue.findIndex(row => !row.delivery);
  return ready < 0 || queue[ready]?.rendering ? [undefined, queue] : takeAt(queue, ready);
}

/** One line of a queued message as the row shows it. */
export function previewLine(text: string): { line: string; more: number } {
  const lines = text.split('\n');
  return { line: lines[0] ?? '', more: lines.length - 1 };
}
