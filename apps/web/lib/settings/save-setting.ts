import { errorDetailText } from "@/lib/net/error-text";
import { setCachedSettings } from "@/lib/prefs/settings-cache";
import { SETTINGS_URL } from "@/lib/settings/settings-urls";

/** Stores one setting of openprogram.state.settings; "" when it is stored, else why not. */
export async function saveSetting(key: string, value: unknown): Promise<string> {
  try {
    const response = await fetch(SETTINGS_URL, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ key, value }) });
    const reply = await response.json().catch(() => null) as { error?: unknown; value?: unknown } | null;
    if (!response.ok || reply?.error) return errorDetailText(reply?.error, String(response.status));
    setCachedSettings<{ settings?: { key: string; value?: unknown }[] }>(SETTINGS_URL, (kept) => kept && {
      ...kept, settings: kept.settings?.map((row) => row.key === key ? { ...row, value: reply?.value ?? value } : row),
    });
    return "";
  } catch (failure) {
    return String(failure);
  }
}
