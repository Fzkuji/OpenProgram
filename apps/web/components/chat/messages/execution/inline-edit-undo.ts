/**
 * Undo of one file of a turn, from the diff of its last edit in the reply.
 *
 * The server puts the file back as it was before the turn, however many edits
 * the turn made to it, a created or deleted file included (`revert_turn` with
 * `path`), and brings the turn's changes back (`reapply_turn`). It marks the
 * file in the reply's list of files, so the button still says so after a reload.
 */
import { idempotencyKeyFor, wsMutationRequest, wsRequest } from "@/lib/net/ws/ws-request";
import { selectRow, useSessionStore, type AssistantBlock } from "@/lib/session-store";
import type { TurnFileSummary } from "@/lib/session-store/types";
import type { Text } from "@/lib/i18n/format";
import { buildInlineEditDiff } from "./inline-edit-diff-model";

const plain = (path: string) => path.trim().replace(/\\/g, "/").replace(/^\.\//, "");
const isWhole = (path: string) => /^(?:\/|[a-z]:)/i.test(path);
/** A tool names a file by its whole path or from the folder the turn works in. */
const sameFile = (a: string, b: string) => {
  const [one, other] = [plain(a), plain(b)];
  if (one === other || isWhole(one) === isWhole(other)) return one === other;
  return isWhole(one) ? one.endsWith(`/${other}`) : other.endsWith(`/${one}`);
};
/** `README.md` ends `docs/README.md` as well: the shorter path is the one in the folder itself. */
const listed = (files: TurnFileSummary | undefined, path: string) => files?.files
  .filter((each) => sameFile(each.path, path)).sort((a, b) => a.path.length - b.path.length)[0];

/** The reply's edits after this one leave the file alone. */
export function isLastEditOf(path: string, block: AssistantBlock, blocks: readonly AssistantBlock[]): boolean {
  const at = blocks.findIndex((each) => each === block || (each.tool_call_id && each.tool_call_id === block.tool_call_id));
  return at < 0 || !blocks.slice(at + 1).some((later) => {
    const diff = later.type === "tool" ? buildInlineEditDiff(later) : null;
    return diff && !diff.statusNote && diff.sections.some((section) => sameFile(section.moveTo || section.path || "", path));
  });
}

/** Undefined for a file the list does not have. */
export function isFileUndone(files: TurnFileSummary | undefined, path: string): boolean | undefined {
  const file = listed(files, path);
  return file && Boolean(file.reverted);
}

/** The turn's history has the file's content; a list without room for every file cannot say it has not.
 *  A list joined from the parts of a restarted reply names files of other turns. */
export function canUndoFile(files: TurnFileSummary | undefined, path: string): boolean {
  if (!files || files.spansTurns) return false;
  const file = listed(files, path);
  return file ? (file.recoverability ?? "exact") === "exact" : files.file_count > files.files.length;
}

interface UndoReply {
  session_id?: string;
  msg_id?: string;
  path?: string | null;
  status?: string;
  reverted_paths?: string[];
  reapplied_paths?: string[];
  conflicts?: string[];
  errors?: string[];
}

/** Undo what the turn did to the file, or bring it back. Null once done, else why not. */
export async function undoTurnFile(
  { sessionId, viewKey, assistantMsgId, path, undo, text }:
  { sessionId: string; viewKey: string; assistantMsgId: string; path: string; undo: boolean; text: Text },
): Promise<string | null> {
  const action = undo ? "revert_turn" : "reapply_turn";
  const payload = { session_id: sessionId, msg_id: assistantMsgId, path };
  let reply: UndoReply | null;
  try {
    const key = idempotencyKeyFor(`${action}:${sessionId}`, payload);
    reply = await wsMutationRequest<UndoReply>(key, (signal) => wsRequest(
      action, { ...payload, idempotency_key: key }, `${action}_result`,
      (data) => data.session_id === sessionId && data.msg_id === assistantMsgId,
      4000, { requestId: true, signal },
    ));
  } catch {
    return text("Too many file operations are still pending.", "仍有太多文件操作未完成。");
  }
  const error = reply?.errors?.[0];
  if (!reply) return text("OpenProgram is not connected.", "OpenProgram 未连接。");
  if (reply.status === "in_progress") return text("This is already in progress.", "正在进行中。");
  if (error === "run_active" || error === "owned_actor_running") {
    return text("Wait until this conversation has finished running.", "请等这个对话运行结束。");
  }
  if (reply.conflicts?.length) {
    return text("The file was changed afterwards, so it stays as it is.", "这个文件之后又被改动过，保持原样。");
  }
  if (error === "made_beside_removed_files") {
    return text("This turn also moved or deleted files. Undo the whole turn from its list of files.",
      "这一轮还移动或删除了文件，请在本轮的文件列表里撤回整轮。");
  }
  if (error || reply.status !== "committed") return error || reply.status || text("No answer", "没有响应");

  const changed = new Set(reply.reverted_paths ?? reply.reapplied_paths);
  const store = useSessionStore.getState();
  const files = selectRow(viewKey, assistantMsgId)(store)?.turnFiles;
  if (files) {
    const named = listed(files, path);
    store.applyLocalChange(viewKey, {
      kind: "overlay_set", rowId: assistantMsgId, clear: ["until_field_matches", "until_row_gone"],
      fields: { turnFiles: { ...files, files: files.files.map(({ reverted, ...file }) =>
        (changed.has(file.path) || file.path === named?.path ? undo : reverted) ? { ...file, reverted: true } : file) } },
    });
  }
  window.dispatchEvent(new CustomEvent("turn-files-history-changed", { detail: { sessionId, assistantMsgId } }));
  return null;
}
