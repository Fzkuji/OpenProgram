/**
 * Shared OS permission helpers consumed by Settings -> Permissions and Devices.
 */
import { jsonFetch } from "@/lib/net/fetch-client";
import { refreshSettings, setCachedSettings } from "@/lib/prefs/settings-cache";
import { SETTINGS_URL } from "@/lib/settings/settings-urls";
import type { Capability, SettingRow } from "@/lib/settings/system-page-queries";
import type { Text } from "./device-requests";

export const WHAT_IT_DOES: Record<string, [string, string]> = {
  desktop_session: ["Lets OpenProgram view and operate apps in this desktop session", "让 OpenProgram 查看并操作当前桌面会话中的应用"],
  accessibility: ["Lets OpenProgram use app interfaces", "让 OpenProgram 操作应用界面"],
  screen_recording: ["Lets OpenProgram see what apps show", "让 OpenProgram 看到应用里的画面"],
  input_monitoring: ["Lets voice input listen for its shortcut key", "让语音输入响应快捷键"],
  microphone: ["Voice input", "语音输入"],
  camera: ["Photos and video you ask for", "按你的要求拍照或录像"],
  calendar: ["Reads and adds events you ask for", "按你的要求读取和添加日程"],
  reminders: ["Reads and adds reminders you ask for", "按你的要求读取和添加提醒"],
  contacts: ["Looks up people you name", "查找你提到的联系人"],
};

/** Actionable permissions that have an on/off action in System Settings. */
export function switchable(rows: Capability[]): Capability[] {
  return rows.filter(
    (row) => (row.request_mode === "native" || row.request_mode === "settings")
      && row.status !== "unsupported",
  );
}

/** All rows worth surfacing (including Linux/Windows desktop_session). */
export function displayable(rows: Capability[]): Capability[] {
  const seen = new Set<string>();
  const out: Capability[] = [];
  for (const row of rows) {
    if (row.id !== "desktop_session") continue;
    if (!seen.has(row.id)) {
      seen.add(row.id);
      out.push(row);
    }
  }
  for (const row of switchable(rows)) {
    if (!seen.has(row.id)) {
      seen.add(row.id);
      out.push(row);
    }
  }
  return out;
}

export function capabilityName(row: Capability, text: Text): string {
  return text(row.label || row.id, row.label_zh || row.label || row.id);
}

/** The setting that lets paired devices operate this computer. */
export const PAIRED_DEVICES = "computer_use.paired_devices";

/** The setting that lets computer_use operate local desktop apps without per-app prompts. */
export const ALLOW_ANY_APP = "computer_use.allow_any_app";

async function updateBooleanSetting(key: string, on: boolean): Promise<void> {
  setCachedSettings<{ settings?: SettingRow[] }>(SETTINGS_URL, (prev) => prev && {
    ...prev,
    settings: (prev.settings ?? []).map((row) => (row.key === key ? { ...row, value: on } : row)),
  });
  await jsonFetch("/api/settings", { method: "POST", body: JSON.stringify({ key, value: on }) })
    .catch(() => {});
  await refreshSettings(SETTINGS_URL);
}

export async function updatePairedDevicesSetting(on: boolean): Promise<void> {
  await updateBooleanSetting(PAIRED_DEVICES, on);
}

export async function updateAllowAnyAppSetting(on: boolean): Promise<void> {
  await updateBooleanSetting(ALLOW_ANY_APP, on);
}

export async function turnOnCapability(row: Capability): Promise<void> {
  if (row.request_mode === "settings") {
    await jsonFetch(`/api/system/access/${encodeURIComponent(row.id)}?open_settings=true`, {
      method: "POST",
    }).catch(() => {});
    return;
  }
  await jsonFetch("/api/system/access/guide", {
    method: "POST",
    body: JSON.stringify({ capabilities: [row.id] }),
  }).catch(() => {});
}

export async function turnOnAllCapabilities(
  platform: string | undefined,
  missingActionable: Capability[],
): Promise<void> {
  if (!missingActionable.length) return;
  if (platform === "Darwin") {
    const nativeIds = missingActionable.filter((row) => row.request_mode === "native").map((row) => row.id);
    if (nativeIds.length > 0) {
      await jsonFetch("/api/system/access/guide", {
        method: "POST",
        body: JSON.stringify({ capabilities: nativeIds }),
      }).catch(() => {});
    }
    return;
  }
  await jsonFetch("/api/system/access/setup", { method: "POST" }).catch(() => {});
}

export function permissionsReady(rows: Capability[] | undefined): boolean | null {
  if (!rows) return null;
  const listed = switchable(rows);
  if (listed.length > 0) {
    return listed.every((row) => row.status === "granted" && !row.restart_required);
  }
  const desktop = rows.find((row) => row.id === "desktop_session");
  return desktop ? desktop.status === "granted" : false;
}
