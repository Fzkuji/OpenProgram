"use client";

import { useEffect, useState } from "react";

import { Switch } from "@/components/ui/switch";
import { FieldError } from "@/components/ui/field";
import { useDesktopBridge } from "@/lib/desktop/use-desktop-bridge";
import { useTranslation } from "@/lib/i18n";
import { SettingsRow, SettingsSection } from "../settings-ui";

/** Start the App when the user signs in, and its entry in the Explorer menu.
 *  Rendered only in the installed Windows App. */
export function DesktopStartupSection() {
  const { text } = useTranslation();
  const bridge = useDesktopBridge();
  const startAtLogin = bridge?.startAtLogin;
  const explorerMenu = bridge?.explorerMenu;
  const [enabled, setEnabled] = useState<boolean | null>(null);
  const [inExplorer, setInExplorer] = useState<boolean | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    void startAtLogin?.().then((state) => { if (active) setEnabled(state); }).catch(() => {});
    void explorerMenu?.().then((state) => { if (active) setInExplorer(state); }).catch(() => {});
    return () => { active = false; };
  }, [startAtLogin, explorerMenu]);

  if (!startAtLogin || enabled === null) return null;

  return (
    <SettingsSection title={text("Windows integration", "Windows 集成")}>
      <SettingsRow label={text("Open OpenProgram when I sign in to Windows", "登录 Windows 时打开 OpenProgram")} htmlFor="desktop-start-at-login">
        <Switch
          id="desktop-start-at-login"
          checked={enabled}
          onCheckedChange={(checked) => {
            setError(null);
            void startAtLogin(checked).then((state) => setEnabled(state ?? false)).catch((reason: unknown) => {
              setError(reason instanceof Error ? reason.message : String(reason));
            });
          }}
        />
      </SettingsRow>
      {explorerMenu && inExplorer !== null && (
        <SettingsRow label={text("Show “Open with OpenProgram” in the Explorer menu", "在资源管理器菜单中显示“用 OpenProgram 打开”")}
          htmlFor="desktop-explorer-menu">
          <Switch
            id="desktop-explorer-menu"
            checked={inExplorer}
            onCheckedChange={(checked) => {
              setError(null);
              void explorerMenu(checked).then((state) => setInExplorer(state ?? false)).catch(() => {
                setError(text("Windows did not let the Explorer menu be changed.", "Windows 不允许更改资源管理器菜单。"));
              });
            }}
          />
        </SettingsRow>
      )}
      {error && <FieldError className="py-4">{error}</FieldError>}
    </SettingsSection>
  );
}
