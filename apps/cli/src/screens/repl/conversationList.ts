/**
 * The conversations /resume lists: kept current by the server's frames, and
 * put in the sidebar's order, by computer and project, the ones that wait
 * for the user first.
 */
import type { WsEnvelope } from '../../ws/client.js';
import type { PickerItem, PickerMark } from '../../components/Picker.js';
import type { PastConversation } from './types.js';
import { tr } from '../../i18n.js';

export type ConversationState = 'needs_input' | 'failed' | 'working' | 'unread' | 'idle';

export interface ConversationList {
  rows: PastConversation[];
  running: ReadonlySet<string>;
  /** Computers other than this one, by id. */
  machines: ReadonlyMap<string, { name: string; away: boolean }>;
}

export const EMPTY_LIST: ConversationList = { rows: [], running: new Set(), machines: new Map() };
const LOCAL = 'local';

/** The list after one frame: the same object when the frame changes nothing in it. */
export function applyListFrame(list: ConversationList, ev: WsEnvelope): ConversationList {
  const frame = ev as { type: string; session_id?: string; data?: unknown; broadcast?: boolean; append?: boolean };
  const data = (frame.data ?? {}) as Record<string, unknown>;
  switch (frame.type) {
    case 'sessions_list': {
      const rows = (frame.data ?? []) as PastConversation[];
      if (!frame.broadcast && !frame.append) return { ...list, rows };
      // A broadcast holds the first page only: the rest stays as it was.
      const fresh = new Map(rows.map((row) => [row.id, row]));
      return { ...list, rows: [...rows, ...list.rows.filter((row) => !fresh.has(row.id))] };
    }
    case 'session_updated': {
      const id = (data.id ?? data.session_id) as string | undefined;
      if (!id) return list;
      const at = list.rows.findIndex((row) => row.id === id);
      // A patch for a conversation that is not listed holds too little to show.
      if (at < 0) return data.title ? { ...list, rows: [{ ...data, id }, ...list.rows] } : list;
      const rows = [...list.rows];
      rows[at] = { ...rows[at], ...data, id };
      return { ...list, rows };
    }
    case 'session_deleted': {
      const id = frame.session_id ?? data.session_id;
      const rows = list.rows.filter((row) => row.id !== id);
      return rows.length === list.rows.length ? list : { ...list, rows };
    }
    case 'running_sessions': {
      const states = (data.sessions ?? []) as Array<{ session_id?: string }>;
      return { ...list, running: new Set(states.flatMap((state) => state.session_id ?? [])) };
    }
    case 'running_task':
    case 'running_task_clear': {
      const id = data.session_id as string | undefined;
      const on = frame.type === 'running_task';
      if (!id || list.running.has(id) === on) return list;
      const running = new Set(list.running);
      if (on) running.add(id); else running.delete(id);
      return { ...list, running };
    }
    case 'app_activity': {
      const id = data.session_id as string | undefined;
      const at = list.rows.findIndex((row) => row.id === id);
      if (at < 0) return list;
      const rows = [...list.rows];
      rows[at] = { ...rows[at], app_activity: data.activity ?? null };
      return { ...list, rows };
    }
    case 'machines': {
      const items = (data.items ?? []) as Array<{ id: string; name: string; status?: { state?: string } }>;
      return { ...list, machines: new Map(items.filter(({ id }) => id !== LOCAL).map(({ id, name, status }) =>
        [id, { name, away: status?.state === 'disconnected' || status?.state === 'error' }])) };
    }
    default:
      return list;
  }
}

/** The state a conversation's mark shows in every client. */
export function conversationState(row: PastConversation, running: ReadonlySet<string>): ConversationState {
  if (row.status === 'needs_input') return 'needs_input';
  if ((row.id && running.has(row.id)) || row.app_activity) return 'working';
  if (row.unread) return row.status === 'failed' ? 'failed' : 'unread';
  return 'idle';
}

const MARKS: Record<ConversationState, PickerMark> = {
  needs_input: { glyph: '!', tone: 'warning', get word() { return tr('needs you', '需要你处理'); } },
  failed: { glyph: '✕', tone: 'error', word: 'failed' },
  working: { glyph: '◐', tone: 'success', word: 'running' },
  unread: { glyph: '●', tone: 'primary', word: 'unread' },
  idle: { glyph: '·', tone: 'muted' },
};

export function ago(then: number, now: number): string {
  const seconds = Math.max(0, now - then);
  for (const [size, unit] of [[604800, 'w'], [86400, 'd'], [3600, 'h'], [60, 'm']] as const) {
    if (seconds >= size) return `${Math.floor(seconds / size)}${unit}`;
  }
  return tr('now', '刚刚');
}

/** The picker's rows: "Needs you" from every computer, then each computer's
 *  projects, the latest used first. A conversation is listed once. */
export function conversationItems(list: ConversationList, now: number): PickerItem<string>[] {
  const at = (row: PastConversation) => row.updated_at || row.created_at || 0;
  const rows = list.rows.filter((row) => row.id && !row.archived).sort((a, b) => at(b) - at(a));
  const several = rows.some((row) => row.machine_id && row.machine_id !== LOCAL);
  const groups = new Map<string, { machine: string; items: PickerItem<string>[] }>();
  const urgent: PickerItem<string>[] = [];
  for (const row of rows) {
    const state = conversationState(row, list.running);
    const machine = row.machine_id || LOCAL;
    const known = list.machines.get(machine);
    const computer = machine === LOCAL ? tr('This computer', '本机') : `${known?.name ?? machine}${known?.away ? tr(' (not connected)', '（未连接）') : ''}`;
    const place = [several ? computer : '', row.project || tr('No project', '无项目')].filter(Boolean).join(' › ');
    const source = row.channel ? `[${row.channel}${row.peer_display ? `:${row.peer_display}` : ''}] ` : '';
    const needsUser = state === 'needs_input' || state === 'failed';
    const mark = MARKS[state];
    const item: PickerItem<string> = {
      label: `${source}${row.title || row.id}`.replace(/\s+/g, ' '),
      description: [mark.word, needsUser ? place : '', ago(at(row), now)].filter(Boolean).join(' · '),
      value: row.id!,
      mark,
      section: needsUser ? tr('Needs you', '需要你处理') : place,
      // Typing finds a conversation by its project, computer and id too.
      keywords: `${place} ${row.id}`,
    };
    if (needsUser) { urgent.push(item); continue; }
    const group = groups.get(place);
    if (group) group.items.push(item); else groups.set(place, { machine, items: [item] });
  }
  const order = [LOCAL, ...list.machines.keys()];
  const rank = (machine: string) => { const index = order.indexOf(machine); return index < 0 ? order.length : index; };
  // A stable sort: within a computer the projects keep the order they were last used in.
  return [...urgent, ...[...groups.values()].sort((a, b) => rank(a.machine) - rank(b.machine)).flatMap(({ items }) => items)];
}
