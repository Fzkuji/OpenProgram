"use client";

/** What the chat shows of Live Control: a microphone on what was said to it or by it. */
import { Mic } from "lucide-react";

import { useTranslation } from "@/lib/i18n";

export function LiveControlMark({ className }: { className: string }) {
  const { text } = useTranslation();
  const label = text("Live Control", "实时控制");
  return (
    <span className={className} role="img" data-tip={label} aria-label={label}>
      <Mic size={12} aria-hidden="true" />
    </span>
  );
}
