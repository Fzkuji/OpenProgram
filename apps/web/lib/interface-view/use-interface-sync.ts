/**
 * Ties this window to the two settings: reads them, follows a change made in
 * another window, the terminal or `openprogram config`, runs the shortcuts,
 * and keeps the App's tray menu in step. Mounted once by the app
 * (components/app-core.tsx), in the desktop's window and in the phone's.
 */
import { useEffect, useState } from "react";
import { desktopBridge } from "@/lib/desktop/bridge/bridge-api";
import { registerShortcut } from "@/lib/keybindings/registry";
import { onChanged } from "@/lib/net/ws/change-bus";
import { followSettings, revalidateSettings, useSettingsData } from "@/lib/prefs/settings-cache";
import { INTERFACE_URL } from "./keys";
import { setPersonalNames, startPersonalCover } from "./personal-cover";
import { toggleHidePersonal, toggleSimpleView } from "./save";
import {
  acceptSaved,
  followOtherWindows,
  HIDE_SETTING,
  useHidePersonal,
  useSimpleView,
  VIEW_SETTING,
} from "./store";

export const PERSONAL_NAMES_URL = "/api/personal-info";
/** `routing` is also told after every model call: the names are read again at most this often. */
const NAMES_AGE_MS = 10_000;

export interface InterfaceAnswer {
  settings?: Array<{ key: string; value?: unknown }>;
  /** Nothing chosen and no conversation of their own yet: ask which view fits. */
  offer?: boolean;
}

/** Whether to ask which view fits; it stays so once it was. */
export function useInterfaceSync(): boolean {
  const [offered, setOffered] = useState(false);
  const hidePersonal = useHidePersonal();
  const simple = useSimpleView();
  const names = useSettingsData<{ names?: string[] }>(hidePersonal ? PERSONAL_NAMES_URL : null);

  // Before the read's effect below: the cover starts from what this browser
  // kept, so nothing is shown while the answer is on its way.
  useEffect(() => {
    const stopFollowing = followOtherWindows();
    const stopCover = startPersonalCover();
    return () => { stopCover(); stopFollowing(); };
  }, []);

  useEffect(() => followSettings<InterfaceAnswer>(INTERFACE_URL, ({ settings, offer }) => {
    if (offer) setOffered(true);
    if (!settings) return;
    const value = (key: string) => settings.find((row) => row.key === key)?.value;
    acceptSaved({ simple: value(VIEW_SETTING) === "simple", hidePersonal: value(HIDE_SETTING) === true });
  }), []);

  useEffect(() => {
    if (hidePersonal && names?.names) setPersonalNames(names.names);
  }, [hidePersonal, names]);

  // An account that was just added brings names of its own.
  useEffect(() => {
    if (!hidePersonal) return;
    const again = () => { void revalidateSettings(PERSONAL_NAMES_URL, NAMES_AGE_MS); };
    const offs = [onChanged("routing", again), onChanged("channels", again)];
    return () => { for (const off of offs) off(); };
  }, [hidePersonal]);

  useEffect(() => {
    const offs = [
      registerShortcut("app.simpleView", () => { void toggleSimpleView(); }),
      registerShortcut("app.hidePersonal", () => { void toggleHidePersonal(); }),
    ];
    return () => { for (const off of offs) off(); };
  }, []);

  useEffect(() => {
    desktopBridge()?.interfaceView?.set({ simple, hidePersonal });
  }, [simple, hidePersonal]);

  // From the App's View menu and its tray menu (apps/desktop/main/app-interface.js).
  useEffect(() => desktopBridge()?.interfaceView?.onToggle((name) => {
    if (name === "simple") void toggleSimpleView();
    if (name === "hidePersonal") void toggleHidePersonal();
  }), []);

  return offered;
}
