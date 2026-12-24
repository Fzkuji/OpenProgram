/** Changing the view or the covering of personal information, from any control of the page. */
import { translateText } from "@/lib/i18n";
import { errorDetailText } from "@/lib/net/error-text";
import { invalidate, setCachedSettings } from "@/lib/prefs/settings-cache";
import { showToast } from "@/lib/format-utils/toast";
import { SETTINGS_URL } from "@/lib/settings/settings-urls";
import {
  changeHere,
  confirmSaved,
  HIDE_SETTING,
  interfaceView,
  VIEW_SETTING,
  type InterfaceView,
} from "./store";

export const INTERFACE_URL = "/api/settings?scope=interface";

/** Changes are sent one after the other, so the last one is the one that stays. */
let lastSent: Promise<unknown> = Promise.resolve();

/** Stores one of the two settings; "" when it is stored, else why not. */
function store(key: string, value: unknown): Promise<string> {
  const sent = lastSent.then(() => send(key, value));
  lastSent = sent;
  return sent;
}

async function send(key: string, value: unknown): Promise<string> {
  try {
    const response = await fetch(SETTINGS_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key, value }),
    });
    const reply = await response.json().catch(() => null) as { error?: unknown } | null;
    if (response.ok && !reply?.error) return "";
    return errorDetailText(reply?.error, String(response.status));
  } catch {
    return translateText("OpenProgram's background service did not answer", "OpenProgram 的后台服务没有响应");
  }
}

/** Applies the change to this window at once, then saves it for every other one.
 *  Resolves with why it could not be saved, "" when it was. */
export async function saveInterfaceView(change: Partial<InterfaceView>): Promise<string> {
  changeHere(change);
  let failed = "";
  if (change.simple !== undefined) failed = await store(VIEW_SETTING, change.simple ? "simple" : "full");
  if (change.hidePersonal !== undefined) failed ||= await store(HIDE_SETTING, change.hidePersonal);
  if (!failed) {
    confirmSaved(change);
    // The kept answer says it too, so a page that mounts before the next read draws the new value.
    const { simple, hidePersonal } = interfaceView();
    setCachedSettings<{ settings?: { key: string; value?: unknown }[]; offer?: boolean }>(INTERFACE_URL, (kept) => kept && {
      ...kept,
      offer: change.simple === undefined && kept.offer,
      settings: kept.settings?.map((row) => row.key === VIEW_SETTING ? { ...row, value: simple ? "simple" : "full" }
        : row.key === HIDE_SETTING ? { ...row, value: hidePersonal } : row),
    });
    invalidate(INTERFACE_URL);
    invalidate(SETTINGS_URL);
  }
  return failed;
}

function say(done: string, failed: string, undo?: () => void): void {
  const action = undo && { label: translateText("Undo", "撤销"), run: undo };
  if (!failed) showToast(done, { action });
  else showToast(
    translateText(`${done} In this window only: it could not be saved (${failed}).`, `${done}仅在此窗口有效：未能保存（${failed}）。`),
    { tone: "error", action },
  );
}

export async function setSimpleView(simple: boolean): Promise<void> {
  const failed = await saveInterfaceView({ simple });
  say(simple
    ? translateText("Simple view on.", "已切换到简洁视图。")
    : translateText("Full view on.", "已切换到完整视图。"), failed, () => { void setSimpleView(!simple); });
}

export async function setHidePersonal(hidePersonal: boolean): Promise<void> {
  const failed = await saveInterfaceView({ hidePersonal });
  say(hidePersonal
    ? translateText("Personal information is hidden.", "个人信息已隐藏。")
    : translateText("Personal information is shown.", "个人信息已显示。"), failed);
}

export const toggleSimpleView = () => setSimpleView(!interfaceView().simple);
export const toggleHidePersonal = () => setHidePersonal(!interfaceView().hidePersonal);
