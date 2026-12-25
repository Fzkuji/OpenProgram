/**
 * The line about a turn that waits for a permission of the operating system,
 * screen recording for example. It is granted in the App or in the system's
 * own settings; the Worker sees the grant and the turn goes on by itself.
 */
import { useEffect, useState } from 'react';
import { onWorkerChange, plainText, workerJson } from '../../utils/workerApi.js';
import type { BackendClient } from '../../ws/client.js';
import { tr } from '../../i18n.js';

interface Wait { required_capabilities?: string[]; target_app?: string | null }
interface Capability { id?: string; status?: string; label?: string; settings_label?: string }

/** The line above the input; "" when nothing waits. */
export function systemAccessText(waits: Wait[], capabilities: Capability[]): string {
  if (!waits.length) return '';
  const named = new Map(capabilities.map((row) => [row.id, row]));
  const missing = [...new Set(waits.flatMap((wait) => wait.required_capabilities ?? []))]
    .filter((id) => named.get(id)?.status !== 'granted')
    .map((id) => plainText(named.get(id)?.settings_label || named.get(id)?.label || id, 80));
  if (!missing.length) return tr('System permission granted · the reply goes on in a moment', '已授予系统权限 · 回复即将继续');
  const app = plainText(waits.find((wait) => wait.target_app)?.target_app, 80);
  return tr(`Waiting for a system permission${app ? tr(` to use ${app}`, `（用于使用 ${app}）`) : ''}: ${missing.join(', ')}`, `正在等待系统权限${app ? tr(` to use ${app}`, `（用于使用 ${app}）`) : ''}：${missing.join(', ')}`)
    + tr(' · on the computer that runs OpenProgram, allow it in Settings → Permissions of the App; the reply then goes on by itself', ' · 请在运行 OpenProgram 的电脑上，于 App 的“设置 → 权限”中允许；之后回复会自动继续');
}

export function useSystemAccessWaits(client: BackendClient, sessionId: string | undefined): string {
  const [line, setLine] = useState('');
  useEffect(() => {
    setLine('');
    if (!sessionId) return;
    const controller = new AbortController();
    const { signal } = controller;
    let latest = 0;
    const read = async () => {
      const mine = ++latest;
      try {
        const { waits } = await workerJson<{ waits?: Wait[] }>(
          `/api/system/access/waits?session_id=${encodeURIComponent(sessionId)}`, { signal });
        const open = Array.isArray(waits) ? waits : [];
        // The names are read only when something waits; without them the line shows the ids.
        const report = open.length
          ? await workerJson<{ capabilities?: Capability[] }>('/api/system/access', { signal }).catch(() => null) : null;
        if (!signal.aborted && mine === latest) setLine(systemAccessText(open, report?.capabilities ?? []));
      } catch { /* the next frame or connection reads again */ }
    };
    void read();
    const off = client.on((frame) => {
      const { type, data } = frame as { type: string; data?: { session_id?: string } };
      if (type.startsWith('system_access.') && data?.session_id === sessionId) void read();
    });
    const offChange = onWorkerChange(client, 'system_access.waits', () => { void read(); });
    return () => { controller.abort(); off(); offChange(); };
  }, [client, sessionId]);
  return line;
}
