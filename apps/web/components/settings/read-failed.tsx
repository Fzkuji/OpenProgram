"use client";

/**
 * What a Settings page shows in place of its loading rows once its first read
 * has failed: why, and Try again. The read is repeated by itself meanwhile
 * (lib/prefs/settings-cache.ts), and its answer takes this place.
 */
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { useTranslation } from "@/lib/i18n";
import { refreshSettings } from "@/lib/prefs/settings-cache";

export function ReadFailed({ url, reason, children }: {
  url: string;
  /** What `useSettingsFailure` answers. */
  reason: string;
  /** What could not be read, as a sentence. */
  children: string;
}) {
  const { text } = useTranslation();
  const [trying, setTrying] = useState(false);
  async function tryAgain() {
    setTrying(true);
    await refreshSettings(url);
    setTrying(false);
  }
  return (
    <div className="flex flex-wrap items-center justify-between gap-3 py-4">
      <div role="alert" className="flex min-w-0 flex-1 basis-64 flex-col gap-0.5">
        <p className="text-fs-base text-text-primary">{children}</p>
        <p className="text-fs-xs text-text-muted [overflow-wrap:anywhere]">
          {reason === "unreachable"
            ? text("OpenProgram did not answer. It may be starting or have stopped.", "OpenProgram 没有响应，可能正在启动，或已停止运行。")
            : reason}
        </p>
      </div>
      <Button variant="elevated" className="shrink-0" disabled={trying} onClick={() => void tryAgain()}>
        {trying ? text("Trying…", "正在重试…") : text("Try again", "重试")}
      </Button>
    </div>
  );
}
