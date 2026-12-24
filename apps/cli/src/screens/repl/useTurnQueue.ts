/** Queues are scoped to the conversation and selected branch. Taking a
 * parked draft back for editing is the only way to submit it again. */
import { useEffect, useRef, useState } from 'react';
import { EditorDrafts } from '../../utils/draftStore.js';
import type { ChatCommand } from '../../ws/wire.generated.js';
import { enqueue, type QueuedMessage } from '../../utils/messageQueue.js';
import type { PendingAttachment } from '../../utils/attachments.js';
import type { DeliveryIssue } from './turnLifecycle.js';

type Queue = QueuedMessage[];
// An unread view (undefined) and a branchless destination (null) must
// never share an editor after an interrupted switch.
const key = (sid?: string, branch?: string | null) =>
  JSON.stringify(branch === null ? [sid] : [sid, branch]);

function unchangedRetry(row: QueuedMessage | undefined, text: string, files: PendingAttachment[]) {
  if (row?.text === text && row.attachments.length === files.length
    && files.every((file, i) => file === row.attachments[i])) return row.retry;
}

export function useTurnQueue(sid?: string) {
  const branches = useRef(new Map<string, string | null>());
  const [queues, setQueues] = useState<Record<string, Queue>>({});
  const scope = (session?: string) => key(session, session && branches.current.get(session));
  const selected = scope(sid);
  // An asynchronous slash command retains the selection at invocation.
  // Resolve its provisional branch once, never against a subsequent checkout.
  const firstBranch = useRef(new Map<string, string>());
  const unresolved = useRef(new Map<string, string | null>());
  const checkoutStarted = () => {
    // The choice belongs to this queue, even if this socket closes
    // before it can report which branch the Worker selected.
    if (sid && !branches.current.has(sid)) unresolved.current.set(key(sid), null);
  };
  const original = (view = selected) => firstBranch.current.get(view) ?? view;
  const ownerFor = (view = selected) => {
    const source = original(view);
    return unresolved.current.get(source) ?? source;
  };
  const stillSelected = () => original() === scope(sid);
  const [drafts] = useState(() => new EditorDrafts());
  const edits = useRef(new Map<string, QueuedMessage>());
  const edit = (row?: QueuedMessage) => {
    if (row?.retry) edits.current.set(selected, row);
    else edits.current.delete(selected);
  };
  const editedRetry = (text: string, files: PendingAttachment[]) =>
    unchangedRetry(edits.current.get(original()), text, files);
  const takeEdit = (text: string, files: PendingAttachment[]) => {
    const retry = editedRetry(text, files);
    edits.current.delete(original());
    return retry;
  };
  useEffect(() => {
    if (!sid) return;
    const previous = [key(sid), key(sid, null)].find(view => unresolved.current.get(view) === selected);
    if (!previous) return;
    // The outgoing editor saves on unmount, after the checkout event.
    // Recover its final keystrokes as a held row, outside the new editor.
    const { text, files } = drafts.open(previous);
    if (!text) return;
    const row = enqueue([], text, files)[0]!;
    row.delivery = 'unassigned';
    row.retry = unchangedRetry(edits.current.get(previous), text, files);
    edits.current.delete(previous);
    drafts.save(previous, '', []);
    setQueues(all => ({ ...all, [selected]: [row, ...(all[selected] ?? [])] }));
  }, [drafts, selected, sid]);
  // Unconfirmed sends are edited under their original branch key only.
  const [returnedByView, setReturned] = useState<Record<string, Queue>>({});
  const returned = returnedByView[selected];
  /** Put messages into the editor of `session`, of the next new
   *  conversation for null. */
  const giveBack = (items: Queue, session: string | null | undefined = sid) => {
    const owner = scope(session ?? undefined);
    if (items[0]?.retry) edits.current.set(owner, items[0]);
    setReturned(all => ({ ...all, [owner]: [...(all[owner] ?? []), ...items] }));
  };
  const clearReturned = () => setReturned(all => ({ ...all, [selected]: [] }));
  const queued = queues[selected] ?? [];
  const setQueued = (update: Queue | ((before: Queue) => Queue)) => {
    const owner = ownerFor();
    setQueues(all => ({ ...all, [owner]: typeof update === 'function' ? update(all[owner] ?? []) : update }));
  };
  const park = (text: string, files: PendingAttachment[], previous?: QueuedMessage, compare = previous?.compare) => {
    const retry = previous ? previous.retry : takeEdit(text, files);
    const row = enqueue([], text, files)[0]!;
    if (retry) row.retry = retry;
    if (compare) row.compare = compare;
    if (unresolved.current.has(original())) row.delivery = 'unassigned';
    setQueued(q => [...q, row]);
  };
  /** Reserve an in-flight command in its originating view. Editing or
   * deleting it removes that id, so a slow response cannot reinsert it. */
  const renderCommand = (text: string, files: PendingAttachment[], previous?: QueuedMessage) => {
    if (!previous) edits.current.delete(original());
    const row = previous ?? enqueue([], text, files)[0]!;
    const pending = { ...row, rendering: true };
    setQueued(q => previous ? [pending, ...q] : [...q, pending]);
    return (rendered?: string) => {
      setQueued(q => q.map(item => {
        if (item.id !== row.id || !item.rendering) return item;
        if (!rendered) return { ...item, rendering: false, delivery: item.delivery ?? 'refused' };
        // A template can omit arguments. Keep explicitly placed files even
        // then, so buildOutgoing can resolve each placeholder exactly once.
        const missing = files.map(file => file.label).filter(label => !rendered.includes(label));
        return { ...item, rendering: false, command: text, text: [rendered, ...missing].join(' ') };
      }));
    };
  };
  const transfer = (previous: string, next: string, unassigned = false) => {
    setQueues(all => {
      if (!all[previous]) return { ...all };
      const rows = unassigned
        ? all[previous]!.map(row => row.delivery ? row : { ...row, delivery: 'unassigned' as const })
        : all[previous]!;
      const changed = { ...all, [next]: [...(all[next] ?? []), ...rows] };
      delete changed[previous];
      return changed;
    });
  };
  const assignSession = (session: string) => {
    branches.current.set(session, null);
    transfer(key(), scope(session));
  };
  const selectBranch = (session: string, branch: unknown, source: 'read' | 'checkout' | 'admission') => {
    if (branch !== null && (typeof branch !== 'string' || !branch)) return;
    const previous = scope(session);
    const destination = branch;
    const current = branches.current.get(session);
    // After a lost draft acknowledgement, a read names the current branch.
    // Only admission can establish which branch received the original text.
    const switching = source === 'checkout' || unresolved.current.has(previous)
      || (current === null && source === 'read' && !!destination);
    if (current === destination || (current && !destination && !switching)) return;
    const first = current === undefined || current === null;
    branches.current.set(session, destination);
    // Before the first read a draft is already associated with the
    // conversation. Once identified, never transfer rows between branches.
    if (first) {
      const next = scope(session);
      if (switching) {
        // A switch identifies the destination only. Offer any unassigned
        // work for manual editing without authorizing it on this branch.
        unresolved.current.set(previous, next);
        transfer(previous, next, true);
        return;
      }
      // A delayed command may have started before the empty draft was read.
      const unread = key(session);
      if (firstBranch.current.get(unread) === previous) firstBranch.current.set(unread, next);
      firstBranch.current.set(previous, next);
      drafts.identifyBranch(previous, next);
      const editing = edits.current.get(previous);
      if (editing) {
        edits.current.delete(previous);
        edits.current.set(next, editing);
      }
      transfer(previous, next);
    } else setQueues(all => ({ ...all }));
  };
  const recover = (request: ChatCommand, text: string, files: PendingAttachment[]) => {
    const session = request.session_id ?? undefined;
    const view = scope(session);
    return (issue: DeliveryIssue) => {
      const owner = ownerFor(view);
      const row = enqueue([], text, files)[0]!;
      row.delivery = issue;
      if (issue === 'unconfirmed') row.retry = request;
      if (request.compare) row.compare = request.compare;
      setQueues(all => ({ ...all, [owner]: [row, ...(all[owner] ?? [])] }));
    };
  };
  const expectedBranch = (session = sid) => session ? branches.current.get(session) : null;
  return { selected, newDraft: key(), returned, giveBack, clearReturned, stillSelected, expectedBranch, queued, setQueued, recover, checkoutStarted, selectBranch, assignSession,
    edit, editedRetry, takeEdit, park, renderCommand, drafts };
}
