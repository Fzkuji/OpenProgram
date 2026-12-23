import { useEffect } from "react";

import { getLocale, useTranslation } from "@/lib/i18n";
import { desktopBridge } from "./bridge/bridge-api";

/** Tells the desktop App the language in force, for its tray menu
 *  (apps/desktop/main/app-language.js). */
export function useAppLanguage(): void {
  const { locale } = useTranslation();
  // getLocale: the first render still has the exported page's English.
  useEffect(() => { desktopBridge()?.setLanguage?.(getLocale()); }, [locale]);
}
