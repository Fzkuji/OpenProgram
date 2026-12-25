/**
 * Private chats of this terminal
 * (docs/reference/design/runtime/session/private-chat.html). One started here
 * ends when the terminal leaves it: another conversation, a new one, the end
 * of the program. The Worker deletes it with its files, unless another window
 * shows it, which then ends it. What is typed in it is
 * written neither to the input history nor to the drafts. One that no request
 * ended is deleted by the Worker itself.
 */
import { useEffect, useRef, useState } from 'react';
import { askWorker } from '../../commands/controlRequests.js';
import { keepDraftsInMemory, setNewChatPrivate } from '../../utils/draftStore.js';
import { beforeExit } from '../../utils/exitTasks.js';
import type { BackendClient } from '../../ws/client.js';
import { tr } from '../../i18n.js';

export const PRIVATE_STARTED = () => tr('Private chat. It is not in the list, search, memory, titles, exports or backups, and what you type here ', '私密会话。它不会出现在列表、搜索、记忆、标题、导出或备份中，你在这里输入的内容')
  + tr('is not kept in the input history. Leaving it (/new, /resume, exit) deletes the conversation and its files.', '也不会保存在输入历史中。离开（/new、/resume、退出）会删除会话及其文件。');
export const PRIVATE_ELSEWHERE = () => tr('The private chat stays open in the window that still shows it, and is deleted when it is closed there.', '私密会话仍在显示它的窗口中打开，在那里关闭后会被删除。');
export const PRIVATE_LEFT_OVER = () => tr('The deletion of the private chat was not confirmed. OpenProgram deletes it at the latest ', '私密会话的删除未得到确认。OpenProgram 最迟会在')
  + tr('five minutes after its next start, or 24 hours after its last message.', '下次启动五分钟后，或最后一条消息 24 小时后将其删除。');
const DELETE_MS = 20_000;

export function usePrivateChat(client: BackendClient, conversationId: string | undefined, startsPrivate: boolean) {
  const [draft, setDraft] = useState(() => { setNewChatPrivate(startsPrivate); return startsPrivate; });
  const known = useRef(new Set<string>());
  /** Those this terminal has to end. */
  const own = useRef(new Set<string>());
  const [history, setHistory] = useState<string[]>([]);
  const [, redraw] = useState(0);

  /** `open` while another window shows it; null when the Worker did not confirm. */
  const end = async (sessionId: string): Promise<'deleted' | 'open' | null> => {
    if (!own.current.delete(sessionId)) return 'deleted';
    const reply = await askWorker<{ status?: string }>(client, { action: 'delete_session', session_id: sessionId, unless_open: true }, 'session_delete_result', DELETE_MS);
    return reply.ok && (reply.data.status === 'deleted' || reply.data.status === 'open') ? reply.data.status : null;
  };
  const endAll = async (): Promise<boolean> => (await Promise.all([...own.current].map(end))).every(Boolean);

  // A closed terminal window or a signal ends them as well.
  const latest = useRef(endAll);
  latest.current = endAll;
  useEffect(() => beforeExit(async () => { await latest.current(); }), []);

  // The Worker keeps a private chat through its own restart while a window or terminal says it has it open.
  const isShown = !!conversationId && known.current.has(conversationId);
  const say = useRef(() => {});
  say.current = () => {
    const open = new Set(own.current);
    if (conversationId && known.current.has(conversationId)) open.add(conversationId);
    client.send({ action: 'private_chats_open', session_ids: [...open] });
  };
  useEffect(() => client.onState((state) => {
    if (state === 'connected' && known.current.size) say.current();
  }), [client]);
  useEffect(() => { if (known.current.size) say.current(); }, [conversationId, isShown]);

  return {
    isPrivate: conversationId ? known.current.has(conversationId) : draft,
    /** The next first message makes a private conversation, or an ordinary one. */
    setDraft(on: boolean) { setNewChatPrivate(on); setDraft(on); setHistory((lines) => (lines.length ? [] : lines)); },
    has: (sessionId: string) => known.current.has(sessionId),
    owns: (sessionId: string | undefined) => !!sessionId && own.current.has(sessionId),
    /** The first message gave the private chat its id. */
    assign(sessionId: string) {
      known.current.add(sessionId);
      own.current.add(sessionId);
      keepDraftsInMemory(sessionId);
    },
    /** The Worker says a conversation opened here is private; it was started elsewhere. True the first time. */
    learn(sessionId: string): boolean {
      if (known.current.has(sessionId)) return false;
      known.current.add(sessionId);
      keepDraftsInMemory(sessionId);
      redraw((n) => n + 1);
      return true;
    },
    end, endAll,
    /** It was deleted already, or must stay. */
    disown(sessionId: string | undefined) { if (sessionId) own.current.delete(sessionId); },
    /** What was typed in the private chat, for ↑. */
    history,
    remember(text: string) { setHistory((lines) => (lines.at(-1) === text ? lines : [...lines, text])); },
  };
}
