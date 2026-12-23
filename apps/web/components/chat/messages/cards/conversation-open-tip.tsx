"use client";

import { TipBody } from "@/components/ui/tooltip";
import { useTranslation } from "@/lib/i18n";
import { platformKeyCaps, useIsMacPlatform } from "@/lib/shortcut-keys";

export function ConversationOpenTip({ title }: { title: string }) {
  const { text } = useTranslation();
  const key = platformKeyCaps("⌘", useIsMacPlatform());
  return (
    <TipBody
      title={title}
      detail={text(`Hold ${key} and click to open in split view`, `按住 ${key} 点击以分屏打开`)}
    />
  );
}
