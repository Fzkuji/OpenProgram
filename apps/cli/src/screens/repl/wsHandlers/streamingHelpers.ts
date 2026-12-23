/** Readings of the frames a turn sends beside its rows. */
import { readFileSync } from 'fs';
import type { TodoItem } from '../../../components/Turn.js';
import { parseArgs } from '../../../components/tools/toolView.js';

/** The flat text a text frame adds: on the frame that opens a passage after
 *  a tool call the server names the blank line that goes before its delta. */
export const streamText = (event: { text?: string; separator?: string }): string =>
  (event.separator ?? '') + (event.text ?? '');

/** The file line an edit's new text starts on, read from the edited
 *  file; undefined when the file is not on this machine or the text is
 *  not found once. */
export function editStartLine(
  input: string | undefined,
  read: (path: string) => string = (path) => readFileSync(path, 'utf8'),
): number | undefined {
  const args = parseArgs(input);
  const path = typeof args.file_path === 'string' ? args.file_path : typeof args.path === 'string' ? args.path : '';
  const after = typeof args.new_string === 'string' ? args.new_string : '';
  if (!path || !after) return undefined;
  try {
    const text = read(path);
    const at = text.indexOf(after);
    if (at < 0 || text.indexOf(after, at + 1) >= 0) return undefined;
    return text.slice(0, at).split('\n').length;
  } catch {
    return undefined;
  }
}

/** A segment's `todos` as the steps a task call shows. */
export function todoBoard(todos: unknown): TodoItem[] {
  if (!Array.isArray(todos)) return [];
  return todos.flatMap((t) => {
    if (!t || typeof t !== 'object') return [];
    const row = t as Record<string, unknown>;
    const subject = typeof row.subject === 'string' ? row.subject : '';
    return subject ? [{ subject, status: typeof row.status === 'string' ? row.status : 'pending' }] : [];
  });
}

/** The segment of a `todos_update` frame's `changed` that the shown agent
 *  draws: the last one of its scope ("" is the conversation's own agent).
 *  A frame closing one task and starting another lists the new one last. */
export function changedTask(changed: unknown, scope = ''): { title: string; board: TodoItem[] } | null {
  if (!Array.isArray(changed)) return null;
  for (let i = changed.length - 1; i >= 0; i--) {
    const row = changed[i];
    if (!row || typeof row !== 'object') continue;
    const segment = row as Record<string, unknown>;
    if ((typeof segment.scope === 'string' ? segment.scope : '') !== scope) continue;
    return { title: typeof segment.title === 'string' ? segment.title : '', board: todoBoard(segment.todos) };
  }
  return null;
}
