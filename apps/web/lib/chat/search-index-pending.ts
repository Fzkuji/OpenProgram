/** The line under a search's results while the server's message index is incomplete:
 *  `index_pending` of a `search_results` frame counts the chats it does not have yet. */
export function indexPendingText(
  text: (en: string, zh: string) => string,
  pending: number | undefined,
): string | null {
  if (!pending || pending < 0) return null;
  return text(
    pending === 1
      ? "1 chat is still being indexed; its messages may be missing here."
      : `${pending} chats are still being indexed; their messages may be missing here.`,
    `还有 ${pending} 个对话正在编入索引，结果中可能缺少其中的消息。`,
  );
}
