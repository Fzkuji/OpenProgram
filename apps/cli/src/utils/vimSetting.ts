/**
 * Whether the prompt input edits like Vim: the Worker's `editor.vim_mode`
 * setting, which `/vim` writes. Read when the socket connects, when the
 * Worker says the config changed (a `changed` frame for `settings`), and
 * when a `/vim` reply arrives, so the input follows a toggle made here, in
 * the Web composer or with `openprogram config set`.
 */
import { useEffect, useState } from 'react';
import { backendBase, backendFetch } from './backend.js';
import type { BackendClient } from '../ws/client.js';

export const VIM_SETTING = 'editor.vim_mode';

type SettingsAnswer = { settings?: Array<{ key: string; value?: unknown }> };

export function vimEnabledIn(answer: SettingsAnswer | null | undefined): boolean {
  return answer?.settings?.find((row) => row.key === VIM_SETTING)?.value === true;
}

/** True for the frames after which the setting may have changed. */
export function vimSettingMayHaveChanged(event: { type: string; topic?: unknown; data?: unknown }): boolean {
  if (event.type === 'changed') return event.topic === 'settings';
  if (event.type !== 'chat_response') return false;
  const data = event.data as { type?: unknown; command?: unknown } | undefined;
  return data?.type === 'local_command' && data.command === 'vim';
}

export function useVimSetting(client: BackendClient): boolean {
  const [enabled, setEnabled] = useState(false);
  useEffect(() => {
    let live = true;
    let asked = 0;
    const read = () => {
      const ticket = ++asked;
      void backendFetch(`${backendBase()}/api/settings?scope=editor`)
        .then(async (response) => (response.ok ? await response.json() as SettingsAnswer : null))
        .then((answer) => {
          // Only the newest read decides; a failed read keeps what is shown.
          if (live && ticket === asked && answer) setEnabled(vimEnabledIn(answer));
        })
        .catch(() => {});
    };
    const offEvents = client.on((event) => {
      if (vimSettingMayHaveChanged(event as { type: string })) read();
    });
    const offState = client.onState((state) => { if (state === 'connected') read(); });
    return () => {
      live = false;
      offEvents();
      offState();
    };
  }, [client]);
  return enabled;
}
