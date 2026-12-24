import { useSyncExternalStore } from 'react';
import { readFileSync } from 'fs';
import { join } from 'path';
import { readCliConfig } from './utils/cliConfig.js';
import { tuiStateDir } from './utils/stateDir.js';

/**
 * The language of the terminal interface: English or Chinese.
 *
 * Every text is written where it is used, in both languages, as in the web
 * client: `tr('Stopped.', '已停止。')`. `tests/rendering/translation.test.ts`
 * lists the texts that have no translation. A constant that holds text is a
 * getter, so that it follows a change of the language.
 *
 * Which one holds: `OPENPROGRAM_LANG` for one start, else the setting
 * `interface.language`, which the command line shares, else the computer's.
 * `utils/languageSetting.ts` writes the setting. The Worker is told the
 * language with every connection and answers in it; what an agent or a tool
 * wrote stays in its own.
 */
export type Language = 'en' | 'zh';
export type LanguageSetting = Language | 'auto';

export const LANGUAGES: readonly LanguageSetting[] = ['auto', 'en', 'zh'];

const asLanguage = (value: string | undefined): Language | undefined => {
  const name = (value ?? '').trim().toLowerCase().replace('_', '-').split(/[-.@]/)[0];
  return name === 'zh' || name === 'en' ? name : undefined;
};

/** The language the computer is set to, English when it is another one. */
export function systemLanguage(env: NodeJS.ProcessEnv = process.env): Language {
  // POSIX locales come first where they are set; Windows and most terminals
  // on macOS tell the language only through the system's own setting.
  const posix = [env['LC_ALL'], env['LC_MESSAGES'], env['LANG']].find(
    (value) => value && !/^(C|POSIX)(\.|$)/i.test(value));
  if (posix) return asLanguage(posix) ?? 'en';
  return asLanguage(Intl.DateTimeFormat().resolvedOptions().locale) ?? 'en';
}

/** The setting on disk. What an earlier version kept for this interface alone counts until the setting is written. */
function stored(): LanguageSetting {
  try {
    const saved = JSON.parse(readFileSync(join(tuiStateDir(), 'config.json'), 'utf8'))?.interface?.language as unknown;
    if (typeof saved === 'string') return asLanguage(saved) ?? 'auto';
  } catch { /* no config yet, or one the Worker reports */ }
  return asLanguage(readCliConfig().language) ?? 'auto';
}

/** The language named for this start alone. */
const named = (): Language | undefined =>
  asLanguage(process.env['OPENPROGRAM_LANG']) ?? asLanguage(process.env['OPENPROGRAM_LANGUAGE']);

let setting: LanguageSetting | undefined;
let current: Language | undefined;
let chosenHere = false;
const listeners = new Set<() => void>();

const resolve = (): Language => {
  setting ??= named() ?? stored();
  return setting === 'auto' ? systemLanguage() : setting;
};

export const language = (): Language => (current ??= resolve());
export const languageSetting = (): LanguageSetting => { language(); return setting ?? 'auto'; };

function hold(next: LanguageSetting): void {
  setting = next;
  current = next === 'auto' ? systemLanguage() : next;
  listeners.forEach((listener) => listener());
}

/** Changes the language of this interface now. */
export function setLanguage(next: LanguageSetting): void {
  chosenHere = true;
  hold(next);
}

/** Takes the setting the Worker reports, unless this start was given its own language. */
export function followLanguage(value: unknown): void {
  if (named() && !chosenHere) return;
  const next = asLanguage(typeof value === 'string' ? value : undefined) ?? stored();
  if (next !== languageSetting()) hold(next);
}

const subscribe = (listener: () => void) => {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
};

/** Draws the component again when the language changes. */
export const useLanguage = (): Language => useSyncExternalStore(subscribe, language);

/** One text in the interface's language. */
export const tr = (en: string, zh: string): string => (language() === 'zh' ? zh : en);

/** The language's own name, or "Automatic" with the one it stands for. */
export const languageName = (value: LanguageSetting): string =>
  value === 'en' ? 'English' : value === 'zh' ? '中文'
    : `${tr('Automatic', '自动')} (${systemLanguage() === 'zh' ? '中文' : 'English'})`;
