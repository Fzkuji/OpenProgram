import { randomUUID } from 'node:crypto';
import { useCallback, useEffect, useRef, useState } from 'react';
import type { Dispatch, SetStateAction } from 'react';
import type { BackendClient, SessionLoadedEnvelope } from '../../ws/client.js';
import { DEFAULT_PERMISSION_MODE, type PermissionMode } from './types.js';
import { tr } from '../../i18n.js';

type Branch = string | null;
type Snapshot = { mode: PermissionMode; version: number };

/** How long a change of the mode waits for the Worker's answer. */
const WRITE_TIMEOUT_MS = 4000;

/** The settings commands name the branch shown here, whatever another client selects. */
const target = (branch: Branch) => (branch ? { branch_id: branch } : {});

/**
 * The permission mode of the branch shown, changed only once the Worker
 * confirms it.
 *
 * A version counts the changes of one branch, so each branch keeps its own
 * and two of them are never compared. A conversation the Worker does not have
 * yet has no version: it shows the mode the Worker would start it in, and one
 * picked for it is a choice, which its first message carries.
 */
export function usePermissionSetting(
  client: BackendClient, sessionId: string | undefined, mode: PermissionMode,
  setMode: Dispatch<SetStateAction<PermissionMode>>, report: (text: string) => void,
  /** The confirmed selection; undefined while a branch is being read. */
  selectedBranch: () => Branch | undefined,
) {
  const current = useRef(mode);
  current.current = mode;
  const reportRef = useRef(report);
  reportRef.current = report;
  const selection = useRef(selectedBranch);
  selection.current = selectedBranch;
  const snapshots = useRef(new Map<Branch, Snapshot>());
  const unstored = useRef(false);
  // Kept until the Worker reports the conversation's own mode: a first
  // message that was refused is sent again with the same choice.
  const choice = useRef<{ session: string | undefined; mode: PermissionMode } | null>(null);
  // The Worker answers a write to its sender and also broadcasts it. The
  // prefix tells this terminal's retired requests from another client's.
  const [prefix] = useState(() => `permission-${randomUUID()}-`);
  const readId = useRef<string | undefined>(undefined);
  const pending = useRef<{ id: string; branch: Branch; timer: ReturnType<typeof setTimeout>; wanted: PermissionMode } | null>(null);

  const settleWrite = useCallback(() => {
    const write = pending.current;
    if (write) clearTimeout(write.timer);
    pending.current = null;
    return write;
  }, []);
  /** Ends what the branch left behind still waits for. */
  const retirePermission = useCallback(() => {
    readId.current = undefined;
    settleWrite();
  }, [settleWrite]);
  const restore = useCallback((branch: Branch, next?: PermissionMode | null, version?: number) => {
    if (!next || version === undefined || !Number.isSafeInteger(version) || version < 0) return;
    const prior = snapshots.current.get(branch);
    const snapshot = prior && prior.version > version ? prior : { mode: next, version };
    snapshots.current.set(branch, snapshot);
    unstored.current = false;
    choice.current = null;
    current.current = snapshot.mode;
    setMode(snapshot.mode);
  }, [setMode]);
  const write = useCallback((session: string, branch: Branch, next: PermissionMode, version: number) => {
    const id = prefix + randomUUID();
    const timer = setTimeout(() => {
      if (pending.current?.id !== id) return;
      pending.current = null;
      reportRef.current(tr('Permission update was not confirmed. Reconnect and retry.', '权限更改未得到确认。请重新连接后重试。'));
    }, WRITE_TIMEOUT_MS);
    timer.unref?.();
    pending.current = { id, branch, timer, wanted: next };
    if (!client.sendNow({ action: 'set_permission', session_id: session, mode: next, expected_version: version,
      request_id: id, ...(branch ? { branch_id: branch } : { expected_branch_id: null }) })) {
      settleWrite();
      reportRef.current(tr('Permission update was not sent. Check the connection.', '权限更改未发送。请检查连接。'));
    }
  }, [client, prefix, settleWrite]);

  useEffect(() => {
    snapshots.current.clear();
    unstored.current = false;
    if (choice.current && choice.current.session !== sessionId) choice.current = null;
    if (!sessionId) setMode(DEFAULT_PERMISSION_MODE);
    // Without an id the Worker answers with the default mode alone.
    const asked = sessionId ?? '';
    let alive = true;
    const read = () => {
      const branch = alive ? selection.current() : undefined;
      if (branch === undefined) return;
      const id = prefix + randomUUID();
      readId.current = id;
      if (!client.sendNow({ action: 'set_permission', session_id: asked, request_id: id, ...target(branch) })) {
        readId.current = undefined;
      }
    };
    const unsubscribe = client.on((event) => {
      // The admission binds a new conversation to its branch in a listener
      // that may run after this one.
      if (event.type === 'chat_ack' && event.data.session_id === asked) queueMicrotask(read);
      if (event.type === 'error' || event.type === 'action_error' || event.type === 'operation_error') {
        const problem = event.type === 'error' ? event : event.data;
        if (problem?.action !== 'set_permission' || problem.session_id !== asked
          || typeof problem.request_id !== 'string') return;
        const branch = selection.current();
        if (branch === undefined || ('branch_id' in problem && problem.branch_id !== branch)) return;
        if (problem.request_id === readId.current) {
          readId.current = undefined;
          if (event.type !== 'error') {
            reportRef.current(tr('Could not read the permission settings.', '无法读取权限设置。'));
          }
          return;
        }
        // The Worker can omit the branch on refusal. Match the branch we
        // actually wrote, even when this session now has a different one.
        if (pending.current?.id !== problem.request_id || pending.current.branch !== branch) return;
        settleWrite();
        const code = event.type === 'error' ? event.error : event.data?.code;
        if (code === 'forbidden') {
          reportRef.current(tr('Permission update refused: this client is not authorized to change it.', '权限更改被拒绝：此客户端无权更改。'));
        } else if (code === 'worker_stopping' || code === 'ui_verification_active' || code === 'unknown_action') {
          reportRef.current(tr('Permission update refused.', '权限更改被拒绝。'));
        } else {
          // A handler may have failed after the change. Ask what applies
          // now, without sending either the original or a queued choice.
          reportRef.current(code === 'disk_full'
            ? tr('Permission update not confirmed. The disk is full. Check /storage.', '权限更改未确认。磁盘已满，请查看 /storage。')
            : tr('Permission update was not confirmed.', '权限更改未得到确认。'));
          read();
        }
        return;
      }
      if (event.type !== 'permission_changed' || event.data.session_id !== asked) return;
      const branch = selection.current();
      if (branch === undefined) return;
      const value = event.data;
      const id = value.request_id;
      const ownRead = !!id && id === readId.current;
      const ownWrite = !!id && id === pending.current?.id;
      if (id?.startsWith(prefix) && !ownRead && !ownWrite) {
        // The answer came after its wait had ended. It changes nothing by
        // itself, but the Worker may have applied the write.
        if (value.branch_id === branch && !value.error
          && (value.version ?? -1) > (snapshots.current.get(branch)?.version ?? -1)) read();
        return;
      }
      if (ownRead) readId.current = undefined;
      if (ownWrite && (pending.current?.branch !== branch
        || (value.branch_id !== undefined && value.branch_id !== branch))) return;
      const answered = ownWrite ? settleWrite() : null;
      if (value.error) {
        if (!ownRead && !ownWrite) return;
        if (value.default_mode && branch === null) {
          unstored.current = true;
          if (!choice.current) setMode(value.default_mode);
        } else reportRef.current(tr(`Permission update: ${value.error}`, `权限更改：${value.error}`));
      }
      // Another window can change a branch that is not shown here, and a
      // change that names none says nothing about this one.
      if (value.branch_id === undefined) {
        if (!value.error) read();
        return;
      }
      if (value.branch_id !== branch) return;
      restore(branch, value.mode, value.version);
      const now = snapshots.current.get(branch);
      // Pressed again before the answer: go on to the mode asked for last.
      if (answered && !value.error && now && answered.wanted !== now.mode) {
        write(asked, branch, answered.wanted, now.version);
      }
    });
    const unsubscribeState = client.onState((state) => {
      if (state === 'connected') read();
      else retirePermission();
    });
    return () => {
      alive = false;
      unsubscribe();
      unsubscribeState();
      retirePermission();
    };
  }, [client, sessionId, setMode, prefix, restore, retirePermission, settleWrite, write]);

  const setPermissionMode = useCallback((value: SetStateAction<PermissionMode>) => {
    const branch = selection.current();
    const snapshot = branch === undefined ? undefined : snapshots.current.get(branch);
    const pick = (from: PermissionMode) => (typeof value === 'function' ? value(from) : value);
    if (!sessionId || (branch === null && unstored.current)) {
      const mode = pick(current.current);
      choice.current = { session: sessionId, mode };
      current.current = mode;
      setMode(mode);
      return;
    }
    if (pending.current) { pending.current.wanted = pick(pending.current.wanted); return; }
    if (client.getState() !== 'connected' || branch === undefined || !snapshot) {
      reportRef.current(tr('Permission settings are unavailable. Reconnect or wait for session loading.', '权限设置不可用。请重新连接，或等待对话加载。'));
      return;
    }
    write(sessionId, branch, pick(snapshot.mode), snapshot.version);
  }, [client, sessionId, setMode, write]);
  return {
    setPermissionMode, retirePermission,
    /** The conversation begun here got its id; what was picked for it stays. */
    assignSession(session: string) {
      if (choice.current && choice.current.session === undefined) choice.current.session = session;
    },
    restorePermission(data: SessionLoadedEnvelope['data']) {
      const branch = selection.current();
      if (data.id !== sessionId || branch === undefined || branch !== data.active_branch_id) return;
      restore(branch, data.permission_mode ?? data.settings?.permission_mode,
        data.permission_version ?? data.settings?.permission_version);
    },
    permissionForSubmit: (session: string): PermissionMode | 'inherit' =>
      choice.current?.session === session ? choice.current.mode : 'inherit',
  };
}
