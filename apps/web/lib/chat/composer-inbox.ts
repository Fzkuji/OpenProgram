// Files headed for a conversation's composer from elsewhere in the window,
// such as a region screenshot taken in a web tab. The composer showing that
// conversation takes them as if they were dropped on it; until one shows it,
// they wait here. Plain TypeScript so tests load it.

const waiting = new Map<string, File[]>();

/** Where files wait for a new chat, which has no key until its first message. */
const NEW_CHAT = "\u0000new";
const listeners = new Set<() => void>();

/** Queue files for ``chatKey``'s composer; ``null`` is the new chat's. */
export function queueComposerFiles(chatKey: string | null, files: File[]): void {
  if (files.length === 0) return;
  const key = chatKey || NEW_CHAT;
  waiting.set(key, [...(waiting.get(key) ?? []), ...files]);
  for (const listener of Array.from(listeners)) listener();
}

/** The files waiting for ``chatKey`` (``null``: the new chat), removed from the inbox. */
export function takeComposerFiles(chatKey: string | null): File[] {
  const key = chatKey || NEW_CHAT;
  const files = waiting.get(key) ?? [];
  waiting.delete(key);
  return files;
}

export function onComposerFiles(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export interface QueuedComposerPrompt {
  text: string;
  autoSend?: boolean;
  /** Pictures sent with the text. */
  files?: File[];
}

const waitingPrompts = new Map<string, QueuedComposerPrompt[]>();
const promptListeners = new Set<() => void>();

/** Queue a prompt for ``chatKey``'s composer; ``null`` targets a new/draft chat. */
export function queueComposerPrompt(chatKey: string | null, prompt: QueuedComposerPrompt): void {
  if (!prompt.text.trim()) return;
  const key = chatKey || NEW_CHAT;
  waitingPrompts.set(key, [...(waitingPrompts.get(key) ?? []), prompt]);
  for (const listener of Array.from(promptListeners)) listener();
}

/** Take the next queued prompt for ``chatKey`` (or from ``NEW_CHAT`` when ``isDraft``). */
export function takeComposerPrompt(chatKey: string | null, isDraft = false): QueuedComposerPrompt | null {
  const key = chatKey || NEW_CHAT;
  const exact = waitingPrompts.get(key);
  if (exact && exact.length > 0) {
    const [first, ...rest] = exact;
    if (rest.length > 0) waitingPrompts.set(key, rest);
    else waitingPrompts.delete(key);
    return first;
  }
  if ((isDraft || !chatKey) && key !== NEW_CHAT) {
    const newChatQueue = waitingPrompts.get(NEW_CHAT);
    if (newChatQueue && newChatQueue.length > 0) {
      const [first, ...rest] = newChatQueue;
      if (rest.length > 0) waitingPrompts.set(NEW_CHAT, rest);
      else waitingPrompts.delete(NEW_CHAT);
      return first;
    }
  }
  return null;
}

export function onComposerPrompts(listener: () => void): () => void {
  promptListeners.add(listener);
  return () => { promptListeners.delete(listener); };
}
