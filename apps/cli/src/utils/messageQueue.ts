/**
 * The rows above the input: messages that wait for their turn.
 *
 * The Worker keeps them (`waiting`), and every device shows the same. A row of
 * the terminal itself is a message the Worker has not taken yet: typed without a
 * connection or before the conversation was read, not answered yet, or refused.
 * It is kept in memory. ↑ on an empty input selects a row, where it can be edited
 * (taken back into the input, attachments included) or removed.
 */
import type { ChatCommand, WaitingMessage } from '../ws/wire.generated.js';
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
  /** The running turn is to read it. */
  now?: boolean;
  /** Its connection closed before the answer. */
  isLost?: true;
  /** What ran when a Worker that keeps no messages refused this one: it goes again after that. */
  after?: string;
  /** The Worker keeps this one. */
  waiting?: WaitingMessage;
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

/** One line of a queued message as the row shows it. */
export function previewLine(text: string): { line: string; more: number } {
  const lines = text.split('\n');
  return { line: lines[0] ?? '', more: lines.length - 1 };
}
