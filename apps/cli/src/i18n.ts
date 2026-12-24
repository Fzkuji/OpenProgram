import { useSyncExternalStore } from 'react';
import { readCliConfig, writeCliConfig } from './utils/cliConfig.js';

/**
 * The language of the terminal interface: English or Chinese.
 *
 * Every text is written where it is used, in both languages, as in the web
 * client: `tr('Stopped.', '已停止。')`. `tests/rendering/translation.test.ts`
 * lists the texts that have no translation. A constant that holds text is a
 * getter, so that it follows a change of the language.
 *
 * What an agent, a tool or the Worker wrote stays in its own language.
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

const stored = (): LanguageSetting => asLanguage(readCliConfig().language) ?? 'auto';

let setting: LanguageSetting | undefined;
let current: Language | undefined;
const listeners = new Set<() => void>();

const resolve = (): Language => {
  // For one start: OPENPROGRAM_LANGUAGE=zh openprogram
  const once = asLanguage(process.env['OPENPROGRAM_LANGUAGE']);
  setting ??= once ?? stored();
  return setting === 'auto' ? systemLanguage() : setting;
};

export const language = (): Language => (current ??= resolve());
export const languageSetting = (): LanguageSetting => { language(); return setting ?? 'auto'; };

/** Changes the language now, and for the next starts. */
export function setLanguage(next: LanguageSetting): void {
  setting = next;
  current = next === 'auto' ? systemLanguage() : next;
  writeCliConfig({ language: next === 'auto' ? undefined : next });
  listeners.forEach((listener) => listener());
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
