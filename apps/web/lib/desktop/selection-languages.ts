// one language in this file: each language names itself
/** The languages "Translate" of the toolbar for selected text offers, by the English name the model is told. */
export const SELECTION_LANGUAGES: readonly { value: string; label: string }[] = [
  { value: "English", label: "English" },
  { value: "Simplified Chinese", label: "简体中文" },
  { value: "Traditional Chinese", label: "繁體中文" },
  { value: "Japanese", label: "日本語" },
  { value: "Korean", label: "한국어" },
  { value: "Spanish", label: "Español" },
  { value: "French", label: "Français" },
  { value: "German", label: "Deutsch" },
  { value: "Portuguese", label: "Português" },
  { value: "Italian", label: "Italiano" },
  { value: "Dutch", label: "Nederlands" },
  { value: "Polish", label: "Polski" },
  { value: "Ukrainian", label: "Українська" },
  { value: "Russian", label: "Русский" },
  { value: "Turkish", label: "Türkçe" },
  { value: "Arabic", label: "العربية" },
  { value: "Hindi", label: "हिन्दी" },
  { value: "Indonesian", label: "Bahasa Indonesia" },
  { value: "Thai", label: "ไทย" },
  { value: "Vietnamese", label: "Tiếng Việt" },
];

const CODES: Record<string, string> = {
  en: "English", zh: "Simplified Chinese", ja: "Japanese", ko: "Korean", es: "Spanish", fr: "French", de: "German",
  pt: "Portuguese", it: "Italian", nl: "Dutch", pl: "Polish", uk: "Ukrainian", ru: "Russian", tr: "Turkish",
  ar: "Arabic", hi: "Hindi", id: "Indonesian", th: "Thai", vi: "Vietnamese",
};

function ofCode(code: string): string | undefined {
  return /^zh-(tw|hk|mo|hant)/i.test(code) ? "Traditional Chinese" : CODES[code.toLowerCase().split("-")[0]!];
}

/**
 * `language`: what a translation is written in, the chosen one or the interface's. `other`: what text that already is
 * in that language is translated into: English, or for English the first other language of the system.
 */
export function translationLanguages(chosen: string, locale: string, system: readonly string[]): { language: string; other: string } {
  const language = chosen || ofCode(locale) || "English";
  if (language !== "English") return { language, other: "English" };
  const other = system.map(ofCode).find((name) => name && name !== "English");
  return { language, other: other ?? "Simplified Chinese" };
}
