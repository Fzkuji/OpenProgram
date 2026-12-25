/**
 * Whether the prompt inputs edit like Vim: the `editor.vim_mode` setting,
 * which `/vim` writes. Read through the Settings cache, so a change made by
 * `/vim`, the TUI or `openprogram config set` reaches every open composer
 * when the Worker says the config changed. It comes with the settings every
 * window reads as it opens.
 */
import { useSettingsFact } from "@/lib/prefs/settings-cache";
import { INTERFACE_URL } from "@/lib/interface-view/keys";

export const VIM_SETTING = "editor.vim_mode";

type SettingsAnswer = { settings?: Array<{ key: string; value?: unknown }> };

export function vimEnabledIn(answer: SettingsAnswer | undefined): boolean {
  return answer?.settings?.find((row) => row.key === VIM_SETTING)?.value === true;
}

export function useVimSetting(): boolean {
  return useSettingsFact(INTERFACE_URL, vimEnabledIn);
}
