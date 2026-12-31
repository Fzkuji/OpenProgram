/**
 * The messages the Worker keeps until their branch is free, sent here or from another device
 * (docs/reference/design/ui/turn-lifecycle/send-queue-reliability.html#waiting-messages).
 * The Worker tells the whole list after each change and with a conversation that is read.
 */
import { useEffect, useRef, useState } from 'react';
import { askWorker } from '../../commands/controlRequests.js';
import { tr } from '../../i18n.js';
import { keptImage, messageAgain, type PendingAttachment } from '../../utils/attachments.js';
import type { BackendClient } from '../../ws/client.js';
import type { WaitingMessage, WaitingMessages } from '../../ws/wire.generated.js';

const ANSWER_MS = 20_000;

interface Options {
  /** The transcript shows the message: it has started. */
  isSent: (id: string) => boolean;
  /** A withdrawn message goes back into the input of its conversation. */
  giveBack: (message: { id: string; text: string; attachments: PendingAttachment[]; compare: WaitingMessage['compare'] }, sessionId: string) => void;
  say: (text: string) => void;
}

export function useWaitingMessages(
  client: BackendClient, sessionId: string | undefined, branchId: string | null | undefined, options: Options,
) {
  const [lists, setLists] = useState<Record<string, WaitingMessages & { isRead?: boolean }>>({});
  const latest = useRef(options);
  latest.current = options;
  /** Messages taken back whose answer was lost with its connection. */
  const unanswered = useRef<{ sessionId: string; message: WaitingMessage }[]>([]);

  useEffect(() => client.on((frame) => {
    const list = frame.type === 'waiting_messages' ? frame.data
      : frame.type === 'session_loaded' && frame.data.id && frame.data.waiting_messages
        ? { session_id: frame.data.id, ...frame.data.waiting_messages, isRead: true } : undefined;
    if (list) setLists((all) => (list.revision < (all[list.session_id]?.revision ?? 0) ? all : { ...all, [list.session_id]: list }));
  }), [client]);

  const putBack = async (message: WaitingMessage, from: string) => {
    const { text, attachments, unread } = await messageAgain(message.text, (path) => keptImage(path, from));
    latest.current.giveBack({ id: message.id, text, attachments, compare: message.compare }, from);
    if (unread.length) latest.current.say(tr(`Not attached again, its place is in the text: ${unread.join(', ')}`, `未重新附加，其位置保留在文本中：${unread.join(', ')}`));
  };

  // The next read of the conversation says what became of a withdrawal without an answer.
  useEffect(() => {
    unanswered.current = unanswered.current.filter((asked) => {
      const list = lists[asked.sessionId];
      if (!list?.isRead) return true;
      const isThere = list.messages.some(({ id }) => id === asked.message.id) || latest.current.isSent(asked.message.id);
      if (!isThere) void putBack(asked.message, asked.sessionId);
      return false;
    });
  }, [lists]);

  const list = sessionId ? lists[sessionId] : undefined;
  const shown = (list?.messages ?? []).filter((message) => (
    (!branchId || message.branch_id === branchId) && !latest.current.isSent(message.id)));

  /** Take a message off the list. Its text goes into the input only once the Worker has said that it is off. */
  const withdraw = async (message: WaitingMessage, isEdited: boolean) => {
    if (!sessionId) return;
    const answer = await askWorker<WaitingMessages>(
      client, { action: 'waiting_message', session_id: sessionId, id: message.id, do: 'withdraw' }, 'waiting_messages', ANSWER_MS);
    if (answer.ok && !answer.data.code) {
      if (isEdited) await putBack(message, sessionId);
    } else if (answer.ok) {
      // One that is gone has started: the transcript shows it.
      if (answer.data.code !== 'waiting_message_gone') latest.current.say(answer.data.error || answer.data.code!);
    } else {
      if (isEdited && answer.code !== 'refused') unanswered.current.push({ sessionId, message });
      latest.current.say(tr(`Not confirmed that the message was withdrawn: ${answer.reason}`, `消息是否已撤回未得到确认：${answer.reason}`));
    }
  };
  return { shown, withdraw };
}
