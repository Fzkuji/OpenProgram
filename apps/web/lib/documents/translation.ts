/** What the Translate dialog of a document offers. */

/** The formats translate_document takes (openprogram/programs/tools/files/_translation.py). */
const TRANSLATED = /\.(docx|docm|dotx|dotm|xlsx|xlsm|xltx|xltm|pptx|pptm|potx|potm|ppsx|ppsm|pdf)$/i;
export const canTranslate = (path: string): boolean => TRANSLATED.test(path);

/** The English name, which the setting and the tool know, and the Chinese one. */
export const LANGUAGES: readonly (readonly [en: string, zh: string])[] = [
  ["English", "英语"], ["Simplified Chinese", "简体中文"], ["Traditional Chinese", "繁体中文"], ["Japanese", "日语"], ["Korean", "韩语"],
  ["German", "德语"], ["French", "法语"], ["Spanish", "西班牙语"], ["Portuguese", "葡萄牙语"], ["Italian", "意大利语"], ["Dutch", "荷兰语"],
  ["Polish", "波兰语"], ["Russian", "俄语"], ["Ukrainian", "乌克兰语"], ["Turkish", "土耳其语"], ["Arabic", "阿拉伯语"], ["Hebrew", "希伯来语"],
  ["Hindi", "印地语"], ["Indonesian", "印尼语"], ["Vietnamese", "越南语"], ["Thai", "泰语"],
];

/** The language of a kept setting as the list names it, or the words themselves; without one the interface's own. */
export function offeredLanguage(kept: string, locale: string): string {
  const said = kept.trim();
  if (!said) return locale === "zh" ? "Simplified Chinese" : "English";
  return LANGUAGES.find((names) => names.some((name) => name.toLowerCase() === said.toLowerCase()))?.[0] ?? said;
}
