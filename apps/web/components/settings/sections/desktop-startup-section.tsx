"use client";

import { useEffect, useState } from "react";

import { Switch } from "@/components/ui/switch";
import { FieldError } from "@/components/ui/field";
import { useDesktopBridge } from "@/lib/desktop/use-desktop-bridge";
import { useTranslation } from "@/lib/i18n";
import { SettingsRow, SettingsSection } from "../settings-ui";

/** Start the App when the user signs in. Rendered only in the installed Windows App. */
export function DesktopStartupSection() {
  const { text } = useTranslation();
  const startAtLogin = useDesktopBridge()?.startAtLogin;
  const [enabled, setEnabled] = useState<boolean | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    void startAtLogin?.().then((state) => { if (active) setEnabled(state); }).catch(() => {});
    return () => { active = false; };
  }, [startAtLogin]);

  if (!startAtLogin || enabled === null) return null;

  return (
    <SettingsSection title={text("Startup", "启动")}>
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
      {error && <FieldError className="py-4">{error}</FieldError>}
    </SettingsSection>
  );
}
