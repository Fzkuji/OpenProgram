/**
 * The simple view and the covering of personal information in the terminal:
 * the settings `interface.view` and `interface.hide_personal`, which
 * `/simple-view`, `/hide-personal`, the Web page and the desktop App write.
 *
 * The first frame takes them from config.json, so a restart shows no name
 * while the Worker is still being reached. After that they are read from the
 * Worker, together with the names to cover, whenever it connects or says the
 * settings changed; a failed read keeps what holds. The setting
 * `interface.language` comes with the same answer.
 */
import { createContext, useContext, useEffect, useMemo, useState } from 'react';
import { readFileSync } from 'node:fs';
import { homedir, hostname, userInfo } from 'node:os';
import { basename, join } from 'node:path';
import { personalMatcher, type PersonalMatcher } from '../../../web/lib/interface-view/personal-text.ts';
import { backendBase, backendFetch } from './backend.js';
import { followLanguage } from '../i18n.js';
import { tuiStateDir } from './stateDir.js';
import type { BackendClient } from '../ws/client.js';

export interface InterfaceView {
  simple: boolean;
  hidePersonal: boolean;
}

/** Whether the transcript and the bottom bar draw the simple view. */
export const SimpleViewContext = createContext(false);
export const useSimpleView = (): boolean => useContext(SimpleViewContext);

type SettingsAnswer = { settings?: Array<{ key: string; value?: unknown }> };

export function viewIn(answer: SettingsAnswer): InterfaceView {
  const value = (key: string) => answer.settings?.find((row) => row.key === key)?.value;
  return { simple: value('interface.view') === 'simple', hidePersonal: value('interface.hide_personal') === true };
}

/** What config.json says; the full view with nothing hidden when it cannot be read. */
export function storedView(stateDir: string = tuiStateDir()): InterfaceView {
  try {
    const saved = JSON.parse(readFileSync(join(stateDir, 'config.json'), 'utf8'))?.interface;
    return { simple: saved?.view === 'simple', hidePersonal: saved?.hide_personal === true };
  } catch {
    return { simple: false, hidePersonal: false };
  }
}

/** Names that say nothing about a person; the Worker leaves the same kind out. */
const ORDINARY = /^(user|users|root|admin|administrator|home|owner|ubuntu|localhost|desktop|server|test|work|worker)$/i;

/** The names known without the Worker: this computer's and its user's. */
function namesHere(): string[] {
  const names = [hostname(), basename(homedir())];
  try { names.push(userInfo().username); } catch { /* an account without an entry */ }
  return names.filter((name) => name.length > (/^[\x00-\x7f]*$/.test(name) ? 2 : 1) && !ORDINARY.test(name));
}

/** True for the frames after which the settings may have changed. */
export function interfaceViewMayHaveChanged(event: { type: string; topic?: unknown; data?: unknown }): boolean {
  if (event.type === 'changed') return event.topic === 'settings';
  if (event.type !== 'chat_response') return false;
  const data = event.data as { type?: unknown; command?: unknown } | undefined;
  return data?.type === 'local_command' && (data.command === 'simple-view' || data.command === 'hide-personal');
}

async function read<T>(path: string): Promise<T | null> {
  const response = await backendFetch(`${backendBase()}${path}`);
  return response.ok ? await response.json() as T : null;
}

/** The view that holds, and what finds the text to cover (null: nothing is covered). */
export function useInterfaceView(client: BackendClient): InterfaceView & { covered: PersonalMatcher | null } {
  const [view, setView] = useState<InterfaceView>(() => storedView());
  const [names, setNames] = useState<string[]>(namesHere);
  useEffect(() => {
    let live = true;
    let asked = 0;
    const refresh = async () => {
      const ticket = ++asked;
      const newest = () => live && ticket === asked;
      const answer = await read<SettingsAnswer>('/api/settings?scope=interface');
      if (!answer || !newest()) return;
      followLanguage(answer.settings?.find((row) => row.key === 'interface.language')?.value);
      const next = viewIn(answer);
      setView((now) => (now.simple === next.simple && now.hidePersonal === next.hidePersonal ? now : next));
      if (!next.hidePersonal) return;
      const known = await read<{ names?: string[] }>('/api/personal-info');
      if (known?.names && newest()) setNames(known.names);
    };
    const again = () => { void refresh().catch(() => {}); };
    const offEvents = client.on((event) => {
      if (interfaceViewMayHaveChanged(event as { type: string })) again();
    });
    const offState = client.onState((state) => { if (state === 'connected') again(); });
    return () => {
      live = false;
      offEvents();
      offState();
    };
  }, [client]);
  const covered = useMemo(() => (view.hidePersonal ? personalMatcher(names) : null), [view.hidePersonal, names]);
  return { ...view, covered };
}
